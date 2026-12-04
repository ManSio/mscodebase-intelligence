"""
Symbol Index — отслеживание определений и использований символов между файлами.
"""

import logging
import os
import posixpath
import re
import threading
from pathlib import Path
from typing import Dict, List, Optional, Set, Tuple

__all__ = [
    "SymbolRef",
    "SymbolIndex",
]
logger = logging.getLogger(__name__)


# Типы символов, которые мы отслеживаем
SYMBOL_KINDS = {"function", "class", "method", "variable_exported"}

# P2-2 (аудит 2026-12-03): архивные деревья — не call sites. `docs/research/**`
# хранит старые .py-снимки, и их ссылки делали архив «вызывающим»: impact
# показывал archived-копии в affected_files и завышал риск.
_ARCHIVE_SEGMENT_RE = re.compile(
    r"(?:^|/)(?:docs/(?:research|archive)|archive|experiments|scripts)/"
)
_ARCHIVE_REL_RE = re.compile(
    r"^(?:docs/(?:research|archive)|archive|experiments|scripts)/"
)


def _is_archive_path(file_path: str, project_root: Optional[str] = None) -> bool:
    """True для архивных/экспериментальных путей (POSIX или Windows).

    With a project root only TOP-LEVEL segments count, so real code in
    `src/archive/**` survives. Without the root the legacy segment-anywhere
    rule is kept (tests and callers that never indexed a project).
    """
    raw = str(file_path or "").replace("\\", "/")
    root = str(project_root or "").replace("\\", "/")
    is_absolute = raw.startswith("/") or bool(re.match(r"^[A-Za-z]:/", raw))
    drive = re.match(r"^([A-Za-z]:)/", raw)
    rel = posixpath.normpath(raw) if raw else ""
    if drive and not rel.lower().startswith(drive.group(1).lower() + "/"):
        # Same fail-open as _is_one_off_script: `..` above the drive root
        # cannot be classified, so keep the caller.
        return False
    # Slash-free keys: `/C:/p` and `C:/p`, `//server/share` and
    # `/server/share` are the same form (mirrors _is_one_off_script).
    rel_key = rel.lower().lstrip("/")
    if root and is_absolute:
        base_key = posixpath.normpath(root).lower().lstrip("/").rstrip("/")
        if rel_key == base_key:
            rel_key = ""
        elif rel_key.startswith(base_key + "/"):
            rel_key = rel_key[len(base_key) + 1:]
        else:
            # Outside the project: keep the caller (fail-open, mirrors the
            # adapter's "not ours to classify").
            return False
    if root:
        return bool(_ARCHIVE_REL_RE.match(rel_key))
    return bool(_ARCHIVE_SEGMENT_RE.search("/" + rel_key))


class SymbolRef:
    """Одно вхождение символа: определение или использование."""

    __slots__ = ("symbol", "file_path", "line", "kind", "is_definition")

    def __init__(
        self,
        symbol: str,
        file_path: str,
        line: int,
        kind: str,
        is_definition: bool = False,
    ):
        self.symbol = symbol
        self.file_path = file_path
        self.line = line
        self.kind = kind
        self.is_definition = is_definition

    def to_dict(self) -> Dict:
        return {
            "symbol": self.symbol,
            "file": self.file_path,
            "line": self.line,
            "kind": self.kind,
            "is_def": self.is_definition,
        }


class SymbolIndex:
    """
    Индекс символов проекта.
    Хранит: какой файл определяет символ, какие файлы его используют.
    Поддерживает построение графа вызовов (Call Graph).
    """

    def __init__(self):
        self._lock = threading.RLock()
        # symbol -> list of SymbolRef
        self._definitions: Dict[str, List[SymbolRef]] = {}
        self._references: Dict[str, List[SymbolRef]] = {}
        # file_path -> set of symbols (быстрый lookup при удалении файла)
        self._file_to_symbols: Dict[str, Set[str]] = {}
        # file_path -> set of symbol names defined in this file
        self._file_to_defs: Dict[str, Set[str]] = {}
        # file_path -> set of symbol names called/used in this file
        self._file_to_calls: Dict[str, Set[str]] = {}

        # Регулярка для поиска идентификаторов в тексте
        self._id_pattern = re.compile(r"[a-zA-Z_][a-zA-Z0-9_]*")
        # Корень проекта нужен, чтобы относительный changed_files резолвился
        # от проекта, а не от CWD сервера (P2-2 review).
        self._project_root: Optional[Path] = None

        # ENV-access storage (ported from codebase-memory-mcp, MIT DeusData 2025).
        # Коллекция: file_path -> list of {env_key, line, enclosing_function}.
        # Дубликаты (file, env_key, line) дедуплицируются при записи.
        # Query-слой для "какие env читает файл/функция" — позже.
        self._file_to_env_accesses: Dict[str, List[Tuple[str, int, str]]] = {}

    # --- Импорт из парсера ---

    def add_definitions(self, file_path: str, symbols: List[Dict]) -> None:
        """
        Добавляет определения символов из распаршенного файла.
        symbols: список {name, line, kind} от парсера.
        """
        from pathlib import Path

        # Нормализуем путь для единообразия (Windows -> POSIX)
        file_path = Path(file_path).resolve().as_posix()

        with self._lock:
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
                # Не дублируем одно и то же определение
                existing = {
                    r.line for r in self._definitions[name] if r.file_path == file_path
                }
                if sym["line"] not in existing:
                    self._definitions[name].append(ref)
                self._file_to_symbols[file_path].add(name)

            self._file_to_defs[file_path] = defined_names

    def add_references(self, file_path: str, calls: List[Dict]) -> None:
        """
        Добавляет связи вызовов (references) из распаршенного файла.

        calls: список {caller, callee, line, file} от parser.extract_calls().
        Строит двунаправленный граф: caller → callee (прямые связи)
        и callee ← caller (обратные связи для поиска callers).

        Args:
            file_path: Путь к файлу (относительный)
            calls: Список вызовов функций
        """
        from pathlib import Path

        # Нормализуем путь для единообразия
        file_path = Path(file_path).resolve().as_posix()

        with self._lock:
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

                # Прямая связь: caller вызывает callee
                # Добавляем callee в список вызываемых символов caller
                if callee not in self._references:
                    self._references[callee] = []

                # Не дублируем одну и ту же связь
                existing = {
                    (r.file_path, r.line)
                    for r in self._references[callee]
                    if r.symbol == caller
                }
                if (file_path, line) not in existing:
                    self._references[callee].append(
                        SymbolRef(
                            symbol=caller,
                            file_path=file_path,
                            line=line,
                            kind="call",
                            is_definition=False,
                        )
                    )

                # Обратная связь: caller вызывает callee
                # Добавляем callee в список вызовов файла
                self._file_to_calls[file_path].add(callee)
                self._file_to_symbols[file_path].add(caller)
                self._file_to_symbols[file_path].add(callee)

                # ВНИМАНИЕ: caller НЕ добавляется в _definitions здесь,
                # так как это создаёт фантомные пустые записи.
                # Дефинишены добавляются ТОЛЬКО через add_definitions.

    def add_env_accesses(self, file_path: str, accesses: List[Dict]) -> None:
        """Добавляет env-доступы (os.getenv, process.env, и т.п.) из файла.

        accesses: список {env_key, enclosing_function, line, file} от
        parser.extract_env_accesses(). Источник: cbm/extract_env_accesses.c
        (ported, MIT DeusData 2025).

        Хранение — коллекция на SymbolIndex (НЕ LanceDB). Это даёт быстрый
        in-memory query "какие env-переменные читает этот файл" без новых
        миграций. Graph-узлы env:KEY — задача следующего шага (если нужны).

        Дедуп: (file, env_key, line) — один и тот же env-доступ в одной строке
        не пишется дважды. Разные строки — разные записи (если в одной
        функции os.getenv вызывается дважды — две записи).
        """
        from pathlib import Path

        file_path = Path(file_path).resolve().as_posix()

        with self._lock:
            existing = self._file_to_env_accesses.setdefault(file_path, [])
            seen_keys = {(e, ln) for e, ln, _ in existing}
            for acc in accesses:
                env_key = acc.get("env_key", "")
                line = acc.get("line", 0)
                if not env_key or not line:
                    continue
                if (env_key, line) in seen_keys:
                    continue
                existing.append((env_key, line, acc.get("enclosing_function", "")))
                seen_keys.add((env_key, line))

    def get_env_accesses(self, file_path: str) -> List[Dict]:
        """Возвращает env-доступы для файла (для query-слоя)."""
        from pathlib import Path

        file_path = Path(file_path).resolve().as_posix()
        with self._lock:
            rows = self._file_to_env_accesses.get(file_path, [])
            return [
                {"env_key": k, "line": ln, "enclosing_function": fn}
                for k, ln, fn in rows
            ]

    def get_env_accesses_for_symbol(self, symbol_name: str) -> List[Dict]:
        """Возвращает env-доступы, относящиеся к символу (точёчный запрос).

        symbol_name: квалифицированное имя (Class.method или module.func).
        Сравнение — точное по enclosing_function (Q3: substring НЕ используется,
        иначе "get_token" сматчит "Class.get_token_more" — ложное срабатывание).
        """
        with self._lock:
            out: List[Dict] = []
            for rows in self._file_to_env_accesses.values():
                for env_key, line, fn in rows:
                    if fn == symbol_name:
                        out.append({"env_key": env_key, "line": line})
            return out

    def remove_file(self, file_path: str) -> None:
        """Удаляет все записи о файле (при удалении/переиндексации)."""
        from pathlib import Path

        # Нормализуем путь для единообразия
        file_path = Path(file_path).resolve().as_posix()

        with self._lock:
            symbols = self._file_to_symbols.pop(file_path, set())
            self._file_to_defs.pop(file_path, None)
            self._file_to_calls.pop(file_path, None)
            self._file_to_env_accesses.pop(file_path, None)
            for sym in symbols:
                # Удаляем определения
                if sym in self._definitions:
                    self._definitions[sym] = [
                        r for r in self._definitions[sym] if r.file_path != file_path
                    ]
                    if not self._definitions[sym]:
                        del self._definitions[sym]

                # Удаляем использования
                if sym in self._references:
                    self._references[sym] = [
                        r for r in self._references[sym] if r.file_path != file_path
                    ]
                    if not self._references[sym]:
                        del self._references[sym]

    # --- Поиск ---

    def find_definitions(self, symbol: str) -> List[SymbolRef]:
        """Где определён символ (файл + строка).

        Если точное совпадение не найдено — пытается найти через search_symbols
        (частичное совпадение + full-text fallback).
        """
        with self._lock:
            result = self._definitions.get(symbol, [])
            if result:
                return list(result)

        # Fallback: search_symbols находит даже если _definitions пуст
        # (SYM-INDEX-PARTIAL: после переиндексации определения могут потеряться)
        try:
            fallback = self.search_symbols(symbol, top_k=5)
            return [r for r in fallback if r.is_definition]
        except Exception:
            return []

    def find_references(self, symbol: str) -> List[SymbolRef]:
        """Где используется символ."""
        with self._lock:
            return list(self._references.get(symbol, []))

    def get_symbols_in_file(self, file_path: str) -> List[str]:
        """Возвращает список имён символов, определённых в файле.

        Args:
            file_path: Путь к файлу

        Returns:
            Список имён символов (уникальные)
        """
        from pathlib import Path

        file_path = Path(file_path).resolve().as_posix()

        with self._lock:
            return list(self._file_to_defs.get(file_path, set()))

    def get_symbol_context(self, symbol: str) -> Dict:
        """
        Возвращает контекст символа для обогащения результатов поиска.
        Включает определения, вызовы и граф вызовов.
        """
        with self._lock:
            defs = self._definitions.get(symbol, [])
            refs = self._references.get(symbol, [])

            if not defs and not refs:
                return {}

            unique_files_using = set(r.file_path for r in refs if not r.is_definition)

            # Находим callees (кого вызывает этот символ)
            callees = []
            for callee_sym, callee_refs in self._references.items():
                for ref in callee_refs:
                    if ref.symbol == symbol and not ref.is_definition:
                        callees.append(
                            {
                                "symbol": callee_sym,
                                "file": ref.file_path,
                                "line": ref.line,
                            }
                        )

            return {
                "symbol": symbol,
                "defined_in": [
                    {"file": d.file_path, "line": d.line, "kind": d.kind} for d in defs
                ],
                "used_in_count": len(unique_files_using),
                "used_in_files": list(unique_files_using)[:10],  # топ-10
                "calls_count": len(callees),
                "calls": callees[:10],  # топ-10 вызовов
            }

    def get_call_chain(
        self, symbol: str, direction: str = "both", max_depth: int = 3
    ) -> Dict:
        """Возвращает цепочку вызовов для символа.

        Args:
            symbol: Имя символа
            direction: 'up' (callers), 'down' (callees), 'both'
            max_depth: Максимальная глубина обхода

        Returns:
            {
                'symbol': str,
                'callers_chain': [...],  # Кто вызывает (вверх по стеку)
                'callees_chain': [...],  # Кого вызывает (вниз по стеку)
                'total_connected': int,  # Всего связанных символов
            }
        """
        with self._lock:
            result = {
                "symbol": symbol,
                "callers_chain": [],
                "callees_chain": [],
                "total_connected": 0,
            }

            visited: Set[str] = set()

            # Callers (вверх — кто вызывает)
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
                            if _is_archive_path(r.file_path, self._project_root):
                                continue
                            if not r.is_definition and r.symbol != symbol:
                                result["callers_chain"].append(
                                    {
                                        "symbol": r.symbol,
                                        "file": r.file_path,
                                        "line": r.line,
                                        "depth": d + 1,
                                    }
                                )
                                next_level.add(r.symbol)
                    current_level = next_level
                    if not current_level:
                        break

            # Callees (вниз — кого вызывает)
            if direction in ("down", "both"):
                current_level = {symbol}
                visited_callees: Set[str] = set()
                for d in range(max_depth):
                    next_level = set()
                    for sym in current_level:
                        if sym in visited_callees:
                            continue
                        visited_callees.add(sym)
                        # Ищем все callee для sym
                        for callee_sym, callee_refs in self._references.items():
                            if callee_sym in visited_callees:
                                continue
                            defs = self._definitions.get(callee_sym) or []
                            if defs and all(
                                _is_archive_path(d.file_path, self._project_root)
                                for d in defs
                            ):
                                continue
                            for ref in callee_refs:
                                if _is_archive_path(ref.file_path, self._project_root):
                                    continue
                                if ref.symbol == sym and not ref.is_definition:
                                    result["callees_chain"].append(
                                        {
                                            "symbol": callee_sym,
                                            "file": ref.file_path,
                                            "line": ref.line,
                                            "depth": d + 1,
                                        }
                                    )
                                    next_level.add(callee_sym)
                    current_level = next_level
                    if not current_level:
                        break

            result["total_connected"] = len(result["callers_chain"]) + len(
                result["callees_chain"]
            )
            return result

    def search_symbols(self, query: str, top_k: int = 10) -> List[SymbolRef]:
        """
        Поиск символов по имени с токен-ориентированным скорингом.

        Token-aware scoring решает проблему substring-совпадений:
        - Запрос `embed_batch` НЕ ранжирует `embed_batch_async` выше `embed_batch`
        - Точное совпадение (EXACT) всегда в приоритете
        - Совпадение по всем токенам (ALL_TOKENS) — второй приоритет
        - Частичное совпадение токенов (PARTIAL_TOKENS) — третий
        - Обычное substring — четвёртый

        Returns:
            Плоский список SymbolRef (определения + использования),
            отсортированный по качеству совпадения → популярности.
        """
        query_lower = query.lower()
        # Токенизируем запрос: split по '_', фильтруем пустые
        query_tokens = {t for t in query_lower.split("_") if t}

        scored: List[Tuple[int, int, str]] = []  # (match_type, unique_users, name)

        with self._lock:
            # Ищем в _definitions
            for name in self._definitions:
                name_lower = name.lower()
                if query_lower not in name_lower:
                    continue
                match_type = self._match_symbol_name(query_lower, name_lower, query_tokens)
                if match_type < 0:
                    continue
                refs = self._references.get(name, [])
                unique_users = len(set(r.file_path for r in refs))
                scored.append((match_type, unique_users, name))

            # Также ищем в _references (символы, которые используются, но не определены)
            for name in self._references:
                if name in self._definitions:
                    continue
                name_lower = name.lower()
                if query_lower not in name_lower:
                    continue
                match_type = self._match_symbol_name(query_lower, name_lower, query_tokens)
                if match_type < 0:
                    continue
                refs = self._references.get(name, [])
                unique_users = len(set(r.file_path for r in refs))
                scored.append((match_type, unique_users // 2, name))  # ниже приоритет

        # Сортируем: match_type (высший = лучше), потом популярность
        scored.sort(key=lambda x: (-x[0], -x[1]))

        results: List[SymbolRef] = []
        for _, _, name in scored[:top_k]:
            with self._lock:
                defs = self._definitions.get(name, [])
                refs = self._references.get(name, [])
            results.extend(defs)
            results.extend(refs)

        return results

    @staticmethod
    def _match_symbol_name(query_lower: str, name_lower: str, query_tokens: Set[str]) -> int:
        """Определяет качество совпадения имени символа с запросом.

        Иерархия скоринга (больше = лучше):
          100 — EXACT (полное совпадение строк)
           85 — PREFIX (имя начинается с запроса + подчёркивания)
           70 — ALL_TOKENS (все токены запроса есть в имени, но не exact/prefix)
           50 — PARTIAL_TOKENS (хотя бы один токен совпал)
           10 — SUBSTRING (только substring-совпадение, fallback)

        Examples:
            query="embed_batch",  name="embed_batch"        → 100 (EXACT)
            query="embed_batch",  name="embed_batch_async"  →  70 (ALL_TOKENS)
            query="batch",        name="batch_process"      →  85 (PREFIX)
            query="batch",        name="embed_batch"        →  70 (ALL_TOKENS)
            query="embed",        name="pre_embed_filter"   →  85 (PREFIX)
        """
        if query_lower == name_lower:
            return 100  # EXACT

        # Prefix check: имя начинается с запроса + '_'
        # Например query="batch" и name="batch_process" → да
        if name_lower.startswith(query_lower + "_"):
            return 85  # PREFIX

        if not query_tokens:
            return 10  # нет токенов — минимальный балл

        # Токенизируем имя символа
        name_tokens = {t for t in name_lower.split("_") if t}
        if not name_tokens:
            return 10

        # Все токены запроса присутствуют в имени
        if query_tokens.issubset(name_tokens):
            return 70  # ALL_TOKENS

        # Частичное пересечение токенов
        if query_tokens & name_tokens:
            return 50  # PARTIAL_TOKENS

        # Только substring-совпадение
        return 10

    # --- Граф вызовов (Call Graph) ---

    def build_call_graph(self, symbol: str, depth: int = 2) -> Dict:
        """Строит двунаправленный граф вызовов для символа с заданной глубиной.

        Алгоритм BFS (breadth-first search):
        - Уровень 0: сам символ + его определения
        - Уровень 1: прямые callers (кто вызывает) + callees (кого вызывает)
        - Уровень 2+: рекурсивно расширяем граф на прямых соседей

        Возвращает:
        - definition: где определён символ
        - callers: кто вызывает этот символ (обратные связи)
        - callees: какие символы вызывает этот символ (прямые связи)
        - call_chain: цепочка вызовов для контекста
        - impact_files: файлы, которые затронет изменение символа
        - depth_reached: фактическая глубина обхода
        """
        with self._lock:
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
                depth = 5  # Защита от слишком глубокого обхода

            # Множество обработанных символов для избежания циклов
            visited_callers: Set[str] = set()
            visited_callees: Set[str] = set()

            # 1. Определение символа
            defs = self._definitions.get(symbol, [])
            for d in defs:
                result["definition"].append(
                    {
                        "file": d.file_path,
                        "line": d.line,
                        "kind": d.kind,
                    }
                )
                result["impact_files"].add(d.file_path)

            # 2. BFS для callers (кто вызывает этот символ)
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
                        if _is_archive_path(r.file_path, self._project_root):
                            continue
                        caller_sym = r.symbol
                        if caller_sym == symbol:
                            continue

                        caller_entry = {
                            "symbol": caller_sym,
                            "file": r.file_path,
                            "line": r.line,
                            "kind": r.kind,
                            "depth": level + 1,
                        }
                        # Дедупликация
                        if not any(
                            c.get("symbol") == caller_sym
                            and c.get("file") == r.file_path
                            for c in result["callers"]
                        ):
                            result["callers"].append(caller_entry)
                            result["impact_files"].add(r.file_path)
                            next_level_callers.add(caller_sym)

                current_level_callers = next_level_callers
                if not current_level_callers:
                    break
                result["depth_reached"] = level + 1

            # 3. BFS для callees (кого вызывает этот символ)
            current_level_callees = {symbol}
            for level in range(depth):
                next_level_callees = set()
                for sym in current_level_callees:
                    if sym in visited_callees:
                        continue
                    visited_callees.add(sym)

                    # Ищем все символы, которые вызывает sym
                    # Для этого ищем в _references записи где sym является caller
                    for callee_sym, callee_refs in self._references.items():
                        if callee_sym == symbol:
                            continue
                        defs = self._definitions.get(callee_sym) or []
                        if defs and all(
                            _is_archive_path(d.file_path, self._project_root)
                            for d in defs
                        ):
                            continue
                        for ref in callee_refs:
                            if ref.symbol == sym and not ref.is_definition:
                                if _is_archive_path(ref.file_path, self._project_root):
                                    continue
                                callee_entry = {
                                    "symbol": callee_sym,
                                    "file": ref.file_path,
                                    "line": ref.line,
                                    "kind": ref.kind,
                                    "depth": level + 1,
                                }
                                # Дедупликация
                                if not any(
                                    c.get("symbol") == callee_sym
                                    for c in result["callees"]
                                ):
                                    result["callees"].append(callee_entry)
                                    result["impact_files"].add(ref.file_path)
                                    next_level_callees.add(callee_sym)

                current_level_callees = next_level_callees
                if not current_level_callees:
                    break

            # 4. Строим call_chain для контекста (путь вызовов)
            if result["callers"]:
                top_callers = sorted(
                    result["callers"],
                    key=lambda c: c.get("depth", 99),
                )[:5]
                result["call_chain"] = [
                    f"{c['symbol']} ({c['file']}:{c['line']})" for c in top_callers
                ]

            result["impact_files"] = sorted(result["impact_files"])
            return result

    def get_impact_analysis(self, symbol: str, depth: int = 3) -> Dict:
        """Анализ влияния изменения/удаления символа на проект.

        Расширяет build_call_graph метриками риска и агрегированной статистикой.

        Args:
            symbol: Имя символа для анализа
            depth: Глубина обхода графа (1-5)

        Returns:
            {
                'symbol': str,
                'direct_callers': int,
                'transitive_callers': int,
                'direct_callees': int,
                'transitive_callees': int,
                'affected_files': List[str],
                'affected_modules': List[str],
                'risk_level': str,        # 'low' | 'medium' | 'high' | 'critical'
                'risk_score': int,        # 0-100
                'call_graph': Dict,       # Полный граф из build_call_graph
            }
        """
        call_graph = self.build_call_graph(symbol, depth=depth)

        direct_callers = sum(1 for c in call_graph["callers"] if c.get("depth") == 1)
        transitive_callers = len(call_graph["callers"]) - direct_callers
        direct_callees = sum(1 for c in call_graph["callees"] if c.get("depth") == 1)
        transitive_callees = len(call_graph["callees"]) - direct_callees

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

        if risk_score >= 70:
            risk_level = "critical"
        elif risk_score >= 50:
            risk_level = "high"
        elif risk_score >= 25:
            risk_level = "medium"
        else:
            risk_level = "low"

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
            "call_graph": call_graph,
        }

    def get_architectural_diff(self, changed_files: List[str]) -> Dict:
        """Анализирует влияние изменений в файлах на архитектуру проекта.

        Возвращает:
        - added_symbols: новые символы в изменённых файлах
        - affected_callers: кто зависит от изменённых файлов
        - impact_summary: текстовое резюме для AI
        """
        with self._lock:
            added_symbols = []
            affected_callers = []
            all_impact_files = set()

            if isinstance(changed_files, (str, Path)):
                changed_files = [changed_files]
            accepted = [
                p for p in (changed_files or []) if isinstance(p, (str, Path))
            ]
            for raw_path in accepted:
                # add_definitions/add_references store resolved POSIX paths;
                # callers (analysis_tools) pass table paths (relative or OS).
                # Relative paths resolve against the project root, not the
                # server CWD, or the whole diff silently comes back empty.
                _p = Path(raw_path)
                if not _p.is_absolute() and self._project_root is not None:
                    _p = self._project_root / _p
                file_path = _p.resolve().as_posix()
                defs = self._file_to_defs.get(file_path, set())
                for sym_name in defs:
                    sym_defs = self._definitions.get(sym_name, [])
                    for sd in sym_defs:
                        if sd.file_path == file_path:
                            added_symbols.append(
                                {
                                    "symbol": sym_name,
                                    "kind": sd.kind,
                                    "line": sd.line,
                                }
                            )

                    # Кто ещё использует этот символ?
                    refs = self._references.get(sym_name, [])
                    for r in refs:
                        if r.file_path != file_path and not _is_archive_path(r.file_path, self._project_root):
                            affected_callers.append(
                                {
                                    "symbol": sym_name,
                                    "called_from": r.file_path,
                                    "line": r.line,
                                }
                            )
                            all_impact_files.add(r.file_path)

            # Формируем текстовое резюме
            summary_parts = []
            for sym in added_symbols[:10]:
                callers = [c for c in affected_callers if c["symbol"] == sym["symbol"]]
                if callers:
                    files = list(set(c["called_from"] for c in callers))[:3]
                    summary_parts.append(
                        f"{sym['kind'].upper()} {sym['symbol']} -> используется в {', '.join(files)}"
                    )
                else:
                    summary_parts.append(
                        f"{sym['kind'].upper()} {sym['symbol']} (нет внешних зависимостей)"
                    )

            return {
                "changed_files": accepted,
                "added_symbols": added_symbols,
                "affected_callers": affected_callers,
                "impact_files": sorted(all_impact_files),
                "impact_summary": "\n".join(summary_parts),
            }

    # --- Статистика ---

    def stats(self) -> Dict:
        """Возвращает статистику индекса символов."""
        with self._lock:
            total_defs = sum(len(v) for v in self._definitions.values())
            total_refs = sum(len(v) for v in self._references.values())
            unique_symbols = len(self._definitions)
            return {
                "total_symbols": unique_symbols,
                "total_definitions": total_defs,
                "total_references": total_refs,
                "tracked_files": len(self._file_to_symbols),
            }

    def get_symbol_count(self) -> int:
        """Возвращает общее количество уникальных символов."""
        with self._lock:
            return len(self._definitions)

    # --- Методы для совместимости с Intelligence Layer ---

    def get_callers(self, symbol: str) -> List["SymbolRef"]:
        """Кто вызывает этот символ (обратные связи).

        Возвращает список SymbolRef для всех символов, которые вызывают данный символ.
        """
        return [r for r in self.find_references(symbol) if not r.is_definition]

    def get_callees(self, symbol: str) -> List[Dict]:
        """Кого вызывает этот символ (прямые связи).

        Возвращает список символов, которые вызываются данным символом.
        """
        graph = self.build_call_graph(symbol, depth=1)
        return graph.get("callees", [])

    def get_references(self, symbol: str) -> List["SymbolRef"]:
        """Все упоминания символа (определения + использования).

        Возвращает полный список всех ссылок на символ.
        """
        return self.find_references(symbol)

    def index_project(self, project_path: str, parser) -> None:
        """
        Индексирует проект с помощью парсера (Tree-sitter).

        Извлекает:
        - Определения символов (definitions)
        - Вызовы функций (references/calls) для построения графа вызовов

        Args:
            project_path: Корневая директория проекта
            parser: Экземпляр CodeParser для парсинга файлов
        """
        from pathlib import Path

        project_root = Path(project_path).resolve()
        self._project_root = project_root

        # Обходим все файлы в проекте
        for root, dirs, files in os.walk(str(project_root)):
            # Фильтрация директорий
            dirs[:] = [d for d in dirs if not self._should_skip_dir(d)]

            for file in files:
                abs_file_path = Path(root) / file

                # Парсим файл (parser.parse_file возвращает кортеж (chunks, symbols))
                chunks, symbols = parser.parse_file(abs_file_path)

                # Относительный путь для индекса - строго нормализуем через resolve()
                rel_path = abs_file_path.relative_to(project_root).as_posix()

                # Удаляем старые данные об этом файле перед добавлением новых
                self.remove_file(rel_path)

                # Добавляем определения
                if symbols:
                    self.add_definitions(rel_path, symbols)

                # Извлекаем и добавляем вызовы функций для графа вызовов
                if hasattr(parser, "extract_calls"):
                    calls = parser.extract_calls(abs_file_path)
                    if calls:
                        # Нормализуем пути в calls
                        for call in calls:
                            call["file"] = rel_path
                        self.add_references(rel_path, calls)

    def _should_skip_dir(self, dir_name: str) -> bool:
        """Определяет, следует ли пропускать директорию."""
        skip_dirs = {
            ".git",
            "node_modules",
            "venv",
            ".venv",
            "__pycache__",
            "dist",
            "build",
            "target",
            ".tox",
            ".mypy_cache",
            ".ruff_cache",
            ".pytest_cache",
            "htmlcov",
            ".coverage",
            ".codebase_index",
            ".codebase_indices",
            ".codebase_models",
            ".zed",
            ".idea",
            ".vscode",
            "out",
        }
        return dir_name in skip_dirs

    def compute_repo_rank(
        self, damping: float = 0.85, iterations: int = 20
    ) -> Dict[str, float]:
        """Вычисляет PageRank для символов на графе вызовов.

        Алгоритм PageRank адаптирован для графа вызовов:
        - Узлы: символы (функции, классы)
        - Рёбра: вызовы (caller → callee)
        - Вес: количество вызовов

        Символы с высоким RepoRank — "сердце" проекта.
        Они используются чаще всего и критически важны.

        Args:
            damping: Коэффициент затухания (стандартный 0.85)
            iterations: Количество итераций

        Returns:
            {symbol: score} — нормализованные скоры (0-1)
        """
        with self._lock:
            # Собираем все символы
            all_symbols = set(self._definitions.keys())
            for sym, refs in self._references.items():
                all_symbols.add(sym)
                for r in refs:
                    all_symbols.add(r.symbol)

            if not all_symbols:
                return {}

            # Инициализируем скоры
            n = len(all_symbols)
            scores = {sym: 1.0 / n for sym in all_symbols}

            # Строим обратный граф: для каждого symbol — кто его вызывает
            # (нужно для PageRank — голоса идут ОТ callers К callee)
            incoming = {sym: [] for sym in all_symbols}
            for callee, refs in self._references.items():
                for ref in refs:
                    if not ref.is_definition and ref.symbol in incoming:
                        incoming[callee].append(ref.symbol)

            # Итерации PageRank
            for _ in range(iterations):
                new_scores = {}
                for sym in all_symbols:
                    rank_sum = 0.0
                    for caller in incoming.get(sym, []):
                        # Количество исходящих связей caller'а
                        out_degree = len(self._references.get(caller, []))
                        if out_degree > 0:
                            rank_sum += scores[caller] / out_degree
                    new_scores[sym] = (1 - damping) / n + damping * rank_sum
                scores = new_scores

            # Нормализация (максимальный = 1.0)
            if scores:
                max_score = max(scores.values())
                if max_score > 0:
                    scores = {k: v / max_score for k, v in scores.items()}

            return scores

    def get_repo_map(self, project_root: str) -> Dict:
        """
        Возвращает карту репозитория: структуру директорий + символы в файлах.

        Args:
            project_root: Корневая директория проекта

        Returns:
            Словарь с ключами:
            - "structure": список директорий и файлов
            - "symbols_by_file": словарь file_path -> список символов
            - "all_symbols": список всех уникальных символов
        """
        with self._lock:
            # Структура директорий
            structure = []
            symbols_by_file = {}
            all_symbols = []

            # Нормализуем project_root (POSIX, lowercase) для сравнения
            try:
                norm_project = (
                    Path(project_root).resolve().as_posix().lower().rstrip("/") + "/"
                )
            except Exception:
                norm_project = project_root.replace("\\", "/").lower().rstrip("/") + "/"

            # Фильтруем файлы — только те, что относятся к этому проекту
            # SymbolIndex может содержать файлы из extension + из разных проектов
            def _belongs_to_project(fp: str) -> bool:
                """Проверяет, принадлежит ли файл проекту.

                На Windows пути могут храниться как с backslash (D:/.../file.py),
                так и с forward slash (D:/.../file.py). Используем os.path.isabs()
                для корректного определения абсолютности на любой платформе.
                """
                import os

                # Относительный путь (без диска) — всегда включаем
                if not os.path.isabs(fp):
                    return True
                # Абсолютный путь — проверяем что внутри project_root
                norm_fp = Path(fp).resolve().as_posix().lower()
                return norm_fp.startswith(norm_project)

            all_files = {
                fp for fp in self._file_to_symbols.keys() if _belongs_to_project(fp)
            }

            def _to_rel_path(fp: str) -> str:
                """Преобразует абсолютный путь в относительный от project_root."""
                if _belongs_to_project(fp) and (
                    len(fp) > 2 and (fp[0] == "/" or fp[1] == ":")
                ):
                    try:
                        return str(
                            Path(fp).resolve().relative_to(Path(project_root).resolve())
                        )
                    except (ValueError, Exception):
                        pass
                return fp.replace("\\", "/").lstrip("/")

            # Строим иерархическую структуру
            dir_structure = {}
            for file_path in sorted(all_files):
                rel_path = _to_rel_path(file_path)
                parts = rel_path.replace("\\", "/").split("/")

                current = dir_structure
                for part in parts[:-1]:
                    if part not in current:
                        current[part] = {"__dirs__": [], "__files__": []}
                    current = current[part]

                # Добавляем файл
                filename = parts[-1]
                if "__files__" not in current:
                    current["__files__"] = []
                current["__files__"].append(filename)

                # Собираем символы для этого файла
                file_symbols = []
                for symbol_name in self._file_to_symbols.get(file_path, []):
                    defs = self._definitions.get(symbol_name, [])
                    refs = self._references.get(symbol_name, [])

                    # Находим определения в этом файле
                    file_defs = [d for d in defs if d.file_path == file_path]
                    file_refs = [r for r in refs if r.file_path == file_path]

                    if file_defs or file_refs:
                        symbol_info = {
                            "name": symbol_name,
                            "kind": file_defs[0].kind if file_defs else "unknown",
                            "definitions": [
                                {"line": d.line, "context": d.kind} for d in file_defs
                            ],
                            "references": [{"line": r.line} for r in file_refs],
                            "total_definitions": len(file_defs),
                            "total_references": len(file_refs),
                        }
                        file_symbols.append(symbol_info)
                        all_symbols.append(symbol_name)

                symbols_by_file[file_path] = file_symbols

            # Преобразуем иерархическую структуру в плоский список
            def flatten_structure(node, path=""):
                items = []
                for key, value in node.items():
                    if key == "__dirs__":
                        continue
                    elif key == "__files__":
                        for filename in value:
                            items.append(
                                {
                                    "type": "file",
                                    "name": filename,
                                    "path": f"{path}/{filename}" if path else filename,
                                }
                            )
                    else:
                        dir_path = f"{path}/{key}" if path else key
                        items.append(
                            {
                                "type": "directory",
                                "name": key,
                                "path": dir_path,
                            }
                        )
                        items.extend(flatten_structure(value, dir_path))
                return items

            structure = flatten_structure(dir_structure)

            return {
                "structure": structure,
                "symbols_by_file": symbols_by_file,
                "all_symbols": list(set(all_symbols)),
                "total_files": len(all_files),
                "total_symbols": len(all_symbols),
            }

    # --- Write tools support ---

    def find_all_references(self, symbol_name: str, kind: str = "") -> List[SymbolRef]:
        """Cross-file reference search. Returns definitions + usages.

        Args:
            symbol_name: Имя символа
            kind: Фильтр по типу (function, class, method), "" = все

        Returns:
            List of SymbolRef (definitions first, then usages).
        """
        with self._lock:
            result: List[SymbolRef] = []

            # Definitions
            defs = self._definitions.get(symbol_name, [])
            for d in defs:
                if not kind or d.kind == kind:
                    result.append(d)

            # References (usages only, exclude definitions)
            refs = self._references.get(symbol_name, [])
            for r in refs:
                if not r.is_definition and (not kind or r.kind == kind):
                    if r.symbol == symbol_name:
                        result.append(r)

            return result

    def rename_symbol(self, old_name: str, new_name: str) -> int:
        """Update in-memory index after a rename operation.

        Moves all entries from old_name to new_name in both
        _definitions and _references dicts.

        Args:
            old_name: Старое имя символа
            new_name: Новое имя символа

        Returns:
            Number of updated entries.
        """
        count = 0
        with self._lock:
            # Definitions
            if old_name in self._definitions:
                refs = self._definitions.pop(old_name)
                for r in refs:
                    r.symbol = new_name
                self._definitions[new_name] = refs
                count += len(refs)

                # Update _file_to_defs
                for r in refs:
                    if r.file_path in self._file_to_defs:
                        if old_name in self._file_to_defs[r.file_path]:
                            self._file_to_defs[r.file_path].discard(old_name)
                            self._file_to_defs[r.file_path].add(new_name)

            # References
            if old_name in self._references:
                refs = self._references.pop(old_name)
                for r in refs:
                    r.symbol = new_name
                self._references[new_name] = refs
                count += len(refs)

                # Update _file_to_calls
                for r in refs:
                    if r.file_path in self._file_to_calls:
                        if old_name in self._file_to_calls[r.file_path]:
                            self._file_to_calls[r.file_path].discard(old_name)
                            self._file_to_calls[r.file_path].add(new_name)

            # Update _file_to_symbols
            for file_path in list(self._file_to_symbols.keys()):
                symbols = self._file_to_symbols[file_path]
                if old_name in symbols:
                    symbols.discard(old_name)
                    symbols.add(new_name)

        return count

    def remap_file(self, old_path: str, new_path: str) -> int:
        """Update file_path in all internal indexes after a file rename.

        Instead of remove_file + re-index (which loses all symbol relationships),
        this does a fast remap of all paths pointing to the old file.

        Args:
            old_path: Old relative file path
            new_path: New relative file path

        Returns:
            Number of updated entries
        """
        old_norm = Path(old_path).resolve().as_posix()
        new_norm = Path(new_path).resolve().as_posix()

        if old_norm == new_norm:
            return 0

        count = 0
        with self._lock:
            # Update _file_to_symbols
            if old_norm in self._file_to_symbols:
                self._file_to_symbols[new_norm] = self._file_to_symbols.pop(old_norm)
                count += len(self._file_to_symbols[new_norm])

            # Update _file_to_defs
            if old_norm in self._file_to_defs:
                self._file_to_defs[new_norm] = self._file_to_defs.pop(old_norm)

            # Update _file_to_calls
            if old_norm in self._file_to_calls:
                self._file_to_calls[new_norm] = self._file_to_calls.pop(old_norm)

            # Update SymbolRef.file_path in _definitions
            for sym, refs in self._definitions.items():
                for ref in refs:
                    if ref.file_path == old_norm:
                        ref.file_path = new_norm
                        count += 1

            # Update SymbolRef.file_path in _references
            for sym, refs in self._references.items():
                for ref in refs:
                    if ref.file_path == old_norm:
                        ref.file_path = new_norm
                        count += 1

        logger.debug(f"♻️ SymbolIndex remap: {old_norm} -> {new_norm} ({count} entries)")
        return count

    def has_symbol(self, symbol_name: str) -> bool:
        """Quick existence check."""
        with self._lock:
            return symbol_name in self._definitions or symbol_name in self._references
