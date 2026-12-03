"""P1-4 / C13-3: канал истории должен начинаться с HEAD.

Контракт `CommitMemory.fetch_commits` — старые→новые (на этом стоят его тесты),
поэтому проверяем два уровня:
  * хранилище: последний элемент = HEAD;
  * канал (`_newest_first`): первый элемент = HEAD.

Аудит 2026-12-03: `codebase(action="git")` отдавал `4fbd0021`, HEAD был
`005e2d67` — 313 коммитов разницы, потому что инструмент брал начало окна.
"""
from __future__ import annotations

import os
import subprocess

import pytest

from src.core.commit_memory import CommitMemory
from src.mcp.tools.git_tools import _newest_first

GIT_ENV = {
    "GIT_AUTHOR_NAME": "audit",
    "GIT_AUTHOR_EMAIL": "audit@example.invalid",
    "GIT_COMMITTER_NAME": "audit",
    "GIT_COMMITTER_EMAIL": "audit@example.invalid",
    "GIT_CONFIG_NOSYSTEM": "1",
}


def _git(repo, *args: str) -> str:
    env = {**os.environ, **GIT_ENV}
    out = subprocess.run(
        ["git", *args], cwd=str(repo), check=True, capture_output=True,
        text=True, env=env,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    return out.stdout.strip()


@pytest.fixture
def repo(tmp_path):
    path = tmp_path / "repo"
    path.mkdir()
    _git(path, "init", "-q")
    for i in range(3):
        (path / f"f{i}.txt").write_text(str(i), encoding="utf-8")
        _git(path, "add", ".")
        _git(path, "commit", "-q", "-m", f"commit {i}")
    return path


def test_storage_keeps_oldest_first_newest_last(repo, tmp_path):
    memory = CommitMemory(repo, cache_dir=tmp_path / "cache")
    commits = memory.fetch_commits(limit=10)
    head = _git(repo, "rev-parse", "HEAD")
    assert commits, "reflog parsed to an empty list"
    assert commits[-1]["hash"] == head, "newest commit must be last"


def test_channel_puts_head_first(repo, tmp_path):
    memory = CommitMemory(repo, cache_dir=tmp_path / "cache")
    memory.fetch_commits(limit=10)
    head = _git(repo, "rev-parse", "HEAD")
    shown = _newest_first(memory._commits, 10)
    assert shown[0]["hash"] == head, f"channel starts at {shown[0]['hash'][:8]}"


def test_is_stale_false_right_after_fetch(repo, tmp_path):
    memory = CommitMemory(repo, cache_dir=tmp_path / "cache")
    memory.fetch_commits(limit=10)
    assert memory.is_stale() is False


def test_is_stale_true_after_a_new_commit(repo, tmp_path):
    memory = CommitMemory(repo, cache_dir=tmp_path / "cache")
    memory.fetch_commits(limit=10)
    (repo / "new.txt").write_text("x", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "new one")
    assert memory.is_stale() is True


def test_missing_reflog_clears_cached_history(repo, tmp_path):
    """F1 (ревью): нечитаемый reflog не должен оставлять старую верхушку."""
    memory = CommitMemory(repo, cache_dir=tmp_path / "cache-f1")
    memory.fetch_commits(limit=10)
    assert memory._commits

    (repo / ".git" / "logs" / "HEAD").unlink()

    assert memory.fetch_commits(limit=10) == []
    assert memory._commits == []
    assert memory.is_stale() is True


def test_head_back_to_older_commit_stays_current(repo, tmp_path):
    """Ревью #5: `git checkout HEAD~1` — HEAD смотрит на старый коммит.

    Дедуп по первому вхождению оставлял `_commits[-1]` на прежней верхушке:
    канал показывал её, а `is_stale()` становился вечно True.
    """
    _git(repo, "checkout", "-q", "HEAD~1")
    head = _git(repo, "rev-parse", "HEAD")

    memory = CommitMemory(repo, cache_dir=tmp_path / "cache-back")
    memory.fetch_commits(limit=10)

    assert memory._commits[-1]["hash"] == head
    assert memory.is_stale() is False


def test_fetch_commits_in_linked_worktree(repo, tmp_path):
    """Blocker ревью 2026-12-03: в worktree объекты лежат в common-каталоге.

    `.git` там — файл `gitdir: .../worktrees/<name>`, рядом `commondir = ../..`;
    без разбора `commondir` reflog/объекты не находятся и история пустая.
    """
    worktree = tmp_path / "wt"
    _git(repo, "worktree", "add", "-q", str(worktree), "HEAD")
    head = _git(worktree, "rev-parse", "HEAD")

    memory = CommitMemory(worktree, cache_dir=tmp_path / "cache-wt")
    commits = memory.fetch_commits(limit=10)

    assert commits, "worktree history resolved to an empty list"
    assert commits[-1]["hash"] == head
    assert memory.is_stale() is False
