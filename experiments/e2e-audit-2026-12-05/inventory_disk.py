"""Inventory project roots on disk (no fitting): markers, git, size.

Collapses nested candidates into their outermost root so a monorepo is not
indexed N times, but keeps disjoint packages.
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

BASES = [
    Path(r"D:\Project"),
    Path(r"D:\Work"),
    Path(r"D:\Dev"),
    Path(r"C:\Users\misha\Documents"),
    Path(r"C:\Users\misha\source"),
]
SKIP = {
    "node_modules", "venv", ".venv", ".git", "__pycache__", "site-packages",
    "dist", "build", ".next", "target", ".tox", ".mypy_cache", ".pytest_cache",
    "bower_components", "vendor", ".mscodebase",
}
MARKERS = (
    "pyproject.toml", "package.json", "Cargo.toml", "go.mod", "setup.py",
    "requirements.txt", "pom.xml", "build.gradle", "composer.json", "Gemfile",
    "CMakeLists.txt",
)


def marker_hit(filenames: list[str]) -> list[str]:
    hits = [m for m in MARKERS if m in filenames]
    if any(f.endswith((".sln", ".csproj")) for f in filenames):
        hits.append("dotnet")
    return hits


def scan() -> list[dict]:
    found: list[dict] = []
    for base in BASES:
        if not base.is_dir():
            continue
        for dirpath, dirnames, filenames in os.walk(base):
            dirnames[:] = [
                d for d in dirnames
                if d.lower() not in SKIP and not d.startswith(".mscodebase")
            ]
            depth = dirpath[len(str(base)):].count(os.sep)
            if depth > 5:
                dirnames[:] = []
            has_git = ".git" in dirnames
            hits = marker_hit(filenames)
            if hits or has_git:
                found.append({
                    "path": dirpath,
                    "base": str(base),
                    "markers": hits[:4],
                    "has_git": has_git,
                })
                if has_git:
                    dirnames[:] = []
    # Collapse nested roots.
    paths = sorted({Path(f["path"]).resolve() for f in found}, key=lambda p: len(str(p)))
    kept: list[Path] = []
    for p in paths:
        if any(p == k or p.is_relative_to(k) for k in kept):
            continue
        kept.append(p)
    by_path = {str(Path(f["path"]).resolve()): f for f in found}
    out = []
    for p in kept:
        meta = by_path.get(str(p), {})
        files = 0
        py = js = rs = 0
        for dirpath, dirnames, filenames in os.walk(p):
            dirnames[:] = [
                d for d in dirnames
                if d.lower() not in SKIP and not d.startswith(".mscodebase")
            ]
            for name in filenames:
                files += 1
                if name.endswith(".py"):
                    py += 1
                elif name.endswith((".js", ".ts", ".jsx", ".tsx")):
                    js += 1
                elif name.endswith(".rs"):
                    rs += 1
            if files > 60000:
                break
        out.append({
            "path": str(p),
            "base": meta.get("base", ""),
            "has_git": meta.get("has_git", False),
            "markers": meta.get("markers", []),
            "files": files,
            "py": py,
            "js": js,
            "rs": rs,
        })
    out.sort(key=lambda x: x["path"].lower())
    return out


if __name__ == "__main__":
    items = scan()
    out_file = Path(__file__).with_name("disk_inventory.json")
    out_file.write_text(json.dumps(items, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"roots={len(items)} files_total={sum(i['files'] for i in items)}")
    for i in items:
        print(f"{i['files']:>6} py={i['py']:<5} js={i['js']:<5} rs={i['rs']:<4} {i['path']}")
    sys.exit(0)
