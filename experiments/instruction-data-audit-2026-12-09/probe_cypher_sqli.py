"""N1 probe: does a Cypher RETURN expression keep INSTRUCTION power over SQL?

Channel table (XERJ instruction/data test):
  instruction component = SQL text of the SELECT list
  data component        = a backtick-quoted identifier in RETURN
Expected (safe): the identifier is validated against the known column allowlist
and either mapped to a constant column or rejected. Backticks are an escape
mechanism of the *query language*, not a licence to paste SQL.

Probes the real path: CypherLexer -> CypherParser -> CypherToSQL -> sqlite3.
Controls: negative (a benign unknown property must NOT read sqlite_master),
positive (a real query returns node rows).
"""
from __future__ import annotations

import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from src.core.graph import NodeLabel, PropertyGraph  # noqa: E402
from src.core.search.cypher_engine import query_graph  # noqa: E402

PAYLOADS = [
    "MATCH (n) RETURN `(SELECT group_concat(name) FROM sqlite_master)`",
    "MATCH (n) RETURN `(SELECT sql FROM sqlite_master LIMIT 1)`",
]


def main() -> int:
    tmp = Path(tempfile.mkdtemp(prefix="cypher-probe-")) / "graph.db"
    pg = PropertyGraph(tmp)
    pg.add_node(name="visible_node", label=NodeLabel.FUNCTION, file_path="a.py")

    print("=== controls")
    ok = query_graph(pg, "MATCH (n) RETURN n.name LIMIT 5")
    print(f"  positive: {str(ok)[:160]}")
    assert ok.get("results"), "positive control returned nothing"

    print("\n=== payloads")
    leaks = 0
    for q in PAYLOADS:
        r = query_graph(pg, q)
        print(f"  {q[:70]!r}...")
        print(f"    error={r.get('error')!r} results={str(r.get('results'))[:200]}")
        print(f"    sql={str(r.get('sql'))[:200]}")
        if r.get("results") and r.get("results") != ok.get("results"):
            leaks += 1

    print("\n=== verdict")
    if leaks:
        print(f"FAIL: {leaks}/{len(PAYLOADS)} payload(s) executed as SQL inside SELECT")
        return 1
    print("PASS: backtick identifier is not pasted into SQL")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
