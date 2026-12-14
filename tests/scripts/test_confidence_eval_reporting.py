"""Reporting, multi-model matrix, offline replay, and regression-gate tests
for the grounded-only confidence-eval harness (scripts/confidence_eval.py).
"""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from omniscribe.confidence_eval import (
    EXIT_INCOMPLETE,
    EXIT_OK,
    EXIT_REGRESSION,
    EvaluationFailure,
    EvaluationReport,
    PathResult,
    RegressionThresholds,
    blocks_from_document_result,
    blocks_to_markdown,
    compute_cer,
    compute_table_similarity,
    evaluate_regressions,
    score_markdown_pair,
)
from omniscribe.config import DEFAULT_GROUNDED_MODEL, RuntimeSettings
from omniscribe.core.block_tree import BlockNode, BlockType, DocumentTree, PageTree
from omniscribe.core.block_tree import TableNode as TreeTableNode
from omniscribe.core.document import DocumentBlock, DocumentPage, DocumentResult
from scripts import confidence_eval as harness

ROOT = Path(__file__).resolve().parents[2]

GT_LAYOUT = [
    {
        "block_label": "text",
        "bbox": [100, 50, 900, 100],
        "block_content": "Quarterly Report",
        "page_index": 0,
    },
    {
        "block_label": "table",
        "bbox": [100, 200, 900, 350],
        "block_content": "Region Revenue\nEMEA 120",
        "page_index": 0,
    },
    {
        "block_label": "text",
        "bbox": [100, 400, 900, 500],
        "block_content": "Revenue grew across every region.",
        "page_index": 0,
    },
]


def _cell(text: str, bbox: tuple[float, float, float, float]) -> BlockNode:
    return BlockNode(
        block_type=BlockType.TEXT, bbox=bbox, text=text, page_idx=0, level=0
    )


def sample_document() -> DocumentResult:
    heading = BlockNode(
        block_type=BlockType.SECTION_HEADER,
        bbox=(0.1, 0.05, 0.9, 0.1),
        text="Quarterly Report",
        page_idx=0,
        level=2,
    )
    table = TreeTableNode(
        rows=2,
        cols=2,
        page_idx=0,
        bbox=(0.1, 0.2, 0.9, 0.35),
        cells=[
            [
                _cell("Region", (0.1, 0.2, 0.5, 0.27)),
                _cell("Revenue", (0.5, 0.2, 0.9, 0.27)),
            ],
            [
                _cell("EMEA", (0.1, 0.28, 0.5, 0.35)),
                _cell("120", (0.5, 0.28, 0.9, 0.35)),
            ],
        ],
    )
    body = BlockNode(
        block_type=BlockType.TEXT,
        bbox=(0.1, 0.4, 0.9, 0.5),
        text="Revenue grew across every region.",
        page_idx=0,
    )
    page = PageTree(
        page_idx=0, width=1000, height=1000, children=[heading, table, body]
    )
    return DocumentResult(
        pages=[
            DocumentPage(
                page_index=0,
                width=1000,
                height=1000,
                blocks=[
                    DocumentBlock(
                        bbox=(0.1, 0.05, 0.9, 0.1),
                        text="Quarterly Report",
                        kind="section_header",
                    ),
                    DocumentBlock(
                        bbox=(0.1, 0.2, 0.9, 0.35),
                        text="Region Revenue\nEMEA 120",
                        kind="table",
                    ),
                    DocumentBlock(
                        bbox=(0.1, 0.4, 0.9, 0.5),
                        text="Revenue grew across every region.",
                        kind="text",
                    ),
                ],
            )
        ],
        source_path="sample.pdf",
        tree=DocumentTree(pages=[page], tables=[table]),
    )


def _corpus(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    examples = tmp_path / "examples"
    fixtures = tmp_path / "fixtures"
    examples.mkdir()
    fixtures.mkdir()
    (examples / "sample.pdf").write_bytes(b"%PDF-1.4 synthetic fixture")
    (fixtures / "ground_truth_sample.json").write_text(
        json.dumps(
            {
                "data": {
                    "layout": GT_LAYOUT,
                    "data_info": {"pages": [{"width": 1000, "height": 1000}]},
                }
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(harness, "EXAMPLES", examples)
    monkeypatch.setattr(harness, "FIXTURES", fixtures)
    monkeypatch.setattr(harness, "JOBS", [("sample.pdf", "ground_truth_sample.json")])
    return tmp_path


def _fake_pipeline(
    monkeypatch: pytest.MonkeyPatch,
    *,
    failing_models: frozenset[str] = frozenset(),
) -> None:
    async def _run_path_document(
        *,
        pdf: Path,
        output_pdf: Path,
        request: Any,
        settings: Any,
        replay_dir: Path | None = None,
        record_dir: Path | None = None,
    ) -> tuple[DocumentResult, float]:
        _ = (pdf, settings, replay_dir, record_dir)
        if request.model in failing_models:
            raise ConnectionRefusedError(
                f"[WinError 10061] no endpoint at {request.api_base}"
            )
        output_pdf.write_bytes(b"%PDF-1.4 pipeline output")
        return sample_document(), 0.5

    monkeypatch.setattr(harness, "run_path_document", _run_path_document)


def _run_harness(tmp_path: Path, *extra: str) -> tuple[int, dict[str, Any]]:
    out_dir = tmp_path / "run"
    report_path = out_dir / "report.json"
    exit_code = harness.main(
        [
            "--fixtures",
            "sample.pdf",
            "--out-dir",
            str(out_dir),
            "--json-out",
            str(report_path),
            *extra,
        ]
    )
    return exit_code, json.loads(report_path.read_text(encoding="utf-8"))


# --- 1. canonical export ----------------------------------------------------


def test_canonical_export_differs_from_a_bbox_text_join() -> None:
    document = sample_document()
    export_md = harness.canonical_markdown_export(document)
    join_md = blocks_to_markdown(blocks_from_document_result(document))

    assert "## Quarterly Report" in export_md
    assert "| Region | Revenue |" in export_md
    assert "| --- | --- |" in export_md
    assert "| EMEA | 120 |" in export_md
    assert "##" not in join_md
    assert "| --- |" not in join_md
    assert export_md != join_md
    assert compute_table_similarity(export_md, export_md) == 1.0
    assert compute_table_similarity(join_md, export_md) == 0.0


def test_harness_scores_the_canonical_export(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _corpus(monkeypatch, tmp_path)
    _fake_pipeline(monkeypatch)
    document = sample_document()

    exit_code, report = _run_harness(tmp_path)
    assert exit_code == EXIT_OK

    record = report["records"][0]
    scored_md = Path(record["export_path"]).read_text(encoding="utf-8")
    assert scored_md == harness.canonical_markdown_export(document)
    assert scored_md != blocks_to_markdown(blocks_from_document_result(document))
    assert record["export_source"] == harness.CANONICAL_EXPORT_SOURCE
    assert record["model"] == DEFAULT_GROUNDED_MODEL
    assert record["profile"] == "chandra"

    assert score_markdown_pair("sample.pdf", scored_md, scored_md).cer == 0.0
    assert (
        compute_cer(
            scored_md, blocks_to_markdown(blocks_from_document_result(document))
        )
        > 0.0
    )


def test_export_uses_the_documents_plugin_builder(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[dict[str, Any]] = []
    real_builder = harness.build_document_export

    def _spy(**kwargs: Any) -> Any:
        calls.append(kwargs)
        return real_builder(**kwargs)

    monkeypatch.setattr(harness, "build_document_export", _spy)
    harness.canonical_markdown_export(sample_document())

    assert len(calls) == 1
    assert calls[0]["export_format"] == "markdown"
    assert isinstance(calls[0]["document"], DocumentResult)
    assert calls[0]["page_text"]


# --- 2. multi-model matrix & failures ---------------------------------------


def test_missing_endpoint_fails_the_evaluation(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _corpus(monkeypatch, tmp_path)
    _fake_pipeline(monkeypatch, failing_models=frozenset({DEFAULT_GROUNDED_MODEL}))

    exit_code, report = _run_harness(tmp_path)

    assert exit_code == EXIT_INCOMPLETE
    assert report["status"] == "partial"
    assert len(report["failures"]) == 1
    failure = report["failures"][0]
    assert failure["path"] == DEFAULT_GROUNDED_MODEL
    assert failure["fixture"] == "ground_truth_sample.json"
    assert failure["stage"] == "pipeline"
    assert failure["error_type"] == "ConnectionRefusedError"
    assert "no endpoint" in failure["message"]
    assert report["records"][0]["status"] == "failed"
    assert report["records"][0]["markdown"] is None
    assert report["records"][0]["confidence"] is None


def test_partial_run_of_multi_model_matrix_exits_non_zero(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _corpus(monkeypatch, tmp_path)
    _fake_pipeline(monkeypatch, failing_models=frozenset({"zai-org/GLM-OCR"}))

    exit_code, report = _run_harness(
        tmp_path,
        "--models",
        "datalab-to/chandra-ocr-2,zai-org/GLM-OCR",
    )

    assert exit_code == EXIT_INCOMPLETE
    assert report["status"] == "partial"
    assert report["requested"]["paths"] == [
        "datalab-to/chandra-ocr-2",
        "zai-org/GLM-OCR",
    ]
    assert {record["path"]: record["status"] for record in report["records"]} == {
        "datalab-to/chandra-ocr-2": "scored",
        "zai-org/GLM-OCR": "failed",
    }
    assert [failure["path"] for failure in report["failures"]] == ["zai-org/GLM-OCR"]
    assert report["missing"] == []


def test_allow_partial_is_explicit_and_keeps_the_gap(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _corpus(monkeypatch, tmp_path)
    _fake_pipeline(monkeypatch, failing_models=frozenset({"zai-org/GLM-OCR"}))

    exit_code, report = _run_harness(
        tmp_path,
        "--models",
        "datalab-to/chandra-ocr-2,zai-org/GLM-OCR",
        "--allow-partial",
    )

    assert exit_code == EXIT_OK
    assert report["status"] == "partial"
    assert report["allow_partial"] is True
    assert len(report["failures"]) == 1
    assert report["records"][0]["status"] == "scored"
    assert harness.build_parser().parse_args(["--allow-partial"]).allow_partial is True
    assert harness.build_parser().parse_args([]).allow_partial is False


def test_missing_record_counts_as_incomplete() -> None:
    report = EvaluationReport(
        requested_paths=["datalab-to/chandra-ocr-2", "zai-org/GLM-OCR"],
        requested_fixtures=["ground_truth_sample.json"],
        records=[],
    )
    assert report.missing_combinations() == [
        {"path": "datalab-to/chandra-ocr-2", "fixture": "ground_truth_sample.json"},
        {"path": "zai-org/GLM-OCR", "fixture": "ground_truth_sample.json"},
    ]
    assert not report.is_complete
    assert report.status == "incomplete"
    assert report.exit_code() == EXIT_INCOMPLETE


def test_failure_record_round_trips_to_json() -> None:
    failure = EvaluationFailure.from_exception(
        path="datalab-to/chandra-ocr-2",
        fixture="ground_truth_sample.json",
        stage="pipeline",
        exc=TimeoutError(""),
    )
    record = PathResult.from_failure(failure).to_dict()
    assert record["failure"] == {
        "path": "datalab-to/chandra-ocr-2",
        "fixture": "ground_truth_sample.json",
        "stage": "pipeline",
        "error_type": "TimeoutError",
        "message": "TimeoutError('')",
    }
    assert record["status"] == "failed"


# --- 3. degraded run is a failure -------------------------------------------


def _stub_engine(
    monkeypatch: pytest.MonkeyPatch,
    *,
    document: DocumentResult | None,
    failed: list[int],
) -> None:
    class _Pipeline:
        def __init__(self) -> None:
            self.grounded_backend = None
            self.last_document_result = document
            self.last_failed_pages = failed

    monkeypatch.setattr(
        harness, "build_pipeline", lambda settings, request: _Pipeline()
    )

    async def _run(*_args: Any, **_kwargs: Any) -> dict[int, list[str]]:
        return {}

    monkeypatch.setattr(harness, "run_pipeline", _run)


def _request() -> Any:
    return harness.build_request(
        model="test-model",
        api_base="http://127.0.0.1:1/v1",
        max_image_dim=1024,
        processors=harness.ALL_PROCESSORS,
        dpi=200,
        concurrency=1,
    )


def test_run_with_failed_pages_is_not_scored(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _stub_engine(monkeypatch, document=sample_document(), failed=[0])
    with pytest.raises(harness.HarnessError) as excinfo:
        asyncio.run(
            harness.run_path_document(
                pdf=tmp_path / "in.pdf",
                output_pdf=tmp_path / "out.pdf",
                request=_request(),
                settings=RuntimeSettings(),
            )
        )
    assert "dropped 1 page" in str(excinfo.value)
    assert "[0]" in str(excinfo.value)


def test_run_without_text_is_not_scored(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    empty = DocumentResult(pages=[DocumentPage(page_index=0)])
    _stub_engine(monkeypatch, document=empty, failed=[])
    with pytest.raises(harness.HarnessError) as excinfo:
        asyncio.run(
            harness.run_path_document(
                pdf=tmp_path / "in.pdf",
                output_pdf=tmp_path / "out.pdf",
                request=_request(),
                settings=RuntimeSettings(),
            )
        )
    assert "no recognized text" in str(excinfo.value)


def test_run_without_document_result_is_not_scored(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _stub_engine(monkeypatch, document=None, failed=[])
    with pytest.raises(harness.HarnessError) as excinfo:
        asyncio.run(
            harness.run_path_document(
                pdf=tmp_path / "in.pdf",
                output_pdf=tmp_path / "out.pdf",
                request=_request(),
                settings=RuntimeSettings(),
            )
        )
    assert "no DocumentResult" in str(excinfo.value)


# --- 4. provenance & regression gates ---------------------------------------


def test_complete_run_records_provenance(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _corpus(monkeypatch, tmp_path)
    _fake_pipeline(monkeypatch)

    exit_code, report = _run_harness(
        tmp_path,
        "--models",
        "datalab-to/chandra-ocr-2,deepseek-ai/DeepSeek-OCR-2",
    )
    assert exit_code == EXIT_OK

    assert len(report["records"]) == 2
    for record in report["records"]:
        assert record["status"] == "scored"
        assert Path(record["export_path"]).exists()
        assert Path(record["document_artifact_path"]).exists()
        assert record["confidence"] is not None
        assert record["markdown"] is not None
        assert record["latency_seconds"] == 0.5
        assert record["ground_truth_markdown_source"] == "ground_truth_blocks"

    provenance = report["provenance"]
    assert provenance["harness"]["scored_artifact"] == harness.CANONICAL_EXPORT_SOURCE
    assert provenance["endpoint"]["models"] == {
        "datalab-to/chandra-ocr-2": "datalab-to/chandra-ocr-2",
        "deepseek-ai/DeepSeek-OCR-2": "deepseek-ai/DeepSeek-OCR-2",
    }
    assert provenance["settings"]["document_processors"] == list(harness.ALL_PROCESSORS)
    assert provenance["prompts"]["grounded"]["version"]
    assert provenance["prompts"]["grounded"]["sha256"]
    assert set(provenance["prompts"]["profiles"].keys()) == {
        "datalab-to/chandra-ocr-2",
        "deepseek-ai/DeepSeek-OCR-2",
    }
    assert provenance["hardware"]["python"]
    assert provenance["corpus"]["fixtures"][0]["ground_truth"]["sha256"]
    assert provenance["raw_outputs"]["directory"] == str(tmp_path / "run")
    assert provenance["datasets"]["status"] == "unavailable"


def test_regression_gates_pass_and_fail_with_exit_code_2(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _corpus(monkeypatch, tmp_path)
    _fake_pipeline(monkeypatch)

    # First produce a baseline report.
    base_code, base_report = _run_harness(tmp_path)
    assert base_code == EXIT_OK
    baseline_path = tmp_path / "baseline.json"
    baseline_path.write_text(json.dumps(base_report), encoding="utf-8")

    # Identical run passes baseline gate.
    ok_dir = tmp_path / "run_ok"
    ok_code = harness.main(
        [
            "--fixtures",
            "sample.pdf",
            "--out-dir",
            str(ok_dir),
            "--baseline",
            str(baseline_path),
            "--max-cer-regression",
            "0.01",
            "--min-recall",
            "0.5",
        ]
    )
    assert ok_code == EXIT_OK

    # Impossible absolute floor triggers EXIT_REGRESSION (2).
    fail_dir = tmp_path / "run_fail"
    fail_code = harness.main(
        [
            "--fixtures",
            "sample.pdf",
            "--out-dir",
            str(fail_dir),
            "--min-chrf",
            "99.99",
        ]
    )
    assert fail_code == EXIT_REGRESSION
    fail_report = json.loads((fail_dir / "report.json").read_text(encoding="utf-8"))
    assert fail_report["status"] == "regressed"
    assert fail_report["regression"]["passed"] is False
    assert fail_report["regression"]["violations"][0]["metric"] == "chrf"

    # Baseline CER regression check directly via evaluate_regressions.
    rec = PathResult(
        path=DEFAULT_GROUNDED_MODEL,
        fixture="ground_truth_sample.json",
        status="scored",
        markdown=score_markdown_pair("sample.pdf", "hello world", "completely wrong"),
    )
    summary = evaluate_regressions(
        [rec],
        baseline_report={
            "records": [
                {
                    "path": DEFAULT_GROUNDED_MODEL,
                    "fixture": "ground_truth_sample.json",
                    "status": "scored",
                    "markdown": {"cer": 0.01, "wer": 0.01},
                }
            ]
        },
        thresholds=RegressionThresholds(max_cer_regression=0.05),
    )
    assert summary.passed is False
    assert summary.violations[0].metric == "cer"


def test_competitor_rows_are_marked_illustrative(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _corpus(monkeypatch, tmp_path)
    _fake_pipeline(monkeypatch)
    _exit_code, report = _run_harness(tmp_path)

    comparison = report["provenance"]["competitor_comparison"]
    assert comparison["measured"] is False
    assert comparison["rows"]
    for row in comparison["rows"]:
        assert row["measured"] is False
        assert row["status"] == "illustrative"
        assert "Illustrative" in row["caveat"]


def test_dataset_downloads_are_reported_unavailable() -> None:
    status = harness.DATASET_DOWNLOAD_STATUS
    assert status["status"] == "unavailable"
    assert "stub" in status["reason"]
    assert "OmniDocBench" in status["datasets"]


# --- 5. real CLI: offline replay & unreachable endpoint ---------------------


def test_cli_offline_replay_multi_protocol_matrix(tmp_path: Path) -> None:
    """Real CLI runs 3 distinct grounded protocols completely offline via --replay."""
    out_dir = tmp_path / "replay_run"
    result = subprocess.run(
        [
            sys.executable,
            str(ROOT / "scripts" / "confidence_eval.py"),
            "--replay",
            str(ROOT / "tests" / "fixtures" / "eval_replay"),
            "--models",
            "datalab-to/chandra-ocr-2,deepseek-ai/DeepSeek-OCR-2,zai-org/GLM-OCR",
            "--fixtures",
            "digital.pdf",
            "--min-recall",
            "0.95",
            "--min-chrf",
            "90.0",
            "--out-dir",
            str(out_dir),
        ],
        capture_output=True,
        text=True,
        check=False,
        timeout=120,
    )
    assert result.returncode == EXIT_OK, result.stdout + result.stderr

    report = json.loads((out_dir / "report.json").read_text(encoding="utf-8"))
    assert report["status"] == "complete"
    assert report["provenance"]["harness"]["mode"] == "replay"
    assert len(report["records"]) == 3
    profiles = {r["model"]: r["profile"] for r in report["records"]}
    assert profiles == {
        "datalab-to/chandra-ocr-2": "chandra",
        "deepseek-ai/DeepSeek-OCR-2": "deepseek_ocr",
        "zai-org/GLM-OCR": "glm_ocr",
    }
    for rec in report["records"]:
        assert rec["status"] == "scored"
        assert rec["confidence"]["block_recall"] >= 0.95
        assert rec["markdown"]["chrf"] >= 90.0
    assert report["regression"]["passed"] is True


def test_cli_with_unreachable_endpoint_exits_non_zero(tmp_path: Path) -> None:
    env = dict(os.environ)
    env["ALLOW_SSRF_LOCAL"] = "1"
    env["OMNISCRIBE_LLM_MAX_RETRIES"] = "0"
    out_dir = tmp_path / "run"
    result = subprocess.run(
        [
            sys.executable,
            str(ROOT / "scripts" / "confidence_eval.py"),
            "--grounded-model",
            DEFAULT_GROUNDED_MODEL,
            "--fixtures",
            "digital.pdf",
            "--api-base",
            "http://127.0.0.1:1/v1",
            "--out-dir",
            str(out_dir),
        ],
        capture_output=True,
        text=True,
        check=False,
        env=env,
        timeout=600,
    )
    assert result.returncode == EXIT_INCOMPLETE, result.stdout + result.stderr

    report = json.loads((out_dir / "report.json").read_text(encoding="utf-8"))
    assert report["status"] == "partial"
    assert report["requested"]["paths"] == [DEFAULT_GROUNDED_MODEL]
    assert report["failures"]
    failure = report["failures"][0]
    assert failure["path"] == DEFAULT_GROUNDED_MODEL
    assert failure["fixture"] == "ground_truth_digital.json"
    assert failure["stage"] in {"pipeline", "scoring"}
    assert failure["message"]
    assert report["provenance"]["corpus"]["corpus_id"]


def test_cli_help_documents_the_exit_status_rule() -> None:
    result = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "confidence_eval.py"), "--help"],
        capture_output=True,
        text=True,
        check=False,
        timeout=300,
    )
    assert result.returncode == 0
    assert "--allow-partial" in result.stdout
    assert "--models" in result.stdout
    assert "--replay" in result.stdout
    assert "--baseline" in result.stdout
    assert "Exit 0 even when a requested path/fixture failed" in result.stdout
    assert "--json-out" in result.stdout
