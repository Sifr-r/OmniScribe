"""Adaptive recovery helpers for grounded OCR VLMs.

Provides pure, unit-testable primitives used by :class:`PromptedGroundedOCR`
and :class:`GroundedEngine`:

- **Local-backend detection** (:func:`is_local_api_base`) for safe concurrency
  clamping on loopback / LAN inference servers (LM Studio, Ollama, local vLLM).
- **Blank-page detection** (:func:`is_page_non_blank`) via fast NumPy pixel
  standard deviation so empty VLM responses on ink-bearing pages trigger
  corrective retry while genuinely blank pages stay empty.
- **Overflow & truncation detection** (:func:`is_context_overflow_error`,
  :func:`is_truncated_response`) to spot context-window errors and mid-stream
  cutoffs on dense pages.
- **Overlapping horizontal band tiling** (:func:`split_page_into_tiles`,
  :func:`remap_tile_blocks`, :func:`deduplicate_tile_blocks`) to split dense
  pages into overlapping strips, remap tile-local coordinates back to full-page
  ``0..1`` space, and merge duplicate detections across overlap zones.
"""

from __future__ import annotations

import base64
import io
import ipaddress
from collections.abc import Sequence
from dataclasses import dataclass
from difflib import SequenceMatcher
from urllib.parse import urlsplit

import numpy as np
from PIL import Image

from omniscribe.core.grounded.models import GroundedBlock

#: Corrective fallback prompt used when a non-blank page yields 0 blocks or
#: unparseable output on the initial attempt.
FALLBACK_JSON_RECOVERY_PROMPT = (
    "Your previous response could not be parsed or returned no text, even "
    "though this page contains visible text. Transcribe EVERY visible line "
    "of text on this image as a raw JSON array of objects with exact shape "
    '{"bbox_2d": [x1, y1, x2, y2], "content": "<text>"} where coordinates are '
    "normalized 0-1000. Output ONLY the valid JSON array — no prose, no fences."
)

_CONTEXT_OVERFLOW_PATTERNS: tuple[str, ...] = (
    "context length",
    "context_length",
    "context size",
    "maximum context",
    "max context",
    "token limit",
    "too many tokens",
    "exceeds the context",
    "prompt is too long",
    "input is too long",
    "context window",
)


@dataclass(frozen=True, slots=True)
class PageTile:
    """One overlapping horizontal slice of a page image."""

    image_b64: str
    width: int
    height: int
    y_start: float  # normalized [0, 1] top boundary on full page
    y_end: float  # normalized [0, 1] bottom boundary on full page


def is_local_api_base(api_base: str) -> bool:
    """Return True when ``api_base`` targets a local / private LAN server.

    Local inference servers (LM Studio, Ollama, single-GPU vLLM) serialize GPU
    passes internally; fanning out concurrent page calls adds memory pressure
    and timeout risk without speeding up wall clock.
    """
    try:
        host = (urlsplit(api_base).hostname or "").strip().lower()
    except ValueError:
        return False
    if not host:
        return False
    if host in {"localhost", "host.docker.internal"} or host.endswith(".local"):
        return True
    try:
        ip = ipaddress.ip_address(host.split("%", 1)[0])
        return ip.is_loopback or ip.is_private or ip.is_link_local or ip.is_unspecified
    except ValueError:
        return False


def resolve_effective_concurrency(
    api_base: str,
    concurrency: int,
    *,
    clamp_local: bool = True,
) -> int:
    """Return bounded worker concurrency, clamping local endpoints to 1."""
    requested = max(1, int(concurrency))
    if clamp_local and is_local_api_base(api_base):
        return 1
    return requested


def is_page_non_blank(b64_image: str, *, stddev_threshold: float = 4.0) -> bool:
    """Return True when the encoded image carries meaningful visual ink/contrast."""
    try:
        raw = base64.b64decode(b64_image)
        with Image.open(io.BytesIO(raw)) as img:
            gray = np.asarray(img.convert("L"), dtype=np.float32)
        return float(np.std(gray)) > stddev_threshold
    except Exception:
        # Fail conservative: if we cannot inspect pixels, don't force a retry.
        return False


def is_context_overflow_error(exc: BaseException) -> bool:
    """Return True when ``exc`` indicates a VLM context/token-limit overflow."""
    msg = str(exc).lower()
    return any(pattern in msg for pattern in _CONTEXT_OVERFLOW_PATTERNS)


def is_truncated_response(
    raw_text: str,
    blocks: Sequence[GroundedBlock],
    *,
    max_tokens: int,
) -> bool:
    """Heuristic detecting mid-stream VLM truncation on dense pages."""
    stripped = raw_text.strip()
    if not stripped:
        return False

    # 1. Unclosed JSON array (common when Qwen/GLM/dots.ocr hits max_tokens).
    if (
        stripped.startswith("[") or stripped.startswith("```json\n[")
    ) and not stripped.rstrip("`").rstrip().endswith("]"):
        return True

    # 2. Unclosed Chandra layout div stream.
    if "data-bbox" in stripped:
        lower = stripped.lower()
        if lower.count("<div") > lower.count("</div>"):
            return True

    # 3. Output saturated token budget while leaving the lower portion of the
    # page uncovered.
    if max_tokens > 0 and len(stripped) >= int(max_tokens * 3.2) and blocks:
        max_y1 = max(b.bbox[3] for b in blocks)
        if max_y1 < 0.85:
            return True

    return False


def split_page_into_tiles(
    b64_image: str,
    *,
    num_tiles: int = 2,
    overlap: float = 0.10,
) -> list[PageTile]:
    """Split a base64 page image into ``num_tiles`` overlapping horizontal bands."""
    from omniscribe.core.pdf import VLM_JPEG_QUALITY_GROUNDED

    count = max(2, int(num_tiles))
    ov = max(0.0, min(0.25, float(overlap)))
    raw = base64.b64decode(b64_image)

    tiles: list[PageTile] = []
    with Image.open(io.BytesIO(raw)) as img:
        rgb = img.convert("RGB")
        w, h = rgb.size
        if w <= 0 or h <= 0:
            return []

        step = 1.0 / count
        for idx in range(count):
            y_start = max(0.0, idx * step - (ov / 2.0 if idx > 0 else 0.0))
            y_end = min(1.0, (idx + 1) * step + (ov / 2.0 if idx < count - 1 else 0.0))
            px_top = max(0, round(y_start * h))
            px_bottom = min(h, round(y_end * h))
            if px_bottom <= px_top:
                continue
            cropped = rgb.crop((0, px_top, w, px_bottom))
            buf = io.BytesIO()
            cropped.save(buf, format="JPEG", quality=VLM_JPEG_QUALITY_GROUNDED)
            tiles.append(
                PageTile(
                    image_b64=base64.b64encode(buf.getvalue()).decode("ascii"),
                    width=cropped.width,
                    height=cropped.height,
                    y_start=px_top / h,
                    y_end=px_bottom / h,
                )
            )
    return tiles


def remap_tile_blocks(
    blocks: Sequence[GroundedBlock], tile: PageTile
) -> list[GroundedBlock]:
    """Project tile-local ``0..1`` bounding boxes back into full-page coordinates."""
    span = tile.y_end - tile.y_start
    remapped: list[GroundedBlock] = []
    for block in blocks:
        x0, y0, x1, y1 = block.bbox
        fy0 = max(0.0, min(1.0, tile.y_start + y0 * span))
        fy1 = max(fy0, min(1.0, tile.y_start + y1 * span))
        remapped.append(
            GroundedBlock(
                bbox=[
                    max(0.0, min(1.0, x0)),
                    fy0,
                    max(0.0, min(1.0, x1)),
                    fy1,
                ],
                text=block.text,
                page_index=block.page_index,
                label=block.label,
                image_bytes=block.image_bytes,
            )
        )
    return remapped


def _bbox_iou(a: Sequence[float], b: Sequence[float]) -> float:
    ix0 = max(a[0], b[0])
    iy0 = max(a[1], b[1])
    ix1 = min(a[2], b[2])
    iy1 = min(a[3], b[3])
    if ix1 <= ix0 or iy1 <= iy0:
        return 0.0
    inter = (ix1 - ix0) * (iy1 - iy0)
    area_a = max(0.0, (a[2] - a[0]) * (a[3] - a[1]))
    area_b = max(0.0, (b[2] - b[0]) * (b[3] - b[1]))
    union = area_a + area_b - inter
    return inter / union if union > 0.0 else 0.0


def _bbox_containment(a: Sequence[float], b: Sequence[float]) -> float:
    ix0 = max(a[0], b[0])
    iy0 = max(a[1], b[1])
    ix1 = min(a[2], b[2])
    iy1 = min(a[3], b[3])
    if ix1 <= ix0 or iy1 <= iy0:
        return 0.0
    inter = (ix1 - ix0) * (iy1 - iy0)
    area_a = max(0.0, (a[2] - a[0]) * (a[3] - a[1]))
    area_b = max(0.0, (b[2] - b[0]) * (b[3] - b[1]))
    smaller = min(area_a, area_b)
    return inter / smaller if smaller > 0.0 else 0.0


def _texts_match_duplicate(text_a: str, text_b: str, threshold: float) -> bool:
    norm_a = " ".join(text_a.lower().split())
    norm_b = " ".join(text_b.lower().split())
    if not norm_a or not norm_b:
        return norm_a == norm_b
    if norm_a == norm_b or norm_a in norm_b or norm_b in norm_a:
        return True
    return SequenceMatcher(None, norm_a, norm_b).ratio() >= threshold


def deduplicate_tile_blocks(
    blocks: Sequence[GroundedBlock],
    *,
    iou_threshold: float = 0.5,
    containment_threshold: float = 0.75,
    text_similarity_threshold: float = 0.8,
) -> list[GroundedBlock]:
    """Remove duplicate blocks produced in overlapping tile seams.

    Preserves reading order and keeps the richer (longer-text) block whenever
    two blocks substantially overlap in both geometry and text.
    """
    kept: list[GroundedBlock] = []
    for candidate in blocks:
        matched_idx: int | None = None
        for idx, existing in enumerate(kept):
            if existing.page_index != candidate.page_index:
                continue
            iou = _bbox_iou(existing.bbox, candidate.bbox)
            containment = _bbox_containment(existing.bbox, candidate.bbox)
            if iou < iou_threshold and containment < containment_threshold:
                continue
            if _texts_match_duplicate(
                existing.text, candidate.text, text_similarity_threshold
            ):
                matched_idx = idx
                break
        if matched_idx is None:
            kept.append(candidate)
        elif len(candidate.text.strip()) > len(kept[matched_idx].text.strip()):
            kept[matched_idx] = candidate
    return kept


__all__ = [
    "FALLBACK_JSON_RECOVERY_PROMPT",
    "PageTile",
    "deduplicate_tile_blocks",
    "is_context_overflow_error",
    "is_local_api_base",
    "is_page_non_blank",
    "is_truncated_response",
    "remap_tile_blocks",
    "resolve_effective_concurrency",
    "split_page_into_tiles",
]
