from __future__ import annotations

import math
import re
from collections.abc import Sequence

from omniscribe.core.pdf.page_range import (
    parse_page_range_with_total as parse_page_range,
)

__all__ = [
    "WELL_FORMED_CONFIDENCE",
    "_estimate_confidence",
    "_normalize_for_dedup",
    "parse_page_range",
    "validate_bbox_coordinates",
]


# Confidence awarded to well-formed OCR output (multiple words, mostly
# alphabetic). Deliberately above the default quality-loop target (0.98)
# so healthy blocks are never repair candidates; noisy text lands in the
# 0.85 band below it. See spec §3.2.
WELL_FORMED_CONFIDENCE = 0.99

_NUMERIC_EXPR_PATTERN = re.compile(r"^[\d\s.,:/\-+$€£%()#№]+$")


def _is_nospace_script_char(ch: str) -> bool:
    """Return True for CJK/Kana/SE-Asian scripts written without spaces."""
    code = ord(ch)
    return (
        0x3040 <= code <= 0x30FF  # Hiragana & Katakana
        or 0x3400 <= code <= 0x4DBF  # CJK Unified Ideographs Extension A
        or 0x4E00 <= code <= 0x9FFF  # CJK Unified Ideographs
        or 0x0E00 <= code <= 0x0E7F  # Thai
        or 0x0E80 <= code <= 0x0EFF  # Lao
        or 0x1000 <= code <= 0x109F  # Myanmar
        or 0x1780 <= code <= 0x17FF  # Khmer
    )


def validate_bbox_coordinates(
    bbox: Sequence[float],
    *,
    clamp: bool = True,
) -> tuple[float, float, float, float]:
    """Validate and optionally clamp a 4-element normalized bounding box [x0, y0, x1, y1].

    Ensures coordinates are 4 finite numbers, ordered such that x0 <= x1 and y0 <= y1.
    If ``clamp`` is True (default), coordinates are bounded to the [0.0, 1.0] interval.
    """
    if len(bbox) != 4:
        raise ValueError(f"Expected 4 coordinate values for bbox, got {len(bbox)}")
    try:
        x0, y0, x1, y1 = float(bbox[0]), float(bbox[1]), float(bbox[2]), float(bbox[3])
    except (ValueError, TypeError) as exc:
        raise ValueError(f"BBox coordinates must be real numbers, got {bbox}") from exc

    if any(math.isnan(c) or math.isinf(c) for c in (x0, y0, x1, y1)):
        raise ValueError(
            f"BBox coordinates must be finite numbers, got {(x0, y0, x1, y1)}"
        )

    if clamp:
        x0 = max(0.0, min(1.0, x0))
        y0 = max(0.0, min(1.0, y0))
        x1 = max(0.0, min(1.0, x1))
        y1 = max(0.0, min(1.0, y1))

    if x0 > x1:
        x0, x1 = x1, x0
    if y0 > y1:
        y0, y1 = y1, y0

    return (x0, y0, x1, y1)


def _estimate_confidence(text: str) -> float:
    """Cheap confidence proxy for OCR output.

    Returns a value in [0, 1] based on text quality signals:
    - empty / whitespace => 0.0
    - valid numeric / date / currency / phone / punctuation expressions => 0.99
    - no alphabetic characters at all => 0.3
    - 3+ words that are mostly alphabetic => 0.99 (clears the default
      0.98 quality target so healthy text is not re-OCRed)
    - 3+ words with heavy digit/punctuation noise => 0.85
    - 1-2 words with enough alpha => 0.7
    - anything else => 0.4
    """
    if not text or not text.strip():
        return 0.0
    stripped = text.strip()
    alpha = sum(1 for c in stripped if c.isalpha())
    if alpha == 0:
        if _NUMERIC_EXPR_PATTERN.match(stripped):
            return WELL_FORMED_CONFIDENCE
        return 0.3
    words = stripped.split()
    nospace_chars = sum(1 for c in stripped if _is_nospace_script_char(c))
    if len(words) >= 3 or nospace_chars >= 6:
        return WELL_FORMED_CONFIDENCE if alpha / len(stripped) >= 0.6 else 0.85
    if len(words) >= 1 and alpha >= 3:
        return 0.7
    return 0.4


def _normalize_for_dedup(text: str) -> str:
    return " ".join(text.lower().split())
