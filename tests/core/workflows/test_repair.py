"""Unit tests for QualityRepairLoop and GroundedEngine concurrent repair."""

from __future__ import annotations

import asyncio
from typing import Any
from unittest.mock import AsyncMock

import pytest

from omniscribe.core.callbacks import BlockCallbackSet
from omniscribe.core.grounded.models import GroundedBlock, GroundedResponse
from omniscribe.core.ocr.exceptions import LLMBalanceError
from omniscribe.core.ocr.resilience import CircuitOpenError
from omniscribe.core.workflows.base import OCRCancelled
from omniscribe.core.workflows.grounded import GroundedEngine, _unwrap_repair_failure
from omniscribe.core.workflows.repair import (
    PageRepairSummary,
    QualityRepairLoop,
    RepairOptions,
    emit_job_repair_summary,
)

_GUARD_TIMEOUT = 30.0


async def _drain_ready_tasks() -> None:
    for _ in range(5):
        await asyncio.sleep(0)


class TestQualityRepairLoop:
    async def test_disabled_loop_returns_early(self) -> None:
        loop = QualityRepairLoop(options=RepairOptions(enabled=False, target=0.9))
        page_blocks = [((0.0, 0.0, 1.0, 1.0), "Low conf text")]
        re_ocr = AsyncMock()

        summary = await loop.repair_page(
            page_idx=0,
            page_blocks=page_blocks,
            re_ocr=re_ocr,
        )

        assert isinstance(summary, PageRepairSummary)
        assert summary.repaired_count == 0
        re_ocr.assert_not_called()

    async def test_high_confidence_blocks_skip_re_ocr(self) -> None:
        loop = QualityRepairLoop(
            options=RepairOptions(enabled=True, target=0.8),
            confidence_estimator=lambda text: 0.95,
        )
        page_blocks = [((0.0, 0.0, 1.0, 1.0), "High confidence clean text")]
        re_ocr = AsyncMock()

        summary = await loop.repair_page(
            page_idx=0,
            page_blocks=page_blocks,
            re_ocr=re_ocr,
        )

        assert summary.block_count == 1
        assert summary.repaired_count == 0
        assert summary.below_target_count == 0
        re_ocr.assert_not_called()

    async def test_low_confidence_repaired_successfully(self) -> None:
        def fake_estimator(text: str) -> float:
            if "Clean" in text:
                return 0.95
            return 0.4

        loop = QualityRepairLoop(
            options=RepairOptions(enabled=True, target=0.85, max_retries=2),
            confidence_estimator=fake_estimator,
        )
        page_blocks = [((0.0, 0.0, 1.0, 1.0), "Mangled OCR text")]
        re_ocr = AsyncMock(return_value="Clean and repaired text")
        on_retry = AsyncMock()
        on_revised = AsyncMock()

        summary = await loop.repair_page(
            page_idx=0,
            page_blocks=page_blocks,
            re_ocr=re_ocr,
            on_block_retry=on_retry,
            on_block_revised=on_revised,
        )

        assert summary.repaired_count == 1
        assert summary.below_target_count == 0
        assert page_blocks[0][1] == "Clean and repaired text"
        on_retry.assert_called_once()
        on_revised.assert_called_once()

    async def test_stall_guard_stops_retry_on_non_improving_result(self) -> None:
        loop = QualityRepairLoop(
            options=RepairOptions(enabled=True, target=0.9, max_retries=3),
            confidence_estimator=lambda text: 0.5,
        )
        page_blocks = [((0.0, 0.0, 1.0, 1.0), "Initial text")]
        re_ocr = AsyncMock(return_value="Still same quality text")

        summary = await loop.repair_page(
            page_idx=0,
            page_blocks=page_blocks,
            re_ocr=re_ocr,
        )

        assert summary.repaired_count == 0
        assert summary.below_target_count == 1
        assert re_ocr.call_count == 1

    async def test_circuit_open_error_propagates(self) -> None:
        loop = QualityRepairLoop(
            options=RepairOptions(enabled=True, target=0.9),
            confidence_estimator=lambda text: 0.3,
        )
        page_blocks = [((0.0, 0.0, 1.0, 1.0), "Text needing repair")]
        re_ocr = AsyncMock(
            side_effect=CircuitOpenError("Circuit open for endpoint", retry_after=30.0)  # type: ignore[arg-type]
        )

        with pytest.raises(CircuitOpenError):
            await loop.repair_page(
                page_idx=0,
                page_blocks=page_blocks,
                re_ocr=re_ocr,
            )

    async def test_estimator_none_coerced_to_zero(self) -> None:
        loop = QualityRepairLoop(
            options=RepairOptions(enabled=True, target=0.8),
            confidence_estimator=lambda text: None,
        )
        page_blocks = [((0.0, 0.0, 1.0, 1.0), "Unknown score text")]
        re_ocr = AsyncMock(return_value="Still unknown")

        summary = await loop.repair_page(
            page_idx=0,
            page_blocks=page_blocks,
            re_ocr=re_ocr,
        )

        assert summary.block_count == 1
        assert summary.below_target_count == 1

    async def test_repair_passes_previous_text_and_attempt(self) -> None:
        conf_by_text = {"Mangled OCR text": 0.4, "Better but imperfect text": 0.5}

        def fake_estimator(text: str) -> float:
            return conf_by_text.get(text, 0.95)

        loop = QualityRepairLoop(
            options=RepairOptions(enabled=True, target=0.9, max_retries=2),
            confidence_estimator=fake_estimator,
        )
        page_blocks = [((0.0, 0.0, 1.0, 1.0), "Mangled OCR text")]
        re_ocr = AsyncMock(
            side_effect=["Better but imperfect text", "Perfectly clean final text"]
        )

        await loop.repair_page(page_idx=0, page_blocks=page_blocks, re_ocr=re_ocr)

        assert re_ocr.call_count == 2
        first, second = re_ocr.call_args_list
        assert first.args == (0, (0.0, 0.0, 1.0, 1.0))
        assert first.kwargs["previous_text"] == "Mangled OCR text"
        assert first.kwargs["attempt"] == 1
        assert second.kwargs["previous_text"] == "Better but imperfect text"
        assert second.kwargs["attempt"] == 2


class TestTextLayerAgreementRepair:
    def test_token_agreement_flags_foreign_text(self) -> None:
        from omniscribe.core.recall.text_layer import token_agreement

        assert (
            token_agreement(
                "The committee unanimously approved the budget",
                "Der Haushalt wurde einstimmig genehmigt",
            )
            < 0.2
        )

    def test_token_agreement_passes_real_text(self) -> None:
        from omniscribe.core.recall.text_layer import token_agreement

        layer = "The committee unanimously approved the budget after long debate."
        assert token_agreement(layer, layer) > 0.8

    def test_token_agreement_no_evidence_is_neutral(self) -> None:
        from omniscribe.core.recall.text_layer import token_agreement

        assert token_agreement("", "layer text") == 1.0
        assert token_agreement("ocr text", "") == 1.0

    async def test_repair_page_flags_and_accepts_layer_matching_fix(self) -> None:
        loop = QualityRepairLoop(
            options=RepairOptions(enabled=True, target=0.9, max_retries=1)
        )
        page_blocks = [
            (
                (0.0, 0.0, 1.0, 1.0),
                "The committee unanimously approved the budget",
            )
        ]
        re_ocr = AsyncMock(return_value="Der Haushalt wurde einstimmig genehmigt")

        summary = await loop.repair_page(
            page_idx=0,
            page_blocks=page_blocks,
            re_ocr=re_ocr,
            layer_text="Der Haushalt wurde einstimmig genehmigt",
        )

        re_ocr.assert_called_once()
        assert page_blocks[0][1] == "Der Haushalt wurde einstimmig genehmigt"
        assert summary.repaired_count == 1

    async def test_repair_page_skips_when_layer_agrees(self) -> None:
        loop = QualityRepairLoop(
            options=RepairOptions(enabled=True, target=0.9, max_retries=1)
        )
        text = "The committee unanimously approved the budget"
        page_blocks = [((0.0, 0.0, 1.0, 1.0), text)]
        re_ocr = AsyncMock()

        await loop.repair_page(
            page_idx=0,
            page_blocks=page_blocks,
            re_ocr=re_ocr,
            layer_text=text,
        )

        re_ocr.assert_not_called()


class TestJobRepairSummary:
    async def test_emit_job_repair_summary_aggregates_properly(self) -> None:
        on_summary = AsyncMock()
        callbacks = BlockCallbackSet(on_quality_summary=on_summary)

        summaries = [
            PageRepairSummary(
                page_idx=0,
                target=0.85,
                block_count=2,
                avg_confidence=0.8,
                repaired_count=1,
                below_target_count=0,
            ),
            PageRepairSummary(
                page_idx=1,
                target=0.85,
                block_count=4,
                avg_confidence=0.9,
                repaired_count=2,
                below_target_count=1,
            ),
        ]

        await emit_job_repair_summary(callbacks, summaries)

        on_summary.assert_called_once()
        args = on_summary.call_args[0]
        assert args[0] == "job"
        assert args[1] is None
        assert args[2] == 0.85
        assert pytest.approx(args[3], 0.001) == 0.8666
        assert args[4] == 3
        assert args[5] == 1


class TestGroundedRepairConcurrency:
    """GroundedEngine._repair_blocks fans out across pages with bounded concurrency."""

    async def test_pages_overlap_when_concurrency_above_one_on_remote_api(self) -> None:
        bound = 3
        inflight = 0
        peak = 0
        saturated = asyncio.Event()
        release = asyncio.Event()

        class _LatchedBackend:
            api_base = "https://api.example.com/v1"

            async def ocr_document(self, *args: Any, **kwargs: Any) -> GroundedResponse:
                return GroundedResponse(blocks=[])

            async def ocr_crop(
                self, pdf_path: str, page_idx: int, bbox: Any, **kwargs: Any
            ) -> str:
                nonlocal inflight, peak
                inflight += 1
                peak = max(peak, inflight)
                if inflight >= bound:
                    saturated.set()
                try:
                    await release.wait()
                finally:
                    inflight -= 1
                return "Repaired clean sentence text"

        engine = GroundedEngine(
            grounded_backend=_LatchedBackend(),
            output_writer=lambda *args: None,
        )
        response = GroundedResponse(
            blocks=[
                GroundedBlock(page_index=p, bbox=[0.1, 0.1, 0.9, 0.2], text="ab")
                for p in range(6)
            ],
            page_sizes=[(1000, 1000) for _ in range(6)],
        )

        task = asyncio.create_task(
            engine._repair_blocks(
                input_path="in.pdf",
                response=response,
                repair_options=RepairOptions(enabled=True, target=0.9, max_retries=1),
                concurrency=bound,
                progress=None,
            )
        )
        await asyncio.wait_for(saturated.wait(), timeout=_GUARD_TIMEOUT)
        await _drain_ready_tasks()
        held = peak
        release.set()
        summaries = await asyncio.wait_for(task, timeout=_GUARD_TIMEOUT)

        assert held == bound
        assert [s.page_idx for s in summaries] == list(range(6))

    async def test_local_api_base_clamps_repair_concurrency_to_one(self) -> None:
        inflight = 0
        peak = 0
        entered = asyncio.Event()
        release = asyncio.Event()

        class _LocalBackend:
            api_base = "http://localhost:1234/v1"

            async def ocr_document(self, *args: Any, **kwargs: Any) -> GroundedResponse:
                return GroundedResponse(blocks=[])

            async def ocr_crop(
                self, pdf_path: str, page_idx: int, bbox: Any, **kwargs: Any
            ) -> str:
                nonlocal inflight, peak
                inflight += 1
                peak = max(peak, inflight)
                entered.set()
                try:
                    await release.wait()
                finally:
                    inflight -= 1
                return "Repaired clean sentence text"

        engine = GroundedEngine(
            grounded_backend=_LocalBackend(),
            output_writer=lambda *args: None,
        )
        response = GroundedResponse(
            blocks=[
                GroundedBlock(page_index=p, bbox=[0.1, 0.1, 0.9, 0.2], text="ab")
                for p in range(4)
            ],
            page_sizes=[(1000, 1000) for _ in range(4)],
        )

        task = asyncio.create_task(
            engine._repair_blocks(
                input_path="in.pdf",
                response=response,
                repair_options=RepairOptions(enabled=True, target=0.9, max_retries=1),
                concurrency=4,
                progress=None,
            )
        )
        await asyncio.wait_for(entered.wait(), timeout=_GUARD_TIMEOUT)
        await _drain_ready_tasks()
        held = peak
        release.set()
        summaries = await asyncio.wait_for(task, timeout=_GUARD_TIMEOUT)

        assert held == 1
        assert [s.page_idx for s in summaries] == [0, 1, 2, 3]

    async def test_summaries_keep_page_order_when_pages_finish_out_of_order(
        self,
    ) -> None:
        others_finished = asyncio.Event()
        completed: list[int] = []

        class _OutOfOrderBackend:
            api_base = "https://api.example.com/v1"

            async def ocr_document(self, *args: Any, **kwargs: Any) -> GroundedResponse:
                return GroundedResponse(blocks=[])

            async def ocr_crop(
                self, pdf_path: str, page_idx: int, bbox: Any, **kwargs: Any
            ) -> str:
                if page_idx == 1:
                    await others_finished.wait()
                completed.append(page_idx)
                if page_idx != 1 and len(completed) == 3:
                    others_finished.set()
                return "Repaired clean sentence text"

        engine = GroundedEngine(
            grounded_backend=_OutOfOrderBackend(),
            output_writer=lambda *args: None,
        )
        response = GroundedResponse(
            blocks=[
                GroundedBlock(page_index=p, bbox=[0.1, 0.1, 0.9, 0.2], text="ab")
                for p in range(4)
            ],
            page_sizes=[(1000, 1000) for _ in range(4)],
        )

        summaries = await engine._repair_blocks(
            input_path="in.pdf",
            response=response,
            repair_options=RepairOptions(enabled=True, target=0.9, max_retries=1),
            concurrency=4,
            progress=None,
        )
        assert completed[-1] == 1
        assert [s.page_idx for s in summaries] == [0, 1, 2, 3]


class TestRepairFailureSurface:
    def test_unwrap_prefers_control_flow_precedence(self) -> None:
        g1 = BaseExceptionGroup(
            "repair", [ValueError("boom"), OCRCancelled("cancelled")]
        )
        assert isinstance(_unwrap_repair_failure(g1), OCRCancelled)

        g2 = BaseExceptionGroup(
            "repair",
            [
                ValueError("boom"),
                LLMBalanceError("402"),
                CircuitOpenError("open", retry_after=10.0),  # type: ignore[arg-type]
            ],
        )
        assert isinstance(_unwrap_repair_failure(g2), CircuitOpenError)

        g3 = BaseExceptionGroup("repair", [ValueError("boom"), LLMBalanceError("402")])
        assert isinstance(_unwrap_repair_failure(g3), LLMBalanceError)

    def test_unwrap_returns_other_leaf_bare(self) -> None:
        group = BaseExceptionGroup("repair", [ValueError("boom")])
        picked = _unwrap_repair_failure(group)
        assert isinstance(picked, ValueError)
        assert not isinstance(picked, BaseExceptionGroup)


class TestConfidenceEstimationScripts:
    def test_nospace_cjk_and_thai_scripts_score_well_formed(self) -> None:
        from omniscribe.core.workflows.utils import (
            WELL_FORMED_CONFIDENCE,
            _estimate_confidence,
        )

        assert _estimate_confidence("日本語のテスト文章です") == WELL_FORMED_CONFIDENCE
        assert (
            _estimate_confidence("这是一段完整的中文测试文本") == WELL_FORMED_CONFIDENCE
        )
        assert (
            _estimate_confidence("นี่คือข้อความภาษาไทยสำหรับการทดสอบ")
            == WELL_FORMED_CONFIDENCE
        )
        # Existing short Latin behavior remains unchanged
        assert _estimate_confidence("Hello") == 0.7
        assert _estimate_confidence("Hello world today") == WELL_FORMED_CONFIDENCE
        assert _estimate_confidence("$1,234.56") == WELL_FORMED_CONFIDENCE
