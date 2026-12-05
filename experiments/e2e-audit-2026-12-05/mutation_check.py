"""Mutation check: each new regression test must fail when its fix is removed.

Runs one mutation at a time, restores the file in finally, and verifies the
restored bytes. No background servers, no console windows.
"""
from __future__ import annotations

import hashlib
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
PY = REPO / "venv" / "Scripts" / "python.exe"

MUTATIONS = [
    (
        "src/core/indexing/indexer.py",
        "if self._chunk_store is not None and not _force_parse:",
        "if self._chunk_store is not None:",
        "tests/test_text_index_symbol_rebuild.py::test_empty_graph_forces_parse_of_hash_unchanged_files",
    ),
    (
        "src/core/task_queue.py",
        "if task.timeout_sec:",
        "if False:",
        "tests/test_task_queue_timeout.py::test_task_timeout_reaches_terminal_state",
    ),
    (
        "src/core/auto_doc_updater.py",
        "    env = os.getenv(\"MSCODEBASE_AUTODOC\", \"\").strip().lower()",
        "    return True\n    env = os.getenv(\"MSCODEBASE_AUTODOC\", \"\").strip().lower()",
        "tests/test_autodoc_gate.py::test_foreign_project_is_refused",
    ),
    (
        "src/core/embedder_lease.py",
        "        entry[\"ts\"] = time.time()\n        pids[str(pid)] = entry",
        "        entry[\"count\"] = int(entry.get(\"count\", 0)) + 1\n        entry[\"ts\"] = time.time()\n        pids[str(pid)] = entry",
        "tests/test_embedder_lease.py::test_refresh_does_not_add_refcount",
    ),
]


def run_pytest(test: str) -> int:
    proc = subprocess.run(
        [str(PY), "-X", "utf8", "-m", "pytest", test, "-q", "--no-header"],
        cwd=str(REPO),
        capture_output=True,
        text=True,
        timeout=180,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    return proc.returncode


def main() -> int:
    failures: list[str] = []
    for rel, old, new, test in MUTATIONS:
        path = REPO / rel
        original = path.read_bytes()
        digest = hashlib.sha256(original).hexdigest()
        text = original.decode("utf-8").replace("\r\n", "\n")
        if old not in text:
            failures.append(f"{rel}: mutation anchor not found")
            continue
        mutated = text.replace(old, new, 1)
        if mutated == text:
            failures.append(f"{rel}: replacement did not change text")
            continue
        try:
            path.write_text(mutated, encoding="utf-8", newline="")
            rc = run_pytest(test)
            outcome = "RED (expected)" if rc != 0 else "GREEN (test is decorative!)"
            print(f"{rel}: {outcome} :: {test}")
            if rc == 0:
                failures.append(f"{test}: stayed green on mutated code")
        finally:
            path.write_bytes(original)
            restored = hashlib.sha256(path.read_bytes()).hexdigest()
            if restored != digest:
                failures.append(f"{rel}: restore hash mismatch")
    print("MUTATION RESULT:", "PASS" if not failures else "FAIL")
    for item in failures:
        print(" -", item)
    return 0 if not failures else 1


if __name__ == "__main__":
    sys.exit(main())
