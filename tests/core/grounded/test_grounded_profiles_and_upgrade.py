"""Tests for modern grounded OCR VLM profiles, multi-protocol parsers, and
Surya-free workflow parity (preprocessing, pixel-aware trust, cancellation,
and lazy Surya imports).
"""

from __future__ import annotations

import base64
import io
import subprocess
import sys
from collections.abc import Mapping
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest
from PIL import Image

from omniscribe.config import DEFAULT_GROUNDED_MODEL, load_settings
from omniscribe.core.grounded import (
    CHANDRA_LAYOUT_PROMPT,
    CHANDRA_PROFILE,
    DEEPSEEK_OCR_GROUNDING_PROMPT,
    DEEPSEEK_OCR_PROFILE,
    DOTS_OCR_PROFILE,
    GENERIC_JSON_PROFILE,
    GLM_OCR_PROFILE,
    LIGHTON_OCR_GROUNDING_PROMPT,
    LIGHTON_OCR_PROFILE,
    PADDLEOCR_VL_PROFILE,
    QWEN_VL_PROFILE,
    PromptedGroundedOCR,
    parse_chandra_html,
    parse_deepseek_grounding,
    parse_glm_layout_details,
    parse_grounded_output,
    parse_lighton_grounding,
    parse_paddle_grounding,
    resolve_grounded_profile,
)
from omniscribe.core.grounded.parsers import _normalize_bbox, _parse_grounded_json
from omniscribe.core.imaging.page_preprocess import (
    PagePreprocessingOptions,
    PagePreprocessingResult,
)
from omniscribe.core.ocr.prompts import model_supports_system_role
from omniscribe.core.workflows.base import OCRCancelled
from omniscribe.core.workflows.grounded import GroundedEngine
from omniscribe.pipeline import OCRPipeline


def _tiny_jpeg_b64(width: int = 80, height: int = 100) -> str:
    buf = io.BytesIO()
    Image.new("RGB", (width, height), "white").save(buf, format="JPEG")
    return base64.b64encode(buf.getvalue()).decode("ascii")


# ---------------------------------------------------------------------------
# 1. Profile resolution
# ---------------------------------------------------------------------------


class TestGroundedProfileResolution:
    @pytest.mark.parametrize(
        ("model_name", "expected_profile"),
        [
            ("datalab-to/chandra-ocr-2", CHANDRA_PROFILE),
            ("prithivMLmods/chandra-ocr-2-GGUF", CHANDRA_PROFILE),
            ("deepseek-ai/DeepSeek-OCR-2", DEEPSEEK_OCR_PROFILE),
            ("deepseek-ocr:latest", DEEPSEEK_OCR_PROFILE),
            ("lightonai/LightOnOCR-2-1B-bbox", LIGHTON_OCR_PROFILE),
            ("maternion/LightOnOCR-2", LIGHTON_OCR_PROFILE),
            ("PaddlePaddle/PaddleOCR-VL", PADDLEOCR_VL_PROFILE),
            ("paddleocr-vl-1.6", PADDLEOCR_VL_PROFILE),
            ("rednote-hilab/dots.ocr", DOTS_OCR_PROFILE),
            ("zai-org/GLM-OCR", GLM_OCR_PROFILE),
            ("glm-ocr:latest", GLM_OCR_PROFILE),
            ("qwen/qwen3-vl-8b", QWEN_VL_PROFILE),
            ("qwen2.5-vl:7b", QWEN_VL_PROFILE),
            ("openai/gpt-4o-mini", GENERIC_JSON_PROFILE),
            ("google/gemini-2.5-flash", GENERIC_JSON_PROFILE),
            (None, GENERIC_JSON_PROFILE),
        ],
    )
    def test_resolves_profile_by_model_name(
        self, model_name: str | None, expected_profile
    ) -> None:
        assert resolve_grounded_profile(model_name) == expected_profile

    def test_explicit_profile_override_wins(self) -> None:
        profile = resolve_grounded_profile(
            "custom-gguf-alias", explicit_profile="chandra"
        )
        assert profile == CHANDRA_PROFILE

    def test_unknown_explicit_profile_raises_value_error(self) -> None:
        with pytest.raises(ValueError, match="Unknown grounded OCR profile"):
            resolve_grounded_profile("anything", explicit_profile="nonexistent")

    def test_single_turn_ocr_models_disable_system_role(self) -> None:
        assert model_supports_system_role("deepseek-ai/DeepSeek-OCR-2") is False
        assert model_supports_system_role("lightonai/LightOnOCR-2-1B-bbox") is False
        assert model_supports_system_role("allenai/olmocr-2-7b") is False
        assert model_supports_system_role("qwen/qwen3-vl-8b") is True


# ---------------------------------------------------------------------------
# 2. Coordinate normalization (0-1000 / 0-999 / portrait rescue)
# ---------------------------------------------------------------------------


class TestCoordinateNormalizationUpgrade:
    def test_explicit_normalized_1000_ignores_portrait_image_dims(self) -> None:
        # On a 724x1024 portrait page, 0-1000 coords must divide by 1000, not 724.
        norm = _normalize_bbox(
            [100, 50, 920, 120],
            img_w=724,
            img_h=1024,
            coordinate_space="normalized_1000",
        )
        assert norm == pytest.approx((0.1, 0.05, 0.92, 0.12))

    def test_explicit_normalized_999_scales_by_999(self) -> None:
        norm = _normalize_bbox(
            [0, 0, 999, 499.5],
            img_w=800,
            img_h=1200,
            coordinate_space="normalized_999",
        )
        assert norm == pytest.approx((0.0, 0.0, 1.0, 0.5))

    def test_auto_mode_rescues_0_1000_coords_exceeding_portrait_width(self) -> None:
        # Previously x1=920 > img_w=724 silently dropped the block.
        norm = _normalize_bbox(
            [100, 50, 920, 120],
            img_w=724,
            img_h=1024,
            coordinate_space="auto",
        )
        assert norm == pytest.approx((0.1, 0.05, 0.92, 0.12))


# ---------------------------------------------------------------------------
# 3. Multi-protocol parsers (Chandra, DeepSeek, LightOn, PaddleOCR-VL, GLM)
# ---------------------------------------------------------------------------


class TestMultiProtocolParsers:
    def test_parse_chandra_html_layout_tables_and_labels(self) -> None:
        html_out = (
            '<div data-bbox="100 50 900 120" data-label="Section-Header">'
            "<h1>Quarterly Report</h1></div>\n"
            '<div data-bbox="100 150 900 320" data-label="Text">'
            "<p>Line one<br/>Line two &amp; more</p></div>\n"
            '<div data-bbox="100 350 900 550" data-label="Table">'
            "<table><tr><th>Item</th><th>Qty</th></tr>"
            "<tr><td>Pen</td><td>12</td></tr></table></div>\n"
            '<div data-bbox="100 600 400 750" data-label="Image"></div>\n'
            '<div data-bbox="0 0 1000 1000" data-label="Blank-Page"></div>'
        )
        blocks = parse_chandra_html(html_out, page_idx=0, img_w=724, img_h=1024)
        assert len(blocks) == 4
        assert blocks[0].label == "title"
        assert blocks[0].text == "Quarterly Report"
        assert blocks[0].bbox == pytest.approx([0.1, 0.05, 0.9, 0.12])

        assert blocks[1].label == "text"
        assert blocks[1].text == "Line one\nLine two & more"

        assert blocks[2].label == "table"
        assert blocks[2].text == "Item | Qty\nPen | 12"

        assert blocks[3].label == "image"
        assert blocks[3].text == ""

    def test_parse_chandra_html_recovers_truncated_trailing_div(self) -> None:
        truncated = (
            '<div data-bbox="50 50 500 100" data-label="Text">Complete</div>'
            '<div data-bbox="50 120 500 180" data-label="Text">Partial end'
        )
        blocks = parse_chandra_html(truncated, page_idx=1, img_w=800, img_h=1000)
        assert [b.text for b in blocks] == ["Complete", "Partial end"]
        assert all(b.page_index == 1 for b in blocks)

    def test_parse_deepseek_tag_before_content_and_multibox(self) -> None:
        raw = (
            "<|ref|>title<|/ref|><|det|>[[100, 50, 899, 120]]<|/det|>\n"
            "# Introduction\n"
            "<|ref|>text<|/ref|><|det|>[[100, 200, 899, 250], [100, 260, 899, 310]]<|/det|>\n"
            "First line\nSecond line\n"
            "<|ref|>equation<|/ref|><|det|>[[200, 400, 799, 460]]<|/det|>\n"
            "E = mc^2"
        )
        blocks = parse_deepseek_grounding(raw, page_idx=0, img_w=700, img_h=1000)
        assert len(blocks) == 4
        assert blocks[0].label == "title"
        assert blocks[0].text == "# Introduction"
        assert blocks[0].bbox == pytest.approx(
            [100 / 999, 50 / 999, 899 / 999, 120 / 999]
        )
        assert [blocks[1].text, blocks[2].text] == ["First line", "Second line"]
        assert blocks[3].label == "equation"
        assert blocks[3].text == "E = mc^2"

    def test_parse_deepseek_content_before_tag_style(self) -> None:
        raw = (
            "Header text <|ref|>title<|/ref|><|det|>[[0, 0, 500, 100]]<|/det|>\n"
            "Body text <|ref|>text<|/ref|><|det|>[[0, 150, 999, 300]]<|/det|>"
        )
        blocks = parse_deepseek_grounding(raw, page_idx=2, img_w=800, img_h=1000)
        assert [b.text for b in blocks] == ["Header text", "Body text"]
        assert [b.label for b in blocks] == ["title", "text"]

    def test_parse_lighton_grounding_tags(self) -> None:
        raw = (
            "![title](100,40,900,110) ## Executive Summary\n"
            "![text](100,140,900,260) Revenue grew 24% YoY.\n"
            "![image](100,300,500,600)"
        )
        blocks = parse_lighton_grounding(raw, page_idx=0, img_w=724, img_h=1024)
        assert len(blocks) == 3
        assert blocks[0].label == "title"
        assert blocks[0].text == "## Executive Summary"
        assert blocks[0].bbox == pytest.approx([0.1, 0.04, 0.9, 0.11])
        assert blocks[1].text == "Revenue grew 24% YoY."
        assert blocks[2].label == "image"

    def test_parse_paddle_loc_tokens_and_polygon(self) -> None:
        raw = (
            "<|LOC_100|><|LOC_200|><|LOC_600|><|LOC_260|>Invoice #42\n"
            "<|LOC_100|><|LOC_300|><|LOC_500|><|LOC_300|>"
            "<|LOC_500|><|LOC_360|><|LOC_100|><|LOC_360|>Total: $99.00"
        )
        blocks = parse_paddle_grounding(raw, page_idx=0, img_w=800, img_h=1000)
        assert len(blocks) == 2
        assert blocks[0].text == "Invoice #42"
        assert blocks[0].bbox == pytest.approx([0.1, 0.2, 0.6, 0.26])
        assert blocks[1].text == "Total: $99.00"
        assert blocks[1].bbox == pytest.approx([0.1, 0.3, 0.5, 0.36])

    def test_parse_glm_keyed_field_dict_and_dots_category(self) -> None:
        glm_raw = (
            '{"invoice_no": {"content": "INV-2026", "bbox": [100, 100, 400, 150]},'
            ' "total": {"content": "$120.00", "bbox": [600, 800, 900, 850]}}'
        )
        glm_blocks = _parse_grounded_json(
            glm_raw,
            page_idx=0,
            img_w=724,
            img_h=1024,
            coordinate_space="normalized_1000",
        )
        assert len(glm_blocks) == 2
        assert {b.label: b.text for b in glm_blocks} == {
            "invoice_no": "INV-2026",
            "total": "$120.00",
        }

        dots_raw = (
            '[{"bbox": [100, 50, 900, 110], "category": "Section-header", "text": "Title"},'
            ' {"bbox": [100, 150, 900, 220], "category": "Formula", "text": "a^2 + b^2 = c^2"}]'
        )
        dots_blocks = parse_grounded_output(
            dots_raw, page_idx=0, img_w=724, img_h=1024, profile=DOTS_OCR_PROFILE
        )
        assert [(b.label, b.text) for b in dots_blocks] == [
            ("title", "Title"),
            ("equation", "a^2 + b^2 = c^2"),
        ]

    def test_cross_format_auto_fallback_for_custom_model_alias(self) -> None:
        chandra_html = (
            '<div data-bbox="100 100 500 200" data-label="Text">Rescued</div>'
        )
        blocks = parse_grounded_output(
            chandra_html,
            page_idx=0,
            img_w=800,
            img_h=1000,
            profile=GENERIC_JSON_PROFILE,
        )
        assert len(blocks) == 1
        assert blocks[0].text == "Rescued"

    def test_auto_mode_page_level_0_1000_inference_avoids_portrait_skew(self) -> None:
        # On a 724x1024 portrait page, Qwen3-VL emits 0-1000 coordinates for
        # every line. Short lines (x1 <= 724) and wide lines (x1 > 724) must
        # both normalize on the 0-1000 grid rather than mixing 724px and 1000.
        raw = (
            '[{"bbox_2d": [100, 100, 500, 150], "content": "Short line"},'
            ' {"bbox_2d": [100, 200, 920, 260], "content": "Wide full line"}]'
        )
        blocks = parse_grounded_output(
            raw, page_idx=0, img_w=724, img_h=1024, profile=QWEN_VL_PROFILE
        )
        assert len(blocks) == 2
        assert blocks[0].bbox == pytest.approx([0.1, 0.1, 0.5, 0.15])
        assert blocks[1].bbox == pytest.approx([0.1, 0.2, 0.92, 0.26])

    def test_parse_glm_layout_details_single_page_for_nonzero_page_index(self) -> None:
        payload = {
            "data_info": {"pages": [{"width": 1000, "height": 2000}]},
            "layout_details": [
                [
                    {
                        "label": "text",
                        "content": "Page two content",
                        "bbox_2d": [100, 200, 500, 400],
                    }
                ]
            ],
        }
        response = parse_glm_layout_details(payload, page_index=2)
        assert len(response.blocks) == 1
        assert response.blocks[0].page_index == 2
        assert response.blocks[0].text == "Page two content"
        assert response.blocks[0].bbox == pytest.approx([0.1, 0.1, 0.5, 0.2])

        multi_payload = {
            "data_info": {
                "pages": [
                    {"width": 1000, "height": 1000},
                    {"width": 1000, "height": 1000},
                ]
            },
            "layout_details": [],
        }
        with pytest.raises(ValueError, match="out of range"):
            parse_glm_layout_details(multi_payload, page_index=3)

        bad_dims = {
            "data_info": {"pages": [{"width": 0, "height": 1000}]},
            "layout_details": [],
        }
        with pytest.raises(ValueError, match="invalid page dimensions"):
            parse_glm_layout_details(bad_dims, page_index=0)

    def test_parse_paddle_does_not_duplicate_preceding_text_on_empty_block(
        self,
    ) -> None:
        raw = (
            "<|LOC_100|><|LOC_100|><|LOC_600|><|LOC_150|>First line"
            "<|LOC_100|><|LOC_200|><|LOC_600|><|LOC_250|>"
        )
        blocks = parse_paddle_grounding(raw, page_idx=0, img_w=1000, img_h=1000)
        assert [b.text for b in blocks] == ["First line"]

    def test_parse_grounded_json_uppercase_fence_and_image_blocks(self) -> None:
        raw = (
            "```JSON\n"
            '[{"bbox_2d": [100, 100, 500, 400], "label": "Figure", "content": ""},'
            ' {"bbox_2d": [100, 450, 900, 520], "label": "Text", "content": "Caption"}]\n'
            "```"
        )
        blocks = _parse_grounded_json(
            raw, page_idx=0, img_w=1000, img_h=1000, coordinate_space="normalized_1000"
        )
        assert len(blocks) == 2
        assert blocks[0].label == "figure"
        assert blocks[0].text == ""
        assert blocks[1].label == "text"
        assert blocks[1].text == "Caption"


# ---------------------------------------------------------------------------
# 4. PromptedGroundedOCR + GroundedEngine workflow parity
# ---------------------------------------------------------------------------


class TestGroundedWorkflowUpgrade:
    async def test_profile_selects_native_prompt_and_system_policy(self) -> None:
        for model_name, expected_prompt in [
            ("datalab-to/chandra-ocr-2", CHANDRA_LAYOUT_PROMPT),
            ("deepseek-ai/DeepSeek-OCR-2", DEEPSEEK_OCR_GROUNDING_PROMPT),
            ("lightonai/LightOnOCR-2-1B-bbox", LIGHTON_OCR_GROUNDING_PROMPT),
        ]:
            backend = PromptedGroundedOCR(model=model_name)
            mock_call = AsyncMock(return_value="")
            with patch("omniscribe.core.grounded.prompted.call_llm", mock_call):
                await backend._call_with_retry("fake_b64")
            kwargs = mock_call.call_args.kwargs
            assert kwargs["system_prompt"] is None
            assert kwargs["messages"][0]["content"][0]["text"] == expected_prompt

    async def test_grounded_preprocessing_and_trust_page_images_and_cancel(
        self, tmp_path: Path
    ) -> None:
        class _RecordingPreprocessor:
            def __init__(self) -> None:
                self.called_with: list[tuple[list[int], PagePreprocessingOptions]] = []

            def preprocess(
                self,
                images: Mapping[int, str],
                options: PagePreprocessingOptions,
            ) -> PagePreprocessingResult:
                self.called_with.append((sorted(images), options))
                return PagePreprocessingResult(
                    images=dict(images),
                    metadata={idx: {"deskew_angle": 1.5} for idx in images},
                )

        seen_trust_images: list[Image.Image | None] = []

        def _fake_trust_orchestrator(blocks, page_image, *, model_id, page_size=None):
            seen_trust_images.append(page_image)
            return blocks

        preprocessor = _RecordingPreprocessor()
        backend = PromptedGroundedOCR(
            model="datalab-to/chandra-ocr-2",
            page_preprocessor=preprocessor,
        )
        page_b64 = _tiny_jpeg_b64(80, 100)
        chandra_resp = (
            '<div data-bbox="100 100 800 200" data-label="Text">Hello Chandra</div>'
        )

        with (
            patch.object(
                backend,
                "_get_page_images",
                AsyncMock(return_value=[(page_b64, 80, 100)]),
            ),
            patch.object(
                backend,
                "_call_with_retry",
                AsyncMock(return_value=chandra_resp),
            ),
        ):
            engine = GroundedEngine(
                grounded_backend=backend,
                output_writer=lambda *a: None,
                page_preprocessor=preprocessor,
                trust_orchestrator=_fake_trust_orchestrator,
            )
            result = await engine.execute(
                input_path="dummy.pdf",
                output_path=str(tmp_path / "out.pdf"),
                dpi=150,
                preprocessing_options=PagePreprocessingOptions(
                    enabled=True, deskew=True
                ),
            )

        assert result == {0: ["Hello Chandra"]}
        assert len(preprocessor.called_with) == 1
        assert preprocessor.called_with[0][0] == [0]
        assert engine.last_document_result is not None
        assert engine.last_document_result.pages[0].metadata["deskew_angle"] == 1.5
        # Pixel-aware trust layer received a real PIL.Image (not None)!
        assert len(seen_trust_images) == 1
        assert isinstance(seen_trust_images[0], Image.Image)

    async def test_grounded_per_page_cancel_check_stops_remaining_pages(self) -> None:
        backend = PromptedGroundedOCR(model="datalab-to/chandra-ocr-2", concurrency=1)
        page_b64 = _tiny_jpeg_b64()
        calls = 0
        cancelled = False

        async def _call_once(_b64: str, _prompt: str | None = None) -> str:
            nonlocal calls, cancelled
            calls += 1
            cancelled = True
            return '<div data-bbox="0 0 500 100" data-label="Text">p0</div>'

        with (
            patch.object(
                backend,
                "_get_page_images",
                AsyncMock(return_value=[(page_b64, 80, 100), (page_b64, 80, 100)]),
            ),
            patch.object(backend, "_call_with_retry", side_effect=_call_once),
        ):
            with pytest.raises(OCRCancelled):
                await backend.ocr_document("dummy.pdf", cancel_check=lambda: cancelled)

        assert calls == 1


# ---------------------------------------------------------------------------
# 5. Lazy Surya import + Config defaults
# ---------------------------------------------------------------------------


class TestSuryaDecouplingAndDefaults:
    def test_grounded_imports_never_load_surya_or_torch(self) -> None:
        code = (
            "import sys\n"
            "import omniscribe.core\n"
            "from omniscribe.pipeline import OCRPipeline\n"
            "from omniscribe.core.grounded import PromptedGroundedOCR, resolve_grounded_profile\n"
            "from omniscribe.core.workflows import GroundedEngine\n"
            "assert 'surya' not in sys.modules, 'surya eagerly imported'\n"
            "assert 'torch' not in sys.modules, 'torch eagerly imported'\n"
            "assert resolve_grounded_profile('datalab-to/chandra-ocr-2').name == 'chandra'\n"
        )
        proc = subprocess.run(
            [sys.executable, "-c", code],
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, f"stderr={proc.stderr}\nstdout={proc.stdout}"

    def test_default_settings_use_grounded_chandra_workflow(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        monkeypatch.chdir(tmp_path)
        for var in (
            "LLM_MODEL",
            "OMNISCRIBE_LLM_MODEL",
            "OMNISCRIBE_GROUNDED_MODEL",
            "OCR_PIPELINE_MODE",
        ):
            monkeypatch.delenv(var, raising=False)
        settings = load_settings()
        assert DEFAULT_GROUNDED_MODEL == "datalab-to/chandra-ocr-2"
        assert settings.llm_model == "datalab-to/chandra-ocr-2"
        assert settings.grounded_model == "datalab-to/chandra-ocr-2"
        assert settings.ocr_pipeline_mode == "grounded"

        monkeypatch.setenv("OCR_PIPELINE_MODE", "hybrid")
        with pytest.raises(ValueError, match="unsupported OCR pipeline mode"):
            load_settings()

    def test_pipeline_forwards_page_preprocessor_to_grounded_engine(self) -> None:
        sentinel_preprocessor = object()
        backend = PromptedGroundedOCR(model="datalab-to/chandra-ocr-2")
        pipe = OCRPipeline(
            pdf_handler=type("H", (), {"embed_structured_text": lambda *a: None})(),
            grounded_backend=backend,
            page_preprocessor=sentinel_preprocessor,  # type: ignore[arg-type]
        )
        assert isinstance(pipe._engine, GroundedEngine)
        assert pipe._engine.page_preprocessor is sentinel_preprocessor
        assert backend.page_preprocessor is sentinel_preprocessor
