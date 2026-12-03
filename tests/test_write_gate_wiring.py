"""Связывание гейтов: проверяем, что защита ВЫЗВАНА, а не только объявлена.

Ревью 2026-12-03 (major): юнит-тест `ensure_write_permission` проходил даже если
удалить все три call-site. Здесь проверяется проводка:
- `Indexer.index_project` (полная переиндексация) не пишет без PID-lock;
- `notify_change` отказывает до «Queued» и до валидации пути;
- `remove_file_from_index` чистит все слои и не врёт при сбое слоя;
- `require_active_project` не пускает чужой корень.
"""
from __future__ import annotations

import asyncio
import json
import sys
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

from src.core.error_handler import DatabaseLockedError
from src.core.indexing.indexer import Indexer
from src.core.project_scope import require_active_project


class _Deny:
    def ensure_write_permission(self, *, wait: bool = False) -> None:
        raise DatabaseLockedError("PID lock held by another process")


class _Allow:
    def ensure_write_permission(self, *, wait: bool = False) -> None:
        return None


def test_index_project_refuses_without_lock(tmp_path):
    indexer = Indexer.__new__(Indexer)
    indexer.db_manager = _Deny()
    called = {"text_only": False}

    def _never(*_a, **_k):
        called["text_only"] = True
        return 0

    indexer._index_text_only_project = _never  # type: ignore[method-assign]
    indexer._project_runner = SimpleNamespace(run=_never)

    with pytest.raises(DatabaseLockedError):
        Indexer.index_project(indexer, tmp_path)

    assert called["text_only"] is False, "write reached the text-only indexer"


def test_notify_change_refuses_before_queueing(tmp_path):
    from src.mcp.tools.indexing_tools import NotifyChangeTool

    tool = NotifyChangeTool.__new__(NotifyChangeTool)
    tool.rate_limiter = SimpleNamespace(acquire=lambda *a, **k: True)
    tool._get_project_root = lambda explicit="": tmp_path  # type: ignore[method-assign]

    denied = SimpleNamespace(db_manager=_Deny())
    tool.resolve_indexer = lambda **kw: denied  # type: ignore[method-assign]

    result = asyncio.run(tool.execute(file_path=str(tmp_path / "missing.py")))

    assert isinstance(result, str)
    assert "Не проиндексировано" in result
    assert "Queued" not in result


class _ChunkStore:
    def __init__(self, fails: bool = False):
        self.calls: list[str] = []
        self.fails = fails

    def delete_file(self, rel: str) -> int:
        self.calls.append(rel)
        if self.fails:
            raise RuntimeError("sqlite busy")
        return 2


class _Searcher:
    def __init__(self, fails: bool = False):
        self.calls: list[str] = []
        self.fails = fails

    def remove_from_fts5(self, rel: str) -> None:
        self.calls.append(rel)
        if self.fails:
            raise RuntimeError("fts locked")

    def invalidate_cache(self) -> None:
        self.calls.append("invalidate")


class _Symbols:
    def __init__(self):
        self.calls: list[str] = []

    def remove_file(self, path: str) -> None:
        self.calls.append(path)


def _indexer_with_layers(chunk_fails: bool = False, fts_fails: bool = False):
    indexer = Indexer.__new__(Indexer)
    indexer.db_manager = _Allow()
    indexer.project_path = Path("C:/proj")
    indexer._table_write_lock = threading.RLock()
    indexer._chunk_store = _ChunkStore(fails=chunk_fails)
    indexer.searcher = _Searcher(fails=fts_fails)
    indexer._symbol_index = _Symbols()
    lance_calls: list[str] = []
    indexer.delete_file = lambda rel: lance_calls.append(rel) or True  # type: ignore[method-assign]
    return indexer, lance_calls


def test_remove_file_cleans_every_layer():
    indexer, lance_calls = _indexer_with_layers()
    assert indexer.remove_file_from_index("src/gone.py") is True
    assert indexer._chunk_store.calls == ["src/gone.py"]
    assert lance_calls == ["src/gone.py"]
    assert "src/gone.py" in indexer.searcher.calls
    assert indexer._symbol_index.calls == [str(Path("C:/proj") / "src/gone.py")]


def test_remove_file_reports_failure_when_a_layer_fails():
    indexer, _ = _indexer_with_layers(fts_fails=True)
    assert indexer.remove_file_from_index("src/gone.py") is None


def test_remove_file_reports_failure_when_lancedb_raises():
    """Ревью 2026-12-03: LanceDB-слой раньше возвращал False (как «не найдено»)
    и сбой выдавался за успешное удаление. Теперь исключение → None."""
    indexer, _ = _indexer_with_layers()

    def _boom(_rel: str) -> bool:
        raise RuntimeError("lance down")

    indexer.delete_file = _boom  # type: ignore[method-assign]
    assert indexer.remove_file_from_index("src/gone.py") is None


def test_indexer_table_delete_file_raises_on_backend_error():
    """Реальный `IndexerTableMixin.delete_file`, а не заглушка (ревью #5):
    мутация `raise` → `return False` обязана красить этот тест."""
    from src.core.indexing.indexer_table import IndexerTableMixin

    class _Table:
        def delete(self, _expr):
            raise RuntimeError("lance down")

    obj = IndexerTableMixin.__new__(IndexerTableMixin)
    obj.table = _Table()
    obj._cached_total_chunks = 0
    obj._cached_unique_files = set()

    with pytest.raises(RuntimeError):
        IndexerTableMixin.delete_file(obj, "src/x.py")


def test_recreate_table_physical_refuses_without_lock(tmp_path):
    """P-101: read-only процесс не пересоздаёт БД живого писателя."""
    from src.core.indexing.db_manager import LanceDBManager

    class _NotHeld:
        def is_held(self) -> bool:
            return False

    manager = LanceDBManager.__new__(LanceDBManager)
    manager._write_lock = threading.RLock()
    manager._db_lock = _NotHeld()
    manager.db_path = tmp_path / "db"

    with pytest.raises(RuntimeError, match="не держит"):
        LanceDBManager.recreate_table_physical(manager)
    assert not (tmp_path / "db").exists(), "wipe must not start without the lock"


def test_remove_from_fts5_raises_on_backend_error():
    """FTS5 re-raise (ревью): настоящий метод, а не заглушка-двойник."""
    from src.core.search.fts5_mixin import FTS5Mixin

    class _Fts:
        def remove_file(self, _path: str) -> int:
            raise RuntimeError("fts down")

    obj = FTS5Mixin.__new__(FTS5Mixin)
    obj._fts5 = _Fts()

    with pytest.raises(RuntimeError, match="fts down"):
        FTS5Mixin.remove_from_fts5(obj, "src/x.py")


def test_bootstrap_refuses_non_db_graph_path(tmp_path):
    from src.mcp.tools.bootstrap_tool import BootstrapPipelineTool

    root = tmp_path / "proj"
    root.mkdir()
    victim = root / "main.py"
    victim.write_text("print('x')\n", encoding="utf-8")

    tool = BootstrapPipelineTool.__new__(BootstrapPipelineTool)
    tool.resolve_indexer = lambda **kw: SimpleNamespace(project_path=root)  # type: ignore[method-assign]

    result = asyncio.run(
        tool.execute(project_root=str(root), graph_path=str(victim))
    )
    assert "graph_path" in str(result)
    assert victim.read_text(encoding="utf-8") == "print('x')\n"


def test_bootstrap_refuses_non_db_graph_path_even_if_absent(tmp_path):
    """Red-team: несуществующий `graph.py` создался бы как sqlite-база."""
    from src.mcp.tools.bootstrap_tool import BootstrapPipelineTool

    root = tmp_path / "proj"
    root.mkdir()
    tool = BootstrapPipelineTool.__new__(BootstrapPipelineTool)
    tool.resolve_indexer = lambda **kw: SimpleNamespace(project_path=root)  # type: ignore[method-assign]

    result = asyncio.run(
        tool.execute(project_root=str(root), graph_path=str(root / "graph.py"))
    )
    assert "graph_path" in str(result)
    assert not (root / "graph.py").exists()


def test_scan_changes_refuses_foreign_root(tmp_path, monkeypatch):
    """Блокер ревью: scan_changes(X) писал базу X под lock-ом активного P."""
    from src.mcp.tools.analysis_tools import ScanChangesTool

    active = tmp_path / "active"
    foreign = tmp_path / "foreign"
    active.mkdir()
    foreign.mkdir()
    monkeypatch.setattr(
        "src.core.project_resolution.resolve_project_root", lambda: active
    )

    tool = ScanChangesTool.__new__(ScanChangesTool)
    result = asyncio.run(tool.execute(project_root=str(foreign)))

    payload = json.loads(result) if isinstance(result, str) else result
    assert payload.get("ok") is False
    assert "вне активного проекта" in json.dumps(payload, ensure_ascii=False)


def test_require_active_project_rejects_foreign_root(tmp_path, monkeypatch):
    active = tmp_path / "active"
    foreign = tmp_path / "foreign"
    active.mkdir()
    foreign.mkdir()
    monkeypatch.setattr(
        "src.core.project_resolution.resolve_project_root", lambda: active
    )

    target, error = require_active_project(str(foreign))
    assert target is None and error is not None

    target, error = require_active_project("")
    assert error is None and target == active

    # регистр пути на Windows не должен превращать свой проект в чужой
    if sys.platform == "win32":
        target, error = require_active_project(str(active).upper())
        assert error is None and target == active


def test_require_active_project_accepts_explicit_active_root(tmp_path):
    """Тонкий CLI строит DI из `--project` и не выставляет env (ревью #4)."""
    active = tmp_path / "active"
    foreign = tmp_path / "foreign"
    active.mkdir()
    foreign.mkdir()

    target, error = require_active_project(str(foreign), active_root=foreign)
    assert error is None and target == foreign

    target, error = require_active_project(str(foreign), active_root=active)
    assert target is None and error is not None
