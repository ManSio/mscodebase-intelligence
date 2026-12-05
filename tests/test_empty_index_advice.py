"""F2: the empty-index advice must name a command that actually indexes."""
from __future__ import annotations

from types import SimpleNamespace

from src.mcp.tools.base import MCPTool


def test_empty_index_hint_points_to_reindex_not_status_hub():
    hint = MCPTool._empty_index_hint(SimpleNamespace(project_path="X"), {})
    assert "intel_trigger_reindex()" in hint
    assert "mode='full'" not in hint, "совет не должен чистить таблицу"
    assert "intel_get_job_status" in hint
    assert "codebase(action='index', path='project_dir')" not in hint
