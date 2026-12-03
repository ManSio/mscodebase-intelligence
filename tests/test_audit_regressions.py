"""Регрессии аудита 2026-12-03: три поведения, которые чинились без теста.

1. `crash.json` пишется атомарно — читатель не видит половину файла.
2. `get_logs` вырезает credential-подобные строки на выдаче.
3. `notify_change` по удалённому файлу вызывает удаление из индекса.
"""
from __future__ import annotations

import asyncio
import json
import threading
import time
from pathlib import Path
from types import SimpleNamespace


def test_crash_log_is_atomic_under_concurrent_reads(tmp_path, monkeypatch):
    from src.core.indexing.resource_monitor import ResourceMonitor

    monkeypatch.setenv("MSCODEBASE_DATA_DIR", str(tmp_path))
    mon = ResourceMonitor()
    path = mon._CRASH_LOG
    path.parent.mkdir(parents=True, exist_ok=True)
    mon._write_crash_log()

    orig = Path.write_text
    delay = [0.0]

    def slow(self, data, *a, **kw):
        if self == path:
            fh = open(self, "w", encoding=kw.get("encoding") or "utf-8")
            time.sleep(delay[0])
            fh.write(data)
            fh.close()
            return len(data)
        return orig(self, data, *a, **kw)

    stats = {"reads": 0, "bad": 0}
    stop = threading.Event()

    def reader():
        while not stop.is_set():
            try:
                raw = path.read_bytes()
            except OSError:
                continue
            stats["reads"] += 1
            if not raw:
                stats["bad"] += 1
                continue
            try:
                json.loads(raw)
            except json.JSONDecodeError:
                stats["bad"] += 1

    def run(seconds: float):
        stop.clear()
        t = threading.Thread(target=reader, daemon=True)
        t.start()
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            mon._write_crash_log()
            time.sleep(0.02)
        stop.set()
        t.join(2)

    try:
        Path.write_text = slow
        delay[0] = 0.15
        run(1.0)
    finally:
        Path.write_text = orig

    assert stats["reads"] > 0
    assert stats["bad"] == 0, f"partial reads: {stats['bad']}/{stats['reads']}"


def test_get_logs_redacts_secret_shaped_strings(tmp_path, monkeypatch):
    from src.mcp.tools.system_tools import GetLogsTool

    monkeypatch.setenv("MSCODEBASE_DATA_DIR", str(tmp_path))
    log_dir = tmp_path / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    # Собираем в рантайме: литерал `sk-ant-...` в исходнике справедливо ловит
    # protocol-gate как утечку (энтропия/шаблон), хотя это фейк для теста.
    token = "sk-ant-" + "".join(["FAKE", "0123456789", "ABCDEF"])
    (log_dir / "mscodebase-intelligence.log").write_text(
        f"2026-12-03 01:00:00 [ERROR] [audit] rt.fake: leak key={token}\n",
        encoding="utf-8",
    )

    tool = GetLogsTool.__new__(GetLogsTool)
    result = asyncio.run(tool.execute(project_root=str(tmp_path)))

    text = json.dumps(result, ensure_ascii=False)
    assert "rt.fake" in text, "injected line was not read back"
    assert token not in text, "secret returned verbatim"


def test_notify_change_deletes_missing_file_from_index(tmp_path):
    from src.mcp.tools.indexing_tools import NotifyChangeTool

    calls: list[str] = []
    fake_indexer = SimpleNamespace(
        db_manager=SimpleNamespace(
            ensure_write_permission=lambda **kw: None
        ),
        remove_file_from_index=lambda rel: calls.append(rel) or True,
    )

    tool = NotifyChangeTool.__new__(NotifyChangeTool)
    tool.rate_limiter = SimpleNamespace(acquire=lambda *a, **k: True)
    tool._get_project_root = lambda explicit="": tmp_path  # type: ignore[method-assign]
    tool.resolve_indexer = lambda **kw: fake_indexer  # type: ignore[method-assign]

    result = asyncio.run(tool.execute(file_path=str(tmp_path / "gone.py")))

    assert calls == ["gone.py"]
    assert "Удалён из индекса" in result
