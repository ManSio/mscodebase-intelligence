"""End-to-end probe of the installed MSCodeBase MCP on the real project.

Read-only against D:\\Project\\MSCodeBase (the live host holds the write lock),
plus an isolated sandbox for index -> notify_change -> search -> delete.
Every check records the raw answer, duration and a verdict against ground
truth from the filesystem/git, not against the server's own claims.
"""
import asyncio
import json
import os
import shutil
import sys
import tempfile
import time
from pathlib import Path

PROJECT = Path(r"D:\Project\MSCodeBase")
INSTALL = Path(os.environ["LOCALAPPDATA"]) / "Zed" / "extensions" / "mscodebase-intelligence"
DATA = Path(r"D:\mscodebase-data")
PY = INSTALL / "venv" / "Scripts" / "python.exe"
OUT = PROJECT / "experiments" / "e2e-audit-2026-12-05"
RESULTS: list[dict] = []


def text_of(res) -> str:
    return "".join(c.text for c in res.content if hasattr(c, "text"))


def params(project: Path, data: Path):
    from mcp import StdioServerParameters
    env = dict(os.environ)
    env.update({
        "PYTHONPATH": str(INSTALL), "PYTHONUTF8": "1",
        "PROJECT_PATH": str(project), "MSCODEBASE_DATA_DIR": str(data),
        "MSCODEBASE_DENSE_OFF": "true",
    })
    return StdioServerParameters(
        command=str(PY), args=["-u", "-m", "src.main"],
        env=env, cwd=str(INSTALL),
    )


class Client:
    def __init__(self, project: Path, data: Path):
        self.project = project
        self.data = data

    async def __aenter__(self):
        from mcp import ClientSession
        from mcp.client.stdio import stdio_client
        self._stdio = stdio_client(params(self.project, self.data),
                                   errlog=open(os.devnull, "w"))
        self._read, self._write = await self._stdio.__aenter__()
        self.session = ClientSession(self._read, self._write)
        await self.session.__aenter__()
        await asyncio.wait_for(self.session.initialize(), timeout=120)
        return self

    async def __aexit__(self, *exc):
        await self.session.__aexit__(*exc)
        await self._stdio.__aexit__(*exc)

    async def call(self, name: str, args: dict, timeout: float = 120) -> dict:
        started = time.perf_counter()
        try:
            res = await asyncio.wait_for(
                self.session.call_tool(name, args), timeout=timeout
            )
            return {
                "tool": name, "args": args, "ok": True,
                "text": text_of(res), "error": "",
                "duration_ms": round((time.perf_counter() - started) * 1000),
            }
        except Exception as exc:  # noqa: BLE001
            return {
                "tool": name, "args": args, "ok": False,
                "text": "", "error": f"{type(exc).__name__}: {exc}",
                "duration_ms": round((time.perf_counter() - started) * 1000),
            }


def check(name: str, result: dict, expect=(), forbid=(), note: str = "") -> None:
    text = (result.get("text") or "").lower()
    missing = [e for e in expect if e.lower() not in text]
    leaked = [f for f in forbid if f.lower() in text]
    passed = result["ok"] and not missing and not leaked
    RESULTS.append({
        "name": name,
        "passed": passed,
        "tool": result["tool"],
        "duration_ms": result["duration_ms"],
        "missing": missing,
        "forbidden_hits": leaked,
        "error": result.get("error", ""),
        "note": note,
        "excerpt": (result.get("text") or result.get("error") or "")[:600],
    })
    status = "PASS" if passed else "FAIL"
    print(f"[{status}] {name} ({result['duration_ms']} ms)"
          + (f" missing={missing}" if missing else "")
          + (f" leaked={leaked}" if leaked else "")
          + (f" error={result['error'][:120]}" if result.get("error") else ""))


async def real_project() -> None:
    line1 = (PROJECT / "src" / "core" / "search" / "engine.py").read_text(
        encoding="utf-8").splitlines()[0]
    async with Client(PROJECT, DATA) as c:
        r = await c.call("get_health_report", {})
        check("health: index and commit", r,
              expect=['"total_chunks"', '"last_commit": "680c4f8"'],
              note="live host holds the write lock; read-only is expected")
        check("health: write mode is explicit", r, expect=['"write_capable": false'])

        r = await c.call("search_code", {"query": "create_service_collection",
                                         "mode": "fast", "limit": 5})
        check("search: known symbol -> definition file", r,
              expect=["di_container.py"])

        r = await c.call("search_code", {"query": "skip-gate-zero",
                                         "mode": "fast", "limit": 5})
        check("search: hyphenated identifier (P2-7 live)", r,
              expect=["verify_diary.py"])

        r = await c.call("search_code", {"query": "skip-gate-zero",
                                         "mode": "quality", "limit": 5})
        check("search: hyphenated identifier in quality mode", r,
              expect=["verify_diary.py"])

        r = await c.call("search_code", {"query": "where is the search pipeline",
                                         "mode": "quality", "limit": 5})
        check("search: docs question reaches pipeline doc", r,
              expect=["search_pipeline"])

        r = await c.call("search_code", {"query": "zzzz_no_such_symbol_98765",
                                         "mode": "fast", "limit": 5})
        check("search: absent subject is not invented", r,
              forbid=["di_container.py"],
              note="empty/abstain is acceptable; a code hit is not")

        r = await c.call("search_code", {"query": "", "mode": "fast"})
        check("search: empty query is refused", r, expect=["empty"])

        r = await c.call("investigate", {"query": "where is the precommit gate",
                                         "limit": 5})
        check("investigate: precommit gate (P2-1 live)", r,
              expect=["gates.py"], forbid=["cypher_sql.py"])
        check("investigate: generic 'gate' is not an identifier", r,
              expect=["identifiers: precommit"])

        r = await c.call("get_symbol_info", {"query": "create_service_collection"})
        check("symbol: definition + callers", r,
              expect=["create_service_collection", "di_container.py"])

        r = await c.call("impact_analysis",
                         {"symbol": "create_service_collection", "depth": 2})
        check("impact: archive/one-off excluded (P2-2 live)", r,
              expect=["affected_files"],
              forbid=["docs/research", "experiments/", "scripts/"])

        r = await c.call("grep_code", {"pattern": "class Searcher",
                                       "scope": "code", "max_results": 5})
        check("grep: AST code scope", r, expect=["engine.py"])

        r = await c.call("get_context", {"targets": ["create_service_collection"]})
        check("context: bundled sections", r,
              expect=["create_service_collection", "di_container.py"])

        r = await c.call("plan_search", {"query": "where is the rerank flag"})
        check("plan: machine-readable query plan", r,
              expect=["primary_query"])

        r = await c.call("codebase", {"action": "git", "path": "log"})
        check("git: log matches HEAD", r, expect=["680c4f8"])

        r = await c.call("intel_get_project_memory", {"limit": 3})
        check("memory: project memory is readable", r, expect=["memory"])

        r = await c.call("read_live_file", {
            "file_path": str(PROJECT / "src" / "core" / "search" / "engine.py"),
            "start_line": 1, "end_line": 3,
        })
        check("read_live_file: exact range", r, expect=[line1[:24]])

        r = await c.call("read_live_file",
                         {"absolute_path": r"C:\Windows\win.ini"})
        check("read_live_file: path boundary is fail-closed", r,
              expect=["outside", "not allowed", "запрещ", "отказ"],
              note="any explicit refusal counts; content is a failure")

        r = await c.call("graph_query", {
            "action": "callers", "target": "create_service_collection",
        })
        if r["ok"] and "caller" not in (r["text"] or "").lower():
            r2 = await c.call("graph_query", {
                "query_type": "callers", "name": "create_service_collection",
            })
            if r2["ok"]:
                r = r2
        check("graph: callers for a known symbol", r,
              expect=["di_container", "caller"])

        r = await c.call("get_repo_map", {"max_files": 20})
        check("hidden tool: callable by name", r, expect=["repo", "file"])

        r = await c.call("tool_help", {"query": "get_repo_map"})
        check("discovery: hidden tool has a schema", r, expect=["inputSchema"])

        r = await c.call("no_such_tool_xyz", {})
        check("errors: unknown tool is refused", r,
              expect=["error", "unknown", "not found"])


def sandbox_project() -> Path:
    root = Path(tempfile.mkdtemp(prefix="mscb-e2e-"))
    (root / "src").mkdir()
    (root / "src" / "app.py").write_text(
        "def hello():\n    return 'hello-world'\n", encoding="utf-8")
    (root / "README.md").write_text("# sandbox\n", encoding="utf-8")
    return root


async def sandbox() -> None:
    root = sandbox_project()
    data = Path(tempfile.mkdtemp(prefix="mscb-e2e-data-"))
    try:
        async with Client(root, data) as c:
            r = await c.call("codebase", {"action": "index",
                                          "path": str(root)}, timeout=240)
            check("sandbox: index a fresh project", r,
                  expect=["index"], note="2 files, isolated data dir")

            r = await c.call("get_health_report", {})
            check("sandbox: write-capable when it owns the lock", r,
                  expect=['"write_capable": true'])

            r = await c.call("search_code", {"query": "hello-world",
                                             "mode": "fast", "limit": 5})
            check("sandbox: indexed code is searchable", r,
                  expect=["app.py"])

            (root / "src" / "app.py").write_text(
                "def hello():\n    return 'hello-world'\n\n"
                "def goodbye_marker():\n    return 'goodbye-marker'\n",
                encoding="utf-8")
            r = await c.call("notify_change",
                             {"file_path": str(root / "src" / "app.py")})
            await asyncio.sleep(2)
            r = await c.call("search_code", {"query": "goodbye-marker",
                                             "mode": "fast", "limit": 5})
            check("sandbox: notify_change makes new code searchable", r,
                  expect=["app.py"])

            (root / "src" / "app.py").unlink()
            r = await c.call("notify_change",
                             {"file_path": str(root / "src" / "app.py")})
            await asyncio.sleep(2)
            r = await c.call("search_code", {"query": "goodbye-marker",
                                             "mode": "fast", "limit": 5})
            check("sandbox: deleted file is no longer served", r,
                  forbid=["app.py"])
    finally:
        shutil.rmtree(root, ignore_errors=True)
        shutil.rmtree(data, ignore_errors=True)


async def main() -> int:
    OUT.mkdir(parents=True, exist_ok=True)
    await real_project()
    await sandbox()
    passed = sum(1 for r in RESULTS if r["passed"])
    report = {
        "at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "project": str(PROJECT),
        "head": "680c4f8",
        "total": len(RESULTS),
        "passed": passed,
        "failed": len(RESULTS) - passed,
        "results": RESULTS,
    }
    (OUT / "e2e-results.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\nE2E: {passed}/{len(RESULTS)} passed")
    return 0 if passed == len(RESULTS) else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
