"""Multi-protocol parsers + coordinate normalization for grounded OCR responses.

Supported response grammars:

- :func:`parse_chandra_html` — Datalab Chandra OCR 2 ``<div data-bbox="..."
  data-label="...">`` HTML layout blocks (0-1000 grid).
- :func:`parse_deepseek_grounding` — DeepSeek-OCR / DeepSeek-OCR-2
  ``<|ref|>label<|/ref|><|det|>[[x1, y1, x2, y2]]<|/det|>`` tags (0-999 grid).
- :func:`parse_lighton_grounding` — LightOnOCR-2 ``![label](x1,y1,x2,y2)``
  markdown grounding tags (0-1000 grid).
- :func:`parse_paddle_grounding` — PaddleOCR-VL ``<|LOC_nnn|>`` location
  tokens or structured JSON blocks (0-1000 grid).
- :func:`parse_glm_layout_details` — GLM-OCR / vLLM ``layout_details``
  block list, either flat or nested per page.
- :func:`_parse_grounded_json` — generic JSON-array / keyed-dict parser used by
  Qwen2.5-VL, Qwen3-VL, dots.ocr, GLM-OCR, and OpenAI-compatible VLMs.
- :func:`parse_grounded_output` — profile-aware dispatcher with cross-format
  auto-detection fallback.
"""

from __future__ import annotations

import html
import json
import logging
import math
import re
from collections.abc import Sequence
from html.parser import HTMLParser
from typing import Any

from omniscribe.core.grounded.models import (
    GroundedBlock,
    GroundedResponse,
)
from omniscribe.core.grounded.profiles import (
    CoordinateSpace,
    GroundedModelProfile,
)
from omniscribe.core.ocr_quality.events import emit as _emit_quality_event

logger = logging.getLogger(__name__)

# Labels we treat as *non-content* — structural regions that aren't meant
# to carry selectable text.
_NON_CONTENT_LABELS = frozenset(
    {
        "empty_line",  # unfilled underline fields
        "signature_line",  # form signature placeholder
        "list_marker",  # lone bullet/dash glyphs
        "blank_page",  # Chandra Blank-Page sentinel
    }
)

# F1.16 audit fix: structural label set used by the GLM
# ``parse_glm_layout_details`` path.
_GLM_STRUCTURAL_LABELS = frozenset(
    {
        "image",  # raster region, no text
        "figure",  # captioned illustration
        "table",  # tabular region, no inline text
        "equation",  # math block
        "chart",  # data viz region
        "diagram",  # flow chart / org chart
        "stamp",  # annotation graphic
        "qrcode",  # machine-readable graphic
    }
)

_LABEL_ALIASES: dict[str, str] = {
    "section-header": "title",
    "section_header": "title",
    "heading": "title",
    "page-header": "header",
    "page_header": "header",
    "page-footer": "footer",
    "page_footer": "footer",
    "equation-block": "equation",
    "equation_block": "equation",
    "formula": "equation",
    "list-group": "list_item",
    "list_group": "list_item",
    "list-item": "list_item",
    "code-block": "code",
    "code_block": "code",
    "picture": "image",
    "blank-page": "blank_page",
    "table-of-contents": "table_of_contents",
    "complex-block": "text",
    "chemical-block": "equation",
}

# Accepted bbox/content/label key aliases — different VLMs use different field
# names. The first match wins. Keep the canonical pair at the top so the common
# path stays the cheapest.
_BBOX_KEYS: tuple[str, ...] = (
    "bbox_2d",
    "bbox",
    "box_2d",
    "box",
    "bounding_box",
    "coordinates",
)
_CONTENT_KEYS: tuple[str, ...] = (
    "content",
    "text",
    "label_text",
    "ocr_text",
)
_LABEL_KEYS: tuple[str, ...] = (
    "label",
    "category",
    "type",
    "block_type",
)

_JSON_FENCE = re.compile(
    r"```(?:json)?\s*(\[[\s\S]*?\]|\{[\s\S]*?\})\s*```", re.IGNORECASE
)
_HTML_FENCE = re.compile(r"```(?:html)?\s*([\s\S]*?)\s*```", re.IGNORECASE)
_BARE_ARRAY = re.compile(r"(\[[\s\S]*\])")

_DEEPSEEK_TAG_RE = re.compile(
    r"<\|ref\|>(?P<label>.*?)<\|/ref\|>\s*<\|det\|>(?P<det>.*?)<\|/det\|>",
    re.DOTALL,
)
_LIGHTON_TAG_RE = re.compile(
    r"!\[(?P<label>[^\]\n]+)\]\(\s*(?P<x0>-?\d+(?:\.\d+)?)\s*,\s*(?P<y0>-?\d+(?:\.\d+)?)\s*,\s*(?P<x1>-?\d+(?:\.\d+)?)\s*,\s*(?P<y1>-?\d+(?:\.\d+)?)\s*\)"
)
_PADDLE_LOC_SEQ_RE = re.compile(r"(?:<\|LOC_(\d+)\|>){4,}")
_PADDLE_LOC_NUM_RE = re.compile(r"<\|LOC_(\d+)\|>")
_NUMBER_RE = re.compile(r"-?\d+(?:\.\d+)?")
_HTML_TAG_RE = re.compile(r"<[^>]+>")


def _clamp(v: float) -> float:
    return max(0.0, min(1.0, v))


def _normalize_block_label(raw_label: Any) -> str:
    """Normalize VLM layout labels into OmniScribe's lowercase vocabulary."""
    if not isinstance(raw_label, str):
        return "text"
    cleaned = raw_label.strip().lower()
    if not cleaned:
        return "text"
    return _LABEL_ALIASES.get(cleaned, cleaned.replace("-", "_"))


def _extract_bbox(item: dict[str, Any]) -> list[Any] | tuple[Any, ...] | None:
    """Pull a 4-element bbox sequence out of an item using known aliases.

    Returns the raw 4-sequence (caller normalizes) or ``None`` if no
    recognized key holds a length-4 list/tuple. The first matching key
    wins, so canonical ``bbox_2d`` is preferred.
    """
    for key in _BBOX_KEYS:
        if key in item:
            value = item[key]
            if isinstance(value, (list, tuple)) and len(value) == 4:
                return value
    return None


def _normalize_grid_bbox(
    x0: float, y0: float, x1: float, y1: float, scale: float
) -> tuple[float, float, float, float] | None:
    """Normalize a 0..``scale`` XYXY box (e.g. 0-1000 or 0-999) into 0..1."""
    if x1 > x0 and y1 > y0 and x1 <= scale + 1.0 and y1 <= scale + 1.0:
        return (
            _clamp(x0 / scale),
            _clamp(y0 / scale),
            _clamp(x1 / scale),
            _clamp(y1 / scale),
        )
    return None


def _normalize_bbox(
    bbox: Sequence[float],
    img_w: int,
    img_h: int,
    *,
    coordinate_space: CoordinateSpace = "auto",
) -> tuple[float, float, float, float] | None:
    """Convert a raw 4-tuple of bbox coordinates to normalized 0..1 XYXY.

    Supports explicit coordinate spaces (``normalized_1000`` for Chandra /
    LightOnOCR-2 / PaddleOCR-VL / dots.ocr / GLM-OCR, ``normalized_999`` for
    DeepSeek-OCR-2, ``pixels`` for pixel XYXY) as well as ``auto`` mode:

    1. **Already normalized** — all four values in ``[0, 1]``.
    2. **Explicit grid** — ``normalized_1000`` or ``normalized_999`` divides
       directly by ``1000.0`` or ``999.0`` without aspect-ratio distortion.
    3. **Pixel XYXY** — divides by ``(img_w, img_h)`` when inside image bounds.
    4. **0-1000 grid rescue** (``auto`` mode) — when a coordinate exceeds
       ``img_w`` or ``img_h`` (e.g. Qwen3-VL emitting 0-1000 coords on a
       portrait page whose width is < 1000), rescales via ``1000.0``.
    5. **XYWH fallback** — treats the last two values as ``(w, h)`` when literal
       XYXY fails.

    Returns ``None`` for invalid input (non-numeric, non-finite, negative, or
    degenerate).
    """
    try:
        x0, y0, x1, y1 = (float(v) for v in bbox)
    except (TypeError, ValueError):
        return None

    if not all(math.isfinite(v) for v in (x0, y0, x1, y1)):
        return None

    if min(x0, y0, x1, y1) < 0:
        return None

    # Already normalized? Skip the divide.
    if max(x0, y0, x1, y1) <= 1.0:
        if x1 > x0 and y1 > y0:
            return _clamp(x0), _clamp(y0), _clamp(x1), _clamp(y1)
        return None

    if coordinate_space == "normalized_1000":
        return _normalize_grid_bbox(x0, y0, x1, y1, 1000.0)
    if coordinate_space == "normalized_999":
        return _normalize_grid_bbox(x0, y0, x1, y1, 999.0)

    if img_w <= 0 or img_h <= 0:
        if coordinate_space == "auto":
            return _normalize_grid_bbox(x0, y0, x1, y1, 1000.0)
        return None

    # Canonical pixel XYXY — fits inside the rendered image dimensions.
    if x1 > x0 and y1 > y0 and x1 <= img_w + 1 and y1 <= img_h + 1:
        return (
            _clamp(x0 / img_w),
            _clamp(y0 / img_h),
            _clamp(x1 / img_w),
            _clamp(y1 / img_h),
        )

    # Auto-mode 0-1000 rescue: models like Qwen3-VL emit 0-1000 relative
    # coords even when a portrait page is narrower than 1000px (e.g. 724x1024).
    if coordinate_space == "auto":
        grid_box = _normalize_grid_bbox(x0, y0, x1, y1, 1000.0)
        if grid_box is not None:
            return grid_box

    # XYWH fallback: only fires when the literal XYXY read is invalid
    # (degenerate, or extends past the image). Interpreting the last
    # two values as (w, h) rescues InternVL / GLM-OCR style responses.
    if x1 > 0 and y1 > 0 and x0 + x1 <= img_w + 1 and y0 + y1 <= img_h + 1:
        nx0 = x0 / img_w
        ny0 = y0 / img_h
        nx1 = (x0 + x1) / img_w
        ny1 = (y0 + y1) / img_h
        if nx1 > nx0 and ny1 > ny0:
            return _clamp(nx0), _clamp(ny0), _clamp(nx1), _clamp(ny1)

    return None


def _infer_page_coordinate_space(
    items: Sequence[Any],
    img_w: int,
    img_h: int,
    coordinate_space: CoordinateSpace,
) -> CoordinateSpace:
    """Infer whether an ``auto``-mode page uses a 0-1000 grid page-wide.

    When a portrait page is narrower than 1000px (e.g. 724x1024), 0-1000
    VLMs like Qwen3-VL emit both narrow boxes (``x1 <= 724``) and wide boxes
    (``x1 > 724``). Per-item normalization alone would treat the narrow boxes
    as pixels and the wide ones as 0-1000, skewing lines on the same page.
    If any valid XYXY box exceeds ``img_w + 1`` or ``img_h + 1`` while every
    valid XYXY box fits inside ``1001.0``, classify the whole page as
    ``normalized_1000``.
    """
    if coordinate_space != "auto" or img_w <= 0 or img_h <= 0:
        return coordinate_space

    saw_exceeding_img = False
    for item in items:
        if not isinstance(item, dict):
            continue
        bbox = _extract_bbox(item)
        if bbox is None:
            continue
        try:
            x0, y0, x1, y1 = (float(v) for v in bbox)
        except (TypeError, ValueError):
            continue
        if not all(math.isfinite(v) for v in (x0, y0, x1, y1)):
            continue
        if min(x0, y0, x1, y1) < 0 or max(x0, y0, x1, y1) <= 1.0:
            continue
        if not (x1 > x0 and y1 > y0):
            return coordinate_space
        if max(x0, y0, x1, y1) > 1001.0:
            return coordinate_space
        if x1 > img_w + 1 or y1 > img_h + 1:
            saw_exceeding_img = True

    return "normalized_1000" if saw_exceeding_img else coordinate_space


def parse_glm_layout_details(
    payload_or_json: Any, page_index: int = 0
) -> GroundedResponse:
    """Parse ``layout_details`` emitted by GLM-OCR / vLLM.

    Each block has ``bbox_2d: [x0, y0, x1, y1]`` in pixel coords
    relative to the rendered page image. Accepts either the full JSON
    object or a pre-parsed dict. ``page_index`` specifies which page
    the blocks belong to (single-page calls).
    """
    if isinstance(payload_or_json, str):
        payload_or_json = json.loads(payload_or_json)
    d = payload_or_json

    pages = d.get("data_info", {}).get("pages", [])
    page_sizes = [(int(p["width"]), int(p["height"])) for p in pages]
    if not page_sizes:
        raise ValueError("parse_glm_layout_details: missing data_info.pages")

    source_idx = 0 if len(page_sizes) == 1 else page_index
    if source_idx < 0 or source_idx >= len(page_sizes):
        raise ValueError(
            f"parse_glm_layout_details: page_index {page_index} out of range for {len(page_sizes)} page(s)"
        )

    # layout_details can be list[list[block]] (per page) or flat list.
    raw = d.get("layout_details", [])
    if raw and isinstance(raw[0], list):
        if len(raw) == 1:
            raw_blocks = raw[0]
        else:
            raw_blocks = raw[page_index] if 0 <= page_index < len(raw) else []
    else:
        raw_blocks = raw

    blocks: list[GroundedBlock] = []
    pw, ph = page_sizes[source_idx]
    if pw <= 0 or ph <= 0:
        raise ValueError("parse_glm_layout_details: invalid page dimensions")
    for b in raw_blocks:
        label = b.get("label")
        if label is not None and label in _GLM_STRUCTURAL_LABELS:
            continue
        content = (b.get("content") or "").strip()
        if not content:
            continue
        bbox_raw = b.get("bbox_2d") or b.get("bbox") or b.get("box")
        if not isinstance(bbox_raw, (list, tuple)) or len(bbox_raw) != 4:
            _emit_drop(page_index, "drop:missing_bbox")
            continue
        try:
            x0, y0, x1, y1 = (float(v) for v in bbox_raw)
        except (TypeError, ValueError):
            _emit_drop(page_index, "drop:bad_bbox")
            continue
        if not all(math.isfinite(v) for v in (x0, y0, x1, y1)):
            _emit_drop(page_index, "drop:bad_bbox")
            continue
        blocks.append(
            GroundedBlock(
                bbox=[
                    _clamp(x0 / pw),
                    _clamp(y0 / ph),
                    _clamp(x1 / pw),
                    _clamp(y1 / ph),
                ],
                text=content,
                page_index=page_index,
                label=_normalize_block_label(label),
            )
        )
    return GroundedResponse(blocks=blocks, page_sizes=page_sizes)


def _emit_drop(page_index: int, decision: str) -> None:
    """One structured drop event per malformed block (ops visibility)."""
    _emit_quality_event(
        "parsers",
        doc_id="-",
        page=page_index,
        duration_ms=0,
        decision=decision,
        fallback_used=False,
    )


def _recover_truncated_json_array(text: str) -> Any | None:
    """Attempt to recover complete objects from an abruptly truncated JSON array."""
    idx = text.rfind("}")
    if idx == -1:
        return None
    candidate = text[: idx + 1].strip()
    if candidate.startswith("["):
        candidate = candidate + "]"
    else:
        open_bracket = candidate.find("[")
        if open_bracket != -1:
            candidate = candidate[open_bracket:] + "]"
        else:
            return None
    try:
        return json.loads(candidate)
    except json.JSONDecodeError:
        return None


def _unpack_json_items(data: Any) -> list[Any] | None:
    """Normalize a decoded JSON payload into a list of candidate block dicts."""
    if isinstance(data, dict):
        for key in ("results", "blocks", "layout", "layout_details", "items"):
            if key in data and isinstance(data[key], list):
                items = data[key]
                # Nested per-page layout_details: flatten first page if needed.
                if items and isinstance(items[0], list):
                    return list(items[0])
                return list(items)
        # Keyed field extraction dict (e.g. GLM-OCR KIE output):
        # {"field_name": {"content": "...", "bbox": [x0, y0, x1, y1]}}
        if data and all(
            isinstance(v, dict) and _extract_bbox(v) is not None for v in data.values()
        ):
            unpacked: list[dict[str, Any]] = []
            for field_name, entry in data.items():
                item = dict(entry)
                item.setdefault("label", field_name)
                unpacked.append(item)
            return unpacked
        return [data]
    if isinstance(data, list):
        return data
    return None


def _parse_grounded_json(
    text: str,
    page_idx: int,
    img_w: int,
    img_h: int,
    *,
    coordinate_space: CoordinateSpace = "auto",
) -> list[GroundedBlock]:
    """Extract a JSON array of ``{bbox_2d, content}`` blocks from a VLM response.

    Handles bare JSON arrays (Qwen3-VL / dots.ocr), fenced JSON (Qwen2.5-VL),
    preamble prose, wrapper dicts (``{"results": [...]}``), keyed field dicts
    (GLM-OCR), and truncated streams.
    """
    raw = text.strip()
    if not raw:
        return []

    m = _JSON_FENCE.search(raw)
    if m:
        raw = m.group(1)
    elif raw.startswith("```"):
        raw = re.sub(r"^```[a-zA-Z0-9_-]*\s*", "", raw)
        raw = re.sub(r"\s*```$", "", raw).strip()

    data: Any
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        m2 = _BARE_ARRAY.search(raw)
        if m2:
            try:
                data = json.loads(m2.group(1))
            except json.JSONDecodeError:
                data = _recover_truncated_json_array(raw)
        else:
            data = _recover_truncated_json_array(raw)

        if data is None:
            log_grounded_parse_failure(
                raw, page_idx, ValueError("no valid array found in response")
            )
            return []

    items = _unpack_json_items(data)
    if items is None:
        return []

    effective_coordinate_space = _infer_page_coordinate_space(
        items, img_w, img_h, coordinate_space
    )
    blocks: list[GroundedBlock] = []
    dropped = 0
    drop_reasons: dict[str, int] = {}
    for item in items:
        if not isinstance(item, dict):
            dropped += 1
            drop_reasons["not_dict"] = drop_reasons.get("not_dict", 0) + 1
            continue
        label = "text"
        for label_key in _LABEL_KEYS:
            if label_key in item and item[label_key] is not None:
                label = _normalize_block_label(str(item[label_key]))
                break
        if label in _NON_CONTENT_LABELS:
            dropped += 1
            drop_reasons["non_content_label"] = (
                drop_reasons.get("non_content_label", 0) + 1
            )
            continue
        bbox = _extract_bbox(item)
        if bbox is None:
            dropped += 1
            drop_reasons["missing_or_bad_bbox"] = (
                drop_reasons.get("missing_or_bad_bbox", 0) + 1
            )
            logger.debug(
                "grounded parser: page %d dropped item (no 4-element bbox): %r",
                page_idx,
                {k: v for k, v in item.items() if k != "content"},
            )
            continue
        content = ""
        for key in _CONTENT_KEYS:
            if key in item and item[key] is not None:
                content = str(item[key])
                break
        content = content.strip()
        if not content and label not in ("image", "figure"):
            dropped += 1
            drop_reasons["empty_content"] = drop_reasons.get("empty_content", 0) + 1
            continue
        norm = _normalize_bbox(
            bbox, img_w, img_h, coordinate_space=effective_coordinate_space
        )
        if norm is None:
            dropped += 1
            drop_reasons["invalid_bbox_coords"] = (
                drop_reasons.get("invalid_bbox_coords", 0) + 1
            )
            logger.debug(
                "grounded parser: page %d dropped item (bbox %r could not be "
                "normalized against image %dx%d)",
                page_idx,
                bbox,
                img_w,
                img_h,
            )
            continue
        blocks.append(
            GroundedBlock(
                bbox=[norm[0], norm[1], norm[2], norm[3]],
                text=content,
                page_index=page_idx,
                label=label,
            )
        )

    if dropped and logger.isEnabledFor(logging.INFO):
        logger.info(
            "grounded parser: page %d kept %d blocks, dropped %d (%s)",
            page_idx,
            len(blocks),
            dropped,
            ", ".join(f"{k}={v}" for k, v in sorted(drop_reasons.items())),
        )
    return blocks


# ---------------------------------------------------------------------------
# Chandra OCR 2 HTML layout parser (<div data-bbox="..." data-label="...">)
# ---------------------------------------------------------------------------


def _html_fragment_to_text(fragment: str, *, preserve_table: bool = False) -> str:
    """Convert a Chandra block's inner HTML into clean text.

    Table blocks preserve cell boundaries with `` | `` and row breaks with
    ``\\n`` so downstream Markdown/table extraction retains structure without
    leaking raw HTML tags into the searchable PDF text layer.
    """
    text = fragment
    if preserve_table:
        # Convert HTML table cells/rows into clean pipe-separated lines.
        text = re.sub(r"</t[dh]\s*>\s*<t[dh][^>]*>", " | ", text, flags=re.IGNORECASE)
        text = re.sub(r"</tr\s*>", "\n", text, flags=re.IGNORECASE)
        text = re.sub(r"<tr[^>]*>", "", text, flags=re.IGNORECASE)
    text = re.sub(r"<br\s*/?>", "\n", text, flags=re.IGNORECASE)
    text = re.sub(
        r"</(?:p|div|li|h[1-6]|blockquote|pre)\s*>",
        "\n",
        text,
        flags=re.IGNORECASE,
    )
    text = _HTML_TAG_RE.sub("", text)
    text = html.unescape(text)
    lines = [re.sub(r"[ \t]+", " ", line).strip() for line in text.splitlines()]
    return "\n".join(line for line in lines if line).strip()


class _ChandraDivExtractor(HTMLParser):
    """Streaming HTML extractor for top-level ``<div data-bbox=...>`` blocks."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=False)
        self.raw_blocks: list[tuple[str, str, str]] = []
        self._active_bbox: str | None = None
        self._active_label: str = "text"
        self._active_depth: int = 0
        self._parts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag_lower = tag.lower()
        attr_map = {k.lower(): (v or "") for k, v in attrs}
        if self._active_bbox is None:
            bbox_attr = attr_map.get("data-bbox") or attr_map.get("bbox")
            if tag_lower == "div" and bbox_attr:
                self._active_bbox = bbox_attr
                self._active_label = attr_map.get("data-label") or attr_map.get(
                    "label", "text"
                )
                self._active_depth = 1
                self._parts = []
            return
        if tag_lower == "div":
            self._active_depth += 1
        self._parts.append(self.get_starttag_text() or f"<{tag}>")

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if self._active_bbox is not None:
            self._parts.append(self.get_starttag_text() or f"<{tag}/>")

    def handle_endtag(self, tag: str) -> None:
        if self._active_bbox is None:
            return
        tag_lower = tag.lower()
        if tag_lower == "div":
            self._active_depth -= 1
            if self._active_depth == 0:
                self.raw_blocks.append(
                    (self._active_bbox, self._active_label, "".join(self._parts))
                )
                self._active_bbox = None
                self._active_label = "text"
                self._parts = []
                return
        self._parts.append(f"</{tag}>")

    def handle_data(self, data: str) -> None:
        if self._active_bbox is not None:
            self._parts.append(data)

    def handle_entityref(self, name: str) -> None:
        if self._active_bbox is not None:
            self._parts.append(f"&{name};")

    def handle_charref(self, name: str) -> None:
        if self._active_bbox is not None:
            self._parts.append(f"&#{name};")

    def flush_unclosed(self) -> None:
        """Recover a trailing block if the VLM hit max_tokens before ``</div>``."""
        if self._active_bbox is not None and self._parts:
            self.raw_blocks.append(
                (self._active_bbox, self._active_label, "".join(self._parts))
            )
            self._active_bbox = None
            self._parts = []


def parse_chandra_html(
    text: str,
    page_idx: int,
    img_w: int,
    img_h: int,
    *,
    coordinate_space: CoordinateSpace = "normalized_1000",
) -> list[GroundedBlock]:
    """Parse Chandra OCR 2 ``<div data-bbox="..." data-label="...">`` HTML."""
    raw = text.strip()
    if not raw:
        return []
    fence = _HTML_FENCE.search(raw)
    if fence and "data-bbox" in fence.group(1):
        raw = fence.group(1)

    extractor = _ChandraDivExtractor()
    extractor.feed(raw)
    extractor.flush_unclosed()

    blocks: list[GroundedBlock] = []
    for bbox_str, raw_label, inner_html in extractor.raw_blocks:
        label = _normalize_block_label(raw_label)
        if label in _NON_CONTENT_LABELS:
            continue
        nums = [float(n) for n in _NUMBER_RE.findall(bbox_str)]
        if len(nums) != 4:
            continue
        norm = _normalize_bbox(nums, img_w, img_h, coordinate_space=coordinate_space)
        if norm is None:
            continue
        content = _html_fragment_to_text(inner_html, preserve_table=(label == "table"))
        if not content and label not in ("image", "figure"):
            continue
        blocks.append(
            GroundedBlock(
                bbox=[norm[0], norm[1], norm[2], norm[3]],
                text=content,
                page_index=page_idx,
                label=label,
            )
        )
    return blocks


# ---------------------------------------------------------------------------
# DeepSeek-OCR / DeepSeek-OCR-2 parser (<|ref|>...<|/ref|><|det|>[[...]]<|/det|>)
# ---------------------------------------------------------------------------


def _parse_deepseek_det_boxes(det_raw: str) -> list[list[float]]:
    """Extract one or more 4-coordinate boxes from DeepSeek's ``<|det|>`` body."""
    cleaned = det_raw.strip()
    try:
        parsed = json.loads(cleaned)
        if isinstance(parsed, list):
            if len(parsed) == 4 and all(isinstance(v, (int, float)) for v in parsed):
                return [[float(v) for v in parsed]]
            boxes: list[list[float]] = []
            for item in parsed:
                if (
                    isinstance(item, list)
                    and len(item) == 4
                    and all(isinstance(v, (int, float)) for v in item)
                ):
                    boxes.append([float(v) for v in item])
            if boxes:
                return boxes
    except json.JSONDecodeError:
        pass
    nums = [float(n) for n in _NUMBER_RE.findall(cleaned)]
    if len(nums) >= 4 and len(nums) % 4 == 0:
        return [nums[i : i + 4] for i in range(0, len(nums), 4)]
    return []


def parse_deepseek_grounding(
    text: str,
    page_idx: int,
    img_w: int,
    img_h: int,
    *,
    coordinate_space: CoordinateSpace = "normalized_999",
) -> list[GroundedBlock]:
    """Parse DeepSeek-OCR / DeepSeek-OCR-2 ``<|ref|>/<|det|>`` grounded output.

    Supports both the canonical tag-before-content layout
    (``<|ref|>text<|/ref|><|det|>[[x1,y1,x2,y2]]<|/det|>\\nLine text``) and the
    inline content-before-tag layout
    (``Line text <|ref|>text<|/ref|><|det|>[[x1,y1,x2,y2]]<|/det|>``).
    """
    raw = text.strip()
    if not raw:
        return []

    matches = list(_DEEPSEEK_TAG_RE.finditer(raw))
    if not matches:
        return []

    # Detect whether content precedes the first tag (content-before-tag style)
    # or follows each tag (canonical DeepSeek-OCR-2 tag-before-content style).
    leading_text = raw[: matches[0].start()].strip()
    trailing_text = raw[matches[-1].end() :].strip()
    content_before_tag = bool(leading_text) and not bool(trailing_text)

    blocks: list[GroundedBlock] = []
    for idx, match in enumerate(matches):
        label = _normalize_block_label(match.group("label"))
        if label in _NON_CONTENT_LABELS:
            continue
        if content_before_tag:
            start = matches[idx - 1].end() if idx > 0 else 0
            segment_text = raw[start : match.start()].strip()
        else:
            end = matches[idx + 1].start() if idx + 1 < len(matches) else len(raw)
            segment_text = raw[match.end() : end].strip()

        det_boxes = _parse_deepseek_det_boxes(match.group("det"))
        if not det_boxes:
            continue
        if not segment_text and label not in ("image", "figure"):
            continue

        # When a single <|ref|> spans multiple boxes, distribute lines across
        # boxes when line count matches, otherwise bind full text to the union.
        norm_boxes: list[tuple[float, float, float, float]] = []
        for box in det_boxes:
            norm = _normalize_bbox(box, img_w, img_h, coordinate_space=coordinate_space)
            if norm is not None:
                norm_boxes.append(norm)
        if not norm_boxes:
            continue

        lines = [ln.strip() for ln in segment_text.splitlines() if ln.strip()]
        if len(norm_boxes) > 1 and len(lines) == len(norm_boxes):
            for norm, line in zip(norm_boxes, lines, strict=True):
                blocks.append(
                    GroundedBlock(
                        bbox=[norm[0], norm[1], norm[2], norm[3]],
                        text=line,
                        page_index=page_idx,
                        label=label,
                    )
                )
        else:
            union_box = [
                min(b[0] for b in norm_boxes),
                min(b[1] for b in norm_boxes),
                max(b[2] for b in norm_boxes),
                max(b[3] for b in norm_boxes),
            ]
            blocks.append(
                GroundedBlock(
                    bbox=union_box,
                    text=segment_text,
                    page_index=page_idx,
                    label=label,
                )
            )
    return blocks


# ---------------------------------------------------------------------------
# LightOnOCR-2 grounding parser (![label](x1,y1,x2,y2) ...)
# ---------------------------------------------------------------------------


def parse_lighton_grounding(
    text: str,
    page_idx: int,
    img_w: int,
    img_h: int,
    *,
    coordinate_space: CoordinateSpace = "normalized_1000",
) -> list[GroundedBlock]:
    """Parse LightOnOCR-2 ``![label](x1,y1,x2,y2)`` markdown grounding tags."""
    raw = text.strip()
    if not raw:
        return []

    matches = list(_LIGHTON_TAG_RE.finditer(raw))
    if not matches:
        return []

    blocks: list[GroundedBlock] = []
    for idx, match in enumerate(matches):
        label = _normalize_block_label(match.group("label"))
        if label in _NON_CONTENT_LABELS:
            continue
        coords = [
            float(match.group("x0")),
            float(match.group("y0")),
            float(match.group("x1")),
            float(match.group("y1")),
        ]
        norm = _normalize_bbox(coords, img_w, img_h, coordinate_space=coordinate_space)
        if norm is None:
            continue
        end = matches[idx + 1].start() if idx + 1 < len(matches) else len(raw)
        content = raw[match.end() : end].strip()
        if not content and label not in ("image", "figure"):
            continue
        blocks.append(
            GroundedBlock(
                bbox=[norm[0], norm[1], norm[2], norm[3]],
                text=content,
                page_index=page_idx,
                label=label,
            )
        )
    return blocks


# ---------------------------------------------------------------------------
# PaddleOCR-VL grounding parser (<|LOC_nnn|> tokens or JSON)
# ---------------------------------------------------------------------------


def parse_paddle_grounding(
    text: str,
    page_idx: int,
    img_w: int,
    img_h: int,
    *,
    coordinate_space: CoordinateSpace = "normalized_1000",
) -> list[GroundedBlock]:
    """Parse PaddleOCR-VL ``<|LOC_nnn|>`` location tokens or JSON layout blocks."""
    raw = text.strip()
    if not raw:
        return []

    matches = list(_PADDLE_LOC_SEQ_RE.finditer(raw))
    if not matches:
        return _parse_grounded_json(
            raw, page_idx, img_w, img_h, coordinate_space=coordinate_space
        )

    leading_text = raw[: matches[0].start()].strip()
    trailing_text = raw[matches[-1].end() :].strip()
    content_before_tag = bool(leading_text) and not bool(trailing_text)

    blocks: list[GroundedBlock] = []
    for idx, match in enumerate(matches):
        nums = [float(n) for n in _PADDLE_LOC_NUM_RE.findall(match.group(0))]
        if len(nums) == 4:
            box = nums
        elif len(nums) >= 6 and len(nums) % 2 == 0:
            xs = nums[0::2]
            ys = nums[1::2]
            box = [min(xs), min(ys), max(xs), max(ys)]
        else:
            continue
        norm = _normalize_bbox(box, img_w, img_h, coordinate_space=coordinate_space)
        if norm is None:
            continue
        if content_before_tag:
            start = matches[idx - 1].end() if idx > 0 else 0
            content = raw[start : match.start()].strip()
        else:
            end = matches[idx + 1].start() if idx + 1 < len(matches) else len(raw)
            content = raw[match.end() : end].strip()
        if not content:
            continue
        blocks.append(
            GroundedBlock(
                bbox=[norm[0], norm[1], norm[2], norm[3]],
                text=content,
                page_index=page_idx,
                label="text",
            )
        )
    return blocks


# ---------------------------------------------------------------------------
# Unified profile-aware dispatcher with cross-format fallback
# ---------------------------------------------------------------------------


def parse_grounded_output(
    text: str,
    page_idx: int,
    img_w: int,
    img_h: int,
    *,
    profile: GroundedModelProfile | None = None,
) -> list[GroundedBlock]:
    """Parse grounded VLM output according to ``profile``, with format fallback.

    Tries the profile's native parser first. If that yields no blocks and the
    payload matches another known grounded format (for example, a user loaded
    Chandra or DeepSeek-OCR-2 under a custom LM Studio alias), transparently
    falls back to the matching parser before returning ``[]``.
    """
    raw = text.strip()
    if not raw:
        return []

    coord_space: CoordinateSpace = (
        profile.coordinate_space if profile is not None else "auto"
    )
    fmt = profile.parser_format if profile is not None else "auto"

    if fmt == "chandra_html":
        blocks = parse_chandra_html(
            raw, page_idx, img_w, img_h, coordinate_space=coord_space
        )
        if blocks:
            return blocks
    elif fmt == "deepseek_grounding":
        blocks = parse_deepseek_grounding(
            raw, page_idx, img_w, img_h, coordinate_space=coord_space
        )
        if blocks:
            return blocks
    elif fmt == "lighton_markdown":
        blocks = parse_lighton_grounding(
            raw, page_idx, img_w, img_h, coordinate_space=coord_space
        )
        if blocks:
            return blocks
    elif fmt == "paddle_grounding":
        blocks = parse_paddle_grounding(
            raw, page_idx, img_w, img_h, coordinate_space=coord_space
        )
        if blocks:
            return blocks
    elif fmt == "glm_layout":
        if '"layout_details"' in raw and '"data_info"' in raw:
            try:
                return parse_glm_layout_details(raw, page_index=page_idx).blocks
            except (ValueError, json.JSONDecodeError, KeyError):
                pass
        blocks = _parse_grounded_json(
            raw, page_idx, img_w, img_h, coordinate_space=coord_space
        )
        if blocks:
            return blocks
    elif fmt == "json":
        blocks = _parse_grounded_json(
            raw, page_idx, img_w, img_h, coordinate_space=coord_space
        )
        if blocks:
            return blocks

    # Auto-detection / cross-format rescue when model alias doesn't match its
    # wire format (common with GGUF aliases in LM Studio and Ollama).
    if "<|det|>" in raw and "<|ref|>" in raw:
        blocks = parse_deepseek_grounding(raw, page_idx, img_w, img_h)
        if blocks:
            return blocks
    if "data-bbox" in raw:
        blocks = parse_chandra_html(raw, page_idx, img_w, img_h)
        if blocks:
            return blocks
    if "<|LOC_" in raw:
        blocks = parse_paddle_grounding(raw, page_idx, img_w, img_h)
        if blocks:
            return blocks
    if _LIGHTON_TAG_RE.search(raw):
        blocks = parse_lighton_grounding(raw, page_idx, img_w, img_h)
        if blocks:
            return blocks
    if '"layout_details"' in raw and '"data_info"' in raw:
        try:
            return parse_glm_layout_details(raw, page_index=page_idx).blocks
        except (ValueError, json.JSONDecodeError, KeyError):
            pass

    if fmt in ("json", "glm_layout", "paddle_grounding"):
        # Already attempted JSON parse above; avoid logging a duplicate warning.
        return []
    return _parse_grounded_json(
        raw, page_idx, img_w, img_h, coordinate_space=coord_space
    )


def log_grounded_parse_failure(text: str, page_idx: int, exc: BaseException) -> None:
    """Public hook for callers that catch a parse failure upstream.

    Surfaces a warning when the grounded response payload is not
    parseable, so an operator can spot a regression in the LLM's
    response shape.
    """
    logger.warning(
        "Grounded bbox JSON parsing failed on page %d: %s — raw=%r",
        page_idx,
        exc,
        text[:200],
    )


__all__ = [
    "_BARE_ARRAY",
    "_JSON_FENCE",
    "_NON_CONTENT_LABELS",
    "_clamp",
    "_normalize_bbox",
    "_parse_grounded_json",
    "log_grounded_parse_failure",
    "parse_chandra_html",
    "parse_deepseek_grounding",
    "parse_glm_layout_details",
    "parse_grounded_output",
    "parse_lighton_grounding",
    "parse_paddle_grounding",
]
