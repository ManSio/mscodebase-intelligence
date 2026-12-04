"""
Graph Adapters — обратная совместимость между PropertyGraph и существующими
интерфейсами SymbolIndex / GraphRAGQueryEngine / RelationExtractor.

Позволяет внедрить PropertyGraph без единого изменения в существующих
потребителях (MCP-инструменты, intelligence_layer, search_tools).

Стратегия адаптации:
    SymbolIndexAdapter — оборачивает PropertyGraph в интерфейс SymbolIndex
    (add_definitions, add_references, get_call_chain, impact_analysis...)

Фаза 1: PropertyGraph + адаптеры (текущий код работает без изменений)
Фаза 2: Прямое внедрение PropertyGraph в инструменты (удаление адаптеров)
"""

from __future__ import annotations

import logging
import re
import threading
from collections import defaultdict
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

from src.core.graph import (
    EdgeType,
    Node,
    NodeLabel,
    PropertyGraph,
)
from src.core.indexing.symbol_index import SymbolRef
from src.core.search.graph_adapter_pure import PureGraphMixin

logger = logging.getLogger(__name__)


# ════════════════════════════════════════════════════════════
# SymbolIndexAdapter — PropertyGraph → SymbolIndex
# ════════════════════════════════════════════════════════════

class SymbolIndexAdapter(PureGraphMixin):
    """
    Адаптер PropertyGraph → интерфейс SymbolIndex.

    Хранит PropertyGraph + дублирует некоторые in-memory структуры
    SymbolIndex для полной обратной совместимости.

    Два режима:
    - HYBRID: PropertyGraph + in-memory Dict (для плавной миграции)
    - PURE: только PropertyGraph (после полной миграции потребителей)
    """

    MODE_HYBRID = "hybrid"
    MODE_PURE = "pure"

    def __init__(self, graph: PropertyGraph, mode: str = MODE_HYBRID,
                 project_root: str | Path = ""):
        self._graph = graph
        self._mode = mode
        # Resolve once: a relative root must not depend on the caller's CWD
        # at diff time (red-team 2026-12-04).
        self._project_root = (
            str(Path(project_root).resolve()) if project_root else ""
        )
        self._lock = threading.RLock()

        # In-memory структуры для HYBRID режима (совместимость)
        self._definitions: Dict[str, List[SymbolRef]] = {}
        self._references: Dict[str, List[SymbolRef]] = {}
        self._file_to_symbols: Dict[str, Set[str]] = {}
        self._file_to_defs: Dict[str, Set[str]] = {}
        self._file_to_calls: Dict[str, Set[str]] = {}
        self._id_pattern = re.compile(r"[a-zA-Z_][a-zA-Z0-9_]*")

    @property
    def graph(self) -> PropertyGraph:
        return self._graph

    # ── Импорт из парсера ─────────────────────────────────

    def add_definitions(self, file_path: str, symbols: List[Dict]) -> None:
        """Добавляет определения символов из распаршенного файла.

        Два контура:
        - PropertyGraph: Node(Function|Class|Method) + DEFINES/IMPLEMENTS edges
        - In-memory: SymbolIndex._definitions (HYBRID режим)
        """
        file_path = Path(file_path).resolve().as_posix()

        with self._lock:
            # 1. PropertyGraph контур (PureGraphMixin)
            self._pure_add_definitions(file_path, symbols)

            # 2. In-memory контур (HYBRID)
            if self._mode == self.MODE_HYBRID:
                self._hybrid_add_definitions(file_path, symbols)

    def _hybrid_add_definitions(self, file_path: str, symbols: List[Dict]):
        """HYBRID: дублирует в in-memory структуры."""
        if file_path not in self._file_to_symbols:
            self._file_to_symbols[file_path] = set()
        if file_path not in self._file_to_defs:
            self._file_to_defs[file_path] = set()

        defined_names = set()
        for sym in symbols:
            name = sym["name"]
            defined_names.add(name)
            ref = SymbolRef(
                symbol=name,
                file_path=file_path,
                line=sym["line"],
                kind=sym.get("kind", "function"),
                is_definition=True,
            )
            if name not in self._definitions:
                self._definitions[name] = []
            existing = {r.line for r in self._definitions[name] if r.file_path == file_path}
            if sym["line"] not in existing:
                self._definitions[name].append(ref)
            self._file_to_symbols[file_path].add(name)

        self._file_to_defs[file_path] = defined_names

    def add_references(self, file_path: str, calls: List[Dict]) -> None:
        """Добавляет связи вызовов.

        PropertyGraph: CALLS/ASYNC_CALLS edges между Function/Method nodes.
        """
        file_path = Path(file_path).resolve().as_posix()

        with self._lock:
            # 1. PropertyGraph контур (PureGraphMixin)
            self._pure_add_references(file_path, calls)

            # 2. HYBRID: дублируем в in-memory
            if self._mode == self.MODE_HYBRID:
                self._hybrid_add_references(file_path, calls)

    def add_assignments(self, file_path: str, assignments: List[Dict]) -> None:
        """Добавляет ASSIGNED_FROM связи между переменными.

        Создаёт Variable-узлы для source и target, если их ещё нет,
        и проводит ASSIGNED_FROM ребро от source → target.

        Поток: Variable(source) --[ASSIGNED_FROM]--> Variable(target)
        """
        file_path = Path(file_path).resolve().as_posix()
        project_name = self._get_project_name(file_path)

        if not assignments:
            return

        with self._lock:
            for a in assignments:
                target = a.get("target", "")
                source = a.get("source", "")
                line = a.get("line", 0)
                function = a.get("function", "")
                condition_path = a.get("condition_path")
                scope_id = a.get("scope_id")

                if not target or not source or target == source:
                    continue

                # Qualified names для source и target переменных
                source_qname = f"{project_name}.{file_path}.{source}"
                target_qname = f"{project_name}.{file_path}.{target}"

                # Убеждаемся, что оба узла существуют (создаём если нет)
                for qname, name in [(source_qname, source), (target_qname, target)]:
                    existing = self._graph.get_node(qname)
                    if not existing:
                        props_node = {
                            "line": line,
                            "function": function,
                        }
                        if scope_id:
                            props_node["function_scope"] = scope_id
                        self._graph.add_node(
                            name=name,
                            label=NodeLabel.VARIABLE,
                            qualified_name=qname,
                            file_path=file_path,
                            properties=props_node,
                        )

                # ASSIGNED_FROM ребро: source → target
                props = {
                    "line": line,
                    "function": function,
                    "file": file_path,
                    "confidence": "EXTRACTED",
                    "evidence": f"{file_path}:{line}",
                }
                if condition_path:
                    props["condition_path"] = condition_path
                if scope_id:
                    props["scope_id"] = scope_id

                self._graph.add_edge(
                    source_qname=source_qname,
                    target_qname=target_qname,
                    type=EdgeType.ASSIGNED_FROM,
                    weight=1.0,
                    properties=props,
                )

    def add_imports(self, file_path: str, imports: List[Dict]) -> None:
        """Добавляет IMPORTS рёбра между файлами и модулями.

        PropertyGraph: File --[IMPORTS]--> Module (target).
        """
        file_path = Path(file_path).resolve().as_posix()

        if not imports:
            return

        with self._lock:
            self._pure_add_imports(file_path, imports)

    def add_decorators(self, file_path: str, decorators: List[Dict]) -> None:
        """Добавляет DECORATES рёбра (декоратор → декорируемый символ).

        PropertyGraph: (TYPE:decorator) --[DECORATES]--> (Function|Class|Method).
        Только PropertyGraph-контур (in-memory HYBRID-структуры не хранят
        декораторы).
        """
        file_path = Path(file_path).resolve().as_posix()

        if not decorators:
            return

        with self._lock:
            self._pure_add_decorators(file_path, decorators)

    def add_overrides(self, file_path: str, overrides: List[Dict]) -> None:
        """Добавляет OVERRIDES рёбра (Child.m → Base.m, same-file).

        PropertyGraph: (Method:Child.m) --[OVERRIDES]--> (Method:Base.m).
        Только PropertyGraph-контур (in-memory HYBRID-структуры не хранят
        переопределения).
        """
        file_path = Path(file_path).resolve().as_posix()

        if not overrides:
            return

        with self._lock:
            self._pure_add_overrides(file_path, overrides)

    def _hybrid_add_references(self, file_path: str, calls: List[Dict]):
        """HYBRID: дублирует в in-memory структуры SymbolIndex."""
        if file_path not in self._file_to_symbols:
            self._file_to_symbols[file_path] = set()
        if file_path not in self._file_to_calls:
            self._file_to_calls[file_path] = set()

        for call in calls:
            caller = call.get("caller", "")
            callee = call.get("callee", "")
            line = call.get("line", 0)
            if not caller or not callee or caller == callee:
                continue

            if callee not in self._references:
                self._references[callee] = []
            existing = {(r.file_path, r.line) for r in self._references[callee] if r.symbol == caller}
            if (file_path, line) not in existing:
                self._references[callee].append(
                    SymbolRef(symbol=caller, file_path=file_path, line=line, kind="call", is_definition=False)
                )

            self._file_to_calls[file_path].add(callee)
            self._file_to_symbols[file_path].add(caller)
            self._file_to_symbols[file_path].add(callee)

    def remove_file(self, file_path: str) -> None:
        """Удаляет все данные о файле."""
        file_path = Path(file_path).resolve().as_posix()

        with self._lock:
            # 1. PropertyGraph: удаляем файл и все связанные узлы/рёбра (PureGraphMixin)
            self._pure_remove_file(file_path)

            # 2. HYBRID: чистим in-memory
            if self._mode == self.MODE_HYBRID:
                self._hybrid_remove_file(file_path)

    def _hybrid_remove_file(self, file_path: str):
        """HYBRID: чистит in-memory."""
        symbols = self._file_to_symbols.pop(file_path, set())
        self._file_to_defs.pop(file_path, None)
        self._file_to_calls.pop(file_path, None)
        for sym in symbols:
            if sym in self._definitions:
                self._definitions[sym] = [r for r in self._definitions[sym] if r.file_path != file_path]
                if not self._definitions[sym]:
                    del self._definitions[sym]
            if sym in self._references:
                self._references[sym] = [r for r in self._references[sym] if r.file_path != file_path]
                if not self._references[sym]:
                    del self._references[sym]

    # ── Поиск ─────────────────────────────────────────────

    def find_variables(
        self,
        name: str,
        scope_id: Optional[str] = None,
        limit: int = 20,
    ) -> List[Dict]:
        """Находит Variable-узлы по имени, опционально фильтруя по scope_id.

        Без scope_id: возвращает все переменные с таким именем + их scope_id.
        С scope_id: возвращает только конкретную переменную.

        Returns:
            Список словарей: name, file_path, line, function, function_scope (scope_id)
        """
        if scope_id:
            nodes = self._graph.find_nodes_by_property(
                label=NodeLabel.VARIABLE,
                property_key="function_scope",
                property_value=scope_id,
                name_pattern=name,
                limit=limit,
            )
        else:
            nodes = self._graph.find_nodes(
                label=NodeLabel.VARIABLE,
                name_pattern=name,
                limit=limit,
            )

        results = []
        for n in nodes:
            entry = {
                "name": n.name,
                "file_path": n.file_path,
                "line": n.properties.get("line", 0),
                "function": n.properties.get("function", ""),
                "function_scope": n.properties.get("function_scope", ""),
                "qualified_name": n.qualified_name,
            }
            results.append(entry)
        return results

    def get_variable_flow(
        self,
        variable_name: str,
        scope_id: Optional[str] = None,
        file_path: Optional[str] = None,
        max_depth: int = 3,
    ) -> Dict:
        """Возвращает полный Data Flow для переменной.

        Ищет Variable-узел по имени + scope_id (если указан),
        затем собирает цепочку ASSIGNED_FROM (откуда пришло значение)
        и ASSIGNED_TO (куда пошло дальше).

        Returns:
            Dict с variable (инфо об узле), incoming (откуда),
            outgoing (куда), chain (полная цепочка присваиваний)
        """
        results = self.find_variables(variable_name, scope_id=scope_id, limit=5)
        if not results:
            return {"variable": None, "incoming": [], "outgoing": [], "chain": []}

        # Если scope_id не указан, но нашли только один — используем его
        var_info = results[0]
        var_qname = var_info["qualified_name"]

        # Собираем ASSIGNED_FROM цепочку через обход графа
        chain = []
        incoming = []
        outgoing = []

        # Outgoing: от этой переменной к другим (это источник для других)
        neighbors = self._graph.get_neighbors(
            var_qname,
            edge_type=EdgeType.ASSIGNED_FROM,
            direction="outgoing",
            max_depth=max_depth,
        )
        for neighbor_node, edge, depth in neighbors:
            entry = {
                "depth": depth,
                "target_name": neighbor_node.name,
                "target_file": neighbor_node.file_path,
                "line": edge.properties.get("line", 0),
                "condition_path": edge.properties.get("condition_path", []),
                "scope_id": edge.properties.get("scope_id", ""),
            }
            outgoing.append(entry)
            chain.append({
                "from": var_info["name"],
                "to": neighbor_node.name,
                "via": "ASSIGNED_FROM",
                "condition_path": edge.properties.get("condition_path", []),
                "line": edge.properties.get("line", 0),
            })

        # Incoming: от других переменных к этой (откуда берётся значение)
        neighbors = self._graph.get_neighbors(
            var_qname,
            edge_type=EdgeType.ASSIGNED_FROM,
            direction="incoming",
            max_depth=max_depth,
        )
        for neighbor_node, edge, depth in neighbors:
            entry = {
                "depth": depth,
                "source_name": neighbor_node.name,
                "source_file": neighbor_node.file_path,
                "line": edge.properties.get("line", 0),
                "condition_path": edge.properties.get("condition_path", []),
                "scope_id": edge.properties.get("scope_id", ""),
            }
            incoming.append(entry)
            chain.append({
                "from": neighbor_node.name,
                "to": var_info["name"],
                "via": "ASSIGNED_FROM",
                "condition_path": edge.properties.get("condition_path", []),
                "line": edge.properties.get("line", 0),
            })

        return {
            "variable": var_info,
            "incoming": incoming,
            "outgoing": outgoing,
            "chain": chain,
        }



    def _hybrid_call_chain(self, symbol: str, direction: str, max_depth: int) -> Dict:
        """HYBRID call chain из in-memory."""
        visited: Set[str] = set()
        result = {"symbol": symbol, "callers_chain": [], "callees_chain": [], "total_connected": 0}

        if direction in ("up", "both"):
            current_level = {symbol}
            for d in range(max_depth):
                next_level = set()
                for sym in current_level:
                    if sym in visited:
                        continue
                    visited.add(sym)
                    refs = self._references.get(sym, [])
                    for r in refs:
                        if self._is_one_off_script(r.file_path, self._project_root):
                            continue
                        if not r.is_definition and r.symbol != symbol:
                            result["callers_chain"].append(
                                {"symbol": r.symbol, "file": r.file_path, "line": r.line, "depth": d + 1}
                            )
                            next_level.add(r.symbol)
                current_level = next_level
                if not current_level:
                    break

        visited_callees: Set[str] = set()
        if direction in ("down", "both"):
            current_level = {symbol}
            for d in range(max_depth):
                next_level = set()
                for sym in current_level:
                    if sym in visited_callees:
                        continue
                    visited_callees.add(sym)
                    for callee_sym, callee_refs in self._references.items():
                        if callee_sym in visited_callees:
                            continue
                        defs = self._definitions.get(callee_sym) or []
                        if defs and all(
                            self._is_one_off_script(d.file_path, self._project_root)
                            for d in defs
                        ):
                            continue
                        for ref in callee_refs:
                            if ref.symbol == sym and not ref.is_definition:
                                if self._is_one_off_script(
                                    ref.file_path, self._project_root
                                ):
                                    continue
                                result["callees_chain"].append(
                                    {"symbol": callee_sym, "file": ref.file_path,
                                     "line": ref.line, "depth": d + 1}
                                )
                                next_level.add(callee_sym)
                current_level = next_level
                if not current_level:
                    break

        result["total_connected"] = len(result["callers_chain"]) + len(result["callees_chain"])
        return result

    # ── Search ────────────────────────────────────────────

    def search_symbols(self, query: str, top_k: int = 10) -> List[SymbolRef]:
        """Поиск символов по имени (частичное совпадение).

        PropertyGraph: find_nodes с name_pattern LIKE.
        """
        # PropertyGraph search
        pattern = f"%{query}%"
        nodes = self._graph.find_nodes(
            name_pattern=pattern,
            limit=top_k,
        )
        if nodes:
            result = []
            for n in nodes:
                result.append(SymbolRef(
                    symbol=n.name, file_path=n.file_path,
                    line=n.properties.get("line", 0),
                    kind=n.properties.get("kind", n.label.lower()),
                    is_definition=True,
                ))
            return result

        # HYBRID fallback
        query_lower = query.lower()
        scored: List[Tuple[int, str]] = []

        with self._lock:
            for name in self._definitions:
                if query_lower in name.lower():
                    refs = self._references.get(name, [])
                    unique_users = len(set(r.file_path for r in refs))
                    scored.append((unique_users, name))
            for name in self._references:
                if query_lower in name.lower() and name not in self._definitions:
                    refs = self._references.get(name, [])
                    unique_users = len(set(r.file_path for r in refs))
                    scored.append((unique_users // 2, name))

        scored.sort(key=lambda x: -x[0])
        results: List[SymbolRef] = []
        for _, name in scored[:top_k]:
            with self._lock:
                defs = self._definitions.get(name, [])
                refs = self._references.get(name, [])
            results.extend(defs)
            results.extend(refs)
        return results

    def get_tests_for_symbol(
        self, symbol: str, file_path: str, limit: int = 6
    ) -> List[SymbolRef]:
        """Возвращает покрывающие функцию тесты (incoming TESTS-рёбра).

        E17 (TESTS-сигнал): ищет Function/Class-узел по (file_path, symbol)
        и возвращает test-узлы, приходящие в него по EdgeType.TESTS.

        Args:
            symbol: имя символа (без qualified-префикса).
            file_path: файл символа (POSIX-путь, как в графе).
            limit: максимум возвращаемых тестов (защита от hub-функций
                   с сотнями тестов, напр. safe_mkdir → 234).

        Returns:
            List[SymbolRef] с kind="test", is_definition=True.
        """
        try:
            # Normalize file_path: graph stores absolute POSIX paths
            normalized_path = Path(file_path).as_posix()
            if not Path(file_path).is_absolute():
                # Convert relative to absolute, against this adapter's
                # project root when it has one.
                if self._project_root:
                    project_root = Path(self._project_root)
                else:
                    from src.core.project_resolution import resolve_project_root
                    project_root = resolve_project_root()
                normalized_path = (project_root / file_path).as_posix()

            candidates = self._graph.find_nodes(
                label=NodeLabel.FUNCTION,
                name_pattern=f"%{symbol}%",
                file_path=normalized_path,
                limit=5,
            )
            if not candidates:
                return []
            refs: List[SymbolRef] = []
            for node in candidates[:2]:  # не больше 2 одноимённых узлов
                neighbors = self._graph.get_neighbors(
                    node.qualified_name,
                    edge_type=EdgeType.TESTS,
                    direction="incoming",
                    max_nodes=limit * 2,
                )
                for neighbor, _edge, _depth in neighbors:
                    if len(refs) >= limit:
                        break
                    if neighbor.label != NodeLabel.TEST:
                        continue
                    refs.append(SymbolRef(
                        symbol=neighbor.name,
                        file_path=neighbor.file_path,
                        line=neighbor.properties.get("line", 0),
                        kind="test",
                        is_definition=True,
                    ))
                if len(refs) >= limit:
                    break
            return refs
        except Exception as e:  # noqa: BLE001
            # Graceful degradation: сбой графа не должен ломать graph-stage;
            # TESTS-сигнал опционален по своей природе (флаг off по умолчанию).
            logger.debug(f"get_tests_for_symbol error: {e}")
            return []

    # ── Call Graph ────────────────────────────────────────

    def build_call_graph(self, symbol: str, depth: int = 2) -> Dict:
        """Строит граф вызовов (BFS).

        D1-D3 (2026-08-08): узел выбирается ранжированием (_pick_best_node),
        BFS стартует со всех одноимённых узлов (real + extern-placeholder).
        """
        nodes = self._find_nodes_flexible(symbol, limit=20)
        node = self._pick_best_node(nodes, symbol)
        if node is not None:
            starts = self._candidate_starts(nodes, node)
            # Для qualified-запроса ("no.such.symbol") _find_nodes_flexible
            # добавляет узлы по ГОЛОМУ хвосту ("symbol") — это нужно для
            # поиска вызовов, но определением такого символа не является.
            # Аудит engraphis 2026-11-18: dotted-мусор давал «5 definitions».
            def_nodes = [
                n for n in nodes
                if n.name.casefold() == symbol.casefold()
                or n.name.casefold().endswith("." + symbol.casefold())
            ]
            if not def_nodes:
                # Узлы нашлись только по голому хвосту: для qualified-запроса
                # это не определение (аудит engraphis 2026-11-18:
                # «no.such.symbol» отвечал пятью определениями).
                with self._lock:
                    return self._hybrid_build_call_graph(symbol, depth)
            return self._graph_build_call_graph(
                node, depth, starts, definition_nodes=def_nodes
            )

        with self._lock:
            return self._hybrid_build_call_graph(symbol, depth)

    def _graph_build_call_graph(self, node: Node, depth: int,
                                extra_starts=None,
                                definition_nodes=None) -> Dict:
        """Call graph из PropertyGraph.

        extra_starts: qname'ы одноимённых узлов (real + extern-placeholder) —
        CALLS-рёбра при индексации распределяются между ними в зависимости от
        порядка файлов; BFS по всем сохраняет callers/callees (D1-D3).

        definition_nodes: ВСЕ найденные одноимённые узлы. Раньше в `definition`
        попадал только _pick_best_node, и `get_symbol_info("intent_recall")`
        отвечал «1 defs» при трёх определениях в коде (аудит engraphis
        2026-11-18). Список нужен целиком: инструмент обязан сказать, что
        определение не одно.
        """
        defs: list[dict] = []
        seen_defs: set[tuple] = set()
        # Выбранный узел первым: остальной код и тесты полагаются на defs[0]
        # как на основное определение (D1-D3).
        ordered = [node] + [n for n in (definition_nodes or []) if n is not node]
        for n in ordered:
            props = n.properties or {}
            if props.get("placeholder") or not n.file_path:
                continue
            key = (n.file_path, props.get("line", 0),
                   props.get("kind", n.label.lower()))
            if key in seen_defs:
                continue
            seen_defs.add(key)
            defs.append({"file": key[0], "line": key[1], "kind": key[2]})
        if not defs and node.file_path:
            defs = [{"file": node.file_path,
                     "line": node.properties.get("line", 0),
                     "kind": node.properties.get("kind", node.label.lower())}]

        result = {
            "symbol": node.name,
            "definition": defs,
            # Скрытые скрипты считаются отдельно: «3 callers» скрывал
            # четвёртый вызов из scripts/ (аудит 2026-11-18).
            "callers_hidden_scripts": 0,
            "callers": [],
            "callees": [],
            "call_chain": [],
            # BS-12: пустые file_path (extern-узлы) не попадают в impact_files
            "impact_files": {node.file_path} if node.file_path else set(),
            "depth_reached": 0,
        }

        starts = [node.qualified_name]
        if extra_starts:
            starts = list(dict.fromkeys([node.qualified_name] + list(extra_starts)))

        visited_callers: Set[str] = set(starts)
        hidden_scripts: Set[str] = set()
        current_level: Set[str] = set(starts)
        for level in range(depth):
            next_level: Set[str] = set()
            for qname in current_level:
                for neighbor, edge, _depth in self._graph.get_neighbors(
                    qname, edge_type=EdgeType.CALLS, direction="incoming"
                ):
                    if neighbor.qualified_name in visited_callers:
                        continue
                    # Одноразовые скрипты (experiments//scripts/) — не прод-callers.
                    # Их больше не выкидываем молча: считаем и сообщаем, иначе
                    # «3 callers» скрывал четвёртый (аудит engraphis 2026-11-18).
                    if self._is_one_off_script(neighbor.file_path, self._project_root):
                        if level == 0:
                            hidden_scripts.add(neighbor.qualified_name)
                        continue
                    visited_callers.add(neighbor.qualified_name)
                    result["callers"].append({
                        "symbol": neighbor.name, "file": neighbor.file_path,
                        "line": edge.properties.get("line", 0),
                        "kind": neighbor.properties.get("kind", neighbor.label.lower()),
                        "depth": level + 1,
                        "confidence": self._call_confidence(neighbor),
                    })
                    if neighbor.file_path:  # BS-12: не добавляем пустые пути
                        result["impact_files"].add(neighbor.file_path)
                    next_level.add(neighbor.qualified_name)
            current_level = next_level
            if not current_level:
                break
            result["depth_reached"] = level + 1
        result["callers_hidden_scripts"] = len(hidden_scripts)

        # Аналогично для callees
        visited_callees: Set[str] = set(starts)
        current_level = set(starts)
        for level in range(depth):
            next_level = set()
            for qname in current_level:
                for neighbor, edge, _depth in self._graph.get_neighbors(
                    qname, edge_type=EdgeType.CALLS, direction="outgoing"
                ):
                    if neighbor.qualified_name in visited_callees:
                        continue
                    # P2-2: archive/one-off code is not a callee either; without
                    # this an outgoing edge `live -> docs/research/x.py` put the
                    # archive back into affected_files.
                    if self._is_one_off_script(neighbor.file_path, self._project_root):
                        continue
                    visited_callees.add(neighbor.qualified_name)
                    result["callees"].append({
                        "symbol": neighbor.name, "file": neighbor.file_path,
                        "line": edge.properties.get("line", 0),
                        "kind": neighbor.properties.get("kind", neighbor.label.lower()),
                        "depth": level + 1,
                        "confidence": self._call_confidence(neighbor),
                    })
                    if neighbor.file_path:  # BS-12: не добавляем пустые пути
                        result["impact_files"].add(neighbor.file_path)
                    next_level.add(neighbor.qualified_name)
            current_level = next_level
            if not current_level:
                break

        if result["callers"]:
            top_callers = sorted(result["callers"], key=lambda c: c.get("depth", 99))[:5]
            result["call_chain"] = [f"{c['symbol']} ({c['file']}:{c['line']})" for c in top_callers]

        result["impact_files"] = sorted(result["impact_files"])
        return result

    def _hybrid_build_call_graph(self, symbol: str, depth: int) -> Dict:
        """HYBRID call graph из in-memory."""
        result = {
            "symbol": symbol,
            "definition": [],
            "callers": [],
            "callees": [],
            "call_chain": [],
            "impact_files": set(),
            "depth_reached": 0,
        }
        if depth < 1:
            depth = 1
        if depth > 5:
            depth = 5

        visited_callers: Set[str] = set()
        visited_callees: Set[str] = set()

        defs = self._definitions.get(symbol, [])
        for d in defs:
            result["definition"].append({"file": d.file_path, "line": d.line, "kind": d.kind})
            if d.file_path:  # BS-12: не добавляем пустые пути
                result["impact_files"].add(d.file_path)

        current_level_callers = {symbol}
        for level in range(depth):
            next_level_callers = set()
            for sym in current_level_callers:
                if sym in visited_callers:
                    continue
                visited_callers.add(sym)
                refs = self._references.get(sym, [])
                for r in refs:
                    if r.is_definition:
                        continue
                    if self._is_one_off_script(r.file_path, self._project_root):
                        continue
                    caller_sym = r.symbol
                    if caller_sym == symbol:
                        continue
                    caller_entry = {"symbol": caller_sym, "file": r.file_path,
                                    "line": r.line, "kind": r.kind, "depth": level + 1}
                    if not any(c.get("symbol") == caller_sym and c.get("file") == r.file_path
                               for c in result["callers"]):
                        result["callers"].append(caller_entry)
                        if r.file_path:  # BS-12: не добавляем пустые пути
                            result["impact_files"].add(r.file_path)
                        next_level_callers.add(caller_sym)
            current_level_callers = next_level_callers
            if not current_level_callers:
                break
            result["depth_reached"] = level + 1

        current_level_callees = {symbol}
        for level in range(depth):
            next_level_callees = set()
            for sym in current_level_callees:
                if sym in visited_callees:
                    continue
                visited_callees.add(sym)
                for callee_sym, callee_refs in self._references.items():
                    if callee_sym == symbol:
                        continue
                    defs = self._definitions.get(callee_sym) or []
                    if defs and all(
                        self._is_one_off_script(d.file_path, self._project_root)
                        for d in defs
                    ):
                        continue
                    for ref in callee_refs:
                        if ref.symbol == sym and not ref.is_definition:
                            if self._is_one_off_script(ref.file_path, self._project_root):
                                continue
                            callee_entry = {"symbol": callee_sym, "file": ref.file_path,
                                            "line": ref.line, "kind": ref.kind, "depth": level + 1}
                            if not any(c.get("symbol") == callee_sym for c in result["callees"]):
                                result["callees"].append(callee_entry)
                                if ref.file_path:  # BS-12: не добавляем пустые пути
                                    result["impact_files"].add(ref.file_path)
                                next_level_callees.add(callee_sym)
            current_level_callees = next_level_callees
            if not current_level_callees:
                break

        if result["callers"]:
            top_callers = sorted(result["callers"], key=lambda c: c.get("depth", 99))[:5]
            result["call_chain"] = [f"{c['symbol']} ({c['file']}:{c['line']})" for c in top_callers]

        result["impact_files"] = sorted(result["impact_files"])
        return result

    # ── Impact Analysis ───────────────────────────────────

    @staticmethod
    def _call_confidence(neighbor: Node) -> float:
        """Доверие к разрешению вызова (Axon: 1.0 exact / 0.8 receiver / 0.5 fuzzy).

        - 1.0: реальный узел с определением (не placeholder)
        - 0.8: квалифицированный метод (Class.method — резолв по суффиксу)
        - 0.5: placeholder (не резолвлен при индексации, __extern__)
        """
        props = neighbor.properties or {}
        if props.get("placeholder"):
            return 0.5
        if "." in neighbor.name:
            return 0.8
        return 1.0

    def get_impact_analysis(self, symbol: str, depth: int = 3) -> Dict:
        """Анализ влияния изменения символа.

        Группирует callers по глубине (Axon pattern, audit.md п.3):
        depth_1_will_break / depth_2_may_break / depth_3_review.
        Каждая запись содержит confidence (1.0 exact / 0.8 receiver / 0.5 fuzzy).
        """
        call_graph = self.build_call_graph(symbol, depth=depth)

        callers = call_graph["callers"]
        direct_callers = sum(1 for c in callers if c.get("depth") == 1)
        transitive_callers = len(callers) - direct_callers
        direct_callees = sum(1 for c in call_graph["callees"] if c.get("depth") == 1)
        transitive_callees = len(call_graph["callees"]) - direct_callees

        # Depth grouping (Axon): will_break / may_break / review
        impact_grouped = {
            "depth_1_will_break": [c for c in callers if c.get("depth") == 1],
            "depth_2_may_break": [c for c in callers if c.get("depth") == 2],
            "depth_3_review": [c for c in callers if c.get("depth") >= 3],
        }
        top_callers = sorted(callers, key=lambda c: (c.get("depth", 99), -c.get("confidence", 0)))[:10]

        affected_files = call_graph.get("impact_files", [])
        # BS-12: страховка — пустые пути не рендерятся как «-»
        affected_files = [f for f in affected_files if f]
        affected_modules = set()
        for f in affected_files:
            # BS-12 (аудит Bot_snow): брался ПЕРВЫЙ сегмент Windows-пути —
            # «<project>/bot.py» → «D:». Теперь идём с конца:
            # ближайший к файлу каталог — самый специфичный модуль.
            parts = f.replace("\\", "/").split("/")
            for part in reversed(parts):
                if not part or part in (".", "..") or ":" in part:
                    continue  # служебные сегменты (drive letter, пустые)
                if "." not in part and part != "src":
                    affected_modules.add(part)
                    break

        risk_score = 0
        risk_score += min(direct_callers * 5, 30)
        risk_score += min(transitive_callers * 2, 20)
        risk_score += min(len(affected_files) * 3, 25)
        risk_score += min(len(affected_modules) * 5, 15)
        risk_score += min(direct_callees * 2, 10)
        risk_score = min(risk_score, 100)
        risk_level = "critical" if risk_score >= 70 else "high" if risk_score >= 50 else "medium" if risk_score >= 25 else "low"

        return {
            "symbol": symbol,
            "direct_callers": direct_callers,
            "transitive_callers": transitive_callers,
            "direct_callees": direct_callees,
            "transitive_callees": transitive_callees,
            "affected_files": affected_files,
            "affected_modules": sorted(affected_modules),
            "risk_level": risk_level,
            "risk_score": risk_score,
            "impact_grouped": impact_grouped,
            "top_callers": top_callers,
            "call_graph": call_graph,
        }

    def _normalize_file_path(self, raw_path: Any) -> str:
        """Absolute POSIX form; relative input is resolved against the project root.

        The index stores absolute paths, while callers pass table paths
        (relative). Resolving against CWD was wrong whenever the server CWD
        differed from the project, which made the whole diff silently empty.
        An adapter built without `project_root` keeps the CWD fallback; every
        DI-created adapter passes the root.
        """
        path = Path(raw_path)
        if not path.is_absolute() and self._project_root:
            path = Path(self._project_root) / path
        return path.resolve().as_posix()

    def get_architectural_diff(self, changed_files: List[str]) -> Dict:
        """Анализирует влияние изменений в файлах на архитектуру.

        Reads the PropertyGraph, not the in-memory HYBRID dictionaries: the
        live adapter runs in PURE mode, where `_file_to_defs`/`_references`
        stay empty and the previous version returned an empty diff for every
        caller (P2-2 review). Graph reads work in both modes because
        `add_definitions` always writes the graph.
        """
        symbol_labels = {
            NodeLabel.CLASS, NodeLabel.FUNCTION, NodeLabel.METHOD,
            NodeLabel.INTERFACE, NodeLabel.ENUM, NodeLabel.TYPE,
            NodeLabel.VARIABLE,
        }
        if isinstance(changed_files, (str, Path)):
            changed_files = [changed_files]
        accepted = [
            p for p in (changed_files or []) if isinstance(p, (str, Path))
        ]
        ignored = len(changed_files or []) - len(accepted)
        if ignored:
            logger.debug(f"diff: ignoring {ignored} non-path entr(ies)")
        with self._lock:
            added_symbols = []
            affected_callers = []
            all_impact_files = set()
            seen_symbols = set()
            seen_callers = set()

            for raw_path in accepted:
                file_path = self._normalize_file_path(raw_path)
                matched_path = file_path
                nodes = self._graph.find_nodes(file_path=file_path, limit=10000)
                if not nodes:
                    # Graph may hold the caller's exact form (e.g. relative).
                    alt = str(raw_path or "").replace("\\", "/")
                    if alt and alt != file_path:
                        nodes = self._graph.find_nodes(file_path=alt, limit=10000)
                        if nodes:
                            matched_path = alt
                for node in nodes:
                    if node.label not in symbol_labels:
                        continue
                    props = node.properties or {}
                    if props.get("placeholder"):
                        continue
                    # The file is part of the identity: two `__init__` methods
                    # at line 1 in different changed files are different rows.
                    key = (matched_path, node.name, props.get("line", 0),
                           props.get("kind", node.label.lower()))
                    if key not in seen_symbols:
                        seen_symbols.add(key)
                        added_symbols.append(
                            {"symbol": node.name, "file": matched_path,
                             "kind": key[3], "line": key[2]}
                        )
                    for neighbor, edge, _depth in self._graph.get_neighbors(
                        node.qualified_name, edge_type=EdgeType.CALLS,
                        direction="incoming",
                    ):
                        if self._is_one_off_script(neighbor.file_path, self._project_root):
                            continue
                        if neighbor.file_path == matched_path:
                            continue
                        caller_key = (
                            node.qualified_name, neighbor.file_path,
                            edge.properties.get("line", 0),
                        )
                        if caller_key in seen_callers:
                            continue
                        seen_callers.add(caller_key)
                        affected_callers.append(
                            {"symbol": node.name, "target_file": matched_path,
                             "called_from": neighbor.file_path,
                             "line": caller_key[2]}
                        )
                        if neighbor.file_path:
                            all_impact_files.add(neighbor.file_path)

            summary_parts = []
            for sym in added_symbols[:10]:
                callers = [
                    c for c in affected_callers
                    if c["symbol"] == sym["symbol"]
                    and c.get("target_file") == sym.get("file")
                ]
                if callers:
                    files = list(set(c["called_from"] for c in callers))[:3]
                    summary_parts.append(f"{sym['kind'].upper()} {sym['symbol']} -> используется в {', '.join(files)}")
                else:
                    summary_parts.append(f"{sym['kind'].upper()} {sym['symbol']} (нет внешних зависимостей)")

            return {
                "changed_files": accepted,
                "added_symbols": added_symbols,
                "affected_callers": affected_callers,
                "impact_files": sorted(all_impact_files),
                "impact_summary": "\n".join(summary_parts),
            }

    # ── Stats ─────────────────────────────────────────────

    def stats(self) -> Dict:
        """Статистика индекса символов."""
        summary = self._graph.get_graph_summary()
        with self._lock:
            return {
                "total_symbols": summary.get("total_nodes", 0),
                "total_definitions": len(self._definitions),
                "total_references": len(self._references),
                "tracked_files": summary.get("total_files", 0),
            }

    def get_symbol_count(self) -> int:
        return self._graph.count_nodes()

    # ── Совместимость с Intelligence Layer ────────────────

    def get_callers(self, symbol: str) -> List[SymbolRef]:
        """Кто вызывает этот символ."""
        nodes = self._find_nodes_flexible(symbol, limit=20)
        node = self._pick_best_node(nodes, symbol)
        if node is not None:
            result = []
            for qname in self._candidate_starts(nodes, node):
                for neighbor, edge, _depth in self._graph.get_neighbors(
                    qname, edge_type=EdgeType.CALLS, direction="incoming"
                ):
                    if self._is_one_off_script(neighbor.file_path, self._project_root):
                        continue
                    result.append(SymbolRef(
                        symbol=neighbor.name, file_path=neighbor.file_path,
                        line=edge.properties.get("line", 0), kind="call", is_definition=False,
                    ))
            return result
        return [r for r in self.find_references(symbol) if not r.is_definition]

    def get_callees(self, symbol: str) -> List[Dict]:
        """Кого вызывает этот символ."""
        graph = self.build_call_graph(symbol, depth=1)
        return graph.get("callees", [])

    def get_references(self, symbol: str) -> List[SymbolRef]:
        """Все упоминания символа."""
        return self.find_references(symbol)

    # ── Index Project ─────────────────────────────────────

    def index_project(self, project_path: str, parser) -> None:
        """Индексирует проект через PropertyGraph."""
        import os
        project_root = Path(project_path).resolve()

        for root, dirs, files in os.walk(str(project_root)):
            dirs[:] = [d for d in dirs if not self._should_skip_dir(d)]
            for file in files:
                abs_file_path = Path(root) / file
                chunks, symbols = parser.parse_file(abs_file_path)
                rel_path = abs_file_path.relative_to(project_root).as_posix()
                self.remove_file(rel_path)
                if symbols:
                    self.add_definitions(rel_path, symbols)
                if hasattr(parser, "extract_calls"):
                    calls = parser.extract_calls(abs_file_path)
                    if calls:
                        for call in calls:
                            call["file"] = rel_path
                        self.add_references(rel_path, calls)
                # DECORATES/OVERRIDES рёбра (PropertyGraph-only)
                if hasattr(parser, "extract_decorators"):
                    decorators = parser.extract_decorators(abs_file_path)
                    if decorators:
                        self.add_decorators(rel_path, decorators)
                    overrides = parser.extract_overrides(abs_file_path)
                    if overrides:
                        self.add_overrides(rel_path, overrides)

        # Run Symbol Resolution Pass
        from src.core.search.graph_resolver import GraphSymbolResolver
        resolved = GraphSymbolResolver.resolve_all(self._graph)
        logger.info(f"SymbolIndexAdapter resolution pass: resolved {resolved} nodes.")

    def _should_skip_dir(self, dir_name: str) -> bool:
        skip_dirs = {
            ".git", "node_modules", "venv", ".venv", "__pycache__",
            "dist", "build", "target", ".tox", ".mypy_cache",
            ".ruff_cache", ".pytest_cache", "htmlcov", ".coverage",
            ".codebase_index", ".codebase_indices", ".codebase_models",
            ".mscodebase", "experiments",
            ".zed", ".idea", ".vscode", "out",
        }
        return dir_name in skip_dirs

    # ── PageRank ──────────────────────────────────────────

    def compute_repo_rank(self, damping: float = 0.85, iterations: int = 20) -> Dict[str, float]:
        """PageRank на PropertyGraph (через SQL-запросы)."""
        with self._lock:
            stats = self._graph.get_node_stats()
            func_count = stats.get(NodeLabel.FUNCTION, 0) + stats.get(NodeLabel.METHOD, 0)
            if func_count == 0:
                return {}

            # Читаем все CALLS рёбра из графа
            conn = self._graph._get_conn()
            rows = conn.execute(
                """SELECT src.qualified_name AS caller, dst.qualified_name AS callee
                   FROM edges e
                   JOIN nodes src ON e.source_id = src.id
                   JOIN nodes dst ON e.target_id = dst.id
                   WHERE e.type IN ('CALLS', 'ASYNC_CALLS')"""
            ).fetchall()

            # Собираем все узлы с CALLS
            all_symbols: Set[str] = set()
            outgoing: Dict[str, List[str]] = defaultdict(list)
            incoming: Dict[str, List[str]] = defaultdict(list)

            for row in rows:
                caller = row["caller"]
                callee = row["callee"]
                all_symbols.add(caller)
                all_symbols.add(callee)
                outgoing[caller].append(callee)
                incoming[callee].append(caller)

            if not all_symbols:
                return {}

            n = len(all_symbols)
            scores = {sym: 1.0 / n for sym in all_symbols}

            for _ in range(iterations):
                new_scores = {}
                for sym in all_symbols:
                    rank_sum = 0.0
                    for caller in incoming.get(sym, []):
                        out_degree = len(outgoing.get(caller, []))
                        if out_degree > 0:
                            rank_sum += scores[caller] / out_degree
                    new_scores[sym] = (1 - damping) / n + damping * rank_sum
                scores = new_scores

            if scores:
                max_score = max(scores.values())
                if max_score > 0:
                    scores = {k: v / max_score for k, v in scores.items()}

            return scores

    # ── Repo Map ──────────────────────────────────────────

    def get_repo_map(self, project_root: str) -> Dict:
        """Карта репозитория из PropertyGraph."""
        Path(project_root).resolve().as_posix()

        # Читаем все File nodes
        file_nodes = self._graph.find_nodes(label=NodeLabel.FILE, limit=10000)

        symbols_by_file = {}
        all_symbols = []
        dir_structure = {}

        for fn in file_nodes:
            rel_path = fn.file_path
            parts = rel_path.replace("\\", "/").split("/")

            current = dir_structure
            for part in parts[:-1]:
                if part not in current:
                    current[part] = {"__dirs__": [], "__files__": []}
                current = current[part]

            filename = parts[-1]
            if "__files__" not in current:
                current["__files__"] = []
            current["__files__"].append(filename)

            # Символы в файле
            symbols_in_file = self._graph.find_nodes(file_path=fn.file_path, limit=500)
            file_syms = []
            for sym_node in symbols_in_file:
                if sym_node.label in (NodeLabel.FUNCTION, NodeLabel.CLASS, NodeLabel.METHOD):
                    file_syms.append({
                        "name": sym_node.name,
                        "kind": sym_node.properties.get("kind", sym_node.label.lower()),
                        "definitions": [{"line": sym_node.properties.get("line", 0),
                                         "context": sym_node.properties.get("kind", sym_node.label.lower())}],
                        "references": [],
                        "total_definitions": 1,
                        "total_references": 0,
                    })
                    all_symbols.append(sym_node.name)
            symbols_by_file[fn.file_path] = file_syms

        # Flatten structure
        def flatten_structure(node, path=""):
            items = []
            for key, value in node.items():
                if key == "__dirs__":
                    continue
                elif key == "__files__":
                    for filename in value:
                        items.append({"type": "file", "name": filename,
                                      "path": f"{path}/{filename}" if path else filename})
                else:
                    dir_path = f"{path}/{key}" if path else key
                    items.append({"type": "directory", "name": key, "path": dir_path})
                    items.extend(flatten_structure(value, dir_path))
            return items

        structure = flatten_structure(dir_structure)

        return {
            "structure": structure,
            "symbols_by_file": symbols_by_file,
            "all_symbols": list(set(all_symbols)),
            "total_files": len(file_nodes),
            "total_symbols": len(all_symbols),
        }

    # ── Write Tools Support ───────────────────────────────

    def find_all_references(self, symbol_name: str, kind: str = "") -> List[SymbolRef]:
        """Cross-file reference search."""
        nodes = self._graph.find_nodes(name_pattern=symbol_name, limit=50)
        result = []

        # Definitions first
        for n in nodes:
            node_kind = n.properties.get("kind", "")
            if not kind or node_kind == kind:
                result.append(SymbolRef(
                    symbol=n.name, file_path=n.file_path,
                    line=n.properties.get("line", 0),
                    kind=node_kind, is_definition=True,
                ))

        # Callers
        for n in nodes:
            for neighbor, edge, _depth in self._graph.get_neighbors(
                n.qualified_name, edge_type=EdgeType.CALLS, direction="incoming"
            ):
                result.append(SymbolRef(
                    symbol=neighbor.name, file_path=neighbor.file_path,
                    line=edge.properties.get("line", 0),
                    kind="call", is_definition=False,
                ))

        return result if result else self._hybrid_find_all_references(symbol_name, kind)

    def _hybrid_find_all_references(self, symbol_name: str, kind: str = "") -> List[SymbolRef]:
        with self._lock:
            result: List[SymbolRef] = []
            defs = self._definitions.get(symbol_name, [])
            for d in defs:
                if not kind or d.kind == kind:
                    result.append(d)
            refs = self._references.get(symbol_name, [])
            for r in refs:
                if not r.is_definition and (not kind or r.kind == kind):
                    if r.symbol == symbol_name:
                        result.append(r)
            return result

    def rename_symbol(self, old_name: str, new_name: str) -> int:
        """Rename symbol в PropertyGraph + HYBRID."""
        count = 0
        with self._lock:
            nodes = self._graph.find_nodes(name_pattern=old_name, limit=100)
            for n in nodes:
                if n.name == old_name:
                    new_qname = n.qualified_name.replace(f".{old_name}", f".{new_name}")
                    try:
                        self._graph.add_node(
                            name=new_name, label=n.label, qualified_name=new_qname,
                            file_path=n.file_path, properties=n.properties,
                        )
                    except Exception as _add_err:  # noqa: BLE001
                        # BL-05: add упал — старый узел не трогаем (целостность графа);
                        # любой сбой add не должен ломать rename (integrity-preserving).
                        logger.warning(f"rename_symbol: add_node({new_qname}) failed: {_add_err}")
                        continue
                    try:
                        self._graph.delete_node(n.qualified_name)
                    except Exception as _del_err:  # noqa: BLE001
                        # BL-05: частичная миграция — откатываем добавленный узел,
                        # чтобы не остался дубль (старый + новый); rollback обязателен.
                        logger.warning(
                            f"rename_symbol: delete_node({n.qualified_name}) failed: {_del_err} — rolling back"
                        )
                        try:
                            self._graph.delete_node(new_qname)
                        except Exception as _rb_err:  # noqa: BLE001
                            # BL-05: rollback обязан выполняться при любом сбое.
                            logger.error(
                                f"rename_symbol: rollback delete_node({new_qname}) failed: {_rb_err} "
                                f"— possible duplicate node"
                            )
                        continue
                    count += 1

            # HYBRID
            if self._mode == self.MODE_HYBRID:
                if old_name in self._definitions:
                    refs = self._definitions.pop(old_name)
                    for r in refs:
                        r.symbol = new_name
                    self._definitions[new_name] = refs
                    count += len(refs)
                    for r in refs:
                        if r.file_path in self._file_to_defs:
                            self._file_to_defs[r.file_path].discard(old_name)
                            self._file_to_defs[r.file_path].add(new_name)

                if old_name in self._references:
                    refs = self._references.pop(old_name)
                    for r in refs:
                        r.symbol = new_name
                    self._references[new_name] = refs
                    count += len(refs)
                    for r in refs:
                        if r.file_path in self._file_to_calls:
                            self._file_to_calls[r.file_path].discard(old_name)
                            self._file_to_calls[r.file_path].add(new_name)

                for file_path in list(self._file_to_symbols.keys()):
                    symbols = self._file_to_symbols[file_path]
                    if old_name in symbols:
                        symbols.discard(old_name)
                        symbols.add(new_name)

        return count

    def remap_file(self, old_path: str, new_path: str) -> int:
        """Remap file path в PropertyGraph."""
        old_norm = Path(old_path).resolve().as_posix()
        new_norm = Path(new_path).resolve().as_posix()
        if old_norm == new_norm:
            return 0

        count = 0
        with self._lock:
            nodes = self._graph.find_nodes(file_path=old_norm, limit=10000)
            for n in nodes:
                new_qname = n.qualified_name.replace(old_norm, new_norm)
                self._graph.add_node(
                    name=n.name, label=n.label, qualified_name=new_qname,
                    file_path=new_norm, properties=n.properties,
                )
                self._graph.delete_node(n.qualified_name)
                count += 1

            # HYBRID
            if self._mode == self.MODE_HYBRID:
                if old_norm in self._file_to_symbols:
                    self._file_to_symbols[new_norm] = self._file_to_symbols.pop(old_norm)
                    count += len(self._file_to_symbols[new_norm])
                if old_norm in self._file_to_defs:
                    self._file_to_defs[new_norm] = self._file_to_defs.pop(old_norm)
                if old_norm in self._file_to_calls:
                    self._file_to_calls[new_norm] = self._file_to_calls.pop(old_norm)
                for sym, refs in self._definitions.items():
                    for ref in refs:
                        if ref.file_path == old_norm:
                            ref.file_path = new_norm
                            count += 1
                for sym, refs in self._references.items():
                    for ref in refs:
                        if ref.file_path == old_norm:
                            ref.file_path = new_norm
                            count += 1

        logger.debug(f"♻️ SymbolIndexAdapter remap: {old_norm} -> {new_norm} ({count} entries)")
        return count

    def has_symbol(self, symbol_name: str) -> bool:
        """Quick existence check."""
        nodes = self._graph.find_nodes(name_pattern=symbol_name, limit=1)
        if nodes:
            return True
        with self._lock:
            return symbol_name in self._definitions or symbol_name in self._references

    # ── Helpers ───────────────────────────────────────────

    @staticmethod
    def _get_project_name(file_path: str) -> str:
        """Извлекает имя проекта из пути."""
        parts = file_path.replace("\\", "/").split("/")
        for p in parts:
            if p and p != "src" and "." not in p:
                return p
        return "unknown"


# ════════════════════════════════════════════════════════════


__all__ = [
    "SymbolIndexAdapter",
]
