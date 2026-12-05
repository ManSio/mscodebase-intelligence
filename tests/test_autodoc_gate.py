"""Implicit doc updates must not write into a foreign/read-only project.

F5 (2026-12-05): reindexing the `requests` clone created
docs/generated/MODULE_INDEX.md (59 KB) inside it.
"""
from __future__ import annotations

import os
from pathlib import Path

from src.core.auto_doc_updater import autodoc_allowed


def test_foreign_project_is_refused(tmp_path: Path, monkeypatch):
    monkeypatch.delenv("MSCODEBASE_AUTODOC", raising=False)
    assert autodoc_allowed(tmp_path) is False


def test_marker_opts_project_in(tmp_path: Path, monkeypatch):
    monkeypatch.delenv("MSCODEBASE_AUTODOC", raising=False)
    (tmp_path / "__mscodebase_ext__.marker").write_text("", encoding="utf-8")
    assert autodoc_allowed(tmp_path) is True


def test_marker_directory_does_not_opt_in(tmp_path: Path, monkeypatch):
    monkeypatch.delenv("MSCODEBASE_AUTODOC", raising=False)
    (tmp_path / "__mscodebase_ext__.marker").mkdir()
    assert autodoc_allowed(tmp_path) is False


def test_marker_via_trailing_separator(tmp_path: Path, monkeypatch):
    monkeypatch.delenv("MSCODEBASE_AUTODOC", raising=False)
    (tmp_path / "__mscodebase_ext__.marker").write_text("", encoding="utf-8")
    assert autodoc_allowed(str(tmp_path) + os.sep) is True


def test_env_true_opts_in(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("MSCODEBASE_AUTODOC", "1")
    assert autodoc_allowed(tmp_path) is True


def test_env_false_wins_over_marker(tmp_path: Path, monkeypatch):
    (tmp_path / "__mscodebase_ext__.marker").write_text("", encoding="utf-8")
    monkeypatch.setenv("MSCODEBASE_AUTODOC", "0")
    assert autodoc_allowed(tmp_path) is False
