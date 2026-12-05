"""Express clone acceptance: fresh data dir over existing chunks (F1), recovery
jobs (F2), and no writes into the foreign tree (F5)."""
from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import sys
import tempfile
import time
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
PY = REPO / "venv" / "Scripts" / "pythonw.exe"
EXPRESS = Path(os.environ.get("TEMP", "/tmp")) / "mscb-foreign" / "express"


def text_of(res) -> str:
    return "".join(c.text for c in res.content if hasattr(c, "text"))


def params(root: Path, data: Path):
    from mcp import StdioServerParameters

    env = dict(os.environ)
    env.update(
        {
            "PYTHONPATH": str(REPO),
            "PYTHONUTF8": "1",
            "PROJECT_PATH": str(root),
            "MSCODEBASE_DATA_DIR": str(data),
            "MSCODEBASE_DENSE_OFF": "true",
            "MSCODEBASE_AUTODOC": "0",
        }
    )
    return StdioServerParameters(
        command=str(PY), args=["-u", "-m", "src.main"], env=env, cwd=str(REPO)
    )


def health_vals(text: str) -> dict:
    def _int(key: str) -> int | str:
        m = re.findall(rf'"{key}"\s*:\s*(\d+)', text)
        return int(m[0]) if m else "?"

    return {
        "chunks": _int("total_chunks"),
        "symbols": _int("symbol_index_count"),
        "health": (re.findall(r'"overall_health"\s*:\s*"([^"]+)"', text) or ["?"])[0],
    }


async def poll_job(s, job_id: str, timeout: float) -> tuple[str, float]:
    t0 = time.monotonic()
    last = ""
    while time.monotonic() - t0 < timeout:
        last = text_of(await s.call_tool("intel_get_job_status", {"job_id": job_id}))
        if "completed" in last.lower() or "failed" in last.lower():
            break
        await asyncio.sleep(0.25)
    return last, time.monotonic() - t0


async def poll_task(s, task_id: str, timeout: float) -> tuple[str, float]:
    t0 = time.monotonic()
    last = ""
    while time.monotonic() - t0 < timeout:
        last = text_of(await s.call_tool("get_task_status", {"task_id": task_id}))
        if "Status: completed" in last or "Status: failed" in last:
            break
        await asyncio.sleep(0.25)
    return last, time.monotonic() - t0


async def main() -> int:
    if not EXPRESS.exists():
        print(f"SKIP: express clone not found at {EXPRESS}")
        return 2
    data = Path(tempfile.mkdtemp(prefix="mscb-express-data-"))
    out: dict = {}
    try:
        from mcp import ClientSession
        from mcp.client.stdio import stdio_client

        async with stdio_client(params(EXPRESS, data), errlog=open(os.devnull, "w")) as (r, w):
            async with ClientSession(r, w) as s:
                await asyncio.wait_for(s.initialize(), timeout=120)
                out["start_health"] = health_vals(text_of(await s.call_tool("get_health_report", {})))

                t0 = time.monotonic()
                trig = text_of(await s.call_tool("intel_trigger_reindex", {"mode": "full"}))
                job = (re.search(r"Job ID:\s*`?([0-9a-fA-F]+)`?", trig) or [None, ""])[1]
                status, waited = await poll_job(s, job, 180)
                out["full_seconds"] = round(time.monotonic() - t0, 1)
                out["job_terminal_after_s"] = round(waited, 1)
                out["job_status"] = status[:200]
                out["after_full"] = health_vals(text_of(await s.call_tool("get_health_report", {})))

                info = text_of(await s.call_tool("get_symbol_info", {"query": "createApplication"}))
                out["symbol_excerpt"] = info[:500]
                out["symbol_found"] = "lib/express.js" in info or "express.js" in info

                imp = text_of(await s.call_tool("impact_analysis", {"symbol": "createApplication"}))
                out["impact_excerpt"] = imp[:300]
                out["impact_ok"] = "direct callers" in imp.lower() or '"status": "ok"' in imp

                t1 = time.monotonic()
                scan = text_of(await s.call_tool("scan_changes", {"project_root": str(EXPRESS)}))
                out["scan_reply"] = scan[:250].replace("\n", " | ")
                tid = (re.search(r"Task ID:\s*([0-9a-fA-F]+)", scan) or [None, ""])[1]
                if tid:
                    task_status, task_wait = await poll_task(s, tid, 150)
                    out["scan_terminal_after_s"] = round(task_wait, 1)
                    out["scan_status"] = task_status[:300].replace("\n", " | ")
                    out["scan_terminal"] = ("Status: completed" in task_status or "Status: failed" in task_status)
                out["scan_reply_seconds"] = round(time.monotonic() - t1, 1)

                t2 = time.monotonic()
                boot = text_of(await s.call_tool("bootstrap_pipeline", {"project_root": str(EXPRESS)}))
                out["bootstrap_seconds"] = round(time.monotonic() - t2, 1)
                out["bootstrap_excerpt"] = boot[:400].replace("\n", " | ")
                out["bootstrap_terminal"] = bool(boot.strip())

                out["docs_dir_created"] = (EXPRESS / "docs" / "generated" / "MODULE_INDEX.md").exists()

        print(json.dumps(out, ensure_ascii=False, indent=2))
        ok = (
            out.get("symbol_found")
            and out.get("impact_ok")
            and out.get("scan_terminal") is True
            and out.get("bootstrap_terminal") is True
            and out.get("bootstrap_seconds", 999) < 30
            and out.get("docs_dir_created") is False
            and out.get("after_full", {}).get("symbols") != 0
        )
        print("EXPRESS RESULT:", "PASS" if ok else "FAIL")
        return 0 if ok else 1
    finally:
        shutil.rmtree(data, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
