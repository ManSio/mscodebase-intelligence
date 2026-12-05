"""
Task Queue — фоновая очередь задач для MCP.

Решает проблему долгих синхронных вызовов:
- Анализ коммитов (Bug Correlation)
- Построение графа знаний (Relation Extraction)
- Тяжёлые вычисления

Принцип:
1. MCP tool ставит задачу в очередь
2. Сразу возвращает {task_id, status: "queued"}
3. Фоновый воркер выполняет задачу
4. Результат сохраняется в _task_results
5. Клиент опрашивает get_task_result(task_id)
"""

import asyncio
import logging
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from pathlib import Path
from typing import Any, Callable, Dict, Optional

__all__ = [
    "TaskStatus",
    "Task",
    "TaskQueue",
    "get_task_queue",
    "enable_idle_scheduler",
    "disable_idle_scheduler",
    "idle_tick",
]
logger = logging.getLogger("task_queue")


class TaskStatus(str, Enum):
    QUEUED = "queued"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"


@dataclass
class Task:
    """Фоновая задача."""

    id: str
    name: str
    func: Callable
    args: tuple = ()
    kwargs: dict = field(default_factory=dict)
    status: TaskStatus = TaskStatus.QUEUED
    created_at: str = field(default_factory=lambda: datetime.now().isoformat())
    started_at: Optional[str] = None
    completed_at: Optional[str] = None
    result: Any = None
    error: Optional[str] = None
    progress: float = 0.0  # 0.0 - 1.0
    # Terminal timer: a task that never returns must still produce a state the
    # agent can poll. The thread itself cannot be killed; the task is marked
    # failed and the worker slot is released.
    timeout_sec: Optional[float] = None


class TaskQueue:
    """Универсальная очередь фоновых задач.

    Memory-safe:
    - results очищаются через TTL после завершения
    - dedup имён задач: повторный submit с тем же name игнорируется,
      если задача с таким именем уже в очереди/выполняется
    - результаты хранятся не дольше _result_ttl_sec
    """

    # Per-task wall-clock budgets. scan_changes used to sit "queued 0%" for
    # 305 s behind an idle docs job and never reached a terminal state.
    _DEFAULT_TIMEOUTS: Dict[str, float] = {
        "scan_changes": 120.0,
        "update_docs": 90.0,
        "check_index_health": 30.0,
        "improve_summaries": 60.0,
    }
    # Every task gets a terminal state, even a name we did not anticipate
    # (submit_background_task / generate_chunk_summaries had no budget).
    _DEFAULT_TIMEOUT_SEC: float = 300.0

    def __init__(self, max_workers: int = 2, result_ttl_sec: int = 600):
        self._queue: asyncio.Queue = None
        self._results: Dict[str, Task] = {}
        self._max_workers = max(1, int(max_workers))
        self._executor = ThreadPoolExecutor(max_workers=self._max_workers)
        self._worker_tasks: list[asyncio.Task] = []
        self._worker_task: Optional[asyncio.Task] = None
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        # ─── Memory leak защита ───
        self._result_ttl_sec = result_ttl_sec  # 10 минут
        self._cleanup_task: Optional[asyncio.Task] = None
        self._pending_names: set = set()  # для dedup по имени
        # Защита check-then-add в submit_sync от гонки нескольких потоков
        self._submit_lock = threading.Lock()
        # Autostart can race two submitters; workers must be created once.
        self._start_lock = threading.Lock()

    def ensure_started(self) -> bool:
        """Start workers if an event loop is available (idempotent, sync).

        create_mcp_server() runs *before* asyncio.run(), so the old
        ``loop.create_task(start())`` silently did nothing and no worker ever
        existed — scan_changes sat at "queued 0%" forever. Any submit now
        guarantees a running worker set.
        """
        with self._start_lock:
            if self._worker_tasks:
                return True
            try:
                loop = asyncio.get_running_loop()
            except RuntimeError:
                return False
            self._loop = loop
            if self._queue is None:
                self._queue = asyncio.Queue()
            self._worker_tasks = [
                loop.create_task(self._worker_loop())
                for _ in range(self._max_workers)
            ]
            self._worker_task = self._worker_tasks[0]
            if self._cleanup_task is None:
                self._cleanup_task = loop.create_task(self._cleanup_loop())
            logger.info("TaskQueue autostarted (%d workers)", self._max_workers)
            return True

    async def start(self):
        """Запускает воркеры + cleanup cycle (idempotent).

        max_workers воркеров, а не один: одна тяжёлая задача (idle docs scan)
        больше не блокирует scan_changes/reindex-соседей в очереди.
        """
        with self._start_lock:
            if self._worker_tasks:
                return
            self._queue = self._queue or asyncio.Queue()
            self._loop = asyncio.get_event_loop()
            self._worker_tasks = [
                asyncio.create_task(self._worker_loop())
                for _ in range(self._max_workers)
            ]
            self._worker_task = self._worker_tasks[0]
            if self._cleanup_task is None:
                self._cleanup_task = asyncio.create_task(self._cleanup_loop())
            logger.info("TaskQueue запущена (%d workers)", self._max_workers)

    async def _cleanup_loop(self):
        """Фоновый цикл очистки старых результатов."""
        while True:
            try:
                await asyncio.sleep(60)  # раз в минуту
                self.cleanup_old_results(self._result_ttl_sec // 60)
            except asyncio.CancelledError:
                break
            except Exception as _e:
                logger.warning("exception", exc_info=True)
                pass
    async def stop(self):
        """Останавливает воркеры + cleanup."""
        for worker in self._worker_tasks or ([self._worker_task] if self._worker_task else []):
            worker.cancel()
            try:
                await worker
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass
        self._worker_tasks = []
        if self._cleanup_task:
            self._cleanup_task.cancel()
            try:
                await self._cleanup_task
            except asyncio.CancelledError:
                pass
        self._results.clear()
        self._pending_names.clear()
        self._executor.shutdown(wait=False)
        logger.info("TaskQueue остановлена")

    def has_pending(self, name: str) -> bool:
        """Проверяет, есть ли задача с таким именем в очереди/выполнении."""
        return name in self._pending_names

    def pending_id(self, name: str) -> Optional[str]:
        """id уже стоящей в очереди/выполняемой задачи с этим именем."""
        for task_id, task in self._results.items():
            if task.name == name and task.status in (
                TaskStatus.QUEUED,
                TaskStatus.RUNNING,
            ):
                return task_id
        return None

    def submit_sync(
        self,
        name: str,
        func: Callable,
        *args,
        timeout_sec: Optional[float] = None,
        **kwargs,
    ) -> Optional[str]:
        """Синхронно ставит задачу в очередь (для вызова из sync кода).

        Memory-safe: если задача с таким name уже в очереди/выполнении —
        не дублирует, возвращает None.

        Args:
            name: Человекочитаемое имя задачи (используется для dedup)
            func: Функция для выполнения
            *args, **kwargs: Аргументы функции

        Returns:
            task_id для отслеживания или None если задача уже есть
        """
        # Без этого очереди некому разбирать: start() из create_mcp_server()
        # вызывался до появления event loop и молча не срабатывал.
        if not self.ensure_started() and self._loop is None:
            # Нет НИ работающего, ни известного loop: run_coroutine_threadsafe
            # ушёл бы в мёртвый loop, и задача навсегда осталась бы "queued"
            # (red-team I4-R1A). Если _loop уже известен (submit из потока
            # работающего сервера), путь остаётся прежним — там вызов легален.
            logger.warning("Задача не поставлена (нет event loop): %s", name)
            return None

        # ─── Dedup: не сабмитим если уже есть такая задача (check+add атомарно) ───
        with self._submit_lock:
            if name in self._pending_names:
                # Contract kept: None means "not enqueued". Callers that need
                # the running id can ask pending_id(name) explicitly.
                logger.debug(
                    "Задача уже в очереди: %s [%s]", name, self.pending_id(name)
                )
                return None

            task_id = str(uuid.uuid4())[:8]
            task = Task(
                id=task_id,
                name=name,
                func=func,
                args=args,
                kwargs=kwargs,
                timeout_sec=(
                    self._DEFAULT_TIMEOUTS.get(name, self._DEFAULT_TIMEOUT_SEC)
                    if timeout_sec is None
                    else float(timeout_sec)
                ),
            )
            self._results[task_id] = task
            self._pending_names.add(name)

        # Пытаемся положить в очередь (создаём если нет)
        try:
            if self._queue is None:
                self._queue = asyncio.Queue()
            # Используем run_coroutine_threadsafe для потокобезопасности
            loop = self._loop or asyncio.get_event_loop()
            asyncio.run_coroutine_threadsafe(self._queue.put(task), loop)
        except RuntimeError:
            # Нет event loop — отменяем регистрацию задачи, иначе она «повиснет»
            # в _results/_pending_names навсегда и повторный submit с тем же именем
            # будет возвращать None вечно.
            with self._submit_lock:
                self._pending_names.discard(name)
                self._results.pop(task_id, None)
            logger.warning(f"Задача не поставлена в очередь (нет event loop): {name}")
            return None

        logger.info(f"Задача поставлена в очередь: {name} [{task_id}]")
        return task_id

    async def submit(
        self,
        name: str,
        func: Callable,
        *args,
        timeout_sec: Optional[float] = None,
        **kwargs,
    ) -> Optional[str]:
        """Асинхронно ставит задачу в очередь.

        Memory-safe: если задача с таким name уже в очереди/выполнении —
        не дублирует, возвращает None.

        Args:
            name: Человекочитаемое имя задачи (используется для dedup)
            func: Функция для выполнения
            *args, **kwargs: Аргументы функции

        Returns:
            task_id для отслеживания или None если задача уже есть
        """
        self.ensure_started()

        # ─── Dedup: не сабмитим если уже есть такая задача ───
        if name in self._pending_names:
            logger.debug(f"Задача уже в очереди: {name}")
            return None

        task_id = str(uuid.uuid4())[:8]
        task = Task(
            id=task_id,
            name=name,
            func=func,
            args=args,
            kwargs=kwargs,
            timeout_sec=(
                self._DEFAULT_TIMEOUTS.get(name, self._DEFAULT_TIMEOUT_SEC)
                if timeout_sec is None
                else float(timeout_sec)
            ),
        )
        self._results[task_id] = task
        self._pending_names.add(name)
        await self._queue.put(task)
        logger.info(f"Задача поставлена в очередь: {name} [{task_id}]")
        return task_id

    def get_status(self, task_id: str) -> Optional[Dict]:
        """Возвращает статус задачи."""
        task = self._results.get(task_id)
        if not task:
            return None

        return {
            "id": task.id,
            "name": task.name,
            "status": task.status.value,
            "progress": task.progress,
            "created_at": task.created_at,
            "started_at": task.started_at,
            "completed_at": task.completed_at,
            "result": task.result if task.status == TaskStatus.COMPLETED else None,
            "error": task.error,
        }

    def get_result(self, task_id: str) -> Optional[Any]:
        """Возвращает результат выполненной задачи."""
        task = self._results.get(task_id)
        if not task or task.status != TaskStatus.COMPLETED:
            return None
        return task.result

    async def _worker_loop(self):
        """Основной цикл воркера."""
        while True:
            try:
                task = await self._queue.get()
                await self._execute_task(task)
            except asyncio.CancelledError:
                break
            except Exception:
                logger.error("Ошибка воркера", exc_info=True)

    async def _execute_task(self, task: Task):
        """Выполняет задачу в пуле потоков."""
        task.status = TaskStatus.RUNNING
        task.started_at = datetime.now().isoformat()
        task.progress = 0.1

        try:
            # Снимаем func/args/kwargs ОДНОВРЕМЕННО: `finally` обнуляет их при
            # таймауте, а поток executora может только стартовать (red-team
            # I4-R5A). Поток получает снимок по значению, а не живой объект.
            func = task.func
            args = tuple(task.args)
            kwargs = dict(task.kwargs)
            if func is None:
                task.status = TaskStatus.FAILED
                task.error = "Task has no callable"
                return
            # Запускаем синхронную функцию в пуле потоков
            loop = asyncio.get_event_loop()
            future = loop.run_in_executor(
                self._executor,
                self._run_sync_task,
                task,
                func,
                args,
                kwargs,
            )
            if task.timeout_sec:
                result = await asyncio.wait_for(future, timeout=float(task.timeout_sec))
            else:
                result = await future
            task.result = result
            task.status = TaskStatus.COMPLETED
            task.progress = 1.0
            logger.info(f"Задача завершена: {task.name} [{task.id}]")

        except (asyncio.TimeoutError, TimeoutError):
            task.status = TaskStatus.FAILED
            task.error = (
                f"Task '{task.name}' timed out after "
                f"{float(task.timeout_sec or 0):.0f}s. The worker was released; "
                "the underlying thread may still be finishing."
            )
            logger.warning("%s [%s]", task.error, task.id)

        except Exception as e:
            task.status = TaskStatus.FAILED
            task.error = str(e)
            logger.error(
                "Задача упала: %s [%s]: %s", task.name, task.id, e, exc_info=True
            )

        finally:
            task.completed_at = datetime.now().isoformat()
            # Чистим имя из dedup-сета (флаг для GC всего результата)
            self._pending_names.discard(task.name)
            # Освобождаем ссылки на func/args/kwargs — они больше не нужны
            # после первого опроса. Результат всё ещё доступен через get_status.
            if task.status in (TaskStatus.COMPLETED, TaskStatus.FAILED):
                task.func = None  # type: ignore[assignment]
                task.args = ()
                task.kwargs = {}

    def _run_sync_task(self, task: Task, func: Callable, args: tuple, kwargs: dict):
        """Выполняет задачу на снимке аргументов, снятом до таймаута."""
        if func is None:
            return None
        try:
            varnames = func.__code__.co_varnames
        except AttributeError:
            varnames = ()
        if "progress_callback" in varnames:
            kwargs["progress_callback"] = lambda p: setattr(task, "progress", p)
        return func(*args, **kwargs)

    def cleanup_old_results(self, max_age_minutes: int = 30):
        """Очищает старые результаты."""
        now = datetime.now()
        to_remove = []
        for task_id, task in self._results.items():
            if task.completed_at:
                try:
                    completed = datetime.fromisoformat(task.completed_at)
                    age = (now - completed).total_seconds() / 60
                    if age > max_age_minutes:
                        to_remove.append(task_id)
                except (ValueError, TypeError):
                    pass

        for task_id in to_remove:
            task = self._results.pop(task_id, None)
            if task:
                self._pending_names.discard(task.name)


# Глобальный инстанс
_task_queue = TaskQueue(max_workers=2)


def get_task_queue() -> TaskQueue:
    """Возвращает глобальный TaskQueue."""
    return _task_queue


# ══════════════════════════════════════════════════════════
# IdleScheduler — фоновые задачи в простое
# ══════════════════════════════════════════════════════════

_IDLE_SCHEDULER_ENABLED: bool = False
_LAST_IDLE_TASK_AT: float = 0.0
_IDLE_COOLDOWN_SEC: int = 120  # не чаще раза в 2 минуты


def enable_idle_scheduler():
    """Включает IdleScheduler (вызывается из server.py после инициализации)."""
    global _IDLE_SCHEDULER_ENABLED
    _IDLE_SCHEDULER_ENABLED = True


def disable_idle_scheduler():
    """Выключает IdleScheduler."""
    global _IDLE_SCHEDULER_ENABLED
    _IDLE_SCHEDULER_ENABLED = False


def _cpu_available() -> bool:
    """Проверяет, можно ли запустить фоновую задачу по ресурсам."""
    try:
        from src.core.indexing.resource_monitor import get_global_resource_monitor

        mon = get_global_resource_monitor()
        return not mon.is_under_pressure() if mon else True
    except Exception:
        return True


_IDLE_VOR_CALLBACK = None  # type: ignore[assignment]


def set_idle_vor_callback(fn=None):
    """Регистрирует фоновый VOR-проход памяти (инжектируется из серверного слоя).

    task_queue не импортирует слой интеллекта (избегаем cycle import) — только
    держит хук-вызов. _check_index_health вызывает его в простое, чтобы память
    перепроверялась без агентского вызова intel_get_project_memory.
    """
    global _IDLE_VOR_CALLBACK
    _IDLE_VOR_CALLBACK = fn


def _improve_summaries_batch(batch_size: int = 2):
    """Улучшает summaries для чанков без них (Preemptible)."""
    logger.debug("[Idle] improve_summaries batch=%s", batch_size)


def _check_index_health():
    """Проверка целостности индекса + фоновый VOR памяти (preemptible)."""
    logger.debug("[Idle] check_index_health")
    if _IDLE_VOR_CALLBACK is not None:
        try:
            _IDLE_VOR_CALLBACK()
        except Exception as e:
            logger.debug("[Idle] VOR callback failed: %s", e)


def _update_docs_if_stale():
    """Проверяет и обновляет документацию активного проекта (preemptible).

    Раньше обновлялся ``"."`` — это мог быть каталог установки или чужой
    проект, и тяжёлый rglob забивал единственный worker очереди (scan_changes
    стоял queued 305 с). Теперь: только активный проект и только при явном
    opt-in (MSCODEBASE_AUTODOC=1 / маркер), иначе — no-op.
    """
    try:
        from src.core.auto_doc_updater import AutoDocUpdater, autodoc_allowed
        from src.core.project_resolution import resolve_project_root

        root = Path(resolve_project_root())
        if not autodoc_allowed(root):
            logger.debug("[Idle] docs skipped: %s is not an opted-in workspace", root)
            return

        updater = AutoDocUpdater()
        status = updater.check_staleness(str(root))
        if "⚠️" in status:
            logger.info("[Idle] docs stale, updating %s...", root)
            result = updater.update_all(str(root))
            logger.info("[Idle] docs updated:\n%s", result)
        else:
            logger.debug("[Idle] docs fresh")
    except Exception as e:
        logger.debug("[Idle] _update_docs_if_stale skipped: %s", e)


def idle_tick():
    """Вызывается из record_tool_call() после каждого инструмента.

    Планирует фоновые задачи в зависимости от времени простоя.
    """
    global _LAST_IDLE_TASK_AT

    if not _IDLE_SCHEDULER_ENABLED:
        return

    # Не чаще раза в 2 минуты
    if time.time() - _LAST_IDLE_TASK_AT < _IDLE_COOLDOWN_SEC:
        return

    # Проверяем ресурсы
    if not _cpu_available():
        return

    queue = get_task_queue()
    now = time.time()

    # Берём idle_ms из _LAST_CALL_AT в error_handler
    try:
        from src.core.error_handler import _LAST_CALL_AT

        idle_sec = now - _LAST_CALL_AT
    except Exception:
        idle_sec = 0

    # Уровень 1: >5s простоя — быстрые задачи
    if idle_sec > 5:
        queue.submit_sync("check_index_health", _check_index_health)
        queue.submit_sync("update_docs", _update_docs_if_stale)
        _LAST_IDLE_TASK_AT = now

    # Уровень 2: >30s простоя — улучшение summaries (маленькими батчами)
    if idle_sec > 30:
        queue.submit_sync("improve_summaries", _improve_summaries_batch, 2)

    logger.info(
        f"[Idle] Scheduled background tasks (idle={idle_sec:.0f}s, "
        f"cpu={'ok' if _cpu_available() else 'busy'})"
    )
