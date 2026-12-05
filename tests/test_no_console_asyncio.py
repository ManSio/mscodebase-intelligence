"""asyncio child spawns must suppress the Windows console window.

The existing `test_no_console_windows.py` scans `subprocess.*` calls. This file
covers the other spawn path: `asyncio.create_subprocess_exec/shell`, which does
not always go through the `silent_subprocess` Popen patch.
"""
from __future__ import annotations

import ast
import os
from pathlib import Path

SRC = Path(__file__).resolve().parent.parent / "src"
_ASYNCIO_SPAWNS = {"create_subprocess_exec", "create_subprocess_shell"}


def _spawn_name(node: ast.Call) -> str:
    func = node.func
    if isinstance(func, ast.Attribute):
        return func.attr
    if isinstance(func, ast.Name):
        return func.id
    return ""


def test_asyncio_spawns_pass_creationflags() -> None:
    offenders: list[str] = []
    for path in SRC.rglob("*.py"):
        try:
            tree = ast.parse(path.read_text(encoding="utf-8", errors="replace"))
        except SyntaxError:  # pragma: no cover — another test owns parse failures
            continue
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            if _spawn_name(node) not in _ASYNCIO_SPAWNS:
                continue
            keywords = {kw.arg for kw in node.keywords}
            # `**kwargs` is opaque to AST; those helpers are covered below.
            unpacked = any(kw.arg is None for kw in node.keywords)
            if "creationflags" not in keywords and not unpacked:
                offenders.append(f"{path.relative_to(SRC.parent)}:{node.lineno}")
    assert not offenders, (
        "asyncio subprocess without CREATE_NO_WINDOW: " + ", ".join(offenders)
    )


def test_hidden_kwargs_on_windows() -> None:
    from src.core.autonomous_fix import _hidden_kwargs

    kw = _hidden_kwargs()
    if os.name == "nt":
        assert kw.get("creationflags"), "Windows child would allocate a console"
    else:
        assert kw == {}


def test_git_tool_passes_creationflags_on_windows() -> None:
    from src.mcp.tools import git_tools

    kwargs = git_tools._get_subprocess_kwargs()
    if os.name == "nt":
        assert kwargs.get("creationflags"), "git child would allocate a console"
