"""Поисковые инструменты: search_code, get_symbol_info, impact_analysis.

ИСПРАВЛЕНО (v2):
- _auto_search: заменена русская грамматическая эвристика на токен-базированную
- Добавлена поддержка английских индикаторов сложности
- search_code возвращает JSON с полями status + results
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from datetime import datetime
from typing import Any, Dict, Optional

from src.config.settings import get_config
from src.core.di_container import ServiceCollection
from src.core.error_handler import error_boundary
from src.core.search.query_plan import apply_plan_boosts, build_plan
from src.mcp.tools.base import MCPTool
from src.utils.i18n import _
from src.utils.ui_formatter import format_search_code

logger = logging.getLogger("mscodebase_server.search_tools")

# Виды узлов, у которых граф вызовов не имеет смысла. Deny-list, а не
# whitelist: индексатор эмитит function_item/impl_item/interface_declaration и
# другие виды, которых в списке разрешённых не было бы, и ответ утверждал
# «граф вызовов не применим», печатая список callers (ревью #157, major 1).
_NON_CALLABLE_KINDS = frozenset({
    "variable", "constant", "property", "field", "enum_member", "enum_variant",
    "key", "module_docstring",
})


def _render_explain(trace_data: dict, limit: int) -> str:
    """Render a SearchTracer dict as the markdown Explain block.

    Used by every dict-returning route (fast/quality/plan/docs): before
    2026-11-09 the block lived inside one branch, so `explain=true` silently
    returned no trace whenever the docs router answered.
    """
    lines = ["\n---\n### 🔍 Explain Trace\n"]
    timing = trace_data.get("stage_timing_ms", {})
    if timing:
        lines.append("**Stage timing:**\n")
        for stage, ms in sorted(timing.items()):
            try:
                lines.append(f"  • `{stage}`: {float(ms):.0f}ms\n")
            except (TypeError, ValueError):
                lines.append(f"  • `{stage}`: {ms}\n")

    def _safe_float(value, default=0.0):
        try:
            return float(value)
        except (TypeError, ValueError):
            return default

    for chunk in trace_data.get("chunks", [])[:limit]:
        file_path = chunk.get("file_path", "?")
        position = chunk.get("final_position", "?")
        score_raw = chunk.get("final_score", "N/A")
        try:
            score_str = f"{float(score_raw):.6f}"
        except (TypeError, ValueError):
            score_str = str(score_raw)
        lines.append(f"\n**#{position}** `{file_path}` score={score_str}\n")
        if "bm25_rank" in chunk:
            lines.append(
                f"  • BM25 rank={chunk['bm25_rank']} -> RRF={chunk.get('bm25_rrf', 'N/A')}\n"
            )
        if "dense_rank" in chunk:
            lines.append(
                f"  • Dense rank={chunk['dense_rank']} -> RRF={chunk.get('dense_rrf', 'N/A')}\n"
            )
        if "mmr_similarity_penalty" in chunk:
            selected = "✓" if chunk.get("mmr_selected") else "—"
            lines.append(
                f"  • MMR penalty={_safe_float(chunk['mmr_similarity_penalty']):.4f} [{selected}]\n"
            )
        if "bucket_weight" in chunk and chunk["bucket_weight"] != 1.0:
            lines.append(
                f"  • Bucket weight={chunk['bucket_weight']} (ext={chunk.get('bucket_ext', '')})\n"
            )
        if "co_change_boost" in chunk and chunk["co_change_boost"] != 1.0:
            lines.append(f"  • Co-change boost x{chunk['co_change_boost']}\n")
        if chunk.get("reranker_applied"):
            lines.append(
                f"  • Reranker: {chunk.get('reranker_score_before', 'N/A')} -> "
                f"{chunk.get('reranker_score_after', 'N/A')}\n"
            )
    return "".join(lines)


# ══════════════════════════════════════════════════════════
# Adaptive search budget (CodeGraph-inspired)
# Размер ответа подстраивается под размер проекта.
# ══════════════════════════════════════════════════════════


def _get_search_budget(searcher) -> int:
    """Возвращает оптимальный limit для search_code под размер проекта.

    Маленькие проекты (<500 файлов): меньше результатов (быстрее, дешевле).
    Большие проекты (>15000 файлов): больше результатов (чтобы не потерять).
    """
    try:
        indexer = getattr(searcher, 'indexer', None)
        if indexer is None:
            return 6
        cache = getattr(indexer, '_cached_unique_files', None)
        if isinstance(cache, set):
            count = len(cache)
        elif isinstance(cache, int):
            count = cache
        else:
            status = indexer.get_status() if hasattr(indexer, 'get_status') else {}
            count = status.get('unique_files', 0) if isinstance(status, dict) else 0
            count = count or 0

        # CodeGraph-inspired budget:
        if count == 0:
            return 6
        elif count < 500:
            return 4
        elif count < 5000:
            return 6
        elif count < 15000:
            return 8
        else:
            return 10
    except Exception:
        return 6


# ══════════════════════════════════════════════════════════
# Staleness checker (CodeGraph-inspired)
# Предупреждает, если индекс мог устареть после индексации.
# ══════════════════════════════════════════════════════════

# Время старта MCP-сервера (для сравнения с indexed_at)
_MCP_START_TIME = time.time()


def _get_stale_warning(searcher) -> str:
    """Проверяет, актуален ли индекс, и возвращает предупреждение если нет.

    Стратегия (без полного сканирования файлов):
    1. Берём самый свежий indexed_at из LanceDB
    2. Если MCP запущен ПОСЛЕ последней индексации — файлы могли измениться
    3. Показываем баннер один раз ("may be stale")
    """
    try:
        # Reindex fast-fail (инцидент 2026-08-25): во время переиндексации
        # таблица пересоздаётся — sync-чтение LanceDB на loop-потоке блокирует
        # event loop (или падает 'Not found'). Баннер не обязателен во время
        # переиндексации — молчим мгновенно.
        if callable(getattr(searcher, "_reindex_fast_fail", None)):
            try:
                if searcher._reindex_fast_fail() is True:
                    return ''
            except Exception:  # noqa: BLE001 — баннер не роняет поиск
                pass
        indexer = getattr(searcher, 'indexer', None)
        if indexer is None or not hasattr(indexer, 'table') or indexer.table is None:
            return ''
        # Быстрый запрос: max(indexed_at) через SQL
        table = indexer.table
        result = table.search().select(["indexed_at"]).limit(1).to_pandas()
        if result.empty:
            return ''
        latest = str(result["indexed_at"].iloc[0])
        if not latest:
            return ''
        try:
            latest_dt = datetime.fromisoformat(latest)
            latest_ts = latest_dt.timestamp()
        except Exception:
            return ''

        if _MCP_START_TIME > latest_ts + 10:  # 10s запас на погрешность
            return ''  # молчим, если старт был после последней индексации (всё свежее)

        elapsed = time.time() - latest_ts
        if elapsed > 3600:  # >1 часа
            return '⚠️ Index may be stale (last indexed >1h ago). Run intel_trigger_reindex or wait for next auto-sync.\n'
        elif elapsed > 600:  # >10 мин
            return '⚠️ Index may be stale (last indexed >10min ago). Consider re-indexing if files changed.\n'
        return ''
    except Exception:
        return ''


def _is_complex_query(query: str) -> bool:
    """Определяет, нужен ли Agentic Search (vs простой векторный).

    ★ИСПРАВЛЕНО★: вместо русско-специфичных regex используем:
    1. Длину токенов (> 8 слов → complex)
    2. Многофасетные вопросы (multiple question words)
    3. Наличие query-слов (and, also, how, why, compare, difference, etc.)
    """
    query_lower = query.lower()

    # 1. Короткий запрос (≤ 5 слов) — всегда simple
    token_count = len(query.split())
    if token_count <= 5:
        return False

    # 2. Длинный запрос (> 15 слов) — всегда complex
    if token_count > 15:
        return True

    # 3. Multi-question words: "how and why", "find and compare", etc.
    complex_words = {
        "и",
        "а",
        "также",
        "плюс",  # Russian
        "and",
        "also",
        "plus",
        "both",  # English conjunctives
        "how",
        "why",
        "compare",  # Question/analysis words
        "difference",
        "between",
        "explain",  # Deep analysis indicators
        "related",
        "depends",
        "impact",  # Graph-needed words
    }
    word_count = sum(1 for w in complex_words if w in query_lower)

    # 4. Наличие запятых (перечисление) + длина
    comma_count = query.count(",")
    has_multiple_entities = comma_count >= 2

    # 5. Фразы-инструкции (анализ связей)
    phrase_indicators = [
        "как работает",
        "почему падает",
        "проанализируй связь",
        "how does",
        "why does",
        "analyze the relationship",
        "find all",
        "what is the difference",
    ]
    has_phrase = any(p in query_lower for p in phrase_indicators)

    return word_count >= 2 or has_multiple_entities or has_phrase or token_count > 50


# ══════════════════════════════════════════════════════════
# Search Tools
# ══════════════════════════════════════════════════════════


class SearchCodeTool(MCPTool):
    """search_code — семантический поиск по коду (vector + BM25 + agentic)."""

    def __init__(self, services: ServiceCollection):
        super().__init__(services, tool_name="search_code")
        self._hot_reload_task: Optional[asyncio.Task] = None

    # No retry: a slow embedder made a failed fast query wait 2×15 s (red-team
    # 2026-12-05). One bounded attempt returns the timeout to the agent.
    @error_boundary("search_code", timeout_ms=15000, max_retries=0)
    async def execute(
        self,
        query: str,
        mode: str = "auto",
        limit: int = 6,
        filter_layer: Optional[str] = None,
        intent_hint: str = "auto",
        explain: bool = False,
        project_root: str = "",
        primary_query: str = "",
        primary: str = "",
        must_include: Optional[list[str]] = None,
        symbols: Optional[list[str]] = None,
        intent: str = "",
        kwargs: Optional[Dict[str, Any]] = None,
    ) -> str:
        from src.core.error_handler import record_tool_result

        _pr = project_root or (kwargs or {}).get("project_root", "")
        _wall_start = time.perf_counter()
        await self.require_ready_project(explicit_project_root=_pr or None)

        if not query or not query.strip():
            return _("❌ Query is empty")
        # Red-team 2026-11-08: 2000-символьный запрос занял 47.5 с и вернул 0
        # результатов (BM25/эмбеддинг по мусору). Жёсткий потолок.
        if len(query) > 512:
            return _("❌ Query too long ({n} chars, max 512)", n=len(query))

        # P1: Adaptive search budget (CodeGraph-inspired)
        # Адаптируем limit под размер проекта если не указан явно.
        searcher = self.resolve_searcher(explicit_project_root=_pr or None)
        adaptive_limit = _get_search_budget(searcher)
        effective_limit = limit if limit != 6 else adaptive_limit

        # P3: Staleness check
        stale_banner = _get_stale_warning(searcher)

        # KI-109: Incremental Hot-Reload — перед поиском сверяем актуальность
        # индекса (stat-first + hot-reload изменённых/новых файлов в фоне).
        # Дебаунс внутри FreshnessChecker (FRESHNESS_INTERVAL_SEC), skip при полном reindex.
        _hot_start = time.perf_counter()
        await self._maybe_hot_reload()
        _hot_ms = (time.perf_counter() - _hot_start) * 1000
        # === Project header ===
        project_header = self._project_header(explicit_project_root=_pr or None)
        if filter_layer:
            project_header += _("\n🔬 Layer filter: {layer}", layer=filter_layer)
        if effective_limit != limit:
            project_header += _("\n📊 Adaptive limit: {n} results for this project size", n=effective_limit)

        result_str: str
        results_count: int = 0
        raw = None  # для телеметрии

        # === Диспетчеризация по режиму ===
        # E57: cheap automatic docs routing (BM25 margin; no LLM/router).
        # Explicit intent="code" still wins; empty intent is auto.
        if not intent:
            _auto_searcher = self.resolve_searcher(explicit_project_root=_pr or None)
            _prefers = getattr(_auto_searcher, "prefers_docs", None)
            if callable(_prefers) and _prefers(query) is True:
                intent = "docs"

        if intent == "docs":
            # E56: explicit docs intent -> dedicated docs-only FTS channel.
            # No LLM/router; agent knows it wants documentation.
            _searcher = self.resolve_searcher(explicit_project_root=_pr or None)
            _t0 = time.perf_counter()
            _docs = _searcher.search_docs(query, limit=effective_limit)
            raw = {
                "results": _docs,
                "mode": "quality",
                "timing_ms": {"total_ms": (time.perf_counter() - _t0) * 1000},
                "cache_hit": False,
                "model_info": "docs_fts",
                "rerank_timing": {},
                "query": query,
            }
            if explain:
                from src.core.search.trace import SearchTracer

                _trace = SearchTracer(query, enabled=True)
                _trace.record_stage_timing(
                    "docs_route_ms", raw["timing_ms"]["total_ms"]
                )
                raw["trace"] = _trace.to_dict()
            results_count = len(
                [r for r in _docs if SearchCodeTool._is_real_result(r)]
            )
            result_str = stale_banner + self._format_results(
                raw, "quality", project_header=project_header
            )
        elif primary_query or primary or must_include or symbols:
            # E45: agent-supplied plan — one primary query + exact boosts.
            # `primary` is the field name plan_search emits; `primary_query`
            # is this tool's historical name. Accept both (F6, 2026-12-05).
            _searcher = self.resolve_searcher(explicit_project_root=_pr or None)
            _q = (primary_query or primary or "").strip() or query
            _t0 = time.perf_counter()
            _pool = await _searcher.hybrid_search_async(
                _q,
                limit=max(30, effective_limit * 4),
                expand=False,
                layer=filter_layer,
                intent_hint=intent or intent_hint,
            )
            _boosted = apply_plan_boosts(
                _pool, must_include, symbols
            )[:effective_limit]
            raw = {
                "results": _boosted,
                "mode": "quality",
                "timing_ms": {"total_ms": (time.perf_counter() - _t0) * 1000},
                "cache_hit": False,
                "model_info": "plan",
                "rerank_timing": {},
                "query": _q,
            }
            if explain:
                from src.core.search.trace import SearchTracer

                _trace = SearchTracer(_q, enabled=True)
                _trace.record_stage_timing(
                    "plan_ms", raw["timing_ms"]["total_ms"]
                )
                raw["trace"] = _trace.to_dict()
            results_count = len(
                [r for r in _boosted if SearchCodeTool._is_real_result(r)]
            )
            result_str = stale_banner + self._format_results(
                raw, "quality", project_header=project_header
            )
        elif mode in ("fast", "quality", "smart"):
            # INC-6D31: sync search_with_mode — в отдельный поток (asyncio.to_thread).
            # Внутри (hybrid_search) в этом потоке НЕТ running loop → берётся ветка
            # asyncio.run(hybrid_search_async) напрямую — тот путь, который
            # доказанно работает в живом MCP (health-check synthetic monitoring).
            # Старая ветка (search_with_mode в main-loop потоке) блокировала loop
            # на future.result(30) и могла отравить общий _sync_executor
            # застрявшими asyncio.run-тасками → все последующие quality-поиски
            # падали в 30s-таймаут, а веб-инструменты висли.
            _searcher = self.resolve_searcher(explicit_project_root=_pr or None)
            raw = await asyncio.to_thread(
                _searcher.search_with_mode,
                query,
                mode=mode,
                limit=effective_limit,
                layer=filter_layer,
                intent_hint=intent_hint,
                explain=explain,
            )
            if isinstance(raw, str):
                result_str = stale_banner + project_header + "\n" + raw
            else:
                results_count = len(
                    [
                        r for r in raw.get("results", [])
                        if SearchCodeTool._is_real_result(r)
                    ]
                )
                result_str = stale_banner + self._format_results(
                    raw, mode, project_header=project_header
                )

        elif mode == "deep":
            raw = None  # deep_search возвращает str
            result_str = (
                stale_banner
                + project_header
                + "\n"
                + await asyncio.to_thread(
                    self.resolve_searcher(explicit_project_root=_pr or None).deep_search, query, limit=effective_limit
                )
            )

        elif mode == "context":
            raw = None  # context_search возвращает str
            result_str = (
                stale_banner
                + project_header
                + "\n"
                + self.resolve_searcher(explicit_project_root=_pr or None).context_search(query, limit=effective_limit)
            )

        elif mode == "ask":
            # mode=ask: генерация ответа через phi-4
            # В light profile — fallback на quality (защита от CPU-фриза)
            perf_config = get_config().performance
            if perf_config.is_light_profile:
                logger.info(
                    "mode=ask заблокирован в light profile. "
                    "Переключение на mode=quality."
                )
                raw = await asyncio.to_thread(
                    self.resolve_searcher(explicit_project_root=_pr or None).search_with_mode,
                    query,
                    mode="quality",
                    limit=effective_limit,
                    layer=filter_layer,
                    intent_hint=intent_hint,
                    explain=explain,
                )
                if isinstance(raw, str):
                    result_str = stale_banner + project_header + "\n" + raw
                else:
                    results_count = len(
                        [
                            r for r in raw.get("results", [])
                            if SearchCodeTool._is_real_result(r)
                        ]
                    )
                    result_str = stale_banner + self._format_results(
                        raw, mode, project_header=project_header
                    )
            else:
                raw = None  # ask_async возвращает str
                result_str = (
                    stale_banner
                    + project_header
                    + "\n"
                    + await self.resolve_searcher(explicit_project_root=_pr or None).ask_async(query, limit=effective_limit)
                )

        else:
            # auto
            raw = None  # auto возвращает str
            since = kwargs.get("since") if kwargs else None
            before = kwargs.get("before") if kwargs else None
            if _is_complex_query(query):
                result_str = stale_banner + project_header + "\n" + await self._agentic_search(query, _pr)
            else:
                result_str = (
                    stale_banner
                    + project_header
                    + "\n"
                    + await asyncio.to_thread(
                        self.resolve_searcher(explicit_project_root=_pr or None).search,
                        query,
                        limit=effective_limit,
                        since=since,
                        before=before,
                        layer=filter_layer,
                    )
                )

        # Explain must survive every dict route (fast/quality/plan/docs).
        if explain and isinstance(raw, dict) and raw.get("trace"):
            result_str += _render_explain(raw["trace"], effective_limit)

        # No grep fallback here. `require_ready_project` already rejects an
        # empty index with an actionable reindex hint, so the old fallback was
        # unreachable on that path — and on a healthy index it turned a genuine
        # zero into a 9.7 s tree scan (audit 2026-12-05). `grep_fallback` stays
        # available to incident analysis, with a root-boundary guard.

        confidence = 0.85 if results_count > 0 else 0.3
        detail = f"{results_count} results, mode={mode}"
        if filter_layer:
            detail += f", layer={filter_layer}"
        if intent_hint and intent_hint != "auto":
            detail += f", intent={intent_hint}"
        # Добавляем модель из результата поиска
        if isinstance(raw, dict):
            mi = raw.get("model_info")
            if mi:
                detail += f", models={mi}"
                if raw.get("cache_hit"):
                    detail += " (cached)"
            # Per-stage timing
            rt = raw.get("rerank_timing", {})
            if rt:
                s1 = rt.get("stage1_ms", 0)
                s2 = rt.get("stage2_ms", 0)
                if s1 or s2:
                    detail += f", stages: emb={int(s1)}ms llm={int(s2)}ms tot={int(rt.get('total_ms', 0))}ms"
        record_tool_result(
            "search_code",
            route=mode,
            confidence=confidence,
            results_count=results_count,
            detail=detail,
        )

        # Next-step hint (Axon pattern, audit.md п.5): ведёт агента к
        # следующему действию вместо плоского списка результатов.
        if results_count > 0:
            result_str = result_str.rstrip() + (
                "\n\n💡 **next_step:** для графа вызовов символа используйте "
                "`get_symbol_info`; для оценки влияния — `impact_analysis`"
            )
        else:
            result_str = result_str.rstrip() + (
                "\n\n💡 **next_step:** результатов нет — уточните запрос "
                "или используйте `graph_query` для структурного поиска"
            )

        # Agent-first hints (audit 2026-11-09). A docs-only answer looks like a
        # result while the code stays unfound; the tool says it out loud instead
        # of letting the agent trust it. Two different causes, two actions.
        _files = []
        if isinstance(raw, dict):
            _files = [
                str((r.get("metadata") or {}).get("file") or "")
                for r in (raw.get("results") or [])
            ]
            _files = [f for f in _files if f]
        from src.core.search.doc_paths import is_doc_path

        if _files and all(is_doc_path(f) for f in _files):
            if re.search(r"[А-Яа-яЁё]", query):
                result_str = result_str.rstrip() + (
                    "\n\n💡 Запрос на русском, а код и идентификаторы — на "
                    "английском. Переформулируйте английскими терминами/именами "
                    "(`SetProjectTool`, `rerank`, `prefers_docs`): так находится "
                    "реализация, а не документация."
                )
            elif re.search(
                r"\b(where is|where does|where are|defined|definition|"
                r"implemented|function|class|method)\b",
                query,
                re.I,
            ):
                result_str = result_str.rstrip() + (
                    "\n\n💡 Похоже на вопрос о коде, а вернулись только доки. "
                    "Повторите с `intent=\"code\"` или добавьте идентификатор "
                    "(`SetProjectTool`, `rerank`, `prefers_docs`)."
                )

        # Instrumentation for the unproven 86-second call (audit 2026-11-09):
        # the reported internal time was 34 ms, so the delay happened OUTSIDE
        # the search stage. Log wall time and the hot-reload term; a number
        # without this split cannot tell "slow search" from "blocked event loop".
        _wall_ms = (time.perf_counter() - _wall_start) * 1000
        if _wall_ms >= 2000:
            logger.warning(
                "[search_code] slow call: wall=%.0fms hot_reload=%.0fms "
                "mode=%s results=%d query=%r",
                _wall_ms,
                _hot_ms,
                mode,
                results_count,
                query[:80],
            )

        return result_str

    async def _maybe_hot_reload(self) -> None:
        """KI-109: фоновая сверка актуальности индекса — ВНЕ критического пути.

        Раньше hot-reload ожидался синхронно ВНУТРИ search_code: при пачке
        новых/изменённых файлов переиндексация (parse+embed) выходила за
        15s-бюджет → timeout (инцидент 2026-09-22: 22 файла → 14s, при живом
        эмбеддере). Теперь реиндексация уходит в фон, поиск отвечает по
        текущему индексу, а свежие файлы подхватятся следующим запросом.
        """
        if self._hot_reload_task is not None and not self._hot_reload_task.done():
            return
        try:
            from src.config.settings import get_config

            interval = get_config().performance.freshness_interval_sec
            if interval <= 0:
                return
            indexer = self.resolve_indexer(explicit_project_root=None)
            if indexer is None or not hasattr(indexer, "verify_index_freshness"):
                return
            project_path = getattr(indexer, "project_path", None)
            if project_path is None:
                return
            # Дедуп: пока предыдущая bg-сверка не завершилась — не плодим.
            self._hot_reload_task = asyncio.create_task(
                self._run_hot_reload_bg(indexer, project_path)
            )
        except Exception as _hr_err:
            logger.debug(f"Hot-reload check skipped: {_hr_err}")

    async def _run_hot_reload_bg(self, indexer: Any, project_path: Any) -> None:
        """Фоновый hot-reload (KI-109): не блокирует search_code."""
        try:
            n = await asyncio.to_thread(indexer.verify_index_freshness, project_path)
            if n:
                logger.info(f"🧲 Hot-reload (bg): переиндексировано {n} файлов")
        except Exception as _bg_err:
            logger.debug(f"Hot-reload (bg) failed: {_bg_err}")

    async def _agentic_search(self, query: str, project_root: str = "") -> str:
        """Agentic Code Search с декомпозицией и связями.

        Multi-window (INC-6BCB-v2): self.searcher / self.symbol_index
        НЕ существуют в базовом MCPTool (Indexer per-project → Searcher
        per-project). Резолвим через resolve_searcher() / resolve_symbol_index().
        project_root: явный путь (R3TF, 2026-08-26) — искать в целевом проекте.
        """
        searcher = self.resolve_searcher(explicit_project_root=project_root or None)
        symbol_index = self.resolve_symbol_index(explicit_project_root=project_root or None)
        try:
            results, metadata = searcher.agentic_code_search(
                query,
                symbol_index=symbol_index,
                max_subqueries=4,
                limit_per_subquery=5,
                max_total_results=10,
            )
            return searcher._format_agentic_results(results, metadata)
        except Exception as e:
            logger.error(f"Agentic search failed, fallback to simple: {e}")
            return searcher.search(query, limit=6)

    @staticmethod
    def _is_real_result(r: Any) -> bool:
        """True, если результат содержит файл или текст (не placeholder/error-dict).

        INC-6C62-v2: Searcher.vector_search при сбое LanceDB возвращал
        [{"error": ...}] — data-shaped мусор, который рендерился как
        «📄 — (line , —)» и блокировал grep-fallback (count == 1).
        """
        if not isinstance(r, dict):
            return False
        meta = r.get("metadata")
        file_path = (
            meta.get("file") if isinstance(meta, dict) else r.get("file_path")
        )
        text = r.get("text_full") or r.get("text") or r.get("snippet")
        return bool(file_path or text)

    @staticmethod
    def _format_results(result: Any, mode: str, project_header: str = "") -> str:
        """Форматирует результаты поиска через единый UI-форматтер."""
        # Если search вернул ошибку (строка) — возвращаем как есть
        if isinstance(result, str):
            return (project_header + "\n" + result) if project_header else result

        # Если не dict — ничего не делаем
        if not isinstance(result, dict):
            return project_header

        results = result.get("results", [])
        timing = result.get("timing_ms", {})
        exec_ms = int(timing.get("total_ms", 0))

        query = result.get("query", f"mode={mode}")

        # Конвертируем внутрений формат результатов в формат ui_formatter
        ui_items = []
        for r in results:
            meta = r.get("metadata", {})
            if not SearchCodeTool._is_real_result(r):
                # Placeholder/error-dict — не рендерим мусор (INC-6C62-v2)
                continue
            # Убираем избыточный // File: из текста чанка — путь уже есть в заголовке
            raw_text = r.get("text_full", r.get("text", ""))
            clean_lines = [
                ln for ln in raw_text.split("\n")
                if not ln.startswith("// File:") and not ln.startswith("// File :")
            ]
            clean_text = "\n".join(clean_lines).strip()
            # Координаты хранятся 1-based на месте захвата (parser.py),
            # поэтому коррекция не нужна (BS-3 закрыт в capture-сайте).
            sl = meta.get("start_line")
            if isinstance(sl, int) and sl >= 0:
                start_line_display = sl
            else:
                # Фолбэк для старых данных/других источников без start_line
                start_line_display = meta.get("chunk_index", "")
            item = {
                "file_path": meta.get("file", r.get("file_path", "")),
                "start_line": start_line_display,
                "text": clean_text,
                "layer": meta.get("layer", ""),
                "score": r.get("final_score", r.get("score", 0)),
                # ★ Источник результата: bm25 / dense / fts5_hybrid / None.
                # Показывает, какой движок нашёл результат (AGENTS.md: видимость FTS5).
                "source": meta.get("source", ""),
            }
            # Graph context enrich (callers from SymbolIndex)
            callers = meta.get("callers")
            if callers:
                item["callers"] = callers
            callee_count = meta.get("callee_count")
            if callee_count:
                item["callee_count"] = callee_count
            ui_items.append(item)

        output = project_header + "\n" if project_header else ""
        output += format_search_code(query, ui_items, exec_ms, mode)
        return output


class GetSymbolInfoTool(MCPTool):
    """get_symbol_info — граф вызовов для символа."""

    def __init__(self, services: ServiceCollection):
        super().__init__(services, tool_name="get_symbol_info")

    @error_boundary("get_symbol_info", timeout_ms=5000)
    async def execute(
        self,
        query: str,
        project_root: str = "",
        kwargs: Optional[Dict[str, Any]] = None,
    ) -> str:
        _pr = project_root or (kwargs or {}).get("project_root", "")
        await self.require_ready_project(explicit_project_root=_pr or None)
        si = self.resolve_symbol_index(explicit_project_root=_pr or None)

        answer = self._answer(query, si)
        if answer is not None:
            return answer

        # Отличаем «символа нет» от «symbol-слой пуст»: иначе агент получает
        # мягкое "not found" и совет искать в search_code вместо переиндексации
        # (независимый express-прогон 2026-12-05: symbols=0, createApplication
        # реально есть в lib/express.js:36).
        try:
            _symbol_count = si.get_symbol_count()
        except Exception:  # noqa: BLE001 — диагностика не должна ломать ответ
            _symbol_count = -1
        if _symbol_count == 0:
            return _(
                "⚠️ **{query}** — symbol layer is empty (0 symbols).\n\n"
                "The project graph was not built, so a real symbol looks "
                "'not found'. This is not a name mismatch.\n\n"
                "💡 **next_step:** run `intel_trigger_reindex(mode='full')`, "
                "poll `intel_get_job_status`, then retry. If it still says 0, "
                "check `get_health_report`.",
                query=query,
            )

        # Индекс мог отстать: файл появился после последней сборки. Одна сверка
        # свежести (stat-sweep, ~18 мс на 1100 файлов) с бюджетом 3 с; без неё
        # «not found» врёт про символ, который в файле уже есть (issue #150).
        changed, refresh_error = await self._refresh_after_miss(_pr)
        if changed:
            si = self.resolve_symbol_index(explicit_project_root=_pr or None)
            answer = self._answer(query, si)
            if answer is not None:
                return answer + _(
                    "\n\n♻️ Index refreshed before the answer: {changed} file(s) "
                    "re-indexed, so the symbol was missing from the old index.",
                    changed=changed,
                )
            return _(
                "ℹ️ **{query}** — not found after refreshing {changed} file(s); "
                "the symbol is not declared in the project.\n\n💡 **next_step:** "
                "перепроверьте имя через `search_code` или `grep_code`.",
                query=query,
                changed=changed,
            )
        if refresh_error:
            return _(
                "ℹ️ **{query}** — not found; the symbol index may be stale "
                "(freshness check failed: {error}). If the file appeared recently, "
                "run notify_change or codebase(index).\n\n💡 **next_step:** "
                "перепроверьте имя через `search_code` или `grep_code`.",
                query=query,
                error=refresh_error,
            )
        return _(
            "ℹ️ **{query}** — not found\n\n💡 **next_step:** попробуйте "
            "`search_code` с другим запросом или `graph_query` для поиска по графу\n",
            query=query,
        )

    async def _refresh_after_miss(self, project_root: str) -> tuple[int, str]:
        """Одна сверка свежести после промаха. Возвращает (файлов, ошибка).

        Бюджет 3 с меньше таймаута инструмента (5 с): сверка не должна
        превращать «символа нет» в «таймаут инструмента».
        """
        try:
            indexer = self.resolve_indexer(explicit_project_root=project_root or None)
            project_path = getattr(indexer, "project_path", None)
            verify = getattr(indexer, "verify_index_freshness", None)
            if project_path is None or not callable(verify):
                return 0, ""
            changed = await asyncio.wait_for(
                asyncio.to_thread(verify, project_path), timeout=3.0
            )
            return int(changed or 0), ""
        except asyncio.TimeoutError:
            return 0, "timeout after 3s"
        except Exception as exc:  # noqa: BLE001 — сверка не роняет инструмент
            return 0, str(exc)

    def _answer(self, query: str, si: Any) -> Optional[str]:
        """Ответ по индексу или None, если символа там нет."""
        call_graph = si.build_call_graph(query, depth=2)

        if call_graph["definition"] or call_graph["callers"] or call_graph["callees"]:
            defs = call_graph["definition"]
            all_callers = call_graph["callers"]
            all_callees = call_graph["callees"]
            # Прямые считаем по depth, который есть в каждой реализации
            # (легаси SymbolIndex и _hybrid_build_call_graph новых полей не
            # ставят) — иначе «0 callers» печаталось рядом со списком callers.
            direct = sum(1 for c in all_callers if c.get("depth") == 1)
            total_callers = len(all_callers)
            hidden_scripts = int(call_graph.get("callers_hidden_scripts", 0) or 0)
            callees_direct = sum(1 for c in all_callees if c.get("depth") == 1)
            kinds = {str(d.get("kind", "")).lower() for d in defs if d.get("kind")}
            # Deny-list, а не whitelist: индексатор эмитит function_item,
            # impl_item, interface_declaration и др. — с whitelist ответ
            # говорил «граф не применим» и тут же печатал «Called from».
            is_callable = not kinds or bool(kinds - _NON_CALLABLE_KINDS)
            if is_callable:
                result = _(
                    "🔍 **{query}** — {defs} defs, {callers} callers, "
                    "{callees} callees\n",
                    query=query,
                    defs=len(defs),
                    callers=direct,
                    callees=callees_direct,
                )
                if total_callers > direct:
                    result += _(
                        "   ↳ всего с транзитивными: {total} (глубина 2)\n",
                        total=total_callers,
                    )
            else:
                # `_DESTRUCTIVE_PATTERNS — 0 callers` читалось как «не используется»
                # у переменной, у которой вызовов и не бывает (аудит 2026-11-18).
                result = _(
                    "🔍 **{query}** — {defs} defs; это {kinds}: граф вызовов "
                    "не применим, использования ищите через `grep_code`\n",
                    query=query,
                    defs=len(defs),
                    kinds=", ".join(sorted(kinds)) or "unknown",
                )
            if hidden_scripts:
                result += _(
                    "   ↳ ещё {n} вызов(ов) из scripts/ или experiments/ скрыто "
                    "политикой одноразовых скриптов\n",
                    n=hidden_scripts,
                )
            result += "\n"
            if defs:
                if len(defs) == 1:
                    d = defs[0]
                    result += _(
                        "📄 Definition: `{file}` line {line}\n",
                        file=d.get("file", "?"),
                        line=d.get("line", "?"),
                    )
                else:
                    result += _(
                        "🚫 **AMBIGUOUS: {count} definitions found**\n\n",
                        count=len(defs),
                    )
                    for i, d in enumerate(defs[:10]):
                        result += (
                            f"   {i+1}. `{d.get('file', '?')}` "
                            f"line {d.get('line', '?')} ({d.get('kind', '?')})\n"
                        )
                    if len(defs) > 10:
                        result += _("   … показаны 10 из {n}\n", n=len(defs))
                    result += (
                        "\n💡 Specify an explicit `file_path` to disambiguate.\n"
                    )
            if all_callers:
                result += _("\n⬆️ **Called from:**\n")
                for c in all_callers[:5]:
                    result += f"   • `{c.get('symbol', '?')}` → {c.get('file', '?')}:{c.get('line', '?')}\n"
                if len(all_callers) > 5:
                    result += _("   … показаны 5 из {n}\n", n=len(all_callers))
            if all_callees:
                result += _("\n⬇️ **Calls:**\n")
                for c in all_callees[:5]:
                    result += f"   • `{c.get('symbol', '?')}` → {c.get('file', '?')}:{c.get('line', '?')}\n"
                if len(all_callees) > 5:
                    result += _("   … показаны 5 из {n}\n", n=len(all_callees))
            # Phase 1 / env-integration: env-accesses для символа (без нового тула).
            if hasattr(si, "get_env_accesses_for_symbol"):
                env_rows = si.get_env_accesses_for_symbol(query)
                if env_rows:
                    by_key: Dict[str, int] = {}
                    for r in env_rows:
                        by_key[r["env_key"]] = by_key.get(r["env_key"], 0) + 1
                    env_line = ", ".join(
                        f"`{k}`×{n}" if n > 1 else f"`{k}`"
                        for k, n in sorted(by_key.items())
                    )
                    result += _(
                        "\n🌍 **Reads ENV:** {env_line}\n",
                        env_line=env_line,
                    )
            return result + "\n\n💡 **next_step:** используйте `impact_analysis` для оценки blast radius символа"

        results = si.search_symbols(query)
        if not results:
            return None

        # search_symbols ищет подстрокой (`%reweight%` → reweight_memory, ...):
        # `get_symbol_info("reweight")` отвечал «10 definitions» при нуле
        # определений с таким именем (аудит engraphis 2026-11-18). Точные и
        # qualified-совпадения отделены от «похожих имён».
        # Сравнение без регистра: find_nodes в графе использует LIKE (ci),
        # и запрос в нижнем регистре находил символ до правки, а после неё
        # объявлялся «точного символа нет» (ревью #157, major 2).
        q_cf = query.casefold()
        exact = [
            r for r in results
            if str(getattr(r, "symbol", "")).casefold() == q_cf
            or str(getattr(r, "symbol", "")).casefold().endswith("." + q_cf)
        ]
        if not exact:
            result = _(
                "🔍 **{query}** — точного символа нет; похожие имена "
                "(подстрочное совпадение, это НЕ определения):\n\n",
                query=query,
            )
            for r in results[:8]:
                result += (
                    f"   • `{getattr(r, 'symbol', '?')}` — {r.file_path}:{r.line} "
                    f"({r.kind})\n"
                )
            if len(results) > 8:
                result += _("   … первые 8 совпадений выдачи поиска\n")
            return result + (
                "\n\n💡 **next_step:** уточните имя или ищите через `grep_code` "
                "с `scope=\"all\"`"
            )

        defs = [r for r in exact if getattr(r, "is_definition", False)]
        usages = [r for r in exact if not getattr(r, "is_definition", False)]
        result = _(
            "🔍 **{query}** — {defs} definitions, {usages} usages\n\n",
            query=query,
            defs=len(defs),
            usages=len(usages),
        )
        if defs:
            result += _("📄 **Definitions:**\n")
            for d in defs[:5]:
                result += f"   • `{d.file_path}` строка {d.line} ({d.kind})\n"
        if usages:
            result += _("\n📎 **Usages:**\n")
            for u in usages[:5]:
                result += f"   • `{u.file_path}` строка {u.line}\n"
        return result + "\n\n💡 **next_step:** используйте `impact_analysis` для оценки blast radius символа"


def _impact_not_found_payload(symbol: str, symbol_count: int) -> dict:
    """Ответ impact_analysis, когда символ не найден.

    Различаем два случая, потому что советы разные:
    - символьный слой пуст целиком (graph.db без узлов — типично для проекта,
      проиндексированного без графа): переиндексировать;
    - символ просто не тот: уточнить имя.

    Замер 2026-11-16: у 4 из 7 реальных проектов graph.db пуст, а инструмент
    отвечал «Symbol 'X' not found in index» — выглядело как ошибка имени.
    Тексты — английский источник под `_()` (дефолтная локаль — en).
    """
    if symbol_count == 0:
        return {
            "status": "warning",
            "message": _(
                "Symbol layer is empty: the project graph has no symbols, so "
                "'{symbol}' cannot be found.",
                symbol=symbol,
            ),
            "next_step": _(
                "Run intel_trigger_reindex() and poll "
                "intel_get_job_status until it completes. codebase(action='index') "
                "only reports status; it does not index."
            ),
        }
    return {
        "status": "warning",
        "message": _("Symbol '{symbol}' not found in index", symbol=symbol),
        "next_step": _("Refine the name via `search_code` or `graph_query`"),
    }


class ImpactAnalysisTool(MCPTool):
    """impact_analysis — анализ влияния изменения символа."""

    def __init__(self, services: ServiceCollection):
        super().__init__(services, tool_name="impact_analysis")

    @error_boundary("impact_analysis", timeout_ms=20000)
    async def execute(
        self,
        symbol: str,
        depth: int = 3,
        project_root: str = "",
        kwargs: Optional[Dict[str, Any]] = None,
    ) -> dict:
        from src.core.error_handler import record_tool_result

        _pr = project_root or (kwargs or {}).get("project_root", "")
        await self.require_ready_project(explicit_project_root=_pr or None)
        symbol_index = self.resolve_symbol_index(explicit_project_root=_pr or None)
        # CPU-bound: get_impact_analysis делает BFS по графу — выгружаем в ThreadPool
        loop = asyncio.get_event_loop()
        result = await loop.run_in_executor(
            None,
            symbol_index.get_impact_analysis,
            symbol,
            depth,
        )

        if not result.get("call_graph", {}).get("definition"):
            record_tool_result(
                "impact_analysis", route="graph", confidence=0.0, results_count=0
            )
            try:
                symbol_count = symbol_index.get_symbol_count()
            except Exception:  # noqa: BLE001 — диагностика не должна ломать ответ
                symbol_count = -1
            return _impact_not_found_payload(symbol, symbol_count)

        # Guard: защита от не-списковых значений (B2 — TypeError в логах)
        def _safe_count(v):
            return (
                    len(v) if isinstance(v, (list, str, dict)) else int(v or 0)
                )
        dc = _safe_count(result.get("direct_callers", 0))
        tc = _safe_count(result.get("transitive_callers", 0))
        dcal = _safe_count(result.get("direct_callees", 0))
        tcal = _safe_count(result.get("transitive_callees", 0))
        total = dc + tc + dcal + tcal
        record_tool_result(
            "impact_analysis",
            route="graph",
            confidence=0.85 if total > 0 else 0.3,
            results_count=total,
            detail=f"{dc} callers, {dcal} callees",
        )

        return {
            "status": "ok",
            "symbol": symbol,
            "depth": depth,
            "direct_callers": result["direct_callers"],
            "transitive_callers": result["transitive_callers"],
            "direct_callees": result["direct_callees"],
            "transitive_callees": result["transitive_callees"],
            "risk_level": result["risk_level"],
            "risk_score": result["risk_score"],
            "affected_files": result["affected_files"],
            "affected_modules": result.get("affected_modules", []),
            "impact_grouped": result.get("impact_grouped", {}),
            "top_callers": result.get("top_callers", []),
            "next_step": (
                "Проверьте affected_files через `read_live_file`; "
                "при высоком risk_score — просмотрите impact_grouped.depth_1_will_break"
            ),
        }


class PlanSearchTool(MCPTool):
    """plan_search — deterministic query plan for an agent.

    Returns primary query, exact must_include tokens, symbols, concepts and
    intent. The agent can pass the plan fields to search_code.
    """

    def __init__(self, services: ServiceCollection):
        super().__init__(services, tool_name="plan_search")

    async def execute(self, query: str, project_root: str = "") -> str:
        if not query or not query.strip():
            return _("❌ Query is empty")
        plan = build_plan(query)
        return json.dumps(plan, ensure_ascii=False, indent=2)


__all__ = [
    "SearchCodeTool",
    "PlanSearchTool",
    "GetSymbolInfoTool",
    "ImpactAnalysisTool",
    "_is_complex_query",
]
