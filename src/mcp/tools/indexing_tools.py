"""Инструменты индексации: notify_change, index_project_dir, index_health.

ИСПРАВЛЕНО (v2):
- notify_change использует DebounceBatch вместо searcher.reindex() на каждый файл
- Rate Limiter: максимум 10 notify_change в секунду
- CircuitBreaker для операций индексации
"""

from __future__ import annotations

import asyncio
import logging
import threading
import time
from pathlib import Path
from typing import Any, Dict, Optional

from src.core.di_container import ServiceCollection
from src.core.error_handler import ToolError, error_boundary
from src.core.project_resolution import ext_root as _ext_root
from src.core.rate_limiter import SlidingWindowRateLimiter
from src.mcp.tools.base import MCPTool

logger = logging.getLogger("mscodebase_server.indexing_tools")

# Background indexing jobs (audit 2026-11-09). `index_project_dir` used to await
# the whole run inside a 30 s hub timeout: black (381 files) took 77.6 s, the
# tool returned TIMEOUT while the index was still being written, and the agent
# had no job id to poll. Jobs are kept per project so `index progress` can
# report them without re-running anything.
_INDEX_JOBS: Dict[str, Dict[str, Any]] = {}
_INDEX_JOBS_LOCK = threading.Lock()


def _job_key(path: Any) -> str:
    return str(Path(path).resolve())


def get_index_job(project_root: str) -> Optional[Dict[str, Any]]:
    """Snapshot of the background indexing job for a project (or None)."""
    if not project_root or not str(project_root).strip():
        return None
    with _INDEX_JOBS_LOCK:
        job = _INDEX_JOBS.get(_job_key(project_root))
        return dict(job) if job else None


def _set_job(key: str, **fields: Any) -> None:
    with _INDEX_JOBS_LOCK:
        job = _INDEX_JOBS.setdefault(key, {})
        job.update(fields)
        # Bounded bookkeeping: finished jobs are history, not state.
        if len(_INDEX_JOBS) > 50:
            done = [
                k for k, v in _INDEX_JOBS.items() if v.get("state") != "running"
            ]
            for stale in done[:10]:
                _INDEX_JOBS.pop(stale, None)


class NotifyChangeTool(MCPTool):
    """notify_change — обновляет индекс одного файла через LSP VFS или диск.

    ★ ИСПРАВЛЕНО: вместо searcher.reindex() на каждый файл используется
    DebounceBatch. BM25 перестраивается пакетно (раз в 500ms или при 100 файлах).
    """

    def __init__(self, services: ServiceCollection):
        super().__init__(services, tool_name="notify_change")
        # Multi-window (INC-6BCB-v2): DebounceBatch больше НЕ singleton в DI.
        # Per-project batch создаётся внутри Indexer-фабрики и доступен
        # как indexer.bm25_batch. Берём per-call через resolve_indexer().
        self.rate_limiter = services.resolve(SlidingWindowRateLimiter)

    @error_boundary("notify_change", timeout_ms=30000)
    async def execute(
        self,
        file_path: str,
        project_root: str = "",
        kwargs: Optional[Dict[str, Any]] = None,
    ) -> str:
        # ★ RATE LIMIT: максимум 10 notify_change в секунду ★
        # acquire() теперь sync (threading.Lock) — см. INC-53EC / REFC-03.
        if not self.rate_limiter.acquire("notify_change", max_per_sec=10.0):
            return (
                "⚠️ Rate limit exceeded: too many notify_change calls. Wait and retry."
            )

        # project_root: явный проект (мультипроектный агент). Без него —
        # активный; до аудита 2026-11-09 обновлять индекс неактивного
        # проекта было невозможно.
        root = self._get_project_root(project_root)
        # The root is now agent-supplied; keep the same artifact guard as
        # index_project_dir/set_project (red team 2026-11-09).
        try:
            from src.core.system_artifacts import SystemArtifacts

            if SystemArtifacts.is_system_path(root):
                return f"❌ Refusing to index a system directory: {root}"
        except ImportError:
            pass
        # Multi-window (INC-6BCB): per-project Indexer.
        indexer = self.resolve_indexer(explicit_project_root=str(root))

        # P0-1/P1-1 (аудит 2026-12-03): «✅ Queued» нельзя возвращать процессу,
        # который не имеет права записи. Иначе read-only экземпляр писал в
        # общий индекс, а пользователь видел успех.
        _dbm = getattr(indexer, "db_manager", None)
        if _dbm is not None:
            try:
                _dbm.ensure_write_permission(wait=False)
            except Exception as _ro_err:  # noqa: BLE001 — отказ с причиной
                return (
                    "❌ Не проиндексировано: база занята другим процессом MCP "
                    f"(read-only). {_ro_err}"
                )

        # P1-2 (аудит 2026-12-03): файл удалён — убрать его из индекса.
        # Раньше notify_change падал «File does not exist», чанки оставались,
        # и поиск отдавал несуществующий путь (C11/C20, RT-4).
        _raw_target = Path(file_path)
        _candidate = (
            _raw_target.resolve()
            if _raw_target.is_absolute()
            else (root / _raw_target).resolve()
        )
        if not _candidate.exists():
            try:
                _rel_missing = str(_candidate.relative_to(root)).replace("\\", "/")
            except ValueError:
                return f"❌ Файл вне проекта: {file_path}"
            removed = await asyncio.to_thread(
                indexer.remove_file_from_index, _rel_missing
            )
            if removed is None:
                return (
                    f"⚠️ Файл удалён из индекса частично: {_rel_missing}. "
                    "Часть слоёв не ответила — подробности в логе."
                )
            return (
                f"🗑️ Удалён из индекса: {_rel_missing}"
                if removed
                else f"ℹ️ Файла нет и в индексе его не было: {_rel_missing}"
            )

        rel_path = self._resolve_and_validate_path(file_path, root)
        # Получаем контент из LSP VFS или с диска
        content, source = await self._get_content(rel_path)

        rel_path_str = str(rel_path.relative_to(root)).replace("\\", "/")

        # Consistency Engine (WS2): источник изменён — индекс станет устаревшим
        # до завершения фоновой переиндексации.
        try:
            from src.core.consistency import get_consistency_tracker

            _tracker = get_consistency_tracker()
            _tracker.mark_stale("source", f"notify_change: {rel_path_str}")
            _tracker.mark_stale("index", f"notify_change: {rel_path_str}")
            # system_alerts: память тоже могла устареть (файлы меняются) —
            # ставим STALE, чтобы следующий VOR-проход перепроверил узлы.
            # Алерт — только при ПЕРВОМ переходе в STALE (не спамим на каждый
            # notify_change: reason меняется, дедуп AlertStore его пропустит).
            memory_state = _tracker.get("memory")["state"]
            _tracker.mark_stale("memory", f"notify_change: {rel_path_str}")
            if memory_state != "STALE":
                from src.core.intelligence.alert_store import get_alert_store

                get_alert_store(root).push(
                    "memory_stale",
                    "Файлы изменились — память отмечена STALE; узлы будут перепроверены "
                    "следующим VOR-проходом (cooldown 120s)",
                    {"reason": f"notify_change: {rel_path_str}"},
                )
        except Exception:  # noqa: BLE001 — консистентность не блокирует индексацию
            pass

        # ★ FIX (fire-and-forget, §5.16 / async): re-embed одного файла через
        # ONNX CPU занимает ДОЛЬШЕ транспортного таймаута Zed -> прямой вызов
        # (даже через to_thread) обрывается по таймауту транспорта, хотя
        # операция идёт. Решение: НЕ ждём завершения, возвращаем "queued"
        # сразу, а индексацию делаем в фоне (loop.create_task). Event loop
        # не блокируется (to_thread внутри task), транспортный таймаут не срабатывает.
        async def _background_index():
            try:
                await asyncio.to_thread(
                    indexer._index_single_file,
                    rel_path,
                    rel_path_str,
                    content=content,
                    source=source,
                )
                batch = getattr(indexer, "bm25_batch", None)
                if batch is not None:
                    await batch.add(rel_path_str)
                elif indexer.searcher:
                    await asyncio.to_thread(indexer.searcher.reindex)
                logger.info(f"📊 notify_change done (bg): {rel_path_str}")
            except Exception as _e:
                logger.warning(f"notify_change bg error for {rel_path_str}: {_e}")

        try:
            asyncio.get_event_loop().create_task(_background_index())
        except RuntimeError:
            # Нет running loop (не должно быть в MCP) — фоллбэк на прямой вызов
            await _background_index()

        # INC-6BCB-v3: project header — пользователь видит ГДЕ индексирует.
        return (
            f"✅ Queued for reindex: {rel_path_str} (source: {source})\n"
            f"{self._project_header(str(root))}"
        )

    def _get_project_root(self, explicit: str = "") -> Path:
        """Корень проекта: явный project_root или активный (resolve_project_root).

        resolve_project_root, а не DI ProjectRootKey: set_project меняет именно
        его (MSCODEBASE_PROJECT_PATH), и notify_change должен следовать за
        переключением, а не оставаться на проекте старта (аудит 2026-11-09).
        """
        if explicit and explicit.strip():
            return Path(explicit).resolve()
        from src.core.project_resolution import resolve_project_root

        return resolve_project_root()

    def _resolve_and_validate_path(self, file_path: str, project_root: Path) -> Path:
        """Проверяет и резолвит путь."""
        raw_path = Path(file_path)
        if raw_path.is_absolute():
            path = raw_path.resolve()
        else:
            path = (project_root / raw_path).resolve()

        if not path.exists():
            raise ToolError(
                message=f"File does not exist: {file_path}",
                status="error",
                detail="Check the path and try again",
            )

        try:
            path.relative_to(project_root)
        except ValueError:
            raise ToolError(
                message=f"File outside project: {file_path}",
                status="error",
            )

        return path

    async def _get_content(self, path: Path) -> tuple[Optional[str], str]:
        """Пытается получить текст из LSP VFS, fallback — диск."""
        content = None

        # Пытаемся получить из LSP VFS (актуальная версия из памяти Zed)
        try:
            from src.hybrid_server import server as lsp_server

            if lsp_server and hasattr(lsp_server, "workspace"):
                uri = f"file:///{str(path).replace(chr(92), '/')}"
                doc = lsp_server.workspace.get_document(uri)
                if doc and hasattr(doc, "source"):
                    content = doc.source
                    logger.debug(
                        f"notify_change: got from LSP VFS ({len(content)} chars)"
                    )
        except Exception:
            pass  # LSP VFS недоступен — ок, читаем с диска

        # Если есть shared_indexer (hybrid mode) — используем через него
        if content is not None:
            try:
                from src.hybrid_server import shared_indexer

                if shared_indexer._initialized:
                    await shared_indexer.index_file(path, content)
                    return content, "lsp_vfs_hybrid"
            except (ImportError, Exception):
                pass

            return content, "lsp_vfs"

        return None, "filesystem"


class IndexGitUrlTool(MCPTool):
    """index_git_url — «дали URL → получили индекс» (Фаза 2, ТЗ §2.1).

    Клонирует allowlisted git-репозиторий через GitUrlSource (SRC/sources/git_url),
    индексирует клон как локальный workspace. Read-only: write в remote-репо
    запрещён (ТЗ рекомендация 3). Ошибки источника → INCONCLUSIVE-ответ с kind
    (ТЗ §6.5), не crash.
    """

    def __init__(self, services: ServiceCollection):
        super().__init__(services, tool_name="index_git_url")

    @error_boundary("index_git_url", timeout_ms=300000)
    async def execute(self, url: str, kwargs: Optional[Dict[str, Any]] = None) -> str:
        import asyncio

        from src.core.di_container import GitUrlSourceFactoryKey

        if not url or not url.strip():
            return "❌ index_git_url: required url (например https://github.com/org/repo.git)"
        try:
            # Фабрика из DI: composition root владеет конкретикой GitUrlSource
            # (гейт слоёв запрещает mcp/tools импортировать src.sources напрямую).
            factory = self._services.resolve(GitUrlSourceFactoryKey)
            source = factory(url.strip())
            path = await source.resolve()
        except Exception as e:  # noqa: BLE001 — сбой источника = INCONCLUSIVE для тула
            kind = getattr(e, "kind", "clone_error")
            logger.error(f"index_git_url: resolve failed [{kind}]: {e}")
            return (
                f"❌ INCONCLUSIVE [{kind}]: {e}\n"
                f"  Это не сбой движка: источник не получен "
                f"(недоступен/домен не в allowlist/превышен лимит)."
            )

        logger.info(f"🔄 Indexing remote repo {url.strip()} (cached at {path})...")
        indexer = self.resolve_indexer(explicit_project_root=str(path))
        try:
            indexed = await asyncio.to_thread(indexer.index_project, path)
        except Exception as e:  # noqa: BLE001 — единый внешний ответ тула
            logger.error(f"index_git_url: indexing error: {e}")
            return f"❌ Ошибка индексации: {e}\n  💡 Проверь embed-сервис и повтори."
        return (
            f"✅ Индексирован remote-репозиторий: {url.strip()}\n"
            f"  • Путь (кэш, LRU(5)+TTL 24ч): {path}\n"
            f"  • Обработано файлов: {indexed}\n"
            f"  • Read-only: write в remote-репо запрещён (ТЗ рекомендация 3)"
        )


class IndexProjectDirTool(MCPTool):
    """index_project_dir — полная индексация проекта."""

    def __init__(self, services: ServiceCollection):
        super().__init__(services, tool_name="index_project_dir")
        # Multi-window: Indexer per-call.

    @error_boundary("index_project_dir", timeout_ms=300000)
    async def execute(
        self,
        path: str,
        kwargs: Optional[Dict[str, Any]] = None,
    ) -> str:
        target_path = Path(path).resolve()
        if not target_path.exists():
            return f"❌ Path does not exist: {path}"

        # Захват MCP-сессии до старта фонового потока: уведомления о прогрессе
        # индексации уходят хосту через эту сессию.
        from src.mcp.notifications import bind_session_from_request

        bind_session_from_request()

        # INC-6BCB-v3: self-indexing guard в resolve_indexer уже заблокировал бы
        # эту операцию, но даём более понятное сообщение ДО создания Indexer.
        # Используем SystemArtifacts (Layer 1) — не нужно импортировать
        # lsp_project_bridge или mcp.server напрямую.
        from src.core.system_artifacts import SystemArtifacts

        if SystemArtifacts.is_system_path(target_path):
            return (
                f"❌ Refusing to index system directory: {target_path}\n"
                f"  Это self-indexing. Открой проект явно."
            )
        try:
            if target_path.resolve() == _ext_root.resolve():
                return (
                    f"❌ Refusing to index extension's own directory: {target_path}\n"
                    f"  Это исходники самого MCP/LSP. Открой проект явно."
                )
        except Exception as _e:
            logger.warning("exception", exc_info=True)
            pass
        # Запускаем полную индексацию в фоновом ПОТОКЕ и сразу отдаём job id.
        # Раньше вызов ждал весь прогон внутри 30-секундного таймаута хаба:
        # black (381 файл, 77.6 s) получал TIMEOUT, хотя запись продолжалась,
        # и агенту нечем было опросить прогресс (аудит 2026-11-09).
        logger.info(f"🔄 Starting full indexing for {target_path.name}...")
        key = _job_key(target_path)
        with _INDEX_JOBS_LOCK:
            running = _INDEX_JOBS.get(key)
            if running and running.get("state") == "running":
                return (
                    f"🔄 Индексация уже идёт: {target_path.name}\n"
                    f"  • начата: {time.strftime('%H:%M:%S', time.localtime(running.get('started_at', 0)))}\n"
                    f"  • прогресс: codebase(action=\"index\", path=\"progress\", "
                    f"project_root=\"{target_path}\")"
                )
            _INDEX_JOBS[key] = {
                "state": "running",
                "project_path": str(target_path),
                "started_at": time.time(),
                "files": 0,
                "error": "",
            }

        # Multi-window: получаем per-project Indexer (lazy создаётся
        # в registry, не singleton).
        try:
            indexer = self.resolve_indexer(explicit_project_root=str(target_path))
        except Exception as exc:  # noqa: BLE001 — ошибка уходит в job, не в 500
            _set_job(
                key, state="error", error=str(exc), finished_at=time.time()
            )
            return f"❌ Не удалось открыть проект {target_path.name}: {exc}"
        services = self._services

        # P0-1 (ревью 2026-12-03): не отвечаем «запущена», если писать нельзя.
        # Гейт внутри index_project сработал бы уже в фоновом потоке, а агент
        # увидел бы успешный старт.
        _dbm = getattr(indexer, "db_manager", None)
        if _dbm is not None:
            try:
                _dbm.ensure_write_permission(wait=False)
            except Exception as _ro_err:  # noqa: BLE001 — отказ с причиной
                _set_job(
                    key, state="error", error=str(_ro_err), finished_at=time.time()
                )
                return (
                    "❌ Индексация не запущена: база занята другим процессом MCP "
                    f"(read-only). {_ro_err}"
                )

        # Уведомления хосту: раньше полная индексация шла молча, и агент мог
        # только опрашивать progress вручную (замер 2026-11-16: notifications=0).
        from src.mcp import notifications as _notify

        _loop = asyncio.get_running_loop()
        _last_pct = {"value": -10.0}

        def _progress(current, done, total, phase="indexing"):
            try:
                # `current` — путь файла (строка), число обработанных — `done`.
                pct = (done / total * 100.0) if total else 0.0
                if pct - _last_pct["value"] < 10.0:
                    return
                _last_pct["value"] = pct
                _notify.schedule(
                    _notify.notify_log(
                        "info",
                        f"Индексация {target_path.name}: {done}/{total} ({pct:.0f}%)",
                        "mscodebase.indexer",
                    ),
                    _loop,
                )
            except Exception:  # noqa: BLE001 — прогресс не должен ломать индексацию
                pass

        try:
            _notify.schedule(
                _notify.notify_log(
                    "info", f"Индексация началась: {target_path}", "mscodebase.indexer"
                ),
                _loop,
            )
        except RuntimeError:  # loop уже закрыт (например, тест завершился)
            pass

        def _worker() -> None:
            started = time.time()
            registry = None
            try:
                from src.core.di_container import (
                    ProjectIndexerRegistry as _RegistryKey,
                )
                from src.core.indexing.project_indexer_registry import ProjectState

                registry = services.resolve(_RegistryKey)
                registry.set_state(target_path, ProjectState.INDEXING)
            except Exception:  # noqa: BLE001 — state machine не блокирует индексацию
                registry = None
            try:
                import inspect

                try:
                    _accepts_progress = (
                        "progress_callback"
                        in inspect.signature(indexer.index_project).parameters
                    )
                except (TypeError, ValueError):
                    _accepts_progress = False
                if _accepts_progress:
                    indexed = indexer.index_project(
                        target_path, progress_callback=_progress
                    )
                else:
                    indexed = indexer.index_project(target_path)
                _set_job(
                    key,
                    state="done",
                    files=indexed,
                    finished_at=time.time(),
                    elapsed_s=round(time.time() - started, 1),
                )
                try:
                    _notify.schedule(
                        _notify.notify_log(
                            "info",
                            f"Индексация завершена: {target_path.name} "
                            f"({indexed} файлов)",
                            "mscodebase.indexer",
                        ),
                        _loop,
                    )
                except RuntimeError:  # loop закрыт — уведомление не обязательно
                    pass
                if registry is not None:
                    registry.set_state(target_path, ProjectState.READY)
                logger.info(
                    f"✅ Indexing done for {target_path.name}: "
                    f"{indexed} files in {time.time() - started:.1f}s"
                )
            except Exception as exc:  # noqa: BLE001 — ошибка уходит в job
                _set_job(
                    key,
                    state="error",
                    error=str(exc),
                    finished_at=time.time(),
                    elapsed_s=round(time.time() - started, 1),
                )
                if registry is not None:
                    registry.set_state(target_path, ProjectState.FAILED)
                logger.error(f"Indexing error for {target_path.name}: {exc}")

        threading.Thread(
            target=_worker,
            name=f"index-{target_path.name}",
            # Non-daemon: the same guarantee as the previous to_thread call —
            # a graceful process exit waits for the index write instead of
            # killing it mid-transaction.
            daemon=False,
        ).start()
        return (
            f"🔄 Индексация запущена в фоне: {target_path.name}\n"
            f"  • job: {key}\n"
            f"  • прогресс: codebase(action=\"index\", path=\"progress\", "
            f"project_root=\"{target_path}\")\n"
            f"  • поиск продолжает отвечать по текущему индексу"
        )


class IndexHealthTool(MCPTool):
    """index_health — диагностика и самовосстановление индекса."""

    def __init__(self, services: ServiceCollection):
        super().__init__(services, tool_name="index_health")
        # Multi-window: Indexer per-call.

    @error_boundary("index_health", timeout_ms=10000)
    async def execute(
        self,
        project_root: str = "",
        kwargs: Optional[Dict[str, Any]] = None,
    ) -> dict:
        from src.core.indexing.index_guard import quick_health_check

        if project_root:
            target_path = Path(project_root).resolve()
        else:
            # Default: берём из DI project_root (single-window).
            from src.core.di_container import ProjectRootKey

            target_path = self._services.resolve(ProjectRootKey)
        if not target_path.exists():
            return {
                "status": "error",
                "message": f"Path does not exist: {project_root}",
            }

        # Находим путь к БД (вне проекта, Задача 4/5)
        from src.core.indexing.indexer import _generate_unique_db_path

        db_path = _generate_unique_db_path(target_path)

        if not db_path.exists():
            return {
                "status": "warning",
                "message": f"Database not found: {db_path.name}",
                "recovery_hint": "Run index_project_dir() to create",
                **self._project_metadata(str(target_path)),  # INC-6BCB-v3
            }

        health = quick_health_check(db_path)

        return {
            "status": "ok" if health["healthy"] else "warning",
            "table_exists": health["table_exists"],
            "row_count": health["row_count"],
            "schema_ok": health["schema_ok"],
            "symbol_index_exists": health["symbol_index_exists"],
            "healthy": health["healthy"],
            "error": health.get("error"),
            **self._project_metadata(str(target_path)),  # INC-6BCB-v3
        }


_active_project_root: str = ""


def get_active_project_root() -> str:
    return _active_project_root


class SetProjectTool(MCPTool):
    """set_project — переключить активный проект без перезапуска сервера."""

    def __init__(self, services: ServiceCollection):
        super().__init__(services, tool_name="set_project")

    @error_boundary("set_project", timeout_ms=5000)
    async def execute(
        self,
        project_root: str,
        kwargs: Optional[Dict[str, Any]] = None,
    ) -> str:
        global _active_project_root
        from pathlib import Path

        target = Path(project_root).resolve()
        if not target.exists():
            return f"❌ Path does not exist: {project_root}"

        # Same two guards as index_project_dir (audit 2026-11-09 red team):
        # switching the whole process to a system directory or to the extension
        # source would make every later relative call resolve into it.
        try:
            from src.core.system_artifacts import SystemArtifacts

            if SystemArtifacts.is_system_path(target):
                return f"❌ Refusing to switch to system directory: {target}"
        except ImportError:
            pass
        # A drive root ("C:\\") is not in the artifact list but switching the
        # whole process there would index the entire disk.
        if target == Path(target.anchor):
            return f"❌ Refusing to switch to a drive root: {target}"
        try:
            from src.core.project_resolution import ext_root as _ext

            if target == _ext.resolve():
                return f"❌ Refusing to switch to the extension directory: {target}"
        except Exception:  # noqa: BLE001 — guard must not block a valid switch
            pass

        _active_project_root = str(target)

        from src.core.project_resolution import reset_project_root_cache
        reset_project_root_cache()

        import os
        # MSCODEBASE_PROJECT_PATH is the only override ranked ABOVE CWD in
        # resolve_project_root() (position 0.5). PROJECT_PATH alone is position 2,
        # so in a server whose CWD is the original workspace the switch was a
        # no-op while this tool reported success (audit 2026-11-09).
        os.environ["MSCODEBASE_PROJECT_PATH"] = str(target)
        os.environ["PROJECT_PATH"] = str(target)
        logger.info(f"set_project: active project is now {target}")

        return (
            f"✅ Project switched to: {target}\n"
            f"  All subsequent tool calls will use this project."
        )


__all__ = [
    "NotifyChangeTool",
    "IndexProjectDirTool",
    "IndexHealthTool",
    "IndexGitUrlTool",
    "SetProjectTool",
    "get_active_project_root",
    "get_index_job",
]
