"""Show hit locations for a channel/pattern from census_src.json.

Usage: python show.py <channel> <pattern> [limit]
"""
import json
import sys
from pathlib import Path

d = json.loads(Path(__file__).with_name("census_src.json").read_text(encoding="utf-8"))
ch, pat = sys.argv[1], sys.argv[2]
limit = int(sys.argv[3]) if len(sys.argv) > 3 else 200
hits = d["hits"][ch][pat]
print(f"{ch}.{pat}: {len(hits)} sites")
for h in hits[:limit]:
    print("  " + h)
