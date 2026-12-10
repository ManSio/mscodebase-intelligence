"""Print the source line for a list of file:line hit strings (from census JSON)."""
import json
import sys
from pathlib import Path

here = Path(__file__).parent
d = json.loads((here / "census_src.json").read_text(encoding="utf-8"))
ch, pat = sys.argv[1], sys.argv[2]
for hit in d["hits"][ch][pat]:
    f, n = hit.rsplit(":", 1)
    try:
        text = (here.parents[1] / f).read_text(encoding="utf-8").splitlines()[int(n) - 1]
    except Exception as e:  # noqa: BLE001
        text = f"<{e}>"
    print(f"{hit:46} {text.strip()[:150]}")
