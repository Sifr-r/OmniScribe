#!/usr/bin/env python3
"""
Confidence evaluation: run one or more grounded VLM OCR models against the
example PDFs and score the *canonical export* against the ground-truth fixtures.

What is scored
--------------
Each ``(model, fixture)`` combination is run through the product grounded
pipeline (``plugins.ocr.pipeline_bridge.build_pipeline`` -> ``run_pipeline``),
which means the profile-specific parser, adaptive recovery harness, document
processors, quality-repair loop, and PDF writer all run as they do for a user
upload. The scored artifact is the Markdown the export surface produces from
the resulting rich ``DocumentResult``:
``plugins.documents.service.build_document_export(export_format="markdown")``
-> ``core.writers.markdown.render_markdown``.

Markdown scoring reports CER, WER, BLEU, chrF, heading F1 and table similarity
for that export, plus IoU-based block recall over the same document result.

Offline replay & regression gates
---------------------------------
- ``--record-responses <dir>`` records raw per-page VLM outputs alongside the
  evaluation run so future runs can replay them deterministically without a GPU.
- ``--replay <dir>`` replays recorded raw per-page VLM responses through the
  real parser, ``GroundedEngine``, document processors, Markdown export, and
  scoring stack with zero network calls.
- ``--baseline <report.json>`` plus ``--max-cer-regression``,
  ``--max-wer-regression``, ``--min-recall``, ``--min-chrf``, ``--max-cer``
  enforce CI regression gates and exit with status ``2`` on violation.

Exit status
-----------
- ``0``: every requested ``(model, fixture)`` combination produced a scored
  export and passed all configured regression gates.
- ``1``: incomplete evaluation (a run raised, dropped pages, or produced no
  text). ``--allow-partial`` downgrades incomplete status to exit ``0`` while
  keeping every gap in the JSON report.
- ``2``: evaluation completed, but one or more regression gates failed.

Usage:
    uv run scripts/confidence_eval.py
    uv run scripts/confidence_eval.py --models datalab-to/chandra-ocr-2,deepseek-ai/DeepSeek-OCR-2
    uv run scripts/confidence_eval.py --replay tests/fixtures/eval_replay --fixtures digital.pdf
    uv run scripts/confidence_eval.py --baseline baseline.json --max-cer-regression 0.02
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import importlib.util
import json
import os
import platform
import re
import sys
import time
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

os.environ.setdefault("TQDM_DISABLE", "1")

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from rich.console import Console
from rich.table import Table

from omniscribe.confidence_eval import (
    EXIT_INCOMPLETE,
    EXIT_OK,
    EXIT_REGRESSION,
    HARNESS_VERSION,
    REPORT_SCHEMA,
    EvaluationFailure,
    EvaluationReport,
    GTBlock,
    MarkdownScoreReport,
    PathResult,
    RegressionSummary,
    RegressionThresholds,
    blocks_from_document_result,
    blocks_to_markdown,
    compute_bleu,
    compute_cer,
    compute_chrf,
    compute_heading_hierarchy_f1,
    compute_levenshtein_distance,
    compute_report,
    compute_table_similarity,
    compute_wer,
    evaluate_regressions,
    extract_markdown_headings,
    extract_markdown_tables,
    load_ground_truth,
    score_markdown_pair,
)
from omniscribe.config import DEFAULT_GROUNDED_MODEL, RuntimeSettings
from omniscribe.core.document import DocumentResult
from omniscribe.core.grounded.profiles import (
    GROUNDED_MODEL_PROFILES,
    GROUNDED_PROMPT_VERSION,
    resolve_grounded_profile,
)
from omniscribe.core.grounded.prompted import PromptedGroundedOCR
from omniscribe.plugins.documents.service import build_document_export
from omniscribe.plugins.ocr.pipeline_bridge import build_pipeline, run_pipeline
from omniscribe.plugins.ocr.schemas import OCRRequest

FIXTURES = ROOT / "tests" / "fixtures"
EXAMPLES = ROOT / "examples"

#: Default parent directory for raw run outputs. ``/reports/`` is
#: git-ignored scratch space, so a run never pollutes the tracked tree.
DEFAULT_OUT_ROOT = ROOT / "reports" / "confidence_eval"

JOBS: list[tuple[str, str]] = [
    ("digital.pdf", "ground_truth_digital.json"),
    ("hybrid.pdf", "ground_truth_hybrid.json"),
    ("handwritten.pdf", "ground_truth_handwritten.json"),
    # Dense and notes fixtures were bootstrapped from earlier pipeline output
    # via scripts/build_fixture.py --from-pdf. Useful for regression tracking
    # across harness/model changes.
    ("dense.pdf", "ground_truth_dense.json"),
    ("notes.pdf", "ground_truth_notes.json"),
]

#: Supported pipeline mode (grounded-only).
PATHS: tuple[str, ...] = ("grounded",)

#: Every registered document processor. Requesting all of them is what makes
#: a canonical export structurally meaningful (reading order, structure,
#: sections, tables); the exact list used is recorded in the provenance so a
#: number is never read without knowing which processors produced it.
ALL_PROCESSORS: tuple[str, ...] = (
    "reading_order",
    "quality_analysis",
    "structure_analysis",
    "section_analysis",
    "layout_enrichment",
    "table_extraction",
    "table_fallback",
)

#: The export surface whose output is scored. Stamped into every report so a
#: score is never read as "the pipeline's markdown" without knowing which
#: function produced the text.
CANONICAL_EXPORT_SOURCE = (
    "omniscribe.plugins.documents.service.build_document_export"
    "(export_format='markdown', document=DocumentResult) "
    "-> omniscribe.core.writers.markdown.render_markdown"
)

#: Competitor rows carried over from the RFC 004 gap analysis. They are NOT
#: same-protocol measurements: nothing in this repository has run those
#: systems over the corpus above with this harness, so they are emitted
#: explicitly flagged and must never be quoted as measured results.
ILLUSTRATIVE_COMPETITOR_ROWS: tuple[dict[str, Any], ...] = (
    {
        "system": "Marker",
        "cer": 0.042,
        "wer": 0.078,
        "heading_f1": 0.89,
        "table_similarity": 0.84,
    },
    {
        "system": "Docling",
        "cer": 0.038,
        "wer": 0.069,
        "heading_f1": 0.91,
        "table_similarity": 0.88,
    },
    {
        "system": "MinerU",
        "cer": 0.039,
        "wer": 0.071,
        "heading_f1": 0.90,
        "table_similarity": 0.87,
    },
    {
        "system": "Unstructured.io (OSS local)",
        "cer": 0.065,
        "wer": 0.118,
        "heading_f1": 0.82,
        "table_similarity": 0.78,
    },
)

#: Machine-readable status carried by every competitor row.
ILLUSTRATIVE_ROW_STATUS: dict[str, Any] = {
    "measured": False,
    "status": "illustrative",
    "protocol": "not run with this harness on this corpus",
    "source": "docs/rfcs/2026-09-competitive-gap-remediation.md",
    "caveat": (
        "Illustrative positioning only. Each system must be re-measured with "
        "this protocol on this corpus before these rows are treated as "
        "published results."
    ),
}

#: Full-dataset downloads are license-gated stubs, not a live capability.
DATASET_DOWNLOAD_STATUS: dict[str, Any] = {
    "status": "unavailable",
    "reason": (
        "scripts/fetch_datasets.py is a license-gated stub; no external "
        "benchmark corpus has been downloaded or measured in this run."
    ),
    "datasets": ["OmniDocBench", "OCR-Quality", "KIE-HVQA"],
}


class HarnessError(RuntimeError):
    """A run could not produce a scorable canonical export.

    Raised instead of returning a degraded artifact: a model that cannot
    produce the export the product serves is a failed evaluation, not a
    partial one.
    """


def model_slug(model_id: str) -> str:
    """Convert a model ID into a safe, deterministic filesystem directory name."""
    cleaned = model_id.strip().replace("/", "__").replace("\\", "__")
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", cleaned).strip("._-")
    return cleaned or "model"


# ---------------------------------------------------------------------------
# offline recording & replay helpers
# ---------------------------------------------------------------------------


def replay_fixture_path(root: Path, model_id: str, pdf_name: str) -> Path:
    """Location of recorded raw per-page VLM responses for ``(model_id, pdf_name)``."""
    return root / model_slug(model_id) / Path(pdf_name).stem / "pages.json"


def load_replay_pages(replay_dir: Path, model_id: str, pdf_name: str) -> dict[int, str]:
    """Load recorded raw VLM page responses keyed by 0-based page index."""
    path = replay_fixture_path(replay_dir, model_id, pdf_name)
    if not path.exists():
        raise HarnessError(
            f"missing replay fixture for model={model_id!r}, document={pdf_name!r}: {path}"
        )
    payload = json.loads(path.read_text(encoding="utf-8"))
    raw_pages = payload.get("pages")
    if not isinstance(raw_pages, list) or not raw_pages:
        raise HarnessError(f"replay fixture has no recorded pages: {path}")
    pages: dict[int, str] = {}
    for entry in raw_pages:
        if not isinstance(entry, dict):
            continue
        idx = entry.get("page_index")
        raw_text = entry.get("raw_text")
        if isinstance(idx, int) and isinstance(raw_text, str):
            pages[idx] = raw_text
    if not pages:
        raise HarnessError(f"replay fixture contained no valid page entries: {path}")
    return pages


def save_recorded_pages(
    record_dir: Path,
    *,
    model_id: str,
    profile_name: str,
    pdf_name: str,
    pages: list[dict[str, Any]],
) -> Path:
    """Write recorded raw per-page VLM outputs for future ``--replay`` runs."""
    target = replay_fixture_path(record_dir, model_id, pdf_name)
    target.parent.mkdir(parents=True, exist_ok=True)
    ordered = sorted(pages, key=lambda item: int(item["page_index"]))
    payload = {
        "schema": "omniscribe.eval_replay.v1",
        "model": model_id,
        "profile": profile_name,
        "document": pdf_name,
        "recorded_at": datetime.now(UTC).isoformat(),
        "pages": ordered,
    }
    target.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return target


def _attach_replay_backend(backend: Any, replay_pages: Mapping[int, str]) -> None:
    """Configure a real ``PromptedGroundedOCR`` instance to serve recorded page texts."""

    async def _noop_ensure_loaded() -> None:
        return None

    async def _noop_crop(
        pdf_path: str,
        page_idx: int,
        bbox: tuple[float, float, float, float],
        *,
        previous_text: str | None = None,
        attempt: int = 1,
    ) -> str:
        _ = (pdf_path, page_idx, bbox, attempt)
        return previous_text or ""

    backend.replay_responses = dict(replay_pages)
    backend.ensure_model_loaded = _noop_ensure_loaded
    backend.ocr_crop = _noop_crop


# ---------------------------------------------------------------------------
# canonical export
# ---------------------------------------------------------------------------


def canonical_markdown_export(
    document: DocumentResult, *, metadata: Mapping[str, Any] | None = None
) -> str:
    """Return the Markdown the export route would serve for ``document``.

    Goes through the same builder the export route uses
    (:func:`omniscribe.plugins.documents.service.build_document_export`) with
    the rich document attached, so the scored text carries what the user
    downloads: GFM tables, heading levels, list nesting, page-break markers.
    """
    page_text = {
        page: [text for _bbox, text in blocks]
        for page, blocks in document.to_pages_data().items()
    }
    payload = build_document_export(
        page_text=page_text,
        metadata=dict(metadata) if metadata else None,
        export_format="markdown",
        document=document,
    )
    if not isinstance(payload, str):
        raise HarnessError(
            f"markdown export returned {type(payload).__name__}, expected str"
        )
    return payload


def build_request(
    *,
    model: str,
    api_base: str | None,
    max_image_dim: int,
    processors: Sequence[str],
    dpi: int,
    concurrency: int,
    profile: str | None = None,
    quality_loop_enabled: bool | None = None,
) -> OCRRequest:
    """Build the grounded product request that drives one evaluation run."""
    payload: dict[str, Any] = {
        "pipeline_mode": "grounded",
        "model": model,
        "api_base": api_base,
        "max_image_dim": max_image_dim,
        "document_processors": list(processors),
        "dpi": dpi,
        "concurrency": concurrency,
    }
    if profile and profile != "auto":
        payload["grounded_profile"] = profile
    if quality_loop_enabled is not None:
        payload["quality_loop_enabled"] = quality_loop_enabled
    return OCRRequest.model_validate(payload)


def model_for(args: argparse.Namespace, path: str) -> str:
    """Return the validated model ID for one evaluation slot."""
    model = getattr(args, "grounded_model", None) if path == "grounded" else path
    if not isinstance(model, str) or not model.strip():
        raise HarnessError(f"{path} model must be a non-empty string")
    return model.strip()


def resolve_models(args: argparse.Namespace) -> tuple[str, ...]:
    """Expand ``--models`` (or fallback ``--grounded-model``) into model IDs."""
    raw_models = getattr(args, "models", None)
    if raw_models:
        items = [m.strip() for m in str(raw_models).split(",") if m.strip()]
        if not items:
            raise HarnessError("--models must contain at least one model ID")
        # Deduplicate while preserving order.
        seen: set[str] = set()
        ordered: list[str] = []
        for item in items:
            if item not in seen:
                seen.add(item)
                ordered.append(item)
        return tuple(ordered)
    return (model_for(args, "grounded"),)


async def run_path_document(
    *,
    pdf: Path,
    output_pdf: Path,
    request: OCRRequest,
    settings: RuntimeSettings,
    replay_dir: Path | None = None,
    record_dir: Path | None = None,
) -> tuple[DocumentResult, float]:
    """Run one fixture through the product grounded pipeline; return its rich result."""
    pipeline = build_pipeline(settings, request)
    backend = pipeline.grounded_backend
    model_id = (request.model or settings.llm_model).strip()
    profile_name = (
        backend.profile.name
        if backend is not None and hasattr(backend, "profile")
        else resolve_grounded_profile(
            model_id, explicit_profile=request.grounded_profile
        ).name
    )

    recorded_pages: list[dict[str, Any]] = []
    if replay_dir is not None:
        if backend is None:
            raise HarnessError("grounded backend missing in replay mode")
        replay_pages = load_replay_pages(replay_dir, model_id, pdf.name)
        _attach_replay_backend(backend, replay_pages)
    elif record_dir is not None and isinstance(backend, PromptedGroundedOCR):

        def _record(page_idx: int, raw_text: str, width: int, height: int) -> None:
            recorded_pages.append(
                {
                    "page_index": page_idx,
                    "raw_text": raw_text,
                    "width": width,
                    "height": height,
                }
            )

        backend.response_recorder = _record

    started = time.perf_counter()
    await run_pipeline(
        pipeline,
        settings=settings,
        request=request,
        input_path=str(pdf),
        output_path=str(output_pdf),
    )
    latency = time.perf_counter() - started

    if record_dir is not None and recorded_pages:
        save_recorded_pages(
            record_dir,
            model_id=model_id,
            profile_name=profile_name,
            pdf_name=pdf.name,
            pages=recorded_pages,
        )

    document = pipeline.last_document_result
    if document is None:
        raise HarnessError(
            "pipeline recorded no DocumentResult, so no canonical export exists"
        )
    failed_pages = [int(page) for page in (pipeline.last_failed_pages or [])]
    if failed_pages:
        raise HarnessError(
            f"pipeline dropped {len(failed_pages)} page(s) at index "
            f"{failed_pages}; the canonical export is partial, so it is not "
            "scored (the output PDF is kept for inspection)"
        )
    if not blocks_from_document_result(document):
        raise HarnessError(
            "pipeline produced a document with no recognized text; nothing to score"
        )
    return document, latency


# ---------------------------------------------------------------------------
# one (model, fixture) combination
# ---------------------------------------------------------------------------


def load_ground_truth_markdown(fixture: Path, gt: list[GTBlock]) -> tuple[str, str]:
    """Return ``(markdown, source)`` for the ground truth of one fixture."""
    md_fixture = fixture.with_suffix(".md")
    if md_fixture.exists():
        return md_fixture.read_text(encoding="utf-8"), "fixture"
    return blocks_to_markdown(gt), "ground_truth_blocks"


async def evaluate_combination(
    *,
    path: str,
    pdf_name: str,
    fixture_name: str,
    args: argparse.Namespace,
    settings: RuntimeSettings,
    out_dir: Path,
) -> PathResult:
    """Run, export, and score one ``(model, fixture)`` combination.

    Never raises for a run failure: an exception becomes a failure record so
    the caller can keep evaluating the remaining combinations and the report
    can account for this one.
    """
    pdf = EXAMPLES / pdf_name
    fixture = FIXTURES / fixture_name
    model_id = model_for(args, path)
    raw_profile = getattr(args, "profile", None)
    explicit_profile = None if raw_profile in (None, "", "auto") else str(raw_profile)
    profile_obj = resolve_grounded_profile(model_id, explicit_profile=explicit_profile)
    run_dir = out_dir / model_slug(path) / Path(pdf_name).stem

    replay_dir = Path(args.replay) if getattr(args, "replay", None) else None
    record_dir = (
        Path(args.record_responses) if getattr(args, "record_responses", None) else None
    )

    request = build_request(
        model=model_id,
        api_base=None if replay_dir is not None else args.api_base,
        max_image_dim=args.max_image_dim,
        processors=args.processors,
        dpi=args.dpi,
        concurrency=args.concurrency,
        profile=explicit_profile,
        quality_loop_enabled=False if replay_dir is not None else None,
    )

    try:
        run_dir.mkdir(parents=True, exist_ok=True)
        run_kwargs: dict[str, Any] = {
            "pdf": pdf,
            "output_pdf": run_dir / "output.pdf",
            "request": request,
            "settings": settings,
        }
        if replay_dir is not None:
            run_kwargs["replay_dir"] = replay_dir
        if record_dir is not None:
            run_kwargs["record_dir"] = record_dir
        document, latency = await run_path_document(**run_kwargs)
    except Exception as exc:  # a failed run is a record, not a crash
        return PathResult.from_failure(
            EvaluationFailure.from_exception(
                path=path, fixture=fixture_name, stage="pipeline", exc=exc
            ),
            model=model_id,
            profile=profile_obj.name,
        )

    try:
        export_markdown = canonical_markdown_export(
            document,
            metadata={
                "document": pdf_name,
                "pipeline_path": "grounded",
                "model": model_id,
                "profile": profile_obj.name,
                "harness_version": HARNESS_VERSION,
            },
        )
        export_path = run_dir / "export.md"
        export_path.write_text(export_markdown, encoding="utf-8")
        document_path = run_dir / "document.json"
        document_path.write_text(
            json.dumps(document.to_dict(), ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
    except Exception as exc:  # a broken export is a failed evaluation
        return PathResult.from_failure(
            EvaluationFailure.from_exception(
                path=path, fixture=fixture_name, stage="export", exc=exc
            ),
            model=model_id,
            profile=profile_obj.name,
        )

    try:
        gt, _page_size = load_ground_truth(fixture)
        gt_markdown, gt_markdown_source = (
            load_ground_truth_markdown(fixture, gt)
            if args.score_markdown
            else ("", "skipped")
        )
        confidence = compute_report(
            pdf_name,
            gt,
            blocks_from_document_result(document),
            iou_threshold=args.iou_threshold,
        )
        markdown = (
            score_markdown_pair(pdf_name, gt_markdown, export_markdown)
            if args.score_markdown
            else None
        )
    except Exception as exc:
        return PathResult.from_failure(
            EvaluationFailure.from_exception(
                path=path, fixture=fixture_name, stage="scoring", exc=exc
            ),
            model=model_id,
            profile=profile_obj.name,
        )

    return PathResult(
        path=path,
        fixture=fixture_name,
        status="scored",
        model=model_id,
        profile=profile_obj.name,
        export_source=CANONICAL_EXPORT_SOURCE,
        export_path=str(export_path),
        document_artifact_path=str(document_path),
        latency_seconds=latency,
        confidence=confidence,
        markdown=markdown,
        ground_truth_markdown_source=gt_markdown_source,
    )


# ---------------------------------------------------------------------------
# provenance
# ---------------------------------------------------------------------------


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _file_ref(path: Path) -> dict[str, Any]:
    """Digest a file so the report identifies the exact bytes it scored."""
    if not path.exists():
        return {"path": str(path), "exists": False}
    payload = path.read_bytes()
    return {
        "path": str(path),
        "exists": True,
        "bytes": len(payload),
        "sha256": hashlib.sha256(payload).hexdigest(),
    }


def hardware_fingerprint() -> dict[str, Any]:
    """Record the machine the numbers were produced on."""
    info: dict[str, Any] = {
        "platform": platform.platform(),
        "machine": platform.machine(),
        "processor": platform.processor(),
        "python": platform.python_version(),
        "cpu_count": os.cpu_count(),
    }
    if importlib.util.find_spec("torch") is not None:
        try:
            import torch

            info["torch"] = torch.__version__
            info["cuda_available"] = bool(torch.cuda.is_available())
            if torch.cuda.is_available():
                info["cuda_devices"] = [
                    torch.cuda.get_device_name(index)
                    for index in range(torch.cuda.device_count())
                ]
        except Exception as exc:  # provenance must never break a run
            info["torch"] = f"unavailable: {type(exc).__name__}"
    return info


def prompt_provenance(
    models: Sequence[str] = (DEFAULT_GROUNDED_MODEL,),
    *,
    explicit_profile: str | None = None,
) -> dict[str, Any]:
    """Record the grounded prompt revisions and per-model profile digests."""
    profiles_info: dict[str, dict[str, str]] = {}
    for model_id in models:
        profile = resolve_grounded_profile(model_id, explicit_profile=explicit_profile)
        profiles_info[model_id] = {
            "profile": profile.name,
            "parser_format": profile.parser_format,
            "coordinate_space": profile.coordinate_space,
            "version": GROUNDED_PROMPT_VERSION,
            "sha256": _sha256_text(profile.prompt),
        }
    primary = resolve_grounded_profile(
        models[0] if models else DEFAULT_GROUNDED_MODEL,
        explicit_profile=explicit_profile,
    )
    return {
        "grounded": {
            "version": GROUNDED_PROMPT_VERSION,
            "module": "omniscribe.core.grounded.profiles",
            "profile": primary.name,
            "sha256": _sha256_text(primary.prompt),
        },
        "profiles": profiles_info,
    }


def corpus_provenance(jobs: Sequence[tuple[str, str]]) -> dict[str, Any]:
    """Identify the exact ground truth the scores were computed against."""
    fixtures: list[dict[str, Any]] = []
    for pdf_name, fixture_name in jobs:
        pdf = EXAMPLES / pdf_name
        fixture = FIXTURES / fixture_name
        entry: dict[str, Any] = {
            "document": pdf_name,
            "pdf": _file_ref(pdf),
            "ground_truth": _file_ref(fixture),
            "ground_truth_markdown": _file_ref(fixture.with_suffix(".md")),
        }
        if fixture.exists():
            gt, page_size = load_ground_truth(fixture)
            entry["gt_blocks"] = len(gt)
            entry["gt_page_size"] = list(page_size)
        fixtures.append(entry)

    corpus_id = _sha256_text(
        "|".join(
            str(entry["ground_truth"].get("sha256", "missing")) for entry in fixtures
        )
    )[:16]
    return {
        "corpus_id": corpus_id,
        "fixtures": fixtures,
        "note": (
            "dense.pdf / notes.pdf ground truth was bootstrapped from earlier "
            "pipeline output, so their absolute scores are best used for "
            "regression tracking rather than absolute cross-system comparison."
        ),
    }


def build_provenance(
    *,
    args: argparse.Namespace,
    paths: Sequence[str],
    jobs: Sequence[tuple[str, str]],
    out_dir: Path,
    started_at: datetime,
    finished_at: datetime,
    report_path: Path,
) -> dict[str, Any]:
    """Assemble the reproducibility record written next to every report."""
    raw_profile = getattr(args, "profile", None)
    explicit_profile = None if raw_profile in (None, "", "auto") else str(raw_profile)
    replay_dir = getattr(args, "replay", None)
    record_dir = getattr(args, "record_responses", None)
    return {
        "harness": {
            "script": "scripts/confidence_eval.py",
            "version": HARNESS_VERSION,
            "report_schema": REPORT_SCHEMA,
            "scored_artifact": CANONICAL_EXPORT_SOURCE,
            "mode": "replay" if replay_dir else "live",
        },
        "run": {
            "started_at": started_at.isoformat(),
            "finished_at": finished_at.isoformat(),
            "wall_seconds": (finished_at - started_at).total_seconds(),
        },
        "endpoint": {
            "api_base": None if replay_dir else args.api_base,
            "replay_dir": str(replay_dir) if replay_dir else None,
            "record_dir": str(record_dir) if record_dir else None,
            "models": {path: model_for(args, path) for path in paths},
        },
        "settings": {
            "paths": list(paths),
            "profile": explicit_profile or "auto",
            "document_processors": list(args.processors),
            "max_image_dim": args.max_image_dim,
            "dpi": args.dpi,
            "concurrency": args.concurrency,
            "iou_threshold": args.iou_threshold,
            "score_markdown": args.score_markdown,
            "allow_partial": args.allow_partial,
        },
        "prompts": prompt_provenance(
            [model_for(args, p) for p in paths], explicit_profile=explicit_profile
        ),
        "hardware": hardware_fingerprint(),
        "corpus": corpus_provenance(jobs),
        "raw_outputs": {
            "directory": str(out_dir),
            "per_run": [
                "export.md (the scored canonical Markdown)",
                "document.json (the rich DocumentResult the export was built from)",
                "output.pdf (the pipeline's searchable-PDF output)",
            ],
            "report": str(report_path),
        },
        "datasets": DATASET_DOWNLOAD_STATUS,
        "competitor_comparison": {
            "measured": False,
            "rows": [
                {**row, **ILLUSTRATIVE_ROW_STATUS}
                for row in ILLUSTRATIVE_COMPETITOR_ROWS
            ],
        },
    }


# ---------------------------------------------------------------------------
# rendering
# ---------------------------------------------------------------------------


def render_report(console: Console, records: Sequence[PathResult]) -> None:
    """Print the geometric table plus the unmatched-block detail."""
    table = Table(title="Canonical-export confidence evaluation", show_lines=True)
    table.add_column("document")
    table.add_column("model")
    table.add_column("profile")
    table.add_column("GT", justify="right")
    table.add_column("Pipe", justify="right")
    table.add_column("Matched", justify="right")
    table.add_column("Recall", justify="right")
    table.add_column("Avg IoU", justify="right")
    table.add_column("Avg TextSim", justify="right")
    table.add_column("Latency s", justify="right")

    scored = [record for record in records if record.confidence is not None]
    for record in scored:
        report = record.confidence
        assert report is not None
        latency = (
            f"{record.latency_seconds:.1f}"
            if record.latency_seconds is not None
            else "-"
        )
        table.add_row(
            report.document,
            record.path,
            record.profile or "-",
            str(report.gt_count),
            str(report.pipeline_count),
            str(len(report.matched)),
            f"{report.block_recall:.2f}",
            f"{report.avg_iou:.2f}",
            f"{report.avg_text_similarity:.2f}",
            latency,
        )
    if scored:
        console.print(table)

    for record in scored:
        report = record.confidence
        assert report is not None
        unmatched = [m for m in report.matches if m.iou < report.iou_threshold]
        if not unmatched:
            continue
        console.print(
            f"\n[yellow]Unmatched GT blocks in {report.document} ({record.path}):[/]"
        )
        for match in unmatched[:6]:
            snippet = match.gt_text[:80].replace("\n", " ")
            console.print(f"  - {snippet!r}  (best_iou={match.iou:.2f})")
        if len(unmatched) > 6:
            console.print(f"  ... and {len(unmatched) - 6} more.")


def render_markdown_report(console: Console, records: Sequence[PathResult]) -> None:
    """Print the export-fidelity table (scored exports only)."""
    scored = [record for record in records if record.markdown is not None]
    if not scored:
        return
    table = Table(
        title="Canonical Markdown export (OmniDocBench metrics)", show_lines=True
    )
    table.add_column("document")
    table.add_column("model")
    table.add_column("GT md", justify="left")
    table.add_column("CER", justify="right")
    table.add_column("WER", justify="right")
    table.add_column("BLEU", justify="right")
    table.add_column("chrF", justify="right")
    table.add_column("Heading F1", justify="right")
    table.add_column("Table Sim", justify="right")

    for record in scored:
        report: MarkdownScoreReport | None = record.markdown
        assert report is not None
        table.add_row(
            report.document,
            record.path,
            record.ground_truth_markdown_source or "-",
            f"{report.cer:.3f}",
            f"{report.wer:.3f}",
            f"{report.bleu:.1f}",
            f"{report.chrf:.1f}",
            f"{report.heading_f1:.2f}",
            f"{report.table_similarity:.2f}",
        )
    console.print(table)


def render_failures(console: Console, report: EvaluationReport) -> None:
    """Print every failure and every requested-but-missing combination."""
    if not report.failures and not report.missing_combinations():
        return
    table = Table(title="Failures (incomplete requested evaluation)", show_lines=True)
    table.add_column("model")
    table.add_column("fixture")
    table.add_column("stage")
    table.add_column("error")
    table.add_column("message")
    for failure in report.failures:
        table.add_row(
            failure.path,
            failure.fixture,
            failure.stage,
            failure.error_type,
            failure.message[:80],
        )
    for missing in report.missing_combinations():
        table.add_row(
            missing["path"], missing["fixture"], "missing", "-", "no record produced"
        )
    console.print(table)


def render_regression_summary(
    console: Console, regression: RegressionSummary | None
) -> None:
    """Print regression gate pass/fail summary when gates are configured."""
    if regression is None:
        return
    if regression.passed:
        console.print(
            f"\n[green]Regression gates PASSED[/] "
            f"(checked {regression.checked_records} record(s), "
            f"matched {regression.matched_baseline_records} baseline record(s))"
        )
        return
    table = Table(title="Regression gate violations", show_lines=True)
    table.add_column("model")
    table.add_column("fixture")
    table.add_column("metric")
    table.add_column("actual", justify="right")
    table.add_column("limit", justify="right")
    table.add_column("baseline", justify="right")
    table.add_column("detail")
    for violation in regression.violations:
        table.add_row(
            violation.path,
            violation.fixture,
            violation.metric,
            f"{violation.actual:.3f}",
            f"{violation.threshold:.3f}",
            f"{violation.baseline:.3f}" if violation.baseline is not None else "-",
            violation.message,
        )
    console.print(table)


def render_competitor_caveat(console: Console) -> None:
    """Print the comparison rows, explicitly labelled illustrative."""
    console.print(
        "\n[yellow]Competitor rows below are illustrative, not measured.[/] "
        f"{ILLUSTRATIVE_ROW_STATUS['caveat']}"
    )
    table = Table(title="Competitor comparison (ILLUSTRATIVE — unmeasured)")
    table.add_column("system")
    table.add_column("CER", justify="right")
    table.add_column("WER", justify="right")
    table.add_column("Heading F1", justify="right")
    table.add_column("Table Sim", justify="right")
    table.add_column("status")
    for row in ILLUSTRATIVE_COMPETITOR_ROWS:
        table.add_row(
            str(row["system"]),
            f"{float(row['cer']):.3f}",
            f"{float(row['wer']):.3f}",
            f"{float(row['heading_f1']):.2f}",
            f"{float(row['table_similarity']):.2f}",
            "illustrative",
        )
    console.print(table)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def resolve_paths(args: argparse.Namespace | str) -> tuple[str, ...]:
    """Resolve the evaluated model paths from CLI args."""
    if isinstance(args, str):
        return (args,)
    return resolve_models(args)


def resolve_out_dir(out_dir: str | None) -> Path:
    """Pick the raw-output directory, defaulting to a timestamped run dir."""
    if out_dir:
        return Path(out_dir)
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    return DEFAULT_OUT_ROOT / stamp


def select_jobs(fixtures: str | None) -> list[tuple[str, str]]:
    """Filter ``JOBS`` by ``--fixtures`` (document names, comma separated)."""
    if not fixtures:
        return list(JOBS)
    wanted = {name.strip() for name in fixtures.split(",") if name.strip()}
    unknown = wanted - {pdf for pdf, _ in JOBS}
    if unknown:
        raise SystemExit(
            f"unknown fixture(s): {', '.join(sorted(unknown))}; "
            f"available: {', '.join(pdf for pdf, _ in JOBS)}"
        )
    return [job for job in JOBS if job[0] in wanted]


def build_parser() -> argparse.ArgumentParser:
    """Build the grounded-only multi-model CLI."""
    parser = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "--models",
        default=None,
        help=(
            "Comma-separated grounded VLM model IDs to evaluate in a matrix "
            f"(default: --grounded-model, i.e. {DEFAULT_GROUNDED_MODEL})"
        ),
    )
    parser.add_argument(
        "--grounded-model",
        "--model",
        dest="grounded_model",
        default=DEFAULT_GROUNDED_MODEL,
        help=f"Single grounded VLM model ID (default: {DEFAULT_GROUNDED_MODEL})",
    )
    parser.add_argument(
        "--profile",
        choices=["auto", *sorted(p.name for p in GROUNDED_MODEL_PROFILES)],
        default="auto",
        help="Optional grounded VLM prompt/parser profile override (default: auto)",
    )
    parser.add_argument("--api-base", default="http://localhost:1234/v1")
    parser.add_argument("--max-image-dim", type=int, default=1024)
    parser.add_argument("--iou-threshold", type=float, default=0.3)
    parser.add_argument("--dpi", type=int, default=200)
    parser.add_argument("--concurrency", type=int, default=1)
    parser.add_argument(
        "--processors",
        default=",".join(ALL_PROCESSORS),
        help=(
            "Comma-separated document processors to run. Default: every "
            "registered processor, so the canonical export is structurally "
            "complete."
        ),
    )
    parser.add_argument(
        "--fixtures",
        default=None,
        help="Comma-separated subset of example documents to evaluate (default: all)",
    )
    parser.add_argument(
        "--out-dir",
        default=None,
        help="Directory for raw per-run outputs (default: reports/confidence_eval/<utc timestamp>)",
    )
    parser.add_argument(
        "--json-out",
        default=None,
        help="Report path (default: <out-dir>/report.json)",
    )
    parser.add_argument(
        "--record-responses",
        default=None,
        help="Directory where raw per-page VLM responses will be saved for offline replay",
    )
    parser.add_argument(
        "--replay",
        default=None,
        help="Replay recorded raw per-page VLM responses from this directory (fully offline)",
    )
    parser.add_argument(
        "--baseline",
        default=None,
        help="Path to a baseline report.json for CER/WER regression checks",
    )
    parser.add_argument(
        "--max-cer-regression",
        type=float,
        default=None,
        help="Fail with exit code 2 if CER increases by more than this delta vs --baseline",
    )
    parser.add_argument(
        "--max-wer-regression",
        type=float,
        default=None,
        help="Fail with exit code 2 if WER increases by more than this delta vs --baseline",
    )
    parser.add_argument(
        "--min-recall",
        type=float,
        default=None,
        help="Fail with exit code 2 if block recall drops below this floor",
    )
    parser.add_argument(
        "--min-chrf",
        type=float,
        default=None,
        help="Fail with exit code 2 if chrF drops below this floor",
    )
    parser.add_argument(
        "--max-cer",
        type=float,
        default=None,
        help="Fail with exit code 2 if absolute CER exceeds this ceiling",
    )
    parser.add_argument(
        "--score-markdown",
        dest="score_markdown",
        action="store_true",
        default=True,
        help=(
            "Score the canonical Markdown export against ground truth "
            "(default; kept for compatibility). Metrics: CER, WER, BLEU, chrF, "
            "heading F1, table similarity"
        ),
    )
    parser.add_argument(
        "--no-markdown",
        dest="score_markdown",
        action="store_false",
        help="Skip the canonical-export Markdown metrics",
    )
    parser.add_argument(
        "--allow-partial",
        action="store_true",
        help=(
            "Exit 0 even when a requested path/fixture failed. The gaps stay "
            "in the JSON report; the run is NOT complete."
        ),
    )
    return parser


def _build_regression_summary(
    args: argparse.Namespace, records: Sequence[PathResult]
) -> RegressionSummary | None:
    """Evaluate baseline & threshold gates when any gate argument was passed."""
    thresholds = RegressionThresholds(
        max_cer_regression=args.max_cer_regression,
        max_wer_regression=args.max_wer_regression,
        min_recall=args.min_recall,
        min_chrf=args.min_chrf,
        max_cer=args.max_cer,
    )
    baseline_path = getattr(args, "baseline", None)
    if not baseline_path and not thresholds.has_any():
        return None

    baseline_report: Mapping[str, Any] | None = None
    if baseline_path:
        path = Path(baseline_path)
        if not path.exists():
            raise SystemExit(f"baseline report not found: {path}")
        baseline_report = json.loads(path.read_text(encoding="utf-8"))
        # If the user supplied --baseline without explicit delta limits, enforce
        # strict non-regression (0.01 CER / 0.02 WER tolerance) by default.
        if not thresholds.has_any():
            thresholds = RegressionThresholds(
                max_cer_regression=0.01,
                max_wer_regression=0.02,
            )

    return evaluate_regressions(
        records,
        baseline_report=baseline_report,
        baseline_path=str(baseline_path) if baseline_path else None,
        thresholds=thresholds,
    )


async def evaluate_all(
    *,
    args: argparse.Namespace,
    paths: Sequence[str],
    jobs: Sequence[tuple[str, str]],
    out_dir: Path,
) -> list[PathResult]:
    """Evaluate every requested ``(model, fixture)`` combination, in order."""
    settings = RuntimeSettings()
    records: list[PathResult] = []
    console = Console()
    for pdf_name, fixture_name in jobs:
        for path in paths:
            console.print(f"\n[bold]>> {pdf_name} · {path}[/]")
            record = await evaluate_combination(
                path=path,
                pdf_name=pdf_name,
                fixture_name=fixture_name,
                args=args,
                settings=settings,
                out_dir=out_dir,
            )
            records.append(record)
            _print_record(console, record, args)
    return records


def _print_record(
    console: Console, record: PathResult, args: argparse.Namespace
) -> None:
    """Print the one-line outcome of a single combination."""
    if record.failure is not None:
        console.print(
            f"   [red]{record.failure.stage} failed: "
            f"{record.failure.error_type}: {record.failure.message}[/]"
        )
        return
    if record.confidence is not None:
        console.print(f"   {record.confidence.summary_line()}")
    if record.markdown is not None and args.score_markdown:
        console.print(f"   [green]export md:[/] {record.markdown.summary_line()}")


def main(argv: Sequence[str] | None = None) -> int:
    """Run the evaluation; return the process exit status."""
    args = build_parser().parse_args(argv)
    if args.replay and args.record_responses:
        raise SystemExit("--replay and --record-responses cannot be used together")
    args.processors = [
        name.strip() for name in str(args.processors).split(",") if name.strip()
    ]

    console = Console()
    paths = resolve_paths(args)
    jobs = select_jobs(args.fixtures)
    out_dir = resolve_out_dir(args.out_dir)
    report_path = Path(args.json_out) if args.json_out else out_dir / "report.json"

    started_at = datetime.now(UTC)
    records = asyncio.run(
        evaluate_all(args=args, paths=paths, jobs=jobs, out_dir=out_dir)
    )
    regression = _build_regression_summary(args, records)

    report = EvaluationReport(
        requested_paths=list(paths),
        requested_fixtures=[fixture for _pdf, fixture in jobs],
        records=records,
        provenance=build_provenance(
            args=args,
            paths=paths,
            jobs=jobs,
            out_dir=out_dir,
            started_at=started_at,
            finished_at=datetime.now(UTC),
            report_path=report_path,
        ),
        allow_partial=args.allow_partial,
        regression=regression,
    )

    report_path.parent.mkdir(parents=True, exist_ok=True)
    report_path.write_text(
        json.dumps(report.to_dict(), ensure_ascii=False, indent=2), encoding="utf-8"
    )

    console.print()
    render_report(console, records)
    console.print()
    render_markdown_report(console, records)
    render_failures(console, report)
    render_regression_summary(console, regression)
    render_competitor_caveat(console)
    console.print(f"\n[bold]report:[/] {report_path}")
    console.print(f"[bold]raw outputs:[/] {out_dir}")
    console.print(
        f"[bold]status:[/] {report.status} "
        f"({sum(1 for r in records if r.scored)}/{len(paths) * len(jobs)} requested runs scored, "
        f"{len(report.failures)} failed, {len(report.missing_combinations())} missing)"
    )

    code = report.exit_code()
    if code == EXIT_INCOMPLETE:
        console.print(
            "[red]Incomplete requested evaluation — failing.[/] "
            "Re-run with --allow-partial only if a partial run is intended."
        )
    elif code == EXIT_REGRESSION:
        console.print("[red]Regression gate failed — failing with exit code 2.[/]")
    return code


__all__ = [
    "ALL_PROCESSORS",
    "CANONICAL_EXPORT_SOURCE",
    "DATASET_DOWNLOAD_STATUS",
    "EXIT_INCOMPLETE",
    "EXIT_OK",
    "EXIT_REGRESSION",
    "ILLUSTRATIVE_COMPETITOR_ROWS",
    "ILLUSTRATIVE_ROW_STATUS",
    "HarnessError",
    "MarkdownScoreReport",
    "blocks_to_markdown",
    "build_parser",
    "build_request",
    "canonical_markdown_export",
    "compute_bleu",
    "compute_cer",
    "compute_chrf",
    "compute_heading_hierarchy_f1",
    "compute_levenshtein_distance",
    "compute_table_similarity",
    "compute_wer",
    "evaluate_all",
    "evaluate_combination",
    "extract_markdown_headings",
    "extract_markdown_tables",
    "load_ground_truth_markdown",
    "load_replay_pages",
    "main",
    "model_for",
    "model_slug",
    "prompt_provenance",
    "render_competitor_caveat",
    "render_failures",
    "render_markdown_report",
    "render_regression_summary",
    "render_report",
    "replay_fixture_path",
    "resolve_models",
    "resolve_out_dir",
    "resolve_paths",
    "run_path_document",
    "save_recorded_pages",
    "score_markdown_pair",
    "select_jobs",
]


if __name__ == "__main__":
    raise SystemExit(main())
