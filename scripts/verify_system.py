#!/usr/bin/env python3
"""User-facing acceptance check for the installed MSCodeBase build.

One command, no mocks:
  1. verify the install root has the server and a GUI-subsystem launcher;
  2. start the installed server on a throwaway project (pythonw, no window);
  3. full index, then exact symbol / callers / impact / search / zero-answer;
  4. print a PASS/FAIL table and exit 1 on any failure.

Usage:
    python scripts/verify_system.py
    python scripts/verify_system.py --install-root <path>
"""
from __future__ import annotations

import argparse
import asyncio
import os
import re
import shutil
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_INSTALL = Path(os.environ.get("LOCALAPPDATA", "")) / "Zed" / "extensions" / "mscodebase-intelligence"

PROJECT_FILES = {
    "app.py": (
        "def target():\n"
        "    return 1\n"
        "\n"
        "def caller():\n"
        "    return target()\n"
    ),
}


def text_of(res) -> str:
    return "".join(c.text for c in res.content if hasattr(c, "text"))


def _server_params(install: Path, project: Path, data: Path, chunks: Path):
    from mcp import StdioServerParameters

    env = dict(os.environ)
    env.update({
        "PYTHONPATH": str(install),
        "PYTHONUTF8": "1",
        "MSCODEBASE_PROJECT_PATH": str(project),
        "PROJECT_PATH": str(project),
        "MSCODEBASE_DATA_DIR": str(data),
        "MSCODEBASE_CHUNKS_DB": str(chunks),
        "MSCODEBASE_DENSE_OFF": "true",
        "MSCODEBASE_AUTODOC": "0",
    })
    py = install / "venv" / "Scripts" / "pythonw.exe"
    if not py.exists():
        py = install / "venv" / "Scripts" / "python.exe"
    return StdioServerParameters(
        command=str(py), args=["-u", "-m", "src.main"], env=env, cwd=str(install)
    )


def check_install(install: Path) -> list[tuple[str, bool, str]]:
    rows = []
    rows.append(("install root exists", install.is_dir(), str(install)))
    rows.append(
        ("server entry src/main.py", (install / "src" / "main.py").is_file(), "")
    )
    pyw = install / "venv" / "Scripts" / "pythonw.exe"
    rows.append(("pythonw launcher", pyw.is_file(), str(pyw)))
    if os.name == "nt":
        exe = install / "venv" / "Scripts" / "mscodebase-mcp.exe"
        same = False
        if exe.is_file() and pyw.is_file():
            same = exe.stat().st_size == pyw.stat().st_size
        rows.append(("mscodebase-mcp.exe is GUI-sized", same, str(exe)))
    return rows


async def run_checks(install: Path) -> list[tuple[str, bool, str]]:
    from mcp.client.stdio import stdio_client

    from mcp import ClientSession

    rows: list[tuple[str, bool, str]] = []
    tmp = Path(tempfile.mkdtemp(prefix="mscb-verify-"))
    project = tmp / "project"
    data = tmp / "data"
    chunks = tmp / "chunks" / "chunks.db"
    project.mkdir()
    data.mkdir()
    chunks.parent.mkdir()
    for name, body in PROJECT_FILES.items():
        (project / name).write_bytes(body.encode("utf-8"))

    try:
        async with stdio_client(
            _server_params(install, project, data, chunks),
            errlog=open(tmp / "stderr.log", "w", encoding="utf-8", errors="replace"),
        ) as (read, write):
            async with ClientSession(read, write) as session:
                await asyncio.wait_for(session.initialize(), timeout=180)

                trig = text_of(await session.call_tool("intel_trigger_reindex", {"mode": "full"}))
                job = (re.search(r"Job ID:\s*`?([0-9a-fA-F]+)`?", trig) or [None, ""])[1]
                status = ""
                deadline = time.monotonic() + 120
                while job and time.monotonic() < deadline:
                    status = text_of(
                        await session.call_tool("intel_get_job_status", {"job_id": job})
                    )
                    if "completed" in status.lower() or "failed" in status.lower():
                        break
                    await asyncio.sleep(0.25)
                rows.append(
                    ("full index terminal", "completed" in status.lower(), status[:100].replace("\n", " "))
                )

                health = text_of(await session.call_tool("get_health_report", {}))
                symbols = re.findall(r'"symbol_index_count"\s*:\s*(\d+)', health)
                sym_count = int(symbols[0]) if symbols else -1
                rows.append(("symbols rebuilt", sym_count > 0, f"symbols={sym_count}"))

                info = text_of(await session.call_tool("get_symbol_info", {"query": "target"}))
                rows.append(
                    ("exact definition", "app.py" in info and "line 1" in info, info[:120].replace("\n", " "))
                )

                impact = text_of(await session.call_tool("impact_analysis", {"symbol": "target"}))
                rows.append(
                    ("impact callers", "direct callers:  1" in impact, impact[:100].replace("\n", " "))
                )

                t0 = time.monotonic()
                search = text_of(
                    await session.call_tool(
                        "search_code", {"query": "target", "mode": "fast", "limit": 3}
                    )
                )
                search_ms = round((time.monotonic() - t0) * 1000)
                rows.append(
                    ("identifier search", "app.py" in search and search_ms < 3000, f"{search_ms} ms")
                )

                t0 = time.monotonic()
                zero = text_of(
                    await session.call_tool(
                        "search_code",
                        {"query": "qzxv_9f3k_absent_token", "mode": "fast", "limit": 2},
                    )
                )
                zero_ms = round((time.monotonic() - t0) * 1000)
                clean = "grep fallback" not in zero.lower() and "corrupted" not in zero.lower()
                rows.append(("zero stays zero", clean and zero_ms < 3000, f"{zero_ms} ms"))

                grep = text_of(
                    await session.call_tool("grep_code", {"query": "target"})
                )
                rows.append(("grep_code query alias", "target" in grep, grep[:80].replace("\n", " ")))

                rows.append(
                    ("no docs written", not (project / "docs").exists(), "")
                )
                return rows
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def main() -> int:
    parser = argparse.ArgumentParser(description="Verify the installed MSCodeBase build")
    parser.add_argument("--install-root", default=str(DEFAULT_INSTALL))
    args = parser.parse_args()
    install = Path(args.install_root)
    try:
        if sys.stdout.encoding and sys.stdout.encoding.lower() != "utf-8":
            sys.stdout.reconfigure(encoding="utf-8")
    except Exception:  # noqa: BLE001 — stdout without reconfigure still prints ASCII
        pass

    rows = check_install(install)
    if all(ok for _, ok, _ in rows):
        rows += asyncio.run(run_checks(install))

    print(f"🧪 MSCodeBase installed verification — {install}")
    print("━" * 64)
    for name, ok, detail in rows:
        mark = "✅" if ok else "❌"
        print(f"  {mark} {name}" + (f" — {detail}" if detail else ""))
    failed = [name for name, ok, _ in rows if not ok]
    print("━" * 64)
    print(f"{'VERIFY PASS' if not failed else 'VERIFY FAIL'} ({len(rows) - len(failed)}/{len(rows)})")
    return 0 if not failed else 1


if __name__ == "__main__":
    sys.exit(main())
