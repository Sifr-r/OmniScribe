#!/usr/bin/env python3
"""
Confidence evaluation for single-image inputs using the grounded VLM pipeline.

Usage:
    uv run scripts/confidence_image.py
    uv run scripts/confidence_image.py --image examples/image.avif
    uv run scripts/confidence_image.py --models datalab-to/chandra-ocr-2,zai-org/GLM-OCR
"""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
from pathlib import Path

os.environ.setdefault("TQDM_DISABLE", "1")
sys.stdout.reconfigure(encoding="utf-8")  # type: ignore[union-attr]

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from rich.console import Console
from rich.table import Table

from omniscribe import PromptedGroundedOCR
from omniscribe.confidence_eval import (
    ConfidenceReport,
    compute_report,
    load_ground_truth,
)
from omniscribe.config import DEFAULT_GROUNDED_MODEL


async def run_grounded(
    image: Path, api_base: str, model: str, max_dim: int, profile: str | None = None
) -> list[tuple[list[float], str]]:
    backend = PromptedGroundedOCR(
        api_base=api_base,
        model=model,
        max_image_dim=max_dim,
        max_tokens=8192,
        profile=profile,
    )
    try:
        response = await backend.ocr_document(str(image))
        return [(b.bbox, b.text) for b in response.blocks]
    finally:
        await backend.aclose()


async def main_async(args: argparse.Namespace) -> None:
    console = Console()
    image = Path(args.image)
    gt = load_ground_truth(Path(args.ground_truth))
    models = [m.strip() for m in args.models.split(",") if m.strip()]

    table = Table(title=f"Grounded Image OCR Confidence ({image.name})")
    table.add_column("Model")
    table.add_column("GT", justify="right")
    table.add_column("Pred", justify="right")
    table.add_column("Matched", justify="right")
    table.add_column("Recall", justify="right")
    table.add_column("Avg IoU", justify="right")
    table.add_column("Avg TextSim", justify="right")

    for model in models:
        blocks = await run_grounded(
            image, args.api_base, model, args.max_dim, profile=args.profile
        )
        report: ConfidenceReport = compute_report(
            image.name, gt, blocks, iou_threshold=args.iou_threshold
        )
        table.add_row(
            model,
            str(report.gt_count),
            str(report.pipeline_count),
            str(len(report.matched)),
            f"{report.block_recall:.2f}",
            f"{report.avg_iou:.2f}",
            f"{report.avg_text_similarity:.2f}",
        )

    console.print(table)


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Evaluate grounded OCR VLM models on a single image."
    )
    parser.add_argument("--image", default=str(ROOT / "examples" / "image.avif"))
    parser.add_argument(
        "--ground-truth",
        default=str(ROOT / "tests" / "fixtures" / "ground_truth_image.json"),
    )
    parser.add_argument("--api-base", default="http://localhost:1234/v1")
    parser.add_argument("--models", default=DEFAULT_GROUNDED_MODEL)
    parser.add_argument("--profile", default=None)
    parser.add_argument("--max-dim", type=int, default=1024)
    parser.add_argument("--iou-threshold", type=float, default=0.3)
    asyncio.run(main_async(parser.parse_args()))


if __name__ == "__main__":
    main()
