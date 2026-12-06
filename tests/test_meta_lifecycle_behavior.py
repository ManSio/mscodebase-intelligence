"""Поведенческие тесты meta-диспетчеров (`index`, `git`, `system`) и lifecycle-инструментов.

Цель — реальные ветки dispatch → низкоуровневый инструмент → зависимость:
- `IndexTool`: status/health/notify (+ rate-limit edge);
- `GitTool`: log (+ несуществующий путь);
- `SystemTool`: counters (+ нулевые счётчики);
- lifecycle: submit_background_task / get_task_status / verify_action /
  get_action_receipt.

Все зависимости подменяются MagicMock/AsyncMock; сеть, git и реальные файлы
вне `tmp_path` не используются.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from src.core.di_container import (
    IndexerFactoryKey,
    ProjectIndexerRegistry,
    ProjectRootKey,
)
from src.core.rate_limiter import SlidingWindowRateLimiter
from src.mcp.tools.lifecycle_tools import (
    GetActionReceiptTool,
    GetTaskStatusTool,
    SubmitBackgroundTaskTool,
    VerifyActionTool,
)
from src.mcp.tools.meta_tools import GitTool, IndexTool, SystemTool
from src.providers.embedder.remote_embedder import RemoteEmbedder

# ══════════════════════════════════════════════════════════
# Fixtures: DI-контейнер и per-project indexer
# ══════════════════════════════════════════════════════════


@pytest.fixture
def fake_indexer(tmp_path: Path) -> MagicMock:
    indexer = MagicMock(name="indexer")
    indexer.project_path = tmp_path
    indexer.db_path = tmp_path / "index.db"
    indexer.get_status.return_value = {
        "total_chunks": 12,
        "unique_files": 3,
        "status": "ready",
    }
    indexer._symbol_index.get_symbol_count.return_value = 7
    return indexer


@pytest.fixture
def rate_limiter() -> MagicMock:
    limiter = MagicMock(name="rate_limiter")
    limiter.acquire.return_value = True
    return limiter


@pytest.fixture
def fake_services(
    tmp_path: Path,
    fake_indexer: MagicMock,
    rate_limiter: MagicMock,
    monkeypatch,
) -> MagicMock:
    """ServiceCollection-двойник: resolve() отдаёт заранее известные объекты."""
    # Guard не должен зависеть от импорта src.mcp.server ради _ext_root.
    monkeypatch.setenv("MSCODEBASE_ALLOW_SELF_INDEX", "1")
    # Активный проект фиксирован: dispatch без explicit project_root
    # (index status) не должен уходить в реальный CWD.
    monkeypatch.setattr(
        "src.core.project_resolution.resolve_project_root", lambda: tmp_path
    )

    registry = MagicMock(name="registry")
    registry.get_indexer.return_value = fake_indexer
    factory = MagicMock(name="indexer_factory")
    embedder = MagicMock(name="embedder")
    embedder.mode = "fallback"

    services = MagicMock(name="services")

    def _resolve(key):
        if key is ProjectIndexerRegistry:
            return registry
        if key is IndexerFactoryKey:
            return factory
        if key is ProjectRootKey:
            return tmp_path
        if key is RemoteEmbedder:
            return embedder
        if key is SlidingWindowRateLimiter:
            return rate_limiter
        return MagicMock(name=f"dep-{key}")

    services.resolve.side_effect = _resolve
    services.registry = registry
    return services


# ══════════════════════════════════════════════════════════
# IndexTool: status / health / notify
# ══════════════════════════════════════════════════════════


async def test_index_tool_status_uses_resolved_indexer(
    fake_services: MagicMock,
    fake_indexer: MagicMock,
    tmp_path: Path,
    monkeypatch,
):
    """action=status → GetIndexStatusTool читает статус у resolved indexer."""
    # Реальный Zed sqlite не трогаем: путь заведомо не существует.
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "no-localappdata"))

    result = await IndexTool(fake_services).execute(action="status")

    assert isinstance(result, str)
    assert str(tmp_path) in result
    assert "12" in result  # total_chunks из get_status
    fake_indexer.get_status.assert_called_once_with()
    fake_services.registry.get_indexer.assert_called_once()


async def test_index_tool_health_delegates_to_quick_health_check(
    fake_services: MagicMock,
    tmp_path: Path,
    monkeypatch,
):
    """action=health → IndexHealthTool + quick_health_check(db_path)."""
    db_path = tmp_path / "index.db"
    db_path.write_text("", encoding="utf-8")
    health = {
        "healthy": True,
        "table_exists": True,
        "row_count": 12,
        "schema_ok": True,
        "symbol_index_exists": True,
        "error": None,
    }
    quick_health_check = MagicMock(return_value=health)
    monkeypatch.setattr(
        "src.core.indexing.indexer._generate_unique_db_path", lambda _p: db_path
    )
    monkeypatch.setattr(
        "src.core.indexing.index_guard.quick_health_check", quick_health_check
    )

    result = await IndexTool(fake_services).execute(
        action="health", project_root=str(tmp_path)
    )

    assert isinstance(result, str)
    assert "healthy" in result
    assert "12" in result  # row_count
    quick_health_check.assert_called_once_with(db_path)


async def test_index_tool_notify_queues_existing_file(
    fake_services: MagicMock,
    rate_limiter: MagicMock,
    fake_indexer: MagicMock,
    tmp_path: Path,
    monkeypatch,
):
    """action=notify → rate limiter, resolve_indexer, «✅ Queued for reindex»."""
    target = tmp_path / "pkg" / "mod.py"
    target.parent.mkdir()
    target.write_text("x = 1\n", encoding="utf-8")

    from src.mcp.tools.indexing_tools import NotifyChangeTool

    monkeypatch.setattr(
        NotifyChangeTool,
        "_get_content",
        AsyncMock(return_value=("x = 1\n", "filesystem")),
    )

    # Fire-and-forget: забираем корутину и закрываем её, чтобы не оставить
    # незавершённую задачу в event loop.
    scheduled: list = []

    class _FakeLoop:
        def create_task(self, coro):
            scheduled.append(coro)
            coro.close()
            return MagicMock(name="task")

    import src.mcp.tools.indexing_tools as indexing_tools

    monkeypatch.setattr(
        indexing_tools,
        "asyncio",
        SimpleNamespace(get_event_loop=lambda: _FakeLoop(), to_thread=asyncio.to_thread),
    )
    tracker = MagicMock(name="consistency_tracker")
    tracker.get.return_value = {"state": "STALE"}  # не спамить alert_store
    monkeypatch.setattr(
        "src.core.consistency.get_consistency_tracker", MagicMock(return_value=tracker)
    )

    result = await IndexTool(fake_services).execute(
        action="notify", file_path=str(target)
    )

    assert result.startswith("✅ Queued for reindex")
    assert "pkg/mod.py" in result
    assert "source: filesystem" in result
    assert str(tmp_path) in result  # project header
    rate_limiter.acquire.assert_called_once_with("notify_change", max_per_sec=10.0)
    fake_indexer.db_manager.ensure_write_permission.assert_called_once_with(wait=False)
    assert len(scheduled) == 1


async def test_index_tool_notify_rate_limited_does_not_touch_indexer(
    fake_services: MagicMock,
    rate_limiter: MagicMock,
    tmp_path: Path,
):
    """Edge: rate limiter отказал → предупреждение, indexer не резолвится."""
    rate_limiter.acquire.return_value = False

    result = await IndexTool(fake_services).execute(
        action="notify", file_path=str(tmp_path / "anything.py")
    )

    assert "Rate limit exceeded" in result
    fake_services.registry.get_indexer.assert_not_called()


# ══════════════════════════════════════════════════════════
# GitTool: log
# ══════════════════════════════════════════════════════════


async def test_git_tool_log_delegates_to_commit_memory(
    fake_services: MagicMock,
    tmp_path: Path,
    monkeypatch,
):
    """action=log → CommitMemory(project_root) + форматирование коммитов."""
    memory = MagicMock(name="commit_memory")
    memory.is_stale.return_value = False
    memory._commits = [
        {
            "hash": "abcdef1234567890",
            "date": "2026-12-01T10:00:00",
            "message": "feat(core): add thing",
            "files": ["src/core/thing.py"],
            "author": "dev",
        }
    ]
    memory.get_stats.return_value = {"total": 1, "authors": {"dev": 1}}
    memory_cls = MagicMock(return_value=memory)
    monkeypatch.setattr("src.core.commit_memory.CommitMemory", memory_cls)

    result = await GitTool(fake_services).execute(
        action="log", project_root=str(tmp_path), limit=5
    )

    assert isinstance(result, str)
    assert "abcdef12" in result  # hash[:8]
    assert "feat(core): add thing" in result
    memory_cls.assert_called_once_with(tmp_path.resolve())
    memory.is_stale.assert_called_once_with()
    memory.fetch_commits.assert_not_called()  # кэш свежий


async def test_git_tool_log_missing_path_returns_error(
    fake_services: MagicMock,
    tmp_path: Path,
    monkeypatch,
):
    """Edge: несуществующий project_root → error, CommitMemory не создаётся."""
    memory_cls = MagicMock(name="commit_memory_cls")
    monkeypatch.setattr("src.core.commit_memory.CommitMemory", memory_cls)

    result = await GitTool(fake_services).execute(
        action="log", project_root=str(tmp_path / "missing")
    )

    assert isinstance(result, str)
    assert "Path does not exist" in result
    memory_cls.assert_not_called()


# ══════════════════════════════════════════════════════════
# SystemTool: counters
# ══════════════════════════════════════════════════════════


async def test_system_tool_counters_formats_runtime_counters(
    fake_services: MagicMock,
    monkeypatch,
):
    """action=counters → get_counters() и вычисление blocked_pct."""
    monkeypatch.setattr(
        "src.core.runtime_coordinator.get_counters",
        lambda: {
            "can_execute_calls": 4,
            "verdict_ready": 3,
            "verdict_blocked_not_ready": 1,
        },
    )

    result = await SystemTool(fake_services).execute(action="counters")

    assert isinstance(result, str)
    assert "Runtime Counters" in result
    assert "`4`" in result
    assert "`3`" in result
    assert "25.0" in result  # (1 - 3/4) * 100
    assert "not ready" in result
    assert "`1`" in result


async def test_system_tool_counters_zero_calls_says_no_data(
    fake_services: MagicMock,
    monkeypatch,
):
    """Edge: can_execute_calls == 0 → «нет данных», а не деление на ноль."""
    monkeypatch.setattr(
        "src.core.runtime_coordinator.get_counters",
        lambda: {"can_execute_calls": 0, "verdict_ready": 0},
    )

    result = await SystemTool(fake_services).execute(action="counters")

    assert "нет данных" in result
    assert "0`" in result


# ══════════════════════════════════════════════════════════
# Lifecycle: submit_background_task / get_task_status
# ══════════════════════════════════════════════════════════


async def test_submit_background_task_enqueues_task(
    fake_services: MagicMock,
    tmp_path: Path,
    monkeypatch,
):
    """task_type=bug_correlation → submit_sync(name, callable, memory) + eta."""
    monkeypatch.setattr(
        SubmitBackgroundTaskTool,
        "_run_bug_correlation",
        lambda self, mem: "ran-for-memory",
    )
    memory = MagicMock(name="memory")
    memory_cls = MagicMock(return_value=memory)
    monkeypatch.setattr("src.core.commit_memory.CommitMemory", memory_cls)

    queue = MagicMock(name="task_queue")
    queue.submit_sync.return_value = "task-123"
    monkeypatch.setattr("src.core.task_queue.get_task_queue", lambda: queue)

    predictor = MagicMock(name="predictor")
    predictor.estimate.return_value = {"estimated_seconds": 42}
    monkeypatch.setattr("src.core.eta_predictor.get_predictor", lambda: predictor)

    result = await SubmitBackgroundTaskTool(fake_services).execute(
        task_type="bug_correlation", project_root=str(tmp_path)
    )

    assert isinstance(result, str)
    assert "task-123" in result
    assert "42" in result  # eta_seconds
    assert "bug_correlation" in result
    memory_cls.assert_called_once_with(tmp_path.resolve())
    queue.submit_sync.assert_called_once()
    name, callable_, passed_memory = queue.submit_sync.call_args.args
    assert name == "Bug Correlation Analysis"
    assert callable(callable_)
    # The queue passes `memory` positionally: a zero-arg lambda dies here (the
    # 2026-12-06 smoke found exactly that).
    assert callable_(memory) == "ran-for-memory"
    assert passed_memory is memory
    predictor.estimate.assert_called_once_with("bug_correlation")


async def test_submit_background_task_missing_path_does_not_enqueue(
    fake_services: MagicMock,
    tmp_path: Path,
    monkeypatch,
):
    """Edge: project_root не существует → error, очередь не трогается."""
    queue = MagicMock(name="task_queue")
    monkeypatch.setattr("src.core.task_queue.get_task_queue", lambda: queue)
    monkeypatch.setattr(
        "src.core.commit_memory.CommitMemory", MagicMock(name="commit_memory_cls")
    )

    result = await SubmitBackgroundTaskTool(fake_services).execute(
        task_type="bug_correlation", project_root=str(tmp_path / "missing")
    )

    assert "Path does not exist" in result
    queue.submit_sync.assert_not_called()


async def test_get_task_status_existing_task(
    fake_services: MagicMock,
    monkeypatch,
):
    """Существующая задача → имя, статус, прогресс."""
    queue = MagicMock(name="task_queue")
    queue.get_status.return_value = {
        "id": "task-1",
        "name": "Bug Correlation",
        "status": "running",
        "progress": 0.5,
    }
    monkeypatch.setattr("src.core.task_queue.get_task_queue", lambda: queue)

    result = await GetTaskStatusTool(fake_services).execute(task_id="task-1")

    assert "Bug Correlation" in result
    assert "running" in result
    assert "50%" in result
    queue.get_status.assert_called_once_with("task-1")


async def test_get_task_status_unknown_task(
    fake_services: MagicMock,
    monkeypatch,
):
    """Edge: get_status вернул None → «Task not found»."""
    queue = MagicMock(name="task_queue")
    queue.get_status.return_value = None
    monkeypatch.setattr("src.core.task_queue.get_task_queue", lambda: queue)

    result = await GetTaskStatusTool(fake_services).execute(task_id="task-404")

    assert "Task not found: task-404" in result
    queue.get_status.assert_called_once_with("task-404")


# ══════════════════════════════════════════════════════════
# Lifecycle: verify_action / get_action_receipt
# ══════════════════════════════════════════════════════════


async def test_verify_action_file_write_builds_and_records_receipt(
    fake_services: MagicMock,
    tmp_path: Path,
    monkeypatch,
):
    """file_write → реальный verify_file_write + запись фейкового receipt."""
    target = tmp_path / "written.txt"
    target.write_text("hello", encoding="utf-8")

    receipt = SimpleNamespace(action_id="REC-test01", verdict="VERIFIED")
    store = MagicMock(name="receipt_store")
    store.record.return_value = True
    store_cls = MagicMock(return_value=store)
    build = MagicMock(return_value=receipt)
    monkeypatch.setattr("src.core.action_receipt.build_receipt", build)
    monkeypatch.setattr("src.core.action_receipt.ActionReceiptStore", store_cls)

    result = await VerifyActionTool(fake_services).execute(
        action_type="file_write",
        kwargs={
            "file_path": str(target),
            "project_root": str(tmp_path),
            "expected_content": "hello",
            "claim": "file written",
        },
    )

    assert result.startswith("✅ Verification: file_write")
    assert "✅ file_write" in result  # отчёт реального verify_file_write
    assert "REC-test01" in result
    build.assert_called_once()
    build_kwargs = build.call_args.kwargs
    assert build_kwargs["action_type"] == "file_write"
    assert build_kwargs["file_path"] == str(target)
    assert build_kwargs["workdir"] == str(tmp_path)
    store_cls.assert_called_once_with(str(tmp_path))
    store.record.assert_called_once_with(receipt)


async def test_verify_action_path_project_root_is_json_safe(
    fake_services: MagicMock,
    tmp_path: Path,
    monkeypatch,
):
    """A resolver returning WindowsPath must not silently drop ActionReceipt."""
    target = tmp_path / "written.txt"
    target.write_text("hello", encoding="utf-8")
    receipt = SimpleNamespace(action_id="REC-path", verdict="VERIFIED")
    build = MagicMock(return_value=receipt)
    store = MagicMock()
    store.record.return_value = True
    monkeypatch.setattr("src.core.action_receipt.build_receipt", build)
    monkeypatch.setattr(
        "src.core.action_receipt.ActionReceiptStore", MagicMock(return_value=store)
    )

    tool = VerifyActionTool(fake_services)
    tool.resolve_indexer = MagicMock(
        return_value=SimpleNamespace(project_path=tmp_path)
    )
    await tool.execute(
        action_type="file_write",
        kwargs={"file_path": str(target), "expected_content": "hello"},
    )

    build.assert_called_once()
    workdir = build.call_args.kwargs["workdir"]
    assert isinstance(workdir, str), f"workdir must be JSON-safe, got {type(workdir)}"
    assert workdir == str(tmp_path)
    store.record.assert_called_once_with(receipt)


async def test_verify_action_unknown_type_skips_receipt(
    fake_services: MagicMock,
    tmp_path: Path,
    monkeypatch,
):
    """Edge: неизвестный action_type → ошибка, receipt не строится."""
    build = MagicMock(name="build_receipt")
    monkeypatch.setattr("src.core.action_receipt.build_receipt", build)

    result = await VerifyActionTool(fake_services).execute(
        action_type="no_such_action",
        kwargs={"project_root": str(tmp_path)},
    )

    assert "Unknown action type: no_such_action" in result
    build.assert_not_called()


async def test_get_action_receipt_returns_formatted_receipt(
    fake_services: MagicMock,
    tmp_path: Path,
    monkeypatch,
):
    """action_id найден → format_receipt(store.get(...))."""
    receipt = {
        "action_id": "REC-1",
        "action_type": "file_write",
        "verdict": "VERIFIED",
    }
    store = MagicMock(name="receipt_store")
    store.get.return_value = receipt
    monkeypatch.setattr(
        "src.core.action_receipt.ActionReceiptStore", MagicMock(return_value=store)
    )
    formatted = "🧾 Action Receipt: REC-1\n  Verdict: ✅ VERIFIED"
    format_receipt = MagicMock(return_value=formatted)
    monkeypatch.setattr("src.core.action_receipt.format_receipt", format_receipt)

    result = await GetActionReceiptTool(fake_services).execute(
        action_id="REC-1", project_root=str(tmp_path)
    )

    assert result == formatted
    store.get.assert_called_once_with("REC-1")
    format_receipt.assert_called_once_with(receipt)


async def test_get_action_receipt_missing_id(
    fake_services: MagicMock,
    tmp_path: Path,
    monkeypatch,
):
    """Edge: store.get вернул None → «не найден», форматтер не зовётся."""
    store = MagicMock(name="receipt_store")
    store.get.return_value = None
    monkeypatch.setattr(
        "src.core.action_receipt.ActionReceiptStore", MagicMock(return_value=store)
    )
    format_receipt = MagicMock(name="format_receipt")
    monkeypatch.setattr("src.core.action_receipt.format_receipt", format_receipt)

    result = await GetActionReceiptTool(fake_services).execute(
        action_id="REC-404", project_root=str(tmp_path)
    )

    assert "Action Receipt не найден: REC-404" in result
    store.get.assert_called_once_with("REC-404")
    format_receipt.assert_not_called()
