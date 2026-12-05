"""Why do symbols/impact fail on requests while search works?"""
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
            h = text_of(await s.call_tool("get_health_report", {}))
            for key in ("total_chunks", "symbol_index_count", "total_symbols", "write_capable"):
                m = re.search(rf'"{key}"\s*:\s*("?[^",}}]+"?)', h)
                print("HEALTH", key, "=", m.group(1) if m else "?")
            for q in ("Session.send", "send", "requests.Session.send", "Session"):
                out = text_of(await s.call_tool("get_symbol_info", {"query": q}))
                print("=" * 12, q, "->", out[:500].replace("\n", " "))
            out = text_of(await s.call_tool("grep_code", {
                "pattern": "def send", "scope": "code", "max_results": 5}))
            print("=" * 12, "grep def send ->", out[:500])
            out = text_of(await s.call_tool("codebase", {"action": "index", "path": "status"}))
            print("=" * 12, "index status ->", out[:700])
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
