"""Grounded OCR — backends that emit text WITH bounding boxes in one call.

When a VLM can natively ground its output (Qwen2.5-VL, Qwen3-VL,
Florence-2, MinerU, Z.AI hosted GLM-OCR, etc.) the whole
Surya-detect → LLM-transcribe → DP-align → refine dance collapses
to a single call. The model returns a list of ``(bbox, text)``
pairs already bound together, and we just render the page
background and embed them.

Sub-package layout:

- :mod:`.models` — :class:`GroundedBlock`, :class:`GroundedResponse`,
  :class:`GroundedOCRBackend`, :data:`ProgressCallback`,
  :data:`WarningCallback`
- :mod:`.parsers` — :func:`parse_zai_response`,
  :func:`parse_glm_layout_details`, :func:`_parse_grounded_json`
  (and the shared regex/label helpers)
- :mod:`.rasterize` — :func:`_rasterize_to_jpeg_pages` (blocking;
  callers MUST run it on a worker thread)
- :mod:`.prompted` — :data:`DEFAULT_GROUNDING_PROMPT`,
  :class:`PromptedGroundedOCR` (Qwen-VL family default)

The pipeline picks this path automatically when ``grounded_backend``
is passed to :class:`OCRPipeline`; otherwise it falls back to the
hybrid Surya+LLM+DP flow.

This ``__init__`` re-exports the *public* surface exactly as it
appeared on the old ``omniscribe/core/grounded.py`` module so the
test suite (``tests/core/grounded/test_grounded.py``), the public root
``omniscribe/__init__.py``, and downstream callers (pipeline,
routers) keep working without modification.
"""

from __future__ import annotations

from omniscribe.core.grounded.models import (
    GroundedBlock,
    GroundedOCRBackend,
    GroundedResponse,
    PageCompleteCallback,
    ProgressCallback,
    RepairableGroundedBackend,
    WarningCallback,
)
from omniscribe.core.grounded.parsers import (
    _parse_grounded_json,
    log_grounded_parse_failure,
    parse_chandra_html,
    parse_deepseek_grounding,
    parse_glm_layout_details,
    parse_grounded_output,
    parse_lighton_grounding,
    parse_paddle_grounding,
)
from omniscribe.core.grounded.profiles import (
    CHANDRA_LAYOUT_PROMPT,
    CHANDRA_PROFILE,
    DEEPSEEK_OCR_GROUNDING_PROMPT,
    DEEPSEEK_OCR_PROFILE,
    DOTS_OCR_GROUNDING_PROMPT,
    DOTS_OCR_PROFILE,
    GENERIC_JSON_PROFILE,
    GLM_OCR_GROUNDING_PROMPT,
    GLM_OCR_PROFILE,
    GROUNDED_MODEL_PROFILES,
    LIGHTON_OCR_GROUNDING_PROMPT,
    LIGHTON_OCR_PROFILE,
    PADDLEOCR_VL_GROUNDING_PROMPT,
    PADDLEOCR_VL_PROFILE,
    QWEN_VL_PROFILE,
    CoordinateSpace,
    GroundedModelProfile,
    ParserFormat,
    resolve_grounded_profile,
)
from omniscribe.core.grounded.prompted import (
    DEFAULT_GROUNDING_PROMPT,
    PromptedGroundedOCR,
)
from omniscribe.core.grounded.rasterize import _rasterize_to_jpeg_pages
from omniscribe.core.grounded.recovery import (
    FALLBACK_JSON_RECOVERY_PROMPT,
    PageTile,
    deduplicate_tile_blocks,
    is_context_overflow_error,
    is_local_api_base,
    is_page_non_blank,
    is_truncated_response,
    remap_tile_blocks,
    resolve_effective_concurrency,
    split_page_into_tiles,
)

__all__ = [
    "CHANDRA_LAYOUT_PROMPT",
    "CHANDRA_PROFILE",
    "DEEPSEEK_OCR_GROUNDING_PROMPT",
    "DEEPSEEK_OCR_PROFILE",
    "DEFAULT_GROUNDING_PROMPT",
    "DOTS_OCR_GROUNDING_PROMPT",
    "DOTS_OCR_PROFILE",
    "FALLBACK_JSON_RECOVERY_PROMPT",
    "GENERIC_JSON_PROFILE",
    "GLM_OCR_GROUNDING_PROMPT",
    "GLM_OCR_PROFILE",
    "GROUNDED_MODEL_PROFILES",
    "LIGHTON_OCR_GROUNDING_PROMPT",
    "LIGHTON_OCR_PROFILE",
    "PADDLEOCR_VL_GROUNDING_PROMPT",
    "PADDLEOCR_VL_PROFILE",
    "QWEN_VL_PROFILE",
    "CoordinateSpace",
    "GroundedBlock",
    "GroundedModelProfile",
    "GroundedOCRBackend",
    "GroundedResponse",
    "PageCompleteCallback",
    "PageTile",
    "ParserFormat",
    "PromptedGroundedOCR",
    "ProgressCallback",
    "RepairableGroundedBackend",
    "WarningCallback",
    # Underscore-prefixed names: still re-exported for tests that
    # lock in the parser contracts directly.
    "_parse_grounded_json",
    "_rasterize_to_jpeg_pages",
    "deduplicate_tile_blocks",
    "is_context_overflow_error",
    "is_local_api_base",
    "is_page_non_blank",
    "is_truncated_response",
    "log_grounded_parse_failure",
    "parse_chandra_html",
    "parse_deepseek_grounding",
    "parse_glm_layout_details",
    "parse_grounded_output",
    "parse_lighton_grounding",
    "parse_paddle_grounding",
    "remap_tile_blocks",
    "resolve_effective_concurrency",
    "resolve_grounded_profile",
    "split_page_into_tiles",
]
