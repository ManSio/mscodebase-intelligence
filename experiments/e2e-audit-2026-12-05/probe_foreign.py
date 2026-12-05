"""Full e2e over external clones: index -> search/symbol/impact/investigate/git
-> write chain, with ground-truth checks and per-call timings.

Each repo runs in its own installed-server process with its own data dir, so the
live OpenCode session and its index are never touched.
"""
import asyncio
import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

INSTALL = Path(os.environ["LOCALAPPDATA"]) / "Zed" / "extensions" / "mscodebase-intelligence"
PY = INSTALL / "venv" / "Scripts" / "python.exe"
BASE = Path(os.environ["TEMP"]) / "mscb-foreign"
DATA_BASE = Path(os.environ["TEMP"]) / "mscb-foreign-data"
OUT = Path(r"D:\Project\MSCodeBase\experiments\e2e-audit-2026-12-05")

REPOS = [
    {
        "name": "requests", "language": "python",
        "symbol": "Session.send", "expect_file": "sessions.py",
        "grep": "def send", "question": "where is Session.send implemented",
        "docs_query": "requests session documentation",
    },
    {
        "name": "express", "language": "javascript",
        "symbol": "createApplication", "expect_file": "lib/express.js",
        "grep": "createApplication", "question": "where is createApplication defined",
        "docs_query": "express middleware documentation",
    },
    {
        "name": "ripgrep", "language": "rust",
        "symbol": "WalkBuilder", "expect_file": "walk.rs",
        "grep": "struct WalkBuilder", "question": "where is WalkBuilder defined",
        "docs_query": "ripgrep usage documentation",
    },
]
RESULTS: list[dict] = []


def text_of(res) -> str:
    return "".join(c.text for c in res.content if hasattr(c, "text"))


def head_of(repo: Path) -> str:
    out = subprocess.run(["git", "-C", str(repo), "rev-parse", "--short=7", "HEAD"],
                         capture_output=True, text=True, encoding="utf-8")
    return out.stdout.strip()


def params(repo: Path, data: Path):
    from mcp import StdioServerParameters
    env = dict(os.environ)
    env.update({"PYTHONPATH": str(INSTALL), "PYTHONUTF8": "1",
                "PROJECT_PATH": str(repo), "MSCODEBASE_DATA_DIR": str(data),
                "MSCODEBASE_DENSE_OFF": "true"})
    return StdioServerParameters(command=str(PY), args=["-u", "-m", "src.main"],
                                 env=env, cwd=str(INSTALL))


class Session:
    def __init__(self, repo: Path, data: Path):
        self.repo, self.data = repo, data

    async def __aenter__(self):
        from mcp import ClientSession
        from mcp.client.stdio import stdio_client
        self._stdio = stdio_client(params(self.repo, self.data),
                                   errlog=open(os.devnull, "w"))
        r, w = await self._stdio.__aenter__()
        self.s = ClientSession(r, w)
        await self.s.__aenter__()
        await asyncio.wait_for(self.s.initialize(), timeout=180)
        return self

    async def __aexit__(self, *exc):
        await self.s.__aexit__(*exc)
        await self._stdio.__aexit__(*exc)

    async def call(self, name: str, args: dict, timeout: float = 180) -> dict:
        t = time.perf_counter()
        try:
            res = await asyncio.wait_for(self.s.call_tool(name, args), timeout=timeout)
            return {"ok": True, "text": text_of(res), "error": "",
                    "ms": round((time.perf_counter() - t) * 1000)}
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "text": "", "error": f"{type(exc).__name__}: {exc}",
                    "ms": round((time.perf_counter() - t) * 1000)}


def record(repo: str, name: str, r: dict, expect=(), forbid=(), any_of=()) -> None:
    text = (r.get("text") or "").lower()
    missing = [e for e in expect if e.lower() not in text]
    leaked = [f for f in forbid if f.lower() in text]
    any_ok = not any_of or any(a.lower() in text for a in any_of)
    ok = r["ok"] and not missing and not leaked and any_ok
    RESULTS.append({"repo": repo, "name": name, "ok": ok, "ms": r["ms"],
                    "missing": missing, "leaked": leaked,
                    "any_of_missing": [] if any_ok else list(any_of),
                    "error": r["error"], "excerpt": (r["text"] or r["error"])[:500]})
    print(f"[{'PASS' if ok else 'FAIL'}] {repo}: {name} ({r['ms']} ms)"
          + (f" missing={missing}" if missing else "")
          + (f" leaked={leaked}" if leaked else "")
          + (f" error={r['error'][:100]}" if r["error"] else ""))


async def index_repo(s: Session) -> tuple[bool, str]:
    r = await s.call("intel_trigger_reindex", {"mode": "full"}, timeout=120)
    if not r["ok"]:
        return False, r["error"]
    m = re.search(r"Job ID:\s*`?([0-9a-fA-F]+)`?", r["text"])
    job = m.group(1) if m else ""
    deadline = time.monotonic() + 900
    while time.monotonic() < deadline:
        await asyncio.sleep(3)
        h = await s.call("get_health_report", {}, timeout=60)
        chunks = re.findall(r'"total_chunks":\s*(\d+)', h["text"])
        if job:
            st = await s.call("intel_get_job_status", {"job_id": job}, timeout=60)
            low = st["text"].lower()
            if "completed" in low or "failed" in low or "error" in low:
                return "completed" in low, f"job {job}: {st['text'][:200]}"
        if chunks and int(chunks[0]) > 0 and not job:
            await asyncio.sleep(5)
            return True, f"chunks={chunks[0]}"
    return False, "index timeout"


async def run_repo(spec: dict) -> None:
    name = spec["name"]
    repo = BASE / name
    data = DATA_BASE / name
    shutil.rmtree(data, ignore_errors=True)
    data.mkdir(parents=True, exist_ok=True)
    head = head_of(repo)
    marker = f"e2e_marker_{name}_20261205"
    async with Session(repo, data) as s:
        t = time.perf_counter()
        ok, detail = await index_repo(s)
        RESULTS.append({"repo": name, "name": "index: full reindex",
                        "ok": ok, "ms": round((time.perf_counter() - t) * 1000),
                        "detail": detail, "head": head})
        print(f"[{'PASS' if ok else 'FAIL'}] {name}: index ({detail})")
        if not ok:
            return
        h = await s.call("get_health_report", {})
        record(name, "health after index", h,
               expect=['"total_chunks"', '"write_capable": true'])
        r = await s.call("search_code", {"query": spec["symbol"], "mode": "fast",
                                         "limit": 5})
        record(name, "search: known symbol", r, expect=[spec["expect_file"]])
        r = await s.call("search_code", {"query": "zzzz_absent_symbol_98765",
                                         "mode": "fast", "limit": 5})
        record(name, "search: absent is not invented", r,
               forbid=[spec["expect_file"]])
        r = await s.call("get_symbol_info", {"query": spec["symbol"]})
        record(name, "symbol: definition", r, expect=[spec["expect_file"]])
        r = await s.call("impact_analysis", {"symbol": spec["symbol"], "depth": 2})
        record(name, "impact: structured answer", r, expect=["affected_files"])
        r = await s.call("investigate", {"query": spec["question"], "limit": 5})
        record(name, "investigate: answers with evidence", r,
               expect=[spec["expect_file"]])
        r = await s.call("grep_code", {"pattern": spec["grep"], "scope": "code",
                                       "max_results": 5})
        record(name, "grep: ground-truth regex", r, expect=[spec["expect_file"]])
        r = await s.call("search_code", {"query": spec["docs_query"],
                                         "mode": "quality", "limit": 5})
        record(name, "search: docs query returns something", r,
               any_of=["readme", "doc", "guide", "usage"])
        r = await s.call("codebase", {"action": "git", "path": "log"})
        record(name, "git: log matches clone HEAD", r, expect=[head])
        r = await s.call("read_live_file", {
            "file_path": str(repo / spec["expect_file"]),
            "start_line": 1, "end_line": 3})
        record(name, "read_live_file: exact file", r,
               expect=[spec["expect_file"].split("/")[-1]])
        marker_file = repo / "e2e_marker.py"
        marker_file.write_text(f"def {marker}():\n    return '{marker}'\n",
                               encoding="utf-8")
        r = await s.call("notify_change", {"file_path": str(marker_file)})
        await asyncio.sleep(2)
        r = await s.call("search_code", {"query": marker, "mode": "fast", "limit": 5})
        record(name, "write: new file is searchable", r,
               expect=["e2e_marker.py"])
        marker_file.unlink()
        r = await s.call("notify_change", {"file_path": str(marker_file)})
        await asyncio.sleep(2)
        r = await s.call("search_code", {"query": marker, "mode": "fast", "limit": 5})
        record(name, "write: deleted file is gone", r,
               forbid=["e2e_marker.py"])


async def main() -> int:
    OUT.mkdir(parents=True, exist_ok=True)
    for spec in REPOS:
        print("=" * 24, spec["name"], "=" * 24)
        await run_repo(spec)
    passed = sum(1 for r in RESULTS if r.get("ok"))
    report = {"at": time.strftime("%Y-%m-%dT%H:%M:%S"),
              "repos": [r["name"] for r in REPOS],
              "total": len(RESULTS), "passed": passed,
              "failed": len(RESULTS) - passed, "results": RESULTS}
    (OUT / "foreign-results.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\nFOREIGN E2E: {passed}/{len(RESULTS)} passed")
    return 0 if passed == len(RESULTS) else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
