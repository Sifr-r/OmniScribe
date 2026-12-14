"""Decoupling tests for the BlockCallback extraction (review M2).

Two angles of coverage:
  1. Static AST scan — core/* modules must not import from ``omniscribe.api``.
  2. Behavioral — a ``GroundedEngine`` built with a recording callback set
     emits per-block and per-page events for the right blocks, and stays silent
     when callbacks are omitted.
"""

from __future__ import annotations

import ast
from pathlib import Path
from typing import Any

import pytest

from omniscribe.core.callbacks import BlockCallbackSet
from omniscribe.core.grounded.models import GroundedBlock, GroundedResponse
from omniscribe.core.workflows.grounded import GroundedEngine

_CORE_FILES_TO_CHECK = [
    Path("src/omniscribe/core/workflows/grounded.py"),
    Path("src/omniscribe/core/workflows/base.py"),
    Path("src/omniscribe/core/workflows/repair.py"),
    Path("src/omniscribe/core/ocr/client.py"),
    Path("src/omniscribe/core/ocr/exceptions.py"),
    Path("src/omniscribe/core/ocr/filters.py"),
    Path("src/omniscribe/core/ocr/processor.py"),
    Path("src/omniscribe/core/ocr/prompts.py"),
    Path("src/omniscribe/core/grounded/models.py"),
    Path("src/omniscribe/core/grounded/parsers.py"),
    Path("src/omniscribe/core/grounded/profiles.py"),
    Path("src/omniscribe/core/grounded/prompted.py"),
    Path("src/omniscribe/core/grounded/rasterize.py"),
    Path("src/omniscribe/core/grounded/recovery.py"),
    Path("src/omniscribe/core/pdf/rasterizer.py"),
    Path("src/omniscribe/core/pdf/embedder.py"),
    Path("src/omniscribe/core/pdf/handler.py"),
    Path("src/omniscribe/core/processors/base.py"),
    Path("src/omniscribe/core/processors/reading_order.py"),
    Path("src/omniscribe/core/processors/quality.py"),
    Path("src/omniscribe/core/processors/structure.py"),
    Path("src/omniscribe/core/processors/section.py"),
    Path("src/omniscribe/core/processors/layout.py"),
    Path("src/omniscribe/core/processors/table.py"),
    Path("src/omniscribe/core/block_tree.py"),
    Path("src/omniscribe/core/document.py"),
    Path("src/omniscribe/core/translate/tree.py"),
]


@pytest.mark.parametrize(
    "path",
    _CORE_FILES_TO_CHECK,
    ids=lambda p: str(p.relative_to("src/omniscribe/core")),
)
def test_core_file_does_not_import_from_api(path: Path) -> None:
    """core/* must not import from api/* — dependency direction is one-way."""
    src = path.read_text(encoding="utf-8")
    tree = ast.parse(src)
    offenders: list[str] = []
    for node in ast.walk(tree):
        module: str | None
        if isinstance(node, ast.ImportFrom):
            module = node.module
        elif isinstance(node, ast.Import):
            module = node.names[0].name if node.names else None
        else:
            continue
        if module and "omniscribe.api" in module:
            offenders.append(f"line {node.lineno}: {module}")
    assert not offenders, (
        f"{path} imports from omniscribe.api — core must not depend on api:\n"
        + "\n".join(offenders)
    )


class _RecordingCallbacks:
    def __init__(self) -> None:
        self.blocks: list[tuple[int, int, list[float], str, str, float | None]] = []
        self.pages: list[int] = []

    async def on_block(
        self,
        page_idx: int,
        block_idx: int,
        bbox: list[float],
        text: str,
        kind: str,
        confidence: float | None,
    ) -> None:
        self.blocks.append((page_idx, block_idx, bbox, text, kind, confidence))

    async def on_page_complete(self, page_idx: int) -> None:
        self.pages.append(page_idx)

    def as_callback_set(self) -> BlockCallbackSet:
        return BlockCallbackSet(
            on_block=self.on_block,
            on_page_complete=self.on_page_complete,
        )


class _TwoBlockGroundedBackend:
    async def ocr_document(
        self, pdf_path: str, *args: Any, on_page_complete: Any = None, **kwargs: Any
    ) -> GroundedResponse:
        _ = (pdf_path, args, kwargs)
        blocks = [
            GroundedBlock(page_index=0, bbox=[0.0, 0.0, 1.0, 0.1], text="line one"),
            GroundedBlock(page_index=0, bbox=[0.0, 0.2, 1.0, 0.3], text="line two"),
        ]
        if on_page_complete is not None:
            await on_page_complete(0, blocks)
        return GroundedResponse(blocks=blocks, page_sizes=[(1000, 1000)])


async def test_grounded_engine_invokes_per_block_callback(tmp_path: Path) -> None:
    """GroundedEngine emits on_block once per block and on_page_complete once per page."""
    rec = _RecordingCallbacks()
    engine = GroundedEngine(
        grounded_backend=_TwoBlockGroundedBackend(),
        output_writer=lambda *args, **kwargs: None,
        block_callbacks=rec.as_callback_set(),
    )

    await engine.execute(
        input_path="ignored.pdf",
        output_path=str(tmp_path / "out.pdf"),
        dpi=200,
    )

    assert len(rec.blocks) == 2
    assert [b[1] for b in rec.blocks] == [0, 1]
    assert {b[3] for b in rec.blocks} == {"line one", "line two"}
    assert rec.pages == [0]


async def test_grounded_engine_skips_callbacks_when_not_provided(
    tmp_path: Path,
) -> None:
    """Default block_callbacks=None runs cleanly with zero callback traffic."""
    engine = GroundedEngine(
        grounded_backend=_TwoBlockGroundedBackend(),
        output_writer=lambda *args, **kwargs: None,
    )
    await engine.execute(
        input_path="ignored.pdf",
        output_path=str(tmp_path / "out.pdf"),
        dpi=200,
    )
