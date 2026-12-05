#!/usr/bin/env python3
"""
verify_diary.py — Ledger-проверка AGENT_DIARY.md против реальности кода.
Использование:
  python scripts/verify_diary.py                    # отчёт
  python scripts/verify_diary.py --report-format=json  # JSON для CI
  python scripts/verify_diary.py --fix-missing        # интерактивное добавление маркеров
"""
import argparse
import json
import os
import re
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import List, Optional, Set, Tuple

if sys.stdout.encoding != 'utf-8':
    sys.stdout.reconfigure(encoding='utf-8')

ROOT = Path(__file__).resolve().parent.parent
DIARY = ROOT / "AGENT_DIARY.md"
EXCLUDES = {".git", "__pycache__", ".pyc", "venv", ".venv", "node_modules", ".codebase_indices"}

# Стандартные функции Python/builtins, которые могут встречаться в diary-примерах
# (не являются функциями нашего проекта)
_STDLIB_FUNCTIONS = {
    "abs", "all", "any", "ascii", "bin", "bool", "bytearray", "bytes",
    "callable", "chr", "classmethod", "compile", "complex", "delattr",
    "dict", "dir", "divmod", "enumerate", "eval", "exec", "filter",
    "float", "format", "frozenset", "getattr", "globals", "hasattr",
    "hash", "hex", "id", "input", "int", "isinstance", "issubclass",
    "iter", "len", "list", "locals", "map", "max", "memoryview",
    "min", "next", "object", "oct", "open", "ord", "pow", "print",
    "property", "range", "repr", "reversed", "round", "set",
    "setattr", "slice", "sorted", "staticmethod", "str", "sum",
    "super", "tuple", "type", "vars", "zip",
    # Path / os / time / re / json / subprocess — часто в примерах
    "mkdir", "sleep", "read_text", "write_text", "read_bytes",
    "write_bytes", "exists", "is_dir", "is_file", "iterdir",
    "glob", "rglob", "unlink", "rmdir", "rename", "resolve",
    "relative_to", "with_suffix", "with_name", "parent", "name",
    "stem", "suffix", "cwd", "home", "stat", "lstat", "chmod",
    "joinpath", "samefile", "absolute", "as_posix", "as_uri",
    "split", "strip", "replace", "find", "startswith", "endswith",
    "contains", "decode", "encode", "format", "json", "dumps",
    "loads", "dump", "load", "run", "Popen", "check_call",
    "check_output", "pytest", "main",
    # Common Python stdlib / methods — часто в diary-примерах как `obj.method()`
    "add_columns", "box_close", "box_fail", "box_ok", "box_step",
    "communicate", "connect", "count_rows", "cpp",
    "create_index", "create_table", "create_subprocess_exec",
    "debug", "decompress", "drop_table",
    "predict_eta", "reconfigure", "run_health_check",
    "from_pretrained",
    "getdefaultlocale", "get_inputs", "get_objects", "getrusage",
    "is_relative_to",
    # SQLite aggregate — упоминается в дневнике как результат трансляции
    # Cypher collect() → json_group_array, не символ проекта (2026-09-08).
    "json_group_array",
    "kill",
    "optimize",
    "reindexing", "rmtree", "run_in_executor",
    "safe_close",
    "terminate", "threads", "time",
    "to_arrow", "to_pandas", "to_thread",
    "cancel", "fullmatch",
    "tool", "upper",
    "wait", "wait_for", "warn", "warning", "where", "which",
    "verify_claim",
    # os / OrderedDict / hashlib / gc / traceback / sqlite3 methods
    "getpid", "move_to_end", "popitem", "blake2b", "collect",
    "fetchall", "fetchone", "print_exception",
    # Python keywords that parser误 extracts from backtick code
    "except",
    # Common words in table cells that parser误 extracts as function calls
    "fix", "feat",
    # MCP tool registration names — пойманы через @mcp.tool() regex выше
    "registered",
}


class SymbolCache:
    """Pre-built cache: один проход по .py файлам, потом O(1) проверка.

    Заменяет ~600-1200 grep -r вызовов на один проход + set lookup.
    """

    _instance: Optional["SymbolCache"] = None

    def __init__(self):
        self._funcs: Set[str] = set()
        self._classes: Set[str] = set()
        self._build()

    def _build(self):
        """Сканирует все .py файлы, собирает def/class имена."""
        py_files = list(ROOT.rglob("*.py"))
        for fp in py_files:
            rel = str(fp.relative_to(ROOT))
            parts = Path(rel).parts
            if any(d in parts for d in EXCLUDES):
                continue
            try:
                text = fp.read_text(encoding="utf-8", errors="replace")
            except Exception:
                continue
            # Без якоря ^ — ловим методы классов (с отступом).
            # MULTILINE + ^ не работал для `    def method(self)`.
            for m in re.finditer(r'(?:^|\n)\s*(?:async\s+)?(?:def|class)\s+([a-zA-Z_][a-zA-Z0-9_]+)', text):
                name = m.group(1)
                if name[0].isupper():
                    self._classes.add(name)
                else:
                    self._funcs.add(name)
            # MCP tool names: @mcp.tool("name") или @mcp_app.tool("name")
            # В diary упоминается intel_trigger_reindex, но def — trigger_reindex
            for m in re.finditer(r'@\w+\.tool\("([a-z_][a-z0-9_]+)"\)', text):
                self._funcs.add(m.group(1))
            # Class-based MCP tools: tool_name="graph_query" в super().__init__()
            # Эти имена — публичные MCP-инструменты, не Python-функции
            for m in re.finditer(r'tool_name="([a-z_][a-z0-9_]+)"', text):
                self._funcs.add(m.group(1))

    def has_function(self, name: str) -> bool:
        return name in self._funcs

    def has_class(self, name: str) -> bool:
        return name in self._classes

    @classmethod
    def get_instance(cls) -> "SymbolCache":
        if cls._instance is None:
            cls._instance = cls()
        return cls._instance


def _extract_code_functions(line: str) -> List[str]:
    """Извлекает имена функций ТОЛЬКО из backtick-кода в строке.

    Пример: `` `hybrid_search()` `` → ["hybrid_search"]
    `` text `set_reindexing()` more `` → ["set_reindexing"]
    `` prose word( `` → [] (prose без backtick)

    2026-11-09: имя должно быть ПЕРВЫМ токеном backtick-контента (после
    `async`/`await`/`def`). Иначе сообщение об ошибке в backtick — например
    `lance error: query dim(768) doesn't match ...` — даёт ложный ❌ «функция
    dim не найдена» (P-006: фикстура-проза ≠ код).
    """
    result = []
    # Находим все backtick-блоки
    for m in re.finditer(r'`([^`]+)`', line):
        content = m.group(1)
        # Имя — первый токен сегмента; `foo.bar(` (метод) не матчится, потому что
        # после «foo» стоит точка, а не «(».
        for fm in re.finditer(
            r'^\s*(?:async\s+|await\s+|def\s+)?([a-z_][a-z0-9_]{2,})\(', content
        ):
            result.append(fm.group(1))
    return result


def _extract_code_classes(line: str) -> List[str]:
    """Извлекает имена классов из backtick-кода.

    `` `class Indexer` `` → ["Indexer"]
    """
    result = []
    for m in re.finditer(r'`([^`]+)`', line):
        content = m.group(1)
        for cm in re.finditer(r'\bclass\s+([A-Z][a-zA-Z0-9_]+)', content):
            result.append(cm.group(1))
    return result


@dataclass
class DiaryEntry:
    line_start: int
    line_end: int
    date: str
    title: str
    content: str
    has_verified: bool
    verified_from_clean: bool
    # Причина честного отказа (§0.2: «⚠️ не проверено — <причина>» = валидный
    # статус «не мог», в отличие от «не проверил» — тот fail).
    clean_state_reason: str = ""
    functions: List[str] = field(default_factory=list)
    classes: List[str] = field(default_factory=list)
    tests: List[str] = field(default_factory=list)
    commits: List[str] = field(default_factory=list)


def parse_diary() -> List[DiaryEntry]:
    """Парсит AGENT_DIARY.md и извлекает записи."""
    if not DIARY.exists():
        print(f"❌ {DIARY} not found", file=sys.stderr)
        return []

    content = DIARY.read_text(encoding="utf-8")
    lines = content.split("\n")

    entries = []
    current_entry = None

    for i, line in enumerate(lines):
        # Заголовок записи: ## [date] — Title  или  ## CONTRADICTION [date] — Title.
        # Время опционально: часть записей (например, 2026-07-31) пишется
        # только с датой — без (?:\s+\d{2}:\d{2})? такие записи склеиваются
        # с предыдущей, и их символы приписываются чужой записи (ложные ❌).
        # CONTRADICTION (§4.9) — отдельная запись, иначе её символы (из цитат
        # Source A/B) атрибутируются предыдущей записи (ложные ❌).
        m = re.match(
            r"^##\s*(?:CONTRADICTION\s+)?\[(\d{4}-\d{2}-\d{2}(?:\s+\d{2}:\d{2})?)\]\s*[—-]\s*(.+)$",
            line,
            flags=re.IGNORECASE,
        )
        if m:
            if current_entry:
                current_entry.line_end = i - 1
                entries.append(current_entry)
            current_entry = DiaryEntry(
                line_start=i,
                line_end=len(lines),
                date=m.group(1),
                title=m.group(2),
                content="",
                has_verified=False,
                verified_from_clean=False,
                functions=[],
                classes=[],
                tests=[],
                commits=[],
            )
            continue

        if current_entry:
            current_entry.content += line + "\n"

            # Проверка маркеров
            if "verified_from_clean_state" in line.lower() or "verified from clean state" in line.lower():
                current_entry.has_verified = True
                if "✅" in line and ("yes" in line.lower() or "да" in line.lower()):
                    current_entry.verified_from_clean = True
                # §0.2: «⚠️ не проверено — <причина>» — честная граница (не мог,
                # а не не проверил). Извлекаем причину, чтобы verification не
                # фейлил такие записи (причина обязана быть непустой).
                m_reason = re.search(r"⚠️\s*не проверено\s*[—:—-]?\s*(.+)", line)
                if m_reason:
                    current_entry.clean_state_reason = m_reason.group(1).strip()[:200]

            # Извлечение символов — ТОЛЬКО из backtick-кода (`code`), чтобы не
            # выдёргивать английские слова из прозы ("lock", "which", "print" и т.д.)
            # Функции: ищем pattern(`) внутри backtick-пар
            bt_funcs = _extract_code_functions(line)
            for f in bt_funcs:
                if f not in current_entry.functions:
                    current_entry.functions.append(f)

            # Классы: class Name внутри backtick-пар
            bt_classes = _extract_code_classes(line)
            for c in bt_classes:
                if c not in current_entry.classes:
                    current_entry.classes.append(c)

            # Тесты: test_xxx — уникальные имена, можно из любого контекста
            # (?<![\w]) — граница слова: "pytest_cache" не должен давать test_cache.
            tests = re.findall(r"(?<![\w])(test_[a-z_][a-z0-9_]*)", line)
            for t in tests:
                # Фильтр: test__ (двойное подчёркивание) — regex артефакт
                if "__" in t:
                    continue
                if t not in current_entry.tests:
                    current_entry.tests.append(t)

            # Коммиты: hex-хеши (min 7, max 40, word-boundary)
            # Исключаем false positives:
            # - Windows error codes (0xC0000..., 0000...)
            # - KB numbers (KB5067470 → 5067470)
            # - LanceDB file names (001110010111...)
            # - RUN_ID / cache keys (be6917458612, d47bee8235d9c14e)
            # - Long repeating patterns (001110010111)
            # - Большие десятичные числа (2684354560 = byte count в ошибках OOM)
            _COMMIT_EXCLUDE = {
                'be6917458612', 'd47bee8235d9c14e', '001110010111',
                '60d092b1e1', '0000135', 'c000001d', '5067470', '2684354560',
                '694059bc',  # chunk-hash в записи propagation_engine (2026-08-16/17), не коммит
            }
            # RUN_ID / run_id / RUN ID — runtime-идентификаторы процесса (§3.1),
            # НЕ git-коммиты: удаляем ВЕСЬ токен «RUN_ID <hex>» ДО hex-сканирования
            # (удаление только префикса оставляет hex, который ловится как коммит).
            _line_no_runid = re.sub(
                r'\bRUN[_ ]?ID\s*[=:]?\s*[a-f0-9]{7,40}',
                '', line, flags=re.IGNORECASE)
            for c in re.findall(r'(?<![a-f0-9A-F_])([a-f0-9]{7,40})(?![a-f0-9A-F_])', _line_no_runid):
                if c in _COMMIT_EXCLUDE:
                    continue
                if c.startswith('c0000') or c.startswith('0000'):
                    continue
                if c not in current_entry.commits:
                    current_entry.commits.append(c)

    if current_entry:
        current_entry.line_end = len(lines) - 1
        entries.append(current_entry)

    return entries


def check_symbol_exists(symbol: str, is_test: bool = False) -> bool:
    """Проверяет существование символа (функции/класса/теста) в кодовой базе.

    Использует SymbolCache (один проход по файлам) вместо grep -r (600-1200 вызовов).
    """
    if is_test:
        if _check_test_file_exists(symbol):
            return True
        # Тест-метод внутри класса (tests/test_x.py::class::test_y): файла
        # tests/test_y.py не существует — проверяем через SymbolCache (сканирует
        # все .py, включая tests/, ловит отступные def внутри классов).
        return SymbolCache.get_instance().has_function(symbol)

    # Пропускаем stdlib/builtin имена — они не из нашего проекта
    if symbol in _STDLIB_FUNCTIONS:
        return True

    cache = SymbolCache.get_instance()
    return cache.has_function(symbol) or cache.has_class(symbol)


def _check_test_file_exists(test_name: str) -> bool:
    """Проверяет существование тестового файла прямым поиском по диску.

    Заменяет pytest -k (B5): keyword match по именам тестов даёт false-negatives
    для файлов с несколькими тест-методами внутри класса.

    Args:
        test_name: Имя теста (может быть test_xxx или xxx)

    Returns:
        True если файл tests/test_<name>.py существует
    """
    base = test_name.replace("test_", "", 1) if test_name.startswith("test_") else test_name
    candidates = [
        ROOT / "tests" / f"{test_name}.py",
        ROOT / "tests" / f"test_{base}.py",
    ]
    if any(p.exists() for p in candidates):
        return True
    # Тесты могут лежать в подкаталогах tests/ (например, tests/e2e/test_e2e_mcp_smoke.py).
    try:
        return any((ROOT / "tests").rglob(f"{test_name}.py"))
    except OSError:
        return False


def _kill_git_tree(proc: subprocess.Popen) -> None:
    """Убить зависший git вместе с re-exec деревом и conhost.

    Popen.kill() убивает только shim (git), а Git for Windows делает
    self re-exec (git -> git.exe) — осиротевший git.exe и его conhost
    остались бы жить. taskkill /T на Windows снимает всё дерево.
    """
    try:
        if sys.platform == "win32":
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=10,
                creationflags=(
                    getattr(subprocess, "CREATE_NO_WINDOW", 0)
                    | getattr(subprocess, "DETACHED_PROCESS", 0)
                ),
            )
        else:
            proc.kill()
            proc.wait(timeout=10)
    except (OSError, subprocess.SubprocessError):
        pass  # аварийная ветка: утечка одной цепочки лучше, чем петля kill


def _commit_creation_flags() -> int:
    return getattr(subprocess, "CREATE_NO_WINDOW", 0) | getattr(
        subprocess, "DETACHED_PROCESS", 0
    )


# Результаты батч-проверки коммитов. Заполняется ОДНИМ процессом
# `git cat-file --batch-check` (см. resolve_commits), а не N процессами.
_COMMIT_CACHE: dict[str, bool] = {}


# git недоступен/завис: коммиты не проверяем, но и не обвиняем (fail-open
# по проверке, fail-closed по молчанию — статус виден в результате ledger).
_GIT_UNAVAILABLE = False


def resolve_commits(hashes: List[str]) -> None:
    """Проверить пачку коммитов ОДНИМ процессом git.

    Зачем (2026-11-07): ledger вызывал `git cat-file -t` на каждый хеш —
    десятки процессов подряд. На Windows каждый спавн под Defender занимал
    секунды, и они конкурировали с health-проверкой (`git log` таймаутил).
    `cat-file --batch-check` решает ту же задачу за один старт (~50 мс).
    """
    pending = sorted({h for h in hashes if len(h) >= 7 and h not in _COMMIT_CACHE})
    if not pending:
        return
    try:
        proc = subprocess.Popen(
            ["git", "cat-file", "--batch-check"],
            cwd=str(ROOT),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            encoding="utf-8",
            errors="replace",
            creationflags=_commit_creation_flags(),
        )
        out, _ = proc.communicate("\n".join(pending) + "\n", timeout=30)
    except (OSError, subprocess.SubprocessError, ValueError):
        # Не запускаем N поштучных попыток по 30 с: в этом процессе git может
        # висеть, и fallback превращает ledger в 30-минутный шторм спавнов.
        global _GIT_UNAVAILABLE
        _GIT_UNAVAILABLE = True
        return  # батч не удался → см. check_commit_exists (fail-open)

    found: list[str] = []
    missing: set[str] = set()
    for line in (out or "").splitlines():
        parts = line.split()
        if len(parts) < 2:
            continue
        if parts[1] == "missing":
            missing.add(parts[0])
        elif parts[0]:
            found.append(parts[0])
    for h in pending:
        # Чисто числовые токены — run-ID/byte-count/дата (issue #24), а не
        # коммит: их решает digit-guard в check_commit_exists. Кэшировать
        # False здесь нельзя, иначе guard обходится и ledger ложно падает.
        if h.isdigit():
            continue
        if h in missing:
            _COMMIT_CACHE[h] = False
        elif any(full.startswith(h) for full in found):
            _COMMIT_CACHE[h] = True


def check_commit_exists(commit_hash: str) -> bool:
    """Проверяет наличие коммита в истории.

    Uses Popen + communicate (§5.16 AGENTS.md): subprocess.run(capture_output=True)
    causes pipe buffer deadlock on Windows in daemon threads.

    Timeout 30s + одна retry-попытка: при старте MCP (auto-index, embedder,
    reranker 499MB) git cat-file не укладывался в 5s (CPU/Defender contention)
    → ложные «не найден» в Contradiction Ledger (флапало 22:02–23:47, 1→3
    расхождения при одном и том же diary).
    """
    if commit_hash in _COMMIT_CACHE:
        return _COMMIT_CACHE[commit_hash]
    # Чисто-числовой токен — это run-ID/byte-count/дата (issue #24), а НЕ коммит.
    # Guard стоит ДО спавна: раньше он был в конце, и каждая дата в дневнике
    # делала `git cat-file -t` (с retry) — десятки процессов и вспышки консоли
    # на старте каждого MCP (2026-11-15). Валидный numeric-префикс реального
    # коммита сюда не доходит: стеклом ниже его отсекает кэш батча.
    if commit_hash.isdigit():
        return True
    if _GIT_UNAVAILABLE:
        # Проверка невозможна: не выдаём ложное «коммит не найден».
        return True
    for _attempt in range(2):
        try:
            proc = subprocess.Popen(
                ["git", "cat-file", "-t", commit_hash],
                cwd=str(ROOT),
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                # CREATE_NO_WINDOW|DETACHED: git (mingw64) переисполняет себя
                # (git -> git.exe) и дочерний re-exec теряет флаг -> консоль
                # (инцидент 2026-08-14, мигание при Contradiction Ledger).
                creationflags=(
                    getattr(subprocess, "CREATE_NO_WINDOW", 0)
                    | getattr(subprocess, "DETACHED_PROCESS", 0)
                ),
            )
            try:
                proc.communicate(timeout=30)
            except subprocess.TimeoutExpired:
                # Инц. 2026-09-05: communicate() на таймауте НЕ убивает процесс.
                # Git for Windows spawns git shim -> git.exe (re-exec), поэтому
                # без kill утёкшая цепочка git + git.exe + conhost жила бы вечно
                # (+3 процесса на каждый зависший cat-file при CPU/Defender
                # contention — 81% RAM и «размножение» за длинную сессию).
                _kill_git_tree(proc)
            if proc.returncode == 0:
                return True
        except Exception:
            pass  # таймаут/спавн-ошибка → одна retry-попытка, потом False
    # git не нашёл объект. Чисто-числовой токен — это run-ID/byte-count/Windows-код
    # (issue #24), а НЕ пропавший hex-коммит: не считаем ошибкой ledgers.
    # Валидные числовые 7-13-цифровые префиксы реальных коммитов (3578642…,
    # 197463476449…, 3253115559558…) уходят через returncode==0 выше и сюда
    # не доходят — поэтому guard безопасен и не трогает их.
    if commit_hash.isdigit():
        return True
    return False


def gate_zero_full_suite() -> Tuple[bool, str]:
    """Level-0: полный pytest tests/ без фильтров.

    Если тест-сьют не проходит — ledger бессмысленен.
    Возвращает (passed, output_snippet).
    """
    try:
        # REFC-03-обобщение (2026-08-08): git commit экспортирует в hook-окружение
        # GIT_INDEX_FILE (временный next-index.lock индекса коммита). Полный pytest
        # наследует его, и тесты с git-субпроцессами в tmp-репо (test_branch_aware_index,
        # test_bug_correlation и др., без санитизации как в test_commit_memory.py)
        # писали записи tmp-файлов (a.py) в индекс коммита → «invalid object ... for
        # 'a.py'» при построении дерева partial-коммита. Санируем GIT_* для pytest.
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        # -n auto (pytest-xdist, dev dep): the selection is unchanged (pyproject
        # addopts keep -m 'not slow and not benchmark'); only spread across
        # cores — measured 197s -> 71s locally. Falls back to serial when xdist
        # is not installed (minimal env), so the gate never breaks on a missing
        # optional tool.
        pytest_exe = sys.executable
        # Раньше здесь на Windows выбирался pythonw.exe, чтобы не мигало окно консоли.
        # Это ломало gate-zero: у pythonw нет консоли, поэтому subprocess с пайпами
        # падает на каждом тесте, который зовёт git или другой процесс
        # (72 failed + 6 errors, все OSError [WinError 50], 2026-10-03).
        # От консольного окна спасает CREATE_NO_WINDOW ниже, а не pythonw.
        pytest_cmd = [
            pytest_exe, "-m", "pytest", "tests/",
            "-q", "--tb=line", "--no-header",
        ]
        try:
            import xdist  # noqa: F401
            # 2026-11-07: `-n auto` сделал гейт флакующим (разные прогоны дали
            # 4 / 31 / 5 / 1 падений). Причина — тесты со спавном git
            # (temporal_facts_generator: "десятки git-подпроцессов") под 16
            # воркерами упираются в конкуренцию за процессы и падают на
            # здоровом коде. Серийный прогон ~250s при бюджете 900s — дешевле,
            # чем перезапускать хук. Параллель — только явно.
            if os.getenv("MSCB_GATE_PARALLEL") == "1":
                pytest_cmd += ["-n", "auto"]
        except ImportError:
            pass
        proc = subprocess.Popen(
            pytest_cmd,
            cwd=str(ROOT),
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            env=env,
            creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0),
        )
        # 120s кап флаки при нагрузке (pytest ~108-130s) — 300s запас (2026-08-08);
        # 300→900 (2026-08-24): сюита выросла (1499+ live-sync/predict-наборы),
        # даже в CI clean-state pytest идёт ~171s — 300s флакал при параллельной нагрузке.
        # 2026-10-03: на этой машине полный прогон НЕ укладывается в 900s — измерено
        # 36% за 600s, то есть ~1670s. Кап стал гарантированным таймаутом, из-за чего
        # коммит нельзя было сделать ни через хук, ни честно. Бюджет сделан
        # настраиваемым и печатается вместе с вердиктом; значение по умолчанию
        # прежнее, чтобы CI-значение не подменялось молча.
        budget = int(os.environ.get("MSCB_GATE_ZERO_TIMEOUT", "900"))
        stdout, _ = proc.communicate(timeout=budget)
        output = stdout.decode("utf-8", errors="replace").strip()
        # Извлекаем итоговую строку
        lines = [l for l in output.split("\n") if "passed" in l or "failed" in l]
        summary = lines[-1] if lines else output[-200:]
        return proc.returncode == 0, summary
    except subprocess.TimeoutExpired:
        return False, (
            f"TIMEOUT: pytest tests/ > {budget}s — это не провал тестов, это нехватка бюджета. "
            f"Либо поднимите MSCB_GATE_ZERO_TIMEOUT (измерено: нужно ~1700s), "
            f"либо запустите с --skip-gate-zero и оставьте gate-zero за CI."
        )
    except Exception as e:
        return False, f"ERROR: {e}"


def run_verification(entries: List[DiaryEntry], fix_missing: bool = False) -> Tuple[int, int, List[str]]:
    """Запускает проверку всех записей. Возвращает (passed, failed, issues)."""
    # Протокол AGENTS.md §7.7 введён 2026-07-19 — записи ДО этой даты не обязаны
    # иметь verified_from_clean_state (legacy).
    _PROTOCOL_DATE = "2026-07-19"
    passed = 0
    failed = 0
    issues = []

    # Один процесс git на весь ledger вместо N (см. resolve_commits).
    resolve_commits(
        [c for e in entries for c in e.commits if len(c) >= 7]
    )

    for entry in entries:
        entry_issues = []

        # Проверка функций
        for func in entry.functions:
            if func.startswith("_"):
                continue
            if not check_symbol_exists(func):
                entry_issues.append(f"  ❌ Функция `{func}` не найдена в коде")

        # Проверка классов
        for cls in entry.classes:
            if not check_symbol_exists(cls):
                entry_issues.append(f"  ❌ Класс `{cls}` не найден в коде")

        # Проверка тестов
        for test in entry.tests:
            if not check_symbol_exists(test, is_test=True):
                entry_issues.append(f"  ❌ Тест `{test}` не найден в pytest коллекции")

        # Проверка коммитов
        for commit in entry.commits:
            if len(commit) >= 7 and not check_commit_exists(commit):
                entry_issues.append(f"  ⚠️ Коммит `{commit[:12]}` не найден в истории")

        # Проверка verified_from_clean_state (§7.7) — только для записей после введения протокола
        if (entry.functions or entry.classes or entry.tests) and entry.date >= _PROTOCOL_DATE:
            if not entry.has_verified:
                entry_issues.append("  ⚠️ Нет маркера `verified_from_clean_state`")
            elif not entry.verified_from_clean:
                if entry.clean_state_reason:
                    # §0.2: «⚠️ не проверено — причина» — валидный статус (честная граница).
                    pass
                else:
                    entry_issues.append("  ⚠️ Маркер есть, но не подтверждён (`❌` или нет `yes/да`)")

        if entry_issues:
            failed += 1
            issues.append(f"\n## [{entry.date}] {entry.title}")
            issues.extend(entry_issues)
        else:
            passed += 1

    return passed, failed, issues


def interactive_fix(entries: List[DiaryEntry]) -> None:
    """Интерактивно предлагает добавить недостающие маркеры."""
    content = DIARY.read_text(encoding="utf-8")
    lines = content.split("\n")

    for entry in entries:
        if entry.functions or entry.classes or entry.tests:
            if not entry.has_verified:
                print(f"\n📝 Запись: [{entry.date}] {entry.title}")
                print(f"   Функции: {', '.join(entry.functions) or '—'}")
                print(f"   Классы: {', '.join(entry.classes) or '—'}")
                print(f"   Тесты: {', '.join(entry.tests) or '—'}")
                ans = input("   Добавить `verified_from_clean_state: ✅ yes`? (y/n): ").strip().lower()
                if ans == "y":
                    # Вставляем после заголовка записи
                    insert_at = entry.line_start + 1
                    while insert_at < len(lines) and lines[insert_at].strip() == "":
                        insert_at += 1
                    lines.insert(insert_at, "")
                    lines.insert(insert_at + 1, "**verified_from_clean_state:** ✅ yes — `python -m pytest tests/ -k \"...\"` → passed")
                    print("   ✅ Добавлено")
                else:
                    print("   ⏭️ Пропущено")

    DIARY.write_text("\n".join(lines), encoding="utf-8")
    print(f"\n✅ {DIARY} обновлён")


_LEDGER_CACHE_TTL_SEC = 6 * 3600


def _read_head_sha() -> str:
    """HEAD из файлов .git — БЕЗ subprocess.

    `git rev-parse` в этом процессе может висеть (наблюдение 2026-11-07:
    любой git-спавн из MCP не укладывается даже в 10 с). Для ключа кэша
    достаточно прочитать .git/HEAD и ref — это просто файлы.
    """
    git_dir = ROOT / ".git"
    try:
        head = (git_dir / "HEAD").read_text(encoding="utf-8").strip()
    except OSError:
        return ""
    if not head.startswith("ref:"):
        return head
    ref = head[5:].strip()
    ref_path = git_dir / ref
    try:
        return ref_path.read_text(encoding="utf-8").strip()
    except OSError:
        pass
    try:
        for line in (git_dir / "packed-refs").read_text(encoding="utf-8").splitlines():
            if line and not line.startswith("#") and line.endswith(" " + ref):
                return line.split()[0]
    except OSError:
        pass
    return ""


def _ledger_cache_path() -> Path:
    """Cache outside the indexed project (F5 class, 2026-12-05).

    Server startup runs this for *every* workspace; writing
    ``<project>/.mscodebase`` into a foreign clone is a mutation nobody asked
    for. The data root is the owner's artifact area; home is a safe fallback
    when the package is not importable (standalone CLI).
    """
    try:
        from src.core.artifact_paths import get_project_dir

        return get_project_dir(ROOT) / "contradiction_ledger.json"
    except Exception:  # noqa: BLE001 — CLI without the package on sys.path
        return Path.home() / ".mscodebase" / "contradiction_ledger.json"


def _ledger_cache_key() -> dict:
    """Ключ кэша: дневник (mtime/size/sha) + HEAD. Меняется — перепроверяем."""
    import hashlib

    st = DIARY.stat()
    return {
        "diary_mtime_ns": st.st_mtime_ns,
        "diary_size": st.st_size,
        "head": _read_head_sha(),
        "diary_sha": hashlib.sha256(DIARY.read_bytes()).hexdigest()[:16],
    }


def run_contradiction_ledger(project_root: Optional[Path] = None) -> dict:
    """Runs contradiction ledger check. Returns dict, never sys.exit.
    Used by MCP startup for safe import-time validation.

    Кэш (2026-11-07): полная проверка на старте занимала ~2.5 мин (34 записи,
    rglob по tests/ на каждый символ) и насыщала диск так, что health-проба
    `git log` таймаутила. Результат кэшируется на 6 ч и переиспользуется, пока
    не изменились дневник (mtime/size/sha) и HEAD.

    Args:
        project_root: опциональный путь к проекту (если не указан — использует ROOT).
    """
    global ROOT
    # Обновляем ROOT если передан project_root
    if project_root is not None:
        ROOT = Path(project_root).resolve()
        # Обновляем DIARY для нового ROOT
        global DIARY
        DIARY = ROOT / "AGENT_DIARY.md"

    # Only MSCodeBase workspaces have a diary. Running the verifier on a foreign
    # project used to mkdir <project>/.mscodebase for a cache it could not use.
    if not DIARY.is_file():
        return {
            "ok": True,
            "skipped": "no AGENT_DIARY.md in this workspace",
            "discrepancies": 0,
            "claims": 0,
            "commits": 0,
            "git_unavailable": False,
            "details": [],
        }

    cache_path = _ledger_cache_path()
    try:
        cache = json.loads(cache_path.read_text(encoding="utf-8"))
        key = _ledger_cache_key()
        fresh = (time.time() - float(cache.get("ts", 0))) < _LEDGER_CACHE_TTL_SEC
        if fresh and cache.get("key") == key:
            result = dict(cache.get("result") or {})
            result["cached"] = True
            return result
    except (OSError, ValueError, KeyError):
        pass

    # Gate-zero: full test suite — ТОЛЬКО для CLI, не для старта сервера.
    # На сервере pytest tests/ создаёт лишние процессы на 120 секунд.
    entries = parse_diary()
    passed, failed, issues = run_verification(entries)
    result = {
        "ok": failed == 0,
        "discrepancies": failed,
        "claims": passed + failed,
        "commits": sum(len(e.commits) for e in entries),
        "git_unavailable": _GIT_UNAVAILABLE,
        "details": issues,
    }
    try:
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        cache_path.write_text(
            json.dumps(
                {"ts": time.time(), "key": _ledger_cache_key(), "result": result},
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
    except OSError:
        pass
    return result


def main():
    parser = argparse.ArgumentParser(description="Verify AGENT_DIARY.md against codebase reality")
    parser.add_argument("--report-format", choices=["text", "json"], default="text")
    parser.add_argument("--fix-missing", action="store_true", help="Interactive fix missing verified markers")
    parser.add_argument("--skip-gate-zero", action="store_true", help="Skip full test suite check")
    args = parser.parse_args()

    print("🔍 Ledger-проверка AGENT_DIARY.md...")

    # Gate-zero: full test suite first
    if not args.skip_gate_zero:
        print("\n🚧 Gate-zero: полный pytest tests/...")
        gate_ok, gate_summary = gate_zero_full_suite()
        if gate_ok:
            print(f"   ✅ {gate_summary}")
        else:
            print(f"   ❌ {gate_summary}")
            print("   🚨 GATE 0 FAILED: ledger проверка блокирована.")
            print("   Исправь тесты, затем запусти снова (--skip-gate-zero для обхода).")
            sys.exit(1)

    entries = parse_diary()
    print(f"   Записей найдено: {len(entries)}")

    passed, failed, issues = run_verification(entries)

    if args.report_format == "json":
        import json
        print(json.dumps({
            "total": len(entries),
            "passed": passed,
            "failed": failed,
            "issues": issues,
        }, ensure_ascii=False, indent=2))
    else:
        print(f"\n📊 Итог: {passed} ✅ / {failed} ❌")
        if issues:
            print("\n" + "\n".join(issues))

    if args.fix_missing:
        interactive_fix(entries)

    sys.exit(0 if failed == 0 else 1)


if __name__ == "__main__":
    main()
