"""Confirm the bypasses the red team reported against the ADR-0010 Cypher fix.

1. Node variable (backtick) becomes the FROM alias -> arbitrary SQL.
2. Property reference on that alias (z.leaked) is pasted unvalidated.
3. `RETURN *` regression (was valid, now rejected).
"""
from __future__ import annotations

import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from src.core.graph import NodeLabel, PropertyGraph  # noqa: E402
from src.core.search.cypher_engine import query_graph  # noqa: E402

VAR = "x JOIN (SELECT group_concat(name) AS name FROM sqlite_master) AS z ON 1=1"


def main() -> int:
    tmp = Path(tempfile.mkdtemp(prefix="cypher-alias-")) / "graph.db"
    pg = PropertyGraph(tmp)
    pg.add_node(name="visible_node", label=NodeLabel.FUNCTION, file_path="a.py")

    print("=== 1. variable-name injection (read)")
    r = query_graph(pg, f"MATCH (`{VAR}`) RETURN z.name")
    print(f"  error={r.get('error')!r}")
    print(f"  results={str(r.get('results'))[:300]}")

    print("\n=== 1b. same via count(*) (blind / DoS)")
    blind = query_graph(pg, f"MATCH (`{VAR}`) RETURN count(*)")
    print(f"  error={blind.get('error')!r} results={str(blind.get('results'))[:120]}")

    print("\n=== 2. RETURN *")
    star = query_graph(pg, "MATCH (n) RETURN * LIMIT 2")
    print(f"  error={star.get('error')!r} results={str(star.get('results'))[:160]}")

    leaked = bool(r.get("results")) and r.get("error") is None
    print(f"\nBYPASS 1 (alias injection): {'CONFIRMED' if leaked else 'not reproduced'}")
    print(f"REGRESSION (RETURN *): {'CONFIRMED' if star.get('error') else 'absent'}")
    return 1 if (leaked or star.get("error")) else 0


if __name__ == "__main__":
    raise SystemExit(main())
