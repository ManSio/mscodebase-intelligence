"""
server_tools.py — Регистрация MCP-инструментов.

Выделено из server.py (Фаза 2, Шаг 1).
Содержит:
- register_all_tools() — регистрация core-инструментов через tool_classes (36 классов) + execute_script
- _register_intelligence_tools() — 16 intel_* инструментов (intelligence/tools_reg.py)
- _register_inline_tools() — 13 inline @mcp.tool (debug_runtime_passport, intel_get_project_context, intel_explain_project_state, get_runtime_counters, intel_tool_health, intel_execution_timeline, refresh_db_connection, notify_change, read_live_file, get_logs, get_health_report, dual_arm_health_check, ack_impact)
- dev_tools: generate_docs, bump_version, auto_update_docs, install_git_hooks (4)
- Всего регистрируется: 36 core + 16 intel + 13 inline + 4 dev = 69 MCP-инструментов
  (+1 optional execute_script при MSCODEBASE_EXECUTE_SCRIPT_ENABLED=true → 70)
- Профиль поверхности (MSCODEBASE_MCP_PROFILE): core оставляет 13 (CORE_PROFILE),
  full отдаёт все 69. Регистрация от профиля НЕ зависит (2026-11-08); скрытие —
  только из `tools/list` (2026-11-17): скрытые вызываются по имени, схема —
  `tool_help(<name>)`. Явный MSCODEBASE_MCP_TOOLS — allowlist-перекрытие.
- DI Container: 18 unique services (19 add_singleton calls, 1 duplicate key)

Проверено 2026-11-17 прогоном create_mcp_server(): core → 69 зарегистрировано,
13 в tools/list, скрытый structural_search вызван успешно; full → 69/69.
Размер поверхности печатает `python scripts/mcp_surface_size.py`. Раньше в этом докстринге было "31/64/65/49" —
числа не соответствовали ни одному режиму.

Согласовано 2026-08-28: audit pass; устраняет doc↔code drift (раньше было "61", "64", "49" в разных файлах).
"""

from __future__ import annotations

import json
import logging
import os
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Optional

from src.core.error_envelope import ErrorCode, error_json

logger = logging.getLogger("mscodebase_server.tools")

# ══════════════════════════════════════════════════════════
# Профиль поверхности инструментов (2026-11-08)
# ══════════════════════════════════════════════════════════
# 68 зарегистрированных инструментов — это проблема выбора для модели, а не
# фича: у многих пересекаются описания (6 LSP-тулов, 3 поиска, 16 intel_*).
# Профиль `core` оставляет ОДИН вход на намерение; всё остальное остаётся
# зарегистрированным, но не отдаётся клиенту, пока не задан
# MSCODEBASE_MCP_PROFILE=full. `tool_help` показывает спрятанное.
CORE_PROFILE = {
    "investigate",           # ОДИН вход: параллельный fan-out всех каналов
    "codebase",              # хаб: индекс/git/write
    "search_code",           # точный ранжированный поиск (уточнение)
    "grep_code",             # regex с AST-скоупом (уточнение)
    "get_symbol_info",       # defs / callers / callees
    "impact_analysis",       # blast radius
    "graph_query",           # граф: related/flow/cypher
    "read_live_file",
    "notify_change",
    "get_health_report",
    "intel_get_project_memory",
    "predict_change",
    "tool_help",
    # Dev/maintenance tools НЕ видны по умолчанию (ядро 13 инструментов вместо
    # 17; размер печатает scripts/mcp_surface_size.py),
    # но остаются зарегистрированными: вызов по имени работает, схема
    # выдаётся через tool_help (замер 2026-11-17).
}

# Полный каталог (имя → первая строка описания), заполняется до фильтрации.
_FULL_CATALOG: Dict[str, str] = {}
# Схемы всех зарегистрированных инструментов: tool_help отдаёт их по запросу
# (schema-on-demand вместо раздувания tools/list).
_TOOL_SCHEMAS: Dict[str, Dict[str, Any]] = {}
# Имена, скрытые из tools/list текущим профилем (но вызываемые).
# Состояние модульное: один сервер на процесс (второй FastMCP перетрёт профиль).
_HIDDEN_NAMES: set = set()

# Инструменты, которые могут изменить ИСХОДНИКИ проекта или его память
# (source of truth, не восстанавливаемое пересборкой). Только у них
# destructiveHint=True. Производное состояние — индекс, кэш git-истории,
# телеметрия, снапшоты — destructive не считается: оно пересоздаётся.
#
# readOnlyHint мы НЕ ставим вовсе: по спецификации MCP он значит «не меняет
# окружение», а hot-reload индекса делает это почти любой поисковый инструмент
# (search_code → freshness → запись в SQLite/FTS5). Ложный readOnly опаснее
# отсутствующего: клиент решает по нему, можно ли звать параллельно.
_DESTRUCTIVE_NAMES = {
    # запись исходников. Правки символов (rename/move/replace/delete/insert)
    # — это action внутри `codebase`, отдельных инструментов с такими именами
    # в реестре нет (проверено по docs/MCP_CONTRACT.json).
    "codebase",
    "generate_docs", "auto_update_docs", "bump_version", "install_git_hooks",
    # проект и его память
    "set_project",
    "intel_add_memory_node", "intel_supersede_memory_node",
    "intel_retract_memory_node", "intel_restore_memory_node",
    "intel_log_incident", "intel_auto_collect_adrs",
    # 70-й инструмент (при MSCODEBASE_EXECUTE_SCRIPT_ENABLED=true) исполняет
    # произвольный код на хосте — destructive по определению.
    "execute_script",
}

# Не идемпотентны, но и не destructive по нашему определению (меняют
# производное состояние/очередь): повтор вызова — не то же самое.
_NON_IDEMPOTENT_NAMES = _DESTRUCTIVE_NAMES | {
    "intel_reset_index", "intel_trigger_reindex", "notify_change",
    "submit_background_task", "bootstrap_pipeline", "generate_chunk_summaries",
    "scan_changes", "refresh_db_connection", "dual_arm_health_check",
    "verify_action", "predict_change",
}


def _apply_tool_profile(mcp) -> None:
    """Оставить в клиентской поверхности только CORE_PROFILE (или всё)."""
    profile = os.environ.get("MSCODEBASE_MCP_PROFILE", "core").strip().lower()
    # Явный allowlist перекрывает профиль и режет ВЕСЬ реестр (а не только
    # core-группу): README обещает «explicit allowlist», и раньше он давал 9
    # инструментов из 69, а не 35 (ревью №4).
    allowlist = {
        item.strip() for item in os.environ.get("MSCODEBASE_MCP_TOOLS", "").split(",")
        if item.strip()
    }
    manager = getattr(mcp, "_tool_manager", None)
    tools = getattr(manager, "_tools", None)
    if not isinstance(tools, dict):
        logger.warning("🧰 Tool profile: не удалось перечислить инструменты — поверхность полная")
        return

    from mcp.types import ToolAnnotations

    _FULL_CATALOG.clear()
    _TOOL_SCHEMAS.clear()
    for name, tool in tools.items():
        desc = (getattr(tool, "description", "") or "").strip().split("\n")[0]
        _FULL_CATALOG[name] = desc[:120]
        schema = getattr(tool, "parameters", None)
        if isinstance(schema, dict):
            _TOOL_SCHEMAS[name] = schema
        # Единственный источник — `_DESTRUCTIVE_NAMES`. Регистрация своих
        # аннотаций не ставит (ревью №2). readOnlyHint не выставляем: его
        # истинность опровергнута (search_code пишет индекс), а ложный
        # readOnly хуже отсутствующего. destructiveHint явный у всех.
        tool.annotations = ToolAnnotations(
            destructiveHint=name in _DESTRUCTIVE_NAMES,
            idempotentHint=name not in _NON_IDEMPOTENT_NAMES,
        )

    if profile == "full" and not allowlist:
        # Снимаем возможный фильтр от предыдущего применения (hot-reload/тесты):
        # пустое множество = список не режется.
        _HIDDEN_NAMES.clear()
        logger.info(f"🧰 Tool profile=full: {len(tools)} видимых инструментов")
        return

    visible = allowlist or set(CORE_PROFILE)
    hidden = {name for name in tools if name not in visible}
    _HIDDEN_NAMES.clear()
    _HIDDEN_NAMES.update(hidden)
    if not hidden:
        return

    # ВАЖНО: инструменты НЕ удаляем. `mcp.remove_tool()` делает их
    # недоступными по имени, поэтому скрытие стоило возможности: агент не мог
    # вызвать скрытое, даже зная имя из tool_help. Фильтруем только листинг —
    # `call_tool` по имени продолжает работать (проверено живым stdio-прогоном
    # 2026-11-17: tools/list скрыл, tools/call прошёл).
    if not getattr(manager, "_profile_filter_installed", False):
        _original_list = manager.list_tools

        def _filtered_list_tools():
            return [item for item in _original_list() if item.name not in _HIDDEN_NAMES]

        manager.list_tools = _filtered_list_tools
        manager._profile_filter_installed = True

    logger.info(
        f"🧰 Tool profile={'allowlist' if allowlist else 'core'}: "
        f"{len(tools) - len(hidden)} видимых, "
        f"{len(hidden)} скрыто из списка (вызов по имени и tool_help работают; "
        f"MSCODEBASE_MCP_PROFILE=full — показать все)"
    )


# ══════════════════════════════════════════════════════════
# Регистрация core-инструментов (18 шт + execute_script optional)
# ══════════════════════════════════════════════════════════


def register_all_tools(mcp, services):
    """Регистрирует core-инструменты + codebase hub + execute_script.

    Hub & Spoke архитектура:
    - codebase(action) — единый интерфейс для всех операций с кодом
    - execute_script(code) — выполнение Python-кода (отключено по умолчанию,
      требуется MSCODEBASE_EXECUTE_SCRIPT_ENABLED=true в .env)
    - ML-инструменты (search, symbol, graph, intel) — остаются native

    Вызывается из create_mcp_server().
    """
    _exec_script_enabled = (
        os.environ.get("MSCODEBASE_EXECUTE_SCRIPT_ENABLED", "false").lower() == "true"
    )
    from src.mcp.tools.analysis_tools import (
        GenerateChunkSummariesTool,
        GetRepoMapTool,
        GetRepoRankTool,
        ScanChangesTool,
        StructuralSearchTool,
    )
    from src.mcp.tools.bootstrap_tool import BootstrapPipelineTool
    from src.mcp.tools.codebase_tool import CodebaseTool

    if _exec_script_enabled:
        from src.mcp.tools.codebase_tool import ExecuteScriptTool
    from src.mcp.tools.context_tool import GetContextTool
    from src.mcp.tools.doc_tools import StaleDetectorTool
    from src.mcp.tools.duplication_tool import FindDuplicatesTool
    from src.mcp.tools.graph_tools import (
        CrossProjectDepsTool,
        CrossRepoSearchTool,
        DetectCommunitiesTool,
        GraphQueryTool,
    )
    from src.mcp.tools.grep_tool import GrepCodeTool
    from src.mcp.tools.help_tool import ToolHelpTool
    from src.mcp.tools.indexing_tools import SetProjectTool
    from src.mcp.tools.investigate_tool import InvestigateTool
    from src.mcp.tools.investigation_tools import (
        FindSimilarBugsTool,
        GetBugCorrelationTool,
        GetHotspotsTool,
    )
    from src.mcp.tools.lifecycle_tools import (
        GetActionReceiptTool,
        GetTaskStatusTool,
        SubmitBackgroundTaskTool,
        VerifyActionTool,
    )
    from src.mcp.tools.lsp_tools import (
        LspDocumentSymbolsTool,
        LspFindDefinitionTool,
        LspFindReferencesTool,
        LspGetCodeActionsTool,
        LspGetDiagnosticsTool,
        LspGetTypeInfoTool,
    )
    from src.mcp.tools.predict_tools import PredictChangeTool
    from src.mcp.tools.search_tools import (
        GetSymbolInfoTool,
        ImpactAnalysisTool,
        PlanSearchTool,
        SearchCodeTool,
    )

    # Список всех инструментов для регистрации
    tool_classes = [
        # Project switching
        SetProjectTool,
        # Search (3)
        SearchCodeTool,
        PlanSearchTool,
        GetSymbolInfoTool,
        ImpactAnalysisTool,
        # AST-aware regex grep (adapted from coderlm, MIT)
        GrepCodeTool,
        # Discoverability for the hidden part of the surface
        ToolHelpTool,
        # One query → parallel fan-out (search + symbols + grep merged)
        InvestigateTool,
        # LSP (6) — точный AST через basedpyright (вариант C+D+E, 2026-08-06/07)
        LspFindReferencesTool,
        LspFindDefinitionTool,
        LspDocumentSymbolsTool,
        LspGetTypeInfoTool,
        LspGetDiagnosticsTool,
        LspGetCodeActionsTool,
        # Hub: codebase (единый интерфейс для всех операций)
        CodebaseTool,
        # Analysis (5)
        StructuralSearchTool,
        GetRepoMapTool,
        GetRepoRankTool,
        ScanChangesTool,
        GenerateChunkSummariesTool,
        # Graph (4 — graph_query мультиплексирует 4 бывших тула)
        CrossRepoSearchTool,
        CrossProjectDepsTool,
        GraphQueryTool,
        DetectCommunitiesTool,
        # Investigation (3)
        GetBugCorrelationTool,
        GetHotspotsTool,
        FindSimilarBugsTool,
        # Code health (1) — детектор дупликации
        FindDuplicatesTool,
        # Task-shaped (1) — агрегированный контекст
        GetContextTool,
        # Lifecycle (4)
        SubmitBackgroundTaskTool,
        GetTaskStatusTool,
        VerifyActionTool,
        GetActionReceiptTool,
        # Doc tools (1)
        StaleDetectorTool,
        # Prediction (1) — «внести изменение и точно знать, что будет»
        PredictChangeTool,
        # Bootstrap (1) — Step 3: сущности + dynamic trace + TESTS-рёбра
        BootstrapPipelineTool,
    ]

    # Spoke: execute_cript — только если явно включён
    if _exec_script_enabled:
        tool_classes.append(ExecuteScriptTool)
        logger.warning(
            "⚠️ ExecuteScriptTool включён — RCE-риск: код выполняется на хосте "
            "без sandbox-изоляции. Убедитесь, что понимаете последствия."
        )
    else:
        logger.info(
            "🔒 ExecuteScriptTool отключён. Включить: MSCODEBASE_EXECUTE_SCRIPT_ENABLED=true в .env"
        )

    # Allowlist и профиль применяются ТОЛЬКО к листингу (_apply_tool_profile):
    # регистрация всегда полная. Иначе скрытые по allowlist инструменты
    # исчезали из реестра и отвечали «Unknown tool», включая tool_help
    # (ревью №5, major 3).
    _name_cache: dict = {}
    _filtered_classes = list(tool_classes)
    for _cls in _filtered_classes:
        if _cls not in _name_cache:
            _name_cache[_cls] = _cls(services)
    logger.info(
        f"📐 MCP Tools: {len(_filtered_classes)} зарегистрировано "
        f"(MSCODEBASE_MCP_TOOLS={os.environ.get('MSCODEBASE_MCP_TOOLS', '') or 'default'}; "
        "фильтр — только листинг)"
    )

    # Аннотации НЕ ставятся здесь: регистрационная догадка по неполному списку
    # писала readOnlyHint=True для set_project/bootstrap_pipeline и т.п.
    # Единственный источник — _apply_tool_profile/_DESTRUCTIVE_NAMES (он работает
    # после регистрации всех групп).
    registered = 0
    failed = []
    for tool_cls in _filtered_classes:
        try:
            instance = _name_cache.get(tool_cls) or tool_cls(services)
            _name = instance.name
            mcp.tool(name=_name)(instance.execute)
            registered += 1
            logger.debug(f"  🔧 Tool registered: {instance.name}")
        except Exception as e:
            failed.append((tool_cls.__name__, str(e)))
            logger.error(
                f"  ❌ Tool {tool_cls.__name__} failed to register: {e}",
                exc_info=True,
            )
    if failed:
        logger.warning(
            f"⚠️ {len(failed)}/{len(tool_classes)} tools failed to register: "
            f"{[n for n, _ in failed]}"
        )
    else:
        logger.info(f"✅ Все {registered} инструментов зарегистрированы")

    # ─── Intelligence Layer (16 инструментов) ──────────
    _register_intelligence_tools(mcp, services)

    # ─── Inline diagnostic tools (13 шт) ────────────────
    _register_inline_tools(mcp, services)

    # ─── Dev tools (4 шт: generate_docs, bump_version, auto_update_docs, install_git_hooks) ───
    from src.mcp.tools.dev_tools import register_dev_tools
    register_dev_tools(mcp)

    # Профиль применяется ТОЛЬКО после того, как зарегистрированы ВСЕ группы.
    # Раньше вызов стоял в конце _register_inline_tools, до dev-инструментов:
    # _FULL_CATALOG снимался с неполного реестра (65 из 69), и tool_help
    # показывал неверный список скрытых (наблюдение 2026-11-08).
    _apply_tool_profile(mcp)

    total_core = len(tool_classes)
    total_intel = 16
    total_inline = 13
    total_dev = 4
    logger.info(
        f"✅ Все инструменты зарегистрированы "
        f"({total_core} core + {total_intel} intel + {total_inline} inline + {total_dev} dev = "
        f"{total_core + total_intel + total_inline + total_dev} total)"
    )


# ══════════════════════════════════════════════════════════
# Intelligence Layer
# ══════════════════════════════════════════════════════════


def _register_intelligence_tools(mcp, services):
    """Регистрирует 14 инструментов Intelligence Layer.

    Multi-window (INC-6BCB-v2): Indexer/Searcher/SymbolIndex больше НЕ
    зарегистрированы как singleton. Используем resolve_indexer_for_request()
    для получения per-project инстанса.
    INC-6BCB-v3.1: передаём services для late-resolve.
    """
    try:
        from src.core.intelligence.layer import (
            ProjectIntelligenceLayer,
            register_intelligence_tools,
        )
        from src.mcp.tools.base import resolve_indexer_for_request

        idx = resolve_indexer_for_request(services)
        intel_layer = ProjectIntelligenceLayer(
            project_path=idx.project_path,
            indexer=idx,
            searcher=idx.searcher,
            symbol_index=idx._symbol_index,
            services=services,
        )
        register_intelligence_tools(mcp, intel_layer)

        # ═══ Фоновый VOR-проход (H1) ═══
        # IdleScheduler: без вызова агента память перепроверяется в фоне,
        # чтобы REFUTED/VERIFIED не копились пока agent не дёрнет memory.
        try:
            from src.core.task_queue import set_idle_vor_callback

            set_idle_vor_callback(intel_layer.run_background_verify)
            logger.info("  🧠 Idle VOR hook registered")
        except Exception as vor_e:
            logger.info(f"  ⚠️ Idle VOR hook skip: {vor_e}")

        # ═══ Авто-сбор ADR при старте ═══
        # Заполняет project_memory.json архитектурными решениями из git-лога
        # без необходимости вручную вызывать intel_auto_collect_adrs.
        try:
            result = intel_layer.intel_auto_collect_adrs(max_commits=100)
            logger.info(f"  📚 ADR auto-collect: {result[:120]}")
        except Exception as adr_e:
            logger.info(f"  📚 ADR auto-collect skip: {adr_e}")

        logger.info("  🧠 Intel tools registered (14 tools)")
    except Exception as e:
        logger.warning(f"  ⚠️ Intel layer not registered: {e}")


# ══════════════════════════════════════════════════════════
# Inline diagnostic tools (7 шт)
# ══════════════════════════════════════════════════════════


def _register_inline_tools(mcp, services):
    """Регистрирует 13 inline-инструментов, определённых прямо в server_tools.py.

    debug_runtime_passport, intel_get_project_context, intel_explain_project_state,
    get_runtime_counters, intel_tool_health, intel_execution_timeline, refresh_db_connection,
    notify_change, read_live_file, get_logs, get_health_report, ack_impact.
    """

    # ─── 1. debug_runtime_passport ─────────────────
    @mcp.tool("debug_runtime_passport")
    async def debug_runtime_passport() -> str:
        """Диагностика: возвращает 'паспорт' текущего процесса MCP.

        Если RUN_ID в ответе отличается от ожидаемого — значит процесс
        не перезапустился после обновления кода (Zed держит старый).
        """
        import getpass

        from src.core.passport import (
            RUN_ID as _RUN_ID,
        )
        from src.core.passport import (
            RUN_PID as _RUN_PID,
        )
        from src.core.passport import (
            RUN_STARTED_AT as _RUN_STARTED_AT,
        )
        from src.core.project_resolution import (
            ext_root as _ext_root,
        )
        from src.core.project_resolution import (
            resolve_project_root,
        )
        from src.mcp.context import (
            _BUILD_ID,
            _RUN_SOURCE_FILE,
            _default_project_root,
            _services_cache,
        )
        from src.mcp.tools.base import _is_self_index_path
        from src.utils.ui_formatter import _val, header, section

        pr = _default_project_root or resolve_project_root()

        # Bridge state — DEPRECATED (2026-08-06): LSP-сервер удалён 2026-07-20.
        _bridge_state = "<not used — LSP server removed 2026-07-20>"
        _bridge_err = None

        # Registry state
        _registry_paths: list[str] = []
        _registry_state_info: dict[str, Any] = {}
        _project_state: str = "UNKNOWN"
        try:
            from src.core.di_container import ProjectIndexerRegistry as PIRKey

            if _services_cache is not None:
                _reg = _services_cache.resolve(PIRKey)
                _registry_paths = [str(p) for p in _reg.get_all_paths()]
                _registry_state_info = _reg.get_stats()
                _st = _reg.get_state(pr)
                _project_state = _st.name
        except Exception as e:
            _project_state = f"ERROR: {e}"

        uptime_sec = round(time.time() - _RUN_STARTED_AT, 1)

        result = header("debug_runtime_passport", "ok")
        result += section("🧬 Process")
        result += f"• **RUN_ID:** `{_val(_RUN_ID)}`\n"
        result += f"• **BUILD_ID:** `{_val(_BUILD_ID, '<no git>')}`\n"
        result += f"• **PID:** `{_RUN_PID}`\n"
        result += f"• **Started:** `{datetime.fromtimestamp(_RUN_STARTED_AT).isoformat()}`\n"
        result += f"• **Uptime:** `{uptime_sec}s`\n"
        result += f"• **Source:** `{_val(_RUN_SOURCE_FILE)}`\n"
        result += f"• **User:** `{getpass.getuser()}`\n"
        result += section("🗂 Project")
        result += f"• **CWD:** `{_val(str(Path.cwd().resolve()))}`\n"
        result += f"• **Ext Root:** `{_val(str(_ext_root))}`\n"
        result += f"• **Default Project:** `{_val(str(pr))}`\n"
        result += f"• **Project State:** `{_val(_project_state)}`\n"
        result += section("🔗 Bridge")
        result += f"• **State:** {_val(_bridge_state)}\n"
        if _bridge_err:
            result += f"• **Error:** `{_val(_bridge_err)}`\n"
        result += section("📦 Registry")
        result += f"• **Paths:** {', '.join(_registry_paths) if _registry_paths else '—'}\n"
        result += f"• **Cached Projects:** `{_registry_state_info.get('cached_projects', 0)}`\n"
        result += f"• **Cache Hits:** `{_registry_state_info.get('cache_hits', 0)}`\n"
        result += f"• **Cache Misses:** `{_registry_state_info.get('cache_misses', 0)}`\n"
        result += section("🌱 Env")
        result += f"• **PROJECT_PATH:** `{_val(os.environ.get('PROJECT_PATH'))}`\n"
        result += f"• **ZED_WORKTREE_ROOT:** `{_val(os.environ.get('ZED_WORKTREE_ROOT'))}`\n"
        result += f"• **MSCODEBASE_ALLOW_SELF_INDEX:** `{_val(os.environ.get('MSCODEBASE_ALLOW_SELF_INDEX'))}`\n"
        _pp = (os.environ.get("PYTHONPATH") or "").split(os.pathsep)[0] or None
        result += f"• **PYTHONPATH[0]:** `{_val(_pp)}`\n"
        result += f"• **Self-Index Guard:** `{_val(str(_is_self_index_path(pr)))}`\n"
        return result

    # ─── 2. intel_get_project_context ─────────────
    @mcp.tool("intel_get_project_context")
    async def intel_get_project_context(project_root: str = "") -> str:
        """Единый снэпшот состояния проекта: state, index, bridge, health,
        memory (incidents/ADRs) и фоновые задачи — одним вызовом.

        Args:
            project_root: путь к проекту (по умолчанию — текущий проект).

        Returns:
            JSON со всей известной информацией о проекте.
        """
        from src.core.intelligence.project_context import ProjectContext
        from src.core.project_resolution import resolve_project_root
        from src.mcp.context import _default_project_root

        _default = _default_project_root or resolve_project_root()
        target = Path(project_root).resolve() if project_root else _default
        ctx = ProjectContext(target, services)
        snap = await ctx.capture()
        return json.dumps(snap.to_dict(), ensure_ascii=False, indent=2)

    # ─── 3. intel_explain_project_state ───────────
    @mcp.tool("intel_explain_project_state")
    async def intel_explain_project_state(project_root: str = "") -> str:
        """Человекочитаемый диагноз состояния проекта.

        Args:
            project_root: путь к проекту (по умолчанию — текущий).

        Returns:
            Текстовый диагноз с состоянием каждого слоя.
        """
        from src.core.intelligence.project_context import ProjectContext
        from src.core.project_resolution import resolve_project_root
        from src.core.runtime_coordinator import RuntimeCoordinator
        from src.mcp.context import _default_project_root

        _default = _default_project_root or resolve_project_root()
        target = Path(project_root).resolve() if project_root else _default

        coord = RuntimeCoordinator(services)
        verdict = await coord.can_execute(target)

        ctx = ProjectContext(target, services)
        snap = await ctx.capture()

        lines = [
            f"📂 Project: {target}",
            "",
            f"=== State: {verdict.state} ===",
            "",
        ]
        if verdict.ok:
            lines.append("✅ Ready to execute")
        else:
            lines.append(f"❌ Cannot execute: {verdict.reason}")
            lines.append(f"   {verdict.detail}")

        lines.append("")
        lines.append("── Index ──")
        lines.append(f"  Chunks: {snap.index_chunks or 0}")
        lines.append(f"  Files:  {snap.index_files or 0}")
        lines.append(f"  Symbols: {snap.index_symbols or 0}")
        lines.append(f"  Embedder: {snap.index_embedder or 'N/A'}")
        lines.append("")
        lines.append("── Bridge ──")
        lines.append("  ⚪ LSP bridge deprecated (LSP server removed 2026-07-20)")
        lines.append("")
        lines.append("── Runtime ──")
        lines.append(f"  PID: {snap.runtime_pid or 'N/A'}")
        lines.append(f"  Uptime: {snap.runtime_uptime or 0}s")
        lines.append("")
        lines.append("── Health ──")
        if snap.health_ok:
            lines.append("  ✅ OK")
        if snap.health_warnings:
            for w in snap.health_warnings[:5]:
                lines.append(f"  ⚠️  {w}")
        if snap.health_errors:
            for e in snap.health_errors[:5]:
                lines.append(f"  ❌ {e}")
        lines.append("")
        lines.append("── Memory ──")
        lines.append(f"  Incidents: {snap.memory_incidents}")
        lines.append(f"  ADRs: {snap.memory_adrs}")
        lines.append(f"  Known issues: {snap.memory_known_issues}")
        if verdict.warnings:
            lines.append("")
            lines.append("── Warnings ──")
            for w in verdict.warnings:
                lines.append(f"  ⚠️  {w}")
        if verdict.requires_reindex:
            lines.append("")
            lines.append("── Action Required ──")
            lines.append(
                "  Run intel_trigger_reindex() then check status via intel_get_job_status()"
            )

        # system_alerts: однократная доставка (Атомарный collect_and_clear —
        # если memory-тул забрал первым, здесь уже пусто).
        try:
            from src.core.intelligence.alert_store import get_alert_store
            from src.utils.ui_formatter import format_system_alerts

            alerts = get_alert_store(target).collect_and_clear()
            alert_text = format_system_alerts(alerts)
            if alert_text:
                lines.append("")
                lines.append(alert_text.rstrip())
        except Exception as e:  # noqa: BLE001 — алерты не роняют диагноз
            logger.warning(f"explain_project_state: alerts недоступны: {e}")

        return chr(10).join(lines)

    # ─── 4. get_runtime_counters ──────────────────
    @mcp.tool("get_runtime_counters")
    async def get_runtime_counters() -> str:
        """Возвращает счётчики runtime: сколько запросов выполнено,
        сколько отклонено и по какой причине.

        Если blocked > 5% от calls — архитектура требует внимания.
        """
        from src.core.runtime_coordinator import get_counters
        from src.utils.i18n import _
        from src.utils.ui_formatter import header, section

        counters = get_counters()
        result = header("Runtime Counters", "ok")
        result += section(_("📊 Состояние"))
        calls = counters.get("can_execute_calls", 0)
        ready = counters.get("verdict_ready", 0)
        if calls == 0:
            # BS: «Blocked 100%» при 0 проверок — артефакт деления на max(1,0).
            result += _(
                "• **Checks:** 0 — данных нет (RuntimeCoordinator ещё не вызывался)\n"
            )
        else:
            blocked_pct = round((1 - ready / calls) * 100, 1)
            result += _(
                "• **Checks:** {calls} | **Ready:** {ready} | **Blocked:** {blocked}%\n",
                calls=calls,
                ready=ready,
                blocked=blocked_pct,
            )
        result += section(_("🚫 Блокировки"))
        for k, v in counters.items():
            if k.startswith("verdict_blocked_") and v:
                reason = k.replace("verdict_blocked_", "").replace("_", " ")
                result += f"• {reason}: {v}\n"
        result += section(_("⚠️ Предупреждения"))
        has_warnings = False
        for k, v in counters.items():
            if k.startswith("warnings_") and v:
                w = k.replace("warnings_", "").replace("_", " ")
                result += f"• {w}: {v}\n"
                has_warnings = True
        if not has_warnings:
            result += _("• No warnings\n")
        result += section(_("⏱ Производительность"))
        result += _("• **Wait:** {time:.1f}s\n", time=counters.get("total_wait_time_sec", 0))
        return result

    # ─── 5. intel_tool_health ─────────────────────
    @mcp.tool("intel_tool_health")
    async def intel_tool_health() -> str:
        """Панель здоровья инструментов:成功率, latency, confidence, routes."""
        from src.core.error_handler import get_global_idle_metrics, get_tool_metrics_summary
        from src.utils.i18n import _

        metrics = get_tool_metrics_summary()
        if not metrics:
            return _("📊 **Tool Health**") + "\n" + _("No data yet")

        idle = get_global_idle_metrics()
        lines = [_("📊 **Tool Health**") + "\n"]
        lines.append(
            _(
                "⏱ Idle: {idle}% | Active: {active}% | Calls: {calls}",
                idle=idle["idle_pct"],
                active=idle["active_pct"],
                calls=idle["total_calls"],
            )
            + "\n"
        )
        lines.append("| Tool | Health | Calls | P50 | P95 | Repeat | Routes |")
        lines.append("|------|--------|-------|-----|-----|--------|--------|")

        for m in metrics:
            name = m["tool"]
            calls = m["calls"]
            errors = m["errors"]
            if calls == 0:
                ok_rate = "нет данных"
                bars = "░" * 10
            else:
                ok_rate = ((calls - errors) / calls) * 100
                bars = "█" * int(ok_rate / 10) + "░" * (10 - int(ok_rate / 10))
            p50 = f"{m['p50_ms']:.0f}ms" if m.get("p50_ms") else "—"
            p95 = f"{m['p95_ms']:.0f}ms" if m.get("p95_ms") else "—"
            repeat = m.get("repeat_pct", 0)
            routes = m.get("route", {})
            route_str = ", ".join(f"{k}={v}" for k, v in sorted(routes.items())) if routes else "—"
            ok_display = f"{ok_rate:.0f}%" if isinstance(ok_rate, (int, float)) else ok_rate
            lines.append(
                f"| {name} | {bars} {ok_display} | {calls} | {p50} | {p95} | {repeat:.0f}% | {route_str} |"
            )

        return "\n".join(lines)

    # ─── 7. intel_execution_timeline ──────────────
    @mcp.tool("intel_execution_timeline")
    async def intel_execution_timeline(limit: int = 15) -> str:
        """Лента последних действий системы (имплиситный success signal).

        Args:
            limit: сколько последних записей показать (по умолчанию 15, макс 50).

        Returns:
            Таблица с хронологией вызовов.
        """
        from src.core.error_handler import get_execution_timeline
        from src.utils.i18n import _

        timeline = get_execution_timeline()
        if not timeline:
            return _("📋 **Execution Timeline**") + "\n" + _("No data yet")

        limit = min(max(limit, 1), 50)
        recent = timeline[-limit:]

        lines = [_("📋 **Execution Timeline**") + "\n"]
        lines.append("| Time | Tool | ms | Status | Route | Confidence | Results |")
        lines.append("|------|------|----|--------|-------|------------|---------|")

        for e in recent:
            status = "✅" if e["ok"] else "❌"
            route = e["route"] or "—"
            conf = f"{e['confidence']:.2f}" if e["confidence"] is not None else "—"
            res = str(e["results"]) if e["results"] is not None else "—"
            lines.append(
                f"| {e['time']} | {e['tool']} | {e['ms']}ms | {status} | {route} | {conf} | {res} |"
            )

        return "\n".join(lines)

    # ─── 7. refresh_db_connection ─────────────────
    @mcp.tool("refresh_db_connection")
    async def refresh_db_connection() -> str:
        """Сбрасывает handle БД и переподключается к LanceDB.

        Вызывать после внешних миграций (drop_table, add_columns)
        или когда таблица повреждена. Не требует перезапуска MCP.
        """
        try:
            from src.mcp.tools.base import resolve_indexer_for_request

            indexer = resolve_indexer_for_request(services)
            if indexer is None:
                return error_json(
                    ErrorCode.INDEX_NOT_READY,
                    "No active indexer",
                    details={"tool": "refresh_db_connection"},
                )
            db_manager = getattr(indexer, "db_manager", None)
            if db_manager is None:
                return error_json(
                    ErrorCode.INTERNAL,
                    "db_manager not found on indexer",
                    details={"tool": "refresh_db_connection"},
                )
            # Red-team 2026-12-03: reset_connection может дропнуть/создать
            # таблицу и прогнать миграции — это запись. Только держатель lock.
            _lock = getattr(db_manager, "_db_lock", None)
            if _lock is None or not _lock.is_held():
                return error_json(
                    ErrorCode.DATABASE_LOCKED,
                    "refresh_db_connection отклонён: этот процесс не держит "
                    "PID-lock БД (read-only окно).",
                    details={"tool": "refresh_db_connection"},
                )
            db_manager.reset_connection()
            count = db_manager.table.count_rows() if db_manager.table else 0
            # Consistency Engine (WS2): соединение пересоздано успешно.
            try:
                from src.core.consistency import get_consistency_tracker

                get_consistency_tracker().mark_consistent(
                    "index", "refresh_db_connection ok"
                )
            except Exception:  # noqa: BLE001
                pass
            return f"✅ DB connection refreshed. Table: {db_manager.table_name} ({count} rows)"
        except Exception as e:
            return error_json(ErrorCode.INTERNAL, f"refresh_db_connection failed: {e}", details={"tool": "refresh_db_connection"})

    # ─── 8. notify_change (standalone) ─────────────
    @mcp.tool("notify_change")
    async def notify_change(
        file_path: str,
        project_root: str = "",
        kwargs: Optional[Dict[str, Any]] = None,
    ) -> str:
        """Обновляет индекс одного файла через LSP VFS или диск.

        P0: замыкает workflow edit → notify → reindex. Доступен напрямую
        (также работает через hub-инструмент index(action="notify")).

        Args:
            file_path: путь к файлу (абсолютный или относительно корня проекта).
            project_root: явный проект; без него — активный.
            kwargs: опциональные доп. параметры.
        """
        from src.mcp.tools.indexing_tools import NotifyChangeTool

        tool = NotifyChangeTool(services)
        return await NotifyChangeTool.execute.__wrapped__(
            tool, file_path=file_path, project_root=project_root, kwargs=kwargs
        )

    # ─── 9. read_live_file (standalone) ────────────
    @mcp.tool("read_live_file")
    async def read_live_file(
        absolute_path: str = "",
        file_path: str = "",
        start_line: int = 0,
        end_line: int = 0,
        project_root: str = "",
    ) -> dict:
        """Читает файл из памяти LSP (включая несохранённые изменения).

        Доступен напрямую (также через system(action="read")).

        Args:
            absolute_path: абсолютный путь к файлу (Windows формат).
            file_path: относительный путь от корня проекта.
            start_line: первая строка (1-indexed). 0 = с начала.
            end_line: последняя строка (включительно). 0 = до конца.
            project_root: явный корень для относительного file_path; без него —
                активный проект.
        """
        from src.mcp.tools.system_tools import ReadLiveFileTool

        tool = ReadLiveFileTool(services)
        return await ReadLiveFileTool.execute.__wrapped__(
            tool,
            absolute_path=absolute_path,
            file_path=file_path,
            start_line=start_line,
            end_line=end_line,
            project_root=project_root,
        )

    # ─── 10. get_logs (standalone) ─────────────────
    @mcp.tool("get_logs")
    async def get_logs(project_root: str = "", kwargs: Optional[Dict[str, Any]] = None) -> dict:
        """Возвращает последние ошибки и предупреждения из логов проекта.

        Доступен напрямую (также через system(action="logs")).

        Args:
            project_root: путь к проекту (по умолчанию — текущий).
            kwargs: опциональные доп. параметры.
        """
        from src.mcp.tools.system_tools import GetLogsTool

        tool = GetLogsTool(services)
        return await GetLogsTool.execute.__wrapped__(tool, project_root=project_root, kwargs=kwargs)

    # ─── 11. get_health_report (standalone) ────────
    @mcp.tool("get_health_report")
    async def get_health_report(
        project_root: str = "", kwargs: Optional[Dict[str, Any]] = None
    ) -> dict:
        """Полная диагностика системы: индекс, bridge, health, providers.

        Доступен напрямую (также через system(action="health")).

        Args:
            project_root: путь к проекту (по умолчанию — текущий).
            kwargs: опциональные доп. параметры.
        """
        from src.mcp.tools.system_tools import GetHealthReportTool

        tool = GetHealthReportTool(services)
        return await GetHealthReportTool.execute.__wrapped__(
            tool, project_root=project_root, kwargs=kwargs
        )

    @mcp.tool("dual_arm_health_check")
    async def dual_arm_health_check(
        project_root: str = "", kwargs: Optional[Dict[str, Any]] = None
    ) -> dict:
        """Двухрукая проверка здоровья (mutation + health).

        Negative arm: mutmut mutation testing — обязан падать на введённом дефекте.
        Positive arm: get_health_report — обычная диагностика.

        Negative control (правило Тома): guard, который не умеет падать, бесполезен.
        mutmut требует fork() — на Windows работает ТОЛЬКО в WSL.
        CI (ubuntu matrix): полный mutmut run; локально: MSCODEBASE_MUTMUT=1 + WSL.
        Без WSL / отключено — Arm 1 пропускается с warning, Arm 2 выполняется.
        """
        from src.mcp.tools.system_tools import DualArmHealthCheckTool

        tool = DualArmHealthCheckTool(services)
        return await DualArmHealthCheckTool.execute.__wrapped__(
            tool, project_root=project_root, kwargs=kwargs
        )

    # ─── 12. ack_impact (standalone) ───────────────
    @mcp.tool("ack_impact")
    async def ack_impact(file_path: str, impact_token: str) -> dict:
        """Подтверждает осведомлённость о влиянии изменений в файле.

        Вызывается после impact_analysis(). Открывает окно (TTL=600s),
        в течение которого write-операции на файле разрешены.
        Доступен напрямую (также через write(action="ack")).

        Args:
            file_path: путь к файлу, чьё влияние подтверждается.
            impact_token: HMAC-токен из ответа impact_analysis или guard DENY.
        """
        from src.core.modification_guard import ack_impact as _ack_impact

        return _ack_impact(file_path, impact_token)

    logger.info("  🔧 Inline diagnostic tools registered (13 tools)")


# ══════════════════════════════════════════════════════════
# Системный промпт
# ══════════════════════════════════════════════════════════


def register_system_prompt(mcp):
    """Регистрирует mscodebase-rules prompt для AI-агента."""
    mcp_prompt_text = """
# MSCODEBASE INTELLIGENCE CORE SYSTEM RULES

You operate under a strict deterministic execution matrix...

## 1. MCP PRIORITY RULES
- For ANY question about code → `search_code` FIRST
- If `get_index_status` returns chunks=0 → index_project_dir first
- If chunks > 0 → search_code for semantic, get_symbol_info for exact

## 2. RECONNAISSANCE BEFORE ACTION
- NEVER guess line numbers. Use get_symbol_info or grep before read_file.
- CONTEXT BUDGET: maximum 50 lines per read_file call.
- NEVER ingest entire files.

## 3. DOCUMENTATION (living docs, auto-updated)
- **`docs/generated/MODULE_INDEX.md`** — полная карта символов/callers/callees
  Читать ПЕРЕД архитектурными изменениями. Обновляется автоматически.
- **`auto_update_docs(project_root, action)`** — принудительное обновление
  Вызывать ПОСЛЕ любых изменений кода, если docs могли устареть.
- **Триггеры автодокументации:**
  • После реиндекса — сама обновляется (дёргать не надо)
  • Idle >5s — проверяет и обновляет
  • Pre-commit — verify_diary + stale_detector + generate_docs
- **`bump_version(project_root, part)`** — обновление версии + CHANGELOG
  Вызывать с `dry_run=true` сначала, потом без dry_run.
- **`generate_docs(project_root)`** — генерирует MODULE_INDEX.md (DEPRECATED, используй auto_update_docs)

## 4. ERROR HANDLING
- If MCP tool returns error → pivot, don't retry same params
- Use get_logs for diagnostics
- Report exact error signatures

## 5. PATH PROTOCOL
- Native Windows paths (backslashes) for MCP tools
- Relative paths for notify_change (from project root)
- Absolute paths for project_root params
"""
    mcp.prompt(
        name="mscodebase-rules",
        description="Системные правила для работы с кодовой базой MSCodeBase",
    )(lambda: mcp_prompt_text)
