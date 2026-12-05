"""Acceptance probe for the 2026-12-05 fixes (F1/F2/F3/F5/F6).

Runs the working tree (not the installed copy) against a throwaway project with
two data dirs, and checks real tool answers, not server claims.

Usage: venv\\Scripts\\python.exe -X utf8 experiments\\e2e-audit-2026-12-05\\probe_after_fix.py
"""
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
        command=str(PY),
        args=["-u", "-m", "src.main"],
        env=env,
        cwd=str(REPO),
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


async def wait_job(session, job_id: str, timeout: float = 60.0) -> str:
    deadline = time.monotonic() + timeout
    last = ""
    while time.monotonic() < deadline:
        last = text_of(
            await session.call_tool("intel_get_job_status", {"job_id": job_id})
        )
        if "completed" in last.lower() or "failed" in last.lower():
            return last
        await asyncio.sleep(0.2)
    return last


async def run(root: Path, data: Path, label: str) -> dict:
    from mcp import ClientSession
    from mcp.client.stdio import stdio_client

    out: dict = {"label": label}
    async with stdio_client(params(root, data), errlog=open(os.devnull, "w")) as (r, w):
        async with ClientSession(r, w) as s:
            await asyncio.wait_for(s.initialize(), timeout=120)

            t0 = time.monotonic()
            trig = text_of(
                await s.call_tool("intel_trigger_reindex", {"mode": "full"})
            )
            job = (re.search(r"Job ID:\s*`?([0-9a-fA-F]+)`?", trig) or [None, ""])[1]
            job_status = await wait_job(s, job) if job else ""
            out["trigger_ms"] = round((time.monotonic() - t0) * 1000)
            out["job_completed"] = "completed" in job_status.lower()
            out["job_status"] = job_status[:300]

            health = text_of(await s.call_tool("get_health_report", {}))
            out["after_full"] = health_vals(health)

            info = text_of(await s.call_tool("get_symbol_info", {"query": "target"}))
            out["symbol_info"] = info[:400]
            out["symbol_found"] = "not found" not in info.lower() and "empty" not in info.lower()

            impact = text_of(await s.call_tool("impact_analysis", {"symbol": "target"}))
            out["impact"] = impact[:400]
            out["impact_ok"] = "direct callers" in impact.lower() or '"status": "ok"' in impact

            t1 = time.monotonic()
            zero = text_of(
                await s.call_tool(
                    "search_code",
                    {"query": "qzxv_9f3k_absent_token", "mode": "fast", "limit": 3},
                )
            )
            out["zero_ms"] = round((time.monotonic() - t1) * 1000)
            out["zero_excerpt"] = zero[:300].replace("\n", " | ")
            out["zero_is_clean"] = "grep fallback" not in zero.lower() and "corrupted" not in zero.lower()

            plan = text_of(await s.call_tool("plan_search", {"query": "target caller"}))
            try:
                plan_obj = json.loads(plan)
            except Exception:
                plan_obj = {}
            out["plan_primary"] = plan_obj.get("primary", "")
            alias = text_of(
                await s.call_tool(
                    "search_code",
                    {
                        "query": "target",
                        "mode": "fast",
                        "primary": plan_obj.get("primary", "target"),
                        "limit": 3,
                    },
                )
            )
            out["plan_alias_excerpt"] = alias[:200].replace("\n", " | ")

            callers = text_of(
                await s.call_tool(
                    "graph_query",
                    {"action": "callers", "target": "target"},
                )
            )
            out["callers_ok"] = (
                "query type:  callers" in callers
                and "count:  1" in callers
                and "caller" in callers
            )
            out["callers_excerpt"] = callers[:300].replace("\n", " | ")

            out["docs_dir"] = (root / "docs").exists()
            return out


async def main() -> int:
    root = Path(tempfile.mkdtemp(prefix="mscb-fix-"))
    d1 = Path(tempfile.mkdtemp(prefix="mscb-fix-d1-"))
    d2 = Path(tempfile.mkdtemp(prefix="mscb-fix-d2-"))
    (root / "app.py").write_bytes(
        b"def target():\n    return 1\n\ndef caller():\n    return target()\n"
    )
    results = []
    try:
        r1 = await run(root, d1, "first data dir")
        r2 = await run(root, d2, "fresh data dir over existing chunks")
        results = [r1, r2]
        print(json.dumps(results, ensure_ascii=False, indent=2))
        ok = (
            r1["symbol_found"]
            and r1["impact_ok"]
            and r2["symbol_found"]
            and r2["impact_ok"]
            and r2["after_full"]["symbols"] != 0
            and r2["zero_is_clean"]
            and r2["zero_ms"] < 3000
            and r2["callers_ok"]
            and not r2["docs_dir"]
            and r2["job_completed"]
        )
        print("PROBE RESULT:", "PASS" if ok else "FAIL")
        return 0 if ok else 1
    finally:
        shutil.rmtree(root, ignore_errors=True)
        shutil.rmtree(d1, ignore_errors=True)
        shutil.rmtree(d2, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
