"""P0-1 / C10: запись в индекс запрещена без PID-lock.

Аудит 2026-12-03 показал: `notify_change` писал в общий индекс из процесса,
который сам считал себя read-only. Контракт `LanceDBManager.ensure_write_permission()`
— единственная точка, через которую обязана проходить запись.

Ревью 2026-12-03: источник истины — сам lock (`is_held()`), а не кеш-флаг
`_pid_lock_acquired`: `tools_reg` отпускает lock, не сбрасывая флаг.
"""
from __future__ import annotations

import pytest

from src.core.error_handler import DatabaseLockedError
from src.core.indexing.db_manager import LanceDBManager


class _FakeLock:
    """Минимальная замена DatabaseLock: acquire(wait=...) + is_held()."""

    def __init__(self, fail: bool, held: bool = False):
        self.fail = fail
        self.held = held
        self.calls: list[bool] = []

    def is_held(self) -> bool:
        return self.held

    def acquire(self, wait: bool = True) -> None:
        self.calls.append(wait)
        if self.fail:
            raise RuntimeError("PID lock held by healthy pid=123")
        self.held = True


def _manager(fail: bool, held: bool = False) -> LanceDBManager:
    manager = LanceDBManager.__new__(LanceDBManager)  # без init/LanceDB
    manager._pid_lock_acquired = held
    manager._db_lock = _FakeLock(fail, held=held)
    return manager


def test_refuses_when_lock_is_held_by_another_process():
    manager = _manager(fail=True)
    with pytest.raises(DatabaseLockedError):
        manager.ensure_write_permission(wait=False)
    assert manager._db_lock.calls == [False], "read-only путь не должен ждать 8с"


def test_acquires_when_lock_is_free():
    manager = _manager(fail=False)
    manager.ensure_write_permission(wait=False)
    assert manager._db_lock.calls == [False]
    assert manager._db_lock.held is True


def test_noop_when_lock_already_held_by_this_process():
    manager = _manager(fail=True, held=True)  # была бы ошибка при acquire
    manager.ensure_write_permission(wait=False)
    assert manager._db_lock.calls == []


def test_stale_flag_without_lock_is_not_trusted():
    """Флаг True, а lock не удерживается — запись обязана спросить lock."""
    manager = _manager(fail=True, held=False)
    manager._pid_lock_acquired = True
    with pytest.raises(DatabaseLockedError):
        manager.ensure_write_permission(wait=False)
