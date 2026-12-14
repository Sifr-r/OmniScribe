"""
OCRPipeline - Web entry point and in-process programmatic orchestration.

OmniScribe runs exclusively on the Surya-free bbox-native grounded VLM engine
(:class:`omniscribe.core.workflows.GroundedEngine`). ``OCRPipeline`` is the
supported in-process programmatic facade wrapping ``GroundedEngine`` with
optional document processors, page preprocessing, embedded PDF text-layer
verification, live block callbacks, and the OCR quality trust layer.
"""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from typing import TYPE_CHECKING

from omniscribe.core.document import SpellcheckMode
from omniscribe.core.grounded import GroundedOCRBackend
from omniscribe.core.imaging.page_preprocess import (
    PagePreprocessingOptions,
    PagePreprocessor,
)
from omniscribe.core.ocr_quality import TrustOrchestrator
from omniscribe.core.processors import DocumentProcessor
from omniscribe.core.recall.text_layer import PdfTextLayerRecall, TextLayerRecallOptions
from omniscribe.core.workflows import (
    AnyOutputWriter,
    DocumentResultWriter,
    GroundedEngine,
    ProgressCallback,
    WarningCallback,
    parse_page_range,
)
from omniscribe.core.workflows.base import CancelCheck
from omniscribe.core.workflows.repair import RepairOptions

__all__ = ["OCRPipeline", "parse_page_range"]

if TYPE_CHECKING:
    from omniscribe.core.callbacks import BlockCallbackSet


class OCRPipeline:
    """High-level façade over :class:`GroundedEngine`.

    Requires ``grounded_backend`` and ``pdf_handler``. ``output_writer`` is
    auto-resolved to ``pdf_handler`` when it implements
    :class:`DocumentResultWriter`, falling back to
    ``pdf_handler.embed_structured_text`` otherwise.
    """

    def __init__(
        self,
        pdf_handler=None,
        output_writer: AnyOutputWriter | None = None,
        grounded_backend: GroundedOCRBackend | None = None,
        document_processors: Sequence[DocumentProcessor] | None = None,
        page_preprocessor: PagePreprocessor | None = None,
        block_callbacks: BlockCallbackSet | None = None,
        trust_orchestrator: TrustOrchestrator | None = None,
        text_layer_recall: PdfTextLayerRecall | None = None,
    ):
        if pdf_handler is None:
            raise ValueError("pdf_handler is required (used for output writing)")
        if grounded_backend is None:
            raise ValueError(
                "grounded_backend is required (legacy Surya/hybrid pipeline was removed)"
            )
        self.grounded_backend: GroundedOCRBackend = grounded_backend
        if output_writer is None:
            if isinstance(pdf_handler, DocumentResultWriter):
                output_writer = pdf_handler
            else:
                output_writer = pdf_handler.embed_structured_text

        self._engine: GroundedEngine = GroundedEngine(
            grounded_backend=self.grounded_backend,
            output_writer=output_writer,
            document_processors=document_processors,
            page_preprocessor=page_preprocessor,
            block_callbacks=block_callbacks,
            trust_orchestrator=trust_orchestrator,
            text_layer_recall=(
                text_layer_recall
                if text_layer_recall is not None
                else PdfTextLayerRecall(TextLayerRecallOptions.from_env())
            ),
        )

    async def aclose(self) -> None:
        """Release any long-lived resources owned by the grounded backend."""
        aclose = getattr(self.grounded_backend, "aclose", None)
        if callable(aclose):
            result = aclose()
            if asyncio.iscoroutine(result):
                await result

    async def __aenter__(self) -> OCRPipeline:
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        await self.aclose()

    @property
    def last_document_result(self):
        """Return the most recent ``DocumentResult`` emitted by the engine."""
        return self._engine.last_document_result

    @property
    def last_failed_pages(self):
        """Return the most recent run's list of failed page numbers."""
        return self._engine.last_failed_pages

    async def run(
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
        trust_model_id: str | None = None,
        repair_options: RepairOptions | None = None,
        cancel_check: CancelCheck | None = None,
    ) -> dict[int, list[str]]:
        """Run grounded OCR on ``input_path`` -> ``output_path``."""
        resolved_trust_model_id = trust_model_id or "unknown"
        return await self._engine.execute(
            input_path=input_path,
            output_path=output_path,
            pages=pages,
            dpi=dpi,
            concurrency=concurrency,
            spellcheck=spellcheck,
            cross_page=cross_page,
            preprocessing_options=preprocessing_options,
            progress=progress,
            on_warning=on_warning,
            trust_model_id=resolved_trust_model_id,
            repair_options=repair_options,
            cancel_check=cancel_check,
        )
