"""P0-2 (часть): аннотации инструментов должны соответствовать контракту.

Аудит 2026-12-03 предложил пометить `intel_reset_index` как destructive.
Контракт проекта (`tests/test_mcp_contract.py::test_derived_state_tools_are_not_destructive`
и `docs/MCP_CONTRACT.json`) говорит обратное: индекс — производное состояние,
`destructiveHint` там False. Решение: следуем контракту проекта; reset остаётся
non-destructive, но non-idempotent (повтор — не то же самое).
"""
from __future__ import annotations

from src.mcp.server_tools import _DESTRUCTIVE_NAMES, _NON_IDEMPOTENT_NAMES


def test_intel_reset_index_is_non_idempotent_but_not_destructive():
    assert "intel_reset_index" in _NON_IDEMPOTENT_NAMES
    assert "intel_reset_index" not in _DESTRUCTIVE_NAMES


def test_destructive_is_subset_of_non_idempotent():
    assert _DESTRUCTIVE_NAMES <= _NON_IDEMPOTENT_NAMES


def test_known_destructive_tools_stay_marked():
    for name in ("codebase", "execute_script", "install_git_hooks", "bump_version"):
        assert name in _DESTRUCTIVE_NAMES, name
