"""Learn the reindex job shape on a foreign clone (requests)."""
import asyncio
import json
import os
import re
import sys
import time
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
    DATA.mkdir(parents=True, exist_ok=True)
    async with stdio_client(params, errlog=open(os.devnull, "w")) as (r, w):
        async with ClientSession(r, w) as s:
            await asyncio.wait_for(s.initialize(), timeout=120)
            h = text_of(await s.call_tool("get_health_report", {}))
            print("health total_chunks:", re.findall(r'"total_chunks":\s*(\d+)', h))
            t = time.perf_counter()
            res = text_of(await s.call_tool("intel_trigger_reindex", {"mode": "full"}))
            print(f"trigger ({time.perf_counter()-t:.1f}s):", res[:800])
            m = re.search(r'"job_id"\s*:\s*"([^"]+)"', res)
            if not m:
                print("no job_id; waiting for health to change")
                for _ in range(120):
                    await asyncio.sleep(2)
                    h = text_of(await s.call_tool("get_health_report", {}))
                    n = re.findall(r'"total_chunks":\s*(\d+)', h)
                    print("chunks:", n)
                    if n and int(n[0]) > 0:
                        break
                return 0
            job = m.group(1)
            for _ in range(150):
                await asyncio.sleep(2)
                st = text_of(await s.call_tool("intel_get_job_status", {"job_id": job}))
                print("status:", st[:300].replace("\n", " "))
                if any(k in st.lower() for k in ("completed", "failed", "error", "cancelled")):
                    break
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
