# E2E audit: real and foreign projects (2026-12-05)

Installed build: `%LOCALAPPDATA%\Zed\extensions\mscodebase-intelligence`,
synced to `main = 680c4f8` (PR #162, head `764e512`).
Every foreign repo ran in its own MCP process with its own `MSCODEBASE_DATA_DIR`;
the live OpenCode session and its index were not touched.

## Verdict

**First index works; a fresh data dir over an existing project index does not.**
On a pristine clone the full chain passes (chunks, symbols, search, impact,
investigate, grep, git, read, write/delete). With an empty `graph.db` and
existing `.mscodebase/chunks.db`, `full` reports `completed` while
`SymbolIndex` stays 0; `scan_changes` stays queued and `bootstrap_pipeline`
hangs for 600 s. The error that follows recommends a command that does not
exist. A genuine "no results" query pays for a full grep scan (9.7 s) and can
return an "index corrupted" label with unrelated matches. Independent express
run: **FAIL, no working recovery path**. Not yet autonomous-safe.

## Corpora

| Repo | Lang | Files | First full index | Symbols | Notes |
|---|---|---|---|---|---|
| `psf/requests` | Python | 130 | 868 chunks | 1473 | `Session.send` → `sessions.py:752`, 29 callers (fresh clone) |
| `expressjs/express` | JavaScript | 216 | chunks + symbols | ~397 nodes | first run symbol/impact pass |
| `BurntSushi/ripgrep` | Rust | 231 | chunks + symbols | 3812 nodes | first run symbol/impact pass |

Clones: `%TEMP%\mscb-foreign\{requests,express,ripgrep}` (depth 1).

## What passes (real server unless noted)

- Search: known symbol; hyphenated identifier (`skip-gate-zero` → `verify_diary.py`)
  in fast and quality; docs question → `SEARCH_PIPELINE`; absent subject not invented.
- Symbol: `create_service_collection` → `di_container.py`; `Session.send` on a
  fresh clone → `sessions.py:752` with callers/callees.
- Impact: structured `affected_files`; on the live project archive/one-off paths
  are excluded.
- `investigate`: answer + evidence; `identifiers: precommit`; gates.py at rank 3
  (deterministic on repeat).
- `grep_code` AST scope; `get_context`; `codebase git log` = HEAD; project memory;
  `read_live_file` exact range and path-boundary refusal.
- Write chain (sandbox + 3 foreign clones): new file → `notify_change` → searchable;
  delete → `notify_change` → gone.
- Job progress and error envelopes are structured and recoverable.

## Independent verification (fresh subagent, express clone)

Setup: `express` clone (HEAD `43fca52`), fresh `MSCODEBASE_DATA_DIR`, empty
`graph.db`; the clone already had `.mscodebase/chunks.db` (469 chunks, 174 files)
from the first audit run.

- `intel_trigger_reindex(full)` → `completed` in **1.14 s**, `symbols=0`,
  `graph.db nodes=0`. Health warning says "Символов 0 при непустом индексе —
  требуется переиндексация", but the reindex is a **no-op**.
- `get_symbol_info("createApplication")` → `not found`; ground truth
  `lib/express.js:36`. `impact_analysis` → `Symbol layer is empty`.
- `scan_changes` → `Background scan started`; `get_task_status` stayed
  `queued 0%` for **305 s**, symbols 0. The reply task id (`58a362cd`) did not
  match the id shown by `get_task_status` (`8e95b249`).
- `bootstrap_pipeline` → client `TimeoutError` at **599.99 s**; no terminal
  message, no `next_action`; server stayed alive.
- `codebase(index)` shows "SymbolIndex пуст — переиндексация:
  `intel_trigger_reindex()`", closing the loop: impact → codebase index →
  reindex → no-op.

Verdict of the independent run: **FAIL, working-path: NONE**.
A fresh agent following `tool_help` + `next_action` cannot distinguish
"symbol absent" from "symbol layer empty" and needs a human.

A second bounded independent run on a 2-file project in the **same data dir**
did not reproduce zeroing (symbols stayed 3; `chunks 2→4` came from the
auto-generated `docs/generated/MODULE_INDEX.md`). This narrows F1 to the
fresh-data-dir-over-existing-chunks scenario, which the express run hit.

## Blocking findings

### F1. Full reindex is not idempotent; it can leave symbols at 0

Evidence:
- Deterministic 2-file repro (`probe_fresh_data.py`):
  1. first data dir, `full` → `chunks=2, symbols=3`, `target` found at line 1;
  2. **fresh data dir, same project with `.mscodebase/chunks.db`** → `full` →
     `chunks=4, symbols=0`, `target — not found`.
- Same-session second `full` on the 2-file project → `chunks=4`, symbols stay 3.
  Independent check opened `chunks.db`: 4 = `mod.py` 2 + the auto-generated
  `docs/generated/MODULE_INDEX.md` 2, **not duplicated rows**. So the symbol loss
  is specific to a new data dir (empty graph) over existing project chunks; the
  repeated-full case keeps symbols.
- Foreign second run on all three repos: log `[text-index] done: 0 files, 0 errors`
  because `chunks.db` already has the file hashes; `graph.db` has 0 nodes;
  health shows `total_chunks=868/…` and `symbol_index_count=0` but stays
  `healthy`; `get_symbol_info`/`impact_analysis` answer "Symbol layer is empty".

Root cause location: `src/core/indexing/indexer.py` `_index_text_only_project` —
hash skip happens before parsing, so skipped files never rebuild symbols; the
`full` path clears the Lance table but not the project chunk store, and does not
force a symbol rebuild. The `full index builds graph` sentence in the error is
false in this state.

Impact: an agent that follows the documented `full` path can lose symbol/impact
answers and loop forever on the same reindex.

### F1b. `bootstrap_pipeline` has no terminal state

In the same express state, `bootstrap_pipeline` hung for the full client timeout
(599.99 s) with no output, error or `next_action`; the server stayed alive and
symbols stayed 0. A recovery tool that never returns is worse than an error.

### F2. Recovery instructions point at a nonexistent command

`impact_analysis` / `search_code` errors say
`codebase(action='index', path='project_dir')`. The `codebase` hub's index
sub-actions are `status | progress | timeline | health | project_dir | notify`;
passing a path returns `Path does not exist` / `Unknown index sub-action`.
`scan_changes` works on a *fresh* 2-file project (2 chunks, 3 symbols in <1s),
but in the broken state from F1 it does not recover: after
`full → chunks=4, symbols=0`, `scan_changes` returns "Background scan started"
in 6 ms, and 60 s later symbols are still 0, `get_symbol_info` still "not found".
On `requests` it stayed queued: task `6151428d`, 317 s, symbols 0, no error.

### F3. Zero-result search pays for a full grep scan; sometimes with a false diagnosis

Live server:
- `search_code("qzxv_9f3k_absent_token", fast)` → clean `0 results (26ms)`,
  but the tool call took **9.7 s** (the hidden grep fallback scanned the tree).
- `search_code("zzzz_no_such_symbol_98765", fast)` → **10.8 s**, output
  `Grep fallback (index empty/corrupted, 2 results)`, returning
  `experiments/e2e-audit.../probe_*.py` that contain the literal query. The
  index is healthy (7920 chunks, 13767 symbols).
- On a 130-file clone the same absent query takes ~20 ms and stays at 0.

So an absent symbol is either slow (570-file repo: ~10 s) or returns
self-referential noise with an "index corrupted" label. The agent cannot tell
"absent" from "broken".

Cause: `search_tools.py` invokes `_grep_fallback` whenever `results_count == 0`;
the fallback scans the live tree and labels an empty answer as corruption.

### F4. Read-only second process silently degrades search

Second MCP process with the same data dir (live host holds the write lock):
`overall_health=critical` with a clear lock remedy (good), but `search_code`
falls into the same grep fallback and calls the index empty/corrupted. A
read-only client should either read the index or say "read-only, index
unavailable", not fabricate a corruption diagnosis.

### F5. Indexing writes a generated document into the indexed project

`requests` clone after indexing has `docs/generated/MODULE_INDEX.md` (59 KB,
mtime during the index run); `express`/`ripgrep` did not (no `docs/`). The
generator is an auto-doc side effect, but on a foreign/read-only corpus it
mutates the user's tree without consent and adds chunks on the next pass
(part of the `chunks 2→4` observation). Indexing should write generated
artifacts under the data dir, not inside the indexed repository, unless the
owner opted in.

### F6. Agent-facing API friction

- `graph_query` accepts `impact|feature|deps|tests|find_definition`; `callers`
  is rejected (error correctly redirects to `get_symbol_info`).
- `plan_search` returns `primary`, while `search_code` expects `primary_query`;
  no alias, so the plan cannot be fed back mechanically.
- 13 tools are listed; 56 are hidden but callable by protocol. `tool_help` lists
  them, yet a generic host adapter (Code Mode) cannot call an unlisted name.
- `codebase(action='index', path=<dir>)` is advertised by errors but invalid.

## Fixes landed (2026-12-05, working tree)

Root causes were fixed in code, each with a regression test that fails on the
old behaviour (F1 test was red before the change; the queue/timeouts were
measured red in the live express run).

| Finding | Root cause | Change | Evidence |
|---|---|---|---|
| F1 symbols=0 | `_index_text_only_project` skipped files by `chunks.db` hash without checking that `graph.db` was empty | `_symbol_layer_is_empty()` gates the hash-skip; `mode='full'` sets `_force_text_rebuild`; `Indexer.index_project(force_rebuild=...)` accepted | 2-file repro: fresh data dir now `chunks=2, symbols=3`, `target` found; express `symbols 0 → 397`, `createApplication` at `lib/express.js:36` |
| F2 queued forever | `TaskQueue.start()` was scheduled before `asyncio.run()`, where `get_running_loop()` raises — no worker ever started; single worker; no timeout | idempotent `ensure_started()` on submit + explicit start after loop; `max_workers` workers; per-task timeouts; `pending_id()`; `scan_changes` reports the running id instead of `task_id=None` | express `scan_changes` terminal in 4.7 s (was queued 305 s); unit `test_task_queue_timeout.py` |
| F2 bad advice | `_impact_not_found_payload` pointed at `codebase(action='index', path=...)`, which is a status hub | now `intel_trigger_reindex()` (safe incremental default) + `intel_get_job_status`; locale keys updated (en/ru/zh) | `test_impact_not_found_message.py`; live `impact_analysis` text |
| F1b bootstrap hang | pytest launched on any corpus; default timeout 600 s == client timeout; `**kwargs` was a required schema field; dict return validated against text | Python-test preflight with `skip_reason`; default 120 s; explicit optional `kwargs`; `-> str` annotation | express: terminal in 16 ms with `skip_reason`; `test_bootstrap_preflight.py` |
| F3 slow/noisy zero | grep fallback ran inline on every zero result | fallback removed from `search_code` entirely; kept in core for incident analysis with a root/empty-index guard | absent token 121 ms (was 9.7 s); `zero_is_clean=True` |
| F5 foreign writes | post-reindex `AutoDocUpdater.update_all(project)`; startup ledger cached in `<project>/.mscodebase`; idle docs used `"."` | `autodoc_allowed()` (marker or `MSCODEBASE_AUTODOC=1`); ledger cache in data root and skipped without `AGENT_DIARY.md`; idle docs target the active project only | express/foreign probe: no `docs/generated`, no `.mscodebase`; `test_autodoc_gate.py`, `test_ledger_cache.py` |
| F6 API friction | no `callers` action; `plan_search.primary` vs `search_code.primary_query` | `graph_query(action='callers')` + `query_type='callers'`; `primary` accepted as alias | `probe_after_fix.py` PASS; `test_graph_query_actions.py` |
| Lease leak (found while testing) | `embedder_lease.acquire()` on every progress tick, `release()` once per job | `embedder_lease.refresh()` heartbeat; counts stay 1; tests reset the shared file | 17 stray PIDs × count 102 before; `test_refresh_does_not_add_refcount` |

## Process hygiene (console windows, 2026-12-05)

The 248-root sweep launched one server per project with `python.exe`. When the
parent has no console, every child console app allocates a visible window and
steals focus (games minimize). It also left 96 orphaned `basedpyright`
`node.exe` processes and two `llama-*.exe` alive after the parent was killed.

Fixes:
- sweep/probes now spawn `pythonw.exe` (verified: `initialize` + tool calls work
  over stdio with pythonw);
- `autonomous_fix` async spawns pass `CREATE_NO_WINDOW`;
- `tests/test_no_console_windows.py` rejects any `asyncio.create_subprocess_*`
  without the flag (or an explicit helper);
- host configs already use `pythonw.exe` (opencode) and
  `mscodebase-mcp.exe`, an NTFS hardlink to `pythonw.exe` (Zed).

## Live agent trial (installed build, 2026-12-05 15:35)

After `install.py --sync-only` (installed `src` = repo `src`, 219 files, 0 hash
differences), the live MCP answered:

- `get_symbol_info("ensure_started")` → `src/core/task_queue.py:107`,
  2 callers (`submit_sync`, `submit`); ground truth `rg` matches exactly.
- `impact_analysis("ensure_started")` → 2 direct / 6 transitive callers,
  risk 72 (`critical`), 45 ms.
- `search_code(absent)` → 0 results in **106 ms**, clean.
- `graph_query(action="callers")` works (new action).

Three exactness defects surfaced in the same trial and are fixed:

- **F7 (ranking):** `search_code("ensure_started", fast)` put
  `LspClient._ensure_started` first and `TaskQueue.ensure_started` second.
  Cause: `_exact_name_match` treated `ql in sym_l` as exact; the graph stage
  also sorted substring refs first. Fix: definition-only exact match
  (`def|class|struct|interface|enum|fn|function|func`), exact-first graph sort,
  final exact pass after graph expansion. Live snapshot now returns
  `src/core/task_queue.py:107` **first**.
- **F8 (duplicates):** the two `TaskQueue.ensure_started` results were the same
  file/line. `chunks.db` has one row (`chunk_id=...:2`), so the duplicate was in
  fusion/dedupe: raw `symbol_name` keys (`ensure_started` vs
  `TaskQueue.ensure_started`). Fix: normalize qualified names/paths and dedupe
  again after graph merge. Live snapshot: **0 duplicates**.
- **F6b (schema):** `grep_code` required `pattern`; an agent calling it with
  `query` got a validation error. Fix: `query` alias; live snapshot returns
  matches.
- **F3b (read-only zero):** a read-only peer had `total_chunks=0` in the status
  cache and paid a 6.3 s grep scan. Fix: probe the SQLite store/file before
  enabling the fallback; zero is now **46 ms / 13 ms** on the same snapshot.

Final live check after restarting the installed MCP (same project/index):

```
search_code("ensure_started", fast) 161 ms
  headers = [task_queue.py:107, lsp_client.py:368, AGENT_DIARY.md:12,
             docs/adr/0009...md:29, docs/research/...md:96]   # 0 duplicates
get_symbol_info("ensure_started") 34 ms → task_queue.py:107, 2 callers
search_code(absent) 87 ms → 0 results, no grep fallback
grep_code(query=...) → 2 matches (indexer.py:36, 1099)
```

One honest limitation surfaced in the same trial: `investigate` on a
natural-language "why ... symbol_index_count zero" question returned
`verdict: caveat (0.35) — partial evidence` and unrelated
`error_results.py`/`dim_contract.py` rows, not `indexer.py`. It does **not**
claim an answer, but for causal/"why" questions the reliable path is an exact
identifier (`search_code`/`get_symbol_info`) plus reading the file, not
`investigate` alone.

## User-facing acceptance command

`python scripts/verify_system.py` — one command, installed build, throwaway
project, no mocks. Latest run:

```
✅ install root exists
✅ server entry src/main.py
✅ pythonw launcher
✅ mscodebase-mcp.exe is GUI-sized
✅ full index terminal
✅ symbols rebuilt — symbols=3
✅ exact definition
✅ impact callers
✅ identifier search — 48 ms
✅ zero stays zero — 40 ms
✅ grep_code query alias
✅ no docs written
VERIFY PASS (12/12)
```

## Post-review blockers closed (independent reviewer + Red Team)

- **Wrong empty-index advice:** `search_code` / `require_ready_project` pointed at
  `codebase(action='index', path='project_dir')`. Now
  `intel_trigger_reindex()` (safe incremental default) + `intel_get_job_status`;
  `tests/test_empty_index_advice.py`.
- **Definition-first is structural, not score-first:** `_exact_name_match` now
  requires a definition chunk for the boost; dedupe prefers a definition over a
  higher-scored body; graph refs sort definition before exact name;
  `tests/test_search_bs_audit.py` (body vs definition, dotted identifier).
- **grep_fallback symlink escape:** skips symlinks and requires
  `resolved.is_relative_to(root)`; `tests/test_grep_fallback_boundary.py`.
- **No unbounded tasks:** every queue task gets a 300 s default budget; the
  timed-out-thread snapshot no longer raises `AttributeError`;
  `tests/test_task_queue_timeout.py`.
- **False `completed`:** if definitions were parsed but the saved symbol layer
  is empty, the indexer raises; `tests/test_text_index_symbol_rebuild.py`.
- **Full reindex race:** `mode='full'` refuses to clear the table while a job is
  active (`get_active_reindex_job_id`).
- **Zero-result fallback removed:** it was unreachable behind
  `require_ready_project`; a healthy index no longer scans the tree.
- **Reads do not create `chunks.db`:** count/search/file_hash/indexed_state
  return empty when the DB is absent; `tests/test_chunk_store_readonly.py`.
- **Bootstrap has a whole-pipeline bound** (`trace_timeout + 60 s`), not only
  the pytest subprocess.
- **Search timeout:** one attempt (was `max_retries=1`, 31 s worst case);
  15 s bound.

Explicitly documented limits (not regressions):

- The chunk store default is `<project>/.mscodebase/chunks.db`
  (`MSCODEBASE_CHUNKS_DB` overrides). This is the index location, not an
  implicit doc/ledger write; see `KNOWN_ISSUES.md`.
- `MSCODEBASE_AUTODOC=1` is explicit consent; unmarked projects stay untouched.
- `bootstrap_pipeline` still executes project pytest on explicit call; foreign
  opt-in is a follow-up.
- Health reports `symbols=0` as `degraded` (actionable), not `critical`, to
  avoid false alarms on docs-only corpora.
- A cold fast-mode embedder can still hit the 15 s bound; `auto`/FTS is the
  fallback path.

## Ergonomics scorecard

| Area | Score | Evidence |
|---|---|---|
| Discoverability | 5/10 | hidden-tool list in help, but 56 names invisible to the host adapter; one wrong `next_action` |
| Machine-readable output | 6/10 | health/plan JSON; most answers are decorated text |
| Recoverability | 3/10 | full-index loop; `scan_changes` queued >5 min with no terminal state |
| Determinism | 6/10 | repeat `investigate` stable; first-run vs repeat index differs |
| Performance | 5/10 | known 87–256 ms; absent 9.7–10.8 s; memory 10 s |
| Safety | 8/10 | read boundary refused; write requires the PID lock; destructive reset not exercised |

## Not tested / limits

- No destructive `intel_reset_index`, no concurrent writers, no 10k+ file repo,
  no non-Git project.
- LSP bridge is removed in this build; LSP tools were not exercised.
- Hidden tools (`get_logs`, `find_duplicates`, hotspots) are not callable
  through the Code Mode adapter used here; they need a direct MCP client.
- Windows-only path; Linux CI was not part of this run.

## Artifacts

- `health.json`, `schemas.json` — live inventory.
- `e2e-results.json` — 28 live/sandbox checks (21/28 before harness corrections).
- `foreign-results.json` — 39 checks over 3 repos (37/39 first run; second run
  33/39, all symbol/impact failures from F1).
- `probe_*.py` — reproducible probes; logs under
  `%LOCALAPPDATA%\mscodebase-maintenance` are unrelated.
- Fresh-clone proof: 868 chunks, 1473 symbols, `Session.send` at
  `src/requests/sessions.py:752`.

## Recommended fix order

1. Make `full` reindex idempotent: clear/replace the project chunk store and
   force symbol rebuild (or rebuild symbols from chunks when the graph is empty).
   Health must report `symbol_index_count==0` as `critical`.
2. Replace the invalid `codebase(action='index', path='project_dir')` advice with
   a working sequence; surface `scan_changes`/`bootstrap_pipeline` as the graph
   build and give queued jobs a terminal state/timeout.
3. Only grep-fallback on a real index failure; a zero-result answer must stay
   zero, without an "index corrupted" claim.
4. Add `query_type="callers"` (or remove the error mismatch) and a
   `primary_query` alias in `plan_search`.
