"""Can scan_changes alone index a fresh foreign project and build symbols?"""
import asyncio
import os
import re
import shutil
import sys
import tempfile
from pathlib import Path

INSTALL = Path(os.environ["LOCALAPPDATA"]) / "Zed" / "extensions" / "mscodebase-intelligence"
PY = INSTALL / "venv" / "Scripts" / "python.exe"


def text_of(res) -> str:
    return "".join(c.text for c in res.content if hasattr(c, "text"))


async def main() -> int:
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client
    root = Path(tempfile.mkdtemp(prefix="mscb-scan-"))
    data = Path(tempfile.mkdtemp(prefix="mscb-scan-data-"))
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

    try:
        async with stdio_client(params, errlog=open(os.devnull, "w")) as (r, w):
            async with ClientSession(r, w) as s:
                await asyncio.wait_for(s.initialize(), timeout=120)
                print("before:", await health(s))
                try:
                    out = await asyncio.wait_for(
                        s.call_tool("scan_changes", {"project_root": str(root)}),
                        timeout=90)
                    print("scan:", text_of(out)[:500])
                except Exception as exc:  # noqa: BLE001
                    print("scan ERROR:", type(exc).__name__, exc)
                for _ in range(30):
                    await asyncio.sleep(1)
                    h = await health(s)
                    if h["symbol_index_count"] not in ("0", "?"):
                        break
                print("after:", await health(s))
                sym = text_of(await s.call_tool("get_symbol_info", {"query": "target"}))
                print("symbol:", sym[:300].replace("\n", " "))
    finally:
        shutil.rmtree(root, ignore_errors=True)
        shutil.rmtree(data, ignore_errors=True)
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
