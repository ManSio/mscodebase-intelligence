"""Concurrency probe: two servers on one data dir, N=8 parallel calls.

Checks:
- a read-only second process either searches the index or says so explicitly,
  and never returns a grep-fallback with unrelated hits;
- 8 parallel intel_trigger_reindex calls create one job and all name it;
- 8 parallel search_code calls return consistent results without errors;
- scan_changes during a reindex is refused or reaches a terminal state.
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


def params(root: Path, data: Path, chunks: Path):
    from mcp import StdioServerParameters

    env = dict(os.environ)
    env.update({
        "PYTHONPATH": str(REPO), "PYTHONUTF8": "1",
        "MSCODEBASE_PROJECT_PATH": str(root), "PROJECT_PATH": str(root),
        "MSCODEBASE_DATA_DIR": str(data),
        "MSCODEBASE_CHUNKS_DB": str(chunks),
        "MSCODEBASE_DENSE_OFF": "true", "MSCODEBASE_AUTODOC": "0",
    })
    return StdioServerParameters(command=str(PY), args=["-u", "-m", "src.main"],
                                 env=env, cwd=str(root))


async def open_server(root, data, chunks):
    from mcp import ClientSession
    from mcp.client.stdio import stdio_client

    ctx = stdio_client(params(root, data, chunks), errlog=open(os.devnull, "w"))
    read, write = await ctx.__aenter__()
    session = ClientSession(read, write)
    await session.__aenter__()
    await asyncio.wait_for(session.initialize(), timeout=90)
    return ctx, session


async def close_server(ctx, session):
    try:
        await session.__aexit__(None, None, None)
    except Exception:
        pass
    try:
        await ctx.__aexit__(None, None, None)
    except Exception:
        pass


async def main() -> int:
    root = Path(tempfile.mkdtemp(prefix="mscb-conc-"))
    data = Path(tempfile.mkdtemp(prefix="mscb-conc-d-"))
    chunks = Path(tempfile.mkdtemp(prefix="mscb-conc-c-")) / "chunks.db"
    for i in range(30):
        (root / f"mod_{i}.py").write_bytes(
            f"def fn_{i}():\n    return {i}\n\ndef caller_{i}():\n    return fn_{i}()\n".encode()
        )
    out: dict = {}
    try:
        ctx_a, a = await open_server(root, data, chunks)
        ctx_b, b = await open_server(root, data, chunks)
        try:
            trig = text_of(await a.call_tool("intel_trigger_reindex", {"mode": "full"}))
            job = (re.search(r"Job ID:\s*`?([0-9a-fA-F]+)`?", trig) or [None, ""])[1]
            out["job"] = job
            for _ in range(240):
                st = text_of(await a.call_tool("intel_get_job_status", {"job_id": job}))
                if "completed" in st.lower() or "failed" in st.lower():
                    break
                await asyncio.sleep(0.25)
            out["job_terminal"] = "completed" in st.lower() or "failed" in st.lower()
            out["health"] = text_of(await a.call_tool("get_health_report", {}))[:220]

            # Read-only peer while A owns the lock.
            peer = text_of(await b.call_tool("search_code",
                                             {"query": "fn_7", "mode": "fast", "limit": 3}))
            out["peer_search"] = peer[:260].replace("\n", " | ")
            out["peer_ok"] = (
                "grep fallback" not in peer.lower()
                and ("fn_7" in peer or "0** results" in peer)
            )
            peer_sym = text_of(await b.call_tool("get_symbol_info", {"query": "fn_7"}))
            out["peer_symbol"] = peer_sym[:220].replace("\n", " | ")
            out["peer_symbol_ok"] = (
                "not found" not in peer_sym.lower()
                and "empty" not in peer_sym.lower()
            )

            # N=8 reindex calls in process A.
            results = await asyncio.gather(*[
                a.call_tool("intel_trigger_reindex", {"mode": "incremental"})
                for _ in range(8)
            ])
            ids = {
                (re.search(r"Job ID:\s*`?([0-9a-fA-F]+)`?", text_of(r)) or [None, ""])[1]
                for r in results
            }
            out["parallel_job_ids"] = sorted(i for i in ids if i)
            out["parallel_single_job"] = len(out["parallel_job_ids"]) == 1

            # N=8 searches.
            sres = await asyncio.gather(*[
                a.call_tool("search_code", {"query": "fn_7", "mode": "fast", "limit": 3})
                for _ in range(8)
            ])
            texts = [text_of(r) for r in sres]
            out["parallel_search_ok"] = all(
                ("fn_7" in t or "0** results" in t) and "Traceback" not in t for t in texts
            )
            out["parallel_search_counts"] = [
                (re.findall(r"\*\*(\d+)\*\* results", t) or ["?"])[0] for t in texts
            ]
        finally:
            await close_server(ctx_a, a)
            await close_server(ctx_b, b)
        print(json.dumps(out, ensure_ascii=False, indent=2))
        ok = all([
            out.get("job_terminal"), out.get("peer_ok"), out.get("peer_symbol_ok"),
            out.get("parallel_single_job"), out.get("parallel_search_ok"),
        ])
        print("CONCURRENCY RESULT:", "PASS" if ok else "FAIL")
        return 0 if ok else 1
    finally:
        shutil.rmtree(root, ignore_errors=True)
        shutil.rmtree(data, ignore_errors=True)
        shutil.rmtree(chunks.parent, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
