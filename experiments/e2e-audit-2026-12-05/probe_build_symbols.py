"""Does scan_changes/bootstrap build the symbol graph after a chunks-only reindex?"""
import asyncio
import json
import os
import re
import sys
from pathlib import Path

INSTALL = Path(os.environ["LOCALAPPDATA"]) / "Zed" / "extensions" / "mscodebase-intelligence"
PY = INSTALL / "venv" / "Scripts" / "python.exe"
REPO = Path(os.environ["TEMP"]) / "mscb-foreign" / "requests"
DATA = Path(os.environ["TEMP"]) / "mscb-foreign-data" / "requests"


def text_of(res) -> str:
    return "".join(c.text for c in res.content if hasattr(c, "text"))


async def health(s):
    h = text_of(await s.call_tool("get_health_report", {}))
    return {k: (re.findall(rf'"{k}"\s*:\s*("?[^",}}]+"?)', h) or ["?"])[0]
            for k in ("total_chunks", "symbol_index_count")}


async def main() -> int:
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client
    env = dict(os.environ)
    env.update({"PYTHONPATH": str(INSTALL), "PYTHONUTF8": "1",
                "PROJECT_PATH": str(REPO), "MSCODEBASE_DATA_DIR": str(DATA),
                "MSCODEBASE_DENSE_OFF": "true"})
    params = StdioServerParameters(command=str(PY), args=["-u", "-m", "src.main"],
                                   env=env, cwd=str(INSTALL))
    async with stdio_client(params, errlog=open(os.devnull, "w")) as (r, w):
        async with ClientSession(r, w) as s:
            await asyncio.wait_for(s.initialize(), timeout=180)
            print("before:", await health(s))
            out = text_of(await s.call_tool("scan_changes", {"project_root": str(REPO)}))
            print("scan_changes:", out[:700])
            task = re.search(r'"task_id"\s*:\s*"([^"]+)"', out) or re.search(
                r"task[_ ]id[`:\s]+([0-9a-fA-F-]{6,})", out)
            for i in range(180):
                await asyncio.sleep(2)
                h = await health(s)
                if h["symbol_index_count"] not in ("0", "?"):
                    print("after", i * 2, "s:", h)
                    break
                if task:
                    st = text_of(await s.call_tool("get_task_status",
                                                   {"task_id": task.group(1)}))
                    if "completed" in st.lower() or "failed" in st.lower():
                        print("task:", st[:400])
            else:
                print("timeout; last:", await health(s))
            out = text_of(await s.call_tool("get_symbol_info", {"query": "Session.send"}))
            print("symbol:", out[:500].replace("\n", " "))
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
