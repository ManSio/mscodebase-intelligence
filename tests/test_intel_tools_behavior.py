"""Поведенческие тесты для src/core/intelligence/tools_reg.py.

Проверяются реальные ветки инструментов Intelligence Layer, а не покрытие
ради процента:

- intel_trigger_reindex: incremental / full (активный job, очистка, ошибка
  очистки), отказ без PID-lock;
- intel_reset_index: отказ при активном job, без db_manager / без _db_lock /
  при чужом lock-е;
- intel_get_job_status: отсутствующий job;
- intel_get_runtime_status: форматирование ответа слоя.

Тесты не поднимают сеть, реальный git или sqlite: mcp_app, intel_layer и
job_manager заменены mock-объектами. Файл импортируется без побочных эффектов.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from src.core.intelligence import jobs as jobs_module
from src.core.intelligence import tools_reg


class FakeMcpApp:
    """Минимальная замена FastMCP: @tool(name) складывает функции в dict."""

    def __init__(self) -> None:
        self.tools: dict[str, object] = {}

    def tool(self, name: str):
        def decorator(func):
            self.tools[name] = func
            return func

        return decorator


@pytest.fixture
def env(tmp_path: Path, monkeypatch) -> SimpleNamespace:
    """Регистрирует инструменты на фейковом mcp_app и фейковом intel_layer.

    - asyncio.sleep(2) внутри инструментов — no-op (не ждём реальные секунды);
    - job_manager.get_job — по умолчанию «задачи нет» (без общего состояния);
    - lock БД считается удерживаемым этим процессом.
    """
    monkeypatch.setattr(tools_reg.asyncio, "sleep", AsyncMock())
    get_job = MagicMock(return_value=None)
    monkeypatch.setattr(jobs_module.job_manager, "get_job", get_job)

    layer = MagicMock(name="intel_layer")
    layer.project_path = tmp_path / "project"
    layer._reindex_trigger_lock = None
    layer.get_active_reindex_job_id = MagicMock(return_value=None)
    layer._enrich_job_response = MagicMock(return_value={})
    layer.trigger_async_reindex = AsyncMock(return_value="job-abc123")

    dbm = layer.indexer.db_manager
    dbm._db_lock.is_held.return_value = True
    dbm.recreate_table_physical.return_value = True

    app = FakeMcpApp()
    tools_reg.register_intelligence_tools(app, layer)
    return SimpleNamespace(tools=app.tools, layer=layer, get_job=get_job)


def test_registers_expected_tool_names(env: SimpleNamespace) -> None:
    for name in (
        "intel_trigger_reindex",
        "intel_reset_index",
        "intel_get_job_status",
        "intel_get_runtime_status",
    ):
        assert name in env.tools


@pytest.mark.asyncio
async def test_incremental_triggers_without_force_rebuild(env: SimpleNamespace) -> None:
    out = await env.tools["intel_trigger_reindex"]()

    env.layer.trigger_async_reindex.assert_awaited_once_with(force_rebuild=False)
    env.layer.indexer.db_manager.recreate_table_physical.assert_not_called()
    assert "Indexing Started" in out
    assert "job-abc123" in out


@pytest.mark.asyncio
async def test_full_rejected_when_job_is_active(env: SimpleNamespace) -> None:
    env.layer.get_active_reindex_job_id.return_value = "active-42"

    out = await env.tools["intel_trigger_reindex"](mode="full")

    assert "уже выполняется" in out
    assert "active-42" in out
    assert "не применён" in out
    env.layer.indexer.db_manager.recreate_table_physical.assert_not_called()
    env.layer.trigger_async_reindex.assert_not_awaited()


@pytest.mark.asyncio
async def test_full_clears_db_then_triggers_forced_rebuild(env: SimpleNamespace) -> None:
    out = await env.tools["intel_trigger_reindex"](mode="full")

    dbm = env.layer.indexer.db_manager
    dbm.recreate_table_physical.assert_called_once_with()
    # Guard симметричен: выставлен и снят вокруг очистки (P-058).
    dbm.set_reindexing.assert_called_once_with()
    dbm.clear_reindexing.assert_called_once_with()
    env.layer.trigger_async_reindex.assert_awaited_once_with(force_rebuild=True)
    assert "Indexing Started" in out
    assert "job-abc123" in out


@pytest.mark.asyncio
async def test_full_returns_cleanup_error_and_does_not_trigger(env: SimpleNamespace) -> None:
    dbm = env.layer.indexer.db_manager
    dbm.recreate_table_physical.side_effect = RuntimeError("disk busy")

    out = await env.tools["intel_trigger_reindex"](mode="full")

    assert "Ошибка при очистке БД" in out
    assert "disk busy" in out
    dbm.clear_reindexing.assert_called_once_with()
    env.layer.trigger_async_reindex.assert_not_awaited()


@pytest.mark.asyncio
async def test_trigger_rejected_when_lock_not_held(env: SimpleNamespace) -> None:
    env.layer.indexer.db_manager._db_lock.is_held.return_value = False

    out = await env.tools["intel_trigger_reindex"](mode="full")

    assert "read-only" in out
    assert "PID-lock" in out
    env.layer.indexer.db_manager.recreate_table_physical.assert_not_called()
    env.layer.trigger_async_reindex.assert_not_awaited()


@pytest.mark.asyncio
async def test_trigger_rejected_when_indexer_missing(env: SimpleNamespace) -> None:
    env.layer.indexer = None

    out = await env.tools["intel_trigger_reindex"]()

    assert "read-only" in out
    env.layer.trigger_async_reindex.assert_not_awaited()


@pytest.mark.asyncio
async def test_reset_rejected_when_job_is_active(env: SimpleNamespace) -> None:
    env.layer.get_active_reindex_job_id.return_value = "active-reset"

    out = await env.tools["intel_reset_index"]()

    assert "Сброс отклонён" in out
    assert "active-reset" in out
    env.layer.indexer.db_manager.recreate_table_physical.assert_not_called()
    env.layer.trigger_async_reindex.assert_not_awaited()


@pytest.mark.asyncio
async def test_reset_rejected_without_db_manager(env: SimpleNamespace) -> None:
    env.layer.indexer = None

    out = await env.tools["intel_reset_index"]()

    assert "нет доступа к lock-у" in out
    env.layer.trigger_async_reindex.assert_not_awaited()


@pytest.mark.asyncio
async def test_reset_rejected_when_db_lock_missing(env: SimpleNamespace) -> None:
    env.layer.indexer.db_manager._db_lock = None

    out = await env.tools["intel_reset_index"]()

    assert "нет доступа к lock-у" in out
    env.layer.trigger_async_reindex.assert_not_awaited()


@pytest.mark.asyncio
async def test_reset_rejected_when_lock_held_by_other_process(env: SimpleNamespace) -> None:
    env.layer.indexer.db_manager._db_lock.is_held.return_value = False

    out = await env.tools["intel_reset_index"]()

    assert "база занята" in out
    env.layer.indexer.db_manager.recreate_table_physical.assert_not_called()
    env.layer.trigger_async_reindex.assert_not_awaited()


@pytest.mark.asyncio
async def test_job_status_missing_returns_not_found(env: SimpleNamespace) -> None:
    out = await env.tools["intel_get_job_status"]("missing")

    env.get_job.assert_called_once_with("missing")
    assert "not found" in out
    assert "missing" in out
    env.layer._enrich_job_response.assert_not_called()


@pytest.mark.asyncio
async def test_runtime_status_formats_layer_payload(env: SimpleNamespace) -> None:
    env.layer.intel_get_runtime_status = AsyncMock(
        return_value={
            "project_path": "/fake/project",
            "embedding_provider": "llama_cpp",
            "provider_status": {
                "lm_studio_at_1234": "offline",
                "ollama_at_11434": "offline",
                "onnx_local_engine": "not_found",
            },
            "index_telemetry": {
                "total_chunks": 1200,
                "unique_files": 10,
                "symbol_index_count": 42,
            },
            "resource_usage": {"process_pid": 4321},
        }
    )

    out = await env.tools["intel_get_runtime_status"]()

    env.layer.intel_get_runtime_status.assert_awaited_once_with()
    assert "MSCodeBase" in out
    assert "/fake/project" in out
    assert "llama.cpp" in out
    assert "1200 chunks" in out
