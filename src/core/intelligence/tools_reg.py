"""
MCP Tool Registration for Intelligence Layer.

Вынесено из layer.py для декомпозиции God Object (P1-5 architecture review).
layer.py уменьшен с 1572 до ~1170 строк.
"""

import asyncio
import logging
from pathlib import Path
from typing import Optional

from src.utils.i18n import _

logger = logging.getLogger("MSCodeBase.Intelligence")


def _ext_root_indices_from_env() -> Optional[Path]:
    """P-109: `_ext_root` must not add a foreign root to the delete list."""
    import os

    from src.core.utils.path_safety import is_forbidden_root, safe_expanduser

    raw = os.environ.get("_ext_root", "").strip()
    if not raw:
        return None
    try:
        resolved = safe_expanduser(raw).resolve()
    except (OSError, ValueError):
        return None
    if is_forbidden_root(resolved):
        return None
    return resolved / ".codebase_indices"


def register_intelligence_tools(mcp_app, intel_layer):
    """
    Регистрирует 16 инструментов Intelligence Layer в MCP сервере.

    Вызывайте эту функцию при инициализации MCP-сервера в src/mcp/server.py.
    Инструменты агрегируют функциональность для уменьшения количества вызовов.
    """
    from src.core.intelligence.jobs import job_manager

    @mcp_app.tool("intel_get_runtime_status")
    async def get_runtime_status() -> str:
        """Получить агрегированный статус здоровья рантайма, ИИ-провайдеров и индексов за 1 вызов."""
        status = await intel_layer.intel_get_runtime_status()
        from src.utils.ui_formatter import format_runtime_status

        return format_runtime_status(status)

    # -------------------------------------------------------------
    # ХЕЛПЕР: Обогащение ответа job'а служебными полями
    # -------------------------------------------------------------

    @mcp_app.tool("intel_trigger_reindex")
    async def trigger_reindex(mode: str = "incremental") -> str:
        """Двухфазный инструмент: запустить асинхронную переиндексацию проекта без блокировки Zed.

        Параметры:
            mode: "incremental" — только изменённые файлы (быстро)
                  "full" — очистить БД и переиндексировать всё с нуля

        Возвращает:
            job_id — для опроса статуса через intel_get_job_status
            poll_interval_seconds — рекомендованная задержка перед первым опросом
            estimated_seconds — примерное общее время выполнения
        """
        # Блокер ревью 2026-12-03: любая переиндексация пишет в БД, поэтому
        # владение lock проверяется до ветвления. Иначе read-only окно получало
        # «Indexing Started» для incremental, а отказ приходил позже из job.
        _idx = getattr(intel_layer, "indexer", None)
        _dbm = getattr(_idx, "db_manager", None) if _idx else None
        _lock = getattr(_dbm, "_db_lock", None) if _dbm is not None else None
        if _lock is None or not _lock.is_held():
            return (
                "⚠️ Переиндексация отклонена: этот процесс не держит PID-lock БД "
                "(read-only окно). Индекс живого писателя не трогаем."
            )

        # ONE critical section for BOTH modes: an incremental call during a
        # full's clear would create a job before `_reindex_job_id` is set and
        # silently swallow the requested full (red-team I5-R5c). Separate lock
        # from trigger_async_reindex's own lock — no self-deadlock.
        trigger_lock = getattr(intel_layer, "_reindex_trigger_lock", None)
        if trigger_lock is None:
            trigger_lock = intel_layer._reindex_trigger_lock = asyncio.Lock()
        async with trigger_lock:
            if mode == "full":
                active = getattr(
                    intel_layer, "get_active_reindex_job_id", lambda: None
                )()
                if active:
                    return (
                        f"⚠️ Переиндексация уже выполняется (job {active}). "
                        "Запрос full не применён: дождитесь intel_get_job_status "
                        "= completed и повторите."
                    )
                try:
                    # ── АТОМАРНАЯ очистка БД (фикс INC-6C62 'Not found' при full reindex) ──
                    # drop_table + create_table в LanceDB НЕ удаляет физические файлы:
                    # новая таблица наследует цепочку версий со ссылками на мёртвые
                    # фрагменты -> финальная optimize падает с 'Not found'. Вместо этого:
                    # close (mmap) → gc → rmtree директории таблицы → reconnect.
                    if _dbm is not None and hasattr(_dbm, "recreate_table_physical"):
                        # Guard: запрещаем concurrent search читать БД во время очистки
                        if hasattr(_dbm, "set_reindexing"):
                            _dbm.set_reindexing()
                        try:
                            if not _dbm.recreate_table_physical():
                                logger.warning(
                                    "recreate_table_physical failed — fallback to drop+create"
                                )
                                try:
                                    _dbm.db.drop_table(_dbm.table_name)
                                except Exception:
                                    pass  # таблицы может не быть
                                _dbm.db.create_table(
                                    _dbm.table_name, schema=_dbm.schema
                                )
                                _dbm.reset_connection()
                        finally:
                            if hasattr(_dbm, "clear_reindexing"):
                                _dbm.clear_reindexing()
                    else:
                        # Fallback: если db_manager недоступен — старый путь (редко).
                        # Задача 4/5: индекс теперь в системной папке, не в проекте.
                        from src.core.artifact_paths import (
                            get_index_dir,
                            legacy_project_dirs,
                        )
                        from src.core.utils.path_safety import remove_tree_no_follow

                        _targets = [get_index_dir(intel_layer.project_path)]
                        _targets += legacy_project_dirs(intel_layer.project_path)
                        _ext_root_indices = _ext_root_indices_from_env()
                        if _ext_root_indices is not None:
                            _targets.append(_ext_root_indices)
                        for _t in _targets:
                            if _t.exists() and _t.is_dir():
                                remove_tree_no_follow(_t)
                except Exception as e:
                    return f"⚠️ Ошибка при очистке БД: {e}"
                job_id = await intel_layer.trigger_async_reindex(force_rebuild=True)
            else:
                job_id = await intel_layer.trigger_async_reindex(force_rebuild=False)

        # Ждём 2 секунды, чтобы индексация дала первый прогресс
        await asyncio.sleep(2)

        # Проверяем статус задачи
        job = job_manager.get_job(job_id) if hasattr(job_manager, "get_job") else None
        progress = round(job.progress * 100) if job else 0
        p_label = job.status if job else "starting"

        # Берём real-time ETA из job'а, если хватило прогресса
        enriched = intel_layer._enrich_job_response(job) if job else {}
        estimated_sec = enriched.get("estimated_seconds", 120)
        eta_phase = enriched.get("eta_phase")

        from datetime import datetime, timedelta

        # Честный ETA: если данных для расчёта нет (None) — не выдумываем «~8с»
        # (старый линейный экстраполятор считал 2с старта → ложные 8с).
        _eta_time_str = ""
        if estimated_sec is None:
            eta_str = "расчёт…" if eta_phase == "embed" else "определяется…"
            if eta_phase == "finalizing":
                eta_str = "finalizing (IVF index)…"
        else:
            if job and job.started_at:
                _eta_dt = datetime.fromtimestamp(job.started_at) + timedelta(
                    seconds=estimated_sec
                )
                _eta_time_str = f" (готовность к `{_eta_dt.strftime('%H:%M:%S')}`)"
            else:
                _eta_time_str = ""
            if estimated_sec >= 120:
                eta_str = f"~{estimated_sec // 60}м"
            elif estimated_sec >= 60:
                eta_str = f"~{estimated_sec // 60}м {estimated_sec % 60}с"
            else:
                eta_str = f"~{estimated_sec}с"

        _now = datetime.now().strftime("%H:%M:%S")
        _bar = "[" + "█" * (progress // 7) + "░" * (15 - progress // 7) + "]"

        _poll_interval = enriched.get("poll_interval_seconds", 30)
        _next_poll = (_now if _poll_interval == 0
                      else (datetime.now() + timedelta(seconds=_poll_interval)).strftime("%H:%M:%S"))

        dashboard = (
            f"📦 **MSCodeBase: Indexing Started**\n"
            f"{'━' * 30}\n"
            f"🏗️ **Progress:** {_bar} `{progress}%`\n"
            f"⏱️ Старт: `{_now}` | Статус: `{p_label}`\n"
            f"⏱️ **ETA:** {eta_str}{_eta_time_str}\n"
            f"📌 Job ID: `{job_id}`\n"
            f"{'━' * 30}\n"
            f"💡 *Следующая проверка: не ранее `{_next_poll}`.*\n"
        )
        return dashboard

    @mcp_app.tool("intel_reset_index")
    async def reset_index() -> str:
        """Полный сброс индекса: удалить LanceDB БД и запустить переиндексацию с нуля. Не требует перезапуска."""
        trigger_lock = getattr(intel_layer, "_reindex_trigger_lock", None)
        if trigger_lock is None:
            trigger_lock = intel_layer._reindex_trigger_lock = asyncio.Lock()
        async with trigger_lock:
            active = getattr(
                intel_layer, "get_active_reindex_job_id", lambda: None
            )()
            if active:
                return (
                    f"⚠️ Сброс отклонён: активна переиндексация (job {active}). "
                    "Дождитесь intel_get_job_status = completed."
                )
            try:
                # Consistency Engine (WS2): полный сброс — индекс недоверен до пересоздания.
                try:
                    from src.core.consistency import get_consistency_tracker

                    get_consistency_tracker().mark_corrupted(
                        "index", "intel_reset_index: full wipe"
                    )
                except Exception:  # noqa: BLE001
                    pass
                # 1. СНАЧАЛА закрываем все handle'ы БД (mmap) — до удаления файлов
                _idx = getattr(intel_layer, "indexer", None)
                _dbm = getattr(_idx, "db_manager", None) if _idx else None

                # P0-4 (аудит 2026-12-03): сброс без PID-lock удалял индекс живого
                # писателя (RT-5: read-only экземпляр снёс 6 файлов). Разрешаем
                # только держателю lock-а.
                if _dbm is None or getattr(_dbm, "_db_lock", None) is None:
                    return (
                        "❌ Сброс индекса отклонён: нет доступа к lock-у БД — "
                        "нельзя подтвердить, что этот процесс единственный писатель."
                    )
                try:
                    _held = _dbm._db_lock.is_held()
                except Exception:  # noqa: BLE001 — не смогли проверить = отказ
                    _held = False
                if not _held:
                    return (
                        "❌ Сброс индекса отклонён: база занята другим процессом "
                        "MCP (read-only). Закройте второе окно или задайте этой "
                        "сессии свой MSCODEBASE_DATA_DIR."
                    )

                # P-102: lock НЕ отпускаем. Основной каталог БД пересоздаём через
                # db_manager — он удаляет содержимое, сохраняя `.write_lock`
                # (идентичность владельца). Legacy-каталоги внутри проекта
                # активного lock-а не держат.
                _recreate_ok = True
                try:
                    if not _dbm.recreate_table_physical():
                        _recreate_ok = False
                except Exception as _rec_err:  # noqa: BLE001 — причина уходит в ответ
                    logger.warning(f"reset_index: recreate failed: {_rec_err}")
                    _recreate_ok = False
                if not _recreate_ok:
                    return "⚠️ Ошибка при пересоздании БД — подробности в логе."


                from src.core.artifact_paths import legacy_project_dirs

                _legacy = legacy_project_dirs(intel_layer.project_path)
                _ext_root_indices = _ext_root_indices_from_env()
                if _ext_root_indices is not None:
                    _legacy.append(_ext_root_indices)
                for _t in _legacy:
                    if _t.exists() and _t.is_dir():
                        try:
                            # Red-team 2026-12-03: junction/symlink на любой глубине
                            # не разыменовывается (P-105).
                            from src.core.utils.path_safety import remove_tree_no_follow
                            remove_tree_no_follow(_t)
                            logger.info(f"Removed legacy index dir: {_t}")
                        except Exception as _rm_err:  # noqa: BLE001
                            logger.warning(f"Legacy index dir removal failed: {_rm_err}")
            except Exception as e:
                return f"⚠️ Ошибка при удалении БД: {e}"
            # Check → wipe → create job must stay in ONE critical section:
            # releasing the lock here let a concurrent trigger claim the job
            # after the wipe (red-team round 3, D4).
            job_id = await intel_layer.trigger_async_reindex()
        await asyncio.sleep(2)
        job = job_manager.get_job(job_id) if hasattr(job_manager, "get_job") else None
        progress = round(job.progress * 100) if job else 0
        p_label = job.status if job else "starting"
        enriched = intel_layer._enrich_job_response(job) if job else {}
        estimated_sec = enriched.get("estimated_seconds", 120)
        from datetime import datetime, timedelta
        _eta_time = ""
        if estimated_sec is None:
            # Честно: данных для ETA нет (реальной скорости embed ещё нет).
            eta_str = "расчёт…"
        else:
            _eta_dt = datetime.now() + timedelta(seconds=estimated_sec)
            _eta_time = _eta_dt.strftime("%H:%M:%S")
            if estimated_sec >= 120:
                eta_str = f"~{estimated_sec // 60}м"
            elif estimated_sec >= 60:
                eta_str = f"~{estimated_sec // 60}м {estimated_sec % 60}с"
            else:
                eta_str = f"~{estimated_sec}с"
        _now = datetime.now().strftime("%H:%M:%S")
        _bar = "[" + "█" * (progress // 7) + "░" * (15 - progress // 7) + "]"
        _pct = min(progress, 100)
        return (
            f"📦 **MSCodeBase: Indexing Started**\n"
            f"🏗️  **Progress:** {_bar} `{_pct}%`\n"
            f"⏱️ Старт: `{_now}` | Статус: `{p_label}`\n"
            f"⏱️ **ETA:** {eta_str} (готовность к `{_eta_time}`)\n"
            f"📌 Job ID: `{job_id}`\n"
            f"{'─' * 50}\n"
            f"💡 *Следующая проверка: не ранее `{_eta_time}`.*"
        )

    @mcp_app.tool("intel_get_job_status")
    async def get_job_status(job_id: str) -> str:
        """Получить текущий прогресс и статус фоновой задачи по ее ID.

        Возвращает:
            progress — 0.0..1.0
            poll_interval_seconds — оптимальная задержка перед следующим опросом
            estimated_seconds — примерное оставшееся время
            progress_label — человекочитаемый статус
        """
        job = job_manager.get_job(job_id)
        if not job:
            return _("ℹ️ **Job {job_id}** not found\n", job_id=job_id)
        enriched = intel_layer._enrich_job_response(job)
        status_icon = (
            "✅"
            if job.status == "completed"
            else (
                "🔄"
                if job.status == "running"
                else ("❌" if job.status == "failed" else "⏳")
            )
        )
        bar = (
            "["
            + "█" * max(0, min(15, int(job.progress * 15)))
            + "░" * max(0, 15 - max(0, min(15, int(job.progress * 15))))
            + "]"
        )
        label = enriched.get("progress_label", job.status)
        result = (
            f"{status_icon} **Job {job_id}** — {label}\n"
            f"   {bar} `{job.progress:.0%}`\n"
            f"   Статус: `{job.status}`\n"
            f"   Прогресс: {enriched.get('progress_label', 'N/A')}\n"
        )
        # Парсим прогресс чанков из embed лога ТЕКУЩЕГО job (инцидент 2026-08-13:
        # лог общий и накапливается — фильтр по job.started_at обязателен).
        # Единый парсер — embed_progress._embed_progress_from_log (2026-09-03).
        try:
            from src.core.intelligence.embed_progress import _embed_progress_from_log

            _ep = _embed_progress_from_log(job.started_at or 0)
            if _ep is not None:
                _done, _total = _ep["done"], _ep["total"]
                if _done < _total:
                    _remaining = _ep["remaining"]
                    _pct = _done / _total * 100
                    _bar_len = 25
                    _filled = int(_bar_len * _done / _total)
                    _ch_bar = "█" * _filled + "░" * (_bar_len - _filled)
                    _speed = _ep["inst"] if _ep["inst"] > 0 else _ep["avg"]
                    _eta = _remaining / max(_speed, 1)
                    result += (
                        f"\n"
                        f"📊 **Чанки:** {_ch_bar} `{_pct:.0f}%`\n"
                        f"   `{_done}/{_total}` ({_remaining} осталось)\n"
                        f"   Скорость: `{_ep['inst']} ch/s` (avg: `{_ep['avg']} ch/s`) | ETA: `{_eta:.0f}с ({_eta/60:.1f}мин)`\n"
                        f"   Прошло: `{_ep['elapsed']}с`"
                    )
                else:
                    # done == total: эмбеддинг завершён, идёт writing/Finalizing
                    # (optimize + IVF index) — чанковый счётчик больше не растёт,
                    # показываем честную строку фазы вместо застывшего «100%».
                    _phase = "⚙️ Finalizing: optimize + IVF index (без новых чанков)"
                    if enriched.get("eta_phase") == "finalizing":
                        _phase = "⚙️ Writing + Finalizing: optimize + IVF index"
                    result += f"\n   🏁 Embedded {_done}/{_total} · {_phase}"
        except Exception:
            pass
        if job.error:
            result += f"\n❌ Ошибка: {job.error}\n"
        return result

    @mcp_app.tool("intel_code_topology")
    async def code_topology(symbol_name: str) -> str:
        """Получить граф вызовов, ссылки и результаты статического анализа для символа кода (< 2 сек)."""
        res = await intel_layer.intel_code_topology(symbol_name)
        from src.utils.ui_formatter import format_analysis_result

        return format_analysis_result(f"Call Graph: {symbol_name}", res)

    @mcp_app.tool("intel_log_incident")
    async def log_incident(
        component: str,
        symptom: str,
        root_cause: str,
        fix: str,
        success: bool,
    ) -> str:
        """Записать инцидент или баг в историю расследований проекта для предотвращения повторения ошибок."""
        return await intel_layer.intel_log_incident(
            component, symptom, root_cause, fix, success
        )

    @mcp_app.tool("intel_get_project_memory")
    async def get_project_memory(
        include_retracted: bool = False,
        verify_on_read: bool = True,
        limit: int = 3,
        project_root: str = "",
    ) -> str:
        """Получить карту памяти проекта (Архитектурные решения ADR, Технический долг, Известные костыли).

        ADR-0002: REFUTED-узлы скрыты по умолчанию; include_retracted=True — показать все (аудит).
        ADR-0003: verify_on_read=True (по умолчанию) — ленивая проверка ACTIVE-узлов при чтении
        (SILENT_ABSENCE -> REFUTED, найденные -> VERIFIED); False — отключить для отладки.
        limit: сколько узлов секции показывать в сводке (0 — показать все; аудит/полный список).
        project_root: явный путь к целевому проекту (multi-window) — читать память
        ИМЕННО этого проекта, а не активного/CWD (R3TF, 2026-08-26).
        Вывод включает VOR-ресипт: checked/total узлов, бюджет, latency — потребитель
        видит, сколько реально проверено в этом чтении (пол: измерение ниже пола — преждевременно).
        """
        memory, stats = await intel_layer.intel_get_project_memory(
            include_retracted=include_retracted,
            verify_on_read=verify_on_read,
            project_root=project_root.strip() if project_root and project_root.strip() else None,
        )
        from src.core.intelligence.alert_store import get_alert_store
        from src.utils.ui_formatter import format_project_memory, format_system_alerts

        # system_alerts: однократная доставка перед полным ответом.
        # target_path резолвится так же, как в intel_get_project_memory.
        target = project_root.strip() if project_root and project_root.strip() else None
        _path = intel_layer.project_path
        if target:
            try:
                _path = Path(target).resolve()
            except Exception:  # noqa: BLE001
                pass
        alerts = get_alert_store(_path).collect_and_clear()
        out = format_system_alerts(alerts)
        return out + format_project_memory(memory, stats=stats, limit=limit)

    @mcp_app.tool("intel_add_memory_node")
    async def add_memory_node(section: str, data_json: str, status: str = "ACTIVE") -> str:
        """Добавить запись в проектную память. Разделы: 'adrs', 'known_issues', 'tech_debt', 'failed_attempts'.

        status (ADR-0002): 'ACTIVE' (по умолчанию, не проверено) | 'VERIFIED' (проверено против кода).
        REFUTED при записи недоступен — только через intel_retract_memory_node.
        """
        return await intel_layer.intel_add_memory_node(section, data_json, status)

    @mcp_app.tool("intel_retract_memory_node")
    async def retract_memory_node(node_id: str, reason: str) -> str:
        """Отозвать узел проектной памяти (ADR-0002): ACTIVE/VERIFIED → REFUTED.

        reason обязателен — отзыв не бывает молчаливым. Отозванный узел
        скрывается из intel_get_project_memory (виден с include_retracted=True).
        """
        return await intel_layer.intel_retract_memory_node(node_id, reason)

    @mcp_app.tool("intel_restore_memory_node")
    async def restore_memory_node(node_id: str, reason: str) -> str:
        """Восстановить узел из REFUTED (ручной возврат факта, ADR-0002/0003).

        Переводит узел из REFUTED обратно в ACTIVE, фиксирует причину восстановления
        (restore_reason) и время (restored_at). Добавляет флаг
        false_retraction=true для метрики ложных отзывов (спека v1).
        Восстановление без непустой причины невозможно.
        """
        return await intel_layer.intel_restore_memory_node(node_id, reason)

    @mcp_app.tool("intel_supersede_memory_node")
    async def supersede_memory_node(node_id: str, reason: str, new_node_id: str = "") -> str:
        """Пометить узел как SUPERSEDED — заменён более свежим фактом.

        SUPERSEDED — терминальный статус (не REFUTED): факт был верен, но устарел.
        В отличие от REFUTED, это не опровержение, а естественная смена знания.
        Опционально: new_node_id — ID нового узла, который замещает старый.
        """
        return await intel_layer.intel_supersede_memory_node(node_id, reason, new_node_id)

    @mcp_app.tool("intel_auto_collect_adrs")
    def auto_collect_adrs(max_commits: int = 50) -> str:
        """Автоматический сбор ADR из git-лога.

        Сканирует последние N коммитов, находит архитектурные решения
        (feat/refactor/arch/adr) и сохраняет их в проектную память.

        Args:
            max_commits: Сколько последних коммитов проверить (по умолч. 50)

        Returns:
            Отчёт: сколько ADR найдено и сохранено
        """
        try:
            return intel_layer.intel_auto_collect_adrs(max_commits)
        except Exception as e:
            logger.warning(f"Exception suppressed at tools_reg.py: {e}")
            import traceback
            return f"Ошибка: {type(e).__name__}: {e}\n{traceback.format_exc()}"

    @mcp_app.tool("intel_get_hotspots")
    async def get_hotspots() -> str:
        """Показать Топ-5 файлов проекта с наивысшей плотностью рисков и баг-нагрузки."""
        hotspots = await intel_layer.intel_get_code_hotspots()
        from src.utils.ui_formatter import format_hotspots

        return format_hotspots(hotspots)

    @mcp_app.tool("intel_analyze_incident")
    async def analyze_incident(error_message: str) -> str:
        """Найти аналогичные инциденты из прошлого по тексту ошибки и выдать готовые решения."""
        result = await intel_layer.intel_analyze_incident(error_message)
        from src.utils.ui_formatter import format_analysis_result

        return format_analysis_result(
            f"Incident Analysis: {error_message[:50]}", result
        )

    @mcp_app.tool("intel_predict_root_cause")
    async def predict_root_cause(
        error_message: str,
        component_context: Optional[str] = None,
    ) -> str:
        """Root Cause Engine: Пресказать наиболее вероятную причину сбоя на основе логов ошибки, рантайма и истории."""
        result = await intel_layer.intel_predict_root_cause(
            error_message, component_context
        )
        from src.utils.ui_formatter import format_analysis_result

        return format_analysis_result(f"Root Cause: {error_message[:50]}", result)

    @mcp_app.tool("intel_get_telemetry")
    async def get_telemetry(days: int = 7) -> str:
        """Показать телеметрию: runtime счётчики + per-tool метрики.

        Args:
            days: кол-во дней истории (пока не используется, always 0)

        Returns:
            Markdown-таблица для человека.
        """
        data = await intel_layer.intel_get_telemetry(days)
        runtime = data.get("runtime", {})
        tools = data.get("tools", [])

        parts = ["## 📊 Telemetry\n"]

        # Runtime counters (человеческие названия)
        _ct = runtime
        parts.append("### Runtime State")
        _rstatus = "✅ Ready" if _ct.get("verdict_ready", 0) > 0 else "⏳ Pending"
        parts.append(
            f"| State: {_rstatus} | Warnings: {sum(_ct.get(k, 0) for k in ['warnings_bridge_not_synced', 'warnings_indexing_in_progress', 'warnings_just_started'])} | Total wait: {_ct.get('total_wait_time_sec', 0):.1f}s |"
        )
        parts.append("")

        # Per-tool metrics with min/avg/max
        if tools:
            parts.append("### Per-Tool Calls")
            parts.append(
                "| Tool | Calls | Errors | Min ms | Avg ms | Max ms | Last call |"
            )
            parts.append(
                "|------|-------|--------|--------|--------|--------|-----------|"
            )
            for t in tools:
                parts.append(
                    f"| {t['tool']} | {t['calls']} | {t['errors']} | "
                    f"{t.get('min_ms', 0)} | {t['avg_ms']} | {t.get('max_ms', 0)} | {t['last']} |"
                )
        else:
            parts.append("*No tools called yet in this session.*")

        # Resources (RAM/CPU)
        res = data.get("resources", {})
        if res and "error" not in res:
            parts.append("### 💻 Resources")
            parts.append(
                f"| RAM: {res.get('rss_mb', '?'):>5} MB | CPU: {res.get('cpu_percent', '?'):>4}% | Threads: {res.get('num_threads', '?')} |"
            )
            parts.append("")

        # LLM ping + model + throughput
        llm = data.get("llm", {})
        if llm and "error" not in llm:
            parts.append("### ⚡ LLM Provider")
            parts.append(
                f"| Model: {llm.get('model', '?')} | Ping: {llm.get('ping_ms', '?'):>6}ms | Batch10: {llm.get('batch_10_ms', '?'):>6}ms |"
            )
            parts.append(
                f"| Throughput: {llm.get('tokens_per_sec', '?'):>5} tok/s | Provider: {llm.get('provider', '?')} |"
            )
            parts.append("")

        # ETA stats
        eta = data.get("eta_stats", {})
        if eta and "error" not in eta:
            parts.append("### ⏱ ETA Predictor")
            opers = eta.get("operations", [])
            learned = eta.get("learned_operations", [])
            total = eta.get("total_measurements", 0)
            parts.append(
                f"| Total measurements: {total} | Learned: {len(learned)}/{len(opers)} ops |"
            )
            if learned:
                parts.append(f"| Operations with data: {', '.join(learned[:5])} |")
            parts.append("")

        # History (дни/недели)
        history = data.get("history", [])
        if history:
            parts.append("### 📅 History (last {} snapshots)".format(len(history)))
            parts.append("| Date | Chunks | Files | RAM | LLM ping |")
            parts.append("|------|--------|-------|-----|----------|")
            for e in history[-14:]:
                d = e.get("date", "?")
                proj = e.get("project", {})
                ch = proj.get("index_chunks", "-")
                fi = proj.get("index_files", "-")
                res = e.get("resources", {})
                ram = res.get("rss_mb", "-")
                if isinstance(ram, (int, float)):
                    ram = f"{ram:.0f} MB"
                llm = e.get("llm", {}).get("ping_ms", "-")
                if isinstance(llm, (int, float)):
                    llm = f"{llm:.0f}ms"
                parts.append(f"| {d} | {ch} | {fi} | {ram} | {llm} |")
            parts.append("")

        return "\n".join(parts)
