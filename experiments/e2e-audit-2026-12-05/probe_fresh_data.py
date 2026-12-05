"""Full index after a fresh data dir while project chunks already exist."""
import asyncio
import os
import re
import shutil
import sys
import tempfile
from pathlib import Path

INSTALL = Path(os.environ["LOCALAPPDATA"]) / "Zed" / "extensions" / "mscodebase-intelligence"
PY = INSTALL / "venv" / "Scripts" / "pythonw.exe"


def text_of(res) -> str:
    return "".join(c.text for c in res.content if hasattr(c, "text"))


def params(root, data):
    from mcp import StdioServerParameters
    env = dict(os.environ)
    env.update({"PYTHONPATH": str(INSTALL), "PYTHONUTF8": "1",
                "PROJECT_PATH": str(root), "MSCODEBASE_DATA_DIR": str(data),
                "MSCODEBASE_DENSE_OFF": "true"})
    return StdioServerParameters(command=str(PY), args=["-u", "-m", "src.main"],
                                 env=env, cwd=str(INSTALL))


async def run(root, data, label):
    from mcp import ClientSession
    from mcp.client.stdio import stdio_client
    async with stdio_client(params(root, data), errlog=open(os.devnull, "w")) as (r, w):
        async with ClientSession(r, w) as s:
            await asyncio.wait_for(s.initialize(), timeout=120)
            out = text_of(await s.call_tool("intel_trigger_reindex", {"mode": "full"}))
            job = (re.search(r"Job ID:\s*`?([0-9a-fA-F]+)`?", out) or [None, ""])[1]
            for _ in range(120):
                await asyncio.sleep(1)
                h = text_of(await s.call_tool("get_health_report", {}))
                sym = (re.findall(r'"symbol_index_count"\s*:\s*(\d+)', h) or ["0"])[0]
                if job:
                    st = text_of(await s.call_tool("intel_get_job_status",
                                                   {"job_id": job}))
                    if "completed" in st.lower() or "failed" in st.lower():
                        break
                elif sym != "0":
                    break
            h = text_of(await s.call_tool("get_health_report", {}))
            values = {
                "chunks": (re.findall(r'"total_chunks"\s*:\s*(\d+)', h) or ["?"])[0],
                "symbols": (re.findall(r'"symbol_index_count"\s*:\s*(\d+)', h) or ["?"])[0],
            }
            info = text_of(await s.call_tool("get_symbol_info", {"query": "target"}))
            print(f"{label}: {values} info={info[:140].replace(chr(10), ' ')}")
            return values


async def main() -> int:
    root = Path(tempfile.mkdtemp(prefix="mscb-freshdata-"))
    d1 = Path(tempfile.mkdtemp(prefix="mscb-fd1-"))
    d2 = Path(tempfile.mkdtemp(prefix="mscb-fd2-"))
    (root / "app.py").write_text(
        "def target():\n    return 1\n\ndef caller():\n    return target()\n",
        encoding="utf-8")
    try:
        await run(root, d1, "first data dir")
        await run(root, d2, "fresh data dir, existing project chunks")
    finally:
        shutil.rmtree(root, ignore_errors=True)
        shutil.rmtree(d1, ignore_errors=True)
        shutil.rmtree(d2, ignore_errors=True)
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
