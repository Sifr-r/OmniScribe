"""Regression coverage for permanent provider-balance failures in grounded OCR."""

from __future__ import annotations

from typing import Any

import pytest

from omniscribe.core.grounded.prompted import PromptedGroundedOCR
from omniscribe.core.ocr.exceptions import LLMBalanceError
from omniscribe.core.workflows.grounded import GroundedEngine


async def test_grounded_ocr_propagates_balance_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    backend = PromptedGroundedOCR(
        api_base="http://localhost:1234/v1",
        model="datalab-to/chandra-ocr-2",
    )

    async def _fail_balance(*args: Any, **kwargs: Any) -> str:
        raise LLMBalanceError("Provider returned HTTP status 402")

    monkeypatch.setattr(backend, "_call_with_retry", _fail_balance)

    with pytest.raises(LLMBalanceError, match="402"):
        await backend._ocr_single_page(0, "AAAA", 100, 100)


async def test_grounded_engine_propagates_balance_error() -> None:
    class _BalanceFailingBackend:
        async def ocr_document(self, *args: Any, **kwargs: Any) -> Any:
            raise LLMBalanceError("Insufficient credits (HTTP 402)")

    engine = GroundedEngine(
        grounded_backend=_BalanceFailingBackend(),
        output_writer=lambda *args: None,
    )
    with pytest.raises(LLMBalanceError, match="402"):
        await engine.execute("in.pdf", "out.pdf")
