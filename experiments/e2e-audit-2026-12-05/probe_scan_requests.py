"""scan_changes alone on a real 130-file clone, fresh data, health polling only."""
import asyncio
import os
import re
import shutil
import sys
import time
from pathlib import Path

INSTALL = Path(os.environ["LOCALAPPDATA"]) / "Zed" / "extensions" / "mscodebase-intelligence"
PY = INSTALL / "venv" / "Scripts" / "python.exe"
REPO = Path(os.environ["TEMP"]) / "mscb-foreign" / "requests"
DATA = Path(os.environ["TEMP"]) / "mscb-foreign-data" / "requests-scan"


def text_of(res) -> str:
    return "".join(c.text for c in res.content if hasattr(c, "text"))


async def main() -> int:
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client
    shutil.rmtree(DATA, ignore_errors=True)
    DATA.mkdir(parents=True, exist_ok=True)
    env = dict(os.environ)
    env.update({"PYTHONPATH": str(INSTALL), "PYTHONUTF8": "1",
                "PROJECT_PATH": str(REPO), "MSCODEBASE_DATA_DIR": str(DATA),
                "MSCODEBASE_DENSE_OFF": "true"})
    params = StdioServerParameters(command=str(PY), args=["-u", "-m", "src.main"],
                                   env=env, cwd=str(INSTALL))

    async def health(s):
        h = text_of(await s.call_tool("get_health_report", {}))
        return {k: (re.findall(rf'"{k}"\s*:\s*("?[^",}}]+"?)', h) or ["?"])[0]
                for k in ("total_chunks", "symbol_index_count")}

    t0 = time.perf_counter()
    async with stdio_client(params, errlog=open(os.devnull, "w")) as (r, w):
        async with ClientSession(r, w) as s:
            await asyncio.wait_for(s.initialize(), timeout=180)
            out = text_of(await asyncio.wait_for(
                s.call_tool("scan_changes", {"project_root": str(REPO)}), 90))
            print(f"scan start ({time.perf_counter()-t0:.1f}s):", out[:300])
            for i in range(120):
                await asyncio.sleep(2)
                h = await health(s)
                if h["symbol_index_count"] not in ("0", "?"):
                    print(f"symbols after {i*2}s: {h}")
                    break
            else:
                print("timeout, last:", await health(s))
            print(f"total {time.perf_counter()-t0:.1f}s")
            sym = text_of(await s.call_tool("get_symbol_info", {"query": "Session.send"}))
            print("symbol:", sym[:350].replace("\n", " "))
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
