# KNOWN ISSUES — MSCodeBase Intelligence

> Синхронизируется из `AGENT_DIARY.md` при каждом [🏁 ИТОГ].
> Формат: дата | что было | статус | fix

---

## 2026-12-09 — аудит «инструкция/данные»: 3 канала закрыты — 🟡

Пробы: `experiments/instruction-data-audit-2026-12-09/`, ADR-0010.
Исправлено (тест краснеет на мутации guard'а): **F-4** Cypher-backtick уходил в
`SELECT` (читался `sqlite_master`) → allowlist имён модели; **F-2** remote
поднимался на `0.0.0.0` без токена → loopback по умолчанию, не-loopback без
токена `SystemExit(2)`, insecure только по `MSCODEBASE_ALLOW_INSECURE_REMOTE=1`;
**F-5** `/ws/sync` принимал `abs_path` вне корня → путь сверяется с корнем из
`hello`.
Отложено: **F-6** «проиндексированный» корень расширяется агентом через
`index_project_dir` (разделить читаемый/индексируемый наборы); **F-7**
`enable_dns_rebinding_protection=False` (включать при токене); **C8** запись по
путям из индекса без валидации (P3); **F-1/F-3** FTS5 in-memory: структура
запроса управляема, обхода выдачи нет; кавычка обнуляет тир.

---

## 2026-12-05 — e2e-аудит: исправлено, остаточные риски — 🟡

Исправлены F1 (пустой graph при hash-skip), F2 (очередь не стартовала,
`scan_changes` вечно queued; неверный совет восстановления), F1b
(`bootstrap_pipeline` висел 600 с), F3 (grep-fallback на каждый нулевой
результат), F5 (запись `docs/generated` и `.mscodebase` в чужой проект), F6
(`callers`, `primary`), утечка ref-count в `embedder_lease`. Детали и сырьё:
`experiments/e2e-audit-2026-12-05/REPORT.md`, ADR-0009.

Открытые остатки (не блокеры релиза):
- Таймаут задачи (`scan_changes` и др.) освобождает клиента, но поток не
  убивается: работа может завершиться уже после статуса `failed`. Нужен
  cooperative cancel или отдельный процесс для тяжёлых сканов.
- `bootstrap_pipeline` по явному вызову исполняет pytest-код проекта;
  для чужого/недоверенного корпуса это исполнение кода. Политика opt-in для
  foreign bootstrap не введена.
- `investigate` на естественно-языковой вопрос «почему…» может вернуть
  `caveat` с соседними файлами вместо причины (замер 2026-12-05: вопрос про
  `symbol_index_count` → `error_results.py`, не `indexer.py`). Он не выдаёт это
  за ответ, но для точной причины нужен identifier-поиск + чтение файла.
- JS/TS `const x = (...) => ...` не попадает в symbol-слой (FTS его находит).
  Проверено на `got`: `getMessageSignature` есть в `documentation/examples`,
  `search_code` находит, `get_symbol_info` — нет.
- `core`-профиль скрывает 56 инструментов из `tools/list` (они вызываемы по
  имени и видны в `tool_help`); это осознанный дизайн, но MCP-хост без
  `tool_help` их не обнаружит.
- Индекс чанков по умолчанию лежит в `<project>/.mscodebase/chunks.db`
  (owner-approved); для read-only корпуса нужен `MSCODEBASE_CHUNKS_DB`,
  иначе чужой проект получает каталог индекса.

---
## 2026-12-03 - Аудит MCP: 24 клетки, 9 красных тестов, 8 фиксов

- **Что проверили:** инструменты `mscodebase-intelligence` рантаймом (настоящий MCP-клиент,
  N=2 и N=8 на одноразовых каталогах), data root, lock-файлы, логи, git-канал, границы проекта.
- **Нашли (закрыто):** запись мимо `.write_lock`; `execute_script` включён и вызываем;
  `read_live_file` читает любой файл; `intel_reset_index` удаляет без lock; ghost-чанки после
  удаления; чужой `project_root` у dev-тулов; гонка `crash.json`; секреты из `get_logs`;
  git-канал на 313 коммитов назад.
- **Fix:** `ensure_write_permission` на всех путях записи; `remove_file_from_index`;
  `require_active_project`; fail-closed чтение; атомарный crash.json; redact логов; `is_stale`.
- **Guard:** 9/9 интеграционных сценариев, 8 новых тестов в `tests/`, реестр P-093/094/097-100.
- **Осталось (осознанно, не блокеры):** P2-3 хранение/GC, P2-5 наблюдаемость;
  watcher-удаление.
- **Закрыто в PR `fix/search-quality`:** P2-1 (частотный фильтр идентификаторов:
  `gate` 760 чанков не спорит с `precommit`); P2-2 (`docs/research/**`,
  `archive/**`, `experiments/**` — не call sites; попутно diff нормализует путь);
  P2-7 (identifier-shaped запрос с дефисом не уходит в docs-only). Каждый фикс
  с тестом и мутацией; живой probe: топ-1 `tools/verification/gates.py`.
- **Остаточные риски границ:** allowlist чтения = активный/проиндексированный корень, а
  `set_project`/`index_project_dir` может расширить набор — это ограждение, не авторизация
  (записано в `docs/*/SECURITY.md`); `switch_db`/`reset_connection` не перепривязывают
  `_db_lock` к новому пути (достижимо только через уже гейтнутые пути); `Path.resolve()`
  на UNC — сетевой вызов до проверки границы.
- **Открыто (red-team 2026-12-04, вне этого PR):** архивный фильтр стоит в
  `build_call_graph`/`get_call_chain`/`get_architectural_diff`/`_hybrid_call_chain`,
  но не в `find_references` и `find_all_references` (через него rename пишет
  файлы): `docs/research/**` может попасть в `meta["callers"]` поиска и быть
  переименован. Также `graph_query(query_type="deps")` читает
  `"callers"`, а адаптер отдаёт `callers_chain` — зависимости всегда пусты.
  Оба дефекта предсуществующие; чинить отдельным PR, чтобы не расширять этот.
- **Остаточный риск archive-фильтра:** с `project_root` фильтр якорится на
  верхнеуровневые `docs/research`, `docs/archive`, `archive`, `experiments`,
  `scripts`, поэтому `src/archive/**` и `tools/scripts/**` — обычный код. Без
  root (legacy `SymbolIndex` без `index_project`, адаптеры, созданные вне DI)
  остаётся сегментный fallback: код/проект под таким каталогом потеряет
  callers. DI-адаптер корень передаёт. Неканонический путь с `..` выше корня
  диска не классифицируется (fail-open: файл остаётся caller'ом); живые пути
  приходят из `Path.resolve()`.
- **Закрыто в PR `fix/mcp-residuals`:** P-102 (lock не отпускается во время wipe;
  `recreate_table_physical` удаляет содержимое, сохраняя `.write_lock`; `intel_reset_index`
  идёт тем же путём); P-103 (`CommitMemory.ensure_fresh()` во всех потребителях, а не только
  в `get_commit_history`); FTS5-удаление пробрасывает ошибку (сообщается как «частично»);
  `graph_path` может указывать только на `.db/.sqlite/.sqlite3`; UNC `gitdir:` и `commondir`
  игнорируются на Windows; junction/symlink при очистке БД и legacy-каталогов удаляется как
  ссылка, а не рекурсивно (P-105).

- **P-106 (review #8):** reflog-токен у второго потребителя — `layer.py:intel_auto_collect_adrs`
  (авто-старт MCP) теперь проверяет SHA строго, как `CommitMemory`; `--` в argv;
  фальсификаторы на путь и argv (ловушка-объект + шпион) краснеют при снятии guard'а;
  bulk-таймаут убивает процесс; репозитории `--object-format=sha256` (64 hex) больше
  не дают вечно пустую историю.

- **Review #9 (блокер FTS5):** три `except: pass` в `fts5_index.py` оставляли
  FTS-строки при удалённой metadata — файл «удалён», но находился поиском;
  теперь одна транзакция, `rollback` + проброс, reindex не добавляет после
  сбоя удаления; вложенный junction удаляется как ссылка (`remove_tree_no_follow`).
- **Уточнение критерия:** `fetch_commits` делает постоянное число вызовов
  `git log` (bulk-имена + packed-метаданные), а не по одному на коммит/хеш.

- **Review #10 (red-team):** add-сбой после удаления теперь пробрасывается
  (`fts5_mixin`), тест отката проверяет `chunks`, post-resolve UNC имеет
  тест с подменой `Path.resolve`, `db_root`-junction — fail-closed (сброс отклоняется, lock↔путь не рвётся).

## 2026-11-18 — аудит ответов на чужом корпусе: 6 дефектов, 5 закрыто, 1 открыт

- **Как проверяли:** 5 вопросов к `engraphis` через MCP, каждый ответ сверен с
  исходниками на диске (не через индекс) — отчёт `audit_engraphis_2026_11_18.md`.
- **Найдено:** `get_symbol_info("intent_recall")` — «1 defs, 3 callers», реально
  3 определения и 4 вызова (вызов из `scripts/` отбрасывался молча); «15 callers» —
  это `min(total, 15)` без глубины (у `recall` 233); `_DESTRUCTIVE_PATTERNS`
  (переменная) — «0 callers», читается как «не используется»; `reweight` —
  «10 definitions» из подстрочного поиска при нуле точных; `investigate` выдавал
  4 строки `RecallEngine — name match` по чанкам методов (`// Context:`) и
   `SYMBOLS:`-шапке (54% чанков выборки совпадают только по шапке);
  `graph_query(action="related", target="intent_recall")` — `✅ Completed … []`.
- **Fix:** все одноимённые узлы в `definition` (первый — выбор ранжирования,
  остальные перечисляются как AMBIGUOUS); прямые/транзитивные счётчики раздельно
  и «скрыто N из scripts/»; для не-вызываемых видов — «граф вызовов не применим»;
  подстрочные совпадения — «похожие имена», не определения; канал `name` строит
  строку по определению (`symbol_name == variant`), контекст — ≤2 и только если
  определения нет; `related` валидирует файл и называет ожидаемый вид.
- **Замер после:** `intent_recall` → 3 defs + AMBIGUOUS + «скрыто 1»;
  `_DESTRUCTIVE_PATTERNS` → «не применимо»; `reweight` → «точного нет, похожие»;
  `investigate` → `verdict: answer`, `engraphis/engines/recall.py:77`;
  `related` → `VALIDATION_FAILED`. Символьные вызовы — 50 мс.
- **Guard:** `tests/test_symbol_info_honesty.py` (10), `tests/test_evidence_body_match.py`
  (9), мутации M67–M74 (M69 — контроль, зелёный намеренно).
- **Открыто 🟡:** один `impact:IndexError` (`graph.py:1080`, `row[neighbor_col]`,
  «tuple index out of range») после фиксов не воспроизводится; канал теперь
  изолирует имена, логирует трейсбек и имя символа, а не только класс ошибки.
- **Атака на фикс (закрыто в этом же PR):** `no.such.symbol` отвечал пятью
  определениями — `_find_nodes_flexible` для dotted-запроса добавляет узлы по
  голому хвосту («symbol»), и они попадали в `definition`. Теперь определения —
  только точное имя или суффикс «`.query`»; хвост остаётся для поиска вызовов.
  Guard: `test_dotted_unknown_name_is_not_resolved_by_its_tail`, мутация M74.
- **Закрыто замером (было 🟡):** 22.6 с на первом `get_symbol_info` не
  воспроизвелось. Один и тот же probe на дереве ДО фикса (`25648b3`) и на текущем:
  1224 мс против 1128 мс на том же запросе, тёплые — 40 мс; холодный старт сервера:
  initialize 3.4 с, health 2.7 с, первый поиск 0.7 с, первый `get_symbol_info`
  284 мс. Причина наблюдения — параллельная нагрузка (в той же сессии шёл полный
  suite), а не код. Тот же probe заодно подтвердил фиксы: `no.such.symbol` до —
  «1 defs, 15 callers» с определением из хвоста, после — `not found`; callees у
  `intent_recall` до — 10 (срез), после — 23.

## 2026-11-15 — CI не проверяет откатную линию mcp 1.x; лог профиля врёт про `-35` — 🟡

- **CI:** workflow ставит зависимости из lock (`mcp==2.3.0`), поэтому линия 1.x
  проверяется только вручную (`PYTHONPATH=<repo> pytest tests/ -q`). Регресс
  именно на 1.x (например, чтение `isError` вместо `is_error`) CI не поймает.
  **Fix-кандидат:** отдельная job с `mcp>=1.28,<2` или отказ от 1.x после
  стабилизации 2.3 (тогда удалить шим `mcp.server.fastmcp` в `tests/conftest.py`).
- **`_apply_tool_profile`** (`src/mcp/server_tools.py:90-100`) логирует
  `Tool profile=core: -35 видимых, 52 скрыто`: `len(tools) - len(hidden)`
  считается ПОСЛЕ `mcp.remove_tool(...)`, а оба имени ссылаются на один словарь
  `_tools`. Поведение корректное (17 инструментов), врёт только лог.

---


## 2026-12-05 — ревью/red-team фикс-сета: 2 закрыто, остальное в отдельные PR

**Закрыто в этом дереве:**
- **P-107 (рецидив F5):** read-пути `get_symbol_chunk/get_file_head/get_chunk_near_line/
  all_records` вызывали `_ensure_conn()` без `is_file()` и создавали `.mscodebase/chunks.db`
  в чужом проекте; `MSCODEBASE_CHUNKS_DB` обходил system-root guard. Guard: 10 read-методов
  в `test_chunk_store_readonly.py`, мутация краснеет.
- **P-108:** `finally` таймаута обнулял `task.args/kwargs`, а late-поток executora
  читал живые поля → задача выполнялась с пустыми аргументами; `submit_sync` вне
  event loop оставлял её в `queued`. Guard: снапшок по значению + отказ без loop.

**Закрыто в раундах 2–3:**
- Убран двойной exact-boost (×10000); идемпотентность в `_boost_exact_name_matches`.
- `trigger_async_reindex` считает активными `pending/queued/running`; инцидентный
  grep подавлен и на здоровом dense-индексе; `timeout_sec=0` не подменяется.
- Общий `_reindex_trigger_lock` на обе ветви `trigger_reindex` и на
  `intel_reset_index` (иначе инкремент во время очистки full и reset под живым
  джобом стирали таблицу). System-root guard распространён на
  `MSCODEBASE_DATA_DIR`/`BASE_INDEX_DIR`. Guard: 3 новых теста.

**Смоук всех 69 инструментов (2026-12-06):** вызваны 69/69, `ok=67`, `isError=2`,
`timeout=0`, `error=0`. Оба isError — не сбой протокола:
- `detect_communities` — осознанный отказ: Leiden требует copyleft-зависимости;
  политика репозитория запрещает её без подтверждения владельца.
- `generate_chunk_summaries` — ⏳ ограничение: читает только LanceDB-таблицу и
  при `MSCODEBASE_DENSE_OFF=true` (режим по умолчанию) отвечает «Database is empty»,
  хотя чанки есть в SQLite. Нужна честная диагностика или поддержка текстового слоя.
- Профиль `core` листит 13 инструментов из 69; остальные 56 вызываются по имени
  (detailed в `tool_help`) — при записи смоука это учитывать.

**Открыто (вне скоупа этого PR, по матрице red-team 104 клетки):**
- Точность: qualified vs bare в graph-stage, Unicode-NFD, версии чанков/графа,
  JS `const x = (…) => …`, дубли spelling в hydrate-пути (`engine.py:2256-2263,2312-2346`).
- Запись: `get_project_dir` делает `shutil.move` из чужого `.codebase/graph.db`;
  `MSCODEBASE_AUTODOC=1` — процессный флаг на все окна (`auto_doc_updater.py:57-64`).
- Concurrency: dedup в `submit()` без лока; unbounded `Queue`; cooperative cancel
  не реализован. (`timeout_sec=0` больше НЕ подменяется на 300 с — закрыто в
  этом PR, `test_explicit_zero_timeout_is_not_replaced_by_default`.)
- Индекс: пост-условие не ловит `get_symbol_count() == -1`, парсер без `_ast_symbols`,
  `save_symbol_index() == False`; `get_symbol_info/graph_query` не имеют гварда на reindex.
- Воспроизведение requires live multi-window/proxy прогон: симлинки/junction, ENOSPC,
  дочерние llama-процессы, CRASH между parse и save. Помечено `⏳ untested`, не ✅.

---

## 2026-12-12 — P-109 — соседний профиль проходил вместо HOME

- **Закрыто:** `is_forbidden_root` проверял только точное совпадение с контейнером
  профилей; `C:/Users/<public>`, `home-parent/other` принимались как WS `hello` root и как
  путь для `MSCODEBASE_DATA_DIR`/`MSCODEBASE_CHUNKS_DB`/`PROJECT_PATH`. Через
  `hello`+`change` текст извне попадал в общий LiveBuffer, а `_ensure_project`
  создавал `.mscodebase` в чужом профиле. Guard: direct children `home().parent`
  в одном chokepoint; все 7 call-site'ов получают правило. `~/projects/x` и свой `%TEMP%`
  не тронуты. ADR-0010 дополнен, план отката — удаление ветки guard'а.
- **Полное закрытие класса:** нормализация `\\?\`/`\\.\` перед resolve, запрет любого
  пути под профильным контейнером вне home, явные `/home`/`/Users` при home под
  корнем ФС, fail-closed при ошибке вычисления границы, `SystemArtifacts` delegates
  в общий guard (5 call-site'ов). Тесты: device, deep-path, POSIX root, registry
  registration; 4 мутации красные.
- **UNC закрыт:** `\\host\share` и `\\?\UNC\...` отклоняются в `is_forbidden_root`;
  `grep_code` тоже проверяет root через общий guard. Fail-closed распространён на
  `_forbidden_exact_roots()` (RuntimeError/OSError → True), добавлен тест.
- **Волна 4:** граница home/profile закрепляется на первом использовании процесса
  (`_profile_boundary`), сдвиг `USERPROFILE` после старта не меняет список чужих
  профилей; `LiveBuffer.update(..., canonical=True)` не делает второй resolve;
  `hello.dirty` и `change` кладут канонический ключ. UNC проверяется и по результату
  `resolve()` — варианты `\\?\unc\`, `\\.\UNC\`, `//server/share` отклоняются.
- **Волна 5/6:** все env-оверрайды (`MSCODEBASE_DATA_DIR`, `BASE_INDEX_DIR`,
  `MSCODEBASE_CHUNKS_DB`) разворачивают `~user` ДО guard; для `BASE_INDEX_DIR`
  `is_absolute()` проверяется ПОСЛЕ expanduser; TEMP/TMP закреплены в
  `_profile_boundary` вместе с home; `canonical=True` покрыт ассертами и на
  `hello.dirty`, и на `change`.
- **Волна 12 (кросс-версионное ревью, Python 3.10/3.11):** raw-форма `//server/share`
  отклоняется до `resolve()`; `grep_tool` проверяет корень до резолва (иначе
  WinError 53); тесты `~user` патчат `safe_expanduser`, а не глобальный
  `Path.expanduser` (ломал `Path.home()` и pin границы). 16 мутаций красные на
  3.10/3.11, таргет зелёный на 3.10/3.11/3.14.
- **Волна 11:** невалидный PYTHONPATH больше не роняет импорт: `_resolve_ext_root()`
  ловит OSError/ValueError/RuntimeError и возвращает каталог исходников. Все 16
  мутаций воспроизводятся скриптом `experiments/instruction-data-audit-2026-12-09/mutation_p109_all.py`
  (на 3.10/3.11 — 16/16; на 3.14 два raw-UNC guards избыточны).
- **Волна 10 (independent red-team, одобрено владельцем):** `ext_root` из PYTHONPATH
  теперь вычисляется одним guard'ом в `project_resolution._resolve_ext_root()` —
  он защищает и fallback проекта, и telemetry/log-пути в `server_factory`. Второй
  red-обход: `_ext_root` env в `tools_reg.py` больше не добавляет чужой root в
  список удаления (`_ext_root_indices_from_env()` с общим guard'ом).
- **Волна 9 (independent red-team):** `MSCODEBASE_INSTALL_ROOT=~other/x` при полной
  установке и `PYTHONPATH=<system root>` как `ext_root` больше не дают чужой/системный
  корень: оба проходят через общий guard. UNKNOWN остаётся маркером; реальные
  потребители не трактуют его как trusted. `⏳` — живая symlink-гонка между guard
  и удалением (TOCTOU).
- **Волна 8 (ревью/red-team):** `install.py --doctor/--clean` отдают вежливый отказ
  (rc=2) вместо traceback; тест `_clean_refusal` использует существующий каталог
  ОС (POSIX CI); `is_untrusted` fail-closed на `UNKNOWN`. Четыре «пропуска»
  red-team в резолвере оказались ложными: все эти ветки уже проходят через
  `_reject_self_index_target` → `is_forbidden_root`; дубли не добавлены, а
  добавлены 4 инвариантных теста с мутацией chokepoint.
- **Волна 7 (новый класс, расширено владельцем):** `safe_expanduser()` в общем слое
  даёт чистый ValueError вместо RuntimeError; `MSCODEBASE_PROJECT_PATH` с
  `trust_self_index=True` больше не обходит системный корень; `install.py --clean`
  и `--doctor` используют общий guard и expanduser до проверки; `trust_boundary`
  не доверяет чужим профилям. Тест на `change` ассертит и флаг, и канонический ключ.
- **Осталось `⏳`:** повторный `resolve()` в read-пути `LiveBuffer.get/_drop` — живая
  гонка symlink не ставилась; POSIX `home-root/u1` с сиблингом `home-root/u2` на
  живом хосте; USERPROFILE до старта процесса (фактический home процесса).
- ID P-108 уже занят таймаутом `task.args/kwargs`; globals реестр (`agent_docs/`)
  требует отдельного разрешения на правку вне репозитория.
