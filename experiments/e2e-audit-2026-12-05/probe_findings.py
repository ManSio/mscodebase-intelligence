"""Focused re-checks for the e2e failures."""
import asyncio
import json
import os
import sys
import time
from pathlib import Path

PROJECT = Path(r"D:\Project\MSCodeBase")
INSTALL = Path(os.environ["LOCALAPPDATA"]) / "Zed" / "extensions" / "mscodebase-intelligence"
DATA = Path(r"D:\mscodebase-data")
PY = INSTALL / "venv" / "Scripts" / "python.exe"


def text_of(res) -> str:
    return "".join(c.text for c in res.content if hasattr(c, "text"))


def params(project, data):
    from mcp import StdioServerParameters
    env = dict(os.environ)
    env.update({"PYTHONPATH": str(INSTALL), "PYTHONUTF8": "1",
                "PROJECT_PATH": str(project), "MSCODEBASE_DATA_DIR": str(data),
                "MSCODEBASE_DENSE_OFF": "true"})
    return StdioServerParameters(command=str(PY), args=["-u", "-m", "src.main"],
                                 env=env, cwd=str(INSTALL))


async def main() -> int:
    from mcp import ClientSession
    from mcp.client.stdio import stdio_client
    async with stdio_client(params(PROJECT, DATA), errlog=open(os.devnull, "w")) as (r, w):
        async with ClientSession(r, w) as s:
            await asyncio.wait_for(s.initialize(), timeout=120)

            async def call(name, args, timeout=180):
                t = time.perf_counter()
                try:
                    res = await asyncio.wait_for(s.call_tool(name, args), timeout=timeout)
                    return text_of(res), round((time.perf_counter()-t)*1000)
                except Exception as exc:  # noqa: BLE001
                    return f"ERROR {type(exc).__name__}: {exc}", round((time.perf_counter()-t)*1000)

            h, ms = await call("get_health_report", {})
            for line in h.splitlines():
                if "last_commit" in line:
                    print("HEALTH last_commit:", line.strip(), f"({ms} ms)")

            inv, ms = await call("investigate", {"query": "where is the precommit gate", "limit": 8})
            print("=" * 20, "investigate", ms, "ms")
            print(inv[:2200])

            for args in (
                {"action": "query", "query_type": "callers", "target": "create_service_collection"},
                {"action": "query", "query_type": "callers", "name": "create_service_collection"},
                {"action": "query", "query": "create_service_collection"},
            ):
                out, ms = await call("graph_query", args)
                print("=" * 12, "graph", args, ms, "ms")
                print(out[:900])

            for label in ("cold", "warm"):
                out, ms = await call("search_code", {
                    "query": "zzzz_no_such_symbol_98765", "mode": "fast", "limit": 5})
                print(f"ABSENT {label}: {ms} ms :: {out[:160]!r}")

            sandbox = Path(os.environ["TEMP"]) / "mscb-index-probe"
            if sandbox.exists():
                import shutil; shutil.rmtree(sandbox, ignore_errors=True)
            (sandbox / "src").mkdir(parents=True)
            (sandbox / "src" / "app.py").write_text("def hello():\n    return 1\n", encoding="utf-8")
            sdata = Path(os.environ["TEMP"]) / "mscb-index-probe-data"
            if sdata.exists():
                import shutil; shutil.rmtree(sdata, ignore_errors=True)
            async with stdio_client(params(sandbox, sdata), errlog=open(os.devnull, "w")) as (r2, w2):
                async with ClientSession(r2, w2) as s2:
                    await asyncio.wait_for(s2.initialize(), timeout=120)
                    for args in ({"action": "index", "path": "project_dir"},
                                 {"action": "index", "path": str(sandbox)}):
                        try:
                            res = await asyncio.wait_for(s2.call_tool("codebase", args), 60)
                            print("INDEX", args, "->", text_of(res)[:400])
                        except Exception as exc:  # noqa: BLE001
                            print("INDEX", args, "ERROR", type(exc).__name__, exc)
                    for _ in range(20):
                        await asyncio.sleep(1)
                        try:
                            res = await asyncio.wait_for(s2.call_tool(
                                "search_code", {"query": "hello", "mode": "fast", "limit": 5}), 30)
                            txt = text_of(res)
                        except Exception as exc:  # noqa: BLE001
                            txt = f"ERROR {exc}"
                        if "app.py" in txt or "INDEX_NOT_READY" not in txt:
                            print("SANDBOX search after index:", txt[:300])
                            break
                    else:
                        print("SANDBOX search never became ready")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
