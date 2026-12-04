"""One definition of a documentation row for routing and ranking.

Three copies used to disagree (`docs/` vs `doc/`, `.txt` vs not,
`.markdown` vs not), so the same file could be a doc for the margin and code
for the bucket penalty. Callers pass project-relative paths (the chunk store
and `investigate._relpath` both normalize before use).
"""

from __future__ import annotations

DOC_EXTENSIONS = (".md", ".markdown", ".rst", ".txt", ".ipynb")
_DOC_DIRS = ("docs/", "doc/")
_DOC_BASENAMES = frozenset({
    "readme", "changelog", "contributing", "security", "license",
    "known_issues", "agent_diary", "agents",
})


def is_doc_path(path: object) -> bool:
    """True for docs/doc paths, doc extensions, and extensionless root docs."""
    fp = str(path or "").replace("\\", "/").lstrip("./").lower()
    if not fp:
        return False
    if fp.startswith(_DOC_DIRS) or fp.endswith(DOC_EXTENSIONS):
        return True
    last = fp.rsplit("/", 1)[-1]
    return "." not in last and last in _DOC_BASENAMES


__all__ = ["DOC_EXTENSIONS", "is_doc_path"]
