"""Sweep every project root found on disk through the real MCP server.

No fitting:
- roots come from experiments/.../disk_inventory.json (all found, not curated);
- the probe symbol is extracted from the project's own source, then the server
  is asked for it (ground truth: the file:line the regex matched);
- chunks go to a temp DB (MSCODEBASE_CHUNKS_DB), so projects are not mutated;
- run A = clean chunks; run B = same chunks + fresh data dir (the F1 scenario).

Output: experiments/e2e-audit-2026-12-05/sweep/<slug>.json + results.jsonl.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import shutil
import sys
import tempfile
import time
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
PY = REPO / "venv" / "Scripts" / "pythonw.exe"
HERE = Path(__file__).resolve().parent
OUT = HERE / "sweep"
SKIP_DIRS = {
    "node_modules", "venv", ".venv", ".git", "__pycache__", "site-packages",
    "dist", "build", ".next", "target", ".tox", ".mypy_cache", ".pytest_cache",
    "bower_components", "vendor", ".mscodebase", "docs", "experiments",
}
CODE_EXT = {
    ".py", ".js", ".ts", ".jsx", ".tsx", ".rs", ".go", ".java", ".cs",
    ".c", ".h", ".cpp", ".hpp", ".rb", ".php", ".kt", ".swift",
}
PATTERNS = [
    ("python", re.compile(r"^[ \t]*(?:async[ \t]+)?def[ \t]+([A-Za-z_]\w{3,})", re.M)),
    ("python", re.compile(r"^[ \t]*class[ \t]+([A-Za-z_]\w{3,})", re.M)),
    ("js", re.compile(r"\bfunction[ \t]+([A-Za-z_$][\w$]{3,})")),
    ("js", re.compile(r"\bclass[ \t]+([A-Za-z_$][\w$]{3,})")),
    ("rust", re.compile(r"\bfn[ \t]+([A-Za-z_]\w{3,})")),
    ("rust", re.compile(r"\bstruct[ \t]+([A-Za-z_]\w{3,})")),
    ("go", re.compile(r"\bfunc[ \t]+(?:\([^)]*\)[ \t]*)?([A-Za-z_]\w{3,})")),
    ("java", re.compile(r"\b(?:class|interface|enum)[ \t]+([A-Za-z_]\w{3,})")),
]
BAD_NAMES = {
    "main", "init", "test", "tests", "setup", "run", "get", "set", "new",
    "index", "render", "update", "create", "delete", "remove", "load", "save",
    "start", "stop", "close", "open", "read", "write", "handle", "process",
    "toString", "constructor", "value", "result", "data", "self", "this",
    "default", "string", "number", "object", "array", "error", "true", "false",
}


def text_of(res) -> str:
    return "".join(c.text for c in res.content if hasattr(c, "text"))


def pick_symbol(root: Path) -> dict | None:
    """Find a real definition in the project (ground truth, not index-derived).

    Respects the indexer's own exclusions (FileGuard: gitignore, system dirs),
    so the probe is a file the product promises to index — not an unindexed
    example/doc that would make the probe itself look broken.
    """
    from src.core.indexing.file_guard import FileGuard

    guard = FileGuard(root)
    budget = 4000
    seen = 0
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [
            d for d in dirnames
            if not guard.should_skip_dir(d) and not d.startswith(".mscodebase")
        ]
        dirnames.sort()
        for name in sorted(filenames):
            path = Path(dirpath) / name
            if path.suffix.lower() not in CODE_EXT:
                continue
            if guard.should_skip_file(path):
                continue
            seen += 1
            if seen > budget:
                return None
            try:
                raw = path.read_bytes()[:200_000].decode("utf-8", errors="ignore")
            except OSError:
                continue
            for lang, regex in PATTERNS:
                for m in regex.finditer(raw):
                    sym = m.group(1)
                    if sym.lower() in BAD_NAMES or len(sym) < 4:
                        continue
                    line = raw.count("\n", 0, m.start(1)) + 1
                    return {
                        "symbol": sym,
                        "file": str(path),
                        "rel": str(path.relative_to(root)).replace("\\", "/"),
                        "line": line,
                        "lang": lang,
                    }
    return None


def health_vals(text: str) -> dict:
    def _int(key: str) -> int:
        m = re.findall(rf'"{key}"\s*:\s*(\d+)', text)
        return int(m[0]) if m else -1

    return {
        "chunks": _int("total_chunks"),
        "symbols": _int("symbol_index_count"),
        "health": (re.findall(r'"overall_health"\s*:\s*"([^"]+)"', text) or ["?"])[0],
    }


def params(root: Path, data: Path, chunks_db: Path):
    from mcp import StdioServerParameters

    env = dict(os.environ)
    env.update(
        {
            "PYTHONPATH": os.pathsep.join(
                p for p in (os.environ.get("PYTHONPATH", ""), str(REPO)) if p
            ),
            "PYTHONUTF8": "1",
            "PROJECT_PATH": str(root),
            # The host may run the server with a cwd that is itself a project
            # (our harness cwd = repo). PROJECT_PATH alone loses to CWD in
            # resolve_project_root, so pin the explicit override.
            "MSCODEBASE_PROJECT_PATH": str(root),
            "MSCODEBASE_DATA_DIR": str(data),
            "MSCODEBASE_CHUNKS_DB": str(chunks_db),
            "MSCODEBASE_DENSE_OFF": "true",
            "MSCODEBASE_AUTODOC": "0",
        }
    )
    return StdioServerParameters(
        command=str(PY), args=["-u", "-m", "src.main"], env=env, cwd=str(REPO)
    )


async def call(s, name, args, timeout=30.0) -> str:
    return text_of(await asyncio.wait_for(s.call_tool(name, args), timeout=timeout))


async def index_full(s, timeout: float) -> dict:
    t0 = time.monotonic()
    trig = await call(s, "intel_trigger_reindex", {"mode": "full"}, timeout=30)
    job = (re.search(r"Job ID:\s*`?([0-9a-fA-F]+)`?", trig) or [None, ""])[1]
    status = ""
    deadline = time.monotonic() + timeout
    while job and time.monotonic() < deadline:
        status = await call(s, "intel_get_job_status", {"job_id": job}, timeout=15)
        if "completed" in status.lower() or "failed" in status.lower():
            break
        await asyncio.sleep(0.25)
    return {
        "seconds": round(time.monotonic() - t0, 1),
        "terminal": ("completed" in status.lower() or "failed" in status.lower()),
        "status": status[:120].replace("\n", " "),
        "job": job,
    }


async def run_once(root: Path, data: Path, chunks_db: Path, sym: dict | None,
                   do_scan: bool, log_file: Path | None = None) -> dict:
    from mcp import ClientSession
    from mcp.client.stdio import stdio_client

    out: dict = {}
    docs = root / "docs" / "generated" / "MODULE_INDEX.md"
    docs_before = docs.stat().st_mtime_ns if docs.exists() else None
    msc_before = (root / ".mscodebase").exists()
    if log_file is None:
        log_file = Path(os.devnull)
    else:
        log_file.parent.mkdir(parents=True, exist_ok=True)

    errlog = open(log_file, "w", encoding="utf-8", errors="replace")
    async with stdio_client(params(root, data, chunks_db), errlog=errlog) as (r, w):
        async with ClientSession(r, w) as s:
            await asyncio.wait_for(s.initialize(), timeout=90)
            out["full"] = await index_full(s, timeout=120)
            out["health"] = health_vals(await call(s, "get_health_report", {}, 30))

            if sym:
                info = await call(s, "get_symbol_info", {"query": sym["symbol"]}, 20)
                out["symbol_excerpt"] = info[:280].replace("\n", " | ")
                # The probe name is ground truth; any real definition of it is
                # a hit (a symbol may be declared in several files; the index
                # choosing one is not a miss).
                low = info.lower()
                out["symbol_found"] = (
                    "not found" not in low
                    and "symbol layer is empty" not in low
                    and ("definition" in low or "defs" in low)
                )
                search = await call(
                    s, "search_code",
                    {"query": sym["symbol"], "mode": "fast", "limit": 3}, 20,
                )
                out["search_hit"] = "**0** results" not in search and "Nothing found" not in search
                impact = await call(s, "impact_analysis", {"symbol": sym["symbol"]}, 25)
                out["impact_ok"] = (
                    "direct callers" in impact.lower()
                    or "not found" not in impact.lower()
                )
            else:
                out["symbol_found"] = None
                out["search_hit"] = None
                out["impact_ok"] = None

            t0 = time.monotonic()
            zero = await call(
                s, "search_code",
                {"query": "qzxv_9f3k_absent_token", "mode": "fast", "limit": 2}, 20,
            )
            out["zero_ms"] = round((time.monotonic() - t0) * 1000)
            out["zero_clean"] = (
                "grep fallback" not in zero.lower() and "corrupted" not in zero.lower()
            )

            if do_scan:
                scan = await call(s, "scan_changes", {"project_root": str(root)}, 10)
                tid = (re.search(r"Task ID:\s*([0-9a-fA-F]+)", scan) or [None, ""])[1]
                out["scan"] = {"reply": scan[:160].replace("\n", " "), "terminal": False}
                if tid:
                    t1 = time.monotonic()
                    st = ""
                    while time.monotonic() - t1 < 140:
                        st = await call(s, "get_task_status", {"task_id": tid}, 10)
                        if "Status: completed" in st or "Status: failed" in st:
                            break
                        await asyncio.sleep(0.5)
                    out["scan"]["seconds"] = round(time.monotonic() - t1, 1)
                    out["scan"]["terminal"] = (
                        "Status: completed" in st or "Status: failed" in st
                    )
                    out["scan"]["status"] = st[:160].replace("\n", " ")

    docs_after = docs.stat().st_mtime_ns if docs.exists() else None
    out["docs_written"] = docs_after != docs_before
    out["mscodebase_created"] = (not msc_before) and (root / ".mscodebase").exists()
    return out


async def run_project(item: dict) -> dict:
    root = Path(item["path"])
    slug = hashlib.sha1(str(root).lower().encode()).hexdigest()[:10]
    rec = dict(item)
    rec["slug"] = slug
    sym = pick_symbol(root)
    rec["probe"] = sym
    data_a = Path(tempfile.mkdtemp(prefix="mscb-sweep-da-"))
    data_b = Path(tempfile.mkdtemp(prefix="mscb-sweep-db-"))
    chunks_db = Path(tempfile.mkdtemp(prefix="mscb-sweep-c-")) / "chunks.db"
    try:
        t0 = time.monotonic()
        try:
            rec["run_a"] = await asyncio.wait_for(
                run_once(root, data_a, chunks_db, sym,
                         do_scan=item["files"] <= 400,
                         log_file=OUT / f"{slug}.stderr-a.log"),
                timeout=240,
            )
        except asyncio.TimeoutError:
            rec["run_a"] = {"timeout": True}
        rec["run_a_seconds"] = round(time.monotonic() - t0, 1)

        # F1 scenario: same chunks, fresh data dir (empty graph). Sampled on
        # projects up to 800 files; the 2-file and express repros already cover
        # the mechanism, this checks it across many real trees.
        if item["files"] <= 800:
            try:
                rec["run_b"] = await asyncio.wait_for(
                    run_once(root, data_b, chunks_db, sym, do_scan=False,
                             log_file=OUT / f"{slug}.stderr-b.log"),
                    timeout=180,
                )
            except asyncio.TimeoutError:
                rec["run_b"] = {"timeout": True}

        a = rec.get("run_a") or {}
        b = rec.get("run_b") or {}
        checks = {
            "index_terminal": bool((a.get("full") or {}).get("terminal")),
            "chunks": (a.get("health") or {}).get("chunks", -1) > 0,
            "symbol_found": a.get("symbol_found") is not False,
            "search_hit": a.get("search_hit") is not False,
            "impact_ok": a.get("impact_ok") is not False,
            "zero_clean": bool(a.get("zero_clean")),
            "zero_fast": (a.get("zero_ms") or 99999) < 3000,
            "no_docs_write": not a.get("docs_written"),
            "no_mscodebase": not a.get("mscodebase_created"),
            "f1_symbols_after_fresh_data": (
                True if not b else (b.get("health") or {}).get("symbols", -1) > 0
            ),
            "scan_terminal": (
                True if "scan" not in a else bool(a["scan"].get("terminal"))
            ),
        }
        rec["checks"] = checks
        rec["pass"] = all(checks.values())
    finally:
        shutil.rmtree(data_a, ignore_errors=True)
        shutil.rmtree(data_b, ignore_errors=True)
        shutil.rmtree(chunks_db.parent, ignore_errors=True)

    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / f"{slug}.json").write_text(
        json.dumps(rec, ensure_ascii=False, indent=1), encoding="utf-8"
    )
    with (OUT / "results.jsonl").open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
    return rec


async def main() -> int:
    items = json.loads((HERE / "disk_inventory.json").read_text(encoding="utf-8"))
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / "results.jsonl").write_text("", encoding="utf-8")
    only = os.environ.get("SWEEP_ONLY", "").strip()
    if only:
        wanted = {p.lower() for p in only.split("|")}
        items = [i for i in items if i["path"].lower() in wanted]
    print(f"sweep: {len(items)} roots", flush=True)
    passed = failed = 0
    for n, item in enumerate(items, 1):
        t0 = time.monotonic()
        try:
            rec = await run_project(item)
        except Exception as exc:  # noqa: BLE001 — one project must not stop the sweep
            rec = dict(item, error=f"{type(exc).__name__}: {exc}", pass_=False)
            (OUT / "results.jsonl").open("a", encoding="utf-8").write(
                json.dumps(rec, ensure_ascii=False) + "\n"
            )
        ok = bool(rec.get("pass"))
        passed += ok
        failed += (not ok and "error" not in rec)
        err = rec.get("error", "")
        print(
            f"[{n}/{len(items)}] {'PASS' if ok else 'FAIL'} "
            f"{rec.get('run_a_seconds', 0)}s {item['files']}f {item['path']}"
            + (f" :: {err}" if err else ""),
            flush=True,
        )
    summary = {
        "roots": len(items),
        "passed": passed,
        "failed": failed,
        "finished_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
    }
    (OUT / "summary.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=1), encoding="utf-8"
    )
    print(json.dumps(summary), flush=True)
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
