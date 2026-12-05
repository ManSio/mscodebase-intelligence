"""grep_fallback must not follow a symlink out of the project root."""
from __future__ import annotations

import os

import pytest

from src.core.utils.grep_fallback import grep_fallback


def test_symlink_outside_root_is_not_read(tmp_path, monkeypatch):
    root = tmp_path / "project"
    root.mkdir()
    outside = tmp_path / "secret.txt"
    outside.write_text("LEAK_MARKER_9f3k secret\n", encoding="utf-8")
    (root / "inside.py").write_text("def inside():\n    return 1\n", encoding="utf-8")
    link = root / "leak.py"
    try:
        os.symlink(outside, link)
    except (OSError, NotImplementedError):
        pytest.skip("symlink creation not permitted on this Windows host")

    monkeypatch.setattr(
        "src.core.project_resolution.resolve_project_root", lambda: str(root)
    )
    out = grep_fallback("LEAK_MARKER_9f3k", time_budget_sec=5.0)

    assert "LEAK_MARKER_9f3k" not in out
    assert "secret.txt" not in out
