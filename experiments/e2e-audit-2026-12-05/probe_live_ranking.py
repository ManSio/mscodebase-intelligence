"""Query the installed build against the live index (read-only peer)."""
from __future__ import annotations

import asyncio
import os
import sys
import time
from pathlib import Path

INSTALL = Path(os.environ["LOCALAPPDATA"]) / "Zed" / "extensions" / "mscodebase-intelligence"
PROJECT = Path(r"D:\Project\MSCodeBase")
DATA = Path(r"D:\mscodebase-data")


def text_of(res) -> str:
    return "".join(c.text for c in res.content if hasattr(c, "text"))


def params():
    from mcp import StdioServerParameters

    env = dict(os.environ)
    env.update({
        "PYTHONPATH": str(INSTALL),
        "PYTHONUTF8": "1",
        "MSCODEBASE_PROJECT_PATH": str(PROJECT),
        "PROJECT_PATH": str(PROJECT),
        "MSCODEBASE_DATA_DIR": str(DATA),
        "MSCODEBASE_CHUNKS_DB": str(PROJECT / ".mscodebase" / "chunks.db"),
        "MSCODEBASE_DENSE_OFF": "true",
        "MSCODEBASE_AUTODOC": "0",
    })
    py = INSTALL / "venv" / "Scripts" / "pythonw.exe"
    return StdioServerParameters(command=str(py), args=["-u", "-m", "src.main"],
                                 env=env, cwd=str(INSTALL))


async def main() -> int:
    from mcp import ClientSession
    from mcp.client.stdio import stdio_client

    err_path = Path(os.environ["TEMP"]) / "live_ranking.stderr.log"
    errlog = open(err_path, "w", encoding="utf-8", errors="replace")
    async with stdio_client(params(), errlog=errlog) as (r, w):
        async with ClientSession(r, w) as s:
            await asyncio.wait_for(s.initialize(), timeout=180)
            results = {}

            t0 = time.monotonic()
            search = text_of(await s.call_tool(
                "search_code", {"query": "ensure_started", "mode": "fast", "limit": 6}
            ))
            results["search_ms"] = round((time.monotonic() - t0) * 1000)
            results["search"] = search

            sym = text_of(await s.call_tool("get_symbol_info", {"query": "ensure_started"}))
            results["symbol"] = sym[:500]

            grep = text_of(await s.call_tool("grep_code", {"query": "_symbol_layer_is_empty"}))
            results["grep_query_alias"] = grep[:300]

            t0 = time.monotonic()
            zero = text_of(await s.call_tool(
                "search_code", {"query": "qzxv_9f3k_absent_token", "mode": "fast", "limit": 3}
            ))
            results["zero_ms"] = round((time.monotonic() - t0) * 1000)
            results["zero"] = zero[:220]

            import json
            print(json.dumps(results, ensure_ascii=False, indent=2))
            first = search.split("\n")
            head = "\n".join(first[:8])
            ok = (
                "task_queue.py" in head
                and first.count("src/core/task_queue.py") >= 1
                and results["search_ms"] < 3000
                and results["zero_ms"] < 3000
                and "grep_code" not in results["grep_query_alias"].lower()
                and "Missing key" not in results["grep_query_alias"]
            )
            duplicates = search.count("src/core/task_queue.py")
            print("EXACT RESULT:", "PASS" if ok else "FAIL",
                  "| task_queue mentions:", duplicates,
                  "| search_ms:", results["search_ms"],
                  "| zero_ms:", results["zero_ms"])
            return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
