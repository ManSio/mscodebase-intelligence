"""Базовый класс для MCP-инструментов с DI и ErrorBoundary.

Все инструменты наследуют MCPTool и получают зависимости через конструктор.

Multi-window (INC-6BCB):
  - Каждый инструмент вызывает resolve_indexer_for_request() вместо
    services.resolve(Indexer) напрямую.
  - Это обеспечивает per-project indexer из ProjectIndexerRegistry.
  - project_root определяется по приоритету:
    1) явный project_root в kwargs
    2) resolve_project_root() из MCP server
    3) fallback: project_root из DI (default)

Self-Indexing Protection (INC-6BCB-v3):
  - resolve_indexer_for_request() валидирует target path: если это
    Zed install dir или сам ext_root — бросает ToolError с понятным
    сообщением (вместо тихого индексирования мусора).
  - Каждый инструмент может вызвать _project_header() чтобы добавить
    в output строку вида "📂 Project: <path>" — пользователь сразу
    видит, ГДЕ идёт индексация.
"""

from __future__ import annotations

import asyncio
import logging
import os
import time
from abc import ABC, abstractmethod
from pathlib import Path
from typing import Any, Optional

from src.core.di_container import (
    IndexerFactoryKey,
    ServiceCollection,
)
from src.core.error_handler import IndexNotReadyError, ToolError
from src.core.indexing.project_indexer_registry import (
    ProjectIndexerRegistry,
)
from src.core.utils.self_index_guard import _is_self_index_path
from src.utils.i18n import _

logger = logging.getLogger(__name__)


def resolve_indexer_for_intel(
    services: ServiceCollection,
    explicit_project_root: Optional[str] = None,
) -> Any:
    """Резолвит Indexer для read-only Intel tools с FALLBACK на любой валидный workspace.

    Отличие от resolve_indexer_for_request():
    - Если resolved project_path = self-indexing (_ext_root / Zed install / None),
      и в ProjectIndexerRegistry есть другие активные indexer-ы —
      выбираем первый non-self-indexing.
    - Это позволяет intel_* tools (intel_get_runtime_status, intel_get_project_memory,
      и т.п.) показывать состояние **другого** активного workspace, даже если
      default = self-indexing fallback.

    Для write-tools (search_code, index_project_dir, notify_change) — НЕ
    используется, чтобы не было silent redirect на чужой проект.

    Returns:
        Indexer (singleton per project_path). Если ВСЕ workspaces = self-indexing
        (крайне редкий случай) — возвращает default и self-indexing guard
        сработает с понятным сообщением.
    """
    from src.core.di_container import IndexerFactoryKey, ProjectIndexerRegistry, ProjectRootKey
    from src.core.indexing.project_indexer_registry import ProjectIndexerRegistry as PIReg
    from src.core.project_resolution import resolve_project_root as _rpr

    # 1. explicit project_root (highest priority) — bypass fallback, guard всё ещё
    #    активен на уровне resolve_indexer_for_request ниже.
    if explicit_project_root and explicit_project_root.strip():
        target = Path(explicit_project_root).resolve()
    else:
        try:
            target = _rpr()
        except Exception as _rpr_err:
            logger.debug(f"resolve_project_root fallback: {_rpr_err}")
            target = services.resolve(ProjectRootKey)

    # 2. Если target — self-indexing, ищем первый non-self-indexing в registry.
    if _is_self_index_path(target):
        try:
            registry: PIReg = services.resolve(ProjectIndexerRegistry)
            with registry._meta_lock:
                # Ищем ПЕРВЫЙ non-self-indexing (по порядку создания).
                for p in registry._indexers.keys():
                    if not _is_self_index_path(p):
                        target = p
                        break
        except Exception as _e:
            logger.warning("exception", exc_info=True)
            pass
    # 3. Резолвим через ту же логику, но без self-indexing guard
    #    (мы уже отфильтровали self-index paths выше).
    registry: ProjectIndexerRegistry = services.resolve(ProjectIndexerRegistry)
    factory = services.resolve(IndexerFactoryKey)
    return registry.get_indexer(target, factory=factory)


def resolve_indexer_for_request(
    services: ServiceCollection,
    explicit_project_root: Optional[str] = None,
) -> Any:
    """Резолвит Indexer для текущего MCP-запроса с учётом multi-window.

    Приоритет project_path:
    1) explicit_project_root (из kwargs инструмента)
    2) resolve_project_root() (CWD → PROJECT_PATH env → Zed SQLite → ZED_WORKTREE_ROOT → ext_root)
    3) fallback: default project_path из DI

    Self-Indexing Protection (INC-6BCB-v3): если target path попадает
    в self-indexing targets (Zed install, ext_root, None) — бросает
    ToolError с инструкцией что делать.

    Args:
        services: ServiceCollection.
        explicit_project_root: project_path из аргументов вызова.

    Returns:
        Indexer (singleton per project_path, из ProjectIndexerRegistry).

    Raises:
        ToolError: если target — self-indexing path. Error содержит
            hint и safe alternatives (открыть правильный проект).
    """
    from src.core.di_container import ProjectRootKey
    from src.core.project_resolution import resolve_project_root as _rpr

    if explicit_project_root and explicit_project_root.strip():
        target = Path(explicit_project_root).resolve()
    else:
        # active project из set_project tool — приоритет над CWD-first.
        # Живёт в mcp-слое: в core (resolve_project_root) импорт mcp.tools
        # запрещён слоевым гейтом (test_core_does_not_import_mcp).
        target = None
        try:
            from src.mcp.tools.indexing_tools import get_active_project_root
            _active = get_active_project_root()
            if _active:
                _p = Path(_active).resolve()
                if _p.exists():
                    target = _p
        except Exception:
            pass
        if target is None:
            try:
                target = _rpr()
            except Exception as _rpr_err:
                logger.debug(f"resolve_project_root fallback: {_rpr_err}")
                target = services.resolve(ProjectRootKey)

    # Self-indexing guard (INC-6BCB-v3)
    if _is_self_index_path(target):
        raise ToolError(
            status="error",
            message=(
                f"Self-indexing blocked: target path is not a user project. "
                f"Resolved: {target}"
            ),
            detail=(
                "🚨 ПРОЕКТ НЕ ОПРЕДЕЛЁН. Текущий project_root = ext_root (само расширение).\n\n"
                "Причина: LSP bridge пуст — ZED_WORKTREE_ROOT не установлен на Windows,\n"
                "и LSP-сервер ещё не записал project_root в bridge-файл.\n\n"
                "Что делать:\n"
                "  1. Открой ЛЮБОЙ .py файл в твоём проекте (вкладка редактора).\n"
                "     LSP стартанёт → запишет project_root в bridge → MCP прочитает.\n"
                "  2. Или передай project_root явно в каждый инструмент.\n"
                "  3. Или установи PROJECT_PATH в .zed/settings.json проекта.\n\n"
                "Проверка: intel_get_runtime_status → bridge: None = LSP ещё не запущен."
            ),
        )

    registry = services.resolve(ProjectIndexerRegistry)
    factory = services.resolve(IndexerFactoryKey)
    return registry.get_indexer(target, factory=factory)


class MCPTool(ABC):
    """Базовый класс для всех MCP-инструментов.

    Каждый инструмент:
    - Получает зависимости через self._services (DI)
    - Имеет единый интерфейс execute()
    - Может проверять готовность индекса через require_index()
    - Вызывает resolve_indexer_for_request() для получения per-project indexer
    """

    def __init__(self, services: ServiceCollection, *, tool_name: Optional[str] = None):
        self._services = services
        self._tool_name = tool_name or self.__class__.__name__
        # Multi-window: lazy cached Indexer. Первый resolve_indexer() создаёт,
        # последующие вызовы того же tool-а возвращают тот же instance.
        # При вызове resolve_indexer(explicit_project_root=other) — сбрасывается
        # (для cross-project tools типа IndexProjectDir).
        self._cached_indexer: Optional[Any] = None
        self._cached_indexer_path: Optional[Path] = None

    @property
    def name(self) -> str:
        """Имя инструмента (для регистрации в MCP)."""
        return self._tool_name

    @abstractmethod
    async def execute(self, **kwargs) -> Any:
        """Выполняет инструмент.

        Должен возвращать dict (JSON-сериализуемый) или str.
        Ошибки выбрасываются через ToolError.
        """
        ...

    def resolve_indexer(
        self,
        explicit_project_root: Optional[str] = None,
        bypass_cache: bool = False,
    ) -> Any:
        """Получает per-project Indexer для текущего запроса.

        С кэшированием: если project_path совпадает с предыдущим вызовом,
        возвращается тот же instance (singleton per project per tool).
        При смене project_path (cross-project tool) кэш сбрасывается.

        bypass_cache=True: всегда создаёт новый resolve (для случая когда
        registry мог вытеснить Indexer из LRU).
        """
        target = self._resolve_target_path(explicit_project_root)

        if (
            not bypass_cache
            and self._cached_indexer is not None
            and self._cached_indexer_path is not None
            and self._cached_indexer_path == target
        ):
            return self._cached_indexer

        idx = resolve_indexer_for_request(
            self._services,
            explicit_project_root=str(target) if target else None,
        )
        self._cached_indexer = idx
        self._cached_indexer_path = target
        return idx

    def resolve_searcher(self, explicit_project_root: Optional[str] = None) -> Any:
        """Возвращает searcher, привязанный к текущему indexer.

        Per-project: searcher живёт в indexer (см. DI factory).
        """
        return self.resolve_indexer(explicit_project_root).searcher

    def resolve_symbol_index(self, explicit_project_root: Optional[str] = None) -> Any:
        """Возвращает per-project symbol_index (через indexer)."""
        return self.resolve_indexer(explicit_project_root)._symbol_index

    def resolve_embedder(self) -> Any:
        """Embedder шарится между всеми проектами (singleton в DI)."""
        from src.providers.embedder.remote_embedder import RemoteEmbedder
        return self._services.resolve(RemoteEmbedder)

    def resolve_parser(self) -> Any:
        """CodeParser — stateless, шарится."""
        from src.core.indexing.parser import CodeParser
        return self._services.resolve(CodeParser)

    def _resolve_target_path(self, explicit_project_root: Optional[str]) -> Optional[Path]:
        """Резолвит Path для Indexer-lookup (multi-window)."""
        if explicit_project_root and explicit_project_root.strip():
            return Path(explicit_project_root).resolve()
        # Default: сначала пробуем resolve_project_root, потом DI.
        try:
            from src.core.project_resolution import resolve_project_root as _rpr
            return _rpr()
        except Exception as _e:
            logger.warning("exception", exc_info=True)
            pass
        try:
            from src.core.di_container import ProjectRootKey
            return self._services.resolve(ProjectRootKey)
        except Exception as _prk_err:
            logger.debug(f"ProjectRootKey resolve failed: {_prk_err}")
            return None

    def _safe_resolve_indexer(self, explicit_project_root: Optional[str] = None) -> Any:
            """Резолвит Indexer с late-fallback на non-self-indexing workspace.

            INC-6BCB-v3.1: для read-only tools (get_index_status, get_index_progress,
            watcher_status, intel_*) — если default indexer = self-indexing,
            и в реестре есть non-self-indexing — возвращаем тот.

            Для write-tools (search_code, index_project_dir, notify_change) —
            используй resolve_indexer() напрямую, чтобы избежать silent redirect
            на чужой проект.

            Returns:
                Indexer (никогда None — fallback на self._cached_indexer или
                registry._indexers[next(iter)] если вообще ничего нет).
            """
            try:
                idx = self.resolve_indexer(explicit_project_root)
                from src.core.utils.self_index_guard import _is_self_index_path
                if not _is_self_index_path(idx.project_path):
                    return idx
            except Exception as _e:
                logger.warning("exception", exc_info=True)
                pass
            # Fallback: первый non-self-indexing из реестра.
            try:
                from src.core.di_container import ProjectIndexerRegistry
                registry = self._services.resolve(ProjectIndexerRegistry)
                with registry._meta_lock:
                    for p, idx in registry._indexers.items():
                        from src.core.utils.self_index_guard import _is_self_index_path
                        if not _is_self_index_path(p):
                            return idx
            except Exception as _e:
                logger.warning("exception", exc_info=True)
                pass
            # Last resort: текущий (даже если self-indexing).
            try:
                return self.resolve_indexer(explicit_project_root)
            except Exception:
                raise ToolError(
                    status="error",
                    message="No active workspace found in registry",
                    detail=(
                        "LSP didn't write project_root to bridge, AND no other "
                        "workspace is open in Zed. Open a project in Zed first."
                    ),
                )

    _INDEX_WAIT_ENV = "MSCODEBASE_INDEX_WAIT_S"
    # 3 с, а не 8: ожидание живёт внутри инструмента, у которого свой
    # `error_boundary`. У `get_symbol_info` он 5000 мс, и бюджет 8 с превращал
    # честное «индекс пуст» в TIMEOUT с ложным советом «меньше результатов»
    # (ревью 2026-11-16).
    _INDEX_WAIT_DEFAULT_S = 3.0
    # Потолок: держим ниже самого короткого таймаута инструмента (5 с), иначе
    # `float("inf")`/`1e300` из env снова дают TIMEOUT вместо ответа.
    _INDEX_WAIT_MAX_S = 4.0
    # Сколько ждать появления признака «автоиндексация началась»: задача
    # создаётся сразу после handshake, но не мгновенно. 1 с покрывает гонку и
    # не заставляет пустой проект платить больше.
    _INDEX_START_GRACE_S = 1.0

    def _index_wait_budget(self) -> float:
        """Сколько секунд ждать первые чанки автоиндексации (env-настройка)."""
        raw = os.environ.get(self._INDEX_WAIT_ENV, "").strip()
        if not raw:
            return self._INDEX_WAIT_DEFAULT_S
        try:
            value = float(raw)
        except ValueError:
            return self._INDEX_WAIT_DEFAULT_S
        if value != value:  # NaN
            return self._INDEX_WAIT_DEFAULT_S
        return min(max(0.0, value), self._INDEX_WAIT_MAX_S)

    @staticmethod
    def _empty_index_hint(indexer, status: dict) -> str:
        """Почему индекс пуст — с советом, который соответствует состоянию.

        Раньше на пустом проекте без автоиндексации писали «Auto-index не
        завершился», хотя его никто и не запускал: совет уводил в сторону.
        Тексты — английский источник под `_()`.
        """
        from src.core.indexing import auto_index_state

        path = getattr(indexer, "project_path", "?")
        building = bool(
            status.get("is_reindexing")
            or status.get("reindex_in_progress")
            or auto_index_state.is_running()
        )
        if building:
            return _(
                "Index is being built for {path}. Retry in a few seconds or "
                "check codebase(action='index', path='progress').",
                path=path,
            )
        return _(
            "Index is empty for {path} and no indexing was started. Run "
            "intel_trigger_reindex() and poll intel_get_job_status "
            "until it completes.",
            path=path,
        )

    async def _wait_for_first_chunks(self, indexer, poll_s: float = 0.25) -> bool:
        """Ждёт появления первых чанков, пока идёт автоиндексация.

        Зачем: `initialize` отвечает через ~7 с после старта процесса, а
        автоиндексация в этот момент ещё пишет чанки (на живом проекте из 31
        файла — ~1 с). Первый запрос агента приходил через 7 мс после handshake
        и получал `Index is empty → run index_project_dir()`, хотя индексация
        уже шла.

        Ждём только при реальной индексации: `auto_index_state.is_running()`.
        На пустом проекте, где автоиндексация не запускалась, ожидание
        ограничено коротким окном появления признака (`_INDEX_START_GRACE_S`),
        иначе любой первый запрос платил бы полный бюджет впустую.
        """
        budget = self._index_wait_budget()
        if budget <= 0:
            return False

        from src.core.indexing import auto_index_state

        started = time.monotonic()
        deadline = started + budget
        grace_deadline = started + self._INDEX_START_GRACE_S
        while True:
            # Сначала статус, потом сон: последняя итерация не должна спать
            # после дедлайна (ревью 2026-11-16).
            try:
                status = await asyncio.to_thread(indexer.get_status)
            except Exception:  # noqa: BLE001 — статус не должен ломать запрос
                return False
            if status.get("total_chunks", 0) > 0:
                return True

            now = time.monotonic()
            indexing = auto_index_state.is_running()
            if not indexing and now >= grace_deadline:
                return False
            if now >= deadline:
                return False
            await asyncio.sleep(poll_s)

    async def require_ready_project(
        self,
        explicit_project_root: Optional[str] = None,
        timeout: float = 5.0,
    ):
        """Ожидает, пока проект не станет READY.

        Делегирует RuntimeCoordinator — единую точку принятия решения.
        Если Coordinator говорит "не готов" — поднимает ToolError
        с human-readable причиной.

        Двухстадийное ожидание:
        1. Быстрая проверка bridge (1с) — если LSP ещё не синхронизировался,
           сразу сообщаем "инициализация в процессе" вместо ожидания 5с.
        2. Полное ожидание READY (оставшиеся timeout секунд).

        Args:
            explicit_project_root: явный project_path (если None — default).
            timeout: макс. время ожидания в секундах (по умолч. 5с).

        Raises:
            ToolError: если проект не готов.
            IndexNotReadyError: если проект READY, но индекс пуст.
        """
        from src.core.runtime_coordinator import RuntimeCoordinator

        # Захватываем MCP-сессию: через неё фоновые задачи смогут присылать
        # уведомления о прогрессе индексации (замер 2026-11-16: notifications=0).
        from src.mcp.notifications import bind_session_from_request

        bind_session_from_request()

        coord = RuntimeCoordinator(self._services)
        target = self._resolve_target_path(explicit_project_root)

        # Stage 1: быстрая проверка bridge (1с)
        try:
            from src.core.lsp_project_bridge import read_project_from_bridge
            _bridge = read_project_from_bridge(max_wait=1.0)
            if _bridge is None:
                logger.info(
                    f"⏳ require_ready_project({target.name}): "
                    f"Bridge ещё пуст (LSP не синхронизирован). "
                    f"Жду READY..."
                )
        except Exception as _e:
            logger.warning("exception", exc_info=True)
            pass
        # Stage 2: полное ожидание через Coordinator
        verdict = await coord.can_execute(target, timeout=timeout)
        if not verdict:
            if verdict.reason in ("system_path", "project_resolution_failed"):
                raise ToolError(status="error", message=verdict.detail)
            raise ToolError(
                status="error",
                message=(
                    f"Project {target.name} is not ready "
                    f"({verdict.reason}, state={verdict.state}). "
                    f"Try again in a few seconds."
                ),
                detail=verdict.detail,
            )

        # Проверяем, что индекс не пуст
        try:
            indexer = self.resolve_indexer(explicit_project_root)
            # get_status() синхронный и может блокировать на lock БД
            # (инцидент 2026-08-25: full reindex замораживал event loop
            # минутами; IndexStatusReporter fast-fail-ит при is_reindexing,
            # to_thread — страховка для не-reindex транзиентных write-окон).
            status = await asyncio.to_thread(indexer.get_status)
            # Reindex-состояние (Вариант А, 2026-08-25): при переиндексации
            # get_status() возвращает кэш + status="reindexing". Если молчать,
            # агент увидит «Index is empty → run index_project_dir» и запустит
            # ВТОРОЙ reindex. Честный fast-fail: «жди, переиндексация идёт».
            # ⚠️ строго `is True`: MagicMock-truthy trap (инцидент 2026-08-13)
            # сломал бы все тулы в тестах (status.get → truthy MagicMock).
            _reindexing = (
                isinstance(status, dict) and status.get("reindex_in_progress") is True
            )
            if _reindexing:
                _pct = status.get("reindex_progress_pct")
                _eta = status.get("reindex_eta_sec")
                _tail = (
                    f" ({_pct}%"
                    + (f", ETA ~{_eta // 60}m {_eta % 60}s" if _eta is not None else "")
                    + ")"
                    if _pct is not None
                    else ""
                )
                raise ToolError(
                    status="warning",
                    message=(
                        f"⏳ Index is being reindexed{_tail} — "
                        "retry in a few seconds."
                    ),
                    detail=(
                        "Reindex in progress: search/index tools fast-fail until it "
                        "finishes. Poll intel_get_job_status for progress."
                    ),
                    recoverable=True,
                    code="REINDEX_IN_PROGRESS",
                )
            if status.get("total_chunks", 0) == 0:
                # Первый запрос после handshake приходит раньше, чем автоиндекс
                # успевает записать чанки (замер 2026-11-16: проект из 31 файла —
                # ingest ~1 с, запрос через 7 мс). Даём индексации короткий шанс
                # вместо совета «запусти индексацию», которая уже идёт.
                if not await self._wait_for_first_chunks(indexer):
                    raise IndexNotReadyError(
                        detail=self._empty_index_hint(indexer, status)
                    )
        except IndexNotReadyError:
            raise
        except ToolError:
            # Reindex-состояние (и другие целевые ToolError) — пробрасываем
            # как есть, со status/recoverable, а НЕ заворачиваем в «Failed to
            # check index status» (иначе агент теряет <<retry>>-семантику).
            raise
        except Exception as e:
            raise ToolError(
                status="error",
                message=f"Failed to check index status: {e}",
            )

    def require_index(self, explicit_project_root: Optional[str] = None):
        """Проверяет, что индекс готов. Бросает IndexNotReadyError если пуст."""
        indexer = self.resolve_indexer(explicit_project_root)
        status = indexer.get_status()
        if status.get("total_chunks", 0) == 0:
            raise IndexNotReadyError(
                detail=(
                    f"Index is empty for project: {indexer.project_path}. "
                    f"Run index_project_dir() to initialize the vector index."
                )
            )

    def _project_header(
        self,
        explicit_project_root: Optional[str] = None,
        prefix: str = "📂 Project: ",
    ) -> str:
        """Возвращает строку вида "📂 Project: <path>" для вывода в tool output.

        Используется инструментами чтобы пользователь сразу видел,
        ГДЕ именно идёт индексация/поиск. Не выбрасывает ошибок —
        если resolve_indexer упал (например, self-indexing), возвращает
        "📂 Project: <unknown>".

        Args:
            explicit_project_root: явный project_path (если None — default).
            prefix: эмодзи/префикс перед путём. По умолчанию "📂 Project: ".

        Returns:
            Готовая строка для добавления в output.

        Example:
            >>> self._project_header()
            '📂 Project: D:\\\\Project\\\\MSCodeBase'
        """
        try:
            indexer = self.resolve_indexer(explicit_project_root)
            path = indexer.project_path
            return f"{prefix}{path}"
        except Exception as _idx_err:
            logger.debug(f"Indexer unavailable for project path: {_idx_err}")
            return f"{prefix}<unknown — indexer unavailable>"

    def _project_metadata(
        self,
        explicit_project_root: Optional[str] = None,
    ) -> dict:
        """Возвращает dict с project_path + chunks_count для tool output.

        Полезно для MCP tools, которые возвращают структурированный JSON
        (Intel layer, GraphRAG, и т.п.). Пользователь видит в ответе
        ГДЕ искали + СКОЛЬКО чанков доступно.

        Example:
            >>> self._project_metadata()
            {'project_path': 'D:\\\\Project\\\\MSCodeBase', 'total_chunks': 519}
        """
        try:
            indexer = self.resolve_indexer(explicit_project_root)
            status = indexer.get_status()
            return {
                "project_path": str(indexer.project_path),
                "db_path": str(indexer.db_path) if hasattr(indexer, "db_path") else None,
                "total_chunks": status.get("total_chunks", 0),
                "unique_files": status.get("unique_files", 0),
            }
        except Exception as e:
            return {
                "project_path": None,
                "error": str(e),
            }


__all__ = ["MCPTool", "resolve_indexer_for_request", "resolve_indexer_for_intel", "_is_self_index_path"]
