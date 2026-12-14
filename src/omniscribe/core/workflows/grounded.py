from __future__ import annotations

import asyncio
import dataclasses
import inspect
import logging
from collections.abc import Iterable, Sequence
from typing import TYPE_CHECKING, cast

from omniscribe.core.document import BBox, SpellcheckMode
from omniscribe.core.grounded import (
    GroundedBlock,
    GroundedOCRBackend,
    GroundedResponse,
    RepairableGroundedBackend,
)
from omniscribe.core.grounded.recovery import resolve_effective_concurrency
from omniscribe.core.imaging.page_preprocess import (
    PagePreprocessingOptions,
    PagePreprocessor,
)
from omniscribe.core.ocr.exceptions import LLMBalanceError
from omniscribe.core.ocr.resilience import CircuitOpenError
from omniscribe.core.ocr_quality import TrustOrchestrator
from omniscribe.core.processors import DocumentProcessor
from omniscribe.core.recall.text_layer import PdfTextLayerRecall
from omniscribe.core.workflows.base import (
    AnyOutputWriter,
    CancelCheck,
    EngineBase,
    OCRCancelled,
    PagesData,
    ProgressCallback,
    WarningCallback,
    notify,
)
from omniscribe.core.workflows.repair import (
    PageRepairSummary,
    QualityRepairLoop,
    RepairOptions,
    emit_job_repair_summary,
)
from omniscribe.core.workflows.utils import _estimate_confidence

if TYPE_CHECKING:
    from omniscribe.core.callbacks import BlockCallbackSet


logger = logging.getLogger(__name__)


def _get_document_total_pages(input_path: str) -> int:
    try:
        import pymupdf as fitz
        from PIL import Image

        from omniscribe.core.pdf.rasterizer import _is_image_path

        if _is_image_path(input_path):
            with Image.open(input_path) as img:
                return getattr(img, "n_frames", 1)
        with fitz.open(input_path) as doc:
            return len(doc)
    except Exception:
        return 0


def _unwrap_repair_failure(group: BaseExceptionGroup[BaseException]) -> BaseException:
    """Unwrap a TaskGroup exception group with control-flow precedence."""
    leaves: list[BaseException] = []
    stack: list[BaseException] = [group]
    while stack:
        current = stack.pop()
        if isinstance(current, BaseExceptionGroup):
            stack.extend(current.exceptions)
        else:
            leaves.append(current)
    for priority_type in (OCRCancelled, CircuitOpenError, LLMBalanceError):
        for exc in leaves:
            if isinstance(exc, priority_type):
                return exc
    return leaves[0] if leaves else group


def _clamp_block_pairs(blocks: Iterable[GroundedBlock]) -> list[tuple[BBox, str]]:
    """Convert GroundedBlock items into clamped (BBox, text) pairs."""
    pairs: list[tuple[BBox, str]] = []
    for block in blocks:
        x0, y0, x1, y1 = block.bbox
        cx0 = max(0.0, min(1.0, float(x0)))
        cy0 = max(0.0, min(1.0, float(y0)))
        cx1 = max(cx0, min(1.0, float(x1)))
        cy1 = max(cy0, min(1.0, float(y1)))
        pairs.append(((cx0, cy0, cx1, cy1), block.text))
    return pairs


def _resolve_page_nums(
    input_path: str, pages: str | None, pages_data: PagesData
) -> list[int]:
    """Resolve the ordered list of 0-based page indices for the run."""
    total_doc_pages = _get_document_total_pages(input_path)
    if not pages:
        return (
            list(range(total_doc_pages)) if total_doc_pages > 0 else sorted(pages_data)
        )

    from omniscribe.core.pdf.page_range import (
        parse_page_range,
        parse_page_range_with_total,
    )

    if total_doc_pages > 0:
        return parse_page_range_with_total(pages, total_doc_pages)
    ranges = parse_page_range(pages)
    if ranges is None:
        raise ValueError(f"Invalid page range syntax: '{pages}'")
    req_set: set[int] = set()
    for start, end in ranges:
        req_set.update(range(start - 1, end))
    return sorted(req_set)


class GroundedEngine(EngineBase):
    """Bbox-native VLM OCR engine — OmniScribe's sole Surya-free workflow.

    The backend returns ``(bbox, text)`` pairs directly in one pass per page.
    Streams per-page block/page callbacks live as pages finish, runs optional
    page preprocessing, supports bounded concurrent block quality repair with
    embedded PDF text-layer hallucination verification, and feeds real rendered
    page images into the pixel-aware ``TrustOrchestrator``.
    """

    def __init__(
        self,
        grounded_backend: GroundedOCRBackend,
        output_writer: AnyOutputWriter,
        document_processors: Sequence[DocumentProcessor] | None = None,
        page_preprocessor: PagePreprocessor | None = None,
        block_callbacks: BlockCallbackSet | None = None,
        trust_orchestrator: TrustOrchestrator | None = None,
        text_layer_recall: PdfTextLayerRecall | None = None,
    ) -> None:
        super().__init__(
            output_writer=output_writer,
            document_processors=document_processors,
            block_callbacks=block_callbacks,
            trust_orchestrator=trust_orchestrator,
        )
        self.grounded_backend = grounded_backend
        self.page_preprocessor = page_preprocessor
        self.text_layer_recall = text_layer_recall
        if (
            page_preprocessor is not None
            and hasattr(grounded_backend, "page_preprocessor")
            and getattr(grounded_backend, "page_preprocessor", None) is None
        ):
            grounded_backend.page_preprocessor = page_preprocessor

    async def _emit_block_callbacks(
        self,
        response: GroundedResponse,
        *,
        already_streamed: set[int] | None = None,
    ) -> None:
        """Emit per-block / per-page observer hooks for pages not streamed live."""
        pages_data = self._accumulate_pages(response.blocks)
        skip = already_streamed or set()
        for page_index in sorted(pages_data):
            if page_index in skip:
                continue
            await self._emit_page_callbacks(page_index, pages_data[page_index])

    async def _finalize(
        self,
        *,
        input_path: str,
        output_path: str,
        response: GroundedResponse,
        pages_data: PagesData,
        page_nums: list[int],
        spellcheck: SpellcheckMode,
        cross_page: bool,
        dpi: int,
        progress: ProgressCallback | None,
        trust_model_id: str,
    ) -> dict[int, list[str]]:
        """Build the DocumentResult, apply pixel-aware trust, and emit."""
        block_metadata_overlays: dict[int, list[dict[str, object]]] = {}
        for block in response.blocks:
            page_overlays = block_metadata_overlays.setdefault(block.page_index, [])
            page_overlays.append(
                {"label": block.label, "image_bytes": block.image_bytes}
            )

        document_result = await self._build_document_result(
            pages_data=pages_data,
            page_nums=page_nums,
            source_path=input_path,
            source_processor="grounded",
            spellcheck=spellcheck,
            cross_page=cross_page,
            page_metadata_overlays=response.page_metadata,
            block_metadata_overlays=block_metadata_overlays,
        )

        document_result = await self._apply_trust(
            document_result,
            model_id=trust_model_id,
            trust_images_dict=response.page_images,
        )

        return await self._emit(
            input_path=input_path,
            output_path=output_path,
            document_result=document_result,
            dpi=dpi,
            progress=progress,
            page_nums=list(page_nums),
        )

    async def execute(
        self,
        input_path: str,
        output_path: str,
        *,
        dpi: int = 200,
        pages: str | None = None,
        concurrency: int = 1,
        spellcheck: SpellcheckMode = SpellcheckMode.NONE,
        cross_page: bool = False,
        preprocessing_options: PagePreprocessingOptions | None = None,
        progress: ProgressCallback | None = None,
        on_warning: WarningCallback | None = None,
        trust_model_id: str = "unknown",
        repair_options: RepairOptions | None = None,
        cancel_check: CancelCheck | None = None,
    ) -> dict[int, list[str]]:
        """Run the grounded OCR pipeline on ``input_path`` -> ``output_path``."""
        self._reset_run_state()

        if cancel_check is not None and cancel_check():
            raise OCRCancelled("Grounded OCR cancelled before backend call.")

        streamed_pages: set[int] = set()

        async def _on_page_complete(page_idx: int, blocks: list[GroundedBlock]) -> None:
            streamed_pages.add(page_idx)
            await self._emit_page_callbacks(page_idx, _clamp_block_pairs(blocks))

        sig = inspect.signature(self.grounded_backend.ocr_document)
        optional_kwargs: dict[str, object] = {}
        if pages and "pages" in sig.parameters:
            optional_kwargs["pages"] = pages
        if cancel_check is not None and "cancel_check" in sig.parameters:
            optional_kwargs["cancel_check"] = cancel_check
        if (
            preprocessing_options is not None
            and "preprocessing_options" in sig.parameters
        ):
            optional_kwargs["preprocessing_options"] = preprocessing_options
        if "on_page_complete" in sig.parameters:
            optional_kwargs["on_page_complete"] = _on_page_complete

        response = await self.grounded_backend.ocr_document(
            input_path,
            progress=progress,
            on_warning=on_warning,
            **optional_kwargs,  # type: ignore[arg-type]
        )
        if response.failed_pages:
            self.last_failed_pages.extend(response.failed_pages)

        pages_data = self._accumulate_pages(response.blocks)
        page_nums = _resolve_page_nums(input_path, pages, pages_data)
        if pages:
            for pn in page_nums:
                pages_data.setdefault(pn, [])

        # Backends without live `on_page_complete` still emit per-block frames here.
        await self._emit_block_callbacks(response, already_streamed=streamed_pages)

        if (
            repair_options is not None
            and repair_options.enabled
            and isinstance(self.grounded_backend, RepairableGroundedBackend)
        ):
            repair_summaries = await self._repair_blocks(
                input_path=input_path,
                response=response,
                repair_options=repair_options,
                concurrency=concurrency,
                progress=progress,
                on_warning=on_warning,
                cancel_check=cancel_check,
            )
            await emit_job_repair_summary(self.block_callbacks, repair_summaries)
            pages_data = self._accumulate_pages(response.blocks)
            if pages:
                for pn in page_nums:
                    pages_data.setdefault(pn, [])

        return await self._finalize(
            input_path=input_path,
            output_path=output_path,
            response=response,
            pages_data=pages_data,
            page_nums=page_nums,
            spellcheck=spellcheck,
            cross_page=cross_page,
            dpi=dpi,
            progress=progress,
            trust_model_id=trust_model_id,
        )

    @staticmethod
    def _accumulate_pages(
        blocks: Iterable[GroundedBlock],
    ) -> PagesData:
        """Group backend blocks by page index, preserving backend ordering."""
        pages_data: PagesData = {}
        for block in blocks:
            x0, y0, x1, y1 = block.bbox
            cx0 = max(0.0, min(1.0, float(x0)))
            cy0 = max(0.0, min(1.0, float(y0)))
            cx1 = max(cx0, min(1.0, float(x1)))
            cy1 = max(cy0, min(1.0, float(y1)))
            bbox: BBox = (cx0, cy0, cx1, cy1)
            pages_data.setdefault(block.page_index, []).append((bbox, block.text))
        return pages_data

    _group_blocks_by_page = _accumulate_pages

    def _load_layer_texts(
        self, input_path: str, page_indices: Sequence[int]
    ) -> dict[int, str | None]:
        """Extract digital PDF embedded text layers per page (fail-open no-op for scans)."""
        recall = self.text_layer_recall
        if recall is None or not getattr(recall, "enabled", True):
            return {}
        if not recall.open(input_path):
            return {}
        try:
            return {idx: (recall.page_text(idx) or None) for idx in page_indices}
        finally:
            recall.close()

    @staticmethod
    def _count_repair_targets(
        by_page: dict[int, list[GroundedBlock]],
        sorted_pages: Sequence[int],
        layer_texts: dict[int, str | None],
        target: float,
    ) -> tuple[int, int]:
        """Return ``(candidates_with_layer, strictly_below_target)`` counts."""
        with_layer = 0
        below_target = 0
        for p_idx in sorted_pages:
            has_layer = bool(layer_texts.get(p_idx))
            for block in by_page[p_idx]:
                if not block.text.strip():
                    continue
                is_low = _estimate_confidence(block.text) < target
                if is_low:
                    below_target += 1
                    with_layer += 1
                elif has_layer:
                    with_layer += 1
        return with_layer, below_target

    @staticmethod
    def _write_back_repaired_blocks(
        response: GroundedResponse,
        page_blocks_objs: list[GroundedBlock],
        page_blocks: Sequence[tuple[tuple[float, float, float, float], str]],
        obj_to_idx: dict[int, int],
    ) -> None:
        """Apply repaired block text back into ``response.blocks`` in place."""
        for i, (obj, (_, text)) in enumerate(
            zip(page_blocks_objs, page_blocks, strict=True)
        ):
            new_obj = dataclasses.replace(obj, text=text)
            page_blocks_objs[i] = new_obj
            idx = obj_to_idx.get(id(obj))
            if idx is not None:
                response.blocks[idx] = new_obj
                obj_to_idx[id(new_obj)] = idx

    async def _repair_blocks(
        self,
        *,
        input_path: str,
        response: GroundedResponse,
        repair_options: RepairOptions,
        concurrency: int = 1,
        progress: ProgressCallback | None,
        on_warning: WarningCallback | None = None,
        cancel_check: CancelCheck | None = None,
    ) -> list[PageRepairSummary]:
        """Re-OCR below-target or text-layer-mismatched blocks with bounded fan-out."""
        loop = QualityRepairLoop(repair_options)
        cb = self.block_callbacks
        crop_ocr = cast(RepairableGroundedBackend, self.grounded_backend).ocr_crop

        by_page: dict[int, list[GroundedBlock]] = {}
        for block in response.blocks:
            by_page.setdefault(block.page_index, []).append(block)
        sorted_pages = sorted(by_page)

        layer_texts = await asyncio.to_thread(
            self._load_layer_texts, input_path, sorted_pages
        )
        targets, actual_below_target = self._count_repair_targets(
            by_page, sorted_pages, layer_texts, repair_options.target
        )
        if not any(layer_texts.values()) and targets == 0:
            return []

        progress_total = max(1, actual_below_target)
        if actual_below_target > 0:
            await notify(
                progress,
                "refine",
                0,
                progress_total,
                f"Repairing {actual_below_target} below-target blocks...",
            )

        completed_box = [0]
        progress_lock = asyncio.Lock()
        obj_to_idx = {id(b): idx for idx, b in enumerate(response.blocks)}
        backend_api_base = str(getattr(self.grounded_backend, "api_base", "") or "")
        effective_conc = resolve_effective_concurrency(
            backend_api_base, concurrency, clamp_local=bool(backend_api_base)
        )
        sem = asyncio.Semaphore(effective_conc)
        summary_slots: list[PageRepairSummary | None] = [None] * len(sorted_pages)

        async def _repair_one_page(slot_idx: int, page_idx: int) -> None:
            async with sem:
                if cancel_check is not None and cancel_check():
                    raise OCRCancelled(
                        f"Grounded repair cancelled before page {page_idx + 1}."
                    )
                page_blocks_objs = by_page[page_idx]
                page_blocks: list[tuple[tuple[float, float, float, float], str]] = [
                    (
                        (
                            float(b.bbox[0]),
                            float(b.bbox[1]),
                            float(b.bbox[2]),
                            float(b.bbox[3]),
                        ),
                        b.text,
                    )
                    for b in page_blocks_objs
                ]

                async def re_ocr(
                    block_idx: int,
                    bbox: tuple[float, float, float, float],
                    *,
                    previous_text: str = "",
                    attempt: int = 1,
                ) -> str:
                    if cancel_check is not None and cancel_check():
                        raise OCRCancelled("Grounded repair cancelled.")
                    try:
                        text: str = await crop_ocr(
                            input_path,
                            page_idx,
                            bbox,
                            previous_text=previous_text,
                            attempt=attempt,
                        )
                    except (OCRCancelled, CircuitOpenError, LLMBalanceError):
                        raise
                    except Exception as exc:
                        if on_warning is not None:
                            await on_warning(page_idx, exc)
                        raise
                    async with progress_lock:
                        completed_box[0] += 1
                        done = min(completed_box[0], progress_total)
                    await notify(
                        progress,
                        "refine",
                        done,
                        progress_total,
                        f"Repairing below-target blocks ({done}/{progress_total})",
                    )
                    return text

                summary = await loop.repair_page(
                    page_idx=page_idx,
                    page_blocks=page_blocks,
                    re_ocr=re_ocr,
                    on_block_retry=cb.on_block_retry,
                    on_block_revised=cb.on_block_revised,
                    layer_text=layer_texts.get(page_idx),
                )
                self._write_back_repaired_blocks(
                    response, page_blocks_objs, page_blocks, obj_to_idx
                )
                summary_slots[slot_idx] = summary
                if cb.on_quality_summary is not None:
                    await cb.on_quality_summary(
                        "page",
                        page_idx,
                        summary.target,
                        summary.avg_confidence,
                        summary.repaired_count,
                        summary.below_target_count,
                    )

        try:
            async with asyncio.TaskGroup() as tg:
                for slot_idx, page_idx in enumerate(sorted_pages):
                    tg.create_task(_repair_one_page(slot_idx, page_idx))
        except BaseExceptionGroup as group:
            raise _unwrap_repair_failure(group) from None

        return [s for s in summary_slots if s is not None]
