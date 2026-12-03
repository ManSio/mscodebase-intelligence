"""Ревью 2026-12-03: reflog чужого репозитория — недоверенный вход.

`intel_auto_collect_adrs` читает `.git/logs/HEAD` и передаёт хеш в:
  * путь `objects/<xx>/<rest>` (чтение файла);
  * argv `git log -1 ... <hash>` (позиция аргумента).

Класс тот же, что закрыт в `CommitMemory` (строгий SHA-1). Этот файл —
фальсификатор для второго потребителя: шпион фиксирует argv, поэтому
удаление проверки обязано покраснеть. Положительный контроль — реальный
коммит обязан дойти до выхода (`commit=<40hex>`), иначе тест доказывал бы
только «ничего не произошло».
"""
from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

from src.core.intelligence import layer as layer_mod
from src.core.intelligence.layer import ProjectIntelligenceLayer

GIT_ENV = {
    "GIT_AUTHOR_NAME": "audit",
    "GIT_AUTHOR_EMAIL": "audit@example.invalid",
    "GIT_COMMITTER_NAME": "audit",
    "GIT_COMMITTER_EMAIL": "audit@example.invalid",
    "GIT_CONFIG_NOSYSTEM": "1",
}


def _git(repo: Path, *args: str) -> str:
    env = {**os.environ, **GIT_ENV}
    out = subprocess.run(
        ["git", *args], cwd=str(repo), check=True, capture_output=True,
        text=True, env=env,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    return out.stdout.strip()


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    path = tmp_path / "repo"
    path.mkdir()
    _git(path, "init", "-q")
    (path / "a.txt").write_text("a\n", encoding="utf-8")
    _git(path, "add", "a.txt")
    _git(path, "commit", "-q", "-m", "feat: initial thing")
    return path


class _Recorder:
    """Прокси модуля subprocess: запоминает argv, всё остальное — как есть."""

    def __init__(self, real):
        self._real = real
        self.calls: list[list[str]] = []
        self.popen_calls: list[list[str]] = []

    def run(self, *args, **kwargs):
        cmd = args[0] if args else kwargs.get("args")
        if isinstance(cmd, (list, tuple)):
            self.calls.append([str(c) for c in cmd])
        return self._real.run(*args, **kwargs)

    def Popen(self, *args, **kwargs):
        cmd = args[0] if args else kwargs.get("args")
        if isinstance(cmd, (list, tuple)):
            self.popen_calls.append([str(c) for c in cmd])
        return self._real.Popen(*args, **kwargs)

    def __getattr__(self, name):
        return getattr(self._real, name)


def test_packed_adr_uses_one_bulk_git_log(repo: Path, monkeypatch: pytest.MonkeyPatch):
    """M2 (red-team): после `git gc` — один `git log` на вызов, не на каждый хеш."""
    for i in range(3):
        (repo / f"f{i}.txt").write_text(f"{i}\n", encoding="utf-8")
        _git(repo, "add", f"f{i}.txt")
        _git(repo, "commit", "-q", "-m", f"feat: extra {i}")
    _git(repo, "gc", "--prune=now", "--quiet")
    recorder = _Recorder(subprocess)
    monkeypatch.setattr(layer_mod, "subprocess", recorder)

    layer = ProjectIntelligenceLayer(repo, None, None, None)  # type: ignore[arg-type]
    result = layer.intel_auto_collect_adrs(max_commits=10)

    bulk = [
        call for call in recorder.popen_calls
        if any("--format=%H%x00%s%x00%b%x00" in part for part in call)
    ]
    assert len(bulk) == 1, recorder.popen_calls
    assert "commit=" in result


def test_invalid_reflog_hash_never_reaches_path_or_argv(
    repo: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
):
    head = _git(repo, "rev-parse", "HEAD")
    reflog = repo / ".git" / "logs" / "HEAD"
    with reflog.open("a", encoding="utf-8") as fh:
        # (a) путь вне objects/, (b) токен в позиции опции git.
        fh.write("0" * 40 + " ../../../Windows/win.ini audit <a@b> 0 +0000\tx\n")
        fh.write("0" * 40 + " --output=poc.txt audit <a@b> 0 +0000\tx\n")

    recorder = _Recorder(subprocess)
    monkeypatch.setattr(layer_mod, "subprocess", recorder)

    layer = ProjectIntelligenceLayer(repo, None, None, None)  # type: ignore[arg-type]
    with caplog.at_level("WARNING"):
        result = layer.intel_auto_collect_adrs(max_commits=10)

    joined = " ".join(cmd for call in recorder.calls for cmd in call)
    assert "win.ini" not in joined, "traversal token reached a subprocess argument"
    assert "--output=" not in joined, "option token reached a subprocess argument"
    assert any("invalid reflog hash" in r.message for r in caplog.records)

    # Положительный контроль: настоящий коммит реально собран (в выходе — 12 символов).
    assert f"commit={head[:12]}" in result
