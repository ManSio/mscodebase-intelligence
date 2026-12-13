# Follow-up red-team: `is_forbidden_root` class bypass (2026-12-12)

Commit under review: `99de4a1` (instruction/data audit). Independent reviewer:
`CHANGES`, major at `src/core/utils/path_safety.py:94-98` + `src/sync/server.py:166-168`.
Red-team verdict: **NOT APPROVE**.

## Matrix (form × target state × OS × actor)

28 cells: 13 proven safe / **13 fails** / 2 untested (UNC `\\?\`, live SMB).
Detailed table is in the subagent result for session `ses_d953f65edffeoKX9H33FfdeG3r`.

## Confirmed bypass (owner-independent booleans)

- `is_forbidden_root('C:/Users')` = True
- `is_forbidden_root('C:/Users/<public>')` = False
- `is_forbidden_root('C:/Users/<default>')` = False

`server.py:168` uses that predicate for the WS `hello` root, so a sibling
profile is registered. Subsequent `change` with `abs_path` inside that root
writes into the global `LiveBuffer`; `system_tools.py:668-676` can return the
overlaid text without reading disk — «agent reads text that does not exist on
disk». `hello` also calls `_ensure_project` → `chunk_store.py:55` and creates
`<sibling-profile>/.mscodebase/chunks.db`.

Fails propagate to 7 call sites: `server.py:168`, `project_resolution.py:347,477`,
`chunk_store.py:46,55`, `artifact_paths.py:175,183` — all inherit the same
exact-root-only predicate.

Reach: local insecure-loopback process **or** any client holding a legitimate
Bearer token (e.g. compromised extension). Unauthenticated remote is cut off by
the token guard (`remote_main.py:318-335`).

## Minimal repro (loopback, `MSCODEBASE_ALLOW_INSECURE_REMOTE=1`)

1. WS `{"type":"hello","root":"C:/\Users\\Public"}` → `registered` (expected: error).
2. WS `{"type":"change","abs_path":"C:/\Users\\Public\\notes.txt",
   "content":"<text not on disk>","version":1}` → `ack`.
3. `read_live_file(absolute_path=..., project_root="C:/\Users\\Public")` →
   `source:"live_buffer"`, attacker text, disk never read.

## Guard (one chokepoint)

In `src/core/utils/path_safety.py`, after the exact-root check:

```python
profile_parent = Path.home().parent.resolve()   # fail-closed
if root.parent == profile_parent:
    return True                                  # C:/Users\*, /home/*, /Users/*
```

Forbids direct siblings, preserves legitimate `~/projects/x` and own `%TEMP%`.
All 7 call sites get the fix automatically.

Tests: parametrize `tests/test_root_guards.py` with sibling profiles; add
`test_hello_rejects_sibling_profile_root` in `tests/test_live_sync_server.py`
including `assert get_live_buffer().get(...) is None`. Mutation: remove the
`root.parent == profile_parent` line → the test must go red.

## Full-class closure (2026-12-12, owner-approved)

Guard in `is_forbidden_root` now (a) strips the Win32 `\\?\` / `\\.\` namespace
before `resolve()` and comparison, (b) rejects ANY path under the profile
container that is not inside own home (not just a direct child), (c) handles
home directly under the filesystem root via explicit `/home` and `/Users`
containers, and (d) fails closed when the home boundary cannot be computed.
`SystemArtifacts.is_system_path` delegates to the same guard, so all five tool
call-sites inherit the rule. WS tests now assert `registry.registered` as well
as the overlay, so a "register-before-guard" mutant is caught.

Mutations (byte-restored): device-prefix strip removed → device tests red;
`is_relative_to(profile_parent)` → immediate-parent comparison → deep-path and
SystemArtifacts tests red; `is_forbidden_root(path)` → `False` → SystemArtifacts
test red.

Second wave (owner approved): all UNC roots (`\\host\share`, `\\?\UNC\...`) are
rejected in `is_forbidden_root`; `grep_code` checks its root through the same
guard; fail-closed now covers `_forbidden_exact_roots()` too (RuntimeError →
True); WS `change` resolves once and passes the canonical string to the overlay.
Mutations: UNC guard, fail-closed `RuntimeError`, and grep guard each went red
with named tests and byte restore.

Fourth wave: the home/profile boundary is pinned on first use
(`_profile_boundary`), so changing `USERPROFILE` after startup cannot reclassify
a foreign profile as "own". `LiveBuffer.update(..., canonical=True)` skips the
second `resolve()`; both WS `change` and `hello.dirty` pass canonical keys.
UNC is checked on the RESOLVED form (case-insensitive device prefix), so
`\\?\unc\`, `\\.\UNC\`, `//server/share` and `//?/UNC/...` are rejected.
Mutations: boundary pin and canonical flag each went red with byte restore.

Fifth wave: `~user` in `MSCODEBASE_DATA_DIR`/`BASE_INDEX_DIR` is expanded before
the guard; TEMP/TMP are pinned in `_profile_boundary` alongside home; WS tests
assert `canonical=True` at the call sites. Mutations of the boundary pin and
the canonical flag went red with byte restore.

## Wave 5 red-team matrix (subagent result, 18 cells)

Verdict: **PARTIALLY — 2 fails (static), 0 proven, 16 ⏳** (the agent had no
shell, so no live run and no `proven safe` claims). Cells: `hello.root=~other`
⏳ (raw `is_absolute()` rejects it), `C:/Users\Other` ⏳, `\\?\C:/Users\Other`
⏳, `\\?\UNC\host\share` ⏳, dirty `..` ⏳, symlink swap ⏳, mutation of
`canonical=True` in `_on_change` **fails** (no assertion — fixed in wave 6),
mutation in `hello.dirty` ⏳, `DATA_DIR=~other` POSIX/Windows ⏳, `%TEMP%`
⏳ / `%TEMP%/proj` ⏳, `BASE_INDEX_DIR=~other/x` **fails** (unreachable branch —
fixed in wave 6), `CHUNKS_DB=~other` ⏳ (fixed in wave 6), read/drop second
resolve ⏳, USERPROFILE/TEMP shifts ⏳, POSIX `/HOME/other` ⏳.

Sixth wave: `BASE_INDEX_DIR` checks `is_absolute()` after `expanduser` (the old
branch was unreachable for `~user`), `MSCODEBASE_CHUNKS_DB` expands before the
guard, and `_on_change` now has its own `canonical=True` assertion test.

## Wave 6 red-team matrix (20 cells, static-only)

Verdict PARTIALLY (0 proven / 10 fails / 10 ⏳). Fails were outside the P-109
diff: `expanduser()` without a clean error (3 cells), `MSCODEBASE_PROJECT_PATH`
short-circuit in `project_resolution.py`, `install.py --clean`/`--doctor` copies
of the guard, `MSCODEBASE_TRUSTED_ROOTS`, and a test gap for a raw key with
`canonical=True`. POSIX `home=/home/<u1>` sibling `/home/<u2>` is platform-dependent.

## Wave 7 red-team matrix (12 cells, static-only)

Verdict PARTIALLY (0 proven / 4 fails / 8 ⏳). Fails: the new guard in
`project_resolution` covered only the direct-path branch, leaving the
`$ZED_WORKTREE_ROOT` literal, the `ZED_WORKTREE_ROOT` env position and SQLite
`active_workspace_id` paths unguarded — all reachable in the same sink. Trust
`UNKNOWN` was treated as "not untrusted" (policy gap).

Eighth wave: the four "fails" above were false positives — every one of those
exits calls `_reject_self_index_target`, which itself delegates to
`is_forbidden_root` (`project_resolution.py:347`). Adding four more copies would
be redundant, so no duplicate guards were added; four invariant tests now cover
those branches, and mutating the single chokepoint turns all four red.
`is_untrusted` now fails closed on `UNKNOWN`; `install.py` doctor/clean return
a clean refusal (rc=2) instead of an uncaught `ValueError`; the clean test uses
an existing system directory instead of a non-existent `/home/<public>` (POSIX CI).

Seventh wave (owner-approved scope expansion): `safe_expanduser()` centralises
`~user` expansion with a clean `ValueError`; the explicit project-path override
now passes `is_forbidden_root`; `install.py` clean/doctor use the shared guard;
`trust_boundary` refuses foreign roots; the WS `change` test asserts both the
`canonical=True` flag and the resolved key. Five mutations went red with byte
restore.

## Independent red-team, final tree (static-only, 12 cells)

Counters: 7 proven / 3 fails / 2 ⏳ (all proven are static — no runtime harness).
Five invariant answers: (1) env `~user` bypass existed only via
`MSCODEBASE_INSTALL_ROOT`; `MSCODEBASE_DATA_DIR`, `BASE_INDEX_DIR`,
`MSCODEBASE_CHUNKS_DB` and `MSCODEBASE_TRUSTED_ROOTS` already use
`safe_expanduser` + `is_forbidden_root`; (2) no system root via
`MSCODEBASE_PROJECT_PATH` or the five Zed branches — the wave-7 false positive
was confirmed, `_reject_self_index_target` delegates to the chokepoint; the
sixth fallback (`ext_root`) was still open; (3) `--clean` does not delete a
foreign profile, but a full install could; (4) no foreign root becomes trusted;
(5) `~/projects/x` and own temp child still work.

Fails: `MSCODEBASE_INSTALL_ROOT=~other/x` during a full install (critical —
`step_copy` deletes "orphaned" files in a foreign tree); `PYTHONPATH=<system
root>` returned as `ext_root` fallback (medium); `classify()` exception returns
`TrustLevel.UNKNOWN`, and real consumers stamp `"unknown"` — no consumer treats
it as trusted (low, label only).

Wave 9 fixes: `install_root_refusal()` in `install.py` runs in `main()` before
every mode and refuses a foreign/system root with rc=2; the final
`resolve_project_root()` fallback refuses a forbidden `ext_root` and uses the
source tree instead. The UNKNOWN label is documented as a marker, not trust.
Legitimate `~/projects/x` and own `%TEMP%/proj` remain allowed.

## Wave 10 (owner-approved expansion of this PR)

Re-check of the final tree found two more static fails of the same class:
`PYTHONPATH=<system root>` made `ext_root` a **write** target for telemetry
(`server_factory.py:288` → `error_handler.py:97,166-170`) even though the project
fallback was guarded, and `_ext_root` env added a foreign
`.codebase_indices` to a **delete** list (`tools_reg.py:119-123,255-257`).
Fix: one `_resolve_ext_root()` chokepoint in `project_resolution.py` now guards
every consumer of `ext_root`; `tools_reg.py` uses
`_ext_root_indices_from_env()` with the shared boundary guard. Both branches
have mutation-covered tests. No duplicate predicate was introduced.

Residual `⏳`: a second `resolve()` in `LiveBuffer.get/drop` (no live symlink race
harness), POSIX `/home/<u1>` and `/home/<u2>` with `home=/home/<u1>` on a live host,
`USERPROFILE` set before process start (that is the process's actual home), and
a live TOCTOU/junction race between guard and delete. The red-team's smaller
DoS note (invalid `PYTHONPATH` crashing at import) was closed in wave 11 by a
try/except fallback in `_resolve_ext_root()`.

Reproducible mutation proof: `mutation_p109_all.py` in this directory runs all
16 mutations, requires a named failing test for each and restores every file
byte-for-byte (`MUTATIONS_RED 16/16  ALL_RESTORED` on Python 3.10/3.11; on 3.14
the two raw-UNC guards are redundant because `resolve()` normalises them).

Wave 12 (cross-version review, Python 3.10/3.11): forward-slash UNC
`//server/share` escaped the raw guard because `resolve()` raised OSError;
`grep_tool` guarded only after `resolve()` (WinError 53 before the guard);
two `~user` tests globally patched `Path.expanduser`, poisoning the pinned
`Path.home()` boundary. Fixed by a raw `//` refusal, moving the grep guard
before resolve, and patching `safe_expanduser` instead. Targeted runs:
102 passed/1 skipped on 3.10 and 3.11, 109 passed/1 skipped on 3.14.
