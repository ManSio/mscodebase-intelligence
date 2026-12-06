"""Call every MCP tool once against the installed build on a throwaway project.

Not a unit test: it answers "does the installed server accept and execute this
tool, or reject/timeout?" Destructive tools run only against the temp project.

Usage:
    python experiments/e2e-audit-2026-12-05/tool_smoke.py
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
HERE = Path(__file__).resolve().parent
INSTALL = Path(os.environ.get("LOCALAPPDATA", "")) / "Zed" / "extensions" / "mscodebase-intelligence"
CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def text_of(res) -> str:
    return "".join(c.text for c in res.content if hasattr(c, "text"))


def make_project(root: Path) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    (root / "app.py").write_text(
        "def target():\n    return 1\n\n\ndef caller():\n    return target()\n",
        encoding="utf-8",
    )
    (root / "README.md").write_text("# smoke project\n\ntarget lives here\n", encoding="utf-8")
    (root / "pyproject.toml").write_text('[project]\nname = "smoke"\n', encoding="utf-8")
    subprocess.run(["git", "init", "-q"], cwd=str(root), check=True, creationflags=CREATE_NO_WINDOW)
    subprocess.run(["git", "add", "."], cwd=str(root), check=True, creationflags=CREATE_NO_WINDOW)
    subprocess.run(
        ["git", "-c", "user.name=smoke", "-c", "user.email=smoke@example.invalid",
         "commit", "--no-verify", "-q", "-m", "smoke fixture"],
        cwd=str(root), check=True, creationflags=CREATE_NO_WINDOW,
    )
    return root


def tool_args(project: Path) -> dict[str, dict]:
    f = str(project / "app.py")
    base = {
        "project_root": str(project),
        "file_path": f,
        "path": str(project),
        "line": 1,
        "col": 0,
        "query": "target",
        "symbol": "target",
        "name": "target",
        "target": "target",
        "pattern": "def $F",
        "error_message": "smoke failure: boom",
        "action_id": "missing",
        "task_id": "missing",
        "node_id": "missing",
        "reason": "smoke",
        "component": "smoke",
        "symptom": "s",
        "root_cause": "r",
        "fix": "f",
        "success": False,
        "section": "facts",
        "data_json": "{}",
        "symbol_name": "caller",
        "project_name": "smoke",
        "action_type": "index_sync",
        "task_type": "bug_correlation",
        "intent": "symbol",
        "intent_hint": "auto",
        "targets": ["target"],
        "mode": "fast",
        "scope": "code",
        "impact_token": "missing",
        "new_name": "renamed",
        "old_name": "target",
        "symbol": "target",
        "to_file": str(project / "app.py"),
        "anchor_symbol": "target",
        "new_code": "def target():\n    return 2\n",
        "start_line": 1,
        "end_line": 2,
        "absolute_path": f,
        "max_commits": 1,
        "limit": 5,
        "top_k": 3,
        "depth": 2,
        "dry_run": True,
        "part": "patch",
        "wait_ms": 1000,
        "action": "status",
        "query_type": "callers",
        "file_paths": [f],
        "file_path": f,
        "explain": False,
        "extra_pytest_args": [],
        "trace_timeout": 10,
        "status": "active",
        "include_retracted": False,
        "days": 1,
        "max_matches": 3,
        "context_lines": 1,
        "top_communities": 3,
    }
    per_tool = {
        "ack_impact": {"file_path": f, "impact_token": "missing"},
        "auto_update_docs": {"project_root": str(project)},
        "bootstrap_pipeline": {"project_root": str(project), "trace_timeout": 10},
        "bump_version": {"project_root": str(project), "dry_run": True, "part": "patch"},
        "codebase": {"action": "status", "path": str(project)},
        "cross_project_deps": {"action": "deps", "project_name": "smoke"},
        "cross_repo_search": {"query": "target"},
        "detect_communities": {},
        "dual_arm_health_check": {"project_root": str(project)},
        "find_duplicates": {"project_root": str(project)},
        "find_similar_bugs": {"error_message": "smoke failure: boom"},
        "generate_chunk_summaries": {"project_root": str(project)},
        "generate_docs": {"project_root": str(project)},
        "get_action_receipt": {"action_id": "missing"},
        "get_bug_correlation": {"file_path": f},
        "get_context": {"intent": "explain", "targets": ["target"]},
        "get_health_report": {"project_root": str(project)},
        "get_hotspots": {"project_root": str(project)},
        "get_logs": {"project_root": str(project)},
        "get_repo_map": {"project_root": str(project)},
        "get_repo_rank": {"project_root": str(project)},
        "get_runtime_counters": {},
        "get_symbol_info": {"query": "target"},
        "get_task_status": {"task_id": "missing"},
        "graph_query": {"action": "callers", "target": "target"},
        "grep_code": {"query": "target"},
        "impact_analysis": {"symbol": "target"},
        "install_git_hooks": {"project_root": str(project), "action": "install"},
        "intel_add_memory_node": {"section": "facts", "data_json": "{}"},
        "intel_analyze_incident": {"error_message": "smoke failure: boom"},
        "intel_auto_collect_adrs": {"max_commits": 1},
        "intel_code_topology": {"symbol_name": "caller"},
        "intel_execution_timeline": {"limit": 5},
        "intel_explain_project_state": {"project_root": str(project)},
        "intel_get_hotspots": {},
        "intel_get_job_status": {"job_id": "missing"},
        "intel_get_project_context": {"project_root": str(project)},
        "intel_get_project_memory": {"project_root": str(project)},
        "intel_get_runtime_status": {},
        "intel_get_telemetry": {"days": 1},
        "intel_log_incident": {
            "component": "smoke", "symptom": "s", "root_cause": "r",
            "fix": "f", "success": False,
        },
        "intel_predict_root_cause": {"error_message": "smoke failure: boom"},
        "intel_reset_index": {},
        "intel_restore_memory_node": {"node_id": "missing", "reason": "smoke"},
        "intel_retract_memory_node": {"node_id": "missing", "reason": "smoke"},
        "intel_supersede_memory_node": {"node_id": "missing", "reason": "smoke"},
        "intel_tool_health": {},
        "intel_trigger_reindex": {"mode": "incremental"},
        "investigate": {"query": "where is target defined"},
        "lsp_document_symbols": {"file_path": f},
        "lsp_find_definition": {"file_path": f, "line": 1},
        "lsp_find_references": {"file_path": f, "line": 1},
        "lsp_get_code_actions": {"file_path": f, "line": 1},
        "lsp_get_diagnostics": {"file_path": f, "wait_ms": 1000},
        "lsp_get_type_info": {"file_path": f, "line": 1},
        "notify_change": {"file_path": f},
        "plan_search": {"query": "target", "project_root": str(project)},
        "predict_change": {"project_root": str(project)},
        "read_live_file": {"file_path": f},
        "refresh_db_connection": {},
        "scan_changes": {"project_root": str(project)},
        "search_code": {"query": "target", "mode": "fast"},
        "set_project": {"project_root": str(project)},
        "stale_detector": {},
        "structural_search": {"project_root": str(project), "pattern": "def $F"},
        "submit_background_task": {"task_type": "bug_correlation", "project_root": str(project)},
        "tool_help": {"query": "search"},
        "verify_action": {"action_type": "index_sync"},
    }
    return per_tool


async def main() -> int:
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    tmp = Path(tempfile.mkdtemp(prefix="mscb-toolsmoke-"))
    project = make_project(tmp / "project")
    data = tmp / "data"
    data.mkdir()
    chunks = tmp / "chunks.db"
    env = dict(os.environ)
    env.update({
        "PYTHONPATH": str(INSTALL),
        "PYTHONUTF8": "1",
        "PROJECT_PATH": str(project),
        "MSCODEBASE_PROJECT_PATH": str(project),
        "MSCODEBASE_DATA_DIR": str(data),
        "MSCODEBASE_CHUNKS_DB": str(chunks),
        "MSCODEBASE_DENSE_OFF": "true",
        "MSCODEBASE_AUTODOC": "0",
    })
    params = StdioServerParameters(
        command=str(INSTALL / "venv" / "Scripts" / "pythonw.exe"),
        args=["-u", "-m", "src.main"], env=env, cwd=str(INSTALL),
    )
    args_by_tool = tool_args(project)
    results: list[dict] = []
    async with stdio_client(params) as (r, w):
        async with ClientSession(r, w) as s:
            await asyncio.wait_for(s.initialize(), timeout=120)
            listed = await s.list_tools()
            listed_names = [t.name for t in listed.tools]
            contract = json.loads(
                (REPO / "docs" / "MCP_CONTRACT.json").read_text(encoding="utf-8")
            )["tools"]
            names = [t["name"] for t in contract]
            print(
                f"LISTED {len(listed_names)} tools; CONTRACT {len(names)} tools; "
                f"hidden={len(set(names) - set(listed_names))}",
                flush=True,
            )

            # Warm the index once so search/graph tools are meaningful.
            try:
                await asyncio.wait_for(
                    s.call_tool("intel_trigger_reindex", {"mode": "incremental"}),
                    timeout=30,
                )
                await asyncio.sleep(3)
            except Exception as exc:  # noqa: BLE001
                print(f"WARMUP failed: {type(exc).__name__}: {exc}", flush=True)

            # set_project switches the active index to a fresh (empty) DB, so
            # it must go last — before the destructive reset — or search tools
            # after it would see an empty table for harness reasons.
            tail = {"set_project", "intel_reset_index"}
            order = [n for n in names if n not in tail] + [n for n in names if n in tail]
            for name in order:
                args = args_by_tool.get(name, {})
                t0 = time.monotonic()
                status, excerpt = "ok", ""
                try:
                    res = await asyncio.wait_for(
                        s.call_tool(name, args),
                        timeout=60 if name == "bootstrap_pipeline" else 30,
                    )
                    body = text_of(res)
                    excerpt = body[:140].replace("\n", " ")
                    # Published artifact: no home paths, no fake versions that
                    # the stale-detector would read as project claims.
                    excerpt = re.sub(
                        r"[A-Za-z]:[\\/]+Users[\\/]+[^\s]+", "<TMP>", excerpt
                    )
                    excerpt = excerpt.replace("misha", "owner")
                    excerpt = re.sub(r"\b\d+\.\d+\.\d+\b", "<version>", excerpt)
                    if getattr(res, "isError", False):
                        status = "isError"
                except asyncio.TimeoutError:
                    status, excerpt = "timeout", ">30s"
                except Exception as exc:  # noqa: BLE001
                    status, excerpt = "error", f"{type(exc).__name__}: {exc}"[:140]
                ms = round((time.monotonic() - t0) * 1000)
                results.append({
                    "tool": name, "status": status, "ms": ms, "excerpt": excerpt,
                    "args": sorted(args),
                })
                print(f"{status:7} {ms:>6}ms {name}", flush=True)

    summary = {
        "listed": len(names),
        "called": len(results),
        "ok": sum(1 for x in results if x["status"] == "ok"),
        "isError": sum(1 for x in results if x["status"] == "isError"),
        "timeout": sum(1 for x in results if x["status"] == "timeout"),
        "error": sum(1 for x in results if x["status"] == "error"),
        "not_called": sorted(set(names) - {x["tool"] for x in results}),
    }
    (HERE / "tool_smoke_results.json").write_text(
        json.dumps({"summary": summary, "results": results}, ensure_ascii=False, indent=1),
        encoding="utf-8",
    )
    lines = ["# 69-tool smoke (installed build)", "", f"listed={summary['listed']} called={summary['called']}",
             f"ok={summary['ok']} isError={summary['isError']} timeout={summary['timeout']} error={summary['error']}", "",
             "| tool | status | ms | excerpt |", "|---|---|---|---|"]
    for x in results:
        lines.append(f"| {x['tool']} | {x['status']} | {x['ms']} | {x['excerpt'][:80]} |")
    (HERE / "tool_smoke_results.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(json.dumps(summary, ensure_ascii=False), flush=True)
    shutil.rmtree(tmp, ignore_errors=True)
    return 0 if summary["error"] == 0 and summary["not_called"] == [] else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
