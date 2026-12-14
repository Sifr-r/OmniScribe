"""End-to-end integration test for QualityRepairLoop wired into OCRPipeline.run()."""

from __future__ import annotations

from typing import Any

from omniscribe.core.grounded.models import GroundedBlock, GroundedResponse
from omniscribe.core.workflows.repair import RepairOptions
from omniscribe.pipeline import OCRPipeline


class _RepairableStubBackend:
    api_base = "https://api.example.com/v1"

    def __init__(self, texts: list[str], *, crop_text: str) -> None:
        self._texts = texts
        self._crop_text = crop_text
        self.crop_calls = 0

    async def ocr_document(
        self, pdf_path: str, *args: Any, **kwargs: Any
    ) -> GroundedResponse:
        _ = (pdf_path, args, kwargs)
        return GroundedResponse(
            blocks=[
                GroundedBlock(
                    page_index=0,
                    bbox=[0.1, 0.1 + 0.1 * i, 0.9, 0.15 + 0.1 * i],
                    text=text,
                )
                for i, text in enumerate(self._texts)
            ],
            page_sizes=[(1000, 1000)],
        )

    async def ocr_crop(
        self,
        pdf_path: str,
        page_idx: int,
        bbox: tuple[float, float, float, float],
        *,
        previous_text: str | None = None,
        attempt: int = 1,
    ) -> str:
        _ = (pdf_path, page_idx, bbox, previous_text, attempt)
        self.crop_calls += 1
        return self._crop_text


class _StubPDF:
    def __init__(self) -> None:
        self.embedded: dict[
            int, list[tuple[tuple[float, float, float, float], str]]
        ] = {}

    def embed_structured_text(
        self,
        inp: str,
        out: str,
        pages: dict[int, list[tuple[tuple[float, float, float, float], str]]],
        dpi: int,
    ) -> None:
        _ = (inp, out, dpi)
        self.embedded = {k: list(v) for k, v in pages.items()}


async def test_H1_OCRPipeline_runs_repair_loop_when_enabled() -> None:
    """Low-confidence blocks are re-OCRed via ocr_crop and reach the PDF."""
    pdf = _StubPDF()
    backend = _RepairableStubBackend(
        texts=[
            "x",
            "Section heading with several words here",
            "First paragraph of body text with several words.",
        ],
        crop_text="REPAIRED low confidence text",
    )

    pipe = OCRPipeline(
        pdf_handler=pdf,
        grounded_backend=backend,
    )
    repair_opts = RepairOptions(enabled=True, target=0.9, max_retries=1)
    await pipe.run("in.pdf", "out.pdf", concurrency=1, repair_options=repair_opts)

    assert backend.crop_calls == 1
    embedded = pdf.embedded[0]
    assert embedded[0][1] == "REPAIRED low confidence text"
    assert embedded[1][1] == "Section heading with several words here"
    assert embedded[2][1] == "First paragraph of body text with several words."


async def test_H1_OCRPipeline_skips_repair_when_disabled() -> None:
    """When repair_options is None, ocr_crop is never invoked."""
    pdf = _StubPDF()
    backend = _RepairableStubBackend(texts=["x", "y", "z"], crop_text="REPAIRED")

    pipe = OCRPipeline(
        pdf_handler=pdf,
        grounded_backend=backend,
    )
    await pipe.run("in.pdf", "out.pdf", concurrency=1, repair_options=None)

    embedded = pdf.embedded[0]
    assert embedded[0][1] == "x"
    assert backend.crop_calls == 0
