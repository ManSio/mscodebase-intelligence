"""Dependency Injection Container для MSCodeBase.

Одно место регистрации всех зависимостей. Каждый компонент
получает только то, что ему нужно (Constructor Injection).

Решает проблему тройной инициализации:
- main.py создавал одни компоненты
- hybrid_server.py дублировал всю инициализацию
- lsp_main.py создавал третью копию через init_components()

Теперь: один ServiceCollection → все компоненты зарегистрированы один раз.
"""

from __future__ import annotations

import asyncio
import logging
import threading
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Type, TypeVar

from src.core.graph import PropertyGraph
from src.core.indexing.file_guard import FileGuard
from src.core.indexing.indexer import Indexer, _generate_unique_db_path
from src.core.indexing.parser import CodeParser
from src.core.indexing.project_indexer_registry import (
    ProjectIndexerRegistry,
)
from src.core.indexing.resource_monitor import get_global_resource_monitor
from src.core.rate_limiter import (
    CircuitBreaker,
    DebounceBatch,
    DebounceConfig,
    SlidingWindowRateLimiter,
)
from src.core.search.engine import Searcher
from src.core.search.graph_adapter import SymbolIndexAdapter
from src.providers.embedder.remote_embedder import RemoteEmbedder

logger = logging.getLogger("mscodebase_server.di")

T = TypeVar("T")


class ProjectRootKey:
    """Sentinel-ключ для project_root в DI. Импортируется потребителями."""

    pass


class IndexerFactoryKey:
    """Sentinel-ключ для Indexer factory в DI (см. INC-6BCB / multi-window)."""

    pass


class GitUrlSourceFactoryKey:
    """Sentinel-ключ для фабрики WorkspaceSource по git-URL (Фаза 2 Universal Engine).

    Composition root (этот файл) владеет конкретикой (src.sources.git_url),
    потребители (тулы/indexer) получают абстракцию через DI — гейт слоёв
    запрещает mcp/tools импортировать src.sources напрямую."""

    pass


# Экспортируем для потребителей.
__all__ = [
    "ServiceCollection",
    "ProjectRootKey",
    "IndexerFactoryKey",
    "create_service_collection",
]


class ServiceCollection:
    """Service Collection (аналог IServiceCollection из .NET).

    Позволяет регистрировать синглтоны и фабрики. Все инструменты
    получают зависимости через конструктор, а не через замыкание.

    Example:
        services = ServiceCollection()
        services.add_singleton(Path, project_root)
        services.add_singleton(Indexer, indexer_instance)
        indexer = services.resolve(Indexer)
    """

    def __init__(self):
        self._instances: Dict[type, Any] = {}  # Уже созданные экземпляры
        self._factories: Dict[type, Callable] = {}  # Фабрики для ленивых синглтонов
        # RLock (ARCH-02): factory, вызывающая resolve() рекурсивно (nested resolve),
        # не дедлокнет. threading.Lock дедлокнул бы на том же потоке.
        self._lock = threading.RLock()  # защита resolve от параллельного создания (P2-18)

    def add_singleton(self, key: type, instance: Any = None):
        """Регистрирует синглтон (существующий экземпляр).

        Args:
            key: Тип для резолвинга (например, Indexer)
            instance: Экземпляр. Если None — будет использована фабрика.
        """
        if instance is not None:
            self._instances[key] = instance
            logger.debug(f"DI registered: {key.__name__} (instance)")

    def add_factory(self, key: type, factory: Callable[..., Any]):
        """Регистрирует фабрику для ленивого создания экземпляра.

        Фабрика вызывается один раз при первом resolve().

        Args:
            key: Тип для резолвинга
            factory: Функция, возвращающая экземпляр
        """
        self._factories[key] = factory
        logger.debug(f"DI registered: {key.__name__} (factory)")

    def resolve(self, key: Type[T]) -> T:
        """Резолвит зависимость по типу.

        Приоритет:
        1. Уже созданные экземпляры (singleton)
        2. Фабрики (ленивое создание, создаётся один раз)

        Raises:
            KeyError: Если тип не зарегистрирован
        """
        # 1. Проверяем уже созданные экземпляры
        with self._lock:
            if key in self._instances:
                return self._instances[key]

            # 2. Проверяем фабрики. Lock гарантирует один экземпляр при
            # параллельном resolve. В текущей кодовой базе фабрики через
            # add_factory не регистрируются (все — add_singleton), поэтому
            # re-entrant resolve невозможен; при появлении таких фабрик
            # потребуется RLock.
            if key in self._factories:
                instance = self._factories[key](self)
                self._instances[key] = instance
                logger.debug(f"DI resolved (lazy): {key.__name__}")
                return instance

        raise KeyError(
            f"Dependency '{key.__name__}' not registered in ServiceCollection. "
            f"Available types: {list(self._instances.keys()) + list(self._factories.keys())}"
        )

    async def shutdown(self):
        """Закрывает все зарегистрированные сервисы, реализующие close().

        Вызывается при остановке MCP-сервера для корректного освобождения
        ресурсов (файловые дескрипторы, HTTP-сессии, tree-sitter runtime).
        """
        closed = 0

        for key, instance in self._instances.items():
            close_method = getattr(instance, "close", None)
            if callable(close_method):
                try:
                    if asyncio.iscoroutinefunction(close_method):
                        await close_method()
                    else:
                        close_method()
                    closed += 1
                except Exception as e:
                    logger.debug(f"DI shutdown: {key.__name__}.close() error: {e}")

        logger.info(f"DI shutdown: {closed} services closed")

    def list_registered(self) -> List[type]:
        """Возвращает список всех зарегистрированных типов."""
        return list(self._instances.keys()) + list(self._factories.keys())


def create_service_collection(
    project_root: Path,
    embedder: Optional[RemoteEmbedder] = None,
) -> ServiceCollection:
    """Создает и настраивает DI контейнер.

    ЕДИНСТВЕННОЕ МЕСТО, где создаются все зависимости.
    Вызывается при старте сервера (main.py) или LSP (lsp_main.py).

    Args:
        project_root: Корень проекта (абсолютный путь)
        embedder: Опциональный предварительно созданный embedder (для hybrid режима)

    Returns:
        Настроенный ServiceCollection со всеми зависимостями
    """
    services = ServiceCollection()

    # ══════════════════════════════════════════════════════
    # Базовые компоненты (без зависимостей от других)

    # ══════════════════════════════════════════════════════
    # Утилитные типы (keys)
    # ══════════════════════════════════════════════════════
    # Sentinel-классы вместо str / type("…", (), {}) —
    # иначе ключи невозможно импортировать обратно (анонимный тип
    # создаётся заново при каждом импорте), а str конфликтует
    # с любым будущим string-сервисом. См. INC-53EC / REFC-04.
    services.add_singleton(ProjectRootKey, project_root)

    code_parser = CodeParser()
    services.add_singleton(CodeParser, code_parser)

    if embedder is None:
        embedder = RemoteEmbedder()
    services.add_singleton(RemoteEmbedder, embedder)

    # ══════════════════════════════════════════════════════
    # Cross-project компоненты (ПОСЛЕ embedder!)
    # ══════════════════════════════════════════════════════
    from src.core.multi_project_searcher import MultiProjectSearcher, ProjectRegistry

    project_registry = ProjectRegistry()
    project_registry.register(project_root)
    services.add_singleton(ProjectRegistry, project_registry)

    multi_project_searcher = MultiProjectSearcher(embedder, project_registry)
    services.add_singleton(MultiProjectSearcher, multi_project_searcher)

    # PropertyGraph — персистентный граф знаний (v3.0)
    # Хранится ВНЕ проекта (Задача 4/5): <data_root>/projects/<hash>/graph.db
    from src.core.artifact_paths import get_graph_db_path

    graph_db = get_graph_db_path(project_root)
    property_graph = PropertyGraph(graph_db)
    services.add_singleton(PropertyGraph, property_graph)

    # ══════════════════════════════════════════════════════
    # Project Indexer Registry (multi-window support).
    # Раньше Indexer был singleton в DI — переключение окон Zed
    # ломало state. Теперь Indexer-ы per-project_path, ленивое
    # создание через ProjectIndexerRegistry.
    # см. INC-6BCB / multi-window.
    # ══════════════════════════════════════════════════════
    # ResourceMonitor: подключаем к registry для adaptive throttling
    # (LRU evict под давлением RAM/CPU).
    # BS-9 (аудит Bot_snow): регистрируем ГЛОБАЛЬНЫЙ singleton, а не новый
    # инстанс — иначе passport (DI.resolve) и health (get_global_registry)
    # читали ДВА разных реестра: «Cached: 1» vs «registry_cached_projects: 0».
    get_global_resource_monitor()  # warm-up singleton (используется adaptive throttling'ом)

    from src.core.indexing.project_indexer_registry import get_global_registry

    registry = get_global_registry()

    services.add_singleton(ProjectIndexerRegistry, registry)

    # ══════════════════════════════════════════════════════
    # Event Broker (Push-уведомления в Zed)
    # ОБЪЯВЛЯЕМ ПЕРВЫМ — иначе CircuitBreaker.on_state_change
    # не сможет захватить его в closure (был NameError на первом
    # срабатывании LM Studio, см. INC-53EC / BUG-01).
    # ══════════════════════════════════════════════════════
    from src.core.notification_broker import NotificationBroker

    notification_broker = NotificationBroker(project_path=project_root)
    services.add_singleton(NotificationBroker, notification_broker)

    # ══════════════════════════════════════════════════════
    # Per-project Indexer factory (multi-window, INC-6BCB-v2).
    # Объявляется ПОСЛЕ notification_broker, чтобы избежать late-binding
    # NameError при будущих рефакторингах. Python closures — late binding,
    # здесь работает потому что фабрика вызывается ПОСЛЕ return services,
    # но это хрупко. Явный захват переменных в аргументы default делает
    # код устойчивым.
    # ══════════════════════════════════════════════════════
    def _create_indexer_for_path(
        p: Path,
        _embedder=embedder,
        _code_parser=code_parser,
        _registry=registry,
        _notification_broker=notification_broker,
    ) -> Indexer:
        """Фабрика для создания per-project Indexer.

        Каждый Indexer получает свой db_path, file_guard, symbol_index,
        bm25_batch — полностью изолировано от других окон.

        Multi-window (INC-6BCB-v2): bm25_batch живёт НА Indexer-е
        (не в DI singleton) — иначе per-project файлы реиндексировались
        бы общим батчем, привязанным к default project_root.
        """
        p_db_path = _generate_unique_db_path(p)
        p_file_guard = FileGuard(p)
        # Per-project PropertyGraph + SymbolIndexAdapter (вне проекта, Задача 4/5)
        p_graph_db = get_graph_db_path(p)
        p_property_graph = PropertyGraph(p_graph_db)
        p_symbol_index = SymbolIndexAdapter(
            p_property_graph,
            mode=SymbolIndexAdapter.MODE_PURE,
            project_root=p,
        )
        p_indexer = Indexer(
            db_path=p_db_path,
            embedder=_embedder,
            file_guard=p_file_guard,
            project_path=p,
            parser=_code_parser,
            symbol_index=p_symbol_index,
            notification_broker=_notification_broker,
            source=_make_local_source(p),
        )
        # Searcher создаём сразу и связываем через set_searcher.
        p_searcher = Searcher(p_indexer, _embedder)
        p_indexer.set_searcher(p_searcher)

        # Per-project BM25 debounce batch. Захватываем p_indexer в closure —
        # bm25_batch будет реиндексировать Searcher именно этого Indexer-а.
        captured_indexer = p_indexer

        def _bm25_reindex_callback(_changed_files: set):
            try:
                if captured_indexer.searcher:
                    captured_indexer.searcher.reindex()
            except Exception as cb_err:
                logger.debug(f"per-project bm25 batch callback: {cb_err}")

        p_indexer.bm25_batch = DebounceBatch(
            callback=_bm25_reindex_callback,
            config=DebounceConfig(
                debounce_ms=500, max_batch_size=100, max_wait_ms=5000
            ),
        )
        return p_indexer

    services.add_singleton(IndexerFactoryKey, _create_indexer_for_path)

    # Фаза 2: фабрика WorkspaceSource по git-URL (composition root владеет
    # конкретикой; тулы получают через DI, гейт слоёв запрещает src.sources в mcp/tools).

    def _create_git_url_source(url: str):
        from src.core.artifact_paths import get_repos_cache_dir
        from src.sources.git_url import GitUrlSource

        return GitUrlSource(url, get_repos_cache_dir())

    services.add_singleton(GitUrlSourceFactoryKey, _create_git_url_source)

    # ══════════════════════════════════════════════════════
    # Rate Limiting компоненты (защита от перегрузки)
    # ══════════════════════════════════════════════════════
    rate_limiter = SlidingWindowRateLimiter()
    services.add_singleton(SlidingWindowRateLimiter, rate_limiter)

    # CircuitBreaker для LM Studio.
    # Callback захватывает уже объявленный notification_broker.
    lm_studio_breaker = CircuitBreaker(
        failure_threshold=5,
        recovery_timeout=30.0,
        name="lm_studio",
        on_state_change=lambda old, new, err: notification_broker.publish_sync(
            "mscodebase/system_health",
            {
                "embedder": "LM Studio (Local)",
                "circuit_breaker": new.upper(),
                "fallback_active": new == "open",
                "error_message": err or "",
            },
        ),
    )
    services.add_singleton(CircuitBreaker, lm_studio_breaker)

    # Подключаем CircuitBreaker к embedder-у (защита от каскадных сбоев LM Studio).
    # Через публичный setter (B-6/Qwen), не monkey-patching приватного атрибута.
    setter = getattr(embedder, "set_circuit_breaker", None)
    if callable(setter):
        setter(lm_studio_breaker)
    elif hasattr(embedder, "_breaker"):
        embedder._breaker = lm_studio_breaker

    # ══════════════════════════════════════════════════════
    # DebounceBatch — пакетная реиндексация BM25.
    # Multi-window (INC-6BCB-v2): больше НЕ регистрируется в DI как
    # singleton. Вместо этого создаётся per-project ВНУТРИ
    # _create_indexer_for_path() и прикрепляется к Indexer-у как
    # indexer.bm25_batch. Это устраняет баг, когда для не-default
    # проектов batch работал с default project_root.
    # ══════════════════════════════════════════════════════

    logger.info(
        f"DI Container initialized for {project_root.name}: "
        f"{len(services.list_registered())} services registered"
    )
    return services


def _make_local_source(project_root: Path):
    """Composition root: единственное место в src/, где известен конкретный источник.

    Гейт слоёв (scripts/check_layer_boundaries.py) разрешает `src.core.di_container`
    импортировать `src.sources.*` именно по этой причине: composition root по
    определению знает реализации, иначе DI-контейнер не смог бы ничего связать.
    """
    from src.sources.local_fs import LocalFsSource

    return LocalFsSource(project_root)
