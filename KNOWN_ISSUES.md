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

## 2026-11-11 — E73: что осталось открытым после снятия ложного отказа — 🟡

- **Измерено на `sqlalchemy` (40 решаемых коммитов, база `8b62343`):** до фикса
  пустых ответов 13; после — 6 восстановлены, 2 отказа законны, 4 промаха
  ранжирования, 0 потерь от гейта доказательств.
- **Законные отказы (2):** `749086adb0cc`, `049ed1db162a` — у обоих все
  идентификаторы по нулям (`mapped_column.default_factory=0`,
  `mapped_column.default=0`); это политика C (E69), не дефект.
- **Промахи ранжирования (4):** `65ea6bee8214`, `98ad157d6334`, `975ffa7d77ee`,
  `956a0235027e` — в ответе 8 строк, gold вне top-5.
- **Заявленные «2 дропа evidence-gate» не воспроизвелись:** разница
  bypass-прогона (8/13) против фикса (6/13) — это ровно те два случая с нулями.
  Чтобы поймать отбрасывание строки самим гейтом, нужен замер с
  инструментированием `kept` — он не делался.
- **Перевывод:** `python experiments/false_abstain_2026_11/verify.py --corpus <bench>/sa-B
  --repo <bench>/sqlalchemy --base 8b62343 --panel experiments/scale_2026_11/tasks.jsonl`
  печатает per-task `hit@5` и список пустых; все id выше — его вывод
  (`<bench>` — каталог с клонами, команды клонирования в
  `experiments/bench_2026_11/REPORT.md`).

---

## 2026-11-09 — pre-commit: `gate_cli.py --selftest` правит трекнутый манифест — 🟡

- **Симптом:** после `git hook run pre-commit` изменён `tools/verification/denominator_manifest.json`
  (9 строк `n_sig1`/`n_sig2`), хотя коммита не было.
- **Root cause:** `scripts/gate_cli.py --selftest` прогоняет heldout-дефекты на РЕАЛЬНОМ
  манифесте и сохраняет пересчитанные счётчики; `.githooks/pre-commit` вызывает его на каждом коммите.
- **Следствие:** рабочее дерево грязное после каждого коммита; сгенерированные числа можно
  закоммитить как ручные.
- **Fix (сейчас):** изменения откатаны (`git checkout -- tools/verification/denominator_manifest.json`).
- **Guard (нужно):** selftest на `tempfile`-копии манифеста + тест «после selftest
  `git status --porcelain` по манифесту пуст».

---

## 2026-11-08 — `investigate`: пять причин, почему E1 был отрицательным — 🟡 (четыре закрыты)
Разбор сырых ответов (`experiments/xerj_2026_11/WHY.md`) вместо пересказа балла.

**Закрыто:**
- **Семантический канал не доходил до ответа.** `hybrid_search_async` отдаёт
  `{text, metadata, final_score}`, путь лежит в `metadata`, код читал
  `file_path`; `_merge` молча выбрасывает строки без файла. 0 хитов `search`
  против 129 от остальных каналов на 24 задачах, без `degraded`.
- **Сортировка по числу каналов** (`(len(channels), rank)`) — согласие как
  первичный ключ; противоречило нашему же E3-правилу D. Теперь `(rank, channels)`.
- **Несравнимые шкалы:** `final_score` 10.32 против веса определения 2.5 —
  чанк, где символ лишь упомянут, обгонял его определение в 4 раза. Оценка стала
  ранговой `1/(idx+1)`.
- **Точное имя не искалось точным индексом:** `search_symbols("Signer")` на
  itsdangerous возвращал `HMACAlgorithm`. Теперь первым идёт
  `find_definitions` (def-first, как correct-file@1 у XERJ).
- **Мелочи:** PascalCase не считался кодом (`token[1:]`), абсолютные и
  относительные пути не схлопывались в одну строку, `defined`/`Who` тратили слоты.

**Замер:** внешний корпус (2 пина, 12 задач) — definition rank-1: grep 0.222 →
investigate 1.000; callers 0.000 у обоих (B ведёт самовызовом в файле определения,
gold такие исключал). Свой E1: positive 0.438 → 0.786 (только починка канала) →
0.625 (полная настройка); overall 0.522 → 0.545 → 0.500.

**Открыто:**
- Нужны два профиля весов по интенту (definition vs exploratory): def-first
  выигрывает precision на внешнем корпусе и теряет recall на нашем. Решение не
  принято — нужен прогон на обоих корпусах.
- `find_definitions` иногда помечает место вызова как определение (P02:
  `graph_rag.py:93`) — шум для `exact:` и callers-демоции.
- При `exact: 0` инструмент всё равно печатает 8 «соседей»: по замороженному
  правилу это ложное «нашёл». Кандидат — не печатать соседей без явного флага.

---

## 2026-11-08 — CI `clean-state` иногда идёт 13m30s — 🟡
Замер (не «по ощущениям»): job `128772053549` — 13m29s, job `128797932683` — 13m31s,
остальные прогоны той же джобы — 2m10s. В логе второго прогона — **743.7 s тишины**
внутри шага «Running full test suite (no filters, parallel)» (`--durations` там не
печатался, поэтому какой тест — неизвестно). Причина не установлена; версия «медленный
runner» не объясняет двух прогонов с точностью до 2 s.
Сделано: `--durations=15` в `scripts/verify_clean_state.sh` (следующее повторение
назовёт тест) и `timeout-minutes: 15 → 25` — иначе 13m31s при медленном раннере
превращается в красный `main` без падения теста.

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
