# Аудит «инструкция/данные» — MSCodeBase, 2026-12-09

Применён тест из внешнего case study (`xerj-org/xerj`, `METHODOLOGY.md`):
**функция опасна, когда ИНСТРУКЦИЯ и ДАННЫЕ идут по одному каналу без
разделителя**. Фильтр считается реальным только если он снимает с данных
инструкционную силу, а не «экранирует то, что мы ожидали».

- Дерево: `aff9376` (`Merge pull request #164`), рабочее дерево владельца, есть
  незакоммиченные файлы (в аудит не входят).
- Scope: `src/` — 219 `.py`, 78 957 строк (посчитано `census.py`).
  `tools/`, `scripts/`, `install.py` — вне продукта, помечены отдельно.
- Каждая клетка: `proven safe` / `fails` / `untested`. Клетка без прогона —
  `untested`, не «наверное, ок».

## 1. Census (стадия 1: перечислить стоки по классам)

`python experiments/instruction-data-audit-2026-12-09/census.py src <out.json>`

| канал | стоков | файлов | что из них реально |
|---|---:|---:|---|
| SQL `execute/executemany/executescript` | 3 | 2 | 0 динамических значений |
| f-string с SQL-ключевым словом | 29 | 20 | 4 реальных SQL, 25 — логи/сообщения |
| `Path(` / `resolve()` | 364 / 323 | 106 / 88 | продуктовый класс путей |
| `subprocess` / `os.system` | 61 | 24 | `shell=True` в `src/` = **0** |
| `yaml.load` | 0 | 0 | — |
| `pickle.load` | 1 | 1 | allowlist типов |
| `eval/exec` | 2 | 1 | только `sandbox/executor.py` |
| HTTP-клиент | 64 | 9 | remote-режим, провайдеры |
| lock / await / exists-then-act | 146 / 476 / 328 | 48 / 60 / 94 | concurrency |

Это дешёвая половина метода: grep даёт *список*, решение даёт чтение. Числа
ниже — только по прочитанным сайтам, остальное честно `untested`.

## 2. Матрица каналов (стадии 1–4)

| # | Канал | Угроза (данные получают силу инструкции) | Вердикт | Доказательство |
|---|---|---|---|---|
| K1 | SQL-текст, f-string | значение → `WHERE/ORDER/LIMIT` | **proven safe** | все 4 реальных f-string: `graph.py:702-706`, `graph.py:752-756` (константы + `?`), `chunk_store.py:371-375` (плейсхолдеры), `cypher_sql.py:147` (`int()` в `cypher_parser.py:108`) |
| K15 | Cypher → SELECT-список | backtick-идентификатор → текст SQL | **fails** | `probe_cypher_sqli.py` rc=1: прочитан `sqlite_master` через `graph_query`. См. F-4 |
| K2 | Идентификатор таблицы/колонки | имя таблицы из запроса | **proven safe** | `fts5_index.py:302-305` — кортеж констант; `graph.py:213` — `^[A-Za-z_][A-Za-z0-9_]*$` |
| K3 | FTS5-выражение, chunk store | запрос → операторы `OR/NEAR/col:` | **proven safe** | `chunk_store.py:64-69`: `[A-Za-zА-Яа-я0-9_]+` + кавычки. Прогон: `_fts_query('zzz" OR file_path:"b.py')` → `"zzz" OR "OR" OR "file_path" OR "py"` — оператор исчез |
| K4 | FTS5-выражение, in-memory тир | запрос → операторы `OR/NOT/NEAR`, `колонка:` | **partial**: структура управляема, обхода выдачи нет | `probe_fts_injection.py` rc=0: фактическая выдача ⊆ выдача allowlist-builder'а. См. F-1 |
| K5 | Файловый путь, write-тулы | `to_file`/`file_path` вне проекта | **proven safe** | `write_tools.py:307-316` → `project_scope.py:68` (точное сравнение с активным корнем, не с аргументом); затем `resolve()` + `relative_to` (`write_tools.py:121-135`) |
| K6 | Файловый путь, чтение | `absolute_path` любой файл | **proven safe** | `system_tools.py:527-568`: fail-closed по умолчанию + allowlist «активный или проиндексированный» (фикс C13-1) |
| K7 | Process argv | `-` в начале значения → опция | **proven safe** (продукт) | argv всегда списком; `shell=True` в `src/` = 0. В `tools/` `shell=True` есть (`tools/factory/ops.py:143`) — вне продукта, `untested` |
| K8 | git clone URL | схема/домен/опции | **proven safe** | `git_url/__init__.py:105-139`: `{https}` + 3 домена + запрет userinfo + порт 443; `386-405`: SSRF-IP и DNS-rebinding |
| K9 | Десериализация | pickle → RCE | **proven safe** | `index_guard.py:30-53`: `find_class` только для 10 типов |
| K10 | `eval/exec` | исполнение кода | **proven safe** (с оговоркой) | `sandbox/executor.py`: allowlist модулей + блок-листы + AST + подпроцесс; в docstring прямо: «NOT a security boundary» |
| K11 | HTTP remote | запрос без токена | **fails** | `remote_main.py:274-275` — при пустом токене middleware аутентификации не добавляется; `main()` по умолчанию `--host 0.0.0.0` (`321-330`). См. F-2 |
| K16 | `/ws/sync` + live-оверлей | чужой текст выдаётся агенту как файл | **fails** | `_auth_ok` при пустом токене → True (`sync/server.py:236-240`); `read_live_file` читает оверлей раньше диска (`system_tools.py:661-676`). См. F-5 |
| K17 | allowlist чтения | граница расширяется вызывающим | **fails** | `index_project_dir` принимает любой не-системный каталог (`indexing_tools.py:350-370`) и регистрирует его. См. F-6 |
| K18 | DNS-rebinding | защита включена | **fails** | `streamable_http.py:30,36` — `enable_dns_rebinding_protection=False`. См. F-7 |
| K12 | Секреты в логах | ключ в тексте лога | **partially safe** | `redact.py:27-51` (14 шаблонов + assignment-эвристика) применяется в `get_logs` (`system_tools.py:317-333`); payload вне шаблонов проходит |
| K13 | Concurrency / TOCTOU | lock через await, проверка после действия | **untested в этом проходе** | матрица 2026-12-03: C15/C10/C21 = fails; после PR #159-164 не перепроверено |
| K14 | Маркировка инструкций в чужих текстах | README/комментарий как команда | **proven safe** (по замыслу) | `instruction_scan.py` + `engine.py:2586-2600`: флаги на выдаче, не фильтрация; `docs/TRUST_BOUNDARY.md` |

## 3. Находки

### F-1. FTS5: данные управляют структурой запроса, но обхода выдачи нет. P3

`fts5_index.py:317-325` ставит кавычки вокруг токена, но сам токен не чистит:
`"` внутри данных закрывает фразу. `search_content:376` ещё грубее —
`(f'"{query}"', limit)`.

**Первая версия оракула дала ложное срабатывание** и это стоит зафиксировать:
предикат «вернулась хоть одна строка при отсутствующем токене `zzz`» покраснел на
5 payload'ах — но payload'ы содержали реальные токены (`alpha`, `b`, `py`), а
штатный builder и так соединяет токены через `OR`. То есть тест не проверял то,
что называл (§5.14).

Строгий оракул: сравнивать с безопасным builder'ом (`chunk_store._fts_query`,
allowlist-алфавит), `утечка := actual(q) − safe(q)`:

```
=== controls
  negative 'zzz' -> {}; positive 'alpha' -> alpha@c.py; clean query both builders agree
=== search_names
  same 'zzz" NOT "beta'                  actual=[] safe=['alpha_beta@a.py']
  same 'zzz" OR "alpha beta'             actual=['alpha_beta@a.py'] safe=['alpha@c.py','alpha_beta@a.py']
=== search_content
  same 'zzz" NOT "beta'                  actual=[] safe=['alpha_beta@a.py']
  same 'zzz" OR chunk_text:"secret'      actual=['hidden@b.py'] safe=['hidden@b.py']
PASS: actual result set never exceeds the allowlist builder's   (rc=0)
```

Вывод честный: данные могут **сужать** выдачу (`NOT`, фраза-соседство) и
переключать колонку, но не расширять её за пределы, которые безопасный builder
даёт и так. Информационной утечки нет; обходом «фильтра» это не является.
Фикс всё равно стоит сделать (одна строка, как в `chunk_store.py:64-69`) — не
ради безопасности, а чтобы два тира одного продукта вели себя одинаково.

### F-2. Remote-режим открыт по умолчанию. P1, конфигурационный

`build_app`: `if token: middleware.append(_AuthMiddleware)` — токена нет →
аутентификации нет вообще. `main()` без аргументов → `0.0.0.0:8089`.
`start_remote.bat` ставит пустой токен, но спасает `--host 127.0.0.1`;
запуск `python -m src.remote_main` (описан в docstring модуля) — открытый MCP
с write-тулами на LAN. Полный аналог `auth.rs:96` из case study: «пустой ключ =
auth выключен», только у нас это ещё и адрес по умолчанию.

Фикс: отказ старта при `--host != 127.0.0.1` и пустом токене (fail-closed),
`0.0.0.0` — только с явным флагом.

### F-3. Кавычка в запросе молча обнуляет оба FTS5-тира. P3, доступность

Тот же канал, обратная сторона: не «данные стали инструкцией», а «данные
сломали разбор» — и тир молча возвращает `[]` (`except Exception: return []`).

```
'alpha"beta'   names=[]                     content=[]
'alpha (beta'  names=['alpha@c.py','alpha_beta@a.py'] content=[]
'alpha*'       names=['alpha@c.py','alpha_beta@a.py'] content=[]
```

Запрос с кавычкой не находит ничего, хотя `alpha` в индексе есть; `content_fts`
(trigram) умирает на любой пунктуации. Это тот же класс, что уже закрытый C24
(дефис), но другой символ. Опасность не в утечке, а в ложном «не найдено».

### F-4. SQL-инъекция в Cypher-трансляторе через backtick-идентификатор. P2, подтверждено

Backtick в лексере даёт `IDENTIFIER` с произвольным содержимым
(`cypher_lexer.py:100-107`), `_parse_property_ref` его не валидирует
(`cypher_parser.py:373-401`), `_property_ref_to_sql` в конце делает `return ref`
(`cypher_sql.py:440`), `translate` кладёт это в SELECT (`cypher_sql.py:109,152`),
а schema-чек RETURN не проверяет (`cypher_schema.py:103-121`).

Прогон по реальному пути `graph_query → CypherExecutor → sqlite3`
(`probe_cypher_sqli.py`, rc=1):

```
MATCH (n) RETURN `(SELECT group_concat(name) FROM sqlite_master)`
  -> 'nodes,sqlite_autoindex_nodes_1,sqlite_sequence,edges,meta,...'
MATCH (n) RETURN `(SELECT sql FROM sqlite_master LIMIT 1)`
  -> 'CREATE TABLE nodes ( id INTEGER PRIMARY KEY ...'
```

Цена — один вызов инструмента. Что даёт: чтение всей `graph.db` (схема, узлы,
рёбра, `meta`) и DoS тяжёлым подзапросом. Записи/RCE нет: исполняется один
`SELECT`, `enable_load_extension` выключен. Степень P2.

Фикс: allowlist в `_property_ref_to_sql` (тот же приём, что
`_PROPERTY_KEY_PATTERN` в `graph.py:213`), а не `return ref` без проверки.

### F-5. Live-оверлей: агент читает текст, которого нет на диске. P1 при открытом remote, иначе P2

`LiveBuffer.update(abs_path, content)` не проверяет корень
(`sync/live_buffer.py:65-89`); `_on_change` применяет любое WS-сообщение
(`sync/server.py:159-176`); `_auth_ok` при пустом токене возвращает True и
`BaseHTTPMiddleware` не покрывает WS-scope (`sync/server.py:236-240`);
`read_live_file` отдаёт оверлей **раньше** диска с `source="live_buffer"`
(`system_tools.py:661-676`).

Итог: клиент, достучавшийся до `/ws/sync`, делает так, что агент читает «файл»
с текстом атакующего, не меняя диск и не оставляя git-следа. Тот же принцип
«инструкция и данные одним каналом», только канал — live-sync. При выключенном
remote (обычный stdio-режим) недостижимо.

### F-6. Allowlist чтения расширяется самим агентом. P2

`read_live_file` разрешает «активный или проиндексированный» корень
(`system_tools.py:540-578`), но `index_project_dir` индексирует **любой**
не-системный каталог (`indexing_tools.py:350-370`) и регистрирует его в
`ProjectIndexerRegistry`. Граница указывает на множество, которое вызывающий
сам расширяет: два вызова — и читается любой не-системный каталог. Классическая
«неверная точка отсчёта».

### F-7. DNS-rebinding защита выключена. P2, усилитель F-2

`streamable_http.py:30,36` явно ставит `enable_dns_rebinding_protection=False`
с комментарием «периметр держит Bearer в remote_main». При пустом токене
периметра нет вообще, и защита от rebinding тоже снята.

## 4. Что это даёт по сравнению с нашими прошлыми аудитами

| артефакт | объём | что покрывает | чего нет |
|---|---|---|---|
| `experiments/mcp-audit-2026-12-03/MATRIX.md` | ~40 клеток C0–C24, 13 проб, 26-клеточный red-team (7 safe / 17 fails / 2 untested) | поведение продукта: lock, гонки, границы, секреты, `project_root` | вердикты до фиксов PR #159-164 → **устарели**; класс «инструкция/данные» не выделен |
| `experiments/e2e-audit-2026-12-05/e2e-results.json` | 28 проверок, 21 passed / 7 failed (head `680c4f8`) | сквозные сценарии на живом хосте | не про безопасность каналов; head отстал от `aff9376` |
| `experiments/xerj_2026_11/CLAIM_AUDIT…md` | 5 заявлений XERJ, пин `42f4798` | их числа: нет артефакта, метрика выбрана там, где нет запаса | не про наш код |
| `experiments/foreign_repo_audit/` | `GUARD_AUDIT.txt` 12.7 КБ + сравнение | чужие guard'ы против наших | по чужому репо |
| `experiments/agent_breach_log/` | held-out + FP-контроль | журнал агента как данные | не про каналы кода |

Пробел процесса: `EXPERIMENTS_LOG.md` оканчивается **2026-11-14**, декабрьские
аудиты живут только в `AGENT_DIARY.md` и каталогах — по реестру их не найти.
Это отдельный долг, не часть F-1/F-2.

## 5. Чего метод требует, а у нас нет

1. **Метаданных стоков.** `sinks`/`validators`/`path_join_from_param` в
   `src/` нет (проверено grep: 0 совпадений, кроме строки про sandbox).
   Поэтому стадия 4 («есть join, нет containment») у нас невыразима: `grep`
   даёт 364 `Path(` + 323 `resolve()`, и это не ответ, а список.
2. **Таблицы маршрутов.** Аналог `rustroutes` — MCP-инструменты; их реестр есть
   (`server_tools.py`, профили core/full), но связи «инструмент → файл:строка →
   какие guard'ы» в машинном виде нет.
3. **Отсутствие как запрос.** «Нет allowlist» у нас ищется глазами; grep по
   отсутствию возвращает 0 строк, что неотличимо от «не искали».

Вывод: их 19.6× (dedup) к нам не переносится напрямую — у нас корпус в 2.5 раза
меньше (79k строк против 201k), и мы уже имеем готовый call graph
(`build_call_graph`). Переносится **критерий и матрица**, а не числа.

## 6. Untested (честный список)

- Concurrency-клетки K13 после PR #159-164: не гонял (нужны 2+ процесса).
- `torch.load`: в `src/` вызовов нет (grep 0); загрузка моделей идёт
  через провайдеров — не читал.
- 25 из 29 «SQL-в-строке» — классифицированы как сообщения по паттерну, не
  прочитаны поштучно (риск: строка лога, содержащая SQL-ключевое слово).
- `tools/` и `scripts/` (`shell=True`, `os.system`) — вне продукта, не аудированы.
- Обход K5 через junction/TOCTOU между `resolve()` и записью — не проверял.
- K4: строгий оракул проверен на одном in-memory индексе (4 строки); на
  реальном `chunks.db` (16k чанков) не повторял. Prefix проверен отдельно:
  `alpha*` НЕ расширяет выдачу `names_fts` (rc=0).
- F-4: подтверждён на временной `graph.db`; на продовой не гонял (тот же путь).
- F-5/F-6/F-7: подтверждены чтением кода; сетевой прогон (2 процесса, WS) не делал.
- C8: запись по путям из индекса (`write_tools.py:1198,1203,1233`) не
  перепроверяется; эскейп требует отравленного индекса в `%LOCALAPPDATA%`.

## 7. Воспроизведение

```
python experiments/instruction-data-audit-2026-12-09/census.py src out.json
python experiments/instruction-data-audit-2026-12-09/report_summary.py
.\venv\Scripts\python.exe experiments/instruction-data-audit-2026-12-09/probe_fts_injection.py   # rc=0
.\venv\Scripts\python.exe experiments/instruction-data-audit-2026-12-09/probe_cypher_sqli.py    # rc=1 — F-4
```

Важно про границы теста: первая версия пробы («любая непустая выдача при
отсутствующем токене») давала `rc=1` и **была ложным срабатыванием** — payload
содержал реальные токены, а builder и так соединяет токены через `OR`. Строгий
оракул (`actual ⊆ safe`) даёт `rc=0`. Для отчёта годится только второй.

## 8. Независимое ревью (red-team, свежий контекст)

Ревьюер не видел моих рассуждений и работал без shell. Что подтвердилось после
моей собственной проверки:

| от ревью | мой вердикт | чем проверено |
|---|---|---|
| SQLi в Cypher RETURN (backtick) | **подтверждено, P2** | прогон `probe_cypher_sqli.py`: два payload вернули `sqlite_master` |
| live-оверлей подменяет файл для агента | **подтверждено, P1 при remote** | `live_buffer.py:65-89`, `server.py:159-176,236-240`, `system_tools.py:661-676` |
| allowlist чтения расширяем агентом | **подтверждено, P2** | `indexing_tools.py:350-370` + реестр |
| DNS-rebinding выключен | **подтверждено, P2** | `streamable_http.py:30,36` |
| запись по путям из индекса без проверки | **подтверждено, P3** | `write_tools.py` — 4 вызова валидатора на 7 путей записи |
| prefix `alpha*` обходит allowlist | **не подтвердилось** | прогон: `names_fts` не расширяется (rc=0) |
| «в отчёте rc=0, в тексте rc=1» | расхождение снято | первая проба была ложным срабатыванием, отчёт исправлен |

Замечание по качеству ревью: две ссылки были на несуществующие файлы
(`src/core/live_buffer.py`, `src/mcp/streamable_http.py`); реальные —
`src/sync/live_buffer.py` и `src/mcp/transport/streamable_http.py`. Суть находок
от этого не изменилась, но чужие `file:line` без сверки публиковать нельзя.

## 9. Раунд 2: атака на фиксы (и что из неё вышло)

Второй red-team бил по самому фиксу, а не по исходному коду. Два попадания:

| от ревью | мой вердикт | чем проверено |
|---|---|---|
| имя переменной узла из backtick уходит в `FROM ... AS` | **подтверждено, P2** | прогон `probe_cypher_alias.py`: `MATCH (\`x JOIN (SELECT … AS name FROM sqlite_master) AS z ON 1=1\`) RETURN z.name` вернул список таблиц |
| `RETURN *` перестал работать после allowlist | **подтверждено (регресс)** | тот же прогон: `Unsupported identifier: '*'` |
| `build_app(token="")` явный обходит проверку | **подтверждено** | код: проверялся только `token is None` |
| `--host 127.evil.com` считается loopback | **подтверждено** | `startswith("127.")` на hostname |
| WS-токен не связан с HTTP-токеном | **подтверждено** | `_make_live_sync()` без аргумента |
| `hello` с корнем `C:/` делает containment самореферентным | **подтверждено** | корень выбирал клиент |

Все шесть закрыты в том же коммите; на каждый есть тест и мутация guard'а
(`mutation_check.py`, 11/11 RED). Итоговые прогоны:

```
probe_cypher_sqli.py    rc=0   (было rc=1: читался sqlite_master)
probe_cypher_alias.py   rc=0   (было rc=1: alias injection + RETURN * регресс)
probe_cypher_alias_expr.py rc=0  (было rc=1: алиас из сырого выражения)
probe_fts_injection.py  rc=0
mutation_check.py       11/11 guard'ов краснеют
```


## 10. Раунд 3: независимое ревью (blocker) и что он нашёл

Ревьюер нашёл **четвёртую** позицию того же класса, которую пропустили оба
раунда red-team: `AS "{item.expression}"` вставлял сырое RETURN-выражение в
SQL-алиас. Payload, начинающийся с `count(m)` (проходит трансляцию), содержащий
`.` и закрывающую кавычку, давал `UNION SELECT sql, 2 FROM sqlite_master`.

Подтверждено (`probe_cypher_alias_expr.py`, до фикса rc=1):

```
error=None
results=[{'count(m) x.y': 'CREATE INDEX idx_edges_source ON edges(source_id)', ...}]
```

Закрыто allowlist-формой имени колонки (`_SAFE_ALIAS_RE`): `ident`, `ident.prop`,
`func(ident[.prop])` для count/sum/avg/min/max/collect; всё остальное получает
сгенерированный `sql_col`, сырой текст в SQL не попадает.

Также по ревью закрыто:
- тесты и мутации на `save`/`close`/`dirty` (11 guard'ов вместо 6);
- `is_forbidden_root` теперь режет родителя домашнего каталога (`C:/Users`,
  `/home`): иначе `hello` с `C:/Users` делал containment самореферентным;
- документация (`deploy/docker/*`, `scripts/smoke_livesync.py`, docstring
  `remote_main`) приведена в соответствие с fail-closed;
- `_auth_ok` сравнивает токен через `hmac.compare_digest`.
