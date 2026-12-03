"""P-102: пересоздание БД не должно отпускать lock во время wipe.

Раньше `recreate_table_physical` делал release → rmtree → re-acquire. В окне
между release и rmtree второе окно захватывало lock и писало в каталог,
который первый процесс удалял. Фальсификатор: `release()` не должен
вызываться, а файл `.write_lock` обязан пережить очистку.
"""
from __future__ import annotations

import subprocess
import sys
import threading

import pytest

from src.core.indexing.db_manager import LanceDBManager

CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


@pytest.mark.skipif(sys.platform != "win32", reason="junction is a Windows reparse point")
def test_recreate_unlinks_junction_instead_of_deleting_target(tmp_path):
    """W3 (red-team): junction внутри db_path не должен вычистить цель вне проекта."""
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "keep.txt").write_text("keep", encoding="utf-8")

    db = tmp_path / "db"
    db.mkdir()
    (db / ".write_lock").write_text("{}", encoding="utf-8")
    link = db / "link"
    subprocess.run(
        ["cmd", "/c", "mklink", "/J", str(link), str(outside)],
        check=True, capture_output=True, creationflags=CREATE_NO_WINDOW,
    )

    manager = LanceDBManager.__new__(LanceDBManager)
    manager._write_lock = threading.RLock()
    manager._db_lock = _HeldLock()
    manager._pid_lock_acquired = True
    manager.db_path = db
    manager.close_for_maintenance = lambda: None  # type: ignore[method-assign]
    manager.reset_connection = lambda: None  # type: ignore[method-assign]

    assert LanceDBManager.recreate_table_physical(manager) is True
    assert (outside / "keep.txt").exists(), "junction target was deleted"
    assert not link.exists(), "junction itself must be removed"


@pytest.mark.skipif(sys.platform != "win32", reason="junction is a Windows reparse point")
def test_remove_tree_no_follow_spares_nested_junction_target(tmp_path):
    """Ревью (open_proof_gap): вложенный junction — ссылка, а не цель."""
    from src.core.utils.path_safety import remove_tree_no_follow

    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "keep.txt").write_text("keep", encoding="utf-8")

    root = tmp_path / "root"
    nested = root / "sub"
    nested.mkdir(parents=True)
    (nested / "data.txt").write_text("data", encoding="utf-8")
    link = nested / "deep_link"
    subprocess.run(
        ["cmd", "/c", "mklink", "/J", str(link), str(outside)],
        check=True, capture_output=True, creationflags=CREATE_NO_WINDOW,
    )

    remove_tree_no_follow(root)

    assert not root.exists(), "tree itself must be removed"
    assert (outside / "keep.txt").exists(), "nested junction target was deleted"


def test_reset_index_never_releases_lock_before_wipe():
    """P-102 (второй call site): `intel_reset_index` не должен отпускать lock."""
    import ast
    from pathlib import Path

    src = Path("src/core/intelligence/tools_reg.py").read_text(encoding="utf-8")
    nodes = [
        n for n in ast.walk(ast.parse(src))
        if isinstance(n, ast.AsyncFunctionDef) and n.name == "reset_index"
    ]
    assert len(nodes) == 1, f"reset_index definitions: {len(nodes)}"
    body = ast.get_source_segment(src, nodes[0]) or ""
    assert "is_held()" in body, "lock holder check missing"
    assert ".release(" not in body, "lock released during wipe"


@pytest.mark.skipif(sys.platform != "win32", reason="junction is a Windows reparse point")
def test_recreate_refuses_when_db_path_itself_is_junction(tmp_path):
    """Блокер ревью: db_path-junction разорвал бы привязку lock↔путь.

    Fail-closed: ни цель, ни ссылка не трогаются, БД даже не закрывается —
    иначе сброс выглядел бы успешным, а lock остался бы на цели.
    """
    target = tmp_path / "target"
    target.mkdir()
    (target / "keep.txt").write_text("keep", encoding="utf-8")
    (target / ".write_lock").write_text("{}", encoding="utf-8")

    db = tmp_path / "db"
    subprocess.run(
        ["cmd", "/c", "mklink", "/J", str(db), str(target)],
        check=True, capture_output=True, creationflags=CREATE_NO_WINDOW,
    )

    manager = LanceDBManager.__new__(LanceDBManager)
    manager._write_lock = threading.RLock()
    manager._db_lock = _HeldLock()
    manager._pid_lock_acquired = True
    manager.db_path = db

    def _forbidden(*_a, **_k):
        raise AssertionError("refusal must happen before touching the DB")

    manager.close_for_maintenance = _forbidden  # type: ignore[method-assign]
    manager.reset_connection = _forbidden  # type: ignore[method-assign]
    manager._switch_to_fresh_path = _forbidden  # type: ignore[method-assign]

    with pytest.raises(RuntimeError, match="reparse"):
        LanceDBManager.recreate_table_physical(manager)

    assert (target / "keep.txt").exists(), "junction target was deleted"
    assert db.is_junction(), "link itself must survive a refused wipe"
    assert (db / ".write_lock").exists(), "lock file must stay where it is held"


class _HeldLock:
    def __init__(self) -> None:
        self.released = 0
        self.acquired = 0

    def is_held(self) -> bool:
        return True

    def release(self) -> None:
        self.released += 1

    def acquire(self, wait: bool = True) -> None:
        self.acquired += 1


def test_recreate_keeps_lock_and_preserves_lock_file(tmp_path):
    db = tmp_path / "db"
    db.mkdir()
    (db / ".write_lock").write_text("{}", encoding="utf-8")
    table = db / "table.lance"
    table.mkdir()
    (table / "f.bin").write_text("x", encoding="utf-8")

    manager = LanceDBManager.__new__(LanceDBManager)
    manager._write_lock = threading.RLock()
    manager._db_lock = _HeldLock()
    manager._pid_lock_acquired = True
    manager.db_path = db
    manager.close_for_maintenance = lambda: None  # type: ignore[method-assign]
    manager.reset_connection = lambda: None  # type: ignore[method-assign]

    assert LanceDBManager.recreate_table_physical(manager) is True

    assert manager._db_lock.released == 0, "lock released during wipe (TOCTOU window)"
    assert (db / ".write_lock").exists(), "lock file must survive the wipe"
    assert not table.exists(), "table directory must be removed"
