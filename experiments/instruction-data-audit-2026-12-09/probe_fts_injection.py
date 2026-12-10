"""INJ-probe: does a user query keep INSTRUCTION power over the FTS5 channel?

Channel table (XERJ instruction/data test):
  instruction component = FTS5 operators / phrase syntax ("...", OR, NOT, col:)
  data component        = the user's search string
A filter is real only if it removes the quote/operator alphabet from the data.

Strict oracle (they do NOT use here): "returns any row" is NOT a leak, because a
payload that contains a real term matches under any interpretation. We compare
against the house-standard safe builder (`chunk_store._fts_query`: allowlist
alphabet `[A-Za-zА-Яа-я0-9_]+`, one quoted token per term, OR-joined).

  leak(q) := rows_actual(q) - rows_safe(q)  !=  {}

Probes the REAL code path: src.core.search.fts5_index.FTS5IndexManager.
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from src.core.indexing.chunk_store import _fts_query  # noqa: E402  house-standard filter
from src.core.search.fts5_index import FTS5IndexManager  # noqa: E402

# Only tokens that exist in the index are 'alpha', 'beta', 'gamma', 'secret',
# 'b', 'py'. Every payload injects a STRUCTURE the safe builder cannot express.
PAYLOADS = [
    'zzz" NOT "beta',                 # NOT: excludes a row the safe builder returns
    'zzz" OR "alpha beta',            # phrase: adjacency the safe builder cannot express
    'zzz" OR symbol_kind:"secretkind',  # column filter (underscore survives in content_fts)
    'zzz" OR chunk_text:"secret',     # column filter on content tier
    'alpha*',                         # prefix operator: widening beyond the allowlist
]


def ids(rows, file_key="file"):
    return {f"{r['name']}@{r[file_key]}" for r in rows}


def main() -> int:
    m = FTS5IndexManager(in_memory=True)
    m.build_index([
        {"file_path": "a.py", "chunk_index": 0, "text": "alpha beta adjacent",
         "symbol_name": "alpha_beta", "symbol_kind": "function"},
        {"file_path": "c.py", "chunk_index": 0, "text": "alpha only here",
         "symbol_name": "alpha", "symbol_kind": "function"},
        {"file_path": "b.py", "chunk_index": 0, "text": "secret body",
         "symbol_name": "hidden", "symbol_kind": "secretkind"},
        # prefix-only word: absent as a literal token, present as a prefix
        {"file_path": "d.py", "chunk_index": 0, "text": "alphabet soup",
         "symbol_name": "alphabet", "symbol_kind": "variable"},
    ])
    conn = m._conn  # noqa: SLF001 — probe reads only

    def safe_names(q):
        expr = _fts_query(q)
        if not expr:
            return set()
        return {
            r[0] + "@" + r[1] for r in conn.execute(
                "SELECT symbol_name, file_path FROM names_fts WHERE names_fts MATCH ?", (expr,)
            )
        }

    def safe_content(q):
        expr = _fts_query(q)
        if not expr:
            return set()
        return {
            r[0] + "@" + r[1] for r in conn.execute(
                "SELECT symbol_name, file_path FROM content_fts WHERE content_fts MATCH ?", (expr,)
            )
        }

    print("=== controls")
    assert ids(m.search_names("zzz")) == set(), "negative control not empty"
    assert "alpha@c.py" in ids(m.search_names("alpha")), "positive control missed"
    assert safe_names("alpha") == ids(m.search_names("alpha")), "safe builder disagrees on clean query"
    print("  negative 'zzz' -> {}; positive 'alpha' -> alpha@c.py; clean query both builders agree")

    leaks = []
    for tier, actual, safe in (
        ("search_names", lambda q: ids(m.search_names(q)), safe_names),
        ("search_content", lambda q: ids(m.search_content(q)), safe_content),
    ):
        print(f"\n=== {tier}")
        for q in PAYLOADS:
            a, s = actual(q), safe(q)
            extra = a - s
            mark = "LEAK" if extra else "same"
            print(f"  {mark:4} {q!r:36} actual={sorted(a)} safe={sorted(s)}")
            if extra:
                leaks.append((tier, q, sorted(extra)))

    print("\n=== robustness (same channel, availability side)")
    for q in ['alpha"beta', "alpha (beta", "alpha*"]:
        print(f"  {q!r:18} names={sorted(ids(m.search_names(q)))} "
              f"content={sorted(ids(m.search_content(q)))}")

    print("\n=== verdict")
    if leaks:
        print(f"FAIL: {len(leaks)} payload(s) returned rows the allowlist filter cannot produce:")
        for tier, q, extra in leaks:
            print(f"  {tier}: {q!r} -> {extra}")
        return 1
    print("PASS: actual result set never exceeds the allowlist builder's")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
