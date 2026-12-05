"""First full index on a pristine clone: does it build symbols?"""
import asyncio
import os
import re
import shutil
import sys
import tempfile
from pathlib import Path

INSTALL = Path(os.environ["LOCALAPPDATA"]) / "Zed" / "extensions" / "mscodebase-intelligence"
PY = INSTALL / "venv" / "Scripts" / "python.exe"
SRC = Path(os.environ["TEMP"]) / "mscb-foreign" / "requests"
REPO = Path(tempfile.mkdtemp(prefix="mscb-fresh-"))
DATA = Path(tempfile.mkdtemp(prefix="mscb-fresh-data-"))


def text_of(res) -> str:
    return "".join(c.text for c in res.content if hasattr(c, "text"))


async def main() -> int:
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client
    shutil.copytree(SRC, REPO, dirs_exist_ok=True,
                    ignore=shutil.ignore_patterns(".git", ".mscodebase"))
    env = dict(os.environ)
    env.update({"PYTHONPATH": str(INSTALL), "PYTHONUTF8": "1",
                "PROJECT_PATH": str(REPO), "MSCODEBASE_DATA_DIR": str(DATA),
                "MSCODEBASE_DENSE_OFF": "true"})
    params = StdioServerParameters(command=str(PY), args=["-u", "-m", "src.main"],
                                   env=env, cwd=str(INSTALL))
    try:
        async with stdio_client(params, errlog=open(os.devnull, "w")) as (r, w):
            async with ClientSession(r, w) as s:
                await asyncio.wait_for(s.initialize(), timeout=180)
                out = text_of(await s.call_tool("intel_trigger_reindex",
                                                {"mode": "full"}))
                job = (re.search(r"Job ID:\s*`?([0-9a-fA-F]+)`?", out) or [None, ""])[1]
                for _ in range(120):
                    await asyncio.sleep(2)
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
                print("chunks:", re.findall(r'"total_chunks"\s*:\s*(\d+)', h))
                print("symbols:", re.findall(r'"symbol_index_count"\s*:\s*(\d+)', h))
                info = text_of(await s.call_tool("get_symbol_info",
                                                 {"query": "Session.send"}))
                print("symbol info:", info[:400].replace("\n", " "))
    finally:
        shutil.rmtree(REPO, ignore_errors=True)
        shutil.rmtree(DATA, ignore_errors=True)
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
