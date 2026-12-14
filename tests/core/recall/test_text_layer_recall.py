"""Unit tests for the PDF text-layer recall source (``core/recall/text_layer.py``).

These tests build real one/two-line PDFs with PyMuPDF so extraction,
normalization, dedup, caps, and GroundedEngine repair-loop verification are
exercised against genuine ``get_text("words")`` output.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pymupdf as fitz
import pytest

from omniscribe.core.grounded.models import GroundedBlock, GroundedResponse
from omniscribe.core.recall.text_layer import (
    PdfTextLayerRecall,
    TextLayerRecallOptions,
)
from omniscribe.core.workflows.grounded import GroundedEngine
from omniscribe.core.workflows.repair import RepairOptions

# Page geometry for the fixture PDFs: US Letter in points. Line ``i`` sits
# with its baseline at ``100 + 40*i`` pt, so normalized centers land near
# (100 + 40*i) / 792 — stable anchors for the assertions below.
_PAGE_W, _PAGE_H = 612.0, 792.0


def _build_pdf(tmp_path: Path, pages: list[list[str]]) -> Path:
    """Create a PDF with one text line per entry at a predictable position."""
    doc = fitz.open()
    for lines in pages:
        page = doc.new_page(width=_PAGE_W, height=_PAGE_H)
        for i, text in enumerate(lines):
            page.insert_text((72.0, 100.0 + 40.0 * i), text, fontsize=12)
    pdf_path = tmp_path / "sample.pdf"
    doc.save(str(pdf_path))
    doc.close()
    return pdf_path


class TestOpenAndLifecycle:
    def test_open_returns_true_for_pdf(self, tmp_path: Path) -> None:
        pdf = _build_pdf(tmp_path, [["Hello world line"]])
        src = PdfTextLayerRecall()
        assert src.open(str(pdf)) is True
        src.close()

    def test_non_pdf_input_is_a_noop(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        src = PdfTextLayerRecall()
        with caplog.at_level("DEBUG", logger="omniscribe.core.recall.text_layer"):
            assert src.open(str(tmp_path / "scan.png")) is False
        assert any(
            "Text-layer recall skipping non-PDF input" in r.getMessage()
            for r in caplog.records
        )
        assert src.supplement(0, []) == []
        src.close()  # close without open must be safe

    def test_missing_pdf_fails_open(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        src = PdfTextLayerRecall()
        with caplog.at_level("DEBUG", logger="omniscribe.core.recall.text_layer"):
            assert src.open(str(tmp_path / "does-not-exist.pdf")) is False
        assert any(
            "Text-layer recall skipping non-PDF input" in r.getMessage()
            for r in caplog.records
        )
        assert src.supplement(0, []) == []

    def test_corrupt_pdf_fails_open_and_logs_debug(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        corrupt = tmp_path / "corrupt.pdf"
        corrupt.write_bytes(b"not a valid pdf content")
        src = PdfTextLayerRecall()
        with caplog.at_level("DEBUG", logger="omniscribe.core.recall.text_layer"):
            assert src.open(str(corrupt)) is False
        assert any(
            "Text-layer recall skipping non-PDF input" in r.getMessage()
            for r in caplog.records
        )
        assert src.supplement(0, []) == []

    def test_disabled_options_skip_everything(self, tmp_path: Path) -> None:
        pdf = _build_pdf(tmp_path, [["Hello world line"]])
        src = PdfTextLayerRecall(TextLayerRecallOptions(enabled=False))
        assert src.enabled is False
        assert src.open(str(pdf)) is False
        assert src.supplement(0, []) == []

    def test_supplement_before_open_returns_empty(self) -> None:
        src = PdfTextLayerRecall()
        assert src.supplement(0, []) == []

    def test_supplement_returns_empty_for_unopened_source(self) -> None:
        source = PdfTextLayerRecall()
        assert source.supplement(0, []) == []

    def test_supplement_inner_returns_empty_for_unopened_source(self) -> None:
        source = PdfTextLayerRecall()
        assert source._supplement_inner(0, []) == []

    def test_close_is_idempotent(self, tmp_path: Path) -> None:
        pdf = _build_pdf(tmp_path, [["Hello world line"]])
        src = PdfTextLayerRecall()
        src.open(str(pdf))
        src.close()
        src.close()

    def test_out_of_range_pages_return_empty(self, tmp_path: Path) -> None:
        pdf = _build_pdf(tmp_path, [["Hello world line"]])
        src = PdfTextLayerRecall()
        src.open(str(pdf))
        try:
            assert src.supplement(3, []) == []
            assert src.supplement(-1, []) == []
        finally:
            src.close()


class TestKillSwitchEnv:
    @pytest.mark.parametrize(
        "value",
        [
            "0",
            "false",
            "no",
            "off",
            "n",
            "disabled",
            "FALSE",
            " Off ",
            "N",
            " Disabled ",
        ],
    )
    def test_disable_values(self, value: str, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("OMNISCRIBE_TEXT_LAYER_RECALL", value)
        assert TextLayerRecallOptions.from_env().enabled is False

    @pytest.mark.parametrize("value", ["", "1", "true", "yes", "on", "bogus"])
    def test_unset_and_truthy_values_stay_enabled(
        self, value: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("OMNISCRIBE_TEXT_LAYER_RECALL", value)
        assert TextLayerRecallOptions.from_env().enabled is True

    def test_unset_env_defaults_on(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("OMNISCRIBE_TEXT_LAYER_RECALL", raising=False)
        assert TextLayerRecallOptions.from_env().enabled is True


def test_recall_constants_promoted_and_consistent() -> None:
    from omniscribe.core.recall import (
        MAX_RECALL_BOXES_PER_PAGE,
        STRADDLE_MIN_OVERLAP,
    )
    from omniscribe.core.recall.text_layer import (
        _MAX_TEXT_LAYER_BOXES_PER_PAGE,
        _STRADDLE_MIN_OVERLAP,
    )
    from omniscribe.utils.env import DISABLE_STRINGS

    assert _STRADDLE_MIN_OVERLAP == STRADDLE_MIN_OVERLAP == 0.15
    assert _MAX_TEXT_LAYER_BOXES_PER_PAGE == MAX_RECALL_BOXES_PER_PAGE == 10
    assert "0" in DISABLE_STRINGS
    assert "disabled" in DISABLE_STRINGS


class TestSupplement:
    def test_recovers_line_not_covered_by_existing_boxes(self, tmp_path: Path) -> None:
        pdf = _build_pdf(tmp_path, [["First line of text", "Second line of text"]])
        src = PdfTextLayerRecall()
        src.open(str(pdf))
        try:
            extras = src.supplement(0, [(0.05, 0.10, 0.95, 0.145)])
        finally:
            src.close()
        assert len(extras) == 1
        x0, y0, x1, y1 = extras[0]
        assert 0.0 <= x0 < x1 <= 1.0
        assert 0.0 <= y0 < y1 <= 1.0
        assert 0.14 < (y0 + y1) / 2 < 0.20

    def test_covered_lines_are_deduped(self, tmp_path: Path) -> None:
        pdf = _build_pdf(tmp_path, [["Only line on page"]])
        src = PdfTextLayerRecall()
        src.open(str(pdf))
        try:
            extras = src.supplement(0, [(0.05, 0.05, 0.95, 0.20)])
        finally:
            src.close()
        assert extras == []
        assert src.candidates_dropped == 1

    def test_page_without_text_layer_yields_nothing(self, tmp_path: Path) -> None:
        doc = fitz.open()
        doc.new_page(width=_PAGE_W, height=_PAGE_H)
        pdf_path = tmp_path / "blank.pdf"
        doc.save(str(pdf_path))
        doc.close()
        src = PdfTextLayerRecall()
        src.open(str(pdf_path))
        try:
            assert src.supplement(0, []) == []
        finally:
            src.close()

    def test_multiword_line_merges_into_union_box(self, tmp_path: Path) -> None:
        pdf = _build_pdf(tmp_path, [["hello wide world of words"]])
        src = PdfTextLayerRecall()
        src.open(str(pdf))
        try:
            extras = src.supplement(0, [])
        finally:
            src.close()
        assert len(extras) == 1
        x0, _y0, x1, _y1 = extras[0]
        assert x1 - x0 > 0.18

    def test_cap_bounds_boxes_per_page(self, tmp_path: Path) -> None:
        lines = [f"Text line number {i} here" for i in range(15)]
        pdf = _build_pdf(tmp_path, [lines])
        src = PdfTextLayerRecall()
        src.open(str(pdf))
        try:
            extras = src.supplement(0, [])
        finally:
            src.close()
        assert len(extras) == 10
        assert src.candidates_dropped == 5

    def test_straddle_guard_rejects_line_spanning_two_boxes(
        self, tmp_path: Path
    ) -> None:
        pdf = _build_pdf(
            tmp_path, [["A rather long line of text spanning across the page"]]
        )
        src = PdfTextLayerRecall()
        src.open(str(pdf))
        try:
            extras = src.supplement(
                0, [(0.05, 0.10, 0.35, 0.16), (0.35, 0.10, 0.95, 0.16)]
            )
        finally:
            src.close()
        assert extras == []

    def test_candidates_dropped_is_cumulative(self, tmp_path: Path) -> None:
        pdf = _build_pdf(tmp_path, [["First line of text", "Second line of text"]])
        src = PdfTextLayerRecall()
        src.open(str(pdf))
        try:
            src.supplement(0, [(0.05, 0.10, 0.95, 0.145)])
            src.supplement(0, [])
        finally:
            src.close()
        assert src.candidates_dropped == 1


class TestGroundedTextLayerVerification:
    """GroundedEngine extracts embedded PDF text and feeds it into QualityRepairLoop."""

    async def test_grounded_engine_passes_embedded_layer_text_to_repair_loop(
        self, tmp_path: Path
    ) -> None:
        pdf = _build_pdf(tmp_path, [["Quarterly financial report for 2026"]])
        crop_calls: list[tuple[int, str | None]] = []

        class _RepairableStubBackend:
            api_base = "https://api.example.com/v1"

            async def ocr_document(
                self, pdf_path: str, *args: Any, **kwargs: Any
            ) -> GroundedResponse:
                _ = (pdf_path, args, kwargs)
                # Fluent hallucination that disagrees completely with the embedded PDF text layer.
                return GroundedResponse(
                    blocks=[
                        GroundedBlock(
                            page_index=0,
                            bbox=[0.1, 0.1, 0.9, 0.2],
                            text="Completely unrelated hallucinated sentence about bananas",
                            label="text",
                        )
                    ],
                    page_sizes=[(612, 792)],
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
                _ = (pdf_path, bbox, attempt)
                crop_calls.append((page_idx, previous_text))
                return "Quarterly financial report for 2026"

        written: dict[int, Any] = {}
        engine = GroundedEngine(
            grounded_backend=_RepairableStubBackend(),
            output_writer=lambda inp, out, pages, dpi: written.update(pages),
            text_layer_recall=PdfTextLayerRecall(),
        )
        result = await engine.execute(
            str(pdf),
            str(tmp_path / "out.pdf"),
            repair_options=RepairOptions(enabled=True, target=0.95, max_retries=1),
        )
        assert crop_calls, "embedded layer text mismatch should trigger repair re-OCR"
        assert result[0] == ["Quarterly financial report for 2026"]
