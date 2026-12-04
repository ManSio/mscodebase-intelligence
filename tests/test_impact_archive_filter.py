"""P2-2: archived trees must not count as call sites in impact analysis."""
from pathlib import Path

from src.core.graph import EdgeType, NodeLabel, PropertyGraph
from src.core.indexing.symbol_index import SymbolIndex
from src.core.search.graph_adapter import SymbolIndexAdapter


def _seed(tmp_path):
    live = tmp_path / "src" / "live.py"
    other = tmp_path / "src" / "other.py"
    archived = tmp_path / "docs" / "research" / "old_snapshot.py"
    live.parent.mkdir(parents=True)
    archived.parent.mkdir(parents=True)
    live.write_text("def target():\n    pass\n", encoding="utf-8")
    other.write_text("target()\n", encoding="utf-8")
    archived.write_text("target()\n", encoding="utf-8")

    si = SymbolIndex()
    si.add_definitions(
        str(live),
        [
            {"name": "target", "line": 1, "kind": "function"},
            {"name": "live_caller", "line": 5, "kind": "function"},
        ],
    )
    si.add_definitions(
        str(other), [{"name": "other_caller", "line": 1, "kind": "function"}]
    )
    si.add_definitions(
        str(archived),
        [
            {"name": "archived_caller", "line": 1, "kind": "function"},
            {"name": "archived_callee", "line": 2, "kind": "function"},
        ],
    )
    si.add_definitions(
        str(other), [{"name": "live_callee", "line": 2, "kind": "function"}]
    )
    si.add_references(
        str(archived),
        [{"caller": "archived_caller", "callee": "target", "line": 1}],
    )
    si.add_references(
        str(other),
        [{"caller": "other_caller", "callee": "target", "line": 1}],
    )
    si.add_references(
        str(live),
        [
            {"caller": "live_caller", "callee": "target", "line": 5},
            {"caller": "target", "callee": "archived_callee", "line": 6},
            {"caller": "target", "callee": "live_callee", "line": 7},
        ],
    )
    return si, live, other


def test_impact_ignores_archived_callers(tmp_path):
    si, _live, _other = _seed(tmp_path)
    result = si.get_impact_analysis("target", depth=1)

    caller_symbols = [c["symbol"] for c in result["call_graph"]["callers"]]
    assert "live_caller" in caller_symbols  # positive control
    assert "archived_caller" not in caller_symbols

    affected = [f.replace("\\", "/") for f in result["affected_files"]]
    assert not any("/docs/research/" in f for f in affected)
    assert any(f.endswith("/src/live.py") for f in affected)


def test_architectural_diff_ignores_archived_callers(tmp_path):
    si, live, other = _seed(tmp_path)
    diff = si.get_architectural_diff([str(live)])

    callers = [c["called_from"].replace("\\", "/") for c in diff["affected_callers"]]
    # Positive control: a live caller from another source file must survive.
    assert any(c.endswith("/src/other.py") for c in callers), callers
    assert not any("/docs/research/" in c for c in callers)
    files = [f.replace("\\", "/") for f in diff["impact_files"]]
    assert not any("/docs/research/" in f for f in files)
    assert any(f.endswith("/src/other.py") for f in files), files
    assert any(s["symbol"] == "target" for s in diff["added_symbols"])

    # The legacy copy echoes the same accepted list and filters archives in
    # both call-chain directions.
    assert si.get_architectural_diff([None])["changed_files"] == []
    assert any(
        s["symbol"] == "target"
        for s in si.get_architectural_diff(str(live))["added_symbols"]
    )
    chain = si.get_call_chain("target", direction="up", max_depth=1)
    chain_symbols = [c["symbol"] for c in chain["callers_chain"]]
    assert "other_caller" in chain_symbols
    assert "archived_caller" not in chain_symbols

    down = si.get_call_chain("target", direction="down", max_depth=1)
    down_symbols = [c["symbol"] for c in down["callees_chain"]]
    assert "live_callee" in down_symbols, down_symbols
    assert "archived_callee" not in down_symbols

    cg = si.build_call_graph("target", depth=1)
    cg_callees = [c["symbol"] for c in cg["callees"]]
    assert "live_callee" in cg_callees, cg_callees
    assert "archived_callee" not in cg_callees


def _graph_with_callers(tmp_path, names=("f.db",)):
    pg = PropertyGraph(tmp_path / names[0])
    root = tmp_path.resolve().as_posix()

    def node(name, qname, rel):
        pg.add_node(
            name=name, label=NodeLabel.FUNCTION, qualified_name=qname,
            file_path=f"{root}/{rel}", properties={"kind": "function"},
        )

    node("target", "p.f.target", "src/f.py")
    node("self_caller", "p.f.self", "src/f.py")
    node("target", "p.g.target", "src/g.py")
    node("live_caller", "p.f.live", "src/live.py")
    node("archived_caller", "p.old.archived", "docs/research/old.py")
    node("script_caller", "p.scripts.probe", "scripts/probe.py")
    node("archive_callee", "p.old.callee", "docs/research/callee.py")
    node("live_callee", "p.f.helper", "src/helper.py")
    # `src/archive` is real code, not the top-level archive tree.
    node("archive_dir_caller", "p.sa.caller", "src/archive/helper.py")
    pg.add_node(
        name="fileonly.py", label=NodeLabel.FILE,
        qualified_name="file.src/fileonly.py",
        file_path=f"{root}/src/fileonly.py", properties={},
    )
    for src in ("p.f.live", "p.old.archived", "p.scripts.probe", "p.f.self",
                "p.sa.caller"):
        pg.add_edge(src, "p.f.target", EdgeType.CALLS, properties={"line": 1})
    for tgt in ("p.old.callee", "p.f.helper"):
        pg.add_edge("p.f.target", tgt, EdgeType.CALLS, properties={"line": 2})
    return pg


def test_graph_adapter_impact_ignores_archived_callers(tmp_path):
    """Live MCP uses SymbolIndexAdapter in PURE mode, not SymbolIndex."""
    pg = _graph_with_callers(tmp_path)
    adapter = SymbolIndexAdapter(
        pg, mode=SymbolIndexAdapter.MODE_PURE, project_root=str(tmp_path)
    )
    res = adapter.get_impact_analysis("target", depth=1)
    callers = [c["symbol"] for c in res["call_graph"]["callers"]]
    callees = [c["symbol"] for c in res["call_graph"]["callees"]]

    assert "live_caller" in callers
    assert "archived_caller" not in callers
    assert "script_caller" not in callers
    # Only TOP-LEVEL archive trees are one-off; src/archive is real code.
    assert "archive_dir_caller" in callers
    # B1: outgoing edges must not feed the archive either.
    assert "live_callee" in callees
    assert "archive_callee" not in callees
    affected = [f.replace("\\", "/") for f in res["affected_files"]]
    assert not any("/docs/research/" in f for f in affected)
    assert not any("/scripts/" in f for f in affected)

    chain = adapter.get_call_chain("target", direction="down", max_depth=1)
    callee_chain = [c["symbol"] for c in chain["callees_chain"]]
    assert "live_callee" in callee_chain
    assert "archive_callee" not in callee_chain

    # The up direction takes the project root too: src/archive stays visible.
    up = adapter.get_call_chain("target", direction="up", max_depth=1)
    caller_chain = [c["symbol"] for c in up["callers_chain"]]
    assert "archive_dir_caller" in caller_chain, caller_chain
    assert "archived_caller" not in caller_chain
    pg.close()


def test_graph_adapter_diff_reads_graph_with_relative_input(tmp_path):
    """PURE mode has no in-memory defs; the diff must read the graph.

    The input is relative and resolved against the project root, not CWD.
    """
    pg = _graph_with_callers(tmp_path)
    adapter = SymbolIndexAdapter(
        pg, mode=SymbolIndexAdapter.MODE_PURE, project_root=str(tmp_path)
    )

    diff = adapter.get_architectural_diff(["src/f.py", "src/g.py"])

    targets = [s for s in diff["added_symbols"] if s["symbol"] == "target"]
    # Same name/line/kind in two files must stay two rows (file is identity).
    assert len(targets) == 2, targets
    assert len({s["file"] for s in targets}) == 2, targets
    callers = [c["called_from"].replace("\\", "/") for c in diff["affected_callers"]]
    assert any(c.endswith("/src/live.py") for c in callers), callers
    assert not any(c.endswith("/src/f.py") for c in callers), callers
    assert not any("/docs/research/" in c for c in callers)
    assert not any("/scripts/" in c for c in callers)

    # A missing file and a FILE-only file produce no symbols, not an exception.
    assert adapter.get_architectural_diff(["src/missing.py"])["added_symbols"] == []
    assert adapter.get_architectural_diff(["src/fileonly.py"])["added_symbols"] == []
    # A bare path is accepted as a one-element list, in both copies.
    bare = adapter.get_architectural_diff(str(tmp_path / "src" / "f.py"))
    assert any(s["symbol"] == "target" for s in bare["added_symbols"])
    # Bad input is ignored, not a TypeError that the caller swallows; the
    # payload never echoes None back.
    empty = adapter.get_architectural_diff(None)
    assert empty["added_symbols"] == [] and empty["changed_files"] == []
    bad = adapter.get_architectural_diff([None])
    assert bad["added_symbols"] == [] and bad["changed_files"] == []
    pg.close()


def test_diff_resolves_a_relative_project_root(tmp_path, monkeypatch):
    pg = _graph_with_callers(tmp_path)
    monkeypatch.chdir(tmp_path.parent)
    adapter = SymbolIndexAdapter(
        pg, mode=SymbolIndexAdapter.MODE_PURE, project_root=tmp_path.name
    )
    # Move CWD after construction: only the __init__ resolution makes this
    # relative root still point at the project.
    monkeypatch.chdir(tmp_path)

    assert Path(adapter._project_root).is_absolute()
    diff = adapter.get_architectural_diff(["src/f.py"])
    assert any(s["symbol"] == "target" for s in diff["added_symbols"])

    # Move CWD outside the project: a bare resolve would miss; the stored
    # root join must still find the graph nodes.
    monkeypatch.chdir(tmp_path.parent)
    diff = adapter.get_architectural_diff(["src/f.py"])
    assert any(s["symbol"] == "target" for s in diff["added_symbols"])
    pg.close()


def test_get_tests_for_symbol_uses_the_adapter_root(tmp_path, monkeypatch):
    pg = PropertyGraph(tmp_path / "tests.db")
    root = tmp_path.resolve().as_posix()
    pg.add_node(
        name="target", label=NodeLabel.FUNCTION, qualified_name="p.f.target",
        file_path=f"{root}/src/f.py", properties={"kind": "function"},
    )
    pg.add_node(
        name="test_target", label=NodeLabel.TEST,
        qualified_name="p.t.test_target",
        file_path=f"{root}/tests/test_f.py", properties={"line": 1},
    )
    pg.add_edge("p.t.test_target", "p.f.target", EdgeType.TESTS,
                properties={"line": 1})
    monkeypatch.chdir(tmp_path.parent)
    adapter = SymbolIndexAdapter(
        pg, mode=SymbolIndexAdapter.MODE_PURE, project_root=tmp_path.name
    )

    refs = adapter.get_tests_for_symbol("target", "src/f.py")

    assert [r.symbol for r in refs] == ["test_target"]
    pg.close()


def test_hybrid_call_graph_filters_archived_refs(tmp_path):
    """HYBRID in-memory path has its own caller/callee loops."""
    pg = PropertyGraph(tmp_path / "hybrid.db")
    adapter = SymbolIndexAdapter(
        pg, mode=SymbolIndexAdapter.MODE_HYBRID, project_root=str(tmp_path)
    )
    live = (tmp_path / "src" / "live.py").resolve().as_posix()
    archived = (tmp_path / "docs" / "research" / "old.py").resolve().as_posix()

    adapter._hybrid_add_definitions(
        live,
        [
            {"name": "target", "line": 1, "kind": "function"},
            {"name": "live_callee", "line": 2, "kind": "function"},
        ],
    )
    adapter._hybrid_add_definitions(
        archived, [{"name": "archived_callee", "line": 2, "kind": "function"}]
    )
    adapter._hybrid_add_references(
        live,
        [
            {"caller": "live_caller", "callee": "target", "line": 2},
            {"caller": "target", "callee": "live_callee", "line": 4},
            {"caller": "target", "callee": "archived_callee", "line": 5},
        ],
    )
    adapter._hybrid_add_references(
        archived, [{"caller": "archived_caller", "callee": "target", "line": 3}]
    )

    res = adapter.get_impact_analysis("target", depth=1)
    callers = [c["symbol"] for c in res["call_graph"]["callers"]]
    callees = [c["symbol"] for c in res["call_graph"]["callees"]]

    assert "live_caller" in callers
    assert "archived_caller" not in callers
    assert "live_callee" in callees, callees
    assert "archived_callee" not in callees

    chain = adapter._hybrid_call_chain("target", "both", 1)
    chain_callers = [c["symbol"] for c in chain["callers_chain"]]
    chain_callees = [c["symbol"] for c in chain["callees_chain"]]
    assert "live_caller" in chain_callers and "archived_caller" not in chain_callers
    assert "live_callee" in chain_callees and "archived_callee" not in chain_callees
    pg.close()


def test_legacy_archive_path_is_root_aware_and_normalized():
    from src.core.indexing.symbol_index import _is_archive_path

    root = r"C:\proj"
    assert _is_archive_path(r"C:\proj\src\..\docs\research\x.py", root)
    assert _is_archive_path(r"C:\proj\Docs\Research\x.py", root)
    assert not _is_archive_path(r"C:\proj\src\archive\x.py", root)
    # Top-level scripts are one-off in the adapter; keep the legacy filter in
    # step so both impact implementations agree.
    assert _is_archive_path("scripts/gate.py")
    assert _is_archive_path(r"C:\proj\scripts\gate.py", root)
    assert not _is_archive_path(r"C:\proj\tools\scripts\gate.py", root)
    assert _is_archive_path(r"C:\proj2\docs\research\x.py")  # no root: legacy
    # Same drive-pop fail-open as the adapter: keep, do not classify.
    assert not _is_archive_path(r"C:\proj\..\..\proj\docs\research\x.py")
    # Leading-slash drive and UNC forms compare as the same key as the adapter.
    assert _is_archive_path("/C:/proj/docs/research/x.py", "C:/proj")
    assert _is_archive_path("//server/share/p/docs/research/x.py",
                            "//server/share/p")


def test_scan_changes_renders_impact_file_strings():
    """The diff returns path strings; rendering must not assume dicts."""
    from src.mcp.tools.analysis_tools import ScanChangesTool

    lines = ScanChangesTool._format_impact_files({
        "impact_files": ["src/a.py", {"file": "src/b.py", "impact": "caller"}],
    })

    assert lines == ["  • src/a.py", "  • src/b.py (caller)"]


def test_one_off_path_filter_handles_windows_and_relative_paths():
    is_one_off = SymbolIndexAdapter._is_one_off_script
    root = r"C:\proj"

    assert is_one_off(r"C:\proj\docs\research\x.py", root)
    assert is_one_off("docs/research/x.py", root)
    assert is_one_off(r"C:\proj\scripts\x.py", root)
    assert is_one_off(r"C:/proj/experiments/x.py", root)
    assert not is_one_off(r"C:\proj\src\ok.py", root)
    assert not is_one_off("src/ok.py", root)
    # Root-relative: only top-level trees are one-off, not real code that
    # happens to live under src/archive or tools/scripts.
    assert not is_one_off(r"C:\proj\src\archive\x.py", root)
    assert not is_one_off(r"C:\proj\tools\scripts\x.py", root)
    # `..` collapses before the root comparison; a sibling root does not match.
    assert is_one_off(r"C:\proj\src\..\docs\research\x.py", root)
    assert not is_one_off(r"C:\proj2\docs\research\x.py", root)
    # Case-insensitive on Windows, and `..` above the drive root is kept.
    assert is_one_off(r"C:\proj\Docs\Research\x.py", root)
    assert not is_one_off(r"C:\proj\..\..\proj\docs\research\x.py", root)
    # UNC roots keep their double slash through normpath.
    assert is_one_off(r"\\server\share\p\docs\research\x.py",
                      r"\\server\share\p")
    # A project at the drive root is the same form as `/C:/...`.
    assert is_one_off("C:/docs/research/x.py", "C:/")
    assert is_one_off("C:/scripts/x.py", "C:/")
    assert not is_one_off("C:/src/ok.py", "C:/")
    # Legacy no-root calls keep the segment-anywhere rule.
    assert is_one_off(r"C:\proj\src\archive\x.py")
    # A `..` walk above the drive root is not classified (kept), even without
    # a root: posixpath would otherwise drop `C:` and match later segments.
    assert not is_one_off(r"C:\proj\..\..\proj\docs\research\x.py")
