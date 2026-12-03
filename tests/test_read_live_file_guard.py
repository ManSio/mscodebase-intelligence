"""P0-3 / C13-1: read_live_file не читает вне проекта по умолчанию.

Аудит 2026-12-03: `absolute_path="C:\\Windows\\win.ini"` возвращал содержимое,
потому что политика `MSCODEBASE_RESTRICTED_READ` была выключена, пока её не
включат вручную. Здесь фиксируется новый контракт: защита включена по
умолчанию, отключается только явным `MSCODEBASE_RESTRICTED_READ=0`.
"""
from __future__ import annotations

import pytest

from src.mcp.tools.system_tools import ReadLiveFileTool


def test_restricted_read_is_on_by_default(monkeypatch):
    monkeypatch.delenv("MSCODEBASE_RESTRICTED_READ", raising=False)
    assert ReadLiveFileTool._restricted_read() is True


@pytest.mark.parametrize("value", ["1", "true", "YES", " on "])
def test_restricted_read_explicit_on(monkeypatch, value):
    monkeypatch.setenv("MSCODEBASE_RESTRICTED_READ", value)
    assert ReadLiveFileTool._restricted_read() is True


@pytest.mark.parametrize("value", ["0", "false", "no"])
def test_restricted_read_can_be_disabled_explicitly(monkeypatch, value):
    monkeypatch.setenv("MSCODEBASE_RESTRICTED_READ", value)
    assert ReadLiveFileTool._restricted_read() is False
