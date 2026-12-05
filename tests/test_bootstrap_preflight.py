"""Bootstrap must fail fast on a project with no Python tests.

The express run (2026-12-05) blocked the full client timeout (599.99 s): pytest
was launched on a JS repo and never returned a terminal status.
"""
from __future__ import annotations

from src.core.bootstrap_pipeline import run_bootstrap_pipeline


def test_no_python_tests_skips_pytest(tmp_path, monkeypatch):
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "mod.py").write_text("def f():\n    return 1\n", encoding="utf-8")
    (tmp_path / "lib").mkdir()
    (tmp_path / "lib" / "app.js").write_text("function g() { return 2; }\n", encoding="utf-8")

    def _no_pytest(*args, **kwargs):
        raise AssertionError("pytest must not run when the project has no Python tests")

    monkeypatch.setattr("src.core.bootstrap_pipeline.subprocess.Popen", _no_pytest)
    monkeypatch.delenv("MSCODEBASE_BOOTSTRAP_TRACE_TIMEOUT", raising=False)

    stats = run_bootstrap_pipeline(tmp_path, trace_timeout=5)

    assert stats.skip_reason and "no Python tests" in stats.skip_reason
    assert stats.trace_seconds == 0
    assert stats.pytest_exit_code is None


def test_python_tests_present_still_attempts_trace(tmp_path, monkeypatch):
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "mod.py").write_text("def f():\n    return 1\n", encoding="utf-8")
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_mod.py").write_text(
        "def test_f():\n    assert True\n", encoding="utf-8"
    )

    called = {"popen": 0}

    class _Proc:
        returncode = 1

        def communicate(self, timeout=None):
            return (b"", b"")

        def kill(self):
            pass

    def _popen(*args, **kwargs):
        called["popen"] += 1
        return _Proc()

    monkeypatch.setattr("src.core.bootstrap_pipeline.subprocess.Popen", _popen)
    # Keep the plugin-import probe cheap and deterministic.
    monkeypatch.setattr(
        "src.core.bootstrap_pipeline._plugin_importable", lambda *a, **k: True
    )

    stats = run_bootstrap_pipeline(tmp_path, trace_timeout=5)

    assert called["popen"] == 1, "a Python test file must reach the trace subprocess"
    assert stats.pytest_exit_code == 1
    assert stats.skip_reason and "no trace file" in stats.skip_reason
