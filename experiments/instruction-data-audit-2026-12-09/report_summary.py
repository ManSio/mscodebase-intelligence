"""Print the census summary table from census_src.json."""
import json
from pathlib import Path

p = Path(__file__).with_name("census_src.json")
d = json.loads(p.read_text(encoding="utf-8"))
s = d["summary"]
print(f"root={s['root']}  files={s['files']}  lines={s['lines']}")
for ch, pats in s["channels"].items():
    print(f"-- {ch}")
    for name, v in pats.items():
        print(f"   {name:24} {v['count']:6} sites / {v['files']:4} files")
