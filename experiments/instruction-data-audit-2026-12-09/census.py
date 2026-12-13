"""Census of instruction/data channels in MSCodeBase (read-only).

Sink classes follow the XERJ instruction/data whitebox test:
a sink is dangerous when DATA keeps INSTRUCTION power on the same channel.
This script only *counts and locates* sites; judgement is done by reading them.

Usage: python experiments/instruction-data-audit-2026-12-09/census.py [root]
Output: JSON to stdout (stable order) so numbers are reproducible.
"""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path

CHANNELS = {
    # channel: {pattern name: regex}
    "sql": {
        "execute_dynamic": r"\.executemany?\(|\.executescript\(",
        "sql_keyword_in_string": r"(?i)\b(SELECT|INSERT\s+INTO|UPDATE\s+\w+\s+SET|DELETE\s+FROM|PRAGMA|ATTACH|VACUUM)\b",
        "fts5_match": r"(?i)\bMATCH\b",
        "sql_interp": r"(?s)f[\"']{1,3}[^\"']*\{[^}]+\}[^\"']*(?i:SELECT|FROM|WHERE|MATCH|LIMIT|ORDER)",
    },
    "fs_path": {
        "path_ctor": r"(?<![\w.])Path\(",
        "os_path_join": r"os\.path\.join\(",
        "resolve": r"\.resolve\(",
        "containment": r"is_relative_to|commonpath|\.startswith\(",
        "traversal_check": r"[\"']\.\.[\"']|\.\./|\.\.\\\\|is_safe|safe_path|validate_path|_guard_path",
    },
    "process": {
        "spawn": r"subprocess\.(run|Popen|call|check_output|check_call)|os\.system\(|os\.popen\(",
        "shell_true": r"shell\s*=\s*True",
        "git_invocation": r"[\"']git[\"']|git\s+-C|git\s+clone|git\s+worktree",
    },
    "deser": {
        "yaml_load": r"yaml\.load\(|yaml\.unsafe_load",
        "pickle": r"pickle\.loads?\(|joblib\.load|dill\.load",
        "torch": r"torch\.load|onnxruntime|from_pretrained",
        "json_loads": r"json\.loads?\(",
    },
    "dyn_code": {
        "eval_exec": r"(?<![\w.])(eval|exec)\(",
        "compile": r"(?<![\w.])compile\(",
    },
    "net": {
        "http_client": r"requests\.(get|post|put|delete|Session)|httpx\.|urllib\.request|aiohttp",
        "url_from_input": r"url\s*=\s*(?:request|params|args|payload|query)|clone_url|repo_url",
    },
    "secrets": {
        "secret_ref": r"(?i)api[_-]?key|access[_-]?token|secret|password|authorization",
        "log_call": r"logger?\.(info|debug|warning|error)\(|print\(",
        "env_dump": r"os\.environ\.items\(\)|dict\(os\.environ\)|getenv\([^)]*\)\s*\)",
    },
    "concurrency": {
        "lock": r"asyncio\.Lock|threading\.(?:Lock|RLock)|\.write_lock|filelock|fcntl|msvcrt",
        "await": r"\bawait\b",
        "exists_then_act": r"\.exists\(\)|\.is_file\(\)|\.is_dir\(\)",
        "atomic_write": r"os\.replace\(|NamedTemporaryFile|mkstemp",
    },
}

SKIP_DIRS = {"__pycache__", ".pytest_cache", ".ruff_cache", "node_modules", "venv", ".git"}


def walk(root: Path):
    for p in sorted(root.rglob("*.py")):
        if any(part in SKIP_DIRS for part in p.parts):
            continue
        yield p


def main() -> int:
    root = Path(sys.argv[1] if len(sys.argv) > 1 else "src")
    if not root.exists():
        print(f"root not found: {root}", file=sys.stderr)
        return 2

    results = {ch: {name: [] for name in pats} for ch, pats in CHANNELS.items()}
    files = list(walk(root))
    lines_total = 0
    for f in files:
        try:
            text = f.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        lines_total += text.count("\n") + 1
        for ch, pats in CHANNELS.items():
            for name, rx in pats.items():
                for m in re.finditer(rx, text):
                    line = text.count("\n", 0, m.start()) + 1
                    results[ch][name].append(f"{f.as_posix()}:{line}")

    summary = {
        "root": root.as_posix(),
        "files": len(files),
        "lines": lines_total,
        "channels": {
            ch: {name: {"count": len(hits), "files": len({h.rsplit(':', 1)[0] for h in hits})}
                 for name, hits in pats.items()}
            for ch, pats in results.items()
        },
    }
    out = {"summary": summary, "hits": results}
    if len(sys.argv) > 2:
        Path(sys.argv[2]).write_text(
            json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8"
        )
    print(json.dumps(summary, ensure_ascii=False, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
