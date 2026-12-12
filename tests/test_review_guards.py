"""Guards from the 2026-12-05 review / red-team round."""
from __future__ import annotations

import ast
import asyncio
import tempfile
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from src.core.artifact_paths import get_data_root
from src.core.indexing.chunk_store import get_chunks_db_path
from src.core.intelligence.jobs import job_manager
from src.core.intelligence.layer import ProjectIntelligenceLayer
from src.core.utils.grep_fallback import grep_fallback


def test_pending_job_counts_as_active_reindex():
    """A pending job already owns the table; a second full must not clear it."""
    layer = object.__new__(ProjectIntelligenceLayer)
    job_id = job_manager.create_job("full_reindex")
    try:
        layer._reindex_job_id = job_id
        assert layer.get_active_reindex_job_id() == job_id
    finally:
        job_manager.jobs.pop(job_id, None)


@pytest.mark.asyncio
async def test_trigger_reindex_dedups_a_pending_job():
    """Incremental trigger must not create a second job while one is pending."""
    layer = object.__new__(ProjectIntelligenceLayer)
    layer._reindex_lock = asyncio.Lock()
    layer._reindex_job_id = job_manager.create_job("full_reindex")
    try:
        with patch.object(
            job_manager, "create_job", side_effect=AssertionError("duplicate job")
        ):
            job_id = await layer.trigger_async_reindex(force_rebuild=False)
        assert job_id == layer._reindex_job_id
    finally:
        job_manager.jobs.pop(layer._reindex_job_id, None)


def test_explicit_root_wins_over_cwd_resolver(tmp_path, monkeypatch):
    """CWD-first resolution must not read another window's project."""
    mine = tmp_path / "mine"
    mine.mkdir()
    (mine / "target.py").write_text(
        "class NeedleGuardUnique: pass\n", encoding="utf-8"
    )
    other = tmp_path / "other"
    other.mkdir()
    (other / "decoy.py").write_text(
        "class NeedleGuardUnique: pass\n", encoding="utf-8"
    )
    monkeypatch.setattr(
        "src.core.project_resolution.resolve_project_root", lambda: str(other)
    )
    out = grep_fallback("NeedleGuardUnique", project_root=str(mine))
    assert "target.py" in out
    assert "decoy.py" not in out


@pytest.mark.asyncio
async def test_incident_grep_guard(tmp_path, monkeypatch):
    """grep lines are evidence only when the index is provably empty."""
    layer = object.__new__(ProjectIntelligenceLayer)
    layer.project_path = str(tmp_path)
    layer.store = MagicMock()
    layer.store.load_incidents.return_value = []
    indexer = MagicMock()
    indexer.chunk_store.count.return_value = 1
    layer.indexer = indexer

    calls: list[tuple[tuple, dict]] = []
    monkeypatch.setattr(
        "src.core.utils.grep_fallback.grep_fallback",
        lambda *a, **k: calls.append((a, k)) or "x.py:1: hit",
    )

    healthy = await layer.intel_analyze_incident("some failure")
    assert calls == [], "grep must not produce evidence on a healthy index"
    assert healthy["matches_found"] == 0

    indexer.chunk_store.count.return_value = 0
    empty = await layer.intel_analyze_incident("some failure")
    assert calls and calls[0][1]["project_root"] == str(tmp_path)
    assert all(m["source"] != "search_code" for m in empty["similar_incidents"])


@pytest.mark.asyncio
async def test_dense_index_suppresses_incident_grep(tmp_path, monkeypatch):
    """Dense-only project: chunk count 0, table count > 0 → no grep evidence."""
    layer = object.__new__(ProjectIntelligenceLayer)
    layer.project_path = str(tmp_path)
    layer.store = MagicMock()
    layer.store.load_incidents.return_value = []
    indexer = MagicMock()
    indexer.chunk_store.count.return_value = 0
    indexer.db_manager.table.count_rows.return_value = 5
    layer.indexer = indexer

    calls: list[tuple[tuple, dict]] = []
    monkeypatch.setattr(
        "src.core.utils.grep_fallback.grep_fallback",
        lambda *a, **k: calls.append((a, k)) or "x.py:1: hit",
    )
    result = await layer.intel_analyze_incident("dense failure")
    assert calls == [], "dense rows exist: grep lines are not evidence"
    assert result["matches_found"] == 0


def test_data_dir_expands_user_before_the_guard(monkeypatch):
    from src.core.utils import path_safety

    sibling = Path.home().parent / "Other"
    real_safe = path_safety.safe_expanduser
    monkeypatch.setenv("MSCODEBASE_DATA_DIR", "~other")
    # Patch the helper, not pathlib.Path.expanduser: the latter is also used
    # by Path.home() and would poison the pinned profile boundary.
    monkeypatch.setattr(
        path_safety,
        "safe_expanduser",
        lambda raw: sibling if str(raw) == "~other" else real_safe(raw),
    )
    with pytest.raises(ValueError, match="system directory"):
        get_data_root()


def test_legacy_data_dir_expands_user_before_guard(monkeypatch):
    from src.core.utils import path_safety

    sibling = Path.home().parent / "Other"
    real_safe = path_safety.safe_expanduser
    monkeypatch.setenv("MSCODEBASE_DATA_DIR", "")
    monkeypatch.setenv("BASE_INDEX_DIR", "~other/x")
    # Patch only the helper used by artifact_paths. Patching Path.expanduser
    # globally also breaks Path.home(), which would poison the pinned boundary.
    monkeypatch.setattr(
        path_safety,
        "safe_expanduser",
        lambda raw: sibling / "x"
        if str(raw).replace("\\", "/").startswith("~other/")
        else real_safe(raw),
    )
    with pytest.raises(ValueError, match="system directory"):
        get_data_root()


def test_chunks_db_env_expands_user_before_guard(monkeypatch):
    from src.core.utils import path_safety

    sibling = Path.home().parent / "Other"
    real_safe = path_safety.safe_expanduser
    monkeypatch.setenv("MSCODEBASE_CHUNKS_DB", "~other/c.db")
    monkeypatch.setattr(
        path_safety,
        "safe_expanduser",
        lambda raw: sibling / "c.db"
        if str(raw).replace("\\", "/").startswith("~other/")
        else real_safe(raw),
    )
    with pytest.raises(ValueError, match="system directory"):
        get_chunks_db_path(Path.home() / "projects" / "x")


def test_data_dir_env_cannot_point_into_system_root(monkeypatch):
    """Same guard class as chunks.db: env must not redirect into a system root."""
    monkeypatch.setenv("MSCODEBASE_DATA_DIR", tempfile.gettempdir())
    with pytest.raises(ValueError, match="system directory"):
        get_data_root()


def test_both_reindex_routes_share_one_lock():
    """Incremental must not bypass the lock held during a full's table clear."""
    src = (Path(__file__).resolve().parent.parent / "src/core/intelligence/tools_reg.py")
    tree = ast.parse(src.read_text(encoding="utf-8"))
    fn = next(
        n for n in ast.walk(tree)
        if isinstance(n, ast.AsyncFunctionDef) and n.name == "trigger_reindex"
    )
    body = ast.get_source_segment(src.read_text(encoding="utf-8"), fn) or ""
    lock_pos = body.index("async with trigger_lock:")
    assert lock_pos < body.index('if mode == "full":')
    assert lock_pos < body.index("else:")
    assert "force_rebuild=False" in body


def test_reset_index_refuses_under_active_job():
    """Static guard: reset must take the shared lock and reject a live job."""
    src = (Path(__file__).resolve().parent.parent / "src/core/intelligence/tools_reg.py")
    text = src.read_text(encoding="utf-8")
    tree = ast.parse(text)
    fn = next(
        n for n in ast.walk(tree)
        if isinstance(n, ast.AsyncFunctionDef) and n.name == "reset_index"
    )
    body = ast.get_source_segment(text, fn) or ""
    assert "async with trigger_lock:" in body
    assert "get_active_reindex_job_id" in body
    assert body.index("async with trigger_lock:") < body.index("recreate_table_physical")
    # The job must be created INSIDE the same section, otherwise a concurrent
    # trigger claims it after the wipe and the requested rebuild is lost (D4).
    lock_node = next(
        n for n in ast.walk(fn)
        if isinstance(n, ast.AsyncWith)
        and any(
            isinstance(item.context_expr, ast.Name)
            and item.context_expr.id == "trigger_lock"
            for item in n.items
        )
    )
    creates_job = any(
        isinstance(n, ast.Await)
        and isinstance(n.value, ast.Call)
        and isinstance(n.value.func, ast.Attribute)
        and n.value.func.attr == "trigger_async_reindex"
        for n in ast.walk(lock_node)
    )
    assert creates_job, "job creation must be INSIDE the lock section (D4)"


def test_chunks_db_env_cannot_point_into_system_root(tmp_path, monkeypatch):
    """The env override must not bypass the system-root guard."""
    # The temp ROOT itself is an exact forbidden root (not a project inside it).
    monkeypatch.setenv("MSCODEBASE_CHUNKS_DB", tempfile.gettempdir())
    with pytest.raises(ValueError, match="system directory"):
        get_chunks_db_path(tmp_path)
