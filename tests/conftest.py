"""
Root conftest.py — adds project root to sys.path so `from src.*` imports work.

⚠️ Autouse-фикстура _isolated_data_root изолирует data_root от реального
каталога пользователя для ВСЕХ тестов (аудит 2026-08-13): исторически тесты,
создающие Indexer/JobHistoryStore/CommitMemory с pytest tmp_path, писали папки
<data_root>/projects/<hash> в реальный %LOCALAPPDATA%/mscodebase — каждый
прогон создавал новую папку (pytest tmp_path уникален на запуск), итог —
>2400 папок при ~2 реальных проектах. Теперь каждая тестовая сессия пишет
в свой tmp_path, который pytest удаляет автоматически.
"""

import atexit
import os
import shutil
import sys
import tempfile
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

# ── Session data root: active before any src import or fixture ────────────────
# _isolated_data_root below is per-test, which is too late for process-global
# logging: the first setup_project_logging() binds a file handler, and the old
# handler kept writing to the path it was created with. Observed 2026-11-24:
# one suite run put 672 MagicMock lines into the real
# D:\mscodebase-data\logs\mcp_global.log. Collection and import-time calls now
# see a temp root; each test still overrides it with its own tmp_path.
SESSION_DATA_ROOT = Path(tempfile.mkdtemp(prefix="mscb-tests-data-"))
os.environ["MSCODEBASE_DATA_DIR"] = str(SESSION_DATA_ROOT)

# Git isolation (2026-12-03): тесты не должны наследовать глобальный git-config
# машины. Глобальный `core.hooksPath` (протокольные хуки) утекал в временные
# репозитории тестов и ронял `git commit` — 3 теста падали не из-за продукта,
# а из-за настройки машины. Фикстуры создают свою identity сами.
_GIT_ISOLATION_DIR = Path(tempfile.mkdtemp(prefix="mscb-tests-git-"))
_GIT_CONFIG_FILE = _GIT_ISOLATION_DIR / "gitconfig"
_GIT_CONFIG_FILE.write_text(
    "[user]\n\temail = test@example.invalid\n\tname = MSCodeBase Tests\n",
    encoding="utf-8",
)
os.environ["GIT_CONFIG_GLOBAL"] = str(_GIT_CONFIG_FILE)
os.environ["GIT_CONFIG_NOSYSTEM"] = "1"


def _cleanup_session_data_root() -> None:
    import logging

    logging.shutdown()
    shutil.rmtree(SESSION_DATA_ROOT, ignore_errors=True)
    shutil.rmtree(_GIT_ISOLATION_DIR, ignore_errors=True)


atexit.register(_cleanup_session_data_root)

# Windows: патч обязан стоять ДО спавна xdist-воркеров. execnet поднимает воркеры
# через subprocess.Popen В КОНТРОЛЛЕРЕ, до выполнения фикстур, поэтому autouse-
# фикстура ниже их уже не накрывает — каждый воркер открывал видимое окно консоли
# (замер 2026-11-15: 3 вспышки на прогон `-n auto`). Здесь патч применяется на
# импорте conftest, то есть до первого спавна.
try:  # POSIX/усечённая установка: apply() — no-op
    from src.core.silent_subprocess import apply as _apply_silent_subprocess

    _apply_silent_subprocess()
except Exception:  # noqa: BLE001 - тесты не должны падать из-за патча окна
    pass


@pytest.fixture(autouse=True)
def _no_console_windows(monkeypatch):
    """Windows: дочерние процессы тестов не создают видимых окон консоли.

    Терминальная панель Zed запускается без консоли → любой console-процесс
    без CREATE_NO_WINDOW получает собственное окно (наблюдалось: 2 окна при
    прогоне тестов). Патчим subprocess.Popen — базовый примитив: run,
    check_output, check_call, call используют его, фикстура покрывает все
    вызовы без явных creationflags. Не влияет на POSIX.
    """
    if sys.platform != "win32":
        return

    import subprocess

    _orig_popen = subprocess.Popen

    def _popen_no_window(*args, **kwargs):
        if "creationflags" not in kwargs:
            kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        return _orig_popen(*args, **kwargs)

    monkeypatch.setattr(subprocess, "Popen", _popen_no_window)


@pytest.fixture(autouse=True)
def _isolated_data_root(tmp_path: Path, monkeypatch) -> Path:
    """Изолирует data_root в pytest tmp для всех тестов (см. docstring)."""
    root = tmp_path / "mscodebase_data"
    monkeypatch.setenv("MSCODEBASE_DATA_DIR", str(root))
    return root


@pytest.fixture(autouse=True)
def _reset_consistency_tracker():
    """Сброс глобального ConsistencyTracker между тестами (синглтон).

    С Edition 2026-09-10 (fail-closed freshness gate) глобальный синглтон
    consistency-tracker живёт между тестами и может оставить STALE-состояние,
    которое блокирует intel_add_memory_node в последующих тестах. Invalidate
    до и после теста гарантирует UNKNOWN (default) для каждого теста.
    """
    from src.core.consistency import get_consistency_tracker

    get_consistency_tracker().invalidate()
    yield
    get_consistency_tracker().invalidate()


@pytest.fixture(autouse=True)
def _fusion_default(monkeypatch):
    """The suite must not depend on the shell: fusion defaults to `weights`.

    `MSCODEBASE_FUSION` is a process-global experiment switch; without this an
    exported variable makes local runs disagree with CI (found in review).
    Tests that exercise another arm set it themselves — their `monkeypatch`
    runs after this fixture, so it wins.
    """
    monkeypatch.delenv("MSCODEBASE_FUSION", raising=False)



# --- One suite per tree -------------------------------------------------------
# Observed 2026-11-14: a timed-out commit left `verify_diary -> pytest` running,
# then a second full suite started. The two competed for CPU; a test that takes
# <0.01s alone was reported at 654s, and the run looked like a hang. The OS
# releases this lock when the process dies, so a crash cannot leave it stale.

SUITE_LOCK = PROJECT_ROOT / ".pytest_cache" / "suite.lock"
_LOCK_INHERITED = "MSCB_SUITE_LOCK_INHERITED"


def _acquire_file_lock(path: Path):
    path.parent.mkdir(parents=True, exist_ok=True)
    handle = open(path, "a+b")
    try:
        handle.seek(0, os.SEEK_END)
        if handle.tell() == 0:
            handle.write(b"x")
            handle.flush()
        handle.seek(0)
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        handle.close()
        return None
    return handle


def _release_file_lock(handle) -> None:
    try:
        handle.seek(0)
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
    except OSError:
        pass
    finally:
        handle.close()


def pytest_configure(config):
    """Refuse to start a second pytest on the same checkout.

    Runs in the controller, not in a fixture: xdist executes session fixtures
    inside **every** worker, so the fixture version had N workers racing for one
    file lock — the losers called `pytest.exit(3)` and xdist reported
    `INTERNALERROR: worker crashed` (CI 2026-11-14, ubuntu + windows, 3 of 4
    workers). The controller acquires before workers spawn, and workers inherit
    the marker through the environment.

    A nested pytest spawned by a test inherits MSCB_SUITE_LOCK_INHERITED=1 and
    skips the check, so `test_bootstrap_pipeline` still works.
    """
    if os.environ.get(_LOCK_INHERITED) == "1":
        return
    if getattr(config, "workerinput", None) is not None:  # xdist worker
        return
    handle = _acquire_file_lock(SUITE_LOCK)
    if handle is None:
        pytest.exit(
            "Another pytest run already holds .pytest_cache/suite.lock. Two suites on "
            "one tree make timings meaningless and can race on shared temp data. Wait "
            "for it to finish; if no run is active, delete the file and retry.",
            returncode=3,
        )
    config._mscb_suite_lock = handle
    os.environ[_LOCK_INHERITED] = "1"


def pytest_unconfigure(config):
    handle = getattr(config, "_mscb_suite_lock", None)
    if handle is None:
        return
    os.environ.pop(_LOCK_INHERITED, None)
    _release_file_lock(handle)

# --- mcp 2.x compatibility for tests -----------------------------------------
# Тесты (и часть плагинов) импортируют `mcp.server.fastmcp.FastMCP`, которого в
# 2.x нет: класс переименован в `MCPServer`. Шим держим в одном месте, чтобы не
# править каждый тест и не ломать отступы во вложенных импортах.
try:  # pragma: no cover - зависит от установленной линии SDK
    import sys as _sys
    import types as _types

    import mcp.server.mcpserver as _mcpserver

    if "mcp.server.fastmcp" not in _sys.modules:
        _shim = _types.ModuleType("mcp.server.fastmcp")
        _shim.FastMCP = _mcpserver.MCPServer
        _sys.modules["mcp.server.fastmcp"] = _shim
except ImportError:  # mcp 1.x: настоящий модуль на месте
    pass
