"""Prompted grounded OCR backend (Qwen-VL and friends).

:class:`PromptedGroundedOCR` is the default grounded backend for any
OpenAI-compatible VLM that emits ``{"bbox_2d": [...], "content": "..."}``
JSON when prompted — confirmed for Qwen2.5-VL (line-level, wrapped in
fences) and Qwen3-VL (line-level, bare JSON). Should also work for
MiniCPM-V, InternVL, etc.

It handles its own rasterization (one VLM call per page) and emits
per-page progress; the OCRPipeline calls ``ocr_document(pdf_path)``
directly and lets this backend double as its own PDF loader.

Reuses :mod:`omniscribe.core.ocr.client` for ``ensure_model_loaded``
so a typo in ``--model`` fails fast with the same diagnostic as the
hybrid path (issue #7 — the grounded path was the original
reproducer for that bug class).
"""

from __future__ import annotations

import asyncio
import inspect
import logging
import os
from collections.abc import Callable, Mapping, Sequence

import httpx
from openai import AsyncOpenAI

from omniscribe.core.grounded.models import (
    GroundedBlock,
    GroundedResponse,
    PageCompleteCallback,
    ProgressCallback,
    WarningCallback,
)
from omniscribe.core.grounded.parsers import parse_grounded_output
from omniscribe.core.grounded.profiles import (
    DEFAULT_GROUNDING_PROMPT,
    GENERIC_JSON_PROFILE,
    GROUNDED_OCR_SYSTEM_MESSAGE,
    GROUNDED_PROMPT_VERSION,
    GroundedModelProfile,
    resolve_grounded_profile,
)
from omniscribe.core.grounded.rasterize import _rasterize_to_jpeg_pages
from omniscribe.core.grounded.recovery import (
    FALLBACK_JSON_RECOVERY_PROMPT,
    deduplicate_tile_blocks,
    is_context_overflow_error,
    is_page_non_blank,
    is_truncated_response,
    remap_tile_blocks,
    resolve_effective_concurrency,
    split_page_into_tiles,
)
from omniscribe.core.imaging.page_preprocess import (
    PagePreprocessingOptions,
    PagePreprocessor,
)
from omniscribe.core.llm.client import call_llm
from omniscribe.core.llm.temperatures import TEMPERATURE_GROUNDED
from omniscribe.core.ocr import (
    LLMBalanceError,
    ModelNotLoadedError,
    _format_model_not_loaded,
    _list_loaded_model_ids,
    _model_in_loaded,
)
from omniscribe.core.ocr.prompts import (
    model_supports_system_role as _model_supports_system_role,
)
from omniscribe.core.ocr.resilience import (
    CircuitOpenError,
    get_default_circuit_breaker_registry,
    is_transient_error,
)
from omniscribe.core.workflows.base import CancelCheck, OCRCancelled
from omniscribe.utils.prompt_safety import sanitize_prompt_input
from omniscribe.utils.security import create_pinned_client

logger = logging.getLogger(__name__)

CROP_OCR_PROMPT = (
    "You are a precise OCR engine. Transcribe EVERY line of text visible "
    "in this cropped image, preserving line breaks. If the crop is blank "
    "or contains no readable text, return an empty string. Do not "
    "paraphrase, summarize, or add commentary. Output the text only — "
    "no JSON, no markdown fences, no leading or trailing prose."
)

REPAIR_CROP_PROMPT = (
    "You are a precise OCR engine. A previous attempt at reading this "
    "cropped region produced:\n\n{previous_text}\n\nThat reading was "
    "REJECTED ({rejection_reason}). Re-transcribe EVERY line of text in "
    "the image carefully; keep line breaks; return only the corrected "
    "text — no commentary. If the crop is blank, return an empty string."
)


def _extract_grounded_crops(
    b64: str, blocks: list[GroundedBlock], w: int, h: int
) -> None:
    if not any(b.label in ("image", "figure") for b in blocks):
        return
    import base64
    import io

    from PIL import Image

    img_data = base64.b64decode(b64)
    with Image.open(io.BytesIO(img_data)) as img:
        for b in blocks:
            if b.label in ("image", "figure"):
                crop_box = (
                    b.bbox[0] * w,
                    b.bbox[1] * h,
                    b.bbox[2] * w,
                    b.bbox[3] * h,
                )
                crop_box = (
                    max(0, min(w, crop_box[0])),
                    max(0, min(h, crop_box[1])),
                    max(0, min(w, crop_box[2])),
                    max(0, min(h, crop_box[3])),
                )
                if crop_box[2] > crop_box[0] and crop_box[3] > crop_box[1]:
                    cropped = img.crop(crop_box)
                    buf = io.BytesIO()
                    cropped.save(buf, format="PNG")
                    b.image_bytes = buf.getvalue()


def _crop_normalized(b64: str, bbox: Sequence[float], w: int, h: int) -> str | None:
    """Crop a normalized ``[x0, y0, x1, y1]`` bbox out of a page JPEG.

    F1.17 audit fix: the prior implementation used 5% padding and
    JPEG quality 90, while the hybrid path's
    :func:`omniscribe.utils.image.crop_for_ocr_from_image` uses 0.5%
    padding and quality 85. The two values produce measurably
    different JPEG/PSNR characteristics, which broke the OCR
    trust-score calibration parity — a block that scored 0.6 on the
    hybrid path might score 0.4 on the grounded path purely because
    of the JPEG/PSNR difference, not because the text quality
    differed. We now import the canonical constants from
    :mod:`omniscribe.utils.image` and use them here so a future
    maintainer changing one updates both at once.

    Returns ``None`` when the (clamped) box degenerates. Runs in a
    worker thread — PIL decode/crop/encode is blocking CPU work.
    """
    import base64 as _b64
    import io

    from PIL import Image

    from omniscribe.utils.image import (
        DEFAULT_CROP_PADDING,
        DEFAULT_CROP_QUALITY,
    )

    pad_x = DEFAULT_CROP_PADDING * max(bbox[2] - bbox[0], 0.0)
    pad_y = DEFAULT_CROP_PADDING * max(bbox[3] - bbox[1], 0.0)
    box = (
        max(0, int((bbox[0] - pad_x) * w)),
        max(0, int((bbox[1] - pad_y) * h)),
        min(w, int((bbox[2] + pad_x) * w)),
        min(h, int((bbox[3] + pad_y) * h)),
    )
    if box[2] <= box[0] or box[3] <= box[1]:
        return None
    with Image.open(io.BytesIO(_b64.b64decode(b64))) as img:
        buf = io.BytesIO()
        img.crop(box).save(buf, format="JPEG", quality=DEFAULT_CROP_QUALITY)
    return _b64.b64encode(buf.getvalue()).decode("ascii")


class PromptedGroundedOCR:
    """Grounded backend built on an OpenAI-compatible vision LLM endpoint.

    Works with any VLM that emits ``{bbox_2d:[...], content:"..."}`` when asked.

    Usage::

        backend = PromptedGroundedOCR(
            api_base="http://localhost:1234/v1",
            model="qwen/qwen3-vl-8b",
        )
        pipe = OCRPipeline(pdf_handler=PDFHandler(), grounded_backend=backend)
        await pipe.run("in.pdf", "out.pdf")
    """

    def __init__(
        self,
        api_base: str | None = None,
        model: str | None = None,
        api_key: str | None = None,
        max_image_dim: int = 1024,
        dpi: int = 150,
        prompt: str | None = None,
        timeout_s: float = 240.0,
        max_tokens: int = 8192,
        concurrency: int = 1,
        resolved_ip: str | None = None,
        profile: str | GroundedModelProfile | None = None,
        page_preprocessor: PagePreprocessor | None = None,
        *,
        clamp_local_concurrency: bool = False,
        enable_adaptive_recovery: bool = True,
        tile_count: int = 2,
        tile_overlap: float = 0.10,
        response_recorder: Callable[[int, str, int, int], None] | None = None,
        replay_responses: Mapping[int, str] | None = None,
    ):
        # H2/H4 audit fix: read LLM coordinates from load_settings()
        # rather than os.getenv so the centralised configuration is the
        # single source of truth. The retry/breaker knobs below still
        # use os.getenv for now (the audit flagged only the api_base /
        # api_key / model fields as a residual gap from the F1.9 fix).
        from omniscribe.config import DEFAULT_GROUNDED_MODEL, load_settings

        settings = load_settings()
        # Honor .env / environment overrides the same way OCRProcessor does,
        # so a user with `LLM_API_BASE` set in .env doesn't have to also pass
        # `--api-base` when switching to --grounded.
        self.api_base: str = (
            api_base or settings.llm_api_base or "http://localhost:1234/v1"
        )
        self.model: str = model or settings.llm_model or DEFAULT_GROUNDED_MODEL
        self.api_key: str = (
            api_key if api_key is not None else (settings.llm_api_key or "lm-studio")
        )
        if isinstance(profile, GroundedModelProfile):
            self.profile: GroundedModelProfile = profile
        else:
            self.profile = resolve_grounded_profile(
                self.model, explicit_profile=profile
            )
        self.max_image_dim = max_image_dim
        self.dpi = dpi
        self.prompt = prompt if prompt is not None else self.profile.prompt
        self.timeout_s = timeout_s
        self.max_tokens = max_tokens
        self.concurrency = concurrency
        self.page_preprocessor = page_preprocessor
        self.clamp_local_concurrency = clamp_local_concurrency
        self.enable_adaptive_recovery = enable_adaptive_recovery
        self.tile_count = max(2, int(tile_count))
        self.tile_overlap = float(tile_overlap)
        self.response_recorder = response_recorder
        self.replay_responses = replay_responses
        # SSRF pin, same contract as ``core.ocr.processor.OCRProcessor``:
        # ``resolved_ip`` is the address ``check_ssrf_target_sync`` already
        # approved, and every outbound call on this backend reuses it instead
        # of re-resolving ``api_base`` on connect. Released in :meth:`aclose`.
        self._pinned_http_client: httpx.AsyncClient | None = (
            create_pinned_client(self.api_base, resolved_ip) if resolved_ip else None
        )
        # Same resilience policy as the hybrid OCRProcessor: retry
        # transient errors with backoff, fail fast once the endpoint is
        # deemed down. Env overrides: OMNISCRIBE_LLM_MAX_RETRIES,
        # OMNISCRIBE_LLM_RETRY_BASE_DELAY, OMNISCRIBE_CB_*.
        self.max_retries = int(os.getenv("OMNISCRIBE_LLM_MAX_RETRIES", "2"))
        self.retry_base_delay_s = float(
            os.getenv("OMNISCRIBE_LLM_RETRY_BASE_DELAY", "1.0")
        )
        self.circuit_breaker = get_default_circuit_breaker_registry().get_or_create(
            self.api_base, self.model
        )
        # Audit P2-9: per-instance page-image cache. ``ocr_crop`` (quality
        # repair on the grounded path) used to re-rasterize the whole
        # document for every repaired block; ``ocr_document`` already paid
        # for the same rasterization seconds earlier. The cache is keyed by
        # path + file stat + raster settings (stat best-effort so test
        # doubles can pass dummy paths), and the backend instance is
        # constructed per request, so the cache lives exactly as long as
        # one run.
        self._raster_cache: dict[
            tuple[str, int, int, int, int], list[tuple[str, int, int]]
        ] = {}
        self._subset_raster_cache: dict[
            tuple[str, int, int, int, int, str], list[tuple[str, int, int]]
        ] = {}
        self._active_page_images: dict[str, list[tuple[str, int, int]]] = {}

    @property
    def effective_concurrency(self) -> int:
        """Bounded concurrency, clamping loopback/LAN endpoints to 1 when enabled."""
        return resolve_effective_concurrency(
            self.api_base,
            self.concurrency,
            clamp_local=self.clamp_local_concurrency,
        )

    async def _get_page_images(
        self, input_path: str, pages: str | None = None
    ) -> list[tuple[str, int, int]]:
        """Rasterize ``input_path`` once per (path, stat, settings[, pages]) tuple.

        Shared by :meth:`ocr_document` and :meth:`ocr_crop` so the repair
        loop reuses the main-pass rasterization instead of re-opening the
        PDF per below-target block.
        """
        try:
            st = os.stat(input_path)
            stat_key = (int(st.st_mtime_ns), int(st.st_size))
        except OSError:
            stat_key = (-1, -1)
        pages_key = pages.strip() if pages and pages.strip() else None
        base_key = (
            input_path,
            stat_key[0],
            stat_key[1],
            self.max_image_dim,
            self.dpi,
        )
        if pages_key is None:
            cached = self._raster_cache.get(base_key)
        else:
            cached = self._subset_raster_cache.get((*base_key, pages_key))
        if cached is not None:
            return cached
        raster_sig = inspect.signature(_rasterize_to_jpeg_pages)
        accepts_pages = "pages" in raster_sig.parameters or any(
            p.kind == inspect.Parameter.VAR_KEYWORD
            for p in raster_sig.parameters.values()
        )
        if pages_key is not None and accepts_pages:
            page_imgs = await asyncio.to_thread(
                _rasterize_to_jpeg_pages,
                input_path,
                self.max_image_dim,
                self.dpi,
                pages=pages_key,
            )
        else:
            page_imgs = await asyncio.to_thread(
                _rasterize_to_jpeg_pages,
                input_path,
                self.max_image_dim,
                self.dpi,
            )
        if pages_key is None:
            self._raster_cache[base_key] = page_imgs
        else:
            self._subset_raster_cache[(*base_key, pages_key)] = page_imgs
        return page_imgs

    async def _load_page_images(
        self, pdf_path: str, pages: str | None
    ) -> list[tuple[str, int, int]]:
        pages_spec = pages.strip() if pages and pages.strip() else None
        if (
            pages_spec is not None
            and "pages" in inspect.signature(self._get_page_images).parameters
        ):
            return await self._get_page_images(pdf_path, pages=pages_spec)
        return await self._get_page_images(pdf_path)

    async def ensure_model_loaded(self) -> None:
        """Pre-flight check that ``self.model`` is loaded on the server.

        Mirrors :meth:`OCRProcessor.ensure_model_loaded` so users on
        ``--grounded`` get the same fail-fast safety net. The grounded
        path is in fact the path that originally surfaced this bug
        (issue #7) — the user had OlmOCR loaded but requested Qwen3-VL,
        and LM Studio silently served bad OCR from the wrong model.
        """
        client = AsyncOpenAI(
            base_url=self.api_base,
            api_key=self.api_key,
            http_client=self._pinned_http_client,
        )
        try:
            loaded = await _list_loaded_model_ids(client, self.api_base)
            if not _model_in_loaded(self.model, loaded):
                raise ModelNotLoadedError(
                    _format_model_not_loaded(self.api_base, self.model, loaded)
                )
        finally:
            close_method = getattr(client, "close", None)
            if callable(close_method):
                res = close_method()
                if asyncio.iscoroutine(res):
                    await res

    async def aclose(self) -> None:
        """Release the SSRF-pinned transport when this backend owns one.

        ``call_llm`` and the ephemeral ``AsyncOpenAI`` above never close an
        injected client, so this backend keeps that responsibility — the same
        ownership rule :class:`~omniscribe.core.ocr.processor.OCRProcessor`
        follows. Idempotent: a second call is a no-op.
        """
        self._active_page_images.clear()
        pinned = getattr(self, "_pinned_http_client", None)
        if pinned is not None:
            self._pinned_http_client = None
            await pinned.aclose()

    async def ocr_crop(
        self,
        input_path: str,
        page_index: int,
        bbox: Sequence[float],
        *,
        previous_text: str = "",
        attempt: int = 1,
    ) -> str:
        """Re-OCR a single normalized-bbox crop from one page.

        Used by the quality repair loop on the grounded path. The engine
        feature-detects this method (``hasattr``) — it is intentionally
        NOT part of the :class:`GroundedOCRBackend` protocol, so adding
        it changes no existing backend contract.

        ``previous_text`` / ``attempt`` come from the repair loop: when a
        previous reading exists, the prompt switches to
        :data:`REPAIR_CROP_PROMPT` and the temperature rises with the
        attempt number (capped at 0.3) so retries explore instead of
        repeating the same misread.

        Audit P2-9: page images come from the per-instance raster cache
        populated by :meth:`ocr_document`, so repair no longer
        re-rasterizes the full PDF per repaired block.
        """
        page_imgs = self._active_page_images.get(input_path)
        if (
            page_imgs is None
            or page_index < 0
            or page_index >= len(page_imgs)
            or not page_imgs[page_index][0]
        ):
            page_imgs = await self._get_page_images(input_path)
        if page_index < 0 or page_index >= len(page_imgs):
            raise ValueError(
                f"page_index {page_index} out of range "
                f"({len(page_imgs)} pages rasterized)"
            )
        b64, w, h = page_imgs[page_index]
        crop_b64 = await asyncio.to_thread(_crop_normalized, b64, bbox, w, h)
        if crop_b64 is None:
            return ""
        if previous_text:
            prompt = REPAIR_CROP_PROMPT.format(
                previous_text=sanitize_prompt_input(previous_text),
                rejection_reason="confidence below target or garbled",
            )
            temperature = min(TEMPERATURE_GROUNDED + 0.1 * (attempt - 1), 0.3)
        else:
            prompt = CROP_OCR_PROMPT
            temperature = TEMPERATURE_GROUNDED
        text = await self._call_with_retry(
            crop_b64, prompt=prompt, temperature=temperature
        )
        return text.strip()

    async def _call_with_retry(
        self,
        image_b64: str,
        prompt: str | None = None,
        temperature: float = TEMPERATURE_GROUNDED,
    ) -> str:
        """One grounded VLM page call with retry + circuit-breaker protection.

        Same policy as :meth:`OCRProcessor._chat`: transient failures are
        retried with exponential backoff (capped at 8s); permanent failures
        raise immediately; the shared circuit breaker fails fast once the
        endpoint is deemed down so remaining pages don't each burn a timeout.
        """
        await self.circuit_breaker.check()

        last_exc: BaseException | None = None
        for attempt in range(self.max_retries + 1):
            if attempt > 0:
                await self.circuit_breaker.check()
            try:
                text = await call_llm(
                    model=self.model,
                    api_base=self.api_base,
                    api_key=self.api_key,
                    temperature=temperature,
                    max_tokens=self.max_tokens,
                    timeout=self.timeout_s,
                    http_client=self._pinned_http_client,
                    system_prompt=(
                        self.profile.system_prompt
                        if (
                            self.profile.system_prompt is not None
                            and _model_supports_system_role(self.model)
                        )
                        else None
                    ),
                    messages=[
                        {
                            "role": "user",
                            "content": [
                                {"type": "text", "text": prompt or self.prompt},
                                {
                                    "type": "image_url",
                                    "image_url": {
                                        "url": f"data:image/jpeg;base64,{image_b64}",
                                    },
                                },
                            ],
                        }
                    ],
                )
                await self.circuit_breaker.record_success()
                return text
            except Exception as e:
                last_exc = e
                if not is_context_overflow_error(e):
                    await self.circuit_breaker.record_failure()
                if not is_transient_error(e):
                    break
                if attempt < self.max_retries:
                    delay = min(self.retry_base_delay_s * (2**attempt), 8.0)
                    logger.warning(
                        "Transient grounded OCR error (attempt %d/%d), "
                        "retrying in %.1fs: %s: %s",
                        attempt + 1,
                        self.max_retries + 1,
                        delay,
                        type(e).__name__,
                        e,
                    )
                    await asyncio.sleep(delay)

        if last_exc is None:
            raise RuntimeError("Exhausted retries without exception")
        raise last_exc

    async def _apply_preprocessing(
        self,
        page_imgs: list[tuple[str, int, int]],
        page_indices: list[int],
        preprocessing_options: PagePreprocessingOptions | None,
    ) -> tuple[list[tuple[str, int, int]], dict[int, dict[str, object]] | None]:
        """Run optional page preprocessing on selected pages before VLM calls."""
        if (
            self.page_preprocessor is None
            or preprocessing_options is None
            or not preprocessing_options.enabled
        ):
            return page_imgs, None

        import base64
        import io

        from PIL import Image

        selected_map = {idx: page_imgs[idx][0] for idx in page_indices}
        result = await asyncio.to_thread(
            self.page_preprocessor.preprocess, selected_map, preprocessing_options
        )
        updated = list(page_imgs)

        def _measure_updated() -> None:
            for idx, new_b64 in result.images.items():
                if idx < 0 or idx >= len(updated):
                    continue
                if new_b64 == updated[idx][0]:
                    continue
                try:
                    with Image.open(io.BytesIO(base64.b64decode(new_b64))) as img:
                        updated[idx] = (new_b64, img.width, img.height)
                except Exception:
                    updated[idx] = (new_b64, updated[idx][1], updated[idx][2])

        await asyncio.to_thread(_measure_updated)
        return updated, (result.metadata or None)

    async def _ocr_page_tiled(
        self,
        b64: str,
        page_idx: int,
        cancel_check: CancelCheck | None = None,
    ) -> list[GroundedBlock]:
        """Split a dense/overflowing page into overlapping horizontal bands and merge."""
        tiles = await asyncio.to_thread(
            split_page_into_tiles,
            b64,
            num_tiles=self.tile_count,
            overlap=self.tile_overlap,
        )
        if not tiles:
            return []

        merged: list[GroundedBlock] = []
        for tile in tiles:
            if cancel_check is not None and cancel_check():
                raise OCRCancelled(
                    f"Grounded OCR cancelled during tiled recovery on page {page_idx + 1}."
                )
            tile_text = (await self._call_with_retry(tile.image_b64)).strip()
            tile_blocks = parse_grounded_output(
                tile_text, page_idx, tile.width, tile.height, profile=self.profile
            )
            merged.extend(remap_tile_blocks(tile_blocks, tile))
        return deduplicate_tile_blocks(merged)

    async def _recover_blocks_if_needed(
        self,
        *,
        page_idx: int,
        b64: str,
        w: int,
        h: int,
        raw_text: str,
        blocks: list[GroundedBlock],
        cancel_check: CancelCheck | None,
    ) -> list[GroundedBlock]:
        """Run Tier-2 truncation tiling and Tier-1 non-blank JSON fallback retry."""
        if not self.enable_adaptive_recovery:
            return blocks

        # Tier 2: mid-stream truncation on dense pages -> overlapping band tiling.
        if is_truncated_response(raw_text, blocks, max_tokens=self.max_tokens):
            logger.warning(
                "Detected truncated grounded output on page %d (%d blocks); "
                "retrying via %d-band tiling.",
                page_idx,
                len(blocks),
                self.tile_count,
            )
            try:
                tiled_blocks = await self._ocr_page_tiled(b64, page_idx, cancel_check)
                if len(tiled_blocks) > len(blocks):
                    blocks = tiled_blocks
            except (CircuitOpenError, OCRCancelled, LLMBalanceError):
                raise
            except Exception as tile_exc:
                logger.warning(
                    "Tiled recovery failed on page %d; keeping partial blocks: %s",
                    page_idx,
                    tile_exc,
                )

        # Tier 1: unparseable / empty response on an ink-bearing page -> corrective JSON retry.
        if not blocks and await asyncio.to_thread(is_page_non_blank, b64):
            if cancel_check is not None and cancel_check():
                raise OCRCancelled(
                    f"Grounded OCR cancelled before retry on page {page_idx + 1}."
                )
            logger.info(
                "Empty/unparseable grounded response on non-blank page %d; "
                "retrying with corrective fallback prompt.",
                page_idx,
            )
            try:
                retry_text = (
                    await self._call_with_retry(
                        b64,
                        prompt=FALLBACK_JSON_RECOVERY_PROMPT,
                        temperature=min(TEMPERATURE_GROUNDED + 0.1, 0.3),
                    )
                ).strip()
                blocks = parse_grounded_output(
                    retry_text, page_idx, w, h, profile=GENERIC_JSON_PROFILE
                )
            except (CircuitOpenError, OCRCancelled, LLMBalanceError):
                raise
            except Exception as retry_exc:
                logger.warning(
                    "Corrective retry failed on page %d: %s", page_idx, retry_exc
                )
        return blocks

    async def _ocr_single_page(
        self,
        page_idx: int,
        b64: str,
        w: int,
        h: int,
        cancel_check: CancelCheck | None = None,
    ) -> list[GroundedBlock]:
        """Run grounded OCR for one page with adaptive overflow/truncation/malformed recovery."""
        if self.replay_responses is not None:
            if page_idx not in self.replay_responses:
                raise RuntimeError(
                    f"No replayed grounded response for page_index={page_idx}"
                )
            raw_text = self.replay_responses[page_idx].strip()
        else:
            try:
                raw_text = (await self._call_with_retry(b64)).strip()
            except (CircuitOpenError, OCRCancelled, LLMBalanceError):
                raise
            except Exception as exc:
                if self.enable_adaptive_recovery and is_context_overflow_error(exc):
                    logger.warning(
                        "Context overflow on page %d (%s); retrying via %d-band tiling.",
                        page_idx,
                        exc,
                        self.tile_count,
                    )
                    blocks = await self._ocr_page_tiled(b64, page_idx, cancel_check)
                    if any(b.label in ("image", "figure") for b in blocks):
                        await asyncio.to_thread(
                            _extract_grounded_crops, b64, blocks, w, h
                        )
                    return blocks
                raise

        if self.response_recorder is not None:
            self.response_recorder(page_idx, raw_text, w, h)

        blocks = parse_grounded_output(raw_text, page_idx, w, h, profile=self.profile)
        blocks = await self._recover_blocks_if_needed(
            page_idx=page_idx,
            b64=b64,
            w=w,
            h=h,
            raw_text=raw_text,
            blocks=blocks,
            cancel_check=cancel_check,
        )

        if any(b.label in ("image", "figure") for b in blocks):
            await asyncio.to_thread(_extract_grounded_crops, b64, blocks, w, h)
        return blocks

    async def ocr_document(
        self,
        pdf_path: str,
        progress: ProgressCallback | None = None,
        on_warning: WarningCallback | None = None,
        *,
        pages: str | None = None,
        cancel_check: CancelCheck | None = None,
        preprocessing_options: PagePreprocessingOptions | None = None,
        on_page_complete: PageCompleteCallback | None = None,
    ) -> GroundedResponse:
        # 1. Rasterize every page, remembering dimensions.
        page_imgs = await self._load_page_images(pdf_path, pages)
        from omniscribe.core.pdf.page_range import parse_page_range_with_total

        page_indices = (
            parse_page_range_with_total(pages, len(page_imgs))
            if pages and pages.strip()
            else list(range(len(page_imgs)))
        )
        if not page_indices:
            raise ValueError("The selected page range contains no document pages.")

        page_imgs, page_metadata = await self._apply_preprocessing(
            page_imgs, page_indices, preprocessing_options
        )
        self._active_page_images[pdf_path] = page_imgs

        # 2. Call the VLM per page, streaming progress & page blocks as each completes.
        sem = asyncio.Semaphore(self.effective_concurrency)
        total_pages = len(page_indices)

        async def run_one(
            page_idx: int,
        ) -> tuple[int, list[GroundedBlock], BaseException | None]:
            b64, w, h = page_imgs[page_idx]
            async with sem:
                if cancel_check is not None and cancel_check():
                    raise OCRCancelled(
                        f"Grounded OCR cancelled before page {page_idx + 1}."
                    )
                try:
                    blocks = await self._ocr_single_page(
                        page_idx, b64, w, h, cancel_check
                    )
                    return page_idx, blocks, None
                except (CircuitOpenError, OCRCancelled, LLMBalanceError):
                    raise
                except Exception as e:
                    logger.warning(
                        f"grounded OCR failed for page {page_idx}: "
                        f"{type(e).__name__}: {e}"
                    )
                    return page_idx, [], e

        tasks = [asyncio.create_task(run_one(i)) for i in page_indices]
        blocks_by_page: dict[int, list[GroundedBlock]] = {}
        failed_pages: list[int] = []
        completed = 0
        if progress is not None:
            await progress("ocr", 0, total_pages, f"Grounded OCR (0/{total_pages})...")
        try:
            for fut in asyncio.as_completed(tasks):
                page_idx, blocks, page_error = await fut
                blocks_by_page[page_idx] = blocks
                completed += 1
                if progress is not None:
                    await progress(
                        "ocr",
                        completed,
                        total_pages,
                        f"Grounded OCR ({completed}/{total_pages})",
                    )
                if page_error is not None:
                    failed_pages.append(page_idx)
                    if on_warning is not None:
                        await on_warning(page_idx, page_error)
                elif on_page_complete is not None:
                    await on_page_complete(page_idx, blocks)
        finally:
            for t in tasks:
                if not t.done():
                    t.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

        # Flatten in page order for a stable, deterministic output.
        flat_blocks: list[GroundedBlock] = []
        for page_idx in page_indices:
            flat_blocks.extend(blocks_by_page.get(page_idx, []))
        return GroundedResponse(
            blocks=flat_blocks,
            page_sizes=[(w, h) for (_, w, h) in page_imgs],
            failed_pages=failed_pages,
            page_images={idx: page_imgs[idx][0] for idx in page_indices},
            page_metadata=page_metadata,
        )


__all__ = [
    "CROP_OCR_PROMPT",
    "DEFAULT_GROUNDING_PROMPT",
    "GROUNDED_OCR_SYSTEM_MESSAGE",
    "GROUNDED_PROMPT_VERSION",
    "REPAIR_CROP_PROMPT",
    "PromptedGroundedOCR",
]
