"""Grounded OCR model profiles — prompts, coordinate spaces, and parser routing.

Modern 2025/2026 document-parsing VLMs (Chandra OCR 2, DeepSeek-OCR-2,
LightOnOCR-2, PaddleOCR-VL, GLM-OCR, dots.ocr, Qwen3-VL) emit text and
bounding boxes natively in one pass, removing the need for Surya layout
detection and DP alignment.

Each model family uses its own native grounding prompt and output grammar:

* **Chandra OCR 2** (``datalab-to/chandra-ocr-2``, Datalab's VLM successor to
  Surya): ``ocr_layout`` HTML blocks with ``data-bbox="x0 y0 x1 y1"`` and
  ``data-label="..."`` on a ``0..1000`` grid.
* **DeepSeek-OCR / DeepSeek-OCR-2** (``deepseek-ai/DeepSeek-OCR-2``):
  single-turn ``<|grounding|>Convert the document to markdown.`` prompt
  emitting ``<|ref|>label<|/ref|><|det|>[[x1, y1, x2, y2]]<|/det|>`` on a
  ``0..999`` grid.
* **LightOnOCR-2** (``lightonai/LightOnOCR-2-1B-bbox``): single-turn
  ``grounding`` prompt emitting ``![label](x1,y1,x2,y2)`` tags on a
  ``0..1000`` grid.
* **PaddleOCR-VL** (``PaddlePaddle/PaddleOCR-VL``): ``<|LOC_nnn|>`` tokens or
  structured JSON layout blocks on a ``0..1000`` grid.
* **GLM-OCR** (``zai-org/GLM-OCR``): ``layout_details`` / structured JSON on a
  ``0..1000`` grid.
* **dots.ocr** (``rednote-hilab/dots.ocr``): ``[{bbox, category, text}]`` JSON
  on a ``0..1000`` grid.
* **Qwen-VL / Generic OpenAI-compatible VLMs**: JSON array of
  ``{"bbox_2d": [...], "content": "..."}`` objects.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

CoordinateSpace = Literal["auto", "pixels", "normalized_1000", "normalized_999"]
ParserFormat = Literal[
    "auto",
    "json",
    "chandra_html",
    "deepseek_grounding",
    "lighton_markdown",
    "paddle_grounding",
    "glm_layout",
]

# Bumped when any grounded prompt body changes.
GROUNDED_PROMPT_VERSION = "2026-12-14.v2"

DEFAULT_GROUNDING_PROMPT = (
    "You are an exhaustive OCR engine. Output a JSON array covering EVERY "
    "VISUAL LINE of text on this page: headers, form labels, field names, "
    "body paragraphs, numbered items, signatures, footnotes — all of it.\n"
    "\n"
    "CRITICAL — line segmentation: emit ONE element PER VISUAL LINE. If a "
    "phrase wraps onto two lines on the page, that is TWO elements, not "
    "one — even if the lines belong to the same sentence, paragraph, or "
    "phrase. Never join lines together. Never collapse a line break into "
    "a space. Hand-written notes especially have line breaks that printed "
    "text wouldn't — preserve every one of them. Each bbox must tightly "
    "enclose a SINGLE line.\n"
    "\n"
    "Worked example — if the page contains the four visual lines:\n"
    "  schwache Grenzen\n"
    "  im Kopf\n"
    "  Linke\n"
    "  weiblich\n"
    "emit FOUR elements, one per line. Do NOT emit one element with "
    'content "schwache Grenzen im Kopf" and another with "Linke '
    'weiblich" — joining lines is wrong even when the resulting phrase '
    "reads naturally.\n"
    "\n"
    "Each element must have this exact shape: "
    '{"bbox_2d": [x1, y1, x2, y2], "content": "<text of that one line>"} '
    "where bbox_2d is pixel coordinates in the image (x1<x2, y1<y2). The "
    "bbox height must match a single line of text. If your bbox is tall "
    "enough to contain two lines, you have joined two lines — split it "
    "into two elements.\n"
    "\n"
    "For multi-column layouts, read each column top-to-bottom before "
    "moving to the next column; never interleave lines across columns.\n"
    "\n"
    "If the page contains no readable text, emit an empty JSON array []. "
    "Do not synthesize a single placeholder element.\n"
    "\n"
    "Do not skip small labels. Do not summarize. Do not paraphrase. "
    "No markdown fences, no prose — only the raw JSON array."
)

GROUNDED_OCR_SYSTEM_MESSAGE = (
    "You are an exhaustive OCR engine. "
    "Your output is a JSON array of every visual line of text on the page, "
    "with tight bounding boxes. "
    "Never join two visual lines into one element. "
    "If the page has no readable text, emit [] — do not invent."
)

CHANDRA_LAYOUT_PROMPT = (
    "OCR this image to HTML, arranged as layout blocks. Each layout block "
    "should be a div with the data-bbox attribute representing the bounding "
    "box of the block in x0 y0 x1 y1 format. Bboxes are normalized 0-1000. "
    "The data-label attribute is the label for the block. Use the following "
    "labels:\n"
    "- Caption\n"
    "- Footnote\n"
    "- Equation-Block\n"
    "- List-Group\n"
    "- Page-Header\n"
    "- Page-Footer\n"
    "- Image\n"
    "- Section-Header\n"
    "- Table\n"
    "- Text\n"
    "- Complex-Block\n"
    "- Code-Block\n"
    "- Form\n"
    "- Table-Of-Contents\n"
    "- Figure\n"
    "- Chemical-Block\n"
    "- Diagram\n"
    "- Bibliography\n"
    "- Blank-Page\n"
    "Preserve reading order, all diacritics, tables as HTML, and equations "
    "as LaTeX. Output only the HTML layout divs."
)

DEEPSEEK_OCR_GROUNDING_PROMPT = "<|grounding|>Convert the document to markdown."

LIGHTON_OCR_GROUNDING_PROMPT = "grounding"

PADDLEOCR_VL_GROUNDING_PROMPT = (
    "OCR this document page and return every layout element in natural reading "
    "order as a JSON array. Each element must have the shape "
    '{"bbox_2d": [x1, y1, x2, y2], "label": "<text|title|table|equation|list_item|caption|footnote|header|footer|figure>", '
    '"content": "<exact transcribed text>"} with coordinates normalized to '
    "0-1000. Preserve all diacritics, tables as Markdown/HTML, and formulas as "
    "LaTeX. Output only the JSON array."
)

DOTS_OCR_GROUNDING_PROMPT = (
    "Please output the layout information from the PDF image, including each "
    "layout element's bbox, its category, and the corresponding text content "
    "within the bbox.\n"
    "1. Bbox format: [x1, y1, x2, y2] normalized to 0-1000.\n"
    "2. Category values: Caption, Footnote, Formula, List-item, Page-footer, "
    "Page-header, Picture, Section-header, Table, Text, Title.\n"
    "3. Format formulas as LaTeX, tables as HTML, and all other text as "
    "Markdown in reading order.\n"
    '4. Output a JSON array of {"bbox": [x1, y1, x2, y2], "category": "...", '
    '"text": "..."} objects only.'
)

GLM_OCR_GROUNDING_PROMPT = (
    "Layout Recognition and OCR: extract every text block, heading, table, "
    "and formula in reading order as a JSON array of "
    '{"bbox_2d": [x1, y1, x2, y2], "label": "<text|title|table|equation|list_item|figure>", '
    '"content": "<transcribed text>"} objects with bbox_2d normalized to '
    "0-1000. Preserve all diacritics and emit [] if the page has no text. "
    "Output only JSON."
)


@dataclass(frozen=True, slots=True)
class GroundedModelProfile:
    """Protocol specification for a grounded OCR VLM family."""

    name: str
    display_name: str
    model_patterns: tuple[str, ...]
    prompt: str
    system_prompt: str | None
    parser_format: ParserFormat
    coordinate_space: CoordinateSpace
    description: str
    recommended_models: tuple[str, ...] = ()


CHANDRA_PROFILE = GroundedModelProfile(
    name="chandra",
    display_name="Chandra OCR 2 (Datalab)",
    model_patterns=("chandra",),
    prompt=CHANDRA_LAYOUT_PROMPT,
    system_prompt=None,
    parser_format="chandra_html",
    coordinate_space="normalized_1000",
    description=(
        "Datalab's VLM successor to Surya: 90+ languages, handwriting, "
        "tables, forms, and math with native data-bbox HTML layout blocks."
    ),
    recommended_models=("datalab-to/chandra-ocr-2",),
)

DEEPSEEK_OCR_PROFILE = GroundedModelProfile(
    name="deepseek_ocr",
    display_name="DeepSeek-OCR-2",
    model_patterns=("deepseek-ocr", "deepseek_ocr"),
    prompt=DEEPSEEK_OCR_GROUNDING_PROMPT,
    system_prompt=None,
    parser_format="deepseek_grounding",
    coordinate_space="normalized_999",
    description=(
        "DeepEncoder V2 contextual optical compression VLM with native "
        "<|ref|>/<|det|> layout grounding on a 0-999 grid."
    ),
    recommended_models=("deepseek-ai/DeepSeek-OCR-2",),
)

LIGHTON_OCR_PROFILE = GroundedModelProfile(
    name="lighton_ocr",
    display_name="LightOnOCR-2 (1B)",
    model_patterns=("lightonocr", "lighton-ocr", "lighton_ocr"),
    prompt=LIGHTON_OCR_GROUNDING_PROMPT,
    system_prompt=None,
    parser_format="lighton_markdown",
    coordinate_space="normalized_1000",
    description=(
        "Ultra-fast 1B Apache 2.0 end-to-end OCR VLM with native grounding "
        "tags on a 0-1000 grid."
    ),
    recommended_models=("lightonai/LightOnOCR-2-1B-bbox", "lightonai/LightOnOCR-2-1B"),
)

PADDLEOCR_VL_PROFILE = GroundedModelProfile(
    name="paddleocr_vl",
    display_name="PaddleOCR-VL (0.9B)",
    model_patterns=("paddleocr-vl", "paddleocr_vl", "paddle-ocr-vl"),
    prompt=PADDLEOCR_VL_GROUNDING_PROMPT,
    system_prompt=None,
    parser_format="paddle_grounding",
    coordinate_space="normalized_1000",
    description=(
        "Compact 0.9B Apache 2.0 document parsing VLM supporting 109 "
        "languages with top OmniDocBench accuracy."
    ),
    recommended_models=("PaddlePaddle/PaddleOCR-VL",),
)

DOTS_OCR_PROFILE = GroundedModelProfile(
    name="dots_ocr",
    display_name="dots.ocr (1.7B)",
    model_patterns=("dots.ocr", "dots-ocr", "dots_ocr"),
    prompt=DOTS_OCR_GROUNDING_PROMPT,
    system_prompt=None,
    parser_format="json",
    coordinate_space="normalized_1000",
    description=(
        "MIT-licensed multilingual document layout and OCR VLM emitting "
        "structured [{bbox, category, text}] JSON."
    ),
    recommended_models=("rednote-hilab/dots.ocr",),
)

GLM_OCR_PROFILE = GroundedModelProfile(
    name="glm_ocr",
    display_name="GLM-OCR (0.9B)",
    model_patterns=("glm-ocr", "glm_ocr"),
    prompt=GLM_OCR_GROUNDING_PROMPT,
    system_prompt=None,
    parser_format="glm_layout",
    coordinate_space="normalized_1000",
    description=(
        "MIT-licensed 0.9B OCR VLM optimized for Ollama, LM Studio, and "
        "vLLM with structured layout extraction."
    ),
    recommended_models=("zai-org/GLM-OCR", "glm-ocr"),
)

QWEN_VL_PROFILE = GroundedModelProfile(
    name="qwen_vl",
    display_name="Qwen-VL (2.5 / 3 / 3.5)",
    model_patterns=(
        "qwen3.5-vl",
        "qwen3-vl",
        "qwen3_vl",
        "qwen2.5-vl",
        "qwen2_5-vl",
        "qwen-vl",
    ),
    prompt=DEFAULT_GROUNDING_PROMPT,
    system_prompt=GROUNDED_OCR_SYSTEM_MESSAGE,
    parser_format="json",
    coordinate_space="auto",
    description=(
        "General-purpose vision-language models emitting line-level bbox_2d JSON."
    ),
    recommended_models=("qwen/qwen3-vl-8b",),
)

GENERIC_JSON_PROFILE = GroundedModelProfile(
    name="generic_json",
    display_name="Generic Grounded VLM",
    model_patterns=(),
    prompt=DEFAULT_GROUNDING_PROMPT,
    system_prompt=GROUNDED_OCR_SYSTEM_MESSAGE,
    parser_format="auto",
    coordinate_space="auto",
    description=(
        "Fallback profile for any OpenAI-compatible multimodal LLM (GPT-4o, "
        "Gemini, Claude, InternVL, MiniCPM-V)."
    ),
)

GROUNDED_MODEL_PROFILES: tuple[GroundedModelProfile, ...] = (
    CHANDRA_PROFILE,
    DEEPSEEK_OCR_PROFILE,
    LIGHTON_OCR_PROFILE,
    PADDLEOCR_VL_PROFILE,
    DOTS_OCR_PROFILE,
    GLM_OCR_PROFILE,
    QWEN_VL_PROFILE,
    GENERIC_JSON_PROFILE,
)

_PROFILES_BY_NAME: dict[str, GroundedModelProfile] = {
    profile.name: profile for profile in GROUNDED_MODEL_PROFILES
}


def resolve_grounded_profile(
    model_name: str | None,
    *,
    explicit_profile: str | None = None,
) -> GroundedModelProfile:
    """Resolve the grounded VLM profile for ``model_name``.

    When ``explicit_profile`` is given it selects the named profile directly
    (raising :class:`ValueError` if unknown). Otherwise ``model_name`` is
    matched case-insensitively against known model family substrings, falling
    back to :data:`GENERIC_JSON_PROFILE`.
    """
    if explicit_profile is not None:
        key = explicit_profile.strip().lower()
        if key not in _PROFILES_BY_NAME:
            supported = ", ".join(sorted(_PROFILES_BY_NAME))
            raise ValueError(
                f"Unknown grounded OCR profile {explicit_profile!r}; "
                f"supported profiles: {supported}"
            )
        return _PROFILES_BY_NAME[key]

    normalized = (model_name or "").strip().lower()
    if normalized:
        for profile in GROUNDED_MODEL_PROFILES:
            if any(pattern in normalized for pattern in profile.model_patterns):
                return profile
    return GENERIC_JSON_PROFILE


__all__ = [
    "CHANDRA_LAYOUT_PROMPT",
    "CHANDRA_PROFILE",
    "DEEPSEEK_OCR_GROUNDING_PROMPT",
    "DEEPSEEK_OCR_PROFILE",
    "DEFAULT_GROUNDING_PROMPT",
    "DOTS_OCR_GROUNDING_PROMPT",
    "DOTS_OCR_PROFILE",
    "GENERIC_JSON_PROFILE",
    "GLM_OCR_GROUNDING_PROMPT",
    "GLM_OCR_PROFILE",
    "GROUNDED_MODEL_PROFILES",
    "GROUNDED_OCR_SYSTEM_MESSAGE",
    "GROUNDED_PROMPT_VERSION",
    "LIGHTON_OCR_GROUNDING_PROMPT",
    "LIGHTON_OCR_PROFILE",
    "PADDLEOCR_VL_GROUNDING_PROMPT",
    "PADDLEOCR_VL_PROFILE",
    "QWEN_VL_PROFILE",
    "CoordinateSpace",
    "GroundedModelProfile",
    "ParserFormat",
    "resolve_grounded_profile",
]
