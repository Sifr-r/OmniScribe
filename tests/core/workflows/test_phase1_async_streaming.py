"""
Unit tests for streaming rasterization (convert_generator and convert_batches).
"""

from __future__ import annotations

from pathlib import Path

import pytest
from PIL import Image

from omniscribe.core.pdf import PDFHandler
from omniscribe.core.pdf.rasterizer import convert_batches, convert_generator


@pytest.fixture
def pdf_handler() -> PDFHandler:
    return PDFHandler()


def test_convert_generator_streams_pages(example_pdfs: dict[str, Path]) -> None:
    input_pdf = str(example_pdfs["digital.pdf"])
    gen = convert_generator(input_pdf, dpi=150, max_image_dim=512)

    item = next(gen)
    assert isinstance(item, tuple)
    assert len(item) == 3
    page_num, img, b64_str = item

    assert page_num == 0
    assert isinstance(img, Image.Image)
    assert isinstance(b64_str, str) and len(b64_str) > 100


def test_convert_generator_filters_pages(example_pdfs: dict[str, Path]) -> None:
    input_pdf = str(example_pdfs["hybrid.pdf"])
    pages = list(convert_generator(input_pdf, dpi=150, pages="1"))
    assert len(pages) == 1
    assert pages[0][0] == 0


def test_convert_generator_input_validation() -> None:
    with pytest.raises(ValueError, match="dpi must be greater than 0"):
        list(convert_generator("dummy.pdf", dpi=0))

    with pytest.raises(ValueError, match="Source file path cannot be empty"):
        list(convert_generator(""))

    with pytest.raises(ValueError, match="Source bytes cannot be empty"):
        list(convert_generator(b""))


def test_pdf_handler_convert_and_generator(
    pdf_handler: PDFHandler, example_pdfs: dict[str, Path]
) -> None:
    input_pdf = str(example_pdfs["digital.pdf"])
    gen_items = list(pdf_handler.convert_generator(input_pdf, dpi=150))
    dict_items = pdf_handler.convert(input_pdf, dpi=150)

    assert len(gen_items) == len(dict_items)
    for page_num, _img, b64_str in gen_items:
        assert dict_items[page_num] == b64_str


def test_convert_batches_yields_bounded_batches(example_pdfs: dict[str, Path]) -> None:
    """Every batch has at most ``batch_size`` items."""
    input_pdf = str(example_pdfs["digital.pdf"])
    batches = list(convert_batches(input_pdf, batch_size=2, dpi=150, max_image_dim=256))
    assert batches, "expected at least one batch"
    for batch in batches[:-1]:
        assert len(batch) <= 2
        assert len(batch) >= 1


def test_convert_batches_last_batch_may_be_smaller(
    example_pdfs: dict[str, Path],
) -> None:
    """The last batch may be shorter than ``batch_size``."""
    import pymupdf as fitz

    input_pdf = str(example_pdfs["digital.pdf"])
    with fitz.open(input_pdf) as doc:
        total_pages = len(doc)

    batch_size = total_pages + 1
    batches = list(
        convert_batches(input_pdf, batch_size=batch_size, dpi=150, max_image_dim=256)
    )
    assert len(batches) == 1
    assert len(batches[0]) == total_pages
    assert len(batches[0]) < batch_size


def test_convert_batches_flattens_to_full_page_set(
    example_pdfs: dict[str, Path],
) -> None:
    """Concatenating every batch reproduces the full page order with no gaps."""
    import pymupdf as fitz

    input_pdf = str(example_pdfs["digital.pdf"])
    with fitz.open(input_pdf) as doc:
        total_pages = len(doc)

    seen: list[int] = []
    for batch in convert_batches(input_pdf, batch_size=3, dpi=150, max_image_dim=256):
        for page_num, _img, b64_str in batch:
            seen.append(page_num)
            assert isinstance(b64_str, str) and len(b64_str) > 100

    assert seen == list(range(total_pages))


def test_convert_batches_respects_pages_filter(example_pdfs: dict[str, Path]) -> None:
    """``pages=`` filters the same way as ``convert_generator``."""
    input_pdf = str(example_pdfs["hybrid.pdf"])
    pages = list(
        convert_batches(input_pdf, batch_size=10, dpi=150, pages="1", max_image_dim=256)
    )
    flat = [item[0] for batch in pages for item in batch]
    assert flat == [0]


def test_convert_batches_input_validation() -> None:
    """Non-positive ``batch_size`` raises immediately."""
    with pytest.raises(ValueError, match="batch_size must be a positive integer"):
        next(convert_batches("dummy.pdf", batch_size=0))

    with pytest.raises(ValueError, match="batch_size must be a positive integer"):
        next(convert_batches("dummy.pdf", batch_size=-3))

    with pytest.raises(ValueError, match="batch_size must be a positive integer"):
        next(convert_batches("dummy.pdf", batch_size=1.5))  # type: ignore[arg-type]


def test_convert_batches_propagates_source_validation() -> None:
    """Empty source paths / bytes still raise the same ValueError as before."""
    with pytest.raises(ValueError, match="Source file path cannot be empty"):
        next(convert_batches("", batch_size=1))

    with pytest.raises(ValueError, match="Source bytes cannot be empty"):
        next(convert_batches(b"", batch_size=1))

    with pytest.raises(ValueError, match="dpi must be greater than 0"):
        next(convert_batches("dummy.pdf", batch_size=1, dpi=0))


def test_pdf_handler_convert_batches_delegates_to_rasterizer(
    pdf_handler: PDFHandler, example_pdfs: dict[str, Path]
) -> None:
    """``PDFHandler.convert_batches`` mirrors the rasterizer output."""
    input_pdf = str(example_pdfs["digital.pdf"])
    handler_batches = list(
        pdf_handler.convert_batches(input_pdf, batch_size=3, dpi=150)
    )
    module_batches = list(convert_batches(input_pdf, batch_size=3, dpi=150))
    assert len(handler_batches) == len(module_batches)
    for hb, mb in zip(handler_batches, module_batches, strict=True):
        for (hp, _hi, hb64), (mp, _mi, mb64) in zip(hb, mb, strict=True):
            assert hp == mp
            assert hb64 == mb64


def test_convert_batches_handles_image_input(tmp_path: Path) -> None:
    """Raw image inputs (no PDF header) flow through the batched path."""
    from PIL import Image as PILImage

    img = PILImage.new("RGB", (200, 200), "white")
    src = tmp_path / "scan.png"
    img.save(src, format="PNG")

    batches = list(convert_batches(str(src), batch_size=4, max_image_dim=128))
    flat = [item[0] for batch in batches for item in batch]
    assert flat == [0]
    for batch in batches:
        assert len(batch) == 1
        page_num, rendered, b64 = batch[0]
        assert page_num == 0
        assert isinstance(rendered, PILImage.Image)
        assert isinstance(b64, str) and len(b64) > 100


@pytest.mark.slow
def test_convert_batches_peak_memory_is_bounded_by_batch_size(
    example_pdfs: dict[str, Path],
) -> None:
    import tracemalloc

    from omniscribe.core.pdf.rasterizer import convert

    input_pdf = str(example_pdfs["digital.pdf"])

    tracemalloc.start()
    eager_dict = convert(input_pdf, dpi=150, max_image_dim=512)
    eager_snapshot = tracemalloc.take_snapshot()
    eager_peak = sum(stat.size for stat in eager_snapshot.statistics("filename"))
    del eager_dict

    tracemalloc.start()
    batched: list[list[tuple[int, object, str]]] = []
    for batch in convert_batches(input_pdf, batch_size=1, dpi=150, max_image_dim=512):
        batched.append(batch)  # type: ignore[arg-type]
    batched_snapshot = tracemalloc.take_snapshot()
    batched_peak = sum(stat.size for stat in batched_snapshot.statistics("filename"))
    del batched

    assert batched_peak <= eager_peak * 4
