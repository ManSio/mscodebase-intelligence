"""Query a snapshot of the live index with the installed build (no lock conflict)."""
from __future__ import annotations

import asyncio
import json
import os
import shutil
import sys
import tempfile
import time
from pathlib import Path

INSTALL = Path(os.environ["LOCALAPPDATA"]) / "Zed" / "extensions" / "mscodebase-intelligence"
PROJECT = Path(r"D:\Project\MSCodeBase")
LIVE_DATA = Path(r"D:\mscodebase-data")


def text_of(res) -> str:
    return "".join(c.text for c in res.content if hasattr(c, "text"))


def project_dir(root: Path) -> Path:
    sys.path.insert(0, str(INSTALL))
    try:
        from src.core.artifact_paths import _compute_project_dir

        return _compute_project_dir(root)
    finally:
        sys.path.pop(0)


def params(data: Path, chunks: Path):
    from mcp import StdioServerParameters

    env = dict(os.environ)
    env.update({
        "PYTHONPATH": str(INSTALL),
        "PYTHONUTF8": "1",
        "MSCODEBASE_PROJECT_PATH": str(PROJECT),
        "PROJECT_PATH": str(PROJECT),
        "MSCODEBASE_DATA_DIR": str(data),
        "MSCODEBASE_CHUNKS_DB": str(chunks),
        "MSCODEBASE_DENSE_OFF": "true",
        "MSCODEBASE_AUTODOC": "0",
    })
    py = INSTALL / "venv" / "Scripts" / "pythonw.exe"
    return StdioServerParameters(command=str(py), args=["-u", "-m", "src.main"],
                                 env=env, cwd=str(INSTALL))


async def main() -> int:
    from mcp import ClientSession
    from mcp.client.stdio import stdio_client

    tmp = Path(tempfile.mkdtemp(prefix="mscb-live-snap-"))
    try:
        src_dir = project_dir(PROJECT)
        dst_dir = tmp / "projects" / src_dir.name
        shutil.copytree(src_dir, dst_dir)
        chunks = tmp / "chunks.db"
        shutil.copy2(PROJECT / ".mscodebase" / "chunks.db", chunks)
        print("snapshot:", src_dir.name, "->", dst_dir, "chunks", chunks.stat().st_size)

        err = open(tmp / "stderr.log", "w", encoding="utf-8", errors="replace")
        async with stdio_client(params(tmp, chunks), errlog=err) as (r, w):
            async with ClientSession(r, w) as s:
                await asyncio.wait_for(s.initialize(), timeout=180)

                t0 = time.monotonic()
                search = text_of(await s.call_tool(
                    "search_code", {"query": "ensure_started", "mode": "fast", "limit": 6}
                ))
                search_ms = round((time.monotonic() - t0) * 1000)

                sym = text_of(await s.call_tool("get_symbol_info", {"query": "ensure_started"}))
                grep = text_of(await s.call_tool("grep_code", {"query": "_symbol_layer_is_empty"}))

                t0 = time.monotonic()
                zero = text_of(await s.call_tool(
                    "search_code", {"query": "qzxv_9f3k_absent_token", "mode": "fast", "limit": 3}
                ))
                zero_ms = round((time.monotonic() - t0) * 1000)
                t0 = time.monotonic()
                zero2 = text_of(await s.call_tool(
                    "search_code", {"query": "qzxv_9f3k_absent_token", "mode": "fast", "limit": 3}
                ))
                zero2_ms = round((time.monotonic() - t0) * 1000)

                import re

                lines = search.splitlines()
                head = "\n".join(lines[:6])
                headers = re.findall(
                    r"^\d+\. 📄 \*\*(.+?)\*\* \(line (\d+)", search, re.M
                )
                duplicates = len(headers) - len(set(headers))
                first = headers[0] if headers else ("", "")
                first_is_exact = first[0].endswith("task_queue.py") and first[1] == "107"
                out = {
                    "search_ms": search_ms,
                    "zero_ms": zero_ms,
                    "zero2_ms": zero2_ms,
                    "first_result": first,
                    "result_headers": headers,
                    "duplicates": duplicates,
                    "first_is_exact_definition": first_is_exact,
                    "search_head": head,
                    "symbol": sym[:300],
                    "grep_query_alias": grep[:220],
                    "zero": zero[:180],
                }
                print(json.dumps(out, ensure_ascii=False, indent=2))
                ok = (
                    first_is_exact
                    and duplicates == 0
                    and search_ms < 3000
                    and zero2_ms < 3000
                    and "Missing key" not in grep
                    and "task_queue.py" in sym
                )
                print("LIVE SNAPSHOT:", "PASS" if ok else "FAIL")
                return 0 if ok else 1
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
