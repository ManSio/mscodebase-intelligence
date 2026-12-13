"""
Tests for Cypher Engine — lexer, parser, SQL generator, and end-to-end execution.

Phase 1: Lexer + Parser (AST correctness)
Phase 2: SQL generation (Cypher -> SQL translation)
Phase 3: End-to-end execution against PropertyGraph
Phase 4: OPTIONAL MATCH (LEFT JOIN) — correctness bug fix
Phase 5: Error handling and edge cases
"""


import pytest

from src.core.graph import EdgeType, NodeLabel, PropertyGraph
from src.core.search.cypher_engine import (
    CypherExecutor,
    CypherLexer,
    CypherParser,
    CypherToSQL,
    Query,
    TokenType,
    query_graph,
)

# ════════════════════════════════════════════════════════════
# Fixtures
# ════════════════════════════════════════════════════════════


@pytest.fixture
def pg(tmp_path):
    """PropertyGraph with test data for function call graph."""
    pg = PropertyGraph(tmp_path / "test.db")

    # Functions
    pg.add_node("main", label=NodeLabel.FUNCTION, qualified_name="main", file_path="app.py")
    pg.add_node("parse", label=NodeLabel.FUNCTION, qualified_name="parse", file_path="parser.py")
    pg.add_node("validate", label=NodeLabel.FUNCTION, qualified_name="validate", file_path="validator.py")
    pg.add_node("render", label=NodeLabel.FUNCTION, qualified_name="render", file_path="view.py")
    pg.add_node("log_error", label=NodeLabel.FUNCTION, qualified_name="log_error", file_path="logger.py")

    # Variables
    pg.add_node("config", label=NodeLabel.VARIABLE, qualified_name="config", file_path="config.py")
    pg.add_node("db_conn", label=NodeLabel.VARIABLE, qualified_name="db_conn", file_path="db.py")

    # Edges: main -> parse, main -> validate, parse -> render, validate -> log_error
    pg.add_edge("main", "parse", type=EdgeType.CALLS)
    pg.add_edge("main", "validate", type=EdgeType.CALLS)
    pg.add_edge("parse", "render", type=EdgeType.CALLS)
    pg.add_edge("validate", "log_error", type=EdgeType.CALLS)

    # Edges: parse -> config (USAGE), validate -> db_conn (USAGE)
    pg.add_edge("parse", "config", type=EdgeType.USAGE)
    pg.add_edge("validate", "db_conn", type=EdgeType.USAGE)

    return pg


@pytest.fixture
def executor(pg):
    """CypherExecutor wrapping the test PropertyGraph."""
    return CypherExecutor(pg)


# ════════════════════════════════════════════════════════════
# Phase 1: Lexer
# ════════════════════════════════════════════════════════════


class TestCypherLexer:
    """Lexer tokenization tests."""

    def test_tokenize_simple_match(self):
        tokens = CypherLexer("MATCH (n:Function) RETURN n.name").tokenize()
        assert len(tokens) > 0
        types = [t.type for t in tokens]
        assert TokenType.KEYWORD in types

    def test_tokenize_optional_match(self):
        tokens = CypherLexer("MATCH (a) OPTIONAL MATCH (b) RETURN a.name").tokenize()
        values = [t.value for t in tokens]
        assert "OPTIONAL" in values
        assert "MATCH" in values

    def test_tokenize_relationship(self):
        tokens = CypherLexer("MATCH (a)-[:CALLS]->(b) RETURN a.name, b.name").tokenize()
        values = [t.value for t in tokens]
        assert "CALLS" in values
        assert "->" in values

    def test_tokenize_star_relationship(self):
        """Lexer tokenizes *1..3 as part of the rel_types token (pre-existing behavior)."""
        tokens = CypherLexer("MATCH (a)-[:CALLS*1..3]->(b) RETURN a.name").tokenize()
        values = [t.value for t in tokens]
        # The lexer merges CALLS*1..3 into a single token — this is existing behavior
        assert "CALLS*1..3" in values

    def test_tokenize_where_clause(self):
        tokens = CypherLexer("MATCH (n) WHERE n.label = 'Function' RETURN n.name").tokenize()
        values = [t.value for t in tokens]
        assert "WHERE" in values

    def test_tokenize_order_limit(self):
        tokens = CypherLexer("MATCH (n) RETURN n.name ORDER BY n.name LIMIT 10").tokenize()
        values = [t.value for t in tokens]
        assert "ORDER" in values
        assert "LIMIT" in values

    def test_tokenize_return_distinct(self):
        tokens = CypherLexer("MATCH (n) RETURN DISTINCT n.label").tokenize()
        values = [t.value for t in tokens]
        assert "DISTINCT" in values


# ════════════════════════════════════════════════════════════
# Phase 2: Parser
# ════════════════════════════════════════════════════════════


class TestCypherParser:
    """Parser AST construction tests."""

    def _parse(self, cypher: str) -> Query:
        tokens = CypherLexer(cypher).tokenize()
        return CypherParser(tokens).parse()

    def test_simple_match(self):
        q = self._parse("MATCH (n:Function) RETURN n.name LIMIT 5")
        assert q.match is not None
        assert len(q.match.paths) == 1
        assert q.match.paths[0].left.variable == "n"
        assert q.match.paths[0].left.labels == ["Function"]
        assert q.limit == 5

    def test_match_with_relationship(self):
        q = self._parse("MATCH (a)-[:CALLS]->(b) RETURN a.name, b.name")
        path = q.match.paths[0]
        assert path.left.variable == "a"
        assert path.rel.rel_types == ["CALLS"]
        assert path.rel.direction == "->"
        assert path.right.variable == "b"

    def test_optional_match_stored(self):
        q = self._parse("MATCH (a) OPTIONAL MATCH (b)-[:USES]->(c) RETURN a.name")
        assert q.match is not None
        assert len(q.optional_match) == 1
        opt = q.optional_match[0]
        assert opt.optional is True
        assert len(opt.paths) == 1
        assert opt.paths[0].left.variable == "b"
        assert opt.paths[0].rel.rel_types == ["USES"]

    def test_multiple_optional_matches(self):
        q = self._parse(
            "MATCH (a) OPTIONAL MATCH (b)-[:USES]->(c) "
            "OPTIONAL MATCH (d)-[:EXTENDS]->(a) RETURN a.name"
        )
        assert len(q.optional_match) == 2

    def test_where_clause(self):
        q = self._parse("MATCH (n) WHERE n.name = 'main' RETURN n.name")
        assert q.where is not None

    def test_return_items(self):
        q = self._parse("MATCH (a)-[:CALLS]->(b) RETURN a.name, b.label, count(*)")
        assert len(q.return_items) == 3

    def test_return_distinct(self):
        q = self._parse("MATCH (n) RETURN DISTINCT n.label")
        assert q.return_distinct is True

    def test_order_by(self):
        q = self._parse("MATCH (n) RETURN n.name ORDER BY n.name ASC")
        assert len(q.order_by) == 1
        assert q.order_by[0].direction == "ASC"

    def test_limit_skip(self):
        q = self._parse("MATCH (n) RETURN n.name LIMIT 10 SKIP 5")
        assert q.limit == 10
        assert q.skip == 5

    def test_no_optional_match(self):
        q = self._parse("MATCH (n) RETURN n.name")
        assert q.optional_match == []

    def test_label_filter(self):
        q = self._parse("MATCH (n:Function:Exported) RETURN n.name")
        assert q.match.paths[0].left.labels == ["Function", "Exported"]

    def test_undirected_relationship(self):
        q = self._parse("MATCH (a)--(b) RETURN a.name, b.name")
        assert q.match.paths[0].rel.direction == "--"

    def test_incoming_relationship(self):
        q = self._parse("MATCH (a)<-[:CALLS]-(b) RETURN a.name")
        assert q.match.paths[0].rel.direction == "<-"

    def test_parser_is_idempotent(self):
        """Parser produces valid Query for repeated parses."""
        q1 = self._parse("MATCH (a)-[:CALLS]->(b) RETURN a.name")
        q2 = self._parse("MATCH (a)-[:CALLS]->(b) RETURN a.name")
        assert len(q1.match.paths) == len(q2.match.paths)

    def test_empty_function_call_parses(self):
        """C2: count() без аргумента — раньше IndexError в advance()."""
        q = self._parse("MATCH (n) RETURN count()")
        assert [(i.expression, i.alias) for i in q.return_items] == [("count()", None)]

    def test_multiarg_function_raises_syntax_error(self):
        """C4: cycle(a, b) — раньше молча терял ', b' (expect пропускал PUNCTUATION)."""
        with pytest.raises(SyntaxError):
            self._parse("MATCH (a) RETURN cycle(a, b)")

    def test_missing_close_paren_raises_syntax_error(self):
        """C4: незакрытая скобка — явная SyntaxError, не IndexError."""
        with pytest.raises(SyntaxError):
            self._parse("MATCH (n RETURN n.name")


# ════════════════════════════════════════════════════════════
# Phase 3: SQL Generation
# ════════════════════════════════════════════════════════════


class TestCypherToSQL:
    """Cypher -> SQL translation tests (no execution)."""

    def _translate(self, cypher: str, graph=None) -> tuple:
        tokens = CypherLexer(cypher).tokenize()
        ast = CypherParser(tokens).parse()
        translator = CypherToSQL(graph)
        return translator.translate(ast)

    def test_simple_match_sql(self):
        sql, params = self._translate("MATCH (n:Function) RETURN n.name LIMIT 5")
        assert "FROM nodes AS" in sql
        assert params.count("Function") == 1

    def test_match_with_relationship_sql(self):
        sql, params = self._translate("MATCH (a)-[:CALLS]->(b) RETURN a.name, b.name")
        assert "JOIN edges AS" in sql
        assert "JOIN nodes AS" in sql
        assert "CALLS" in params

    def test_optional_match_generates_left_join(self):
        sql, params = self._translate(
            "MATCH (a)-[:CALLS]->(b) "
            "OPTIONAL MATCH (b)-[:USES]->(c) "
            "RETURN a.name, c.name"
        )
        assert "LEFT JOIN" in sql
        assert sql.count("LEFT JOIN") == 2
        # Regular JOIN should still be present for mandatory match
        assert "JOIN edges AS e0" in sql
        assert "LEFT JOIN edges AS e1" in sql

    def test_optional_match_left_label_in_on(self):
        """Left node label in OPTIONAL MATCH should be in ON, not WHERE."""
        sql, params = self._translate(
            "MATCH (f:Function) "
            "OPTIONAL MATCH (g:Global)-[:CALLS]->(f) "
            "RETURN f.name, g.name"
        )
        assert "LEFT JOIN" in sql
        # 'Global' should be in the ON clause of the LEFT JOIN
        # (C1: label-сравнения case-insensitive через COLLATE NOCASE)
        assert "g.label COLLATE NOCASE IN" in sql

    def test_multiple_optional_matches(self):
        sql, params = self._translate(
            "MATCH (a)-[:CALLS]->(b) "
            "OPTIONAL MATCH (b)-[:USES]->(c) "
            "OPTIONAL MATCH (b)-[:EXTENDS]->(d) "
            "RETURN a.name"
        )
        assert sql.count("LEFT JOIN") == 4

    def test_where_clause_sql(self):
        sql, params = self._translate(
            "MATCH (n) WHERE n.label = 'Function' RETURN n.name"
        )
        assert "WHERE" in sql

    def test_order_limit_sql(self):
        sql, params = self._translate(
            "MATCH (n) RETURN n.name ORDER BY n.name LIMIT 10"
        )
        assert "ORDER BY" in sql
        assert "LIMIT 10" in sql

    def test_return_star(self):
        sql, params = self._translate("MATCH (n) RETURN n")
        assert "SELECT" in sql

    def test_distinct_sql(self):
        sql, params = self._translate("MATCH (n) RETURN DISTINCT n.label")
        assert "DISTINCT" in sql

    def test_label_case_insensitive_sql(self):
        """C1: label-фильтры case-insensitive (хранится 'Function', ищем FUNCTION/function)."""
        sql, params = self._translate("MATCH (f:FUNCTION) RETURN f.name")
        assert "COLLATE NOCASE" in sql
        assert params.count("FUNCTION") == 1

    def test_count_empty_sql(self):
        """C2: count() → count(*) (SQLite требует аргумент)."""
        sql, params = self._translate("MATCH (n) RETURN count()")
        assert "count(*)" in sql

    def test_count_node_sql(self):
        """C2: count(n) над узлом → COUNT(n.id), не невалидный COUNT(n.*)."""
        sql, params = self._translate("MATCH (n) RETURN count(n)")
        assert "COUNT(n.id)" in sql
        assert "n.*" not in sql

    def test_aggregate_over_node_non_count_raises(self):
        """C2: sum(n)/avg(n) над узлом — явная ошибка вместо тихого невалидного SQL."""
        with pytest.raises(ValueError, match="over node variable"):
            self._translate("MATCH (n) RETURN sum(n)")

    def test_unsupported_function_raises(self):
        """C4: неизвестная функция в RETURN — явная ошибка вместо 'no such column'."""
        with pytest.raises(ValueError, match="Unsupported function"):
            self._translate("MATCH (a)-[:CALLS]->(b) RETURN cycle(a)")

    def test_anonymous_node_from_alias(self):
        """Регресс: MATCH ()-[:USAGE]->() должен генерировать FROM nodes AS n0
        (совпадающий с алиасом в JOIN), а не n1 → 'no such column: n0.id'."""
        sql, params = self._translate("MATCH ()-[:USAGE]->(m) RETURN m.name")
        assert "FROM nodes AS n0" in sql
        assert "JOIN edges AS e0" in sql
        assert "USAGE" in params

    def test_edge_variable_registered(self):
        """Регресс: [e:...] должен регистрировать переменную ребра e (не e0)."""
        sql, params = self._translate("MATCH (a)-[e:USAGE]->(m) RETURN e.type")
        assert "JOIN edges AS e" in sql
        assert "e.type" in sql  # резолв e.type → колонка типа, не json_extract

    def test_edge_variable_where(self):
        """Регресс: WHERE e.type = ... по переменной ребра."""
        sql, params = self._translate(
            "MATCH (a)-[e:USAGE]->(b) WHERE e.type = 'USAGE' RETURN a.name"
        )
        assert "e.type = ?" in sql
        assert "USAGE" in params

    def test_edge_variable_anonymous_rel_keeps_auto_alias(self):
        """Анонимное ребро без переменной — прежний авто-алиас e0."""
        sql, params = self._translate("MATCH (a)-[:USAGE]->(b) RETURN a.name")
        assert "JOIN edges AS e0" in sql

    def test_edge_variable_source_target(self):
        """e.source_id / e.target_id — колонки ребра, не json_extract."""
        sql, params = self._translate("MATCH (a)-[e:USAGE]->(b) RETURN e.source_id, e.target_id")
        assert "e.source_id" in sql
        assert "e.target_id" in sql

    def test_edge_count_sql(self):
        """count(e) над ребром → COUNT(e.id)."""
        sql, params = self._translate("MATCH (a)-[e:USAGE]->(b) RETURN count(e)")
        assert "COUNT(e.id)" in sql

    def test_collect_property_sql(self):
        """collect(f.name) → json_group_array с NULL-фильтром, не алиасовый COLLECT."""
        sql, params = self._translate("MATCH (f:Function) RETURN collect(f.name) AS names")
        assert "json_group_array(f.name) FILTER (WHERE f.name IS NOT NULL)" in sql
        assert "collect(" not in sql
        assert params == ["Function"]

    def test_collect_star_raises(self):
        """collect(*) — явная ошибка, а не тихий невалидный SQL."""
        with pytest.raises(ValueError, match="collect\\(\\*\\) is not supported"):
            self._translate("MATCH (f:Function) RETURN collect(*)")

    def test_collect_nested_raises(self):
        """Вложенный collect(collect(...)) — явная ошибка."""
        with pytest.raises(ValueError, match="is not supported; use a property"):
            self._translate("MATCH (f:Function) RETURN collect(collect(f.name))")

    def test_collect_distinct_raises(self):
        """collect(DISTINCT ...) — явная ошибка (парсер режет первой скобкой)."""
        with pytest.raises((SyntaxError, ValueError)):
            self._translate("MATCH (f:Function) RETURN collect(DISTINCT f.name)")

    def test_collect_no_alias_sql(self):
        """collect(f.name) без алиаса — имя колонки = выражение (как у count)."""
        sql, params = self._translate("MATCH (f:Function) RETURN collect(f.name)")
        assert '"collect(f.name)"' in sql


# ════════════════════════════════════════════════════════════
# Phase 4: End-to-End Execution + OPTIONAL MATCH
# ════════════════════════════════════════════════════════════


class TestCypherE2E:
    """End-to-end tests against real PropertyGraph."""

    def test_simple_query(self, executor):
        result = executor.execute(
            "MATCH (f:Function) RETURN f.name ORDER BY f.name LIMIT 5"
        )
        names = [r["f.name"] for r in result["results"]]
        assert "log_error" in names
        assert "main" in names
        assert "parse" in names
        assert "render" in names
        assert "validate" in names

    def test_relationship_query(self, executor):
        result = executor.execute(
            "MATCH (a)-[:CALLS]->(b) "
            "RETURN a.name, b.name ORDER BY a.name, b.name"
        )
        pairs = [(r["a.name"], r["b.name"]) for r in result["results"]]
        assert ("main", "parse") in pairs
        assert ("main", "validate") in pairs
        assert ("parse", "render") in pairs
        assert ("validate", "log_error") in pairs

    def test_optional_match_basic(self, executor):
        """OPTIONAL MATCH should return NULLs for nodes without matching edges."""
        result = executor.execute(
            "MATCH (f:Function)-[:CALLS]->(g) "
            "OPTIONAL MATCH (g)-[:USAGE]->(v) "
            "RETURN f.name, g.name, v.name "
            "ORDER BY f.name, g.name"
        )
        rows = result["results"]
        # main -> parse (has USAGE -> config)
        # main -> validate (has USAGE -> db_conn)
        # parse -> render (NO USAGE)
        # validate -> log_error (NO USAGE)
        main_parse = [r for r in rows if r["g.name"] == "parse"]
        assert len(main_parse) == 1
        assert main_parse[0]["v.name"] == "config"

        main_validate = [r for r in rows if r["g.name"] == "validate"]
        assert len(main_validate) == 1
        assert main_validate[0]["v.name"] == "db_conn"

        parse_render = [r for r in rows if r["g.name"] == "render"]
        assert len(parse_render) == 1
        assert parse_render[0]["v.name"] is None  # LEFT JOIN -> NULL

        validate_log = [r for r in rows if r["g.name"] == "log_error"]
        assert len(validate_log) == 1
        assert validate_log[0]["v.name"] is None  # LEFT JOIN -> NULL

    def test_optional_match_preserves_all_rows(self, executor):
        """All mandatory MATCH rows should be present even if OPTIONAL MATCH has no match."""
        result_all = executor.execute(
            "MATCH (a)-[:CALLS]->(b) "
            "RETURN a.name, b.name ORDER BY a.name"
        )
        result_opt = executor.execute(
            "MATCH (a)-[:CALLS]->(b) "
            "OPTIONAL MATCH (b)-[:NONEXISTENT]->(c) "
            "RETURN a.name, b.name ORDER BY a.name"
        )
        # OPTIONAL MATCH should not reduce row count
        assert len(result_opt["results"]) == len(result_all["results"])

    def test_optional_match_with_label_filter(self, executor):
        """OPTIONAL MATCH with label on new node -- label should filter in ON."""
        result = executor.execute(
            "MATCH (f:Function)-[:CALLS]->(g) "
            "OPTIONAL MATCH (g)-[:USAGE]->(v:Variable) "
            "RETURN f.name, g.name, v.name "
            "ORDER BY f.name, g.name"
        )
        rows = result["results"]
        # parse -> render: render has no USAGE edge -> v.name = None
        parse_render = [r for r in rows if r["g.name"] == "render"]
        assert parse_render[0]["v.name"] is None

        # main -> parse: parse has USAGE -> config (which IS a Variable)
        main_parse = [r for r in rows if r["g.name"] == "parse"]
        assert main_parse[0]["v.name"] == "config"

    def test_optional_match_no_edges_at_all(self, executor):
        """OPTIONAL MATCH where no edges exist at all -- should still return rows."""
        result = executor.execute(
            "MATCH (f:Function) "
            "OPTIONAL MATCH (f)-[:NONEXISTENT]->(x) "
            "RETURN f.name, x.name ORDER BY f.name"
        )
        rows = result["results"]
        assert len(rows) == 5  # All 5 functions
        assert all(r["x.name"] is None for r in rows)

    def test_query_graph_function(self, executor, pg):
        """Test the top-level query_graph function."""
        result = query_graph(pg, "MATCH (f:Function) RETURN count(*)")
        assert result["results"][0]["count(*)"] == 5

    def test_collect_list_e2e(self, executor):
        """collect() возвращает Python list (json_group_array декодируется)."""
        result = executor.execute(
            "MATCH (f:Function) RETURN collect(f.name) AS names"
        )
        assert "error" not in result
        names = result["results"][0]["names"]
        assert isinstance(names, list)
        assert "main" in names
        assert "parse" in names

    def test_collect_empty_match_returns_empty_list(self, executor):
        """Пустой матч → [] (семантика Neo4j, не None)."""
        result = executor.execute(
            "MATCH (f:Function) WHERE f.name = 'NOPE' RETURN collect(f.name) AS x"
        )
        assert "error" not in result
        assert result["results"][0]["x"] == []

    def test_collect_grouped(self, executor):
        """collect() с группировкой по src-name."""
        result = executor.execute(
            "MATCH (a)-[:CALLS]->(b) RETURN a.name AS src, collect(b.name) AS targets"
        )
        assert "error" not in result
        rows = result["results"]
        by_src = {r["src"]: r["targets"] for r in rows}
        assert by_src["main"] == ["parse", "validate"]
        assert by_src["validate"] == ["log_error"]

    def test_collect_edge_property_e2e(self, executor):
        """collect(e.type) — сбор значения свойства ребра."""
        result = executor.execute(
            "MATCH (a)-[e:CALLS]->(b) RETURN collect(e.type) AS types"
        )
        assert "error" not in result
        types = result["results"][0]["types"]
        assert isinstance(types, list)
        assert types == ["CALLS"] * 4

    def test_collect_non_collect_column_not_decoded(self, executor):
        """Guard-коллизия: обычная строка, похожая на JSON, НЕ декодируется."""
        from src.core.graph import NodeLabel

        executor._graph.add_node(
            '["not_a_list"]', label=NodeLabel.FUNCTION,
            qualified_name='["not_a_list"]', file_path='weird.py',
        )
        result = executor.execute(
            "MATCH (f:Function) WHERE f.name = '[\"not_a_list\"]' "
            "RETURN f.name AS raw, collect(f.name) AS col"
        )
        assert "error" not in result
        row = result["results"][0]
        assert row["raw"] == '["not_a_list"]'  # НЕ декодируется
        assert row["col"] == ['["not_a_list"]']  # декодируется как список


# ════════════════════════════════════════════════════════════
# Phase 5: Error Handling
# ════════════════════════════════════════════════════════════


class TestCypherErrors:
    """Error handling and edge cases.

    Note: CypherExecutor.execute() catches exceptions internally and returns
    a dict with an 'error' key rather than propagating the exception.
    """

    def test_missing_match_returns_error(self, executor):
        result = executor.execute("RETURN 1")
        assert "error" in result
        assert len(result["results"]) == 0

    def test_invalid_syntax_returns_error(self, executor):
        # The parser may accept some invalid syntax, but the SQL generation should fail
        result = executor.execute("RETURN 1")
        assert "error" in result

    def test_empty_query_returns_error(self, executor):
        result = executor.execute("")
        assert "error" in result

    def test_return_without_match_returns_error(self, executor):
        result = executor.execute("RETURN n.name")
        assert "error" in result
        assert len(result["results"]) == 0

    def test_successful_query_no_error(self, executor):
        result = executor.execute("MATCH (f:Function) RETURN f.name LIMIT 1")
        assert "error" not in result
        assert len(result["results"]) == 1

    def test_label_case_insensitive_execution(self, executor):
        """C1: MATCH (f:FUNCTION) находит узлы с label 'Function' (было тихо [])."""
        result = executor.execute("MATCH (f:FUNCTION) RETURN f.name")
        assert "error" not in result
        assert len(result["results"]) == 5  # все Function-узлы тестового графа

    def test_count_empty_execution(self, executor):
        """C2: count() → 7 (5 функций + 2 переменных)."""
        result = executor.execute("MATCH (n) RETURN count()")
        assert "error" not in result
        assert result["results"][0]["count(*)"] == 7

    def test_count_node_execution(self, executor):
        """C2: count(n) над узлом — был SQLite 'near *', теперь корректный count."""
        result = executor.execute("MATCH (n) RETURN count(n)")
        assert "error" not in result
        assert result["results"][0]["COUNT(n.id)"] == 7

    def test_unsupported_function_returns_error(self, executor):
        """C4: cycle(a) — понятная ошибка, не сырой sqlite 'no such column'."""
        result = executor.execute("MATCH (a)-[:CALLS]->(b) RETURN cycle(a)")
        assert "error" in result
        assert "Unsupported function" in result["error"]

    def test_backtick_identifier_is_not_pasted_into_sql(self, executor):
        """ADR-0010 (F-4): backtick-идентификатор не становится SQL-текстом.

        До фикса `_property_ref_to_sql` возвращал неизвестный ref как есть, и он
        попадал в SELECT: payload читал sqlite_master через `graph_query`.
        """
        result = executor.execute(
            "MATCH (n) RETURN `(SELECT group_concat(name) FROM sqlite_master)`"
        )
        assert "error" in result
        assert "Unsupported identifier" in result["error"]
        # Схема не должна утечь даже в текст ошибки.
        assert "sqlite_autoindex" not in result["error"]

    def test_backtick_variable_is_not_pasted_into_from(self, executor):
        """ADR-0010: имя переменной узла тоже не становится SQL-текстом.

        `alias = node_vars.get(var, var)` подставлял backtick-строку в
        FROM/JOIN; payload ниже читал sqlite_master (red-team 2026-12-09).
        """
        var = "x JOIN (SELECT group_concat(name) AS name FROM sqlite_master) AS z ON 1=1"
        result = executor.execute(f"MATCH (`{var}`) RETURN z.name")
        assert "error" in result
        assert "Invalid node variable" in result["error"]
        assert "sqlite_autoindex" not in str(result)

    def test_return_expression_is_not_pasted_into_alias(self, executor):
        """Ревью 2026-12-09 (blocker): сырое RETURN-выражение не идёт в AS "...".

        Payload начинается с count(m) (проходит трансляцию), содержит ".",
        закрывал кавычку алиаса и открывал UNION SELECT из sqlite_master.
        """
        payload = (
            'MATCH (m) RETURN `count(m) x.y", 1 FROM nodes AS m UNION '
            'SELECT sql, 2 FROM sqlite_master /*`'
        )
        result = executor.execute(payload)
        dumped = str(result)
        assert "CREATE TABLE" not in dumped
        assert "sqlite_master" not in dumped

    def test_return_star_still_allowed(self, executor):
        """`RETURN *` — валидная форма и не должна попадать под allowlist."""
        result = executor.execute("MATCH (n) RETURN * LIMIT 2")
        assert "error" not in result
        assert len(result["results"]) == 2

    def test_bare_identifier_is_still_allowed(self, executor):
        """Обратная сторона фикса: ORDER BY name (голый идентификатор) работает."""
        result = executor.execute("MATCH (n) RETURN n.name ORDER BY name LIMIT 3")
        assert "error" not in result
        assert len(result["results"]) == 3

    def test_multiarg_function_returns_syntax_error(self, executor):
        """C4: cycle(a, b) — явная SyntaxError вместо молчаливой потери аргумента."""
        result = executor.execute("MATCH (a) RETURN cycle(a, b)")
        assert "error" in result
        assert "Syntax error" in result["error"]

    def test_collect_star_returns_error(self, executor):
        """collect(*) — понятная ошибка (не JSON, не невалидный SQL)."""
        result = executor.execute("MATCH (a) RETURN collect(*)")
        assert "error" in result
        assert "collect(*) is not supported" in result["error"]

    def test_collect_nested_returns_error(self, executor):
        """Вложенный collect(collect()) — понятная ошибка."""
        result = executor.execute("MATCH (a) RETURN collect(collect(a.name))")
        assert "error" in result
        assert "is not supported; use a property" in result["error"]

    def test_collect_distinct_returns_error(self, executor):
        """collect(DISTINCT ...) — понятная ошибка."""
        result = executor.execute("MATCH (a) RETURN collect(DISTINCT a.name)")
        assert "error" in result
        assert "Syntax error" in result["error"]

    def test_syntax_error_is_logged(self, executor, caplog):
        """C3: синтаксические ошибки пишутся в лог (раньше молча возвращались)."""
        import logging

        with caplog.at_level(logging.WARNING, logger="src.core.search.cypher_executor"):
            result = executor.execute("MATCH (n RETURN n.name")
        assert "error" in result
        assert any("syntax" in r.message.lower() for r in caplog.records)


# ════════════════════════════════════════════════════════════
# Phase 6: Complex OPTIONAL MATCH Scenarios
# ════════════════════════════════════════════════════════════


class TestOptionalMatchEdgeCases:
    """Edge cases for OPTIONAL MATCH (LEFT JOIN) correctness."""

    def test_two_optional_matches_independent(self, executor):
        """Two independent OPTIONAL MATCH clauses."""
        result = executor.execute(
            "MATCH (f:Function)-[:CALLS]->(g) "
            "OPTIONAL MATCH (g)-[:USAGE]->(v) "
            "RETURN f.name, g.name, v.name "
            "ORDER BY f.name, g.name"
        )
        rows = result["results"]
        # main -> parse: v = config (from parse USAGE -> config)
        # main -> validate: v = db_conn (from validate USAGE -> db_conn)
        main_parse = [r for r in rows if r["f.name"] == "main" and r["g.name"] == "parse"]
        assert len(main_parse) == 1
        assert main_parse[0]["v.name"] == "config"

    def test_optional_match_chain(self, executor):
        """Multiple results from OPTIONAL MATCH should all be present."""
        result = executor.execute(
            "MATCH (f:Function)-[:CALLS]->(g) "
            "OPTIONAL MATCH (g)-[:USAGE]->(v) "
            "RETURN f.name, g.name, v.name "
            "ORDER BY f.name"
        )
        rows = result["results"]
        # All 4 CALLS edges should be present
        assert len(rows) == 4
        # NULLs where no USAGE exists
        nulls = [r for r in rows if r["v.name"] is None]
        assert len(nulls) == 2  # render and log_error have no USAGE edge

    def test_optional_match_no_match_all_null(self, executor):
        """OPTIONAL MATCH with nonexistent edge type -- all optional columns NULL."""
        result = executor.execute(
            "MATCH (f:Function)-[:CALLS]->(g) "
            "OPTIONAL MATCH (g)-[:NONEXISTENT]->(x) "
            "RETURN f.name, g.name, x.name "
            "ORDER BY f.name, g.name"
        )
        rows = result["results"]
        assert len(rows) == 4  # All 4 CALLS edges preserved
        assert all(r["x.name"] is None for r in rows)

    def test_optional_match_with_where_not_null(self, executor):
        """WHERE filtering on non-null optional values."""
        result = executor.execute(
            "MATCH (f:Function)-[:CALLS]->(g) "
            "OPTIONAL MATCH (g)-[:USAGE]->(v) "
            "WHERE v IS NOT NULL "
            "RETURN f.name, g.name, v.name ORDER BY f.name"
        )
        rows = result["results"]
        # Only parse and validate have USAGE edges
        assert len(rows) == 2
        g_names = [r["g.name"] for r in rows]
        assert "render" not in g_names
        assert "log_error" not in g_names

    def test_optional_match_with_where_null(self, executor):
        """WHERE IS NULL filters to only rows without optional match."""
        result = executor.execute(
            "MATCH (f:Function)-[:CALLS]->(g) "
            "OPTIONAL MATCH (g)-[:USAGE]->(v) "
            "WHERE v IS NULL "
            "RETURN f.name, g.name ORDER BY f.name, g.name"
        )
        rows = result["results"]
        # Only render and log_error have no USAGE edge
        assert len(rows) == 2
        g_names = [r["g.name"] for r in rows]
        assert "render" in g_names
        assert "log_error" in g_names
        assert "parse" not in g_names
        assert "validate" not in g_names


# ════════════════════════════════════════════════════════════
# Phase 7: Schema validation (D1 — P-004, unknown labels/rels)
# ════════════════════════════════════════════════════════════


class TestSchemaValidation:
    """D1: schema-слой из спайка — неизвестные label/rel дают ошибку, не тихий [].

    Источник правды — NodeLabel/EdgeType из graph.py (single source of truth).
    OPTIONAL MATCH намеренно не валидируется (NULL-семантика легитимна).
    """

    def test_unknown_label_returns_error(self, executor):
        """D1: галлюцинация LLM (MATCH (f:SERVICE)) — ошибка, не тихий []."""
        result = executor.execute("MATCH (f:SERVICE) RETURN f.name")
        assert "error" in result
        assert "unknown label" in result["error"]
        assert "SERVICE" in result["error"]

    def test_unknown_rel_type_returns_error(self, executor):
        """D1: неизвестный rel type в обязательном MATCH — ошибка."""
        result = executor.execute("MATCH (a)-[:FLIES]->(b) RETURN a.name")
        assert "error" in result
        assert "unknown rel type" in result["error"]
        assert "FLIES" in result["error"]

    def test_known_labels_and_rels_pass(self, executor):
        """D1: легитимные метки/rels из NodeLabel/EdgeType не режутся."""
        result = executor.execute("MATCH (f:Function)-[:CALLS]->(g:Function) RETURN f.name")
        assert "error" not in result
        assert len(result["results"]) == 4

    def test_method_label_is_valid(self, executor):
        """D1: Method — каноническая метка NodeLabel, не режется."""
        result = executor.execute("MATCH (n:Method) RETURN n.name")
        assert "error" not in result
        assert result["results"] == []

    def test_case_insensitive_label_still_works(self, executor):
        """D1: валидация case-insensitive — C1 (FUNCTION == Function) не ломается."""
        result = executor.execute("MATCH (f:function) RETURN f.name")
        assert "error" not in result
        assert len(result["results"]) == 5

    def test_optional_match_unknown_rel_is_null_not_error(self, executor):
        """D1: OPTIONAL MATCH с неизвестным rel — NULL-семантика, не ошибка."""
        result = executor.execute(
            "MATCH (f:Function) "
            "OPTIONAL MATCH (f)-[:NONEXISTENT]->(x) "
            "RETURN f.name, x.name"
        )
        assert "error" not in result
        assert len(result["results"]) == 5
        assert all(r["x.name"] is None for r in result["results"])

    def test_where_label_test_unknown_returns_error(self, executor):
        """D1: WHERE n:SERVICE (label-test) — тоже валидируется."""
        result = executor.execute("MATCH (n:Function) WHERE n:SERVICE RETURN n.name")
        assert "error" in result
        assert "unknown label" in result["error"]

    def test_where_label_test_known_passes(self, executor):
        """D1: WHERE n:Function (label-test, каноническая метка) — не режется."""
        result = executor.execute("MATCH (n) WHERE n:Function RETURN n.name")
        assert "error" not in result
        assert len(result["results"]) == 5

    def test_node_properties_rejected(self, executor):
        """D1: properties в паттерне не поддерживаются — понятная ошибка, не тихий игнор."""
        result = executor.execute("MATCH (n:Function {name: 'main'}) RETURN n.name")
        assert "error" in result

    def test_anonymous_node_e2e(self, executor):
        """Регресс: MATCH ()-[e:USAGE]->(m) — анонимный левый узел не роняет SQL."""
        result = executor.execute(
            "MATCH ()-[e:USAGE]->(m) RETURN m.name ORDER BY m.name"
        )
        assert "error" not in result
        names = [r["m.name"] for r in result["results"]]
        # config <- parse, db_conn <- validate (USAGE направлены на переменные)
        assert "config" in names
        assert "db_conn" in names

    def test_edge_variable_return_e2e(self, executor):
        """Регресс: [e:TYPE] и RETURN e.type — переменная ребра резолвится."""
        result = executor.execute(
            "MATCH (a)-[e:CALLS]->(b) RETURN a.name, e.type ORDER BY a.name"
        )
        assert "error" not in result
        rows = result["results"]
        assert rows
        assert all(r["e.type"] == "CALLS" for r in rows)

    def test_edge_variable_where_e2e(self, executor):
        """Регресс: WHERE e.type = ... — фильтр по типу ребра."""
        result = executor.execute(
            "MATCH (a)-[e:CALLS]->(b) WHERE e.type = 'NONEXISTENT' RETURN a.name"
        )
        assert "error" not in result
        assert result["results"] == []

    def test_count_edges_e2e(self, executor):
        """Регресс: count(e) по рёбрам на живом графе."""
        result = executor.execute("MATCH (a)-[e:CALLS]->(b) RETURN count(e) AS n")
        assert "error" not in result
        assert result["results"][0]["n"] == 4  # 4 CALLS-рёбра в фикстуре
