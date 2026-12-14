"""Tests for cooperative OCR cancellation in the grounded engine and API layer.

The cancel handshake is a callback consulted between page boundaries. When it
returns ``True`` the engine raises :class:`OCRCancelled`, which propagates up
through the API layer as ``503 Service Unavailable`` with ``cancelled: true``.
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from omniscribe.core.grounded.models import GroundedBlock, GroundedResponse
from omniscribe.core.grounded.prompted import PromptedGroundedOCR
from omniscribe.core.workflows.base import OCRCancelled
from omniscribe.core.workflows.grounded import GroundedEngine


class TestOCRCancelledContract:
    def test_subclass_of_base_exception_not_exception(self) -> None:
        assert issubclass(OCRCancelled, BaseException)
        assert not issubclass(OCRCancelled, Exception)

    def test_distinct_from_circuit_open_error(self) -> None:
        from omniscribe.core.ocr.resilience import CircuitOpenError

        assert not issubclass(OCRCancelled, CircuitOpenError)
        assert not issubclass(CircuitOpenError, OCRCancelled)

    def test_message_is_carried(self) -> None:
        exc = OCRCancelled("after page 4")
        assert "after page 4" in str(exc)
        assert str(exc) == "after page 4"


class TestGroundedCancel:
    async def test_pre_execution_cancel_aborts_before_calling_backend(self) -> None:
        called = False

        class _SpyBackend:
            async def ocr_document(self, *args: Any, **kwargs: Any) -> GroundedResponse:
                nonlocal called
                called = True
                return GroundedResponse(blocks=[], page_sizes=[(100, 100)])

        engine = GroundedEngine(
            grounded_backend=_SpyBackend(),
            output_writer=lambda *args: None,
        )
        with pytest.raises(OCRCancelled):
            await engine.execute("in.pdf", "out.pdf", cancel_check=lambda: True)
        assert called is False
        assert engine.last_failed_pages == []

    async def test_prompted_backend_cancels_mid_document(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        backend = PromptedGroundedOCR(
            api_base="http://localhost:1234/v1",
            model="datalab-to/chandra-ocr-2",
            concurrency=1,
            enable_adaptive_recovery=False,
        )

        async def _fake_images(path: str) -> list[tuple[str, int, int]]:
            return [("AAAA", 100, 100) for _ in range(6)]

        calls = 0

        async def _fake_call(
            image_b64: str, *args: Any, page_idx: int | None = None, **kwargs: Any
        ) -> str:
            nonlocal calls
            calls += 1
            await asyncio.sleep(0)
            return '<div data-bbox="10 10 90 30" data-label="Text">ok</div>'

        monkeypatch.setattr(backend, "_get_page_images", _fake_images)
        monkeypatch.setattr(backend, "_call_with_retry", _fake_call)

        checks = 0

        def _cancel_after_two() -> bool:
            nonlocal checks
            checks += 1
            return checks > 2

        with pytest.raises(OCRCancelled):
            await backend.ocr_document("in.pdf", cancel_check=_cancel_after_two)

        assert 1 <= calls <= 3

    async def test_ocrcancelled_propagates_out_of_grounded_engine(self) -> None:
        class _CancellingBackend:
            async def ocr_document(self, *args: Any, **kwargs: Any) -> GroundedResponse:
                raise OCRCancelled("cancelled mid-page")

        engine = GroundedEngine(
            grounded_backend=_CancellingBackend(),
            output_writer=lambda *args: None,
        )
        with pytest.raises(OCRCancelled, match="cancelled mid-page"):
            await engine.execute("in.pdf", "out.pdf")
        assert engine.last_failed_pages == []

    async def test_no_cancel_when_callback_returns_false(self) -> None:
        class _OkBackend:
            async def ocr_document(self, *args: Any, **kwargs: Any) -> GroundedResponse:
                return GroundedResponse(
                    blocks=[
                        GroundedBlock(
                            page_index=0, bbox=[0.1, 0.1, 0.9, 0.2], text="Hello"
                        )
                    ],
                    page_sizes=[(100, 100)],
                )

        written: dict[int, Any] = {}
        engine = GroundedEngine(
            grounded_backend=_OkBackend(),
            output_writer=lambda inp, out, pages, dpi: written.update(pages),
        )
        result = await engine.execute("in.pdf", "out.pdf", cancel_check=lambda: False)
        assert result == {0: ["Hello"]}
        assert 0 in written


class TestProcessRouteCancel:
    """The API route catches :class:`OCRCancelled` and returns 503 with cancelled: true."""

    @pytest.fixture
    def tiny_pdf(self) -> bytes:
        return (
            b"%PDF-1.4\n"
            b"1 0 obj<</Type/Catalog/Pages 2 0 R>>endobj\n"
            b"2 0 obj<</Type/Pages/Kids[]/Count 0>>endobj\n"
            b"trailer<</Root 1 0 R>>\n"
            b"%%EOF\n"
        )

    async def test_route_returns_503_when_engine_raises_ocrcancelled(
        self, tiny_pdf: bytes, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import httpx
        from fastapi import FastAPI

        import omniscribe.plugins.ocr.service as ocr_service_mod
        from omniscribe.harness.context import Context
        from omniscribe.plugins import artifacts as art
        from omniscribe.plugins import jobs, progress, runtime
        from omniscribe.plugins import state_backend as sb
        from omniscribe.plugins.ocr.plugin import OCRPlugin

        async def cancel_run(*args: Any, **kwargs: Any) -> dict[int, list[str]]:
            raise OCRCancelled("cancelled from test")

        monkeypatch.setattr(ocr_service_mod, "run_pipeline", cancel_run)

        ctx = Context()
        await ctx.plugin(runtime.RuntimePlugin(), config={})
        await ctx.plugin(sb.StateBackendPlugin(), config={"backend": "memory"})
        await ctx.plugin(art.ArtifactsPlugin(), config={})
        await ctx.plugin(jobs.JobsPlugin(), config={})
        await ctx.plugin(progress.ProgressPlugin(), config={})
        await ctx.plugin(OCRPlugin(), config={})

        app = FastAPI()
        for router in ctx.routes():
            app.include_router(router)

        try:
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://test"
            ) as client:
                response = await client.post(
                    "/api/process",
                    files={"file": ("doc.pdf", tiny_pdf, "application/pdf")},
                )

            assert response.status_code == 503
            body = response.json()
            assert body.get("cancelled") is True
            assert "error" in body
            assert "cancelled from test" in body.get("detail", "")
        finally:
            await ctx.dispose()
