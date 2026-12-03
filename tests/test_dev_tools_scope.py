"""P1-3: dev-тулы не пишут в чужой проект (ревью 2026-12-03).

Отдельный файл: проверяется именно проводка `require_active_project`, а не
только сам хелпер. Вход — существующий, но ЧУЖОЙ каталог: на старом коде
`generate_docs` создал бы в нём `docs/generated`.
"""
from __future__ import annotations

import json

import pytest
from mcp.server.fastmcp import FastMCP

from src.mcp.error_results import install_is_error_flag


def _register():
    from src.mcp.tools.dev_tools import register_dev_tools

    mcp = FastMCP("dev-scope-test")
    register_dev_tools(mcp)
    assert install_is_error_flag(mcp) is True
    return mcp


def _call(mcp, name: str, args: dict):
    from tests.test_mcp_is_error import _call as call

    return call(mcp, name, args)


def _text(result) -> str:
    from tests.test_mcp_is_error import _text as text

    return text(result)


def _is_error(result) -> bool:
    from tests.test_mcp_is_error import _is_error as is_error

    return is_error(result)


@pytest.mark.parametrize("tool", ["generate_docs", "auto_update_docs", "bump_version"])
def test_dev_tools_refuse_foreign_existing_root(tool, tmp_path, monkeypatch):
    active = tmp_path / "active"
    foreign = tmp_path / "foreign"
    active.mkdir()
    foreign.mkdir()
    (foreign / "pyproject.toml").write_text(
        '[project]\nname = "foreign"\nversion = "1.0.0"\n', encoding="utf-8"
    )

    monkeypatch.setattr(
        "src.core.project_resolution.resolve_project_root", lambda: active
    )

    mcp = _register()
    args = {"project_root": str(foreign)}
    if tool == "auto_update_docs":
        args["action"] = "update"
    result = _call(mcp, tool, args)

    assert _is_error(result) is True
    payload = json.loads(_text(result))
    assert payload["error"]["code"] == "VALIDATION_FAILED"
    assert not (foreign / "docs" / "generated").exists()
    assert "1.0.0" in (foreign / "pyproject.toml").read_text(encoding="utf-8")


def test_install_git_hooks_refuses_foreign_repo(tmp_path, monkeypatch):
    import subprocess

    active = tmp_path / "active"
    foreign = tmp_path / "foreign"
    active.mkdir()
    foreign.mkdir()
    subprocess.run(
        ["git", "init", "-q"], cwd=foreign, check=True, capture_output=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )

    monkeypatch.setattr(
        "src.core.project_resolution.resolve_project_root", lambda: active
    )

    mcp = _register()
    result = _call(mcp, "install_git_hooks", {"project_root": str(foreign)})

    assert _is_error(result) is True
    assert not (foreign / ".git" / "hooks" / "pre-commit").exists()
