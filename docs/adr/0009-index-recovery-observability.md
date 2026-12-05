# ADR-0009: Index recovery, job terminal states, and foreign-project write gating

- **Status:** Proposed (accept on merge)
- **Date:** 2026-12-05
- **Context:** E2E audit of the installed MCP on the home repo and three foreign
  clones (`psf/requests`, `expressjs/express`, `BurntSushi/ripgrep`), plus a
  full disk sweep. Audit report:
  `experiments/e2e-audit-2026-12-05/REPORT.md`.

## Problem

1. A full `text-only` index over an existing `chunks.db` with a fresh
   `MSCODEBASE_DATA_DIR` skipped every file by content hash, left `graph.db`
   empty, and still reported `completed`. `get_symbol_info`/`impact_analysis`
   then answered "not found"/"symbol layer is empty".
2. `TaskQueue.start()` was scheduled before `asyncio.run()`, where
   `get_running_loop()` raises. No worker ever existed; `scan_changes` sat
   `queued 0%` for 305 s and `bootstrap_pipeline` blocked a whole client
   timeout (599.99 s).
3. The recovery error pointed at `codebase(action='index', path=...)`, which is
   a status hub and does not index.
4. A genuine zero-result search paid for a full inline grep scan (9.7 s) and
   could label itself "index corrupted".
5. Reindex wrote `docs/generated/MODULE_INDEX.md` into a foreign clone; server
   startup wrote `<project>/.mscodebase/contradiction_ledger.json` into every
   workspace.
6. Progress heartbeats called `embedder_lease.acquire()`, leaking ~100
   ref-counts per reindex.

## Decision

- **Symbol layer is a postcondition.** Hash-skip is disabled when
  `get_symbol_count() == 0`. `mode='full'` forces a re-parse via the
  `_force_text_rebuild` attribute (so third-party indexers with the two-argument
  `index_project` signature keep working).
- **Queue has workers and terminal states.** `ensure_started()` is called on
  submit and again after the loop exists; `max_workers` workers run in parallel;
  each task has a wall-clock budget; a timeout marks the task `failed` and frees
  the slot. `scan_changes` reports the already-running id, never `None`.
- **Bootstrap fails fast.** No Python tests → `skip_reason`, no pytest. Default
  trace timeout is 120 s. The MCP schema takes optional `kwargs`, and the
  rendered report is declared `-> str`.
- **A zero is a zero.** `search_code` never keyword-scans the tree: a genuine
  zero stays zero. The empty-index path offers `intel_trigger_reindex()` (safe
  incremental default), and the keyword scan is confined to incident analysis
  in core (see "A zero is not a fallback" below).
- **Implicit writes are opt-in.** Post-reindex autodoc and the idle doc task
  require `__mscodebase_ext__.marker` or `MSCODEBASE_AUTODOC=1`. The
  contradiction-ledger cache lives under the data root and is skipped when the
  workspace has no `AGENT_DIARY.md`.
- **API aliases are accepted, not derived:** `graph_query` understands
  `callers`; `search_code` accepts `primary` in addition to `primary_query`.
- **A heartbeat does not acquire.** `embedder_lease.refresh()` updates the
  timestamp only.
- **Exact definitions outrank substrings and call sites.** `_exact_name_match`
  accepts a normalized symbol equality or a definition keyword
  (`def|class|struct|interface|enum|fn|function|func`), not `ql in sym_l` and
  not a bare `name(` call; the boost requires a definition chunk. The graph
  stage sorts definition before exact name, and fast + hybrid/quality paths run
  a final exact pass after graph expansion.
- **Dedupe is identity-aware.** Results key on file + line range (falling back
  to file + normalized symbol); qualified (`TaskQueue.ensure_started`) and bare
  (`ensure_started`) names, plus slash/case path variants, collapse to one;
  dedupe runs again after the graph merge. A definition beats a body chunk with
  a higher score.
- **A zero is not a fallback.** `search_code` has no grep fallback: the
  empty-index path already returns an actionable reindex hint, and a healthy
  index must keep a genuine zero. `grep_fallback` remains for incident
  analysis, with a symlink/root-boundary guard.
- **Reads do not create the store.** `SQLiteChunkStore` returns empty on a
  missing DB instead of `mkdir` + `connect`; status/search probes cannot write
  `<project>/.mscodebase` into an unmarked project.
- **Every queued task has a budget** (300 s default), and a timed-out task
  snapshots its function so a late executor thread cannot raise
  `AttributeError`.

## Invariants

- For a project with code, a completed full index leaves `symbol_index_count > 0`
  or reports `failed` with an actionable error.
- No queued task remains non-terminal past its budget.
- Indexing a project without a marker does not create
  `docs/generated/**` or `<project>/.mscodebase/**`.
- A query with no matches returns zero quickly; it never mutates the tree.

## Consequences

- The first full index after a data-dir change re-parses all files and is
  slower (one-time cost; express: 5.5 s for 469 chunks / 397 symbols).
- A timed-out task releases the client but the worker thread may still finish;
  this is documented and bounded by the task's own work.
- Auto-doc after reindex no longer happens for unmarked workspaces; the
  explicit `auto_update_docs` tool still works.
- No schema or on-disk format change; existing indexes remain readable.

## Alternatives rejected

- **Always clear `chunks.db`/`graph.db` on full:** destructive, loses the
  incremental fast path, and makes a failed index unrecoverable.
- **Keep one worker and rely on timeouts:** `scan_changes` can still wait a full
  doc-update budget; workers are independent and deduped by task name.
- **Keep grep fallback for every zero:** hides real index corruption and makes
  an absent symbol slow and noisy.
- **Write generated docs under the data root for every project:** changes the
  documented product behaviour for MSCodeBase itself.

## Rollback

Revert the fix commit(s). No data migration is involved; indexes created by the
new build are valid for the old build. If the queue timeout is too aggressive,
set a larger `timeout_sec` per task; the `MSCODEBASE_BOOTSTRAP_TRACE_TIMEOUT`
env restores the old bootstrap budget.
