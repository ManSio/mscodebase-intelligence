# 69-tool smoke (installed build)

listed=69 called=69
ok=67 isError=2 timeout=0 error=0

| tool | status | ms | excerpt |
|---|---|---|---|
| ack_impact | ok | 16 | {   "status": "denied",   "message": "Invalid or stale impact_token for C:\\User |
| auto_update_docs | ok | 46 | 📋 AutoDoc Update — 2026-12-06 01:41:41 📁 Проект: <TMP>\AppData\Local\Te |
| bootstrap_pipeline | ok | 31 | ✅ **Completed** (26ms)   • project root:  <TMP>\AppData\Local\Temp\mscb |
| bump_version | ok | 12 | Version: <version> → <version> (patch) pyproject.toml: <version> → <version> |
| codebase | ok | 3 | ❌ Unknown action `status`. Available: write, rename, ack, ack_impact, delete, sa |
| cross_project_deps | ok | 23 | ✅ **Completed** (18ms)   • action:  deps   • project:  smoke   • dependencies:   |
| cross_repo_search | ok | 23 | 🔍 По запросу 'target' ничего не найдено. Проектов проверено: 1. |
| debug_runtime_passport | ok | 4 | 🟢 **debug_runtime_passport**  🧬 Process ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━ • **RUN_I |
| detect_communities | isError | 7 | {"ok": false, "error": {"code": "INTERNAL_ERROR", "message": "Leiden требует cop |
| dual_arm_health_check | ok | 948 | {   "status": "ok",   "health": {     "timestamp": "2026-12-06T01:41:41.510086", |
| find_duplicates | ok | 28 | ✅ **Completed** (23ms)   • files scanned:  2   • symbols scanned:  0   • scan ms |
| find_similar_bugs | ok | 77 | ✅ **Completed** (72ms)   • query:  smoke failure: boom   • matches:  1   • simil |
| generate_chunk_summaries | isError | 5 | {"ok": false, "error": {"code": "INTERNAL_ERROR", "message": "Database is empty" |
| generate_docs | ok | 10 | ✅ Документация сгенерирована 📄 Файлов с символами: 1 📏 Строк: 11 💾 Размер: 0 KB  |
| get_action_receipt | ok | 6 | ❌ Action Receipt не найден: missing |
| get_bug_correlation | ok | 27 | ✅ **Completed** (15ms)   • mode:  file   • file:  <TMP>\AppData\Local\T |
| get_context | ok | 73 | ✅ **Completed** (68ms)   • targets:    -  target   • intent:  explain   • total  |
| get_health_report | ok | 496 | {   "timestamp": "2026-12-06T01:41:42.647299",   "overall_health": "healthy",    |
| get_hotspots | ok | 7 | ✅ **Completed** (2ms)   • hotspots:  []  |
| get_logs | ok | 15 | {   "status": "ok",   "summary": "📋 Recent 1 errors/warnings:\n\n  🟡 [2026-12-06 |
| get_repo_map | ok | 6 | ✅ **Completed** (1ms)   • project:  project   • total files:  1   • total symbol |
| get_repo_rank | ok | 6 | ✅ **Completed** (1ms)   • content:  🏆 **Symbol Ranking** (0ms)  🔴 **C:.C:/Acct/ |
| get_runtime_counters | ok | 4 | 🟢 **Runtime Counters**  📊 State ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━ • **Checks:** 2 | |
| get_symbol_info | ok | 5 | 🔍 **target** — 1 defs, 1 callers, 0 callees  📄 Definition: `<TMP> |
| get_task_status | ok | 4 | ❌ Task not found: missing |
| graph_query | ok | 16 | ✅ **Completed** (13ms)   • action:  query   • query type:  callers   • target:   |
| grep_code | ok | 13 | 📂 Project: <TMP>\AppData\Local\Temp\mscb-toolsmoke-kj23nilv\project 🔍 g |
| impact_analysis | ok | 4 | ✅ **Completed** (2ms)   • symbol:  target   • depth:  3   • direct callers:  1   |
| install_git_hooks | ok | 11 | ✅ Pre-commit hook установлен: <TMP>\AppData\Local\Temp\mscb-toolsmoke-k |
| intel_add_memory_node | ok | 4 | Неизвестная секция: facts. Допустимые: adrs, known_issues, tech_debt, failed_att |
| intel_analyze_incident | ok | 23 | 🔍 **Incident Analysis: smoke failure: boom**  • error_message: smoke failure: bo |
| intel_auto_collect_adrs | ok | 4 | За последние 1 коммитов новых ADR не найдено. |
| intel_code_topology | ok | 4 | 🔍 **Call Graph: caller**  • symbol: caller  • latency_ms: 0  **Definitions:**    |
| intel_execution_timeline | ok | 3 | 📋 **Execution Timeline**  | Time | Tool | ms | Status | Route | Confidence | Res |
| intel_explain_project_state | ok | 31 | 📂 Project: <TMP>\AppData\Local\Temp\mscb-toolsmoke-kj23nilv\project  == |
| intel_get_hotspots | ok | 6 | 🔥 **Top Risks**  ℹ️ *No data*  |
| intel_get_job_status | ok | 4 | ℹ️ **Job missing** not found  |
| intel_get_project_context | ok | 7 | {   "project": {     "path": "<TMP>\\AppData\\Local\\Temp\\mscb-tools |
| intel_get_project_memory | ok | 318 | 🧠 **Project Memory**  🔎 **VOR coverage:** 0/0 узлов проверено  📊 **Статусы:** VE |
| intel_get_runtime_status | ok | 688 | 🟢 **MSCodeBase** — <TMP>\AppData\Local\Temp\mscb-toolsmoke-kj23nilv\pro |
| intel_get_telemetry | ok | 94 | ## 📊 Telemetry  ### Runtime State | State: ✅ Ready | Warnings: 0 | Total wait: 0 |
| intel_log_incident | ok | 6 | Incident INC-1023 stored. |
| intel_predict_root_cause | ok | 536 | 🔍 **Root Cause: smoke failure: boom**  • error_message: smoke failure: boom  • c |
| intel_restore_memory_node | ok | 4 | Узел missing не найден. |
| intel_retract_memory_node | ok | 4 | Узел missing не найден. |
| intel_supersede_memory_node | ok | 3 | Узел missing не найден. |
| intel_tool_health | ok | 4 | 📊 **Tool Health**  ⏱ Idle: 96.4% | Active: 3.6% | Calls: 21  | Tool | Health | C |
| intel_trigger_reindex | ok | 2009 | 📦 **MSCodeBase: Indexing Started** ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━ 🏗️ **Progress: |
| investigate | ok | 35 | 🧭 investigate: `where is target defined`    identifiers: target    results: 8    |
| lsp_document_symbols | ok | 626 | Символы: 2 - target (kind=12) L0..L1 - caller (kind=12) L4..L5 |
| lsp_find_definition | ok | 7 | col < 0 требует symbol_name для автопоиска колонки |
| lsp_find_references | ok | 5 | col < 0 требует symbol_name для автопоиска колонки |
| lsp_get_code_actions | ok | 7 | Быстрых правок не найдено в указанной позиции. |
| lsp_get_diagnostics | ok | 385 | Диагностика: ошибок не найдено ✅ |
| lsp_get_type_info | ok | 6 | col < 0 требует symbol_name для автопоиска колонки |
| notify_change | ok | 6 | ✅ Queued for reindex: app.py (source: filesystem) 📂 Project: <TMP>\AppD |
| plan_search | ok | 6 | {   "primary": "target",   "must_include": [],   "symbols": [],   "concepts": [] |
| predict_change | ok | 56 | VERDICT: INCONCLUSIVE нет изменений отслеживаемых файлов (untracked не учитывают |
| read_live_file | ok | 19 | {   "status": "ok",   "path": "<TMP>\\AppData\\Local\\Temp\\mscb-tool |
| refresh_db_connection | ok | 9 | ✅ DB connection refreshed. Table: codebase_chunks (0 rows) |
| scan_changes | ok | 14 | ✅ **Completed** (1ms)   • task id:  2cf7763e   • already running:  ✗   • project |
| search_code | ok | 66 | 📂 Project: <TMP>\AppData\Local\Temp\mscb-toolsmoke-kj23nilv\project 🔍 * |
| stale_detector | ok | 58 | Stale Detector — Doc Drift Report Actual version: <version> Docs with drift: 0 Total |
| structural_search | ok | 63 | ✅ **Completed** (58ms)   • pattern:  def $F   • results:  🔍 Паттерн 'unknown' не |
| submit_background_task | ok | 8 | ✅ **Completed** (2ms)   • task id:  14c96c07   • task type:  bug_correlation   • |
| tool_help | ok | 3 | • grep_code — regex search; scope=code skips comments and strings • search_code  |
| verify_action | ok | 18 | ✅ Verification: index_sync 📋 Execution Contract Report  ✅ index_sync  ========== |
| intel_reset_index | ok | 2625 | 📦 **MSCodeBase: Indexing Started** 🏗️  **Progress:** [██████████████░] `100%` ⏱️ |
| set_project | ok | 5 | ✅ Project switched to: <TMP>\AppData\Local\Temp\mscb-toolsmoke-kj23nilv |
