"""
Self-Diagnostic Report — автоматическая проверка здоровья системы.

Проверяет:
1. Целостность индекса (осиротевшие чанки, рассинхрон с ФС)
2. Статистику Execution Contract (отклонённые операции)
3. Состояние логов (последние ошибки)
4. Общее здоровье системы (embedder, LSP, DB)
"""

import concurrent.futures
import logging
import os
import subprocess
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List

# Каталоги, которые НЕ индексируются (venv/ = 22k файлов из verify_clean_state.sh):
# без исключения rglob обрывался на капе 10001, и «осиротевшие файлы» были
# артефактом обрезанного скана (инцидент 2026-08-14: 273 ложных orphan).
_INDEX_SKIP_DIRS = {
    "venv",
    ".venv",
    ".git",
    "__pycache__",
    "node_modules",
    ".codebase_indices",
}


def _scan_disk_files(project_path: Path, cap: int = 10000) -> tuple[set[str], int, bool]:
    """Файлы проекта на диске (без каталогов вне индекса) + счётчик + флаг среза.

    Returns:
        (files, count, truncated): rel-пути (с /), число ОТСКАНИРОВАННЫХ (без
        исключённых) путей, True если cap превышен (скан обрезан).

    Прунинг (os.walk, не rglob — rglob не умеет обрезать поддеревья):
    - каталоги из _INDEX_SKIP_DIRS (venv/.git/...);
    - ВЛОЖЕННЫЕ git-репозитории (каталог с собственным .git) — это отдельные
      клоны/чек-ауты, не исходники проекта (инцедент 2026-08-18: untracked-клон
      исследователя e-s1-polygon/repos/* 35k файлов валил кап 10000, E-03-урок: кэши-клоны).
    """
    files: set[str] = set()
    count = 0
    truncated = False
    for root, dirs, fnames in os.walk(project_path):
        # Пруним skip-каталоги и вложенные git-клоны ДО захода в них
        keep = []
        for d in dirs:
            if d in _INDEX_SKIP_DIRS:
                continue
            if (Path(root) / d / ".git").exists():
                continue  # независимый git-репо (клон/чек-аут)
            keep.append(d)
        dirs[:] = keep

        root_path = Path(root)
        if root_path != project_path:
            count += 1
        for fname in fnames:
            count += 1
            if count > cap:
                truncated = True
                break
            try:
                rel = str((root_path / fname).relative_to(project_path)).replace("\\", "/")
                files.add(rel)
            except ValueError:
                pass
        if truncated:
            break
    return files, count, truncated


_LOG_TAIL_BYTES = 2 * 1024 * 1024


def _read_log_tail(path: Path, cap: int = _LOG_TAIL_BYTES) -> str:
    """Читает только хвост лога (не больше `cap` байт).

    Замер 2026-11-16: `get_health_report` читал файл целиком (`f.read()`) на
    каждом вызове — p50 1.1–2.9 с на общем `mcp_global.log`, который растёт
    с каждой сессией. Для счётчика уровня нужны только свежие строки.
    """
    size = path.stat().st_size
    if size <= cap:
        return path.read_text(encoding="utf-8", errors="replace")
    with open(path, "rb") as f:
        f.seek(size - cap)
        chunk = f.read()
    # Первая строка почти наверняка обрезана посередине — отбрасываем её,
    # иначе счётчик может принять огрызок за level-строку.
    newline = chunk.find(b"\n")
    if newline != -1:
        chunk = chunk[newline + 1 :]
    return chunk.decode("utf-8", errors="replace")


def _count_log_levels(content: str, now: datetime, window_hours: int = 24) -> tuple[int, int]:
    """Число [ERROR]/[WARNING]-строк лога в последнем окне.

    Было: content.lower().count("error") — подстрока по ВСЕМУ файлу: считала
    'ValueError', 'latest_log_errors' и т.п. (99 vs 20 реальных [ERROR]-строк,
    инцидент 2026-08-14). Уровень берём из level-маркера строки; строки без
    разбираемого timestamp пропускаем (многострочные traceback — не level-строки).
    """
    cutoff = now - timedelta(hours=window_hours)
    errors = 0
    warnings = 0
    for line in content.splitlines():
        ts_part = line[:19]  # "YYYY-MM-DD HH:MM:SS"
        if len(ts_part) < 19:
            continue
        try:
            ts = datetime.strptime(ts_part, "%Y-%m-%d %H:%M:%S")
        except ValueError:
            continue
        if ts < cutoff:
            continue
        upper = line.upper()
        if "[ERROR]" in upper:
            errors += 1
        elif "[WARNING]" in upper:
            warnings += 1
    return errors, warnings

__all__ = [
    "HealthReport",
    "format_health_report",
]
logger = logging.getLogger("mscodebase_server")


class HealthReport:
    """Генератор диагностического отчёта."""

    def __init__(
        self, project_path: Path, indexer=None, symbol_index=None, embedder=None
    ):
        self.project_path = project_path.resolve()
        self.indexer = indexer
        self.symbol_index = symbol_index
        self.embedder = embedder
        self.report_timestamp = datetime.now().isoformat()
        self.issues: List[Dict[str, Any]] = []
        self._df_cache: Any = None  # кэш DataFrame для избежания двойной загрузки
        self.warnings: List[Dict[str, Any]] = []
        self.metrics: Dict[str, Any] = {}

    def _run_with_timeout(self, func, timeout=15):
        """Выполняет функцию с таймаутом через ThreadPoolExecutor.

        В отличие от старой реализации (threading.Thread + join),
        использует executor с shutdown(wait=False) для гарантированного
        освобождения ресурсов при таймауте.
        """
        executor = concurrent.futures.ThreadPoolExecutor(max_workers=1)
        try:
            future = executor.submit(func)
            return future.result(timeout=timeout)
        except concurrent.futures.TimeoutError:
            # Future не завершилась за timeout — отменяем + чистим
            future.cancel()
            return TimeoutError(f"Функция превысила таймаут {timeout} секунд")
        finally:
            # shutdown(wait=False) — не ждём зависший поток
            executor.shutdown(wait=False)

    def run_full_diagnostic(self) -> Dict[str, Any]:
        """Полная диагностика системы."""
        self.report_timestamp = datetime.now().isoformat()
        self.issues.clear()
        self.warnings.clear()
        self.metrics.clear()

        # 1. Проверка индекса
        logger.debug("[diag] _check_index_integrity...")
        self._check_index_integrity()
        logger.debug("[diag] _check_index_integrity OK")

        # 1b. Права на запись: второй сервер на тот же data-dir живёт read-only.
        self._check_write_capability()

        # 2. Проверка логов
        logger.debug("[diag] _check_logs...")
        self._check_logs()
        logger.debug("[diag] _check_logs OK")

        # 3. Проверка файловой системы
        logger.debug("[diag] _check_filesystem_sync...")
        self._check_filesystem_sync()
        logger.debug("[diag] _check_filesystem_sync OK")

        # 4. Проверка компонентов
        logger.debug("[diag] _check_components...")
        self._check_components()
        logger.debug("[diag] _check_components OK")

        # 4b. Проверка ресурсов (multi-window, INC-6BCB)
        logger.debug("[diag] _check_resources...")
        self._check_resources()
        logger.debug("[diag] _check_resources OK")

        # 5. Execution Contract верификация
        logger.debug("[diag] _check_execution_contract...")
        self._check_execution_contract()
        logger.debug("[diag] _check_execution_contract OK")

        # 5.5. Zed SQLite schema guard (scoped_kv_store — недокументированный API)
        logger.debug("[diag] _check_zed_sqlite_schema...")
        self._check_zed_sqlite_schema()
        logger.debug("[diag] _check_zed_sqlite_schema OK")

        # 6. Synthetic monitoring (качество поиска)
        logger.debug("[diag] _check_search_quality...")
        self._check_search_quality()
        logger.debug("[diag] _check_search_quality OK")

        # 6.5. Метрика памяти (false-retractions, спека v1)
        logger.debug("[diag] _check_memory...")
        self._check_memory()
        logger.debug("[diag] _check_memory OK")

        # 7. Формирование итогового отчёта
        logger.debug("[diag] _build_report...")
        result = self._build_report()
        logger.debug("[diag] _build_report OK")
        return result

    def _check_write_capability(self):
        """Read-only из-за чужого PID-lock обязан быть виден как issue.

        Логи 2026-11-17: 621 `База занята другим процессом MCP` и 280
        `PID lock held`, а health показывал `issues: []` — агент не знал,
        почему запись не работает.
        """
        db_manager = getattr(self.indexer, "db_manager", None) if self.indexer else None
        issue = getattr(db_manager, "_startup_issue", None)
        self.metrics["write_capable"] = not bool(issue)
        if issue:
            self.issues.append(
                {
                    "component": "database_lock",
                    "message": issue,
                    "remedy": (
                        "Закройте второе окно/сессию с этим data-dir или задайте "
                        "этой сессии свой MSCODEBASE_DATA_DIR."
                    ),
                }
            )
        try:
            from src.core.indexing import auto_index_state as _auto

            reason = _auto.skipped_reason()
            if reason:
                self.metrics["auto_index"] = f"skipped: {reason}"
        except Exception as _auto_err:  # noqa: BLE001 — метрика не критична
            logger.debug(f"[diag] auto_index state unavailable: {_auto_err}")

    def _check_index_integrity(self):
        """Проверка целостности индекса LanceDB."""
        if not self.indexer:
            self.warnings.append(
                {
                    "component": "indexer",
                    "message": "Indexer недоступен",
                }
            )
            return

        try:
            status = self.indexer.get_status()
            if not status:
                self.issues.append(
                    {
                        "component": "indexer",
                        "message": "Невозможно получить статус индекса",
                    }
                )
                return

            total_chunks = status.get("total_chunks", 0)
            unique_files = status.get("unique_files", 0)
            indexer_status = status.get("status", "unknown")

            # Метрики для отчёта (см. INC-6BCB: ранее не попадали в metrics).
            self.metrics["total_chunks"] = total_chunks
            self.metrics["unique_files"] = unique_files
            self.metrics["indexer_status"] = indexer_status

            if total_chunks == 0:
                self.issues.append(
                    {
                        "component": "indexer",
                        "message": "Индекс пуст (нет чанков)",
                    }
                )

            if indexer_status not in ("active", "ready"):
                self.issues.append(
                    {
                        "component": "indexer",
                        "message": f"Индекс в неактивном состоянии: {indexer_status}",
                    }
                )

            if unique_files == 0 and total_chunks > 0:
                self.warnings.append(
                    {
                        "component": "indexer",
                        "message": "Есть чанки, но нет уникальных файлов",
                    }
                )

            # Watchdog: жив ли индексер?
            # BS-6 (аудит Bot_snow): heartbeat бьётся ТОЛЬКО во время
            # index_project.run. После завершённой индексации watchdog молчит
            # 60с+ → alive=False → ложное critical «индексер молчит 278с».
            # Critical — только если индексация РЕАЛЬНО идёт (reindex guard
            # активен), а heartbeat молчит (завис/умер). Иначе — нормальный
            # idle: пишем метрику, не пугаем.
            watchdog = status.get("watchdog", {})
            if watchdog.get("alive") is False:
                reindex_in_progress = False
                try:
                    dbm = getattr(self.indexer, "db_manager", None)
                    is_reindexing = (
                        getattr(dbm, "is_reindexing", None) if dbm else None
                    )
                    reindex_in_progress = bool(
                        callable(is_reindexing) and is_reindexing()
                    )
                except Exception:
                    reindex_in_progress = False
                if reindex_in_progress:
                    self.issues.append({
                        "component": "indexer",
                        "message": f"🚨 Watchdog: индексер молчит {watchdog.get('idle_sec', '?')}с во время индексации. Последняя активность: {watchdog.get('label', '?')}",
                    })
                else:
                    # Idle после завершённой индексации — ожидаемо, не critical
                    self.metrics["watchdog_idle_sec"] = watchdog.get("idle_sec", 0)
                    self.metrics["watchdog_label"] = watchdog.get("label", "")
                    self.metrics["watchdog_state"] = "idle_after_index"
            elif watchdog.get("idle_sec", 0) > 10:
                self.metrics["watchdog_idle_sec"] = watchdog["idle_sec"]
                self.metrics["watchdog_label"] = watchdog.get("label", "")

        except Exception as e:
            self.issues.append(
                {
                    "component": "indexer",
                    "message": f"Ошибка проверки индекса: {e}",
                }
            )

    def _check_logs(self):
        """Проверка состояния логов (центральный data_root/logs)."""
        try:
            from src.core.log_manager import get_log_dir

            logs_dir = get_log_dir(self.project_path)
        except Exception:
            from src.core.artifact_paths import get_logs_dir

            logs_dir = get_logs_dir()
        if not logs_dir.exists():
            self.warnings.append(
                {
                    "component": "logs_global",
                    "message": "Директория логов не существует",
                }
            )
            return

        try:
            log_files = list(logs_dir.glob("*.log"))
            if not log_files:
                self.warnings.append(
                    {
                        "component": "logs",
                        "message": "Нет файлов логов",
                    }
                )
                return

            latest_log = max(log_files, key=lambda p: p.stat().st_mtime)
            self.metrics["latest_log_file"] = latest_log.name

            try:
                content = _read_log_tail(latest_log)
                error_count, warning_count = _count_log_levels(content, datetime.now())

                self.metrics["latest_log_errors"] = error_count
                self.metrics["latest_log_warnings"] = warning_count

                if error_count > 10:
                    # Лог общий на все проекты и сессии (`mcp_global.log`):
                    # чужие ошибки — сигнал «посмотри лог», а не доказательство
                    # критического состояния ЭТОГО сервера. Поэтому warning
                    # (degraded), а не issue (critical) — замер 2026-11-16:
                    # `overall_health: critical` из-за 13 строк чужого лога.
                    self.warnings.append(
                        {
                            "component": "logs",
                            "message": (
                                f"Много ошибок в логе за 24 ч: {error_count} "
                                f"({latest_log.name}"
                                + (
                                    "; файл общий на все проекты"
                                    if "global" in latest_log.name.lower()
                                    else ""
                                )
                                + ")"
                            ),
                        }
                    )

            except Exception as e:
                self.warnings.append(
                    {
                        "component": "logs",
                        "message": f"Ошибка чтения лога: {e}",
                    }
                )

        except Exception as e:
            self.issues.append(
                {
                    "component": "logs",
                    "message": f"Ошибка проверки логов: {e}",
                }
            )

    def _check_filesystem_sync(self):
        """Проверка синхронизации с файловой системой."""
        if not self.indexer:
            self.warnings.append(
                {
                    "component": "filesystem_sync",
                    "message": "Indexer недоступен для проверки синхронизации",
                }
            )
            return

        try:
            status = self.indexer.get_status()
            if not status:
                self.issues.append(
                    {
                        "component": "filesystem_sync",
                        "message": "Невозможно получить статус индекса",
                    }
                )
                return

            total_chunks = status.get("total_chunks", 0)
            unique_files = status.get("unique_files", 0)

            # Метрики для отчёта (см. INC-6BCB).
            self.metrics["total_chunks"] = total_chunks
            self.metrics["unique_files"] = unique_files

            if total_chunks == 0 and unique_files == 0:
                self.warnings.append(
                    {
                        "component": "filesystem_sync",
                        "message": "Индекс пуст",
                    }
                )
                return

            # Детекция осиротевших файлов: в индексе есть, на диске нет.
            # (См. INC-6BCB: фича была в docstring, но не реализована.)
            try:
                files_in_index = set()
                if hasattr(self.indexer, "table") and self.indexer.table is not None:
                    try:
                        files_in_index = {
                            str(fp).replace("\\", "/")
                            for fp in self.indexer.table.to_pandas()["file_path"].unique()
                        }
                    except Exception:
                        # LanceDB фильтр (быстрее, не грузит всю таблицу в память)
                        try:
                            df = self.indexer.table.search().limit(100000).to_pandas()
                            files_in_index = {
                                str(fp).replace("\\", "/")
                                for fp in df["file_path"].unique()
                            }
                        except Exception as _e:
                            # debug, а не warning: диагностика не должна
                            # загрязнять лог, который сама же и подсчитывает.
                            logger.debug(f"LanceDB filesystem sync failed: {_e}")
                if files_in_index:
                    files_on_disk, rglob_count, truncated = _scan_disk_files(self.project_path)
                    if truncated:
                        self.warnings.append(
                            {
                                "component": "filesystem_sync",
                                "message": f"Проект >10000 файлов — rglob прерван после {rglob_count}",
                            }
                        )
                    orphans = files_in_index - files_on_disk
                    if orphans:
                        # Health report ТОЛЬКО ЧИТАЕТ, не удаляет.
                        # Удаление orphan происходит только при явной переиндексации
                        # в index_project → prune_deleted_files.
                        self.warnings.append(
                            {
                                "component": "filesystem_sync",
                                "message": (
                                    f"Осиротевшие файлы в индексе "
                                    f"({len(orphans)}): не совпадают с диском. "
                                    f"Запустите переиндексацию для очистки."
                                ),
                                "count": len(orphans),
                            }
                        )
                        self.metrics["orphan_files_count"] = len(orphans)
                        self.metrics["orphan_files_cleaned"] = 0
            except Exception as orph_err:
                logger.debug(f"Orphan detection skipped: {orph_err}")

        except Exception as e:
            self.issues.append(
                {
                    "component": "filesystem_sync",
                    "message": f"Ошибка проверки синхронизации: {e}",
                }
            )

    def _check_components(self):
        """Проверка компонентов системы."""
        if self.embedder:
            try:
                embedder_mode = getattr(self.embedder, "mode", "unknown")
                self.metrics["embedder_status"] = embedder_mode
                self.metrics["embedder_mode"] = embedder_mode  # алиас (INC-6BCB)
                # text_only — выбранный текстовый режим: векторов нет, значит и
                # «embedder доступен» неправда (ревью 2026-11-16). Это не
                # деградация, поэтому warning не добавляем.
                self.metrics["embedder_available"] = embedder_mode not in (
                    "unknown",
                    "fallback",
                    "text_only",
                )
                # Fallback = degraded (warning), не critical — восстанавливается запуском LM Studio.
                if embedder_mode == "fallback":
                    self.warnings.append(
                        {
                            "component": "embedder",
                            "message": "Embedder в fallback-режиме: векторный поиск недоступен",
                        }
                    )
            except Exception as e:
                self.issues.append(
                    {
                        "component": "embedder",
                        "message": f"Ошибка проверки embedder: {e}",
                    }
                )

        if self.symbol_index:
            try:
                if hasattr(self.symbol_index, "get_symbol_count"):
                    symbol_count = self.symbol_index.get_symbol_count()
                elif hasattr(self.symbol_index, "_definitions"):
                    symbol_count = len(self.symbol_index._definitions)
                else:
                    symbol_count = "unknown"
                self.metrics["symbol_index_count"] = symbol_count
                # Алиас для обратной совместимости с тестами (см. INC-6BCB).
                self.metrics["total_symbols"] = symbol_count
                # Символов 0 при непустом индексе = аномалия (см. INC-6BCB).
                if symbol_count == 0 and self.metrics.get("total_chunks", 0) > 0:
                    self.warnings.append(
                        {
                            "component": "symbol_index",
                            "message": (
                                "Символов 0 при непустом индексе — symbol-слой "
                                "не построен. Выполните "
                                "intel_trigger_reindex(mode='full') и дождитесь "
                                "intel_get_job_status='completed'."
                            ),
                        }
                    )
            except Exception as e:
                self.issues.append(
                    {
                        "component": "symbol_index",
                        "message": f"Ошибка проверки symbol_index: {e}",
                    }
                )

    def _check_resources(self):
        """Проверка ресурсов процесса (RAM/CPU) и registry (multi-window).

        (См. INC-6BCB / multi-window: добавлено для отслеживания adaptive
        throttling и LRU eviction.)
        """
        try:
            from src.core.indexing.project_indexer_registry import get_global_registry
            from src.core.indexing.resource_monitor import get_global_resource_monitor

            monitor = get_global_resource_monitor()
            summary = monitor.get_summary()
            self.metrics["process_rss_mb"] = summary["rss_mb"]
            self.metrics["process_cpu_percent"] = summary["cpu_percent"]
            self.metrics["process_threads"] = summary["num_threads"]

            # Отслеживание подпроцессов (llama-server embedder + reranker)
            self.metrics["subprocesses"] = monitor.get_subprocesses_info()

            if summary["under_hard_pressure"]:
                self.issues.append(
                    {
                        "component": "resources",
                        "message": (
                            f"Жёсткое давление: RAM={summary['rss_mb']:.0f}MB / "
                            f"CPU={summary['cpu_percent']:.0f}%. "
                            f"LRU eviction активен."
                        ),
                    }
                )
            elif summary["under_soft_pressure"]:
                self.warnings.append(
                    {
                        "component": "resources",
                        "message": (
                            f"Мягкое давление: RAM={summary['rss_mb']:.0f}MB / "
                            f"CPU={summary['cpu_percent']:.0f}%. "
                            f"Throttling индексации активен."
                        ),
                    }
                )

            # RAM тренд: если память стабильно растёт >10 MB/мин
            ram_trend = summary.get("ram_trend", {})
            if ram_trend.get("is_growing"):
                self.warnings.append(
                    {
                        "component": "resources",
                        "message": (
                            f"📈 RAM растёт: {ram_trend['rate_mb_per_min']} MB/мин, "
                            f"пик {ram_trend['peak_mb']:.0f}MB. "
                            f"Возможна утечка памяти."
                        ),
                    }
                )
            self.metrics["ram_trend_mb_min"] = ram_trend.get("rate_mb_per_min", 0)
            self.metrics["ram_peak_mb"] = ram_trend.get("peak_mb", 0)

            # GPU + Disk I/O
            gpu = summary.get("gpu", {})
            if gpu.get("util_pct") is not None:
                self.metrics["gpu_util_pct"] = gpu["util_pct"]
                self.metrics["gpu_ram_mb"] = gpu.get("ram_mb", 0)
                self.metrics["gpu_temp_c"] = gpu.get("temp_c", 0)
            disk = summary.get("disk_io", {})
            if disk:
                self.metrics["disk_read_mb"] = disk.get("read_mb", 0)
                self.metrics["disk_write_mb"] = disk.get("write_mb", 0)

            registry = get_global_registry()
            reg_stats = registry.get_stats()
            self.metrics["registry_cached_projects"] = reg_stats["cached_projects"]
            self.metrics["registry_max_cached"] = reg_stats["max_cached"]
            self.metrics["registry_cache_hits"] = reg_stats["cache_hits"]
            self.metrics["registry_cache_misses"] = reg_stats["cache_misses"]
            self.metrics["registry_evictions"] = reg_stats["evictions"]
            self.metrics["registry_pressure_evicts"] = reg_stats[
                "evictions_for_pressure"
            ]

            if reg_stats["cached_projects"] >= reg_stats["max_cached"]:
                self.warnings.append(
                    {
                        "component": "registry",
                        "message": (
                            f"Кэш ProjectIndexerRegistry заполнен "
                            f"({reg_stats['cached_projects']}/{reg_stats['max_cached']}). "
                            f"Следующее окно вытеснит LRU."
                        ),
                    }
                )
        except Exception as e:
            self.warnings.append(
                {
                    "component": "resources",
                    "message": f"Ошибка проверки ресурсов: {e}",
                }
            )

    def _check_execution_contract(self):
        """Проверка Execution Contract (git operations, timeout=15s)."""

        def _git_worker():
            proc = None
            try:
                _env = os.environ.copy()
                _env["GIT_TERMINAL_PROMPT"] = "0"
                _env["GIT_ASKPASS"] = "echo"
                _env["GIT_PAGER"] = "cat"
                _env["PAGER"] = "cat"
                # Windows: check_output/capture_output в фоновом потоке вешает
                # пайп, когда stdout MCP перенаправлен (AGENTS.md §5.16) → каждый
                # health-check ждал 15s и писал «Git операция не удалась».
                # Popen + communicate(timeout) — безопасный паттерн; 10s < 15s
                # внешнего бюджета, чтобы не было гонки двух таймаутов.
                # `rev-parse --short` возвращал только хеш и ломал контракт
                # метрики (тест и `_OkPopen` ждут "hash subject", и это же
                # видит пользователь в отчёте). Один вызов git, тот же бюджет.
                proc = subprocess.Popen(
                    ["git", "log", "-1", "--format=%h %s", "HEAD"],
                    cwd=str(self.project_path),
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL,
                    env=_env,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
                out, _ = proc.communicate(timeout=5)
                return (out or b"").strip().decode("utf-8", "replace")
            except subprocess.TimeoutExpired:
                if proc is not None:
                    proc.kill()
                    try:
                        proc.communicate(timeout=2)
                    except Exception:  # noqa: BLE001 — уже убит
                        pass
                return -3
            except Exception:
                return -2

        try:
            # Вызов оригинального _run_with_timeout из первой части кода
            last_commit = self._run_with_timeout(_git_worker, timeout=15)

            # Если вернулось исключение или TimeoutError
            if isinstance(last_commit, (Exception, TimeoutError)):
                self.warnings.append(
                    {
                        "component": "execution_contract",
                        "message": f"Git операция не удалась: {last_commit}",
                    }
                )
            elif last_commit == -2:
                # Git не инициализирован в проекте — это нормально для
                # не-git-проектов и тестовых окружений (см. INC-6BCB).
                # Понижаем severity с issue до warning.
                self.warnings.append(
                    {
                        "component": "execution_contract",
                        "message": "Git не инициализирован или ошибка команды",
                    }
                )
            elif last_commit == -3:
                # Git медленный/завис в этом процессе — это НЕ проблема
                # пользователя (наблюдение 2026-11-07: любой git-спавн из MCP
                # не укладывается в 10 с, вне MCP — 40 мс). Метрика вместо
                # постоянного warning'а в каждом отчёте.
                self.metrics["git_probe"] = "timeout"
            else:
                self.metrics["last_commit"] = last_commit

        except Exception as e:
            self.issues.append(
                {
                    "component": "execution_contract",
                    "message": f"Ошибка проверки execution contract: {e}",
                }
            )

    def _check_zed_sqlite_schema(self):
        """Проверка схемы Zed SQLite DB (scoped_kv_store — недокументированный API)."""
        try:
            import sqlite3

            from src.core.platform_utils import get_zed_db_path

            def _check_schema(conn) -> str | None:
                """Проверяет наличие scoped_kv_store и workspaces."""
                if conn is None:
                    return "Zed SQLite DB недоступна"
                try:
                    cur = conn.cursor()
                    cur.execute(
                        "SELECT name FROM sqlite_master WHERE type='table' AND name='scoped_kv_store'"
                    )
                    if cur.fetchone() is None:
                        return "scoped_kv_store не найдена"
                    cur.execute(
                        "SELECT name FROM sqlite_master WHERE type='table' AND name='workspaces'"
                    )
                    if cur.fetchone() is None:
                        return "workspaces не найдена"
                    return None
                except Exception as e:
                    return f"Ошибка проверки: {e}"

            _db_path = get_zed_db_path()
            if not _db_path.exists():
                self.warnings.append({
                    "component": "zed_sqlite_schema",
                    "message": "Zed SQLite DB не найдена",
                })
                return
            conn = sqlite3.connect(str(_db_path), timeout=1.0)
            warn = _check_schema(conn)
            conn.close()
            if warn:
                self.warnings.append(
                    {
                        "component": "zed_sqlite_schema",
                        "message": warn,
                    }
                )
                self.metrics["zed_schema_health"] = "degraded"
            else:
                self.metrics["zed_schema_health"] = "ok"
        except Exception as e:
            self.warnings.append(
                {
                    "component": "zed_sqlite_schema",
                    "message": f"Не удалось проверить схему: {e}",
                }
            )

    @staticmethod
    def _is_quality_result(r: Any) -> bool:
        """True, если результат поиска — реальный: файл + непустой текст.

        Аудит Bot_snow #15: synthetic monitoring считал тест сданным при
        «список не пуст», но Searcher.search() возвращает СТРОКУ — даже
        «ничего не найдено» имеет len>0 → тест проходил всегда. Плюс мусорные
        чанки (пустые __init__.py с fallback_lines, error-dicts от
        vector_search) проходили как «результаты». Здесь: файл ОБЯЗАТЕЛЕН,
        текст непустой (как SearchCodeTool._is_real_result, но без импорта
        из mcp — ARCH-03 core←mcp).
        """
        if not isinstance(r, dict):
            return False
        meta = r.get("metadata")
        file_path = (
            meta.get("file") if isinstance(meta, dict) else r.get("file_path")
        )
        if not file_path:
            return False
        text = (r.get("text_full") or r.get("text") or r.get("snippet") or "").strip()
        return bool(text)

    def _check_memory(self):
        """Метрика памяти: доля false-retractions (спека v1, раздел «Метрика»).

        Ловит false-negative дрифт самой системы проверки: если verify-on-read
        или типизация якорей систематически отзывают верные факты, человек
        возвращает их через intel_restore_memory_node (false_retraction=true).
        Рост доли сигнализирует о проблеме раньше, чем агенты начнут терять
        факты из контекста.
        """
        from src.core.intelligence.store import IntelligenceStore

        metrics = IntelligenceStore(self.project_path).memory_metrics()
        self.metrics["memory"] = metrics
        if metrics["false_retractions"] > 0:
            self.warnings.append(
                {
                    "component": "memory",
                    "message": (
                        f"False-retractions: {metrics['false_retractions']}/"
                        f"{metrics['refuted_total']} (rate="
                        f"{metrics['false_retraction_rate']:.2%}) — отзывы верных "
                        "фактов возвращены вручную; проверить точность якорей/"
                        "verify-on-read"
                    ),
                }
            )

    def _check_search_quality(self):
        """Synthetic monitoring: проверка качества семантического поиска.

        Три тестовых запроса с таймаутом 30с каждый.
        LM Studio может отвечать до 25с на поиск — не блокируем диагностику.
        """
        if (
            not self.indexer
            or not hasattr(self.indexer, "searcher")
            or not self.indexer.searcher
        ):
            self.warnings.append(
                {
                    "component": "search_quality",
                    "message": "Searcher недоступен для synthetic monitoring",
                }
            )
            self.metrics["search_quality_total_tests"] = 3
            self.metrics["search_quality_passed"] = 0
            return

        try:
            searcher = self.indexer.searcher
            total_tests = 3
            passed_tests = 0
            self.metrics["search_quality_total_tests"] = total_tests

            # Population manifest (L3.5, EXP-4): сколько eligible-чанков было в
            # индексе ДО запроса — из indexer.get_status() (не производное от
            # searcher: рецепт-правило селекции в метрике). Отличает
            # «0 собрано, потому что индекса нет» (healthy idle) от
            # «0 собрано при N eligible» (сломанный коллектор).
            eligible_seen = -1  # -1 = не удалось определить → fallback на старое поведение
            try:
                status = self.indexer.get_status() or {}
                eligible_seen = int(status.get("total_chunks", 0) or 0)
            except Exception:
                eligible_seen = -1
            self.metrics["search_quality_eligible_seen"] = eligible_seen

            if eligible_seen == 0:
                # Пустая популяция: synthetic-запросы не имеют смысла — это НЕ
                # вакуумная сюита, индекс реально пуст (issue «Индекс пуст» уже
                # добавлен в _check_index_integrity). Не дублируем warning.
                self.metrics["search_quality_skipped"] = "empty_index"
                self.metrics["search_quality_passed"] = 0
                return

            # Соглашение (2026-12-05): на корпусе < 50 чанков три фиксированных
            # запроса статистически ничего не проверяют — на 2-файловом проекте
            # «error handler» законно даёт 0 и health ложно уходил в degraded.
            if 0 < eligible_seen < 50:
                self.metrics["search_quality_skipped"] = "small_corpus"
                self.metrics["search_quality_passed"] = 0
                return

            # Разные запросы вместо трёх одинаковых (было «index file» ×3).
            queries = ["index file", "error handler", "search query"]

            for i, query in enumerate(queries, 1):
                _out = {"results": None, "error": None}

                def _search():
                    try:
                        # Структурированный поиск: Searcher.search() возвращает
                        # СТРОКУ (даже «ничего не найдено» имеет len>0 — тест
                        # проходил всегда). hybrid_search() → List[dict].
                        _out["results"] = searcher.hybrid_search(query, limit=3)
                    except Exception as e:
                        _out["error"] = str(e)

                # Используем оригинальный враппер через твой _run_with_timeout с лимитом 30 секунд
                res = self._run_with_timeout(_search, timeout=30.0)

                if isinstance(res, (Exception, TimeoutError)):
                    self.warnings.append(
                        {
                            "component": "search_quality",
                            "message": f"Тест поиска #{i} завершился с ошибкой/таймаутом: {res}",
                        }
                    )
                    continue

                results = _out["results"] or []
                # Скрытый баг оригинала: _out["error"] захватывался, но не
                # проверялся — ошибка поиска маскировалась под «пустой результат».
                if _out.get("error"):
                    self.warnings.append(
                        {
                            "component": "search_quality",
                            "message": (
                                f"Тест поиска #{i} ('{query}') завершился с ошибкой: {_out['error']}"
                            ),
                        }
                    )
                    continue

                # population_size: сколько собрано коллектором (сырые результаты)
                self.metrics.setdefault("search_quality_population_size", []).append(
                    len(results)
                )

                real_results = [r for r in results if self._is_quality_result(r)]
                if real_results:
                    passed_tests += 1
                else:
                    # eligible_seen > 0 здесь гарантирован (early-return выше):
                    # популяция есть, а собрано 0 — сломанный коллектор
                    self.warnings.append(
                        {
                            "component": "search_quality",
                            "message": (
                                f"Search шаг #{i} ('{query}'): 0 реальных результатов "
                                f"при {eligible_seen} eligible-чанков в индексе "
                                f"({len(results)} сырых). Причина не определена; "
                                f"проверьте `search_code` вручную, прежде чем "
                                f"считать коллектор сломанным."
                            ),
                        }
                    )

            self.metrics["search_quality_passed"] = passed_tests

        except Exception as e:
            self.warnings.append(
                {
                    "component": "search_quality",
                    "message": f"Synthetic monitoring error: {e}",
                }
            )
            self.metrics["search_quality_total_tests"] = 3

    def _build_report(self) -> Dict[str, Any]:
        """Формирование итогового отчёта."""
        total_issues = len(self.issues)
        total_warnings = len(self.warnings)

        if total_issues > 0:
            overall_health = "critical"
        elif total_warnings > 0:
            overall_health = "degraded"
        else:
            overall_health = "healthy"

        report = {
            "timestamp": self.report_timestamp,
            "overall_health": overall_health,
            "issues": self.issues,
            "warnings": self.warnings,
            "metrics": self.metrics,
        }

        return report


def format_health_report(report: Dict[str, Any]) -> str:
    """Форматирование отчёта для читаемого вывода.

    Поддерживаемые статусы: healthy / degraded / warning / critical.
    (См. INC-6BCB: добавлен 'degraded' для отличия обратимых warnings
    от жёстких 'critical' issues.)
    """
    # Эмодзи-индикатор статуса
    health_emoji = {
        "healthy": "🟢",
        "degraded": "🟡",
        "warning": "🟡",
        "critical": "🔴",
    }.get(report.get("overall_health", ""), "⚪")

    health_msg = {
        "healthy": "Всё в порядке",
        "degraded": "Работает, но есть предупреждения",
        "warning": "Есть предупреждения",
        "critical": "Обнаружены критические проблемы",
    }.get(report.get("overall_health", ""), "")

    lines = []
    lines.append("=" * 60)
    lines.append("Self-Diagnostic Report")
    lines.append("=" * 60)
    lines.append(f"Timestamp: {report['timestamp']}")
    lines.append(f"Overall Health: {health_emoji} {report['overall_health'].upper()}")
    if health_msg:
        lines.append(f"Message: {health_msg}")
    lines.append("")

    if report["issues"]:
        lines.append("ISSUES:")
        for issue in report["issues"]:
            lines.append(f"  - [{issue['component']}] {issue['message']}")
        lines.append("")

    if report["warnings"]:
        lines.append("WARNINGS:")
        for warning in report["warnings"]:
            lines.append(f"  - [{warning['component']}] {warning['message']}")
        lines.append("")

    if report["metrics"]:
        lines.append("METRICS:")
        for key, value in report["metrics"].items():
            lines.append(f"  - {key}: {value}")
        lines.append("")

    lines.append("=" * 60)
    return "\n".join(lines)
