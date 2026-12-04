"""investigate: identifier extraction, merge/dedup, honest empty answer.

The tool is the "one query in" entry: it runs search + symbols + grep in
parallel and merges them by (file, line), keeping every channel that found the
item. A channel that fails only degrades the answer.
"""

from __future__ import annotations

import asyncio
from pathlib import Path

from src.core.di_container import ServiceCollection
from src.mcp.tools.investigate_tool import InvestigateTool, _identifiers, _merge


def test_identifiers_prefer_code_shapes():
    ids = _identifiers("how does IndexStatusReporter compute total_chunks in the indexer")
    assert ids[0] == "IndexStatusReporter"
    assert "total_chunks" in ids
    assert "the" not in ids


def test_merge_dedups_and_keeps_channels():
    merged = _merge(
        [
            {"file": "a.py", "line": 10, "text": "from search", "score": 0.4, "weight": 0.6, "channels": {"search"}},
            {"file": "a.py", "line": 10, "text": "", "score": 0.0, "weight": 1.0, "channels": {"symbol"}},
            {"file": "b.py", "line": 5, "text": "grep only", "score": 0.0, "weight": 0.3, "channels": {"grep"}},
        ],
        limit=10,
    )
    assert len(merged) == 2
    first = merged[0]
    assert first["file"] == "a.py" and first["line"] == 10
    assert first["channels"] == {"search", "symbol"}
    assert first["rank"] == 1.0


def test_scripts_are_demoted_for_code_questions(monkeypatch):
    """A helper script that mentions the name is not the implementation.

    XERJ P05/P12: scripts/monitor.py and scripts/dataflow_experiment.py led
    ahead of src/ for code questions; demoting them moved P05 to rank 1.
    """
    from src.mcp.tools.investigate_tool import _bucket_penalty

    monkeypatch.setenv("MSCODEBASE_SCRIPTS_DEMOTE", "1")
    assert _bucket_penalty("scripts/monitor.py", "where is progress_file") == -2.0
    assert _bucket_penalty("src/core/artifact_paths.py",
                           "where is progress_file") == 0.0
    assert _bucket_penalty("scripts/monitor.py", "where is the script") == 0.0

    monkeypatch.setenv("MSCODEBASE_SCRIPTS_DEMOTE", "0")
    assert _bucket_penalty("scripts/monitor.py", "where is progress_file") == 0.0


def test_hints_reach_the_symbol_channel_and_lift_the_gate(tmp_path):
    """The host knows the language; it passes identifiers, the server uses them."""
    tool = _fake_tool(tmp_path)
    seen = []

    class _Symbols:
        def search_symbols(self, query, top_k=3):
            seen.append(query)
            return []

    tool.resolve_symbol_index = lambda **kw: _Symbols()  # type: ignore[assignment]

    out = asyncio.run(
        tool.execute(
            "где вычисляется путь прогресса",
            project_root=str(tmp_path),
            hints=["get_progress_file"],
        )
    )

    assert "ask_rewrite" not in out
    assert "get_progress_file" in seen


def test_without_hints_the_same_question_still_asks_for_an_identifier(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("MSCODEBASE_ASK_REWRITE", "1")  # the broad rule
    tool = _fake_tool(tmp_path)

    out = asyncio.run(
        tool.execute("где вычисляется путь прогресса", project_root=str(tmp_path))
    )

    assert "verdict: ask_rewrite" in out


def test_empty_result_is_not_invented():
    tool = InvestigateTool(ServiceCollection())
    text = tool._format("nothing here", [], [], [], [])
    assert "Ничего не найдено" in text


def test_memory_hits_match_title_or_body():
    from src.mcp.tools.investigate_tool import _memory_hits

    nodes = [
        {"data": {"title": "ADR-0003 verify-on-read", "description": "lazy validation"}},
        {"data": {"title": "Something else", "description": "unrelated"}},
    ]
    hits = _memory_hits(nodes, "how does verify-on-read work")
    assert hits == ["ADR-0003 verify-on-read"]


def test_memory_hits_ignore_short_tokens():
    from src.mcp.tools.investigate_tool import _memory_hits

    assert _memory_hits([{"title": "x"}], "how do we do it") == []


def test_execute_drops_generic_identifier_from_auto_extraction(tmp_path):
    """C5 wiring: the frequency filter must run inside execute, not just exist."""
    (tmp_path / "a.py").write_text("precommit = 1\n", encoding="utf-8")
    tool = _fake_tool(tmp_path)

    class _Store:
        def count(self):
            return 10000

        def document_frequency(self, term):
            return {"precommit": 2, "gate": 760}.get(term, 0)

        def search(self, query, limit=20):
            return []

    class _Searcher:
        _chunk_store = _Store()

        async def hybrid_search_async(self, query, limit=5, rerank=None):
            return []

    tool.resolve_searcher = lambda **kw: _Searcher()  # type: ignore[assignment]

    out = asyncio.run(
        tool.execute("where is the precommit gate", project_root=str(tmp_path))
    )

    assert "identifiers: precommit\n" in out, out[:400]


def test_bucket_penalty_is_case_insensitive():
    from src.mcp.tools.investigate_tool import _bucket_penalty

    assert _bucket_penalty("Docs/Research/x.md", "where is X") == -2.0
    assert _bucket_penalty("Docs/Archive/x.md", "where is X") == -2.0
    # A non-markdown file under docs/ is still a doc row (-1.5), not code.
    assert _bucket_penalty("Docs/api.yaml", "where is X") == -1.5
    assert _bucket_penalty("README.markdown", "where is X") == -1.5


def test_script_demotion_is_top_level_only():
    from src.mcp.tools.investigate_tool import _bucket_penalty

    assert _bucket_penalty("tools/scripts/x.py", "where is X") == 0.0
    assert _bucket_penalty("src/scripts/x.py", "where is X") == 0.0
    assert _bucket_penalty("scripts/x.py", "where is X") < 0
    assert _bucket_penalty("./scripts/x.py", "where is X") < 0
    assert _bucket_penalty("src/../scripts/x.py", "where is X") < 0
    # Absolute input is compared through the project-relative form.
    root = r"C:\proj"
    assert _bucket_penalty(r"C:\proj\scripts\x.py", "where is X", root) < 0
    assert _bucket_penalty(r"C:\proj\tools\scripts\x.py", "where is X", root) == 0.0


def test_case_variant_test_path_is_demoted(tmp_path):
    from src.mcp.tools.investigate_tool import _bucket_penalty

    assert _bucket_penalty("Tests/fixtures/sample.py", "where is X") < 0
    # Absolute rows take the same branch after `_relpath`: the file has no
    # test definitions, so only the case-insensitive path rule can demote it.
    sample = tmp_path / "Tests" / "fixtures" / "sample_module.py"
    sample.parent.mkdir(parents=True)
    sample.write_text("VALUE = 1\n", encoding="utf-8")
    assert _bucket_penalty(
        str(sample), "where is X", str(tmp_path)
    ) == -2.0


def test_hints_do_not_bypass_the_generic_identifier_filter(tmp_path):
    """C5: a hint lifts the rewrite gate, not the frequency filter."""
    (tmp_path / "a.py").write_text("precommit = 1\n", encoding="utf-8")
    tool = _fake_tool(tmp_path)

    class _Store:
        def count(self):
            return 10000

        def document_frequency(self, term):
            return {"precommit": 2, "gate": 760}.get(term, 0)

        def search(self, query, limit=20):
            return []

    class _Searcher:
        _chunk_store = _Store()

        async def hybrid_search_async(self, query, limit=5, rerank=None):
            return []

    tool.resolve_searcher = lambda **kw: _Searcher()  # type: ignore[assignment]

    out = asyncio.run(
        tool.execute(
            "where is the precommit gate",
            project_root=str(tmp_path),
            hints=["precommit_gate"],
        )
    )

    assert "identifiers: precommit_gate, precommit\n" in out, out[:400]
    assert "identifiers: precommit_gate, precommit, gate" not in out

    # A single generic auto word must not ride along with a host hint.
    out = asyncio.run(
        tool.execute(
            "where is the gate",
            project_root=str(tmp_path),
            hints=["precommit_gate"],
        )
    )
    assert "identifiers: precommit_gate\n" in out, out[:400]


def _name_searcher(file_path: str, text: str):
    class _Store:
        def count(self):
            return 100

        def document_frequency(self, term):
            return 0

        def search(self, query, limit=20):
            return [{
                "text": text,
                "metadata": {
                    "file": file_path, "symbol_name": "", "start_line": 1,
                    "symbol_kind": "",
                },
            }]

    class _Searcher:
        _chunk_store = _Store()

        async def hybrid_search_async(self, query, limit=5, rerank=None):
            return []

    return _Searcher()


def test_name_channel_does_not_promote_docs_for_a_code_question(tmp_path):
    """C5: docs citing `PRECOMMIT_GATE` are context, not the implementation."""
    tool = _fake_tool(tmp_path)
    tool.resolve_searcher = lambda **kw: _name_searcher(
        "docs/en/GUIDE.md", "DEFAULT_LINE_LENGTH = 88"
    )  # type: ignore[assignment]

    out = asyncio.run(
        tool.execute("where is the default line length", project_root=str(tmp_path))
    )

    assert "docs/en/GUIDE.md" not in out, out[:400]

    # Root prose is the same class as docs/ for a code question.
    tool = _fake_tool(tmp_path)
    tool.resolve_searcher = lambda **kw: _name_searcher(
        "README.md", "DEFAULT_LINE_LENGTH = 88"
    )  # type: ignore[assignment]

    out = asyncio.run(
        tool.execute("where is the default line length", project_root=str(tmp_path))
    )

    assert "README.md" not in out, out[:400]

    tool = _fake_tool(tmp_path)
    tool.resolve_searcher = lambda **kw: _name_searcher(
        "src/const.py", "DEFAULT_LINE_LENGTH = 88"
    )  # type: ignore[assignment]

    out = asyncio.run(
        tool.execute("where is the default line length", project_root=str(tmp_path))
    )

    assert "src/const.py" in out, out[:400]


def _fake_tool(tmp_path: Path) -> InvestigateTool:
    tool = InvestigateTool(ServiceCollection())

    async def _noop(*args, **kwargs):
        return None

    class _Searcher:
        async def hybrid_search_async(self, query, limit=5, rerank=None):
            return [{"file_path": "a.py", "line": 3, "text": "hit", "score": 1.0}]

    class _Symbols:
        def search_symbols(self, query, top_k=3):
            return []

    class _Indexer:
        project_path = tmp_path

    tool.require_ready_project = _noop  # type: ignore[assignment]
    tool.resolve_searcher = lambda **kw: _Searcher()  # type: ignore[assignment]
    tool.resolve_symbol_index = lambda **kw: _Symbols()  # type: ignore[assignment]
    tool.resolve_indexer = lambda **kw: _Indexer()  # type: ignore[assignment]
    return tool


def test_execute_returns_merged_answer(tmp_path):
    (tmp_path / "a.py").write_text("hit = 1\n", encoding="utf-8")
    tool = _fake_tool(tmp_path)

    out = asyncio.run(tool.execute("where is hit", project_root=str(tmp_path)))

    assert "investigate" in out
    assert "a.py:3" in out
    assert "[search" in out


class _Ref:
    """SymbolRef-совместимый объект: поля symbol/file_path, не name/file."""

    symbol = "IndexStatusReporter"
    file_path = "src/core/indexing/index_status.py"
    line = 22
    kind = "class"


def test_symbol_ref_fields_are_mapped(tmp_path):
    tool = _fake_tool(tmp_path)

    class _Symbols:
        def search_symbols(self, query, top_k=3):
            return [_Ref()]

    tool.resolve_symbol_index = lambda **kw: _Symbols()  # type: ignore[assignment]

    out = asyncio.run(tool.execute("IndexStatusReporter", project_root=str(tmp_path)))

    assert "IndexStatusReporter" in out
    assert "index_status.py:22" in out


def test_literal_only_identifier_is_named_in_the_answer(tmp_path, monkeypatch):
    """Совпадение только в литерале: ответ называет scope и НЕ уходит в отказ.

    Тест пинит РЕШЕНИЕ, а не подстроку: индекс символов отвечает «не знаю
    такого», поэтому отказ возможен только если `filtered` не дошёл до
    решающих веток (ревью №4, major 3.4).
    """
    from src.core.indexing.parser import CodeParser
    from src.mcp.tools.grep_tool import GrepCodeTool

    monkeypatch.setattr(GrepCodeTool, "resolve_parser", lambda self: CodeParser())
    (tmp_path / "types.py").write_text(
        "KIND = 'implemented_by'\n", encoding="utf-8"
    )
    tool = _fake_tool(tmp_path)

    class _UnknownSymbols:
        def search_symbols(self, query, top_k=3):
            return []

        def has_symbol(self, name):
            return False

    tool.resolve_symbol_index = lambda **kw: _UnknownSymbols()  # type: ignore[assignment]

    out = asyncio.run(tool.execute("implemented_by", project_root=str(tmp_path)))

    # 1) причина abstain называет литералы, 2) строка exact — тоже,
    # 3) отказа нет: совпадение в литерале — это найденное имя, не «нет имени».
    verdict_line = next(line for line in out.splitlines() if "verdict:" in line)
    assert "only inside comments/strings" in verdict_line, verdict_line
    exact_lines = [ln for ln in out.splitlines() if "exact:" in ln]
    assert any("occurrence(s) sit inside" in ln for ln in exact_lines), exact_lines
    assert "withheld" not in out.lower(), out
    assert "subject does not occur" not in out
