"""Deterministic repro: a second full reindex wipes the graph but skips chunks."""
import asyncio
import json
import os
import re
import shutil
import sys
import tempfile
import time
from pathlib import Path

INSTALL = Path(os.environ["LOCALAPPDATA"]) / "Zed" / "extensions" / "mscodebase-intelligence"
PY = INSTALL / "venv" / "Scripts" / "python.exe"


def text_of(res) -> str:
    return "".join(c.text for c in res.content if hasattr(c, "text"))


async def main() -> int:
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client
    root = Path(tempfile.mkdtemp(prefix="mscb-full-twice-"))
    data = Path(tempfile.mkdtemp(prefix="mscb-full-twice-data-"))
    (root / "app.py").write_text(
        "def target():\n    return 1\n\ndef caller():\n    return target()\n",
        encoding="utf-8")
    env = dict(os.environ)
    env.update({"PYTHONPATH": str(INSTALL), "PYTHONUTF8": "1",
                "PROJECT_PATH": str(root), "MSCODEBASE_DATA_DIR": str(data),
                "MSCODEBASE_DENSE_OFF": "true"})
    params = StdioServerParameters(command=str(PY), args=["-u", "-m", "src.main"],
                                   env=env, cwd=str(INSTALL))

    async def health(s):
        h = text_of(await s.call_tool("get_health_report", {}))
        return {k: (re.findall(rf'"{k}"\s*:\s*("?[^",}}]+"?)', h) or ["?"])[0]
                for k in ("total_chunks", "symbol_index_count")}

    async def full(s, label):
        out = text_of(await s.call_tool("intel_trigger_reindex", {"mode": "full"}))
        job = (re.search(r"Job ID:\s*`?([0-9a-fA-F]+)`?", out) or [None, ""])[1]
        for _ in range(120):
            await asyncio.sleep(1)
            h = await health(s)
            if job:
                st = text_of(await s.call_tool("intel_get_job_status",
                                               {"job_id": job}))
                if "completed" in st.lower() or "failed" in st.lower():
                    break
            elif h["total_chunks"] not in ("0", "?"):
                break
        h = await health(s)
        sym = text_of(await s.call_tool("get_symbol_info", {"query": "target"}))
        print(f"{label}: health={h} symbol={sym[:120].replace(chr(10), ' ')}")
        return h

    try:
        async with stdio_client(params, errlog=open(os.devnull, "w")) as (r, w):
            async with ClientSession(r, w) as s:
                await asyncio.wait_for(s.initialize(), timeout=120)
                await full(s, "first full")
                await full(s, "second full")
    finally:
        shutil.rmtree(root, ignore_errors=True)
        shutil.rmtree(data, ignore_errors=True)
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
