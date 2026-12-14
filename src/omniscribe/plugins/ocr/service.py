"""OCR service implementation — bridges HTTP onto ``OCRPipeline``.

Audit catalog (Sprint 6 long-file split): separated from
``plugins/ocr/plugin.py`` so the plugin file is just the
Protocol + plugin class + route factory. This module holds
``OCRServiceImpl`` + its private ``_OcrPayload`` + the SSE
event-formatting helper + the queue/event-name lookup tables;
smaller helpers live under :mod:`omniscribe.plugins.ocr.services`.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import secrets
import shutil
import sqlite3
import tempfile
from collections import deque
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

import httpx
from fastapi.responses import Response

from omniscribe.config import RuntimeSettings
from omniscribe.core.callbacks import BlockCallbackSet
from omniscribe.core.document import DocumentResult
from omniscribe.core.ocr_quality.summary import document_trust_summary
from omniscribe.core.readers import get_reader_for_suffix, render_synthetic_pdf
from omniscribe.core.workflows.base import OCRCancelled
from omniscribe.harness.events import Event
from omniscribe.plugins.artifacts import ArtifactHandle, ArtifactStore
from omniscribe.plugins.documents.artifact import (
    DOCUMENT_ARTIFACT_CONTENT_TYPE,
    DocumentArtifactError,
    encode_document_artifact,
)
from omniscribe.plugins.errors import PluginError
from omniscribe.plugins.jobs import (
    JobCancelled,
    JobCompleted,
    JobFailed,
    JobOutcome,
    JobQueue,
    JobQueued,
    JobStarted,
)
from omniscribe.plugins.ocr.pipeline_bridge import build_pipeline, run_pipeline
from omniscribe.plugins.ocr.schemas import (
    _QUEUE_STATUS_TO_HTTP,
    AsyncSubmitResponse,
    JobListItemResponse,
    JobStatusResponse,
    OCRRequest,
    PreflightRequest,
    PreflightResponse,
)

# Phase 3.8 (4.8, 2026-09-05): the previous ``service.py`` carried
# 65 lines of error-sanitization regexes, a content-type sniffing
# table + helper, and a config-seed catalogue + function — all
# service-adjacent but not part of the OCR service's actual
# implementation. Extracted into three focused modules under
# ``services/`` so this file can focus on the HTTP-onto-pipeline
# bridge. Imports below expose only the small public surface of
# each module.
from omniscribe.plugins.ocr.services import (
    guess_suffix,
    sanitize_job_error,
    seed_config,
)
from omniscribe.plugins.progress import ProgressFrame, ProgressService
from omniscribe.plugins.state_backend_types import (
    TERMINAL_JOB_STATUSES,
    JobRecord,
)
from omniscribe.utils.env import persist_env_key
from omniscribe.utils.security import check_ssrf_target_sync, create_pinned_client

_TERMINAL_STATUSES: frozenset[str] = frozenset(
    TERMINAL_JOB_STATUSES | {"complete", "failed", "error", "cancelled"}
)
_TERMINAL_QUEUE_STATUSES = TERMINAL_JOB_STATUSES

_EVENT_NAMES: dict[type, str] = {
    JobQueued: "job_queued",
    JobStarted: "job_started",
    JobCompleted: "job_completed",
    JobFailed: "job_failed",
    JobCancelled: "job_cancelled",
    ProgressFrame: "progress",
}
_TERMINAL_EVENTS: tuple[type, ...] = (JobCompleted, JobFailed, JobCancelled)

SSE_KEEPALIVE_SECONDS = 15.0

_LOGGER = logging.getLogger("omniscribe.plugins.ocr.service")

# Phase 3.8 (4.8, 2026-09-05): the error-sanitization regexes,
# the content-type sniffing table + helper, and the config-seed
# catalogue + function used to live below this comment. They are
# now in :mod:`omniscribe.plugins.ocr.services` and imported
# above. The 65 lines of constants and helpers in this file are
# now down to four service-implementation concerns.


@dataclass(frozen=True)
class _OcrPayload:
    """Everything the async worker needs for one queued upload.

    Audit 2.8: the previous version held the full upload ``file_bytes`` in
    the dataclass, so the queue and the in-flight job kept the original
    upload AND the result PDF in heap memory for the whole job lifetime.
    The bytes are now streamed to a per-job ``input_path`` at submit time
    and the path is what the worker reads. Memory is bounded by the
    concurrent on-disk upload count, not by the queue depth times the
    average upload size.
    """

    submission_id: str
    input_path: Path
    filename: str
    request: OCRRequest
    job_id: str = ""


@dataclass(frozen=True, slots=True)
class _ExecutionResult:
    """Everything one OCR execution produced, rich representation included.

    ``_execute`` keeps the historical ``(bytes, pages, trust)`` triple; this
    carrier additionally holds the :class:`DocumentResult` the processors
    built — so the rich document artifact and the per-page failure set are
    available to ``run_sync`` / ``run_job`` instead of being dropped at the
    boundary.
    """

    pdf_bytes: bytes
    pages_data: dict[int, list[str]]
    trust_summary: dict[str, Any] | None = None
    document: DocumentResult | None = None
    failed_pages: list[int] = field(default_factory=list)


def _coerce_failed_pages(raw: object) -> list[int]:
    """Return the sorted unique page numbers recorded by a core run.

    Defensive by contract: the pipeline attribute is read through
    ``getattr`` because faked doubles (and mocks) may not model it, and a
    non-sequence value must yield "no recorded failures" rather than raise.
    """
    if not isinstance(raw, (list, tuple, set, frozenset)):
        return []
    pages: set[int] = set()
    for item in raw:
        if isinstance(item, bool):
            continue
        if isinstance(item, int):
            pages.add(item)
        elif isinstance(item, float) and item.is_integer():
            pages.add(int(item))
    return sorted(pages)


def _is_safe_ocr_work_dir(work_dir: Path | str) -> bool:
    """Validate that work_dir is safe to delete before invoking shutil.rmtree."""
    try:
        resolved = Path(work_dir).resolve()
    except Exception:
        return False

    # Ensure it is not filesystem root
    if (
        resolved.parent == resolved
        or len(resolved.parts) <= 1
        or resolved == Path(resolved.anchor)
    ):
        return False

    # Ensure it is not current working directory
    try:
        if resolved == Path(".").resolve() or resolved == Path.cwd().resolve():
            return False
    except Exception:
        return False

    # Ensure its directory name starts with "omniscribe-ocr-"
    if not resolved.name.startswith("omniscribe-ocr-"):
        return False

    # Ensure it is strictly within the temp/spool root and not equal to the spool root
    allowed_roots: list[Path] = [Path(tempfile.gettempdir()).resolve()]
    for env_key in ("OMNISCRIBE_SPOOL_DIR", "OMNISCRIBE_ARTIFACT_DIR"):
        val = os.environ.get(env_key)
        if val:
            with contextlib.suppress(Exception):
                allowed_roots.append(Path(val).resolve())

    strictly_within = False
    for root in allowed_roots:
        try:
            if resolved != root and resolved.is_relative_to(root):
                strictly_within = True
                break
        except Exception:
            continue

    return strictly_within


def _get_spool_dir() -> Path:
    """Return resolved trusted spool directory."""
    spool_val = os.environ.get("OMNISCRIBE_SPOOL_DIR")
    if spool_val and spool_val.strip():
        return Path(spool_val.strip()).resolve()
    return Path(tempfile.gettempdir()).resolve()


def _resolve_preflight_coordinates(
    request: PreflightRequest | None,
    settings_obj: Any,
    config: Mapping[str, Any] | None = None,
) -> tuple[str, str, str]:
    """Resolve target API base, API key, and model from request overrides, settings, or config.

    Hierarchy:
    1. Explicit request override
    2. settings.api_base / settings.llm_api_base
    3. config["api_base"]
    4. Empty string fallback
    """
    req_base = (
        request.api_base.strip()
        if request and request.api_base and request.api_base.strip()
        else None
    )
    req_key = (
        request.api_key.strip()
        if request and request.api_key and request.api_key.strip()
        else None
    )
    req_model = (
        request.model.strip()
        if request and request.model and request.model.strip()
        else None
    )

    def _get_setting_str(attr: str) -> str:
        val = getattr(settings_obj, attr, None)
        if isinstance(val, str) and val.strip():
            return val.strip()
        return ""

    cfg = config if config is not None else {}

    target_api_base = (
        req_base
        or _get_setting_str("api_base")
        or _get_setting_str("llm_api_base")
        or cfg.get("api_base", "")
    )
    target_api_base = (
        target_api_base.strip() if isinstance(target_api_base, str) else ""
    )

    target_api_key = (
        req_key
        or _get_setting_str("api_key")
        or _get_setting_str("llm_api_key")
        or cfg.get("api_key", "")
    )
    target_api_key = target_api_key.strip() if isinstance(target_api_key, str) else ""

    target_model = (
        req_model
        or _get_setting_str("model")
        or _get_setting_str("llm_model")
        or cfg.get("model", "")
    )
    target_model = target_model.strip() if isinstance(target_model, str) else ""

    return target_api_base, target_api_key, target_model


async def _probe_vlm_server(
    api_base: str,
    api_key: str,
    resolved_ip: str | None = None,
) -> list[str]:
    """Construct ephemeral AsyncOpenAI client, probe loaded models, and ensure client closure.

    ``resolved_ip`` is the address already approved by ``check_ssrf_target_sync``.
    When supplied, the SDK transport is pinned to it so the probe cannot be
    redirected to an internal link-local or metadata address by a DNS rebind
    between validation and connection — the same guarantee the ``documents``
    and ``translate`` services give their own SSRF-validated calls. Omitting it
    is only safe for callers that have not yet validated ``api_base``.
    """
    import openai

    from omniscribe.core.ocr.client import _list_loaded_model_ids

    pinned_client: httpx.AsyncClient | None = (
        create_pinned_client(api_base, resolved_ip) if resolved_ip else None
    )
    client = openai.AsyncOpenAI(
        base_url=api_base,
        api_key=api_key or "lm-studio",
        http_client=pinned_client,
    )
    try:
        return await _list_loaded_model_ids(client, api_base)
    finally:
        close_method = getattr(client, "close", None)
        if callable(close_method):
            res = close_method()
            if asyncio.iscoroutine(res):
                await res
        if pinned_client is not None:
            await pinned_client.aclose()


class OCRServiceImpl:
    """Concrete OCRService: bridges HTTP onto ``OCRPipeline``."""

    def __init__(
        self,
        settings: RuntimeSettings,
        queue: JobQueue,
        artifacts: ArtifactStore,
        *,
        progress: ProgressService | None,
        max_upload_mb: int,
        quality_defaults: Mapping[str, bool | float | int] | None = None,
        max_buffered_jobs: int = 500,
    ) -> None:
        self._settings = settings
        self._queue = queue
        self._artifacts = artifacts
        self._progress = progress
        self._max_upload_mb = max_upload_mb
        # cordis.yml-seeded defaults for the quality repair loop; applied to
        # uploads whose form omits the corresponding field.
        self._quality_defaults: Mapping[str, bool | float | int] = (
            quality_defaults or {}
        )
        self._max_buffered_jobs = max_buffered_jobs
        self._submission_to_job: dict[str, str] = {}
        self._config: dict[str, Any] = seed_config(settings)
        self._event_buffers: dict[str, deque[dict[str, Any]]] = {}
        self._event_notify: dict[str, asyncio.Event] = {}
        self._done_jobs: set[str] = set()
        self._backend: Any = None

    # -- public surface (audit D7) ---------------------------------------------
    # Read-only views over the constructor-set state. Tests and operational
    # tooling (e.g. /api/health inspectors) can read these without poking
    # at private attributes. The internal ``_event_buffers`` /
    # ``_event_notify`` / ``_done_jobs`` / ``_submission_to_job`` stay
    # private — they are mutable mid-job and exposing them would let
    # callers corrupt the per-job dispatch state.

    @property
    def settings(self) -> RuntimeSettings:
        """Active :class:`RuntimeSettings` for this service instance."""
        return self._settings

    @property
    def queue(self) -> JobQueue:
        """The in-process :class:`JobQueue` that runs registered runners."""
        return self._queue

    @property
    def artifacts(self) -> ArtifactStore:
        """The artifact store backing the result fetch endpoints."""
        return self._artifacts

    @property
    def progress(self) -> ProgressService | None:
        """The progress service used to publish per-channel events; ``None`` if disabled."""
        return self._progress

    @property
    def max_upload_mb(self) -> int:
        """Configured upload size cap in MB; enforced by ``MaxUploadSizeMiddleware``."""
        return self._max_upload_mb

    @property
    def max_buffered_jobs(self) -> int:
        """Maximum in-flight + queued jobs before submission is rejected with 429."""
        return self._max_buffered_jobs

    @max_buffered_jobs.setter
    def max_buffered_jobs(self, value: int) -> None:
        # Setter exists for the small set of tests that simulate
        # backpressure (e.g. ``test_ocr_plugin.py`` drops the cap to 10
        # and submits 25 requests). Production code never reassigns
        # the cap after boot; the runtime cap is a constructor
        # argument and the audit-trail lives in
        # ``docs/AGENTS.md`` §"Configuration".
        self._max_buffered_jobs = int(value)

    @property
    def quality_defaults(self) -> Mapping[str, bool | float | int]:
        """cordis.yml-seeded defaults for the quality repair loop; applied
        to uploads whose form omits the corresponding field."""
        return self._quality_defaults

    @property
    def config(self) -> dict[str, Any]:
        """Current effective config dict (``api_base`` / ``api_key`` / ``model``
        + the form-field defaults). Mutated in place by
        :meth:`update_config`; treat as read-only from outside.
        """
        return self._config

    # -- execution ------------------------------------------------------------

    async def run_sync(
        self,
        options: OCRRequest,
        blob: bytes,
        filename: str,
        content_type: str | None = None,
    ) -> Response:
        options = self._snapshot_options(options)
        # Audit 2.8: the sync path also streams the upload to disk before
        # calling ``_execute`` so the worker reuses one file-write instead
        # of holding the bytes on the heap for the OCR duration.
        sync_id = secrets.token_hex(16)
        suffix = guess_suffix(filename, content_type)
        spool_dir = _get_spool_dir()
        work_dir = spool_dir / f"omniscribe-ocr-{sync_id}"
        work_dir.mkdir(parents=True, exist_ok=True)
        input_path = work_dir / f"input{suffix}"
        input_path.write_bytes(blob)
        result = await self._execute_with_document(
            options, input_path, filename, job_id=""
        )
        # Legacy text artifact: unchanged shape, the Flutter client and
        # ``load_pages`` depend on ``{page: "\\n".join(lines)}``.
        text_handle = await self._artifacts.put(
            json.dumps(
                {str(idx): "\n".join(lines) for idx, lines in result.pages_data.items()}
            ).encode("utf-8"),
            content_type="application/json",
            owner_job_id="",
        )
        # Rich document artifact: same capability-bound channel, parallel keys.
        document_handle = await self._store_document_artifact(
            result.document, job_id=""
        )
        headers: dict[str, str] = {
            "X-Text-Artifact-Id": text_handle.id,
            "X-Text-Artifact-Token": text_handle.token,
        }
        if document_handle is not None:
            headers["X-Document-Artifact-Id"] = document_handle.id
            headers["X-Document-Artifact-Token"] = document_handle.token
        if result.failed_pages:
            headers["X-Failed-Pages"] = ",".join(
                str(page) for page in result.failed_pages
            )
        if result.trust_summary is not None:
            headers["X-Document-Trust"] = json.dumps(result.trust_summary)
        return Response(
            content=result.pdf_bytes,
            media_type="application/pdf",
            headers=headers,
        )

    async def submit(
        self,
        options: OCRRequest,
        blob: bytes,
        filename: str,
        content_type: str | None = None,
    ) -> AsyncSubmitResponse:
        options = self._snapshot_options(options)
        submission_id = secrets.token_hex(16)
        result_token = secrets.token_urlsafe(32)
        # Audit 2.8: stream the upload to a per-job tempfile so the queue
        # payload only carries a path, not the bytes. ``run_job`` reads
        # the file and ``run_sync`` shares the same per-job directory so
        # the worker can re-use the already-written bytes.
        suffix = guess_suffix(filename, content_type)
        spool_dir = _get_spool_dir()
        work_dir = spool_dir / f"omniscribe-ocr-{submission_id}"
        work_dir.mkdir(parents=True, exist_ok=True)
        input_path = work_dir / f"input{suffix}"
        input_path.write_bytes(blob)
        payload = _OcrPayload(
            submission_id=submission_id,
            input_path=input_path,
            filename=filename,
            request=options,
        )
        try:
            handle = await self._queue.submit(
                payload,
                request_meta={
                    "submission_id": submission_id,
                    "result_access_token": result_token,
                    "filename": filename,
                    "model": options.model or self._settings.llm_model,
                    "pipeline_mode": options.pipeline_mode,
                    "pages": options.pages,
                },
                input_path=str(input_path),
            )
        except Exception:
            shutil.rmtree(work_dir, ignore_errors=True)
            raise
        self._submission_to_job[submission_id] = handle.job_id
        # Audit 2.6: the inline insertion-order trim on every submit
        # duplicated the ``prune()`` eviction policy with conflicting
        # timing. ``prune()`` is the single source of truth for bounding
        # ``_submission_to_job`` alongside the other per-job state, and it
        # is invoked explicitly at shutdown. Drop the inline trim and let
        # ``prune()`` (called from ``record_event`` on terminal events via
        # ``_prune_events_if_needed`` and from ``shutdown``) handle the
        # bound. ``max_buffered_jobs`` therefore bounds all per-job maps
        # uniformly; ``_submission_to_job`` may briefly exceed the cap
        # between submits, but the next terminal event / shutdown closes
        # the gap.
        return AsyncSubmitResponse(
            job_id=handle.job_id,
            status="pending",
            status_url=handle.status_url,
            result_token=result_token,
        )

    def _snapshot_options(self, options: OCRRequest) -> OCRRequest:
        """Freeze effective processing limits before a job waits in the queue."""
        keys = ("dpi", "concurrency", "max_image_dim")
        updates: dict[str, Any] = {
            key: getattr(options, key)
            if getattr(options, key) is not None
            else getattr(self._settings, f"ocr_{key}")
            for key in keys
        }
        if options.grounded_profile is None and self._settings.grounded_profile:
            updates["grounded_profile"] = self._settings.grounded_profile
        return options.model_copy(update=updates)

    async def run_job(self, payload: Any) -> JobOutcome:
        """The JobRunner the queue worker injects at claim time."""
        if not isinstance(payload, _OcrPayload):
            raise ValueError("OCR job queue received a foreign payload")
        job_id = payload.job_id or self._submission_to_job.get(
            payload.submission_id, ""
        )
        cancel_check = self._cancel_check(job_id, payload.request.progress_channel)
        result = await self._execute_with_document(
            payload.request, payload.input_path, payload.filename, job_id=job_id
        )
        if cancel_check is not None and cancel_check():
            raise OCRCancelled(f"job {job_id} cancelled")
        # Legacy text artifact first, then the rich document artifact: the
        # metadata keys below are the capability-bound handle the documents
        # plugin reads back through ``plugins.documents.artifact``.
        text_handle = await self._artifacts.put(
            json.dumps(
                {str(idx): "\n".join(lines) for idx, lines in result.pages_data.items()}
            ).encode("utf-8"),
            content_type="application/json",
            owner_job_id=job_id,
        )
        document_handle = await self._store_document_artifact(
            result.document, job_id=job_id
        )
        metadata: dict[str, Any] = {
            "text_artifact_id": text_handle.id,
            "text_artifact_token": text_handle.token,
            "document_trust": result.trust_summary,
            # Propagate the per-page failures the core run recorded instead
            # of hardcoding an empty set in the status / list projections.
            "failed_pages": list(result.failed_pages),
        }
        if document_handle is not None:
            metadata["document_artifact_id"] = document_handle.id
            metadata["document_artifact_token"] = document_handle.token
        return JobOutcome(
            blob=result.pdf_bytes,
            content_type="application/pdf",
            metadata=metadata,
        )

    async def _store_document_artifact(
        self, document: DocumentResult | None, *, job_id: str
    ) -> ArtifactHandle | None:
        """Persist the rich document result; ``None`` when there is nothing to store.

        The text artifact is the contract older clients and
        ``load_pages`` depend on, so a document result that cannot be encoded
        degrades to a logged warning plus "no rich artifact" rather than
        failing the whole job.
        """
        if document is None:
            return None
        try:
            blob = encode_document_artifact(document)
        except DocumentArtifactError as exc:
            _LOGGER.warning(
                "Skipping document artifact (job %s): %s", job_id or "<sync>", exc
            )
            return None
        return await self._artifacts.put(
            blob,
            content_type=DOCUMENT_ARTIFACT_CONTENT_TYPE,
            owner_job_id=job_id,
        )

    async def _execute(
        self,
        options: OCRRequest,
        input_path: Path,
        filename: str,
        *,
        job_id: str,
    ) -> tuple[bytes, dict[int, list[str]], dict[str, Any] | None]:
        """Legacy ``(pdf, pages, trust)`` view of one execution.

        Kept as the stable internal seam (``_run_ocr`` is the historical alias
        still referenced by tests); callers that also need the rich document
        or the failed-page set use :meth:`_execute_with_document`.
        """
        result = await self._execute_with_document(
            options, input_path, filename, job_id=job_id
        )
        return result.pdf_bytes, result.pages_data, result.trust_summary

    async def _execute_with_document(
        self,
        options: OCRRequest,
        input_path: Path,
        filename: str,
        *,
        job_id: str,
    ) -> _ExecutionResult:
        """Run one OCR job and return everything it produced, rich form included.

        The digital-reader fast path already builds a full
        :class:`DocumentResult`; the engine path reads back the one the
        pipeline recorded. Both are carried out of here so the caller can
        persist them as the rich document artifact instead of reducing them
        to plain text lines.
        """
        # Audit 2.8: input_path is the already-written per-job tempfile
        # (see ``submit`` and ``run_sync``). The worker re-uses the same
        # directory; the output PDF is written alongside it.
        work_dir = input_path.parent
        output_path = work_dir / "output.pdf"
        preserve_work_dir = False
        try:
            channel = options.progress_channel
            block_callbacks = self._block_callbacks_adapter(job_id, channel)

            # Digital-Document Ingest Fast Path (RFC 004 R2)
            suffix = (input_path.suffix or guess_suffix(filename)).lower()
            reader = get_reader_for_suffix(suffix)
            if reader is not None:
                on_progress = self._progress_adapter(job_id, channel)
                if on_progress is not None:
                    await on_progress(
                        20, "reader", f"Parsing digital document {filename}..."
                    )

                doc_result = reader.read(input_path, filename=filename)

                cancel_check = self._cancel_check(job_id, channel)
                if cancel_check is not None and cancel_check():
                    raise OCRCancelled(f"job {job_id} cancelled")

                if on_progress is not None:
                    await on_progress(60, "render", "Rendering synthetic PDF...")

                pdf_bytes = render_synthetic_pdf(doc_result)
                output_path.write_bytes(pdf_bytes)

                if block_callbacks is not None:
                    for page in doc_result.pages:
                        for block_idx, block in enumerate(page.blocks):
                            if (
                                block_callbacks.on_block is not None
                                and block.text
                                and block.text.strip()
                            ):
                                await block_callbacks.on_block(
                                    page.page_index,
                                    block_idx,
                                    list(block.bbox),
                                    block.text,
                                    block.kind,
                                    block.confidence,
                                )
                        if block_callbacks.on_page_complete is not None:
                            await block_callbacks.on_page_complete(page.page_index)

                if on_progress is not None:
                    await on_progress(100, "done", "Digital document ingest complete.")

                pages_data = {
                    page.page_index: [b.text for b in page.blocks if b.text.strip()]
                    for page in doc_result.pages
                }
                return _ExecutionResult(
                    pdf_bytes=pdf_bytes,
                    pages_data=pages_data,
                    trust_summary=document_trust_summary(doc_result),
                    document=doc_result,
                )

            pipeline = build_pipeline(
                self._settings, options, block_callbacks=block_callbacks
            )
            pages_data = await run_pipeline(
                pipeline,
                settings=self._settings,
                request=options,
                input_path=str(input_path),
                output_path=str(output_path),
                on_progress=self._progress_adapter(job_id, channel),
                on_warning=self._warning_adapter(job_id, channel),
                cancel_check=self._cancel_check(job_id, channel),
            )
            # Real pipelines carry the scored DocumentResult and the set of
            # pages that failed; faked/test doubles may not, hence the
            # getattr fallbacks.
            pipeline_doc_result = getattr(pipeline, "last_document_result", None)
            failed_pages = _coerce_failed_pages(
                getattr(pipeline, "last_failed_pages", None)
            )
            if failed_pages and not set(pages_data).difference(failed_pages):
                raise PluginError(
                    502,
                    "ocr_all_pages_failed",
                    "OCR failed for every processed page "
                    f"(source page indexes: {failed_pages}). Check the vision "
                    "provider and retry the document.",
                )
            trust_summary = (
                document_trust_summary(pipeline_doc_result)
                if pipeline_doc_result is not None
                else None
            )
            return _ExecutionResult(
                pdf_bytes=output_path.read_bytes(),
                pages_data=pages_data,
                trust_summary=trust_summary,
                document=(
                    pipeline_doc_result
                    if isinstance(pipeline_doc_result, DocumentResult)
                    else None
                ),
                failed_pages=failed_pages,
            )
        except asyncio.CancelledError:
            preserve_work_dir = True
            raise
        finally:
            if not preserve_work_dir and _is_safe_ocr_work_dir(work_dir):
                shutil.rmtree(work_dir, ignore_errors=True)
            elif not preserve_work_dir:
                _LOGGER.warning("Refusing to delete unsafe OCR work_dir: %s", work_dir)

    _run_ocr = _execute

    def _failed_pages_from_meta(self, meta: Mapping[str, Any]) -> list[int]:
        """Read the recorded per-page failure set off a job record's metadata."""
        return _coerce_failed_pages(meta.get("failed_pages"))

    def _progress_adapter(
        self, job_id: str, channel: str | None
    ) -> Callable[..., Awaitable[None]] | None:
        if self._progress is None or not channel:
            return None

        progress = self._progress

        async def on_progress(percent: int, stage: str, message: str) -> None:
            # Legacy progress frame shape: no ``type`` discriminator.
            await progress.emit_progress(
                job_id,
                channel,
                {"status": message, "percent": percent, "stage": stage},
            )

        return on_progress

    def _block_callbacks_adapter(
        self, job_id: str, channel: str | None
    ) -> BlockCallbackSet | None:
        if self._progress is None or not channel:
            return None

        progress = self._progress

        async def on_block(
            page_idx: int,
            block_idx: int,
            bbox: list[float],
            text: str,
            kind: str,
            confidence: float | None,
        ) -> None:
            payload: dict[str, Any] = {
                "type": "block_complete",
                "page_idx": page_idx,
                "block_idx": block_idx,
                "bbox": bbox,
                "text": text,
                "kind": kind,
            }
            if confidence is not None:
                payload["confidence"] = confidence
            try:
                await progress.emit_progress(job_id, channel, payload)
            except Exception as exc:
                _LOGGER.debug(
                    "Failed to emit block_complete on channel %s: %s", channel, exc
                )

        async def on_page_complete(page_idx: int) -> None:
            try:
                await progress.emit_progress(
                    job_id, channel, {"type": "page_complete", "page_idx": page_idx}
                )
            except Exception as exc:
                _LOGGER.debug(
                    "Failed to emit page_complete on channel %s: %s", channel, exc
                )

        async def on_block_retry(
            page_idx: int,
            block_idx: int,
            attempt: int,
            confidence: float,
            target: float,
        ) -> None:
            try:
                await progress.emit_progress(
                    job_id,
                    channel,
                    {
                        "type": "block_retry",
                        "page_idx": page_idx,
                        "block_idx": block_idx,
                        "attempt": attempt,
                        "confidence": confidence,
                        "target": target,
                    },
                )
            except Exception as exc:
                _LOGGER.debug(
                    "Failed to emit block_retry on channel %s: %s", channel, exc
                )

        async def on_block_revised(
            page_idx: int,
            block_idx: int,
            attempt: int,
            bbox: list[float],
            text: str,
            kind: str,
            confidence: float | None,
        ) -> None:
            payload: dict[str, Any] = {
                "type": "block_revised",
                "page_idx": page_idx,
                "block_idx": block_idx,
                "attempt": attempt,
                "bbox": bbox,
                "text": text,
                "kind": kind,
            }
            if confidence is not None:
                payload["confidence"] = confidence
            try:
                await progress.emit_progress(job_id, channel, payload)
            except Exception as exc:
                _LOGGER.debug(
                    "Failed to emit block_revised on channel %s: %s", channel, exc
                )

        async def on_quality_summary(
            scope: str,
            page_idx: int | None,
            target: float,
            avg_confidence: float,
            repaired_count: int,
            below_target_count: int,
        ) -> None:
            payload: dict[str, Any] = {
                "type": "quality_summary",
                "scope": scope,
                "target": target,
                "avg_confidence": avg_confidence,
                "repaired_count": repaired_count,
                "below_target_count": below_target_count,
            }
            if page_idx is not None:
                payload["page_idx"] = page_idx
            try:
                await progress.emit_progress(job_id, channel, payload)
            except Exception as exc:
                _LOGGER.debug(
                    "Failed to emit quality_summary on channel %s: %s", channel, exc
                )

        return BlockCallbackSet(
            on_block=on_block,
            on_page_complete=on_page_complete,
            on_block_retry=on_block_retry,
            on_block_revised=on_block_revised,
            on_quality_summary=on_quality_summary,
        )

    def _warning_adapter(
        self, job_id: str, channel: str | None
    ) -> Callable[..., Awaitable[None]] | None:
        if self._progress is None or not channel:
            return None

        progress = self._progress

        async def on_warning(text: str) -> None:
            await progress.emit_progress(
                job_id,
                channel,
                {"status": text, "percent": 0, "stage": "warning", "warning": True},
            )

        return on_warning

    def _cancel_check(
        self, job_id: str, channel: str | None
    ) -> Callable[[], bool] | None:
        if not job_id and not channel:
            return None
        queue, progress = self._queue, self._progress

        def check() -> bool:
            if job_id and queue.is_cancelled(job_id):
                return True
            return bool(
                channel and progress is not None and progress.is_cancelled(channel)
            )

        return check

    # -- job queries ------------------------------------------------------------

    async def job_record(self, job_id: str) -> JobRecord | None:
        return await self._queue.status(job_id)

    async def job_status(self, job_id: str) -> JobStatusResponse | None:
        record = await self._queue.status(job_id)
        if record is None:
            return None
        return self._status_response(record)

    def _status_response(self, record: JobRecord) -> JobStatusResponse:
        terminal = record.status in _TERMINAL_QUEUE_STATUSES
        error = record.error
        if record.status == "cancelled":
            error = error or "Job cancelled."
        error = sanitize_job_error(error)
        # Security (2026-08-29 audit C-3 / H-3): the result token is NOT
        # returned here. The unauthenticated /api/process/status + /api/jobs
        # chain would otherwise bypass the constant-time gate at
        # fetch_result. The async client receives the token via the
        # ``job_completed`` SSE event payload (see _event_entry).
        return JobStatusResponse(
            job_id=record.job_id,
            filename=str(record.request_meta.get("filename", "")),
            status=_QUEUE_STATUS_TO_HTTP.get(record.status, "error"),
            created_at=record.created_at,
            # Phase 3.4 (4.6, 2026-09-05): surface the persisted
            # ``started_at`` instead of the previous always-``None``
            # placeholder. ``record.started_at`` is set when the worker
            # flips the job to ``running`` (``plugins/jobs.py``); it is
            # ``None`` only for jobs that have not yet started.
            started_at=record.started_at,
            completed_at=record.updated_at if terminal else None,
            duration_s=(record.updated_at - record.created_at) if terminal else None,
            error=error,
            text_artifact_id=record.request_meta.get("text_artifact_id"),
            failed_pages=self._failed_pages_from_meta(record.request_meta),
        )

    def job_list_item(self, record: JobRecord) -> JobListItemResponse:
        terminal = record.status in _TERMINAL_QUEUE_STATUSES
        meta = record.request_meta
        return JobListItemResponse(
            id=record.job_id,
            filename=str(meta.get("filename", "")),
            model=str(meta.get("model", "")),
            pipeline_mode=str(meta.get("pipeline_mode", "")),
            pages=meta.get("pages") if isinstance(meta.get("pages"), str) else None,
            duration_s=(record.updated_at - record.created_at) if terminal else 0.0,
            timestamp=datetime.fromtimestamp(record.created_at, tz=UTC).isoformat(),
            status=record.status,
            failed_pages=self._failed_pages_from_meta(meta),
        )

    async def fetch_result(self, job_id: str, token: str | None) -> Response:
        """Return the result PDF for a completed job.

        Pedantic review 2.7: every non-success path collapses to a
        single ``404`` with the same generic detail. The previous
        code distinguished ``unknown job`` (404), ``not complete``
        (409), and ``invalid result token`` (403) — an attacker
        with a job-id guess could enumerate which ids exist by
        watching the differential responses. The single-shape
        failure makes ``unknown job``, ``not complete``,
        ``bad token``, and ``artifact gone`` all indistinguishable
        to the caller; the only successful code is 200 with the
        PDF bytes.
        """
        not_found = PluginError(404, "not_found", "result not available")
        record = await self._queue.status(job_id)
        # Token compare runs only when there is a token to compare
        # against (i.e. a record with a stored result_artifact_token).
        # When there is no record, we skip the compare and fall
        # through to the same 404 — the queue lookup latency
        # dominates the constant-time compare by orders of
        # magnitude so there is no practical side channel here.
        expected = record.result_artifact_token if record else ""
        access_token = (
            record.request_meta.get("result_access_token", "") if record else ""
        )
        if not token or not any(
            isinstance(candidate, str)
            and candidate
            and secrets.compare_digest(token, candidate)
            for candidate in (expected, access_token)
        ):
            raise not_found
        if record is None or record.status != "complete":
            raise not_found
        # Narrow the optional ``token`` to ``str`` so the artifact
        # store's typed ``get(artifact_id: str, token: str)`` is
        # satisfied. By this point we have either matched the stored
        # token (so the caller passed one) or bypassed the compare
        # (because the record has no stored token), and the runtime
        # contract is: caller-supplied token wins when present, the
        # stored token is used when the caller did not pass one.
        resolved_token = cast("str", expected)
        artifact = await self._artifacts.get(
            record.result_artifact_id or "", resolved_token
        )
        if artifact is None:
            raise not_found
        headers: dict[str, str] = {}
        for key, header in (
            ("text_artifact_id", "X-Text-Artifact-Id"),
            ("text_artifact_token", "X-Text-Artifact-Token"),
            ("document_artifact_id", "X-Document-Artifact-Id"),
            ("document_artifact_token", "X-Document-Artifact-Token"),
        ):
            value = record.request_meta.get(key)
            if isinstance(value, str) and value:
                headers[header] = value
        failed_pages = self._failed_pages_from_meta(record.request_meta)
        if failed_pages:
            headers["X-Failed-Pages"] = ",".join(str(page) for page in failed_pages)
        trust = record.request_meta.get("document_trust")
        if isinstance(trust, dict):
            headers["X-Document-Trust"] = json.dumps(trust)
        return Response(
            content=artifact.blob,
            media_type=artifact.record.content_type or "application/pdf",
            headers=headers,
        )

    async def cancel_job(self, job_id: str) -> bool | None:
        """Returns None for unknown jobs, else the queue's cancel outcome."""
        if await self._queue.status(job_id) is None:
            return None
        return await self._queue.cancel(job_id)

    # -- per-page preview (workstation viewport) --------------------------------

    async def get_page_preview(
        self,
        job_id: str,
        page_index: int,
        *,
        dpi: int = 150,
    ) -> bytes | None:
        """Render one page of the original upload as a PNG.

        Falls back to the completed output artifact when the temporary input
        was cleaned up. OCR output is a PDF with the same page layout, so this
        preserves the workstation overlay without retaining source uploads.
        """
        record = await self._queue.status(job_id)
        if record is None:
            return None
        input_path_str = record.input_path
        input_path = Path(input_path_str) if input_path_str else None
        result_blob: bytes | None = None
        if input_path is None or not input_path.is_file():
            if (
                record.status != "complete"
                or not record.result_artifact_id
                or not record.result_artifact_token
            ):
                return None
            artifact = await self._artifacts.get(
                record.result_artifact_id, record.result_artifact_token
            )
            if artifact is None:
                return None
            result_blob = artifact.blob

        # Off-load PyMuPDF (a C extension) to a worker thread so the event
        # loop stays responsive while the page rasterizes.
        def _render() -> bytes | None:
            import pymupdf as fitz  # local: not every test env has it

            if result_blob is not None:
                doc = fitz.open(  # type: ignore[no-untyped-call]
                    stream=result_blob, filetype="pdf"
                )
                try:
                    if page_index < 0 or page_index >= doc.page_count:
                        return None
                    page = doc[page_index]
                    pix = page.get_pixmap(dpi=dpi, alpha=False)
                    return bytes(pix.tobytes("png"))  # type: ignore[no-untyped-call]
                finally:
                    doc.close()  # type: ignore[no-untyped-call]

            if input_path is None:
                return None

            suffix = input_path.suffix.lower()
            digital_reader = get_reader_for_suffix(suffix)
            if digital_reader is not None:
                doc_res = digital_reader.read(input_path)
                pdf_bytes = render_synthetic_pdf(doc_res)
                doc = fitz.open(stream=pdf_bytes, filetype="pdf")  # type: ignore[no-untyped-call]
                try:
                    if page_index < 0 or page_index >= doc.page_count:
                        return None
                    page = doc[page_index]
                    pix = page.get_pixmap(dpi=dpi, alpha=False)
                    return bytes(pix.tobytes("png"))  # type: ignore[no-untyped-call]
                finally:
                    doc.close()  # type: ignore[no-untyped-call]

            if suffix in {".png", ".jpg", ".jpeg", ".webp", ".bmp", ".tiff"}:
                # Single-image input: there's only one page; ignore the
                # caller-supplied index and render the file as-is.
                if page_index != 0:
                    return None
                img_doc = fitz.open(input_path)  # type: ignore[no-untyped-call]
                try:
                    page = img_doc[0]
                    pix = page.get_pixmap(dpi=dpi, alpha=False)
                    return bytes(pix.tobytes("png"))  # type: ignore[no-untyped-call]
                finally:
                    img_doc.close()  # type: ignore[no-untyped-call]
            doc = fitz.open(input_path)  # type: ignore[no-untyped-call]
            try:
                if page_index < 0 or page_index >= doc.page_count:
                    return None
                page = doc[page_index]
                pix = page.get_pixmap(dpi=dpi, alpha=False)
                return bytes(pix.tobytes("png"))  # type: ignore[no-untyped-call]
            finally:
                doc.close()  # type: ignore[no-untyped-call]

        return await asyncio.to_thread(_render)

    # -- config store -------------------------------------------------------------

    def get_config(self) -> dict[str, Any]:
        self._config["api_base"] = self._settings.llm_api_base
        self._config["model"] = self._settings.llm_model
        if self._settings.llm_api_key:
            self._config["api_key"] = self._settings.llm_api_key
        cfg = dict(self._config)
        key = str(self._settings.llm_api_key or cfg.get("api_key", "") or "")
        if key and key != "lm-studio":
            cfg["api_key"] = "******"
        else:
            cfg["api_key"] = key
        return cfg

    # -- preflight (audit 6.3) ----------------------------------------------------

    async def preflight_check(
        self,
        request: PreflightRequest | None = None,
        *,
        api_base: str | None = None,
        api_key: str | None = None,
        model: str | None = None,
    ) -> PreflightResponse:
        """Audit 6.3: verify the requested model is loaded on the VLM server.

        Constructs an ephemeral :class:`AsyncOpenAI` client against the resolved
        coordinates (request overrides → settings / config) and probes the
        server's loaded models. The ephemeral client is closed in ``finally``
        so connection pools are cleanly released.

        Returns :class:`PreflightResponse`.
        """
        if request is None and (api_base or api_key or model):
            request = PreflightRequest(api_base=api_base, api_key=api_key, model=model)

        settings_obj = getattr(self, "settings", None) or getattr(
            self, "_settings", None
        )
        config = self._config if hasattr(self, "_config") else None
        target_api_base, target_api_key, target_model = _resolve_preflight_coordinates(
            request, settings_obj, config
        )

        if not target_api_base or not target_model:
            return PreflightResponse(
                loaded=False,
                requested_model=target_model,
                api_base=target_api_base,
                loaded_models=[],
                detail="api_base and model must be configured before pre-flight",
            )

        resolved_ip: str | None = None
        if target_api_base:
            check = check_ssrf_target_sync(target_api_base)
            if not check.allowed:
                return PreflightResponse(
                    loaded=False,
                    requested_model=target_model,
                    api_base=target_api_base,
                    loaded_models=[],
                    detail=f"SSRF blocked: {check.reason}",
                )
            resolved_ip = check.resolved_ip

        from omniscribe.core.ocr.client import _model_in_loaded

        try:
            loaded = await _probe_vlm_server(
                target_api_base, target_api_key, resolved_ip
            )
            if _model_in_loaded(target_model, loaded):
                return PreflightResponse(
                    loaded=True,
                    requested_model=target_model,
                    api_base=target_api_base,
                    loaded_models=loaded,
                    detail="Model is loaded and ready",
                )
            return PreflightResponse(
                loaded=False,
                requested_model=target_model,
                api_base=target_api_base,
                loaded_models=loaded,
                detail=f"Model '{target_model}' is not currently loaded on {target_api_base}",
            )
        except Exception as exc:
            return PreflightResponse(
                loaded=False,
                requested_model=target_model,
                api_base=target_api_base,
                loaded_models=[],
                detail=f"Endpoint unreachable: {exc}",
            )

    def update_config(self, updates: Mapping[str, Any]) -> dict[str, Any]:
        """Update runtime service configuration and LLM provider coordinates.

        Mutations to ``self._settings`` (such as ``llm_api_base``, ``llm_api_key``,
        and ``llm_model``) take effect immediately for all subsequent pipeline
        requests. In-flight requests continue executing with their already-resolved
        settings captured at pipeline build time.

        Args:
            updates: Key-value mapping of configuration updates. Supported keys
                include ``api_base``, ``api_key``, ``model``, and form field defaults.

        Returns:
            The updated effective configuration dictionary.

        Raises:
            PluginError: If an ``api_base`` update fails SSRF validation.
        """
        if "api_base" in updates and updates["api_base"] is not None:
            new_base = str(updates["api_base"]).strip()
            if new_base and new_base != self._config.get("api_base"):
                check = check_ssrf_target_sync(new_base)
                if not check.allowed:
                    raise PluginError(
                        400,
                        "bad_request",
                        f"Invalid api_base URL (SSRF blocked: {check.reason})",
                    )
        numeric_keys = ("dpi", "concurrency", "max_image_dim")
        validated_fields = (
            "dpi",
            "concurrency",
            "max_image_dim",
            "pipeline_mode",
            "grounded_profile",
        )
        to_validate = {
            key: updates[key]
            for key in validated_fields
            if key in updates and updates[key] is not None
        }
        # Validate the entire update before mutating config or persisting any key.
        validated = OCRRequest.model_validate(to_validate)
        normalized = dict(updates)
        normalized.update({key: getattr(validated, key) for key in to_validate})
        changed_keys: set[str] = set()
        for key, value in normalized.items():
            if key not in self._config:
                continue
            if value is None and key != "grounded_profile":
                continue
            if key == "api_key" and value == "******":
                continue
            if self._config[key] != value:
                self._config[key] = value
                changed_keys.add(key)

        if not changed_keys:
            return self.get_config()

        # LLM coordinates write through to settings so the pipeline bridge
        # and the providers plugin observe the same active provider.
        if "api_base" in changed_keys:
            self._settings.llm_api_base = str(self._config["api_base"])
            persist_env_key("LLM_API_BASE", self._settings.llm_api_base)
        if "api_key" in changed_keys:
            self._settings.llm_api_key = str(self._config["api_key"])
            persist_env_key("LLM_API_KEY", self._settings.llm_api_key)
        if "model" in changed_keys:
            self._settings.llm_model = str(self._config["model"])
            persist_env_key("LLM_MODEL", self._settings.llm_model)
        if "grounded_profile" in changed_keys:
            profile_val = self._config["grounded_profile"]
            self._settings.grounded_profile = (
                str(profile_val) if profile_val is not None else None
            )
            persist_env_key(
                "OMNISCRIBE_GROUNDED_PROFILE",
                self._settings.grounded_profile or "",
            )
        for key in numeric_keys:
            if key in changed_keys:
                setattr(self._settings, f"ocr_{key}", self._config[key])
                persist_env_key(f"OCR_{key.upper()}", str(self._config[key]))
        return self.get_config()

    # -- SSE replay -----------------------------------------------------------------

    async def record_event(self, event: Event) -> None:
        job_id = getattr(event, "job_id", "")
        if not job_id:
            return
        buffer = self._event_buffers.setdefault(job_id, deque(maxlen=500))
        # Per-job monotonic sequence: the SSE consumer's cursor keys off
        # this, so a maxlen rotation (oldest entries evicted) must never
        # shift the cursor past unseen events. Deriving from the tail
        # keeps the counter continuous across rotations without extra
        # bookkeeping state.
        entry = event_entry(event)
        entry["seq"] = buffer[-1]["seq"] + 1 if buffer else 1
        buffer.append(entry)
        if type(event) in _TERMINAL_EVENTS:
            self._done_jobs.add(job_id)
        elif isinstance(event, ProgressFrame) and isinstance(
            getattr(event, "frame", None), dict
        ):
            frame = event.frame
            stage = frame.get("stage")
            percent = frame.get("percent")
            status = frame.get("status")
            frame_type = frame.get("type")
            if (
                stage == "done"
                or (percent == 100 and stage != "ocr")
                or status in ("complete", "Digital document ingest complete.")
                or frame_type in ("complete", "failed", "cancelled")
            ):
                self._done_jobs.add(job_id)
        self._event_notify.setdefault(job_id, asyncio.Event()).set()
        self._prune_events_if_needed()

    def _prune_events_if_needed(self) -> None:
        """Keep event buffers, notify handles, done jobs, and submissions bounded to _max_buffered_jobs."""
        self.prune(self._max_buffered_jobs)

    def prune(self, max_buffered_jobs: int | None = None) -> int:
        """Explicitly prune event buffers, notify handles, done jobs, and submissions.

        Single authoritative eviction implementation that bounds ``_event_buffers``,
        ``_event_notify``, ``_done_jobs``, and ``_submission_to_job`` to ``limit``.

        Returns the number of pruned job buffers.
        """
        limit = max(
            0,
            self._max_buffered_jobs if max_buffered_jobs is None else max_buffered_jobs,
        )
        initial_count = (
            len(self._event_buffers) if hasattr(self, "_event_buffers") else 0
        )
        if hasattr(self, "_event_buffers"):
            while len(self._event_buffers) > limit:
                oldest = next(iter(self._event_buffers))
                self._event_buffers.pop(oldest, None)
                if hasattr(self, "_event_notify"):
                    self._event_notify.pop(oldest, None)
                if hasattr(self, "_done_jobs"):
                    self._done_jobs.discard(oldest)
        if hasattr(self, "_event_notify"):
            while len(self._event_notify) > limit:
                self._event_notify.pop(next(iter(self._event_notify)), None)
        if hasattr(self, "_submission_to_job"):
            while len(self._submission_to_job) > limit:
                self._submission_to_job.pop(next(iter(self._submission_to_job)), None)
        if hasattr(self, "_done_jobs"):
            if hasattr(self, "_event_buffers") and len(self._done_jobs) > limit:
                excess = set(self._done_jobs) - set(self._event_buffers)
                for jid in excess:
                    self._done_jobs.discard(jid)
            while len(self._done_jobs) > limit:
                self._done_jobs.pop()
        return initial_count - (
            len(self._event_buffers) if hasattr(self, "_event_buffers") else 0
        )

    def event_backlog(self, job_id: str) -> list[dict[str, Any]]:
        return list(self._event_buffers.get(job_id, ()))

    def is_done(self, job_id: str) -> bool:
        if job_id in self._done_jobs:
            return True

        queue = getattr(self, "_queue", None)
        if queue is not None and hasattr(queue, "is_cancelled"):
            try:
                if queue.is_cancelled(job_id):
                    self._done_jobs.add(job_id)
                    return True
            except Exception:
                pass

        backend = (
            (getattr(queue, "backend", None) if queue is not None else None)
            or getattr(self, "_backend", None)
            or (getattr(queue, "_backend", None) if queue is not None else None)
        )
        if backend is not None:
            # If backend has in-memory _jobs dict (MemoryStateBackend), check if record is terminal.
            if hasattr(backend, "_jobs") and isinstance(backend._jobs, dict):
                record = backend._jobs.get(job_id)
                if record is not None:
                    status = (
                        record.get("status")
                        if isinstance(record, dict)
                        else getattr(record, "status", None)
                    )
                    if status in _TERMINAL_STATUSES:
                        self._done_jobs.add(job_id)
                        return True

            # If backend has _db_path (SQLiteStateBackend), query SELECT status FROM jobs WHERE job_id = ? and check if terminal.
            if hasattr(backend, "_db_path") and backend._db_path:
                try:
                    conn = getattr(backend, "_conn", None)
                    if conn is not None:
                        cursor = conn.execute(
                            "SELECT status FROM jobs WHERE job_id = ?", (job_id,)
                        )
                        row = cursor.fetchone()
                        if row is not None:
                            status = (
                                row["status"]
                                if isinstance(row, sqlite3.Row)
                                else row[0]
                            )
                            if status in _TERMINAL_STATUSES:
                                self._done_jobs.add(job_id)
                                return True
                    else:
                        db_path = Path(backend._db_path)
                        if db_path.is_file():
                            db_conn = sqlite3.connect(
                                str(db_path), check_same_thread=False
                            )
                            try:
                                cursor = db_conn.execute(
                                    "SELECT status FROM jobs WHERE job_id = ?",
                                    (job_id,),
                                )
                                row = cursor.fetchone()
                                if row is not None:
                                    status = row[0]
                                    if status in _TERMINAL_STATUSES:
                                        self._done_jobs.add(job_id)
                                        return True
                            finally:
                                db_conn.close()
                except Exception:
                    pass

        return False

    async def wait_for_events(self, job_id: str) -> None:
        """Wait until at least one new event is recorded for ``job_id`` or the job is done.

        Guards against missed wake-ups and event flapping:
        - If the job is already marked done (terminal event recorded) or terminal in backend,
          returns immediately to prevent deadlocks.
        - If events arrived just before waiting, the notification event is already set;
          it is cleared and returns immediately without suspending.
        - Uses a bounded timeout (2.0s) so wait_for_events never deadlocks even if a signal
          is dropped.
        """
        if job_id in self._done_jobs or self.is_done(job_id):
            return

        queue = getattr(self, "_queue", None)
        backend = (
            getattr(self, "_backend", None)
            or (getattr(queue, "backend", None) if queue is not None else None)
            or (getattr(queue, "_backend", None) if queue is not None else None)
        )
        if backend is not None and hasattr(backend, "get_job"):
            try:
                rec = await backend.get_job(job_id)
                if (
                    rec is not None
                    and getattr(rec, "status", None) in _TERMINAL_STATUSES
                ):
                    self._done_jobs.add(job_id)
                    return
            except Exception:
                pass
        elif queue is not None and hasattr(queue, "status"):
            try:
                rec = await queue.status(job_id)
                if rec is not None and rec.status in _TERMINAL_STATUSES:
                    self._done_jobs.add(job_id)
                    return
            except Exception:
                pass

        notify = self._event_notify.setdefault(job_id, asyncio.Event())
        if notify.is_set():
            notify.clear()
            return
        with contextlib.suppress(TimeoutError, asyncio.TimeoutError):
            await asyncio.wait_for(notify.wait(), timeout=2.0)
        notify.clear()

        if backend is not None and hasattr(backend, "get_job"):
            try:
                rec = await backend.get_job(job_id)
                if (
                    rec is not None
                    and getattr(rec, "status", None) in _TERMINAL_STATUSES
                ):
                    self._done_jobs.add(job_id)
            except Exception:
                pass


def event_entry(event: Event) -> dict[str, Any]:
    """Format one job / progress event for the SSE stream.

    Public helper (no leading underscore) so the route factory in
    ``plugin.py`` can call it without depending on a private symbol.
    """
    data: dict[str, Any] = {"job_id": getattr(event, "job_id", "")}
    if isinstance(event, JobCompleted):
        # Result download is authorized via the submission response's result_token
        # (capability isolation), rather than broadcast in event payloads.
        data["artifact_id"] = event.artifact_id
    elif isinstance(event, JobFailed):
        data["error"] = event.error
    elif isinstance(event, ProgressFrame):
        data.update(event.frame)
    return {
        "event": _EVENT_NAMES.get(type(event), type(event).__name__),
        "data": data,
    }


__all__ = [
    "SSE_KEEPALIVE_SECONDS",
    "OCRServiceImpl",
    "event_entry",
]
# Phase 3.8 (4.8, 2026-09-05): config seeding / suffix / error-sanitization
# helpers moved to :mod:`omniscribe.plugins.ocr.services` — import from there.
