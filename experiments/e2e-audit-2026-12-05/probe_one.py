"""One-project stdio debug: initialize + health + first 80 stderr lines."""
import asyncio
import os
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
PY = Path(os.environ.get("MSCB_PY", str(REPO / "venv" / "Scripts" / "python.exe")))
ROOT = Path(sys.argv[1])
DATA = Path(os.environ.get("TEMP", "/tmp")) / "mscb-one-data"
DATA.mkdir(parents=True, exist_ok=True)
CHUNKS = DATA / "chunks.db"


async def main():
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    env = dict(os.environ)
    env.update({
        "PYTHONPATH": str(REPO), "PYTHONUTF8": "1",
        "MSCODEBASE_PROJECT_PATH": str(ROOT), "PROJECT_PATH": str(ROOT),
        "MSCODEBASE_DATA_DIR": str(DATA),
        "MSCODEBASE_CHUNKS_DB": str(CHUNKS),
        "MSCODEBASE_DENSE_OFF": "true", "MSCODEBASE_AUTODOC": "0",
    })
    params = StdioServerParameters(command=str(PY), args=["-u", "-m", "src.main"],
                                   env=env, cwd=str(ROOT))
    log = open(DATA / "stderr.log", "w", encoding="utf-8", errors="replace")
    try:
        async with stdio_client(params, errlog=log) as (r, w):
            async with ClientSession(r, w) as s:
                info = await asyncio.wait_for(s.initialize(), timeout=60)
                print("initialized", info.serverInfo)
                h = await s.call_tool("get_health_report", {})
                print("health", "".join(c.text for c in h.content)[:300])
    except BaseException as exc:
        print("ERROR", type(exc).__name__, exc)
        import traceback
        traceback.print_exc()
    finally:
        log.close()
        print("--- stderr tail ---")
        p = DATA / "stderr.log"
        if p.exists():
            lines = p.read_text(encoding="utf-8", errors="replace").splitlines()
            print("\n".join(lines[-80:]))


if __name__ == "__main__":
    asyncio.run(main())
