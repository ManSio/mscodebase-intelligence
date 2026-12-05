"""Where does <project>/.mscodebase come from when MSCODEBASE_CHUNKS_DB is set?"""
from __future__ import annotations

import asyncio
import os
import shutil
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
PY = REPO / "venv" / "Scripts" / "pythonw.exe"


def params(root, data, chunks):
    from mcp import StdioServerParameters

    env = dict(os.environ)
    env.update({
        "PYTHONPATH": os.pathsep.join(
            p for p in (os.environ.get("PYTHONPATH", ""), str(REPO)) if p
        ),
        "PYTHONUTF8": "1",
        "PROJECT_PATH": str(root),
        "MSCODEBASE_DATA_DIR": str(data),
        "MSCODEBASE_CHUNKS_DB": str(chunks),
        "MSCODEBASE_DENSE_OFF": "true",
        "MSCODEBASE_AUTODOC": "0",
    })
    return StdioServerParameters(command=str(PY), args=["-u", "-m", "src.main"],
                                 env=env, cwd=str(REPO))


def dump(root, label):
    p = root / ".mscodebase"
    print(label, "exists", p.exists(),
          "items", [x.name for x in p.iterdir()] if p.exists() else [])


async def main():
    from mcp import ClientSession
    from mcp.client.stdio import stdio_client

    root = Path(tempfile.mkdtemp(prefix="mscb-dotms-"))
    data = Path(tempfile.mkdtemp(prefix="mscb-dotms-d-"))
    chunks = Path(tempfile.mkdtemp(prefix="mscb-dotms-c-")) / "chunks.db"
    (root / "a.py").write_bytes(b"def alpha():\n    return 1\n")
    try:
        async with stdio_client(params(root, data, chunks), errlog=open(os.devnull, "w")) as (r, w):
            async with ClientSession(r, w) as s:
                await asyncio.wait_for(s.initialize(), timeout=60)
                dump(root, "after initialize")
                await asyncio.sleep(3)
                dump(root, "after 3s idle")
                res = await s.call_tool("intel_trigger_reindex", {"mode": "full"})
                print("trigger", "".join(c.text for c in res.content)[:100])
                await asyncio.sleep(6)
                dump(root, "after full")
                print("chunks_db parent", chunks.parent, "exists", chunks.exists())
                h = await s.call_tool("get_health_report", {})
                print("health", "".join(c.text for c in h.content)[:160])
    finally:
        shutil.rmtree(root, ignore_errors=True)
        shutil.rmtree(data, ignore_errors=True)
        shutil.rmtree(chunks.parent, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
