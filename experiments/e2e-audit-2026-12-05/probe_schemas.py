"""Print tool_help schemas for the tools the e2e harness will call."""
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
TOOLS = [
    "graph_query", "read_live_file", "get_context", "plan_search", "codebase",
    "get_symbol_info", "impact_analysis", "investigate", "notify_change",
    "intel_get_project_memory", "grep_code", "get_logs", "predict_change",
    "stale_detector", "get_repo_map",
]


def text_of(res) -> str:
    return "".join(c.text for c in res.content if hasattr(c, "text"))


async def main() -> int:
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    env = dict(os.environ)
    env.update({
        "PYTHONPATH": str(INSTALL), "PYTHONUTF8": "1",
        "PROJECT_PATH": str(PROJECT), "MSCODEBASE_DATA_DIR": str(DATA),
        "MSCODEBASE_DENSE_OFF": "true",
    })
    params = StdioServerParameters(
        command=str(PY), args=["-u", "-m", "src.main"], env=env, cwd=str(INSTALL)
    )
    res: dict[str, str] = {}
    async with stdio_client(params, errlog=open(os.devnull, "w")) as (r, w):
        async with ClientSession(r, w) as s:
            await asyncio.wait_for(s.initialize(), timeout=120)
            for name in TOOLS:
                try:
                    out = await asyncio.wait_for(
                        s.call_tool("tool_help", {"query": name}), timeout=60
                    )
                    res[name] = text_of(out)
                except Exception as exc:  # noqa: BLE001
                    res[name] = f"ERROR {type(exc).__name__}: {exc}"
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / "schemas.json").write_text(
        json.dumps(res, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    for name, text in res.items():
        print("=" * 16, name, "=" * 16)
        print(text[:1400])
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
