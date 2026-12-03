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
import sys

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


@pytest.mark.skipif(sys.platform != "win32", reason="UNC guard is Windows-only")
def test_unc_gitdir_is_ignored(tmp_path):
    """Ревью: UNC `gitdir:` не должен уводить чтение в сеть (SMB)."""
    proj = tmp_path / "proj"
    proj.mkdir()
    (proj / ".git").write_text(
        "gitdir: \\\\host\\share\\repo\\.git\\worktrees\\x\n", encoding="utf-8"
    )

    memory = CommitMemory(proj, cache_dir=tmp_path / "cache-unc")
    admin, common = memory._git_dirs()

    assert admin == proj / ".git"
    assert common == proj / ".git"
    assert memory.current_head() == ""


@pytest.mark.skipif(sys.platform != "win32", reason="UNC guard is Windows-only")
def test_commondir_unc_is_ignored(tmp_path):
    """Red-team: `commondir` — тот же сетевой sink, что и `gitdir:`."""
    proj = tmp_path / "proj"
    git_dir = proj / ".git"
    git_dir.mkdir(parents=True)
    (git_dir / "commondir").write_text("\\\\host\\share\\repo\n", encoding="utf-8")

    memory = CommitMemory(proj, cache_dir=tmp_path / "cache-commondir")
    admin, common = memory._git_dirs()

    assert admin == git_dir
    assert common == git_dir


@pytest.mark.skipif(sys.platform != "win32", reason="UNC guard is Windows-only")
def test_unc_after_resolve_is_ignored_for_gitdir(tmp_path, monkeypatch):
    """M4 (red-team): проверка после `resolve()` — junction уводит в UNC."""
    import pathlib

    proj = tmp_path / "proj"
    proj.mkdir()
    (proj / ".git").write_text("gitdir: subdir\n", encoding="utf-8")

    real_resolve = pathlib.Path.resolve

    def fake_resolve(self, *args, **kwargs):
        if self.name == "subdir":
            return pathlib.Path("\\\\host\\share\\repo")
        return real_resolve(self, *args, **kwargs)

    monkeypatch.setattr(pathlib.Path, "resolve", fake_resolve)

    memory = CommitMemory(proj, cache_dir=tmp_path / "cache-unc-resolve")
    admin, common = memory._git_dirs()

    assert admin == proj / ".git"
    assert common == proj / ".git"
    assert memory.current_head() == ""


@pytest.mark.skipif(sys.platform != "win32", reason="UNC guard is Windows-only")
def test_unc_after_resolve_is_ignored_for_commondir(tmp_path, monkeypatch):
    """M4 (red-team): resolved commondir, ведущий в UNC, не используется."""
    import pathlib

    proj = tmp_path / "proj"
    git_dir = proj / ".git"
    git_dir.mkdir(parents=True)
    (git_dir / "commondir").write_text("rel\n", encoding="utf-8")

    real_resolve = pathlib.Path.resolve

    def fake_resolve(self, *args, **kwargs):
        if self.name == "rel":
            return pathlib.Path("\\\\host\\share\\repo")
        return real_resolve(self, *args, **kwargs)

    monkeypatch.setattr(pathlib.Path, "resolve", fake_resolve)

    memory = CommitMemory(proj, cache_dir=tmp_path / "cache-common-resolve")
    admin, common = memory._git_dirs()

    assert admin == git_dir
    assert common == git_dir


def test_ensure_fresh_is_throttled(repo, tmp_path):
    """Red-team: packed/переписанный reflog не должен вызывать git log на каждый запрос."""
    memory = CommitMemory(repo, cache_dir=tmp_path / "cache-throttle")
    calls = {"n": 0}

    def _fake_fetch(*_a, **_k):
        calls["n"] += 1
        return []

    memory.fetch_commits = _fake_fetch  # type: ignore[method-assign]
    memory._commits = []
    memory._last_fetch_attempt = 0.0

    memory.ensure_fresh()
    memory.ensure_fresh()

    assert calls["n"] == 1, "refresh ran more than once inside the 60s window"


def test_history_survives_git_gc_packed_objects(repo, tmp_path):
    """Ревью/red-team E2: после `git gc` объекты в packfile — история обязана
    читаться через фолбэк, а не быть пустой."""
    _git(repo, "gc", "--prune=now", "--quiet")
    head = _git(repo, "rev-parse", "HEAD")
    loose = repo / ".git" / "objects" / head[:2] / head[2:]
    assert not loose.exists(), "fixture left a loose object: packed path not exercised"

    memory = CommitMemory(repo, cache_dir=tmp_path / "cache-packed")
    commits = memory.fetch_commits(limit=10)

    assert commits, "packed history resolved to an empty list"
    assert commits[-1]["hash"] == head
    assert memory.is_stale() is False


def test_invalid_reflog_hash_is_skipped(repo, tmp_path, monkeypatch, caplog):
    """Ревью: reflog — файл из чужого репо; не-SHA не должен дойти до пути/argv.

    Ловушка: по пути, собранному из не-SHA токена, лежит валидный zlib-объект.
    Если убрать проверку, объект читается, «коммит» с не-SHA хешем попадает
    в результат и токен уходит в `_get_commit_files` (argv). Положительный
    контроль — настоящий HEAD обязан остаться в истории.
    """
    import re
    import zlib

    head = _git(repo, "rev-parse", "HEAD")
    trap = repo / ".git" / "objects" / "zz" / "passwd1234"
    trap.parent.mkdir(parents=True, exist_ok=True)
    trap.write_bytes(zlib.compress(b"commit 5\x00feat: injected\n\n"))

    reflog = repo / ".git" / "logs" / "HEAD"
    with reflog.open("a", encoding="utf-8") as fh:
        fh.write("0" * 40 + " zzpasswd1234 audit <a@b> 0 +0000\tinjected\n")

    seen: list[str] = []
    monkeypatch.setattr(
        CommitMemory, "_get_commit_files", lambda self, h: seen.append(h) or []
    )
    monkeypatch.setattr(
        CommitMemory, "_load_commit_files_bulk", lambda self, limit: None
    )

    memory = CommitMemory(repo, cache_dir=tmp_path / "cache-badhash")
    with caplog.at_level("WARNING"):
        commits = memory.fetch_commits(limit=10)

    assert commits
    assert all(re.fullmatch(r"[0-9a-f]{40}", c["hash"]) for c in commits)
    assert not any("injected" in c["message"] for c in commits)
    assert not any("passwd" in h for h in seen), "invalid hash reached a consumer"
    assert any("invalid reflog hash" in r.message for r in caplog.records)
    assert head in seen, "positive control: real commit reaches the consumer"


def test_packed_fallback_runs_at_most_once(repo, tmp_path, monkeypatch):
    """Ревью: при падении `git log` фолбэк не должен плодить процессы на каждый хеш."""
    real_popen = subprocess.Popen
    calls = {"n": 0}

    def fake_popen(*args, **kwargs):
        cmd = args[0] if args else kwargs.get("args")
        if isinstance(cmd, list) and "--format=%H%x00%an%x00%at%x00%s" in cmd:
            calls["n"] += 1
            raise OSError("git log unavailable")
        return real_popen(*args, **kwargs)

    monkeypatch.setattr(subprocess, "Popen", fake_popen)

    # Убираем loose-объекты, чтобы пошёл packed-путь.
    objects = repo / ".git" / "objects"
    os.rename(objects, tmp_path / "objects-moved")
    objects.mkdir()

    memory = CommitMemory(repo, cache_dir=tmp_path / "cache-fail")
    memory.fetch_commits(limit=10)

    assert calls["n"] == 1, "fallback attempted more than once"


def test_bulk_timeout_kills_child(repo, tmp_path, monkeypatch):
    """Ревью 2026-12-03: таймаут bulk-вызова не должен оставлять живой `git log`.

    Фальсификатор: подменённый процесс считает `kill()`. Удаление
    kill/communicate в `except` обязано покраснеть.
    """
    killed = {"n": 0}

    class _FakeProc:
        returncode = None

        def communicate(self, timeout=None):
            raise subprocess.TimeoutExpired(cmd="git", timeout=timeout or 20)

        def kill(self):
            killed["n"] += 1

    memory = CommitMemory(repo, cache_dir=tmp_path / "cache-kill")
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **k: _FakeProc())

    memory._load_commit_files_bulk(5)

    assert killed["n"] == 1, "hung git log was not killed"


def test_diff_tree_argv_puts_hash_before_terminator(repo, tmp_path, monkeypatch):
    """N5/M5 (red-team): хеш не должен стоять в позиции опции git."""
    calls: list[list[str]] = []

    class _Fake:
        returncode = 0

        def communicate(self, timeout=None):
            return ("", "")

        def kill(self):
            pass

    def fake_popen(cmd, *args, **kwargs):
        calls.append([str(c) for c in cmd])
        return _Fake()

    memory = CommitMemory(repo, cache_dir=tmp_path / "cache-argv")
    monkeypatch.setattr(subprocess, "Popen", fake_popen)

    target = "a" * 40
    memory._get_commit_files(target)

    diff_tree = [c for c in calls if "diff-tree" in c]
    assert diff_tree, calls
    assert diff_tree[0][-1] == "--"
    assert diff_tree[0][-2] == target


def test_bulk_parser_ignores_forged_filename(repo, tmp_path):
    """M1 (red-team): файл `@@<40hex>` не должен подделывать заголовок коммита."""
    (repo / "a.txt").write_text("a\n", encoding="utf-8")
    _git(repo, "add", "a.txt")
    _git(repo, "commit", "-q", "-m", "feat: normal")

    forged = "@@" + "de" * 20
    (repo / forged).write_text("x\n", encoding="utf-8")
    _git(repo, "add", forged)
    _git(repo, "commit", "-q", "-m", "feat: forged name")
    first = _git(repo, "rev-parse", "HEAD~1")
    second = _git(repo, "rev-parse", "HEAD")

    memory = CommitMemory(repo, cache_dir=tmp_path / "cache-forged")
    memory.fetch_commits(limit=10)

    # Границы коммитов держатся: иначе хеш второго коммита попал бы в файлы первого.
    assert memory._files_cache[first] == ["a.txt"]
    assert memory._files_cache[second] == [forged]
    assert forged[2:] not in memory._files_cache, "forged cache key"


def test_packed_fallback_kills_child_on_timeout(repo, tmp_path, monkeypatch):
    """N3 (red-team): таймаут packed-фолбэка не оставляет живой `git log`."""
    _git(repo, "gc", "--prune=now", "--quiet")
    killed = {"n": 0}

    class _Fake:
        returncode = None

        def __init__(self, cmd):
            self.cmd = cmd

        def communicate(self, timeout=None):
            if any("--format=%H%x00%an" in str(part) for part in self.cmd):
                raise subprocess.TimeoutExpired(cmd="git", timeout=timeout or 30)
            return ("", "")

        def kill(self):
            killed["n"] += 1

    memory = CommitMemory(repo, cache_dir=tmp_path / "cache-packed-kill")
    monkeypatch.setattr(subprocess, "Popen", lambda cmd, *a, **k: _Fake(cmd))

    memory.fetch_commits(limit=5)

    assert killed["n"] == 1, "hung packed git log was not killed"


def test_sha256_repository_history_is_not_empty(tmp_path):
    """N2 (red-team): `--object-format=sha256` не должен давать пустую историю."""
    repo = tmp_path / "sha256repo"
    repo.mkdir()
    init = subprocess.run(
        ["git", "init", "-q", "--object-format=sha256"],
        cwd=str(repo), capture_output=True, text=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    if init.returncode != 0:
        pytest.skip(f"git without sha256 support: {init.stderr.strip()[:80]}")

    (repo / "a.txt").write_text("a\n", encoding="utf-8")
    _git(repo, "add", "a.txt")
    _git(repo, "commit", "-q", "-m", "feat: sha256 commit")

    memory = CommitMemory(repo, cache_dir=tmp_path / "cache-sha256")
    commits = memory.fetch_commits(limit=5)

    assert commits, "sha256 history resolved to an empty list"
    assert len(commits[-1]["hash"]) == 64
    assert commits[-1]["files"] == ["a.txt"]
    assert memory.is_stale() is False


def test_repeated_reflog_hash_does_not_multiply_work(repo, tmp_path, monkeypatch):
    """M3 (red-team): повтор одного хеша в reflog не должен умножать `diff-tree`."""
    head = _git(repo, "rev-parse", "HEAD")
    reflog = repo / ".git" / "logs" / "HEAD"
    with reflog.open("a", encoding="utf-8") as fh:
        for i in range(30):
            fh.write(f"{head} {head} audit <a@b> {i} +0000\treset\n")

    calls: list[str] = []
    monkeypatch.setattr(
        CommitMemory, "_get_commit_files", lambda self, h: calls.append(h) or []
    )
    monkeypatch.setattr(
        CommitMemory, "_load_commit_files_bulk", lambda self, limit: None
    )

    memory = CommitMemory(repo, cache_dir=tmp_path / "cache-dup")
    commits = memory.fetch_commits(limit=50)

    assert commits
    assert calls.count(head) == 1, f"diff-tree per duplicate: {calls.count(head)}"


def test_bulk_parser_empty_and_merge_commits_have_no_files(repo, tmp_path):
    """Red-team (N-3): `--allow-empty` и merge дают `[]`, а не `[""]`."""
    _git(repo, "commit", "-q", "--allow-empty", "-m", "empty commit")
    empty_hash = _git(repo, "rev-parse", "HEAD")

    _git(repo, "checkout", "-q", "-b", "side")
    (repo / "side.txt").write_text("s\n", encoding="utf-8")
    _git(repo, "add", "side.txt")
    _git(repo, "commit", "-q", "-m", "feat: side")
    _git(repo, "checkout", "-q", "-")
    _git(repo, "merge", "-q", "--no-ff", "side", "-m", "merge side")
    merge_hash = _git(repo, "rev-parse", "HEAD")

    memory = CommitMemory(repo, cache_dir=tmp_path / "cache-empty")
    memory.fetch_commits(limit=20)

    assert memory._files_cache[empty_hash] == []
    assert memory._files_cache[merge_hash] == []


def test_file_history_sees_a_new_commit(repo, tmp_path):
    """P-103: инвалидация должна работать у всех потребителей, не только у
    `get_commit_history`. Раньше `get_commits_for_file` отдавал старый срез."""
    memory = CommitMemory(repo, cache_dir=tmp_path / "cache-p103")
    before = memory.get_commits_for_file("f0.txt")
    assert before, "fixture commit must be found"

    (repo / "f0.txt").write_text("changed", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "change f0")

    after = memory.get_commits_for_file("f0.txt")
    assert len(after) > len(before), "stale history served after a new commit"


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
