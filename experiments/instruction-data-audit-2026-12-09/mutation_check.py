"""Mutation check: each guard must turn its test red (rc=1 exactly).

rc=3/4/5 mean the harness did not measure the guard and must NOT count as pass.
Restores every file in a finally block. Works on Windows and POSIX.
"""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
_VENV_PY = ROOT / "venv" / "Scripts" / "python.exe"
PY = _VENV_PY if _VENV_PY.exists() else Path(sys.executable)

BACKUP_SUFFIX = ".mkbak"


def _backup(path: Path) -> Path:
    return path.with_name(path.name + BACKUP_SUFFIX)


def _restore_stale_backups() -> None:
    """If a previous run was killed mid-mutation, the finally never ran.

    The backup file is the authority: restore and remove it before measuring.
    """
    for _name, path, _old, _new, _test in CASES:
        bak = _backup(path)
        if bak.is_file():
            path.write_text(bak.read_text(encoding="utf-8"), encoding="utf-8")
            bak.unlink()
            print(f"[{path.name}] restored stale backup from a killed run")


CASES = [
    (
        "cypher return allowlist",
        ROOT / "src/core/search/cypher_sql.py",
        '        if len(parts) == 1 and _IDENT_RE.fullmatch(ref):\n            return ref',
        "        return ref  # MUTATION: pre-fix behaviour",
        "tests/test_cypher_engine.py::TestCypherErrors::test_backtick_identifier_is_not_pasted_into_sql",
    ),
    (
        "cypher variable allowlist",
        ROOT / "src/core/search/cypher_sql.py",
        '        left_var = _sql_ident(path.left.variable or f"n{path_idx * 2}", "node variable")',
        '        left_var = path.left.variable or f"n{path_idx * 2}"  # MUTATION',
        "tests/test_cypher_engine.py::TestCypherErrors::test_backtick_variable_is_not_pasted_into_from",
    ),
    (
        "cypher alias expression",
        ROOT / "src/core/search/cypher_sql.py",
        "                if _SAFE_ALIAS_RE.fullmatch(item.expression):",
        "                if True:  # MUTATION",
        "tests/test_cypher_engine.py::TestCypherErrors::test_return_expression_is_not_pasted_into_alias",
    ),
    (
        "remote fail-closed",
        ROOT / "src/remote_main.py",
        '        if os.environ.get(_INSECURE_ENV, "").strip() != "1":',
        "        if False:  # MUTATION",
        "tests/test_remote_main.py::test_insecure_loopback_requires_optin",
    ),
    (
        "ws token plumbing",
        ROOT / "src/remote_main.py",
        "        return LiveSyncServer(services, token=token)",
        "        return LiveSyncServer(services)  # MUTATION",
        "tests/test_remote_main.py::test_live_sync_gets_the_http_token",
    ),
    (
        "ws containment (change)",
        ROOT / "src/sync/server.py",
        '        if root is None or not _is_within(ap, root):\n'
        '            await self._send(\n'
        '                websocket,\n'
        '                {"type": "error", "message": "change: abs_path outside registered root"},\n'
        '            )',
        '        if False:  # MUTATION\n'
        '            await self._send(\n'
        '                websocket,\n'
        '                {"type": "error", "message": "change: abs_path outside registered root"},\n'
        '            )',
        "tests/test_live_sync_server.py::test_change_outside_registered_root_rejected",
    ),
    (
        "ws containment (save)",
        ROOT / "src/sync/server.py",
        '        if root is None or not _is_within(ap, root):\n'
        '            await self._send(\n'
        '                websocket,\n'
        '                {"type": "error", "message": "save: abs_path outside registered root"},\n'
        '            )',
        '        if False:  # MUTATION\n'
        '            await self._send(\n'
        '                websocket,\n'
        '                {"type": "error", "message": "save: abs_path outside registered root"},\n'
        '            )',
        "tests/test_live_sync_server.py::test_save_outside_root_rejected",
    ),
    (
        "ws dirty filter",
        ROOT / "src/sync/server.py",
        '            if ap and d.get("content") is not None and _is_within(ap, root_path):',
        '            if ap and d.get("content") is not None:  # MUTATION',
        "tests/test_live_sync_server.py::test_hello_dirty_outside_root_ignored",
    ),
    (
        "ws save root source",
        ROOT / "src/sync/server.py",
        "        await self._reindex_file(root, Path(ap).resolve())",
        '        await self._reindex_file(Path(msg.get("root") or root).resolve(), Path(ap).resolve())  # MUTATION',
        "tests/test_live_sync_server.py::test_save_ignores_root_from_message",
    ),
    (
        "ws close guard",
        ROOT / "src/sync/server.py",
        "        if ap and root is not None and _is_within(ap, root):",
        "        if ap:  # MUTATION",
        "tests/test_live_sync_server.py::test_close_from_other_root_keeps_buffer",
    ),
    (
        "ws system root",
        ROOT / "src/sync/server.py",
        "        if is_forbidden_root(root_path):",
        "        if False:  # MUTATION",
        "tests/test_live_sync_server.py::test_hello_rejects_system_or_home_root",
    ),
    (
        "home parent root",
        ROOT / "src/core/utils/path_safety.py",
        "        candidates.append(Path.home().parent)",
        "        pass  # MUTATION",
        "tests/test_root_guards.py::test_parent_of_home_is_forbidden",
    ),
]


def main() -> int:
    _restore_stale_backups()
    failures = 0
    for name, path, old, new, test in CASES:
        original = path.read_text(encoding="utf-8")
        if old not in original:
            print(f"[{name}] ANCHOR NOT FOUND — mutation not applied")
            failures += 1
            continue
        bak = _backup(path)
        bak.write_text(original, encoding="utf-8")
        try:
            path.write_text(original.replace(old, new, 1), encoding="utf-8")
            try:
                r = subprocess.run(
                    [str(PY), "-m", "pytest", test, "-q", "--no-header", "-p", "no:cacheprovider"],
                    cwd=ROOT, capture_output=True, text=True, encoding="utf-8",
                    errors="replace", timeout=120,
                )
            except subprocess.TimeoutExpired:
                print(f"[{name}] TIMEOUT — harness did not measure the guard")
                failures += 1
                continue
            tail = (r.stdout or "").strip().splitlines()[-1:] or ["<no output>"]
            if r.returncode == 1:
                verdict = "RED (ok)"
            elif r.returncode == 0:
                verdict = "GREEN (guard is not tested!)"
            else:
                verdict = "UNMEASURED (harness, not the guard)"
            print(f"[{name}] rc={r.returncode} {verdict} :: {tail[0][:80]}")
            if r.returncode != 1:
                failures += 1
        finally:
            path.write_text(original, encoding="utf-8")
            bak.unlink(missing_ok=True)
    print(f"\nRESULT: {len(CASES) - failures}/{len(CASES)} guards red")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
