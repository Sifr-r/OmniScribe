"""Comprehensive tests for the grounded OCR runtime recovery & streaming harness.

Covers:
- ``omniscribe.core.grounded.recovery`` primitives (local URL detection,
  concurrency clamping, blank-page detection, context-overflow & truncation
  classification, overlapping horizontal band tiling, remapping, deduplication).
- ``PromptedGroundedOCR`` 2-tier adaptive recovery (overflow tiling, truncation
  tiling, non-blank fallback JSON retry, blank-page short-circuit), local
  concurrency clamping, live ``on_page_complete`` streaming, and
  ``response_recorder``.
- ``GroundedEngine`` live per-page callback streaming without duplicate
  post-run emissions.
"""

from __future__ import annotations

import asyncio
import base64
import io
from pathlib import Path
from typing import Any

import pytest
from PIL import Image, ImageDraw

from omniscribe.core.callbacks import BlockCallbackSet
from omniscribe.core.grounded.models import GroundedBlock, GroundedResponse
from omniscribe.core.grounded.prompted import PromptedGroundedOCR
from omniscribe.core.grounded.recovery import (
    FALLBACK_JSON_RECOVERY_PROMPT,
    deduplicate_tile_blocks,
    is_context_overflow_error,
    is_local_api_base,
    is_page_non_blank,
    is_truncated_response,
    remap_tile_blocks,
    resolve_effective_concurrency,
    split_page_into_tiles,
)
from omniscribe.core.workflows.grounded import GroundedEngine


def _make_blank_b64(width: int = 200, height: int = 400) -> str:
    img = Image.new("RGB", (width, height), "white")
    buf = io.BytesIO()
    img.save(buf, format="JPEG")
    return base64.b64encode(buf.getvalue()).decode("ascii")


def _make_ink_b64(width: int = 200, height: int = 400) -> str:
    img = Image.new("RGB", (width, height), "white")
    draw = ImageDraw.Draw(img)
    for y in range(20, height - 20, 30):
        draw.rectangle([20, y, width - 20, y + 8], fill="black")
    buf = io.BytesIO()
    img.save(buf, format="JPEG")
    return base64.b64encode(buf.getvalue()).decode("ascii")


class TestRecoveryPrimitives:
    @pytest.mark.parametrize(
        "url,expected",
        [
            ("http://localhost:1234/v1", True),
            ("http://127.0.0.1:11434/v1", True),
            ("http://[::1]:8000/v1", True),
            ("http://192.168.1.42:1234/v1", True),
            ("http://10.0.0.5:8000/v1", True),
            ("http://172.17.0.1:8000/v1", True),
            ("http://172.31.255.1:1234/v1", True),
            ("http://[fe80::1]:8000/v1", True),
            ("http://[fc00::1]:8000/v1", True),
            ("http://mac-studio.local:1234/v1", True),
            ("http://172.32.0.1:8000/v1", False),
            ("https://api.openai.com/v1", False),
            ("https://openrouter.ai/api/v1", False),
            ("", False),
        ],
    )
    def test_is_local_api_base(self, url: str, expected: bool) -> None:
        assert is_local_api_base(url) is expected

    def test_resolve_effective_concurrency(self) -> None:
        assert (
            resolve_effective_concurrency(
                "http://localhost:1234/v1", 4, clamp_local=True
            )
            == 1
        )
        assert (
            resolve_effective_concurrency(
                "http://localhost:1234/v1", 4, clamp_local=False
            )
            == 4
        )
        assert (
            resolve_effective_concurrency(
                "https://api.openai.com/v1", 4, clamp_local=True
            )
            == 4
        )
        assert (
            resolve_effective_concurrency(
                "https://api.openai.com/v1", 0, clamp_local=True
            )
            == 1
        )

    def test_is_page_non_blank(self) -> None:
        assert is_page_non_blank(_make_blank_b64()) is False
        assert is_page_non_blank(_make_ink_b64()) is True

    def test_is_context_overflow_error(self) -> None:
        assert is_context_overflow_error(
            RuntimeError("This model's maximum context length is 8192 tokens")
        )
        assert is_context_overflow_error(
            RuntimeError("context size exceeded while evaluating prompt")
        )
        assert is_context_overflow_error(RuntimeError("prompt is too long"))
        assert not is_context_overflow_error(
            RuntimeError("HTTP 503 service unavailable")
        )

    def test_is_truncated_response(self) -> None:
        # Unclosed JSON array
        assert is_truncated_response(
            '[{"bbox_2d": [0, 0, 100, 50], "content": "cut off',
            [],
            max_tokens=8192,
        )
        # Unclosed Chandra HTML div
        assert is_truncated_response(
            '<div data-bbox="0 0 100 50" data-label="Text">cut off without closing',
            [],
            max_tokens=8192,
        )
        # Complete JSON array is not truncated
        valid_block = GroundedBlock(bbox=[0.0, 0.0, 0.5, 0.1], text="ok", page_index=0)
        assert not is_truncated_response(
            '[{"bbox_2d": [0, 0, 500, 100], "content": "ok"}]',
            [valid_block],
            max_tokens=8192,
        )

    def test_split_remap_and_deduplicate_tiles(self) -> None:
        b64 = _make_ink_b64(width=200, height=400)
        tiles = split_page_into_tiles(b64, num_tiles=2, overlap=0.10)
        assert len(tiles) == 2
        assert tiles[0].y_start == pytest.approx(0.0)
        assert tiles[0].y_end > 0.5
        assert tiles[1].y_start < 0.5
        assert tiles[1].y_end == pytest.approx(1.0)

        # Same line appearing in the overlap band of both tiles should deduplicate.
        top_blocks = [
            GroundedBlock(bbox=[0.1, 0.1, 0.9, 0.2], text="Top header", page_index=0),
            GroundedBlock(
                bbox=[0.1, 0.85, 0.9, 0.95], text="Overlap line", page_index=0
            ),
        ]
        bot_blocks = [
            GroundedBlock(
                bbox=[0.1, 0.05, 0.9, 0.15], text="Overlap line", page_index=0
            ),
            GroundedBlock(
                bbox=[0.1, 0.8, 0.9, 0.9], text="Bottom footer", page_index=0
            ),
        ]
        remapped = remap_tile_blocks(top_blocks, tiles[0]) + remap_tile_blocks(
            bot_blocks, tiles[1]
        )
        deduped = deduplicate_tile_blocks(remapped)
        texts = [b.text for b in deduped]
        assert "Top header" in texts
        assert "Bottom footer" in texts
        assert texts.count("Overlap line") == 1

    def test_deduplicate_tile_blocks_uses_containment_for_seam_clipped_lines(
        self,
    ) -> None:
        clipped_top = GroundedBlock(
            bbox=[0.1, 0.49, 0.9, 0.51], text="Seam text", page_index=0
        )
        full_bottom = GroundedBlock(
            bbox=[0.1, 0.48, 0.9, 0.56], text="Seam text full line", page_index=0
        )
        deduped = deduplicate_tile_blocks([clipped_top, full_bottom])
        assert len(deduped) == 1
        assert deduped[0].text == "Seam text full line"


class TestPromptedAdaptiveRecoveryAndStreaming:
    async def test_context_overflow_triggers_tiled_recovery(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        backend = PromptedGroundedOCR(
            api_base="https://api.example.com/v1",
            model="datalab-to/chandra-ocr-2",
            tile_count=2,
            tile_overlap=0.10,
        )
        b64 = _make_ink_b64(200, 400)
        calls = 0

        async def _fake_call(
            image_b64: str, prompt: str | None = None, temperature: float = 0.0
        ) -> str:
            nonlocal calls
            calls += 1
            if calls == 1:
                raise RuntimeError("maximum context length exceeded")
            if calls == 2:
                return '<div data-bbox="100 100 900 200" data-label="Text">Top band text</div>'
            return '<div data-bbox="100 700 900 800" data-label="Text">Bottom band text</div>'

        monkeypatch.setattr(backend, "_call_with_retry", _fake_call)
        blocks = await backend._ocr_single_page(0, b64, 200, 400)

        assert calls == 3
        texts = [b.text for b in blocks]
        assert "Top band text" in texts
        assert "Bottom band text" in texts
        # Top block must stay in upper half, bottom block in lower half.
        top = next(b for b in blocks if b.text == "Top band text")
        bot = next(b for b in blocks if b.text == "Bottom band text")
        assert top.bbox[1] < 0.3
        assert bot.bbox[1] > 0.6

    async def test_truncated_output_triggers_tiled_recovery(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        backend = PromptedGroundedOCR(
            api_base="https://api.example.com/v1",
            model="zai-org/GLM-OCR",
            tile_count=2,
        )
        b64 = _make_ink_b64(200, 400)
        calls = 0

        async def _fake_call(
            image_b64: str, prompt: str | None = None, temperature: float = 0.0
        ) -> str:
            nonlocal calls
            calls += 1
            if calls == 1:
                # Truncated JSON mid-object
                return '[{"bbox_2d": [100, 50, 900, 100], "content": "Partial'
            if calls == 2:
                return '[{"bbox_2d": [100, 100, 900, 200], "content": "Tile one"}]'
            return '[{"bbox_2d": [100, 700, 900, 800], "content": "Tile two"}]'

        monkeypatch.setattr(backend, "_call_with_retry", _fake_call)
        blocks = await backend._ocr_single_page(0, b64, 200, 400)

        assert calls == 3
        assert {b.text for b in blocks} == {"Tile one", "Tile two"}

    async def test_malformed_non_blank_triggers_fallback_json_retry(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        backend = PromptedGroundedOCR(
            api_base="https://api.example.com/v1",
            model="datalab-to/chandra-ocr-2",
        )
        b64 = _make_ink_b64(200, 400)
        prompts_seen: list[str | None] = []

        async def _fake_call(
            image_b64: str, prompt: str | None = None, temperature: float = 0.0
        ) -> str:
            prompts_seen.append(prompt)
            if len(prompts_seen) == 1:
                return "Here is the document content in prose with no layout tags."
            return (
                '[{"bbox_2d": [100, 100, 900, 200], "content": "Recovered via JSON"}]'
            )

        monkeypatch.setattr(backend, "_call_with_retry", _fake_call)
        blocks = await backend._ocr_single_page(0, b64, 200, 400)

        assert len(prompts_seen) == 2
        assert prompts_seen[1] == FALLBACK_JSON_RECOVERY_PROMPT
        assert [b.text for b in blocks] == ["Recovered via JSON"]

    async def test_blank_page_skips_fallback_retry(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        backend = PromptedGroundedOCR(
            api_base="https://api.example.com/v1",
            model="datalab-to/chandra-ocr-2",
        )
        b64 = _make_blank_b64(200, 400)
        calls = 0

        async def _fake_call(
            image_b64: str, prompt: str | None = None, temperature: float = 0.0
        ) -> str:
            nonlocal calls
            calls += 1
            return ""

        monkeypatch.setattr(backend, "_call_with_retry", _fake_call)
        blocks = await backend._ocr_single_page(0, b64, 200, 400)

        assert calls == 1
        assert blocks == []

    async def test_effective_concurrency_clamps_localhost_when_enabled(self) -> None:
        local = PromptedGroundedOCR(
            api_base="http://localhost:1234/v1",
            concurrency=6,
            clamp_local_concurrency=True,
        )
        remote = PromptedGroundedOCR(
            api_base="https://api.example.com/v1",
            concurrency=6,
            clamp_local_concurrency=True,
        )
        assert local.effective_concurrency == 1
        assert remote.effective_concurrency == 6

    async def test_live_on_page_complete_and_response_recorder(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        recorded: list[tuple[int, str, int, int]] = []
        streamed: list[tuple[int, list[str]]] = []
        page1_gate = asyncio.Event()
        page0_streamed = asyncio.Event()

        backend = PromptedGroundedOCR(
            api_base="https://api.example.com/v1",
            model="datalab-to/chandra-ocr-2",
            concurrency=2,
            response_recorder=lambda idx, raw, w, h: recorded.append((idx, raw, w, h)),
        )
        ink = _make_ink_b64(100, 100)

        async def _fake_images(path: str) -> list[tuple[str, int, int]]:
            return [(ink, 100, 100), (ink, 100, 100)]

        call_num = 0

        async def _fake_call(
            image_b64: str, prompt: str | None = None, temperature: float = 0.0
        ) -> str:
            nonlocal call_num
            my_idx = call_num
            call_num += 1
            if my_idx == 1:
                await page1_gate.wait()
            return f'<div data-bbox="100 100 900 200" data-label="Text">Page {my_idx}</div>'

        async def _on_page(page_idx: int, blocks: list[GroundedBlock]) -> None:
            streamed.append((page_idx, [b.text for b in blocks]))
            if page_idx == 0:
                page0_streamed.set()

        monkeypatch.setattr(backend, "_get_page_images", _fake_images)
        monkeypatch.setattr(backend, "_call_with_retry", _fake_call)

        task = asyncio.create_task(
            backend.ocr_document("in.pdf", on_page_complete=_on_page)
        )
        # Page 0 must stream live BEFORE page 1 is even unblocked!
        await asyncio.wait_for(page0_streamed.wait(), timeout=5.0)
        assert streamed == [(0, ["Page 0"])]
        page1_gate.set()
        resp = await asyncio.wait_for(task, timeout=5.0)

        assert len(resp.blocks) == 2
        assert len(recorded) == 2
        assert {r[0] for r in recorded} == {0, 1}


class TestGroundedEngineLiveStreamingNoDuplicates:
    async def test_live_streamed_pages_are_not_emitted_twice(self) -> None:
        emitted_blocks: list[tuple[int, str]] = []
        emitted_pages: list[int] = []

        async def on_block(
            p: int, bi: int, bbox: list[float], text: str, kind: str, conf: float | None
        ) -> None:
            emitted_blocks.append((p, text))

        async def on_page_complete(p: int) -> None:
            emitted_pages.append(p)

        class _LiveBackend:
            async def ocr_document(
                self,
                pdf_path: str,
                *args: Any,
                on_page_complete: Any = None,
                **kwargs: Any,
            ) -> GroundedResponse:
                b0 = [GroundedBlock(page_index=0, bbox=[0.1, 0.1, 0.9, 0.2], text="P0")]
                b1 = [GroundedBlock(page_index=1, bbox=[0.1, 0.1, 0.9, 0.2], text="P1")]
                if on_page_complete is not None:
                    await on_page_complete(0, b0)
                    await on_page_complete(1, b1)
                return GroundedResponse(
                    blocks=b0 + b1,
                    page_sizes=[(100, 100), (100, 100)],
                )

        engine = GroundedEngine(
            grounded_backend=_LiveBackend(),
            output_writer=lambda *args: None,
            block_callbacks=BlockCallbackSet(
                on_block=on_block, on_page_complete=on_page_complete
            ),
        )
        await engine.execute("in.pdf", "out.pdf")

        assert emitted_blocks == [(0, "P0"), (1, "P1")]
        assert emitted_pages == [0, 1]


class TestWave1RecoveryRasterAndExifFixes:
    async def test_ocr_crop_uses_preprocessed_active_page_image(
        self, tmp_path: Path
    ) -> None:
        raw_img = Image.new("RGB", (100, 100), "white")
        raw_buf = io.BytesIO()
        raw_img.save(raw_buf, format="JPEG")
        raw_b64 = base64.b64encode(raw_buf.getvalue()).decode("ascii")

        prep_img = Image.new("RGB", (100, 100), "black")
        prep_buf = io.BytesIO()
        prep_img.save(prep_buf, format="JPEG")
        prep_b64 = base64.b64encode(prep_buf.getvalue()).decode("ascii")

        class _FlipPreprocessor:
            def preprocess(self, images: Any, options: Any) -> Any:
                from omniscribe.core.imaging.page_preprocess import (
                    PagePreprocessingResult,
                )

                return PagePreprocessingResult(
                    images=dict.fromkeys(images, prep_b64),
                    metadata={idx: {"enabled": True} for idx in images},
                )

        backend = PromptedGroundedOCR(
            api_base="https://api.example.com/v1",
            model="datalab-to/chandra-ocr-2",
            page_preprocessor=_FlipPreprocessor(),
        )
        captured_crops: list[str] = []

        async def _fake_call(
            image_b64: str, prompt: str | None = None, temperature: float = 0.0
        ) -> str:
            if prompt and "cropped image" in prompt:
                captured_crops.append(image_b64)
                return "Cropped text"
            return '<div data-bbox="100 100 900 200" data-label="Text">Ok</div>'

        backend._get_page_images = lambda *a, **kw: asyncio.sleep(  # type: ignore[method-assign]
            0, result=[(raw_b64, 100, 100)]
        )
        backend._call_with_retry = _fake_call  # type: ignore[method-assign]

        from omniscribe.core.imaging.page_preprocess import PagePreprocessingOptions

        pdf_file = str(tmp_path / "doc.pdf")
        await backend.ocr_document(
            pdf_file,
            preprocessing_options=PagePreprocessingOptions(enabled=True, deskew=True),
        )
        repaired = await backend.ocr_crop(pdf_file, 0, [0.1, 0.1, 0.9, 0.2])
        assert repaired == "Cropped text"
        assert len(captured_crops) == 1
        import numpy as np

        with Image.open(io.BytesIO(base64.b64decode(captured_crops[0]))) as crop_img:
            mean_val = float(np.asarray(crop_img.convert("L"), dtype=np.float32).mean())
        assert mean_val < 20.0

    async def test_http_500_context_overflow_fails_fast_and_tiles_with_crops(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from omniscribe.core.ocr.resilience import CircuitState, is_transient_error

        class _Http500Overflow(RuntimeError):
            status_code = 500

        exc = _Http500Overflow("This model's maximum context length is 4096 tokens")
        assert is_transient_error(exc) is False

        backend = PromptedGroundedOCR(
            api_base="https://api.example.com/v1",
            model="datalab-to/chandra-ocr-2",
            tile_count=2,
        )
        b64 = _make_ink_b64(200, 400)
        call_count = 0

        async def _fake_call_llm(**kwargs: Any) -> str:
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                raise exc
            if call_count == 2:
                return '<div data-bbox="100 100 900 300" data-label="Figure"></div>'
            return '<div data-bbox="100 600 900 800" data-label="Text">Bottom</div>'

        monkeypatch.setattr(
            "omniscribe.core.grounded.prompted.call_llm", _fake_call_llm
        )
        blocks = await backend._ocr_single_page(0, b64, 200, 400)

        assert call_count == 3  # 1 overflow (no retry!) + 2 tiles
        assert backend.circuit_breaker.state == CircuitState.CLOSED
        fig = next(b for b in blocks if b.label == "figure")
        assert fig.image_bytes is not None

    def test_rasterize_pages_subset_and_cap(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import pymupdf as fitz

        from omniscribe.core.grounded.rasterize import _rasterize_to_jpeg_pages

        pdf_path = tmp_path / "four_pages.pdf"
        doc = fitz.open()
        for idx in range(4):
            page = doc.new_page(width=200, height=300)
            page.insert_text((20, 40), f"Page {idx + 1}")
        doc.save(str(pdf_path))
        doc.close()

        monkeypatch.setenv("OMNISCRIBE_MAX_PAGES", "2")
        pages = _rasterize_to_jpeg_pages(str(pdf_path), 1024, 150, pages="2,4")
        assert len(pages) == 4
        assert pages[0] == ("", 0, 0)
        assert pages[1][0] != ""
        assert pages[2] == ("", 0, 0)
        assert pages[3][0] != ""

    def test_exif_orientation_transposed_in_grounded_and_embedder(
        self, tmp_path: Path
    ) -> None:
        import pymupdf as fitz

        from omniscribe.core.grounded.rasterize import _rasterize_to_jpeg_pages
        from omniscribe.core.pdf.embedder_helpers import _embed_from_image_input

        # Create a 40x20 image with EXIF Orientation=6 (90 deg CW -> 20x40 upright)
        img_path = tmp_path / "rotated.jpg"
        img = Image.new("RGB", (40, 20), "white")
        exif = img.getexif()
        exif[0x0112] = 6
        img.save(str(img_path), format="JPEG", exif=exif.tobytes())

        raster_pages = _rasterize_to_jpeg_pages(str(img_path), 1024, 150)
        assert len(raster_pages) == 1
        _, w, h = raster_pages[0]
        assert (w, h) == (20, 40)

        out_pdf = tmp_path / "out.pdf"
        _embed_from_image_input(
            str(img_path), out_pdf, {0: [([0.1, 0.1, 0.9, 0.3], "Hi")]}
        )
        doc = fitz.open(str(out_pdf))
        try:
            rect = doc[0].rect
            assert (rect.width, rect.height) == pytest.approx((20.0, 40.0))
        finally:
            doc.close()
