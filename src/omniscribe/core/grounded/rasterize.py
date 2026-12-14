"""Synchronous PDF/image → JPEG page rasterization for grounded backends.

The :func:`_rasterize_to_jpeg_pages` helper is shared by every grounded
backend that wants to call the VLM on JPEG bytes (rather than the raw PDF).
It is intentionally *blocking* — callers MUST run it via
``asyncio.to_thread`` so the event loop doesn't stall on
``fitz.open`` / ``get_pixmap`` / ``PIL.thumbnail``.
"""

from __future__ import annotations

import base64
import io


def _rasterize_to_jpeg_pages(
    path: str,
    max_image_dim: int,
    dpi: int,
    pages: str | None = None,
) -> list[tuple[str, int, int]]:
    """Return JPEG-encoded pages as ``(base64_str, width, height)``.

    PDF pages are rendered at an effective DPI capped for ``max_image_dim``;
    image inputs are decoded and walked frame-by-frame (with EXIF orientation
    applied for single-frame images). When ``pages`` is supplied, only the
    selected 1-based pages are rasterized while unselected slots hold
    ``("", 0, 0)`` placeholders so indices stay aligned with 0-based page
    numbers.

    Callers MUST run this on a worker thread:
        ``page_imgs = await asyncio.to_thread(
            _rasterize_to_jpeg_pages, path, max_dim, dpi,
        )``
    """
    import pymupdf as fitz
    from PIL import Image, ImageOps, ImageSequence

    from omniscribe.core.pdf import (
        VLM_JPEG_QUALITY_GROUNDED,
        _is_image_path,
    )
    from omniscribe.core.pdf.page_range import parse_page_range_with_total
    from omniscribe.core.pdf.rasterizer import _check_page_cap, _effective_dpi

    page_imgs: list[tuple[str, int, int]] = []
    pages_spec = pages.strip() if pages and pages.strip() else None

    def _emit(img: Image.Image) -> None:
        img = img.convert("RGB")
        img.thumbnail((max_image_dim, max_image_dim))
        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=VLM_JPEG_QUALITY_GROUNDED)
        page_imgs.append(
            (base64.b64encode(buf.getvalue()).decode(), img.width, img.height)
        )

    if _is_image_path(path):
        with Image.open(path) as src:
            total_frames = getattr(src, "n_frames", 1)
            selected_indices = (
                set(parse_page_range_with_total(pages_spec, total_frames))
                if pages_spec is not None
                else None
            )
            # Audit P2-9: same hard page-count cap as the hybrid rasterizer.
            _check_page_cap(
                len(selected_indices) if selected_indices is not None else total_frames
            )
            if total_frames == 1:
                if selected_indices is not None and 0 not in selected_indices:
                    page_imgs.append(("", 0, 0))
                else:
                    try:
                        frame_img = ImageOps.exif_transpose(src)
                    except Exception:
                        frame_img = src.copy()
                    _emit(frame_img)
            else:
                for page_num, frame in enumerate(ImageSequence.Iterator(src)):
                    if (
                        selected_indices is not None
                        and page_num not in selected_indices
                    ):
                        page_imgs.append(("", 0, 0))
                        continue
                    _emit(frame.copy())
    else:
        doc = fitz.open(path)
        try:
            total_pages = len(doc)
            selected_indices = (
                set(parse_page_range_with_total(pages_spec, total_pages))
                if pages_spec is not None
                else None
            )
            # Audit P2-9: same hard page-count cap as the hybrid rasterizer.
            _check_page_cap(
                len(selected_indices) if selected_indices is not None else total_pages
            )
            for page_num in range(total_pages):
                if selected_indices is not None and page_num not in selected_indices:
                    page_imgs.append(("", 0, 0))
                    continue
                page = doc[page_num]
                effective_dpi = _effective_dpi(
                    page.rect.width, page.rect.height, dpi, max_image_dim
                )
                pix = page.get_pixmap(dpi=effective_dpi)
                # Performance: avoid JPEG encode/decode before _emit writes the
                # final thumbnail JPEG. Direct pixmap conversion saves ~63-75ms/page.
                _emit(Image.frombytes("RGB", (pix.width, pix.height), pix.samples))
        finally:
            doc.close()

    return page_imgs


__all__ = ["_rasterize_to_jpeg_pages"]
