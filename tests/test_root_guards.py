"""Guard: системный каталог не становится «проектом» и не получает `.mscodebase`.

Живой инцидент 2026-11-15: хост запустил MCP-сервер с cwd=`C:\\Windows` и
`PROJECT_PATH='${workspaceRoot}'` (неразвёрнутый плейсхолдер). Резолвер откатился
на cwd, автоиндексация пошла по `C:\\Windows`, и в каталоге ОС появилась
`chunks.db` на 105 МБ (10 264 чанка системных файлов).

Тесты платформо-зависимые: на Windows проверяются `C:\\Windows`/`Program Files`,
на POSIX — `/usr`, `/etc`, `/home`. Обе линии гоняются в CI (ubuntu + windows).
"""
from __future__ import annotations

import logging
import os
import sys
from pathlib import Path

import pytest

from src.core.indexing.chunk_store import get_chunks_db_path
from src.core.project_resolution import (
    _forbidden_roots,
    _reject_self_index_target,
    _try_resolve_path_env,
    is_forbidden_root,
    is_project_root,
    resolve_project_root,
)
from src.core.utils import path_safety

IS_WINDOWS = sys.platform == "win32"

if IS_WINDOWS:
    SYSTEM_ROOT = Path(os.environ.get("SystemRoot") or os.environ.get("windir") or r"C:\Windows")
    SYSTEM_CHILDREN = [SYSTEM_ROOT, SYSTEM_ROOT / "System32"]
else:
    SYSTEM_ROOT = Path("/usr")
    SYSTEM_CHILDREN = [Path("/usr"), Path("/usr/lib"), Path("/etc")]


def _existing_dir(path: Path) -> bool:
    return path.is_dir()


# ── is_forbidden_root ───────────────────────────────────────────────────────


def test_system_roots_are_forbidden():
    for path in SYSTEM_CHILDREN:
        if _existing_dir(path):
            assert is_forbidden_root(path) is True, f"{path} должен считаться системным"


def test_profile_root_is_forbidden():
    assert is_forbidden_root(Path.home()) is True


def test_parent_of_home_is_forbidden():
    """`C:\\Users` / `/home` — контейнер чужих профилей, не проект."""
    parent = Path.home().parent
    if parent != parent.parent:  # не корень диска (он запрещён и так)
        assert is_forbidden_root(parent) is True


@pytest.mark.parametrize("name", ["Public", "Default", "other", "USERS-OTHER"])
def test_sibling_profile_root_is_forbidden(name: str):
    """Direct siblings of home (`C:/Users/<public>`, home-parent/other) are not projects."""
    parent = Path.home().parent
    if parent == parent.parent:
        pytest.skip("home lives directly under the drive root: no profile container")
    assert is_forbidden_root(parent / name) is True


@pytest.mark.skipif(not IS_WINDOWS, reason="UNC roots are Windows-only")
@pytest.mark.parametrize(
    "candidate",
    [
        "\\\\server\\share\\project",
        "\\\\?\\UNC\\server\\share\\project",
        "\\\\?\\unc\\server\\share\\project",
        "\\\\.\\UNC\\server\\share\\project",
        "//server/share/project",
        "//?/UNC/server/share/project",
    ],
)
def test_unc_root_is_forbidden(candidate: str):
    assert is_forbidden_root(candidate) is True


@pytest.mark.asyncio
@pytest.mark.skipif(not IS_WINDOWS, reason="UNC roots are Windows-only")
async def test_grep_code_rejects_unc_root():
    from unittest.mock import MagicMock

    from src.mcp.tools.grep_tool import GrepCodeTool

    out = await GrepCodeTool(MagicMock()).execute(
        query="def target", project_root="\\\\server\\share\\project"
    )
    assert "запрещён" in out


def test_fail_closed_when_home_cannot_be_computed(monkeypatch):
    def _boom(cls):
        raise RuntimeError("home unavailable")

    monkeypatch.setattr(path_safety, "_HOME_BOUNDARY", None)
    monkeypatch.setattr(path_safety.Path, "home", classmethod(_boom))
    assert is_forbidden_root(Path("/some/project")) is True


@pytest.mark.skipif(not IS_WINDOWS, reason="TEMP/TMP are Windows home sources")
def test_temp_boundary_is_pinned_against_env_shift(monkeypatch):
    import tempfile

    old_temp = Path(tempfile.gettempdir()).resolve()
    monkeypatch.setattr(path_safety, "_HOME_BOUNDARY", None)
    assert is_forbidden_root(old_temp) is True  # pins TEMP for this process
    # tempfile.gettempdir() caches env internally; replace the getter itself.
    monkeypatch.setattr(
        path_safety.tempfile,
        "gettempdir",
        lambda: str(Path.home().parent / "Public"),
    )
    assert is_forbidden_root(old_temp) is True


@pytest.mark.skipif(not IS_WINDOWS, reason="USERPROFILE is a Windows home source")
def test_profile_boundary_is_pinned_against_env_shift(monkeypatch):
    parent = Path.home().parent
    if parent == parent.parent:
        pytest.skip("home lives directly under the drive root")
    shifted = parent / "Public"
    other = parent / "Other"
    monkeypatch.setattr(path_safety, "_HOME_BOUNDARY", None)
    assert is_forbidden_root(shifted) is True  # pins the boundary for this process
    monkeypatch.setenv("USERPROFILE", str(shifted / "fake"))
    monkeypatch.setenv("HOMEPATH", str(shifted / "fake"))
    # `shifted` itself would become the exact home after an env shift; the
    # real regression is that a DIFFERENT sibling stops being forbidden.
    assert is_forbidden_root(other) is True


@pytest.mark.skipif(not IS_WINDOWS, reason="Win32 device namespace is Windows-only")
def test_device_path_sibling_is_forbidden():
    parent = Path.home().parent
    if parent == parent.parent:
        pytest.skip("home lives directly under the drive root")
    assert is_forbidden_root(Path("\\\\?\\" + str(parent / "Public"))) is True


def test_system_artifacts_delegates_to_shared_root_guard(monkeypatch):
    """4 tool call-sites use SystemArtifacts; it must reject a foreign root."""
    from src.core.system_artifacts import SystemArtifacts

    container = Path.home().parent
    if container == container.parent:
        pytest.skip("home lives directly under the drive root")
    monkeypatch.setattr(path_safety, "_HOME_BOUNDARY", None)
    monkeypatch.setattr(path_safety.Path, "home", classmethod(lambda cls: container / "me"))
    assert SystemArtifacts.is_system_path(container / "other" / "project") is True


def test_deep_path_under_sibling_profile_is_forbidden():
    parent = Path.home().parent
    if parent == parent.parent:
        pytest.skip("home lives directly under the drive root")
    assert is_forbidden_root(parent / "Public" / "project") is True


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX home layout")
def test_root_level_home_rejects_foreign_profile_container(monkeypatch):
    """With home=/root, a sibling in the home container is another profile."""
    monkeypatch.setattr(path_safety, "_HOME_BOUNDARY", None)
    monkeypatch.setattr(path_safety.Path, "home", classmethod(lambda cls: Path("/root")))
    assert is_forbidden_root(Path("/" + "home" + "/other")) is True
    assert is_forbidden_root(Path("/work/project")) is False


def test_temp_root_is_forbidden():
    import tempfile

    assert is_forbidden_root(Path(tempfile.gettempdir())) is True


def test_safe_expanduser_wraps_runtime_error(monkeypatch):
    def _boom(cls):
        raise RuntimeError("home unavailable")

    monkeypatch.setattr(path_safety.Path, "expanduser", classmethod(_boom))
    with pytest.raises(ValueError, match="cannot expand user path"):
        path_safety.safe_expanduser("~other/project")


def test_explicit_project_path_cannot_be_system_root():
    system = Path(os.environ.get("SystemRoot") or "/usr")
    assert (
        _try_resolve_path_env(
            str(system), "MSCODEBASE_PROJECT_PATH", trust_self_index=True
        )
        is None
    )


def test_clean_refuses_foreign_root():
    import install

    # Use an EXISTING system directory: _clean_refusal returns "" for paths
    # that are not present, so a made-up home/Public path would pass on POSIX CI.
    system = Path(os.environ.get("SystemRoot") or "/usr")
    assert install._clean_refusal(system) == "system or foreign root"


def test_trusted_roots_skip_foreign_profiles(monkeypatch):
    import src.core.trust_boundary as tb

    parent = Path.home().parent
    if parent == parent.parent:
        pytest.skip("home lives directly under the drive root")
    monkeypatch.setenv("MSCODEBASE_TRUSTED_ROOTS", str(parent / "Public"))
    assert tb._trusted_roots() == []


def test_unknown_trust_level_is_untrusted(monkeypatch):
    import src.core.trust_boundary as tb

    monkeypatch.setattr(tb, "classify", lambda *_a, **_k: tb.TrustLevel.UNKNOWN)
    assert tb.is_untrusted(Path("/some/root")) is True


def test_doctor_cli_refuses_forbidden_data_root(monkeypatch, capsys):
    import install

    system = Path(os.environ.get("SystemRoot") or "/usr")
    monkeypatch.setenv("MSCODEBASE_DATA_DIR", str(system))
    assert install._doctor_cli(["--doctor", "--json"]) == 2
    assert "refusing" in capsys.readouterr().err


def test_install_root_refusal_accepts_legit_path(monkeypatch):
    import install

    monkeypatch.setenv(
        "MSCODEBASE_INSTALL_ROOT", str(Path.home() / "projects" / "installed")
    )
    assert install.install_root_refusal() == ""


def test_install_root_refuses_foreign_root(monkeypatch):
    import install

    system = Path(os.environ.get("SystemRoot") or "/usr")
    monkeypatch.setenv("MSCODEBASE_INSTALL_ROOT", str(system))
    assert install.install_root_refusal() == "system or foreign root"


def test_install_root_refuses_tilde_other(monkeypatch):
    if not IS_WINDOWS:
        pytest.skip("~user needs a real second profile on POSIX")
    import install

    monkeypatch.setenv("MSCODEBASE_INSTALL_ROOT", "~other")
    assert install.install_root_refusal() == "system or foreign root"


def test_ext_root_env_cannot_be_delete_target(monkeypatch):
    import src.core.intelligence.tools_reg as tr

    system = Path(os.environ.get("SystemRoot") or "/usr")
    monkeypatch.setenv("_ext_root", str(system))
    assert tr._ext_root_indices_from_env() is None


def test_ext_root_env_accepts_legit_path(monkeypatch):
    import src.core.intelligence.tools_reg as tr

    legit = Path.home() / "projects" / "installed"
    monkeypatch.setenv("_ext_root", str(legit))
    assert tr._ext_root_indices_from_env() == legit / ".codebase_indices"


def test_main_refuses_before_any_mode(monkeypatch, capsys):
    """A refusal must win even over --help, before any step can write."""
    import install

    monkeypatch.setattr(install, "install_root_refusal", lambda: "boom")
    monkeypatch.setattr(sys, "argv", ["install.py", "--help"])
    assert install.main() == 2
    assert "boom" in capsys.readouterr().err


def test_project_inside_home_is_allowed():
    """`~/projects/x` — нормальный проект; режем только сам `~`."""
    assert is_forbidden_root(Path.home() / "projects" / "demo") is False


def test_project_inside_home_or_temp_is_allowed(tmp_path: Path):
    """Проект под `~` или `%TEMP%` — норма (pytest сам живёт в temp)."""
    assert is_forbidden_root(tmp_path) is False


def test_posix_roots_are_in_the_forbidden_set():
    """Состав набора проверяется на любой платформе (CI: ubuntu + windows)."""
    listed = {p.as_posix() for p in _forbidden_roots()}
    assert "/usr" in listed and "/etc" in listed


def test_filesystem_root_is_forbidden():
    assert is_forbidden_root(Path(Path.cwd().anchor)) is True


def test_project_directory_is_not_forbidden(tmp_path: Path):
    (tmp_path / ".git").mkdir()
    assert is_forbidden_root(tmp_path) is False


def test_nonexistent_path_is_not_forbidden(tmp_path: Path):
    assert is_forbidden_root(tmp_path / "no" / "such" / "dir") is False


# ── is_project_root ─────────────────────────────────────────────────────────


@pytest.mark.parametrize("marker", [".git", "pyproject.toml", "package.json", "Cargo.toml"])
def test_marker_makes_a_project(tmp_path: Path, marker: str):
    target = tmp_path / marker
    if marker.startswith("."):
        target.mkdir()
    else:
        target.write_text("{}", encoding="utf-8")
    assert is_project_root(tmp_path) is True


def test_glob_marker_makes_a_project(tmp_path: Path):
    (tmp_path / "App.sln").write_text("", encoding="utf-8")
    assert is_project_root(tmp_path) is True


def test_empty_directory_is_not_a_project(tmp_path: Path):
    assert is_project_root(tmp_path) is False


def test_directory_with_code_files_is_a_project(tmp_path: Path):
    """Папка со скриптами без VCS — тоже проект (иначе ломается автоиндексация)."""
    (tmp_path / "index.html").write_text("<html></html>", encoding="utf-8")
    assert is_project_root(tmp_path) is True


def _make_chunks_db(path: Path, rows: int, *, keep_open: bool = False):
    """Настоящая chunks.db с N чанками. keep_open=True оставляет WAL незакрытым."""
    import sqlite3

    path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(path)
    con.execute("pragma journal_mode=wal")
    con.execute("create table chunks (id integer primary key, file_path text, text text)")
    con.executemany(
        "insert into chunks (file_path, text) values (?, ?)",
        [(f"src/m{i}.py", f"def fn_{i}(): pass") for i in range(rows)],
    )
    con.commit()
    if keep_open:
        return con
    con.close()
    return None


def test_previously_indexed_directory_is_a_project(tmp_path: Path):
    """Если человек уже индексировал каталог (в chunks.db есть данные), это проект."""
    _make_chunks_db(tmp_path / ".mscodebase" / "chunks.db", 5)
    assert is_project_root(tmp_path) is True


def test_live_index_in_wal_counts_as_a_project(tmp_path: Path):
    """Живой индекс: данные в `chunks.db-wal`, основной файл — 4096 b.

    Замер ревью 2026-11-16: 40 чанков при открытом соединении давали db 4096 b,
    и каталог переставал считаться проектом, хотя индекс реально есть.
    """
    con = _make_chunks_db(tmp_path / ".mscodebase" / "chunks.db", 40, keep_open=True)
    try:
        db = tmp_path / ".mscodebase" / "chunks.db"
        wal = tmp_path / ".mscodebase" / "chunks.db-wal"
        assert db.stat().st_size <= 8192, "условия теста: основной файл ещё пустой"
        assert wal.exists() and wal.stat().st_size > 0, "условия теста: данные в WAL"
        assert is_project_root(tmp_path) is True
    finally:
        con.close()


def test_empty_closed_index_does_not_make_a_project(tmp_path: Path):
    """Пустая (0 чанков) chunks.db — след запуска, а не признак проекта."""
    _make_chunks_db(tmp_path / ".mscodebase" / "chunks.db", 0)
    assert is_project_root(tmp_path) is False


def test_garbage_chunks_file_is_not_an_index(tmp_path: Path):
    """Мусорный файл нужного размера — не индекс (ревью 2026-11-16)."""
    (tmp_path / ".mscodebase").mkdir()
    (tmp_path / ".mscodebase" / "chunks.db").write_bytes(b"\0" * 32768)
    assert is_project_root(tmp_path) is False


def test_garbage_chunks_file_with_wal_is_not_an_index(tmp_path: Path):
    (tmp_path / ".mscodebase").mkdir()
    (tmp_path / ".mscodebase" / "chunks.db").write_bytes(b"\0" * 4096)
    (tmp_path / ".mscodebase" / "chunks.db-wal").write_bytes(b"\0" * 16384)
    assert is_project_root(tmp_path) is False


def _write_fake_sqlite(path: Path, size: int) -> None:
    """Файл с настоящим заголовком SQLite и заданным размером."""
    path.parent.mkdir(parents=True, exist_ok=True)
    header = b"SQLite format 3\x00"
    path.write_bytes(header + b"\0" * (size - len(header)))


def test_garbage_graph_file_is_not_an_index(tmp_path, monkeypatch):
    """Мусорный graph.db (без заголовка SQLite) проектом не делает."""
    from src.core import artifact_paths

    project = tmp_path / "proj"
    project.mkdir()
    data_root = tmp_path / "data"
    monkeypatch.setattr(artifact_paths, "get_data_root", lambda: data_root)
    graph_dir = artifact_paths._compute_project_dir(project)
    graph_dir.mkdir(parents=True)
    (graph_dir / "graph.db").write_bytes(b"\0" * 16384)

    assert is_project_root(project) is False


def test_index_with_only_a_symbol_graph_is_a_project(tmp_path, monkeypatch):
    """Проект может иметь только канонический graph.db (вне каталога проекта)."""
    from src.core import artifact_paths

    project = tmp_path / "proj"
    project.mkdir()
    data_root = tmp_path / "data"
    monkeypatch.setattr(artifact_paths, "get_data_root", lambda: data_root)

    graph_dir = artifact_paths._compute_project_dir(project)
    graph_dir.mkdir(parents=True)
    _write_fake_sqlite(graph_dir / "graph.db", 16384)

    assert is_project_root(project) is True


def test_tiny_graph_file_does_not_make_a_project(tmp_path, monkeypatch):
    """Пустая graph.db (4 КБ) — не признак проекта."""
    from src.core import artifact_paths

    project = tmp_path / "proj"
    project.mkdir()
    data_root = tmp_path / "data"
    monkeypatch.setattr(artifact_paths, "get_data_root", lambda: data_root)
    graph_dir = artifact_paths._compute_project_dir(project)
    graph_dir.mkdir(parents=True)
    _write_fake_sqlite(graph_dir / "graph.db", 4096)

    assert is_project_root(project) is False



def test_directory_with_only_documents_is_not_a_project(tmp_path: Path):
    (tmp_path / "notes.txt").write_text("x", encoding="utf-8")
    (tmp_path / "photo.jpg").write_bytes(b"\xff\xd8")
    assert is_project_root(tmp_path) is False


# ── resolve_project_root ────────────────────────────────────────────────────


def test_cwd_in_a_system_directory_is_not_used(monkeypatch):
    """Сервер, поднятый с cwd=C:\\Windows (или /usr), не должен брать его как проект."""
    monkeypatch.chdir(SYSTEM_ROOT)
    monkeypatch.delenv("MSCODEBASE_PROJECT_PATH", raising=False)
    monkeypatch.delenv("PROJECT_PATH", raising=False)

    resolved = resolve_project_root()

    assert not is_forbidden_root(resolved), f"resolve_project_root вернул {resolved}"


def test_explicit_project_root_in_a_system_directory_is_ignored(monkeypatch):
    """Явный аргумент инструмента — не повод индексировать ОС."""
    monkeypatch.delenv("MSCODEBASE_PROJECT_PATH", raising=False)
    monkeypatch.delenv("PROJECT_PATH", raising=False)
    resolved = resolve_project_root(provided=str(SYSTEM_ROOT))
    assert not is_forbidden_root(resolved)


def _clear_project_env(monkeypatch):
    for name in (
        "MSCODEBASE_PROJECT_PATH",
        "PROJECT_PATH",
        "ZED_WORKTREE_ROOT",
        "MSCODEBASE_ALLOW_SELF_INDEX",
    ):
        monkeypatch.delenv(name, raising=False)


def _fake_zed_db(system: Path, *, active: bool):
    import json
    import sqlite3

    con = sqlite3.connect(":memory:")
    con.execute("CREATE TABLE scoped_kv_store (key TEXT, value TEXT, namespace TEXT)")
    con.execute("CREATE TABLE workspaces (workspace_id TEXT, paths TEXT, timestamp TEXT)")
    if active:
        state = json.dumps({"active_workspace_id": "ws-system"})
        con.execute(
            "INSERT INTO scoped_kv_store VALUES (?, ?, ?)",
            ("state", state, "multi_workspace_state"),
        )
    con.execute(
        "INSERT INTO workspaces VALUES (?, ?, ?)",
        ("ws-system", str(system), "2026-01-01"),
    )
    con.commit()
    return con


def test_zed_literal_cannot_register_system_root(monkeypatch):
    _clear_project_env(monkeypatch)
    monkeypatch.setenv("ZED_WORKTREE_ROOT", str(SYSTEM_ROOT))
    assert _try_resolve_path_env("$ZED_WORKTREE_ROOT", "PROJECT_PATH") is None


def test_active_workspace_cannot_register_system_root(monkeypatch):
    import src.core.project_resolution as pr

    _clear_project_env(monkeypatch)
    monkeypatch.setattr(
        pr, "_get_sqlite_connection", lambda: _fake_zed_db(SYSTEM_ROOT, active=True)
    )
    assert not is_forbidden_root(resolve_project_root())


def test_zed_db_cannot_register_system_root(monkeypatch):
    import src.core.project_resolution as pr

    _clear_project_env(monkeypatch)
    monkeypatch.setattr(
        pr, "_get_sqlite_connection", lambda: _fake_zed_db(SYSTEM_ROOT, active=False)
    )
    assert not is_forbidden_root(resolve_project_root())


def test_zed_worktree_env_cannot_register_system_root(monkeypatch):
    import src.core.project_resolution as pr

    _clear_project_env(monkeypatch)
    # Empty DB so the check reaches the ZED_WORKTREE_ROOT branch (step 6).
    monkeypatch.setattr(pr, "_get_sqlite_connection", lambda: None)
    monkeypatch.setenv("ZED_WORKTREE_ROOT", str(SYSTEM_ROOT))
    assert not is_forbidden_root(resolve_project_root())


def test_ext_root_from_pythonpath_cannot_be_project(monkeypatch):
    import src.core.project_resolution as pr

    monkeypatch.setenv("PYTHONPATH", str(SYSTEM_ROOT) + os.pathsep + str(Path.home()))
    resolved = pr._resolve_ext_root()
    assert not is_forbidden_root(resolved)
    assert resolved != SYSTEM_ROOT


def test_telemetry_root_uses_safe_ext_root(monkeypatch):
    """The write target in server_factory is derived from the guarded ext_root."""
    import src.core.project_resolution as pr

    monkeypatch.setenv("PYTHONPATH", str(SYSTEM_ROOT) + os.pathsep + str(Path.home()))
    metrics = pr._resolve_ext_root() / "telemetry" / "tool_metrics.json"
    assert not is_forbidden_root(metrics.parent.parent)


def test_ext_root_invalid_pythonpath_falls_back(monkeypatch):
    """A bad PYTHONPATH must be a warning + fallback, not an import crash."""
    import src.core.project_resolution as pr

    def _boom(_self, *_a, **_k):
        raise ValueError("invalid path")

    monkeypatch.setattr(pr.Path, "resolve", _boom)
    monkeypatch.setenv("PYTHONPATH", str(SYSTEM_ROOT))
    expected = Path(pr.__file__).absolute().parent.parent.parent
    assert pr._resolve_ext_root() == expected


def test_active_workspace_on_a_system_directory_is_rejected():
    """Даже «явный» источник не делает проект из каталога ОС."""
    assert _reject_self_index_target(SYSTEM_ROOT, source="ACTIVE_WORKSPACE") is True


def test_unresolved_placeholder_is_ignored_with_a_warning(caplog):
    with caplog.at_level(logging.WARNING, logger="mscodebase_server.project_resolution"):
        assert _try_resolve_path_env("${workspaceRoot}", "PROJECT_PATH") is None
    assert any("плейсхолдер" in r.getMessage() for r in caplog.records)


# ── get_chunks_db_path ──────────────────────────────────────────────────────


def test_chunks_db_is_refused_under_a_system_directory():
    with pytest.raises(ValueError, match="system directory"):
        get_chunks_db_path(SYSTEM_ROOT)


def test_chunks_db_lives_in_the_project(tmp_path: Path, monkeypatch):
    monkeypatch.delenv("MSCODEBASE_CHUNKS_DB", raising=False)
    assert get_chunks_db_path(tmp_path) == (tmp_path / ".mscodebase" / "chunks.db")


def test_chunks_db_env_override_wins(tmp_path: Path, monkeypatch):
    explicit = tmp_path / "custom.db"
    monkeypatch.setenv("MSCODEBASE_CHUNKS_DB", str(explicit))
    assert get_chunks_db_path(SYSTEM_ROOT) == explicit


# ── автоиндексация ──────────────────────────────────────────────────────────


class _FakeIndexer:
    def __init__(self, path: Path) -> None:
        self.project_path = path
        self.indexed: list[Path] = []

    def get_status(self) -> dict:
        return {"total_chunks": 0}

    def index_project(self, path: Path) -> int:  # pragma: no cover - не должен зваться
        self.indexed.append(path)
        return 1


@pytest.mark.asyncio
async def test_auto_index_skips_a_directory_without_project_markers(tmp_path: Path, monkeypatch, caplog):
    from src.mcp import server_factory

    indexer = _FakeIndexer(tmp_path)
    monkeypatch.setattr(
        "src.mcp.tools.base.resolve_indexer_for_request", lambda services: indexer
    )

    with caplog.at_level(logging.WARNING, logger="mscodebase_server"):
        await server_factory._delayed_auto_index(services=object())

    assert indexer.indexed == [], "автоиндексация пошла по каталогу без маркеров проекта"
    assert any("нет маркеров проекта" in r.getMessage() for r in caplog.records)


@pytest.mark.asyncio
async def test_auto_index_runs_for_a_real_project(tmp_path: Path, monkeypatch):
    from src.mcp import server_factory

    (tmp_path / ".git").mkdir()
    (tmp_path / "pyproject.toml").write_text("", encoding="utf-8")
    indexer = _FakeIndexer(tmp_path)
    monkeypatch.setattr(
        "src.mcp.tools.base.resolve_indexer_for_request", lambda services: indexer
    )

    class _Services:
        def resolve(self, _key):
            return None

    await server_factory._delayed_auto_index(services=_Services())

    assert indexer.indexed == [tmp_path], "маркеры проекта есть, автоиндексация обязана пройти"
