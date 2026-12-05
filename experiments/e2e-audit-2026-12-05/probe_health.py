"""Probe the INSTALLED MSCodeBase MCP over stdio against the real project.

Read-only calls only. Prints tool inventory and health/status payloads.
"""
import asyncio
import json
import os
import sys
from pathlib import Path

PROJECT = Path(r"D:\Project\MSCodeBase")
INSTALL = Path(os.environ["LOCALAPPDATA"]) / "Zed" / "extensions" / "mscodebase-intelligence"
DATA = Path(r"D:\mscodebase-data")
PY = INSTALL / "venv" / "Scripts" / "python.exe"
OUT = PROJECT / "experiments" / "e2e-audit-2026-12-05"


def text_of(res) -> str:
    return "".join(c.text for c in res.content if hasattr(c, "text"))


def params():
    from mcp import StdioServerParameters
    env = dict(os.environ)
    env.update({
        "PYTHONPATH": str(INSTALL),
        "PYTHONUTF8": "1",
        "PROJECT_PATH": str(PROJECT),
        "MSCODEBASE_DATA_DIR": str(DATA),
        "MSCODEBASE_DENSE_OFF": "true",
    })
    return StdioServerParameters(
        command=str(PY), args=["-u", "-m", "src.main"], env=env, cwd=str(INSTALL)
    )


async def main() -> int:
    from mcp import ClientSession
    from mcp.client.stdio import stdio_client

    async with stdio_client(params(), errlog=open(os.devnull, "w")) as (r, w):
        async with ClientSession(r, w) as s:
            await asyncio.wait_for(s.initialize(), timeout=120)
            out = {}
            for name, args in (
                ("tool_help", {}),
                ("get_health_report", {}),
                ("codebase", {"action": "index", "path": "status"}),
            ):
                try:
                    res = await asyncio.wait_for(s.call_tool(name, args), timeout=180)
                    out[name] = text_of(res)
                except Exception as exc:  # noqa: BLE001
                    out[name] = f"ERROR {type(exc).__name__}: {exc}"
            OUT.mkdir(parents=True, exist_ok=True)
            (OUT / "health.json").write_text(
                json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8"
            )
            for name, text in out.items():
                print("=" * 20, name, "=" * 20)
                print(text[:2500])
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
