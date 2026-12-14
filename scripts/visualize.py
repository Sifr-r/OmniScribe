#!/usr/bin/env python3
"""Bounding-box visualization CLI for grounded OCR debugging.

Draws normalized grounded VLM bounding boxes and labels over the first page of
a PDF or image so operators can visually inspect box alignment and reading order.

Usage:
    uv run python scripts/visualize.py grounded examples/digital.pdf out.png
    uv run python scripts/visualize.py grounded examples/hybrid.pdf out.png --model datalab-to/chandra-ocr-2
"""

from __future__ import annotations

import argparse
import asyncio
import io
import os
from pathlib import Path

from _common import setup_sys_path

setup_sys_path()


def _draw_boxes(
    draw, boxes, width: int, height: int, *, outline: str = "red", line_width: int = 2
) -> None:
    """Draw normalized ``[nx0, ny0, nx1, ny1]`` boxes scaled to image dims."""
    for nx0, ny0, nx1, ny1 in boxes:
        draw.rectangle(
            [nx0 * width, ny0 * height, nx1 * width, ny1 * height],
            outline=outline,
            width=line_width,
        )


def cmd_grounded(args: argparse.Namespace) -> None:
    """Run grounded VLM OCR on the first page and save an annotated PNG."""
    import pymupdf as fitz
    from PIL import Image, ImageDraw

    from omniscribe.core.grounded import PromptedGroundedOCR

    input_path = Path(args.input_path)
    if not input_path.exists():
        raise SystemExit(f"File not found: {input_path}")

    async def _run():
        backend = PromptedGroundedOCR(
            api_base=args.api_base,
            model=args.model,
            profile=args.profile,
            dpi=args.dpi,
            max_image_dim=args.max_image_dim,
        )
        try:
            return await backend.ocr_document(str(input_path), pages="1")
        finally:
            await backend.aclose()

    response = asyncio.run(_run())
    if input_path.suffix.lower() == ".pdf":
        with fitz.open(str(input_path)) as doc:
            pix = doc[0].get_pixmap(dpi=args.dpi)
            img = Image.open(io.BytesIO(pix.tobytes("png"))).convert("RGB")
    else:
        img = Image.open(str(input_path)).convert("RGB")

    draw = ImageDraw.Draw(img)
    _draw_boxes(draw, [b.bbox for b in response.blocks], img.width, img.height)
    output_path = Path(args.output_path)
    img.save(str(output_path))
    print(f"Saved {len(response.blocks)} grounded boxes to {output_path}")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Visualize grounded VLM OCR bounding boxes."
    )
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser("grounded", help="Overlay grounded VLM boxes on page 1.")
    p.add_argument("input_path", help="Input PDF or image file")
    p.add_argument("output_path", help="Destination PNG file")
    p.add_argument(
        "--api-base",
        default=os.getenv("LLM_API_BASE", "http://localhost:1234/v1"),
    )
    p.add_argument(
        "--model",
        default=os.getenv("LLM_MODEL", "datalab-to/chandra-ocr-2"),
    )
    p.add_argument("--profile", default=None)
    p.add_argument("--dpi", type=int, default=150)
    p.add_argument("--max-image-dim", type=int, default=1024)
    p.set_defaults(func=cmd_grounded)
    return parser


def main() -> None:
    args = build_parser().parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
