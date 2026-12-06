# Partial disk sweep — 134 / 248 roots (stopped by owner, 2026-12-06 00:41)

**Coverage: 134 / 248 = 54.0%.** The sweep was stopped on owner's instruction;
the remaining 114 roots (86 of them `mscodebase-microtask-runs`, ~2.7 min each)
were not measured. This is not a full-disk verdict.

## Raw result

- PASS: **117**
- FAIL: **17**
- Harness errors: **0**
- No project was mutated (`docs_written`/`mscodebase_created` checks passed on all
  117 PASS and were not the failing check on any FAIL).

Machine source: `sweep/results.jsonl` (134 lines), per-root `sweep/<slug>.json`,
server stderr `sweep/<slug>.stderr-{a,b}.log`.

## Classification of the 17 failures (no product defect confirmed)

| class | count | evidence |
|---|---|---|
| Harness budget: full reindex not terminal in 120 s | **9** | `run_a_seconds ≈ 133`, status `running` at 17–46%, `chunks=0`. Large repos: `devbase` (43886 f), `magic-master` (4815 f), `headroom` (1893 f), `engraphis` (2143 f), `gemma_agent` (1603 f), `sa-B`/`sqlalchemy` (708/713 f), xerj `engine` (1055 f), matryca (960 f). Not a product verdict — the budget is too short for these trees. |
| Probe picked a word from a comment/docstring | **5** | verified by reading the probe line: execa `lib/io/pipeline.js:12` → “This function **does** it”; af-pilot `probe2.py:7` → “function **region**” inside a docstring; tree-sitter-arkts `grammar.js:32` → “**declarations**” in a comment. The symbol layer was healthy (`chunks=1754..503`, `symbols=625..670`). |
| Probe token is present in the repo | **1** | `MSCodeBase` zero-check token `qzxv_9f3k_absent_token` occurs in `scripts/verify_system.py`, so “zero” was not a zero. Reproduced on a read-only copy of the live chunk DB: 1 result at `scripts/verify_system.py:123`. |
| Probe is a C macro / header artifact | **1** | `android-sdk/.../__clang_cuda_intrinsics.h:55`, probe `__Bits`; index healthy (`chunks=8368`, `symbols=6080`), `impact_analysis` has no call graph for that macro. |
| Probe is `None` (no code definition in 3 files) | **1** | `xerj/dsh` (3 files, shell-only): `pick_symbol` returned `None`, so `symbols=0` is expected; the harness check `symbols > 0` is wrong for a probe-less tree. |

## What this does and does not prove

- Does prove: on 117 / 134 measured roots (87.3% of the measured set) all checks
  passed — index terminal, chunks present, exact symbol, search hit, impact,
  clean zero, no foreign writes, scan terminal, F1 fresh-data symbols.
- Does not prove: full-disk PASS. 114 roots unmeasured; 9 large trees are
  `⏳ untested` because the harness budget expired, not because they failed.
- Follow-up if a full verdict is needed: raise the per-root reindex budget
  (e.g., 600 s) and fix `pick_symbol` to ignore comments/docstrings before
  re-running the remaining 114 roots.
