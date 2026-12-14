"""
OCRPipeline orchestration tests with stubbed grounded backends.

Validates grounded-only pipeline wiring, progress callbacks, custom writers,
per-page failure isolation, aclose lifecycle, repair/text-layer wiring, and
public package exports without contacting an LLM.
"""

from __future__ import annotations

import base64
import io
from collections.abc import Awaitable, Callable
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from PIL import Image

from omniscribe.core.grounded import GroundedBlock, GroundedResponse
from omniscribe.core.workflows.repair import RepairOptions
from omniscribe.core.workflows.utils import parse_page_range
from omniscribe.pipeline import OCRPipeline


def _make_tiny_b64_image() -> str:
    """Create a striped non-blank test image encoded as base64 PNG."""
    from PIL import ImageDraw

    img = Image.new("RGB", (300, 300), "white")
    draw = ImageDraw.Draw(img)
    for y in range(0, 300, 20):
        draw.rectangle([0, y, 300, y + 5], fill="black")
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return base64.b64encode(buf.getvalue()).decode()


class _StubPDF:
    def __init__(self, n_pages: int = 2) -> None:
        self.n_pages = n_pages
        self.last_pages: dict[int, Any] | None = None

    def convert_to_images(
        self, path: str, dpi: int = 150, max_image_dim: int = 1024
    ) -> dict[int, str]:
        return {i: _make_tiny_b64_image() for i in range(self.n_pages)}

    def embed_structured_text(
        self, inp: str, out: str, pages: dict[int, Any], dpi: int
    ) -> None:
        self.last_pages = dict(pages)


class _StubGroundedBackend:
    def __init__(
        self,
        *,
        n_pages: int = 2,
        failed_pages: list[int] | None = None,
    ) -> None:
        self.n_pages = n_pages
        self.failed_pages = list(failed_pages or [])
        self.calls = 0

    async def ocr_document(
        self,
        pdf_path: str,
        progress: Callable[[str, int, int, str], Awaitable[None]] | None = None,
        on_warning: Callable[[int, BaseException], Awaitable[None]] | None = None,
        *,
        pages: str | None = None,
        cancel_check: Callable[[], bool] | None = None,
        preprocessing_options: Any = None,
        on_page_complete: Any = None,
    ) -> GroundedResponse:
        _ = (pdf_path, pages, cancel_check, preprocessing_options)
        self.calls += 1
        blocks: list[GroundedBlock] = []
        for idx in range(self.n_pages):
            if idx in self.failed_pages:
                if on_warning is not None:
                    await on_warning(idx, RuntimeError(f"page {idx} failed"))
                continue
            page_blocks = [
                GroundedBlock(
                    page_index=idx,
                    bbox=[0.1, 0.1 + 0.1 * i, 0.9, 0.15 + 0.1 * i],
                    text=f"page {idx} line {i}",
                )
                for i in range(3)
            ]
            blocks.extend(page_blocks)
            if on_page_complete is not None:
                await on_page_complete(idx, page_blocks)
            if progress is not None:
                await progress("ocr", idx + 1, self.n_pages, f"Page {idx + 1}")
        return GroundedResponse(
            blocks=blocks,
            page_sizes=[(612, 792) for _ in range(self.n_pages)],
            failed_pages=list(self.failed_pages),
        )


class TestParsePageRange:
    def test_single_page(self) -> None:
        assert parse_page_range("3", 10) == [2]

    def test_range(self) -> None:
        assert parse_page_range("1-3", 10) == [0, 1, 2]

    def test_mixed(self) -> None:
        assert parse_page_range("1-3,5,7-9", 10) == [0, 1, 2, 4, 6, 7, 8]

    def test_out_of_range_clipped(self) -> None:
        assert parse_page_range("8-12", 5) == []

    def test_duplicates_collapsed(self) -> None:
        assert parse_page_range("1,1,2-3,3", 5) == [0, 1, 2]


class TestOCRPipeline:
    def test_requires_pdf_handler_and_grounded_backend(self) -> None:
        with pytest.raises(ValueError, match="pdf_handler"):
            OCRPipeline(pdf_handler=None, grounded_backend=_StubGroundedBackend())
        with pytest.raises(ValueError, match="grounded_backend"):
            OCRPipeline(pdf_handler=_StubPDF(), grounded_backend=None)

    async def test_basic_e2e(self) -> None:
        pdf = _StubPDF(n_pages=2)
        pipe = OCRPipeline(
            pdf_handler=pdf,
            grounded_backend=_StubGroundedBackend(n_pages=2),
        )

        result = await pipe.run("in.pdf", "out.pdf", concurrency=2)

        assert set(result.keys()) == {0, 1}
        assert pdf.last_pages is not None
        assert set(pdf.last_pages.keys()) == {0, 1}
        for p in pdf.last_pages.values():
            assert len(p) == 3

    async def test_progress_stages_fire(self) -> None:
        pipe = OCRPipeline(
            pdf_handler=_StubPDF(n_pages=1),
            grounded_backend=_StubGroundedBackend(n_pages=1),
        )
        stages_seen: list[str] = []

        async def cb(stage: str, cur: int, tot: int, msg: str) -> None:
            _ = (cur, tot, msg)
            stages_seen.append(stage)

        await pipe.run("in.pdf", "out.pdf", progress=cb)
        assert "ocr" in stages_seen
        assert "embed" in stages_seen

    async def test_custom_output_writer(self) -> None:
        captured: dict[str, Any] = {}

        def custom_writer(inp: str, out: str, pages: dict[int, Any], dpi: int) -> None:
            _ = (inp, out)
            captured["called"] = True
            captured["pages"] = dict(pages)
            captured["dpi"] = dpi

        pipe = OCRPipeline(
            pdf_handler=_StubPDF(n_pages=1),
            grounded_backend=_StubGroundedBackend(n_pages=1),
            output_writer=custom_writer,
        )
        await pipe.run("in.pdf", "out.pdf", dpi=250)

        assert captured.get("called") is True
        assert captured["dpi"] == 250
        assert 0 in captured["pages"]

    async def test_per_page_failure_records_last_failed_pages_and_invokes_warning(
        self,
    ) -> None:
        warnings: list[tuple[int, BaseException]] = []

        async def on_warning(page_index: int, exc: BaseException) -> None:
            warnings.append((page_index, exc))

        pdf = _StubPDF(n_pages=3)
        pipe = OCRPipeline(
            pdf_handler=pdf,
            grounded_backend=_StubGroundedBackend(n_pages=3, failed_pages=[1]),
        )

        result = await pipe.run("in.pdf", "out.pdf", on_warning=on_warning)

        assert set(result.keys()) == {0, 2}
        assert pipe.last_failed_pages == [1]
        assert len(warnings) == 1
        assert warnings[0][0] == 1

    async def test_per_page_failure_resets_between_runs(self) -> None:
        backend = _StubGroundedBackend(n_pages=1, failed_pages=[0])
        pipe = OCRPipeline(
            pdf_handler=_StubPDF(n_pages=1),
            grounded_backend=backend,
        )

        await pipe.run("in.pdf", "out-1.pdf")
        assert pipe.last_failed_pages == [0]

        backend.failed_pages = []
        await pipe.run("in.pdf", "out-2.pdf")
        assert pipe.last_failed_pages == []


class TestPipelineAclose:
    async def test_grounded_pipeline_aclose_calls_backend_aclose(self) -> None:
        backend = MagicMock()
        backend.ocr_document = AsyncMock(
            return_value=GroundedResponse(blocks=[], failed_pages=[])
        )
        backend.aclose = AsyncMock()
        pipe = OCRPipeline(
            pdf_handler=_StubPDF(n_pages=1),
            grounded_backend=backend,
        )
        await pipe.aclose()
        backend.aclose.assert_awaited_once()

    async def test_grounded_pipeline_aclose_without_backend_aclose_is_noop(
        self,
    ) -> None:
        pipe = OCRPipeline(
            pdf_handler=_StubPDF(n_pages=1),
            grounded_backend=_StubGroundedBackend(n_pages=1),
        )
        await pipe.aclose()

    async def test_pipeline_async_context_manager(self) -> None:
        backend = MagicMock()
        backend.ocr_document = AsyncMock(
            return_value=GroundedResponse(blocks=[], failed_pages=[])
        )
        backend.aclose = AsyncMock()
        async with OCRPipeline(
            pdf_handler=_StubPDF(n_pages=1),
            grounded_backend=backend,
        ) as pipe:
            assert isinstance(pipe, OCRPipeline)
        backend.aclose.assert_awaited_once()


class TestPipelineRepairPassthrough:
    async def test_grounded_run_forwards_repair_options(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        pipe = OCRPipeline(
            pdf_handler=_StubPDF(n_pages=1),
            grounded_backend=_StubGroundedBackend(n_pages=1),
        )
        captured: dict[str, Any] = {}

        async def fake_execute(*args: Any, **kwargs: Any) -> dict[int, list[str]]:
            _ = args
            captured.update(kwargs)
            return {}

        monkeypatch.setattr(pipe._engine, "execute", fake_execute)
        opts = RepairOptions(enabled=True, target=0.95)

        await pipe.run("in.pdf", "out.pdf", repair_options=opts)
        assert captured["repair_options"] is opts


class TestTextLayerRecallWiring:
    def test_pipeline_injects_enabled_text_layer_recall_by_default(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("OMNISCRIBE_TEXT_LAYER_RECALL", raising=False)
        pipe = OCRPipeline(
            pdf_handler=_StubPDF(),
            grounded_backend=_StubGroundedBackend(),
        )
        assert pipe._engine.text_layer_recall is not None
        assert pipe._engine.text_layer_recall.enabled is True

    def test_pipeline_env_kill_switch_disables_text_layer_recall(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("OMNISCRIBE_TEXT_LAYER_RECALL", "off")
        pipe = OCRPipeline(
            pdf_handler=_StubPDF(),
            grounded_backend=_StubGroundedBackend(),
        )
        assert pipe._engine.text_layer_recall is not None
        assert pipe._engine.text_layer_recall.enabled is False


class TestPackagePublicExports:
    def test_omniscribe_root_exports(self) -> None:
        import omniscribe

        for sym in omniscribe.__all__:
            assert hasattr(omniscribe, sym), f"Missing omniscribe.{sym}"

    def test_omniscribe_core_exports(self) -> None:
        import omniscribe.core

        for sym in omniscribe.core.__all__:
            assert hasattr(omniscribe.core, sym), f"Missing omniscribe.core.{sym}"

    def test_omniscribe_pipeline_exports(self) -> None:
        from omniscribe.pipeline import OCRPipeline, parse_page_range

        assert OCRPipeline is not None
        assert callable(parse_page_range)

    def test_omniscribe_ocr_quality_exports(self) -> None:
        import omniscribe.core.ocr_quality

        for sym in omniscribe.core.ocr_quality.__all__:
            assert hasattr(omniscribe.core.ocr_quality, sym), (
                f"Missing omniscribe.core.ocr_quality.{sym}"
            )
