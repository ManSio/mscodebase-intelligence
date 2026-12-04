from src.core.search.engine import Searcher, _looks_like_identifier_lookup


class _FakeStore:
    def search(self, query, limit=20):
        return [
            {"metadata": {"file": "src/a.py"}, "text": "code", "final_score": 3.0},
            {"metadata": {"file": "docs/a.md"}, "text": "doc a", "final_score": 2.0},
            {"metadata": {"file": "docs/a.md"}, "text": "doc a dup", "final_score": 1.9},
            {"metadata": {"file": "docs/b.md"}, "text": "doc b", "final_score": 1.0},
        ]


def test_search_docs_filters_and_dedupes():
    searcher = Searcher.__new__(Searcher)
    searcher._chunk_store = _FakeStore()
    out = searcher.search_docs("q", limit=2)
    assert [r["metadata"]["file"] for r in out] == ["docs/a.md", "docs/b.md"]
    assert all(r["source"] == "docs_fts" for r in out)


class _RootDocStore:
    def search(self, query, limit=20):
        return [
            {"metadata": {"file": "docs/en/X.md"}, "text": "x", "final_score": 4.0},
            {"metadata": {"file": "README.md"}, "text": "root", "final_score": 3.0},
        ]


def test_search_docs_returns_a_root_doc_the_router_can_select():
    searcher = Searcher.__new__(Searcher)
    searcher._chunk_store = _RootDocStore()
    out = searcher.search_docs("q", limit=2)
    assert [r["metadata"]["file"] for r in out] == ["docs/en/X.md", "README.md"]


def test_search_docs_without_store():
    searcher = Searcher.__new__(Searcher)
    searcher._chunk_store = None
    assert searcher.search_docs("q") == []


class _LangStore:
    def search(self, query, limit=20):
        return [
            {"metadata": {"file": "docs/en/X.md"}, "text": "x en", "final_score": 4.0},
            {"metadata": {"file": "docs/ru/X.md"}, "text": "x ru", "final_score": 3.9},
            {"metadata": {"file": "docs/en/Y.md"}, "text": "y en", "final_score": 3.0},
            {"metadata": {"file": "docs/ru/Y.md"}, "text": "y ru", "final_score": 2.9},
        ]


def test_search_docs_collapses_language_variants():
    searcher = Searcher.__new__(Searcher)
    searcher._chunk_store = _LangStore()
    out = searcher.search_docs("русский запрос", limit=5)
    assert [r["metadata"]["file"] for r in out] == ["docs/ru/X.md", "docs/ru/Y.md"]


class _ScoreStore:
    def __init__(self, docs, code):
        self._rows = [
            {"metadata": {"file": "docs/a.md"}, "final_score": docs},
            {"metadata": {"file": "src/a.py"}, "final_score": code},
        ]

    def search(self, query, limit=20):
        return self._rows


def test_prefers_docs_margin():
    searcher = Searcher.__new__(Searcher)
    searcher._docs_margin = 4.0
    searcher._chunk_store = _ScoreStore(10.0, 5.0)
    assert searcher.prefers_docs("q") is True
    searcher._chunk_store = _ScoreStore(5.0, 10.0)
    assert searcher.prefers_docs("q") is False
    searcher._chunk_store = _ScoreStore(8.0, 4.5)
    assert searcher.prefers_docs("q") is False  # margin 3.5 < 4.0


def test_identifier_shaped_query_is_not_routed_to_docs():
    """C24: docs win the BM25 margin by token coincidence, hiding the code hit.

    `real2-stress-0` tokenizes to `real2 OR stress OR 0`; on the real index
    docs_max=14.03 vs code_max=0.73 (probe_routing.json). The identifier has
    to stay on the hybrid route where the code chunk is reachable.
    """
    searcher = Searcher.__new__(Searcher)
    searcher._docs_margin = 4.0
    searcher._chunk_store = _ScoreStore(14.03, 0.73)

    assert searcher.prefers_docs("real2-stress-0") is False
    assert searcher.prefers_docs("real2-stress-0 usage") is False
    assert searcher.prefers_docs("stress_real2_0") is False
    assert searcher.prefers_docs("src/core/engine.py") is False
    assert searcher.prefers_docs("module::Thing") is False

    # Multi-word questions keep the tuned E57 routing, including English
    # hyphenated prose with no code signal (no digit, no `_`, no path/`::`).
    assert searcher.prefers_docs("how does the search pipeline work") is True
    assert searcher.prefers_docs("state-of-the-art design") is True
    assert searcher.prefers_docs("readme.md contents") is True


def test_doc_chunk_uses_the_shared_row_predicate():
    from src.core.search.engine import _is_doc_chunk

    assert _is_doc_chunk({"file": "docs/api.yaml"})
    assert _is_doc_chunk({"file": "README"})
    assert _is_doc_chunk({"file": "notes.ipynb"})
    assert not _is_doc_chunk({"file": "src/x.py"})


def test_identifier_lookup_classifier_matrix():
    for query in (
        "real2-stress-0", "real2-stress-0 usage", "get_user_by_id",
        "module::Thing", "src/core/engine.py", "engine.Searcher",
        "config.yaml", "--verbose flag", "getUserById", "PropagationEngine",
        "XMLParser", "HTTPServer", "S3Client", r"C:\proj\src\engine.py",
        "src/HTTPServer", "core/XMLParser", "requirements.txt",
        "CMakeLists.txt", "src/config.md", "security.py", "agents.py",
        "license.py", "`XMLParser`", "License", "Security", "License.",
    ):
        assert _looks_like_identifier_lookup(query) is True, query
    for query in (
        "where is the precommit gate", "how does search work",
        "state-of-the-art design", "readme.md contents", "release notes",
        "background-color", "release-2026 notes", "v1.2.3 changelog",
        "e.g. this example", "-5", "and/or", "TCP/IP", "foo/bar",
        "KNOWN_ISSUES.md", "docs/en/CLIENTS.md", "docs/config.yaml",
        "doc/config.yaml", "README", "LICENSE", "README.txt", "LICENSE.",
        "API documentation", "HTTP protocol", "JSON schema", "SQL query",
    ):
        assert _looks_like_identifier_lookup(query) is False, query


class _TextStore:
    def __init__(self, code_text: str, code_file: str = "src/a.py"):
        self._rows = [
            {"metadata": {"file": "docs/a.md"}, "text": "", "final_score": 10.0},
            {"metadata": {"file": code_file}, "text": code_text,
             "final_score": 1.0},
        ]

    def search(self, query, limit=20):
        return self._rows


def test_ambiguous_hyphen_is_decided_by_an_exact_code_occurrence():
    searcher = Searcher.__new__(Searcher)
    searcher._docs_margin = 4.0

    searcher._chunk_store = _TextStore("background-color: red")
    assert searcher.prefers_docs("how to set background-color") is False

    searcher._chunk_store = _TextStore("")
    assert searcher.prefers_docs("how to set background-color") is True

    # Single-slash prose is the same class; code occurrence keeps the code route.
    searcher._chunk_store = _TextStore("route: and/or")
    assert searcher.prefers_docs("what does and/or mean") is False
    searcher._chunk_store = _TextStore("")
    assert searcher.prefers_docs("what does and/or mean") is True
    # A root prose file is a doc, not code: its literal must not force code.
    searcher._chunk_store = _TextStore("and/or", code_file="AGENT_DIARY.md")
    assert searcher.prefers_docs("what does and/or mean") is True
    # A non-markdown file under docs/ is a doc row too (one shared predicate).
    searcher._chunk_store = _TextStore("and/or", code_file="docs/api.yaml")
    assert searcher.prefers_docs("what does and/or mean") is True

    # Code outside src/tools/scripts/tests still counts for the margin and the
    # weak-token check.
    searcher._chunk_store = _TextStore(
        "state-of-the-art", code_file="adapters/a.py"
    )
    assert searcher.prefers_docs("state-of-the-art design") is False


class _MarginStore:
    def __init__(self, docs_score, code_score, code_file):
        self._rows = [
            {"metadata": {"file": "docs/a.md"}, "text": "",
             "final_score": docs_score},
            {"metadata": {"file": code_file}, "text": "",
             "final_score": code_score},
        ]

    def search(self, query, limit=20):
        return self._rows


def test_code_outside_src_counts_for_the_docs_margin():
    searcher = Searcher.__new__(Searcher)
    searcher._docs_margin = 4.0

    searcher._chunk_store = _MarginStore(5.1, 1.2, "adapters/a.py")
    assert searcher.prefers_docs("how does the state work") is False
    # Root-level code files count as code too (install.py, conftest.py).
    searcher._chunk_store = _MarginStore(5.1, 1.2, "install.py")
    assert searcher.prefers_docs("how does the state work") is False

    searcher._chunk_store = _MarginStore(5.1, 1.2, "docs/a.md")
    assert searcher.prefers_docs("how does the state work") is True

    for prefix in ("extensions/", "deploy/", "examples/", "Src/"):
        searcher._chunk_store = _MarginStore(5.1, 1.2, f"{prefix}a.py")
        assert searcher.prefers_docs("how does the state work") is False, prefix

    # A root doc contributes to docs_max even without a docs/ directory.
    searcher._chunk_store = _MarginStore(10.0, 1.0, "src/a.py")
    searcher._chunk_store._rows[0]["metadata"]["file"] = "README.md"
    assert searcher.prefers_docs("how does the state work") is True
    # Only the README row is the high scorer; dropping `.markdown` from the
    # doc extensions would leave docs_max at the low docs/a.md score.
    searcher._chunk_store = _MarginStore(1.0, 10.0, "README.markdown")
    assert searcher.prefers_docs("how does the state work") is True
    # An extensionless root doc (LICENSE) is a doc row too.
    searcher._chunk_store = _MarginStore(1.0, 10.0, "LICENSE")
    assert searcher.prefers_docs("how does the state work") is True
    searcher._chunk_store = _MarginStore(1.0, 10.0, "README.txt")
    assert searcher.prefers_docs("how does the state work") is True
