# -*- coding: utf-8 -*-
"""Bootstrap Pipeline tool: dynamic trace + TESTS-рёбра одной командой.

Единая точка запуска Step 3 из MCP: ``bootstrap_pipeline(project_root, ...)``.

Дизайн (Тумблер: core-интерфейс, provider-детали):
- Вся логика в src/core/bootstrap_pipeline.run_bootstrap_pipeline() —
  sync, детерминированный, JSON-сериализуемый BootstrapPipelineStats.
- Тул только: (1) проверяет, что project_root — активный проект (иначе отказ;
  src/core/project_scope.py), (2) делегирует в asyncio.to_thread
  (pytest-субпроцесс НЕ блокирует event loop JSON-RPC), (3) возвращает
  as_dict()-отчёт.

Не назначает timeout_ms на error_boundary: лимит реального прогона задаётся
trace_timeout (default 120s из MSCODEBASE_BOOTSTRAP_TRACE_TIMEOUT) — это
in-product предел, не транспортный.
"""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path
from typing import Any, Dict, List, Optional

from src.core.error_handler import ToolError, error_boundary
from src.mcp.tools.base import MCPTool

logger = logging.getLogger("mscodebase_server.bootstrap_tool")


class BootstrapPipelineTool(MCPTool):
    """bootstrap_pipeline — шаг 3: сущности + dynamic trace + TESTS-рёбра в граф."""

    tool_name = "bootstrap_pipeline"

    def __init__(self, services):
        super().__init__(services, tool_name=self.tool_name)

    @error_boundary("bootstrap_pipeline")
    async def execute(
        self,
        project_root: str = "",
        src_dir: str = "",
        graph_path: str = "",
        extra_pytest_args: Optional[List[str]] = None,
        trace_timeout: Optional[float] = None,
        # Explicit optional: `**kwargs` became a REQUIRED field in the MCP
        # schema, so a plain bootstrap_pipeline(project_root=...) failed
        # validation before running (express probe, 2026-12-05). Accepted for
        # schema compatibility only; intentionally not forwarded (review 2026-12-05).
        kwargs: Optional[Dict[str, Any]] = None,
    ) -> str:
        # error_boundary renders the dict report to text; the annotation must
        # say str or the MCP SDK rejects the result ("executeOutput | result |
        # Input should be a valid dictionary", express probe 2026-12-05).
        # W3 (red-team 2026-12-03): bootstrap пишет graph_path и запускает pytest
        # с `cwd=project_root`/`-p` плагинами. Граница — только активный проект,
        # а src/graph обязаны лежать внутри него.
        from src.core.project_scope import require_active_project

        _active = None
        try:
            _active = Path(self.resolve_indexer().project_path).resolve()
        except Exception:  # noqa: BLE001 — нет индексера: решаем по env/активному
            _active = None
        target, scope_error = require_active_project(
            project_root, active_root=_active
        )
        if scope_error is not None:
            raise ToolError(status="error", message=scope_error)
        root = target

        src = Path(src_dir).resolve() if src_dir else None
        if src is not None and not src.is_relative_to(root):
            raise ToolError(
                status="error", message=f"bootstrap_pipeline: src_dir вне проекта: {src}"
            )
        graph = Path(graph_path).resolve() if graph_path else None
        if graph is not None:
            if not graph.is_relative_to(root):
                raise ToolError(
                    status="error",
                    message=f"bootstrap_pipeline: graph_path вне проекта: {graph}",
                )
            # Ревью 2026-12-03: graph_path поверх исходника перезаписывал файл
            # проекта. Red-team: проверяем суффикс ВСЕГДА, иначе ещё не
            # существующий `graph.py` создался бы как sqlite-база с именем .py.
            if graph.suffix.lower() not in {".db", ".sqlite", ".sqlite3"}:
                raise ToolError(
                    status="error",
                    message=(
                        "bootstrap_pipeline: graph_path должен указывать на файл "
                        f"БД (.db/.sqlite), а не на {graph.name}"
                    ),
                )

        from src.core.bootstrap_pipeline import run_bootstrap_pipeline

        # Bound the whole pipeline, not only pytest: detect_entities and graph
        # building also run on the project and could exceed the client timeout.
        budget = float(trace_timeout or 120.0) + 60.0
        try:
            result = await asyncio.wait_for(
                asyncio.to_thread(
                    run_bootstrap_pipeline,
                    root,
                    src_dir=src,
                    graph_path=graph,
                    extra_pytest_args=extra_pytest_args,
                    trace_timeout=trace_timeout,
                ),
                timeout=budget,
            )
        except asyncio.TimeoutError as exc:
            raise ToolError(
                status="timeout",
                message=(
                    f"bootstrap_pipeline exceeded {budget:.0f}s; the client gets "
                    "a terminal timeout instead of hanging."
                ),
            ) from exc

        report = result.as_dict()
        report["summary"] = (
            f"src={report.get('src_root')}, "
            f"entities={report['entities'].get('entities_found')}, "
            f"tests={report['trace'].get('tests_total')} "
            f"({report['trace'].get('linked_pct')}% linked), "
            f"TESTS-edges={report['graph'].get('edges_added')}"
        )
        return report


__all__ = ["BootstrapPipelineTool"]
