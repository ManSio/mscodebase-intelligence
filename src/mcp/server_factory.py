"""
server_factory.py — Жизненный цикл MCP-сервера.

Lazy-импорты из server.py для избежания циклических зависимостей.
"""
from __future__ import annotations

import asyncio
import atexit
import json
import logging
import os
import sys
import threading
import time
from pathlib import Path
from typing import Optional

logger = logging.getLogger("mscodebase_server")


# ══════════════════════════════════════════════════════════
# Heartbeat — Anti-Orphan защита
# ══════════════════════════════════════════════════════════


class HeartbeatService:
    """Heartbeat-сервис для Anti-Orphan защиты."""

    def __init__(self, interval=30.0, timeout=90.0, check_interval=15.0):
        self.interval = interval
        self.timeout = timeout
        self.check_interval = check_interval
        self._parent_pid: Optional[int] = None
        self._last_heartbeat_time: float = 0.0
        self._task: Optional[asyncio.Task] = None
        self._lock = threading.Lock()
        self._running = False

    def init(self) -> None:
        with self._lock:
            self._parent_pid = os.getppid()
            self._last_heartbeat_time = time.time()
        logger.info(f"💓 Heartbeat инициализирован. Parent PID: {self._parent_pid}")

    def beat(self) -> None:
        with self._lock:
            self._last_heartbeat_time = time.time()

    def is_parent_alive(self) -> bool:
        with self._lock:
            pid = self._parent_pid
        if pid is None:
            return True
        try:
            if sys.platform == "win32":
                import ctypes
                # Сбрасываем last error перед вызовом OpenProcess
                # (OpenProcess при успехе не сбрасывает GetLastError)
                ctypes.windll.kernel32.SetLastError(0)
                handle = ctypes.windll.kernel32.OpenProcess(0x0400, False, pid)
                if handle:
                    ctypes.windll.kernel32.CloseHandle(handle)
                    return True
                # Проверяем ошибку ТОЛЬКО при handle == 0
                err = ctypes.windll.kernel32.GetLastError()
                return err != 87  # ERROR_INVALID_PARAMETER
            os.kill(pid, 0)
            return True
        except (ProcessLookupError, PermissionError, OSError):
            return False
        except Exception:
            # fail-open: не убиваем процесс из-за ошибки проверки
            return True

    async def _monitor(self) -> None:
        logger.info(f"💓 Heartbeat monitor (check={self.check_interval}s, timeout={self.timeout}s)")
        try:
            while self._running:
                await asyncio.sleep(self.check_interval)
                with self._lock:
                    elapsed = time.time() - self._last_heartbeat_time
                if elapsed > self.timeout:
                    logger.warning(f"💔 Heartbeat таймаут: {elapsed:.0f}s")
                    self._shutdown(f"Heartbeat timeout: {elapsed:.0f}s")
                    return
                if not self.is_parent_alive():
                    logger.warning(f"💔 Parent PID {self._parent_pid} dead")
                    self._shutdown("Parent process died")
                    return
        except asyncio.CancelledError:
            logger.info("💓 Heartbeat monitor остановлен")
        except Exception as e:
            logger.error(f"Heartbeat error: {e}")
        finally:
            with self._lock:
                self._running = False

    def _shutdown(self, reason: str) -> None:
        """Graceful shutdown — atexit и finally сработают корректно."""
        logger.warning(f"🛑 Graceful shutdown: {reason}")
        try:
            sys.stdout.flush()
            sys.stderr.flush()
        except Exception:
            pass
        try:
            _shutdown_services()
        except Exception as _e:
            logger.warning("exception", exc_info=True)
        sys.exit(0)

    def start_monitor(self) -> None:
        with self._lock:
            if self._running:
                return
            self._running = True
        try:
            loop = asyncio.get_event_loop()
            if loop.is_running():
                self._task = asyncio.ensure_future(self._monitor())
                self._task.add_done_callback(lambda _: None)
        except RuntimeError:
            pass


_heartbeat_service = HeartbeatService()


def init_heartbeat():
    _heartbeat_service.init()


def update_heartbeat():
    _heartbeat_service.beat()


def start_heartbeat_monitor(mcp):
    try:
        server = mcp._mcp_server
        if hasattr(server, "request_handlers") and isinstance(server.request_handlers, dict):
            async def _on_heartbeat(params):
                update_heartbeat()
                return {}
            server.request_handlers["mscodebase/heartbeat"] = _on_heartbeat
        _heartbeat_service.start_monitor()
    except Exception as e:
        logger.debug("Heartbeat handler not registered: %s", e)


# ══════════════════════════════════════════════════════════
# Создание MCP-сервера (lazy-импорты server.py)
# ══════════════════════════════════════════════════════════


def _project_version() -> str:
    """Версия проекта для `serverInfo.version` (а не версия SDK).

    mcp 1.x подставлял в `serverInfo.version` свою версию (видели `1.30.0`),
    mcp 2.x без явного `version=` отдаёт пустую строку. Читаем pyproject
    (источник истины для `bump_version.py`), fallback — установленные метаданные.
    """
    try:
        import re as _re
        from pathlib import Path as _Path

        pyproject = _Path(__file__).resolve().parents[2] / "pyproject.toml"
        text = pyproject.read_text(encoding="utf-8")
        found = _re.search(r'^version\s*=\s*"([^"]+)"', text, _re.M)
        if found:
            return found.group(1)
    except Exception:  # noqa: BLE001 - версия не должна ронять старт
        pass
    try:
        from importlib.metadata import version as _dist_version

        return _dist_version("mscodebase-intelligence")
    except Exception:  # noqa: BLE001
        return "0.0.0"


def create_mcp_server():
    """Создаёт и настраивает MCP-сервер с DI-контейнером."""
    try:  # mcp >= 2
        from mcp.server.mcpserver import MCPServer as _Server
    except ModuleNotFoundError as exc:  # mcp 1.x (до миграции)
        # Только «нет модуля mcp.server.mcpserver»: ImportError внутри пакета
        # (например, отсутствующий httpx2) не должен маскироваться под 1.x.
        if exc.name not in {"mcp.server.mcpserver", "mcp.server"}:
            raise
        from mcp.server.fastmcp import FastMCP as _Server

    try:
        # 2.x: version = версия проекта в serverInfo (не версия SDK).
        mcp = _Server("MSCodebase Intelligence Server", version=_project_version())
    except TypeError:
        # 1.x: version в конструкторе нет.
        mcp = _Server("MSCodebase Intelligence Server")
    # isError: на 2.x ставит middleware через install_is_error_flag (ниже),
    # на 1.x — перехват низкоуровневого хендлера.

    # Lazy импорты: хелперы старта — из context (ARCLUX 2026-08-17,
    # разрыв цикла server↔factory); _ext_root/resolve_project_root — из core (ARCH-03).
    from src.core.project_resolution import (
        ext_root as _ext_root,
    )
    from src.core.project_resolution import (
        resolve_project_root,
    )
    from src.mcp.context import _check_source_extension_sync, _log_run_passport
    from src.mcp.server_tools import register_all_tools, register_system_prompt

    _log_run_passport()

    warning = _check_source_extension_sync()
    if warning:
        logger.warning(warning)

    try:
        import py_compile
        lsp_path = Path(__file__).resolve().parent.parent / "lsp_main.py"
        if lsp_path.exists():
            py_compile.compile(str(lsp_path), doraise=True)
    except py_compile.PyCompileError as err:
        logger.critical(f"❌ LSP HAS COMPILE ERROR: {err}")
    except Exception as _e:
        logger.warning("exception", exc_info=True)
        pass
    project_root = resolve_project_root()
    # Sanitization guard: if path has \n (Zed multi-root bug), pick last valid dir.
    _pr_str = str(project_root)
    if "\n" in _pr_str:
        _parts = _pr_str.split("\n")
        logger.warning(f"project_root contains newline ({len(_parts)} parts)")
        _found = None
        for _p in reversed(_parts):
            _p = _p.strip()
            if _p and Path(_p).is_dir():
                _found = Path(_p).resolve()
                break
        project_root = _found or Path(_pr_str.split("\n")[0].strip()).resolve()
        logger.warning(f"  -> sanitized: {project_root}")
    # FIX: обновляем модульный атрибут напрямую (from...import создаёт локальную копию)
    import src.mcp.context as _ctx
    _ctx._default_project_root = project_root
    _ctx._services_cache = None  # будет заполнен ниже

    from src.core.di_container import create_service_collection
    services = create_service_collection(project_root)
    _ctx._services_cache = services

    locale = os.environ.get("MSCODEBASE_LOCALE", "")
    if not locale:
        try:
            env_file = _ext_root / ".env"
            if env_file.exists():
                for line in env_file.read_text(encoding='utf-8').splitlines():
                    if line.startswith("MSCODEBASE_LOCALE="):
                        locale = line.split("=", 1)[1].strip()
                        break
        except Exception as _e:
            logger.warning("exception", exc_info=True)
            pass
    from src.utils.i18n import set_locale
    set_locale(locale or "en")

    from src.core.log_manager import setup_project_logging
    try:
        setup_project_logging(_ext_root, project_label="mcp_global")
    except Exception as e:
        logger.debug(f"setup_project_logging fallback: {e}")

    from src.core.task_queue import enable_idle_scheduler, get_task_queue
    enable_idle_scheduler()
    try:
        try:
            loop = asyncio.get_running_loop()
            loop.create_task(get_task_queue().start())
        except RuntimeError:
            # Нет event loop — create_mcp_server вызван синхронно ДО asyncio.run().
            # task_queue запустится автоматически при старте event loop через
            # asyncio.run(mcp.run_stdio_async()).
            pass
    except Exception as _e:
        logger.warning("exception", exc_info=True)
        pass
    from src.core.error_handler import set_metrics_path
    set_metrics_path(_ext_root / "telemetry" / "tool_metrics.json")

    init_heartbeat()
    register_all_tools(mcp, services)
    # Protocol-level flag: the JSON error envelope (src/core/error_envelope.py)
    # must surface as isError=true, not as a successful text result.
    from src.mcp.error_results import install_is_error_flag

    install_is_error_flag(mcp)
    register_system_prompt(mcp)
    _register_notification_broker(mcp, services)
    _register_extension_handlers(mcp, services)
    start_heartbeat_monitor(mcp)
    _wire_plugins(mcp)  # opt-in (MSCODEBASE_PLUGINS_DIR); fail-safe, no-op без env
    # Auto-index НЕ вызываем здесь — event loop ещё не запущен.
    # Вызов будет в run_server() после asyncio.run().

    return mcp


def _wire_plugins(mcp):
    """Opt-in подключение plugin-тулов (Фаза 4).

    No-op без MSCODEBASE_PLUGINS_DIR; любой сбой плагина (в т.ч. import) НЕ
    роняет сервер — warning и продолжаем с core-тулами.
    """
    try:
        from src.plugins.server import wire_plugins

        wire_plugins(mcp)
    except Exception as e:  # noqa: BLE001 — плагины никогда не должны валить сервер
        logger.warning(f"plugins wiring skipped: {type(e).__name__}: {e}")


# ══════════════════════════════════════════════════════════
# NotificationBroker, Extension handlers, Auto-index
# ══════════════════════════════════════════════════════════


def _register_notification_broker(mcp, services):
    try:
        from src.core.error_handler import set_notification_broker
        from src.core.notification_broker import NotificationBroker
        broker = services.resolve(NotificationBroker)
        # Брокер ставим в любом случае: error_boundary через него публикует
        # диагностику, а не молча пишет в никуда.
        set_notification_broker(broker)
    except Exception as e:
        logger.warning(f"NotificationBroker: {e}")
        return

    server = getattr(mcp, "_mcp_server", None)
    if server is None:
        # MCP SDK 2.x: `_mcp_server` нет, а публичного API для server-initiated
        # кастомных уведомлений (`mscodebase/*`) тоже нет — `send_notification`
        # принимает только типизированные нотификации протокола. Поэтому сессию
        # к брокеру привязать нечем: publish честно логирует drop.
        # progress.json (файл-контракт для агента) пишется независимо от сессии.
        # Решение и план возврата канала — ADR-0008, «Деградации на 2.x».
        logger.warning(
            "NotificationBroker: push-канал отключён на MCP SDK 2.x "
            "(нет публичного API для кастомных серверных уведомлений); "
            "progress.json продолжает работать. См. ADR-0008."
        )
        return

    try:
        from mcp.types import InitializedNotification

        async def _on_init(notification: InitializedNotification):
            try:
                if server.request_context is not None and hasattr(server.request_context, 'session'):
                    broker.attach_session(server.request_context.session)
                else:
                    logger.debug("Broker: request_context или session не доступны (еще не инициализированы)")
            except LookupError:
                logger.warning("Broker: request_context не доступен")
            except Exception as e:
                logger.error(f"Broker: {e}")

        server.notification_handlers[InitializedNotification] = _on_init
        logger.debug("NotificationBroker: initialized handler registered")
    except Exception as e:
        logger.warning(f"NotificationBroker: {e}")


def _register_extension_handlers(mcp, services):
    server = getattr(mcp, "_mcp_server", None)
    if server is None:
        # 2.x: `request_handlers` удалён — кастомные JSON-RPC методы не
        # регистрируются (решение и обоснование — ADR-0008, решение 1).
        logger.debug("Extension handlers: не регистрируются на MCP SDK 2.x (ADR-0008)")
        return

    try:
        from src.mcp.tools.base import resolve_indexer_for_request
        if not (hasattr(server, "request_handlers") and isinstance(server.request_handlers, dict)):
            return

        async def _get_dashboard(params) -> str:
            try:
                root = (params or {}).get("project_root", "") if isinstance(params, dict) else ""
                idx = resolve_indexer_for_request(services, explicit_project_root=root or None)
                s = idx.get_status()
                return f"# Index Status\nChunks: {s.get('total_chunks', 0)}\nFiles: {s.get('unique_files', 0)}"
            except Exception as e:
                return f"# Error\n{str(e)}"

        async def _force_reindex(params) -> str:
            try:
                root = (params or {}).get("project_root", "") if isinstance(params, dict) else ""
                idx = resolve_indexer_for_request(services, explicit_project_root=root or None)
                count = await asyncio.to_thread(idx.index_project, idx.project_path)
                return json.dumps({"status": "ok", "files": count})
            except Exception as e:
                # WIN-8: json.dumps вместо f-string — str(e) может содержать
                # кавычки/переводы строк, ломающие JSON.
                return json.dumps({"status": "error", "message": str(e)}, ensure_ascii=False)

        async def _clear_memory(params) -> str:
            try:
                root = (params or {}).get("project_root", "") if isinstance(params, dict) else ""
                idx = resolve_indexer_for_request(services, explicit_project_root=root or None)
                if hasattr(idx, "_symbol_index") and idx._symbol_index:
                    idx._symbol_index._definitions.clear()
                return json.dumps({"status": "ok"})
            except Exception as e:
                return json.dumps({"status": "error", "message": str(e)}, ensure_ascii=False)

        server.request_handlers["mscodebase/get_dashboard"] = _get_dashboard
        server.request_handlers["mscodebase/force_reindex"] = _force_reindex
        server.request_handlers["mscodebase/clear_memory"] = _clear_memory
        logger.info("🌉 Extension handlers registered (3 methods)")
    except Exception as e:
        logger.warning(f"Extension handlers: {e}")






# ══════════════════════════════════════════════════════════
# run_server — точка входа stdio
# ══════════════════════════════════════════════════════════


def _start_zed_parent_watchdog() -> None:
    """Windows-only: завершает MCP, если запустивший его Zed умер.

    Решает «чёрные окна остаются после закрытия Zed»: Zed спавнит context
    server через `powershell -C "...python.exe -u -m src.main"`, и при выходе
    Zed цепочка powershell → venvlauncher → python НЕ получает EOF — powershell
    ждёт python, python ждёт закрытый канал → процессы остаются сиротами
    навсегда (окно консоли тоже). Watchdog: ближайший предок Zed.exe умер
    → os._exit(0). Дети llama-server умирают сами: _popen_with_job вешает их
    в JobObject с KILL_ON_JOB_CLOSE (0x2000), ONNX — через свой idle-killer.
    Для ручного запуска (start_server.bat) в цепочке нет Zed.exe — watchdog
    не запускается, поведение не меняется (консоль гасится CTRL_CLOSE_EVENT).
    """
    if sys.platform != "win32":
        return
    try:
        from src.core.indexing.database_lock import WindowsProcessInspector

        insp = WindowsProcessInspector()
        chain = insp.parent_chain(os.getpid(), max_levels=8) or []
        zed_pids = [
            pid for pid, name, _alive in chain
            if name and name.lower() == "zed.exe"
        ]
        if not zed_pids:
            logger.debug("[parent-watchdog] не Zed-цепочка — не запускаю")
            return
        zed_pid = zed_pids[0]  # ближайший Zed, породивший нас

        def _watch() -> None:
            while True:
                time.sleep(5.0)
                if not insp.is_alive(zed_pid):
                    logger.warning(
                        f"[parent-watchdog] Zed (PID {zed_pid}) закрылся — завершаю MCP"
                    )
                    os._exit(0)

        threading.Thread(
            target=_watch, daemon=True, name="zed-parent-watchdog"
        ).start()
        logger.info(f"[parent-watchdog] активен: слежу за Zed PID={zed_pid}")
    except Exception as e:  # noqa: BLE001 — диагностика, не критично
        logger.debug(f"[parent-watchdog] не запущен: {e}")


def run_server(original_stdout=None):
    """Запускает MCP-сервер через stdio."""
    mcp = create_mcp_server()
    if not mcp:
        return

    try:
        atexit.register(lambda: _shutdown_services())

        # ─── Anti-orphan: MCP умирает вместе с Zed (Windows) ───
        _start_zed_parent_watchdog()

        # ─── Contradiction Ledger (auto-verify AGENT_DIARY on startup) ───
        _start_contradiction_ledger_background()

        if original_stdout:
            sys.stdout = original_stdout

        # Запускаем MCP внутри async-функции, где event loop уже работает
        async def _run_with_auto_index():
            # TaskQueue: create_mcp_server() выполняется ДО asyncio.run(), где
            # get_running_loop() бросает RuntimeError — старт очереди молча
            # терялся, и scan_changes навсегда оставался queued. Здесь loop уже
            # работает, поэтому старт гарантирован (start() идемпотентен).
            from src.core.task_queue import get_task_queue
            from src.mcp.context import _services_cache

            await get_task_queue().start()

            # Auto-index — event loop УЖЕ запущен -> create_task сработает
            if _services_cache is not None:
                asyncio.create_task(_delayed_auto_index(_services_cache))
            # WS8 (boot fix): llama.cpp стартует в ФОНЕ, ПОСЛЕ старта stdio.
            # Раньше _start_llama_sync() выполнялся синхронно ДО run_stdio_async
            # и блокировал handshake ожиданием здоровья llama (холодный старт
            # 30-40s+ на spawn + health-poll) — Zed убивал сервер по
            # "Context server request timeout". Транспорт отвечает сразу,
            # провайдеры поднимаются лениво (graceful fallback на ONNX).
            asyncio.create_task(asyncio.to_thread(_start_llama_sync))
            await mcp.run_stdio_async()

        asyncio.run(_run_with_auto_index())
    except KeyboardInterrupt:
        logger.info("Сервер остановлен пользователем.")
    except Exception as e:
        logger.critical(f"Критический сбой: {e}", exc_info=True)
    finally:
        _shutdown_services()


def auto_index_block_reason(indexer) -> str:
    """Причина, по которой автоиндексация бессмысленна (пустая строка — можно).

    Read-only означает, что базу держит другой процесс MCP: запись будет
    отвергнута, поэтому запускать индексацию = создавать видимость работы.
    """
    issue = getattr(getattr(indexer, "db_manager", None), "_startup_issue", None)
    return str(issue) if issue else ""


async def _delayed_auto_index(services):
    """Запускает автоиндексацию с задержкой после старта сервера.

    Вызывается из run_server() после asyncio.run(), когда event loop УЖЕ запущен.
    """
    try:
        from src.mcp.tools.base import resolve_indexer_for_request

        # Всё это — синхронный диск/БД. На event loop такие вызовы задерживают
        # `initialize` на секунды (замер 2026-11-16: handshake 14.7 с при
        # create_mcp_server 2.2 с — разницу съедали синхронные проверки
        # автоиндексации, выполнявшиеся прямо в корутине).
        indexer = await asyncio.to_thread(resolve_indexer_for_request, services)
        if indexer is None:
            return

        from src.core.project_resolution import is_project_root

        if not await asyncio.to_thread(is_project_root, indexer.project_path):
            # Без маркера (.git/pyproject.toml/package.json/...) cwd может быть
            # чем угодно — домашним каталогом или C:\Windows. Автоиндексация
            # такого корня = десятки тысяч чужих файлов + `.mscodebase` внутри ОС.
            logger.warning(
                f"⏸ Auto-index: в {indexer.project_path} нет маркеров проекта — "
                f"автоиндексация пропущена. Укажите PROJECT_PATH на корень "
                f"реального проекта, затем intel_trigger_reindex() и "
                f"intel_get_job_status."
            )
            return

        from src.core.project_resolution import ext_root as _ext_root
        try:
            if indexer.project_path.resolve() == _ext_root.resolve():
                logger.info("⏸ Auto-index: project_root == ext_root, пропускаем")
                return
        except Exception:
            pass

        # Read-only из-за чужого PID-lock: индексация заведомо не запишет.
        _block = auto_index_block_reason(indexer)
        if _block:
            from src.core.indexing import auto_index_state as _auto

            _auto.mark_skipped("database locked by another MCP process")
            logger.warning(
                f"⏸ Auto-index: база занята другим процессом MCP — индексация "
                f"не запущена (read-only). {_block}"
            )
            return

        status = await asyncio.to_thread(indexer.get_status)
        if status.get("total_chunks", 0) > 0:
            logger.info(f"⏸ Auto-index: индекс не пуст ({status.get('total_chunks', 0)} чанков), пропускаем")
            return

        # Отмечаем ожидание СРАЗУ после решения «индексировать»: хост спрашивает
        # индекс раньше, чем закончатся диагностика и sleep(1.5), и должен
        # видеть «строится», а не «не запускалась».
        from src.core.indexing import auto_index_state as _auto_state

        _auto_state.mark_started()
        try:
            # Задача 3/5: человеческий отчёт вместо Rust-трейса при пустом/битом
            # индексе — пользователь сразу видит причину и действие.
            try:
                _dbm_diag = getattr(indexer, "db_manager", None)
                if _dbm_diag is not None and hasattr(_dbm_diag, "human_report"):
                    # Одной строкой: `\n` в начале давал WARNING с пустым
                    # сообщением (clean run 2026-11-17). Уровень — по факту:
                    # здоровая диагностика это INFO, WARNING только при issue.
                    _report_text = " ".join(str(_dbm_diag.human_report()).split())
                    if getattr(_dbm_diag, "_startup_issue", None):
                        logger.warning(_report_text)
                    else:
                        logger.info(_report_text)
                else:
                    from src.core.indexing.startup_diagnostics import (
                        build_startup_report,
                        log_startup_report,
                    )

                    await asyncio.to_thread(
                        log_startup_report,
                        build_startup_report(
                            db_path=getattr(indexer, "db_path", indexer.project_path),
                            current_pid=os.getpid(),
                        ),
                    )
            except Exception as _diag_err:
                logger.debug(f"startup diagnostics log failed: {_diag_err}")

            # Ждём готовности рантайма
            await asyncio.sleep(1.5)

            # Перепроверяем: пока спали, индекс мог наполнить явный вызов
            # `codebase(action="index", path="project_dir")` — тогда второй
            # прогон не нужен (иначе дублируются уведомления и работа).
            try:
                _status_after = await asyncio.to_thread(indexer.get_status)
                if (
                    _status_after.get("total_chunks", 0) > 0
                    or _status_after.get("reindex_in_progress") is True
                ):
                    logger.info(
                        "⏸ Auto-index: индекс уже наполняется или наполнен — пропускаю"
                    )
                    return
            except Exception as _recheck_err:  # noqa: BLE001 — не блокируем автозапуск
                logger.debug(f"Auto-index recheck failed: {_recheck_err}")

            from src.core.project_resolution import ext_root as _ext_root
            if indexer.project_path.resolve() == _ext_root.resolve():
                logger.info("⏸ Auto-index: project_root == ext_root, пропускаем")
                return

            logger.info("🚀 Auto-index: starting background indexing task")

            # Guard (AGENTS.md §5.13): запрещаем concurrent search
            _dbm = getattr(indexer, "db_manager", None)
            if _dbm is not None and hasattr(_dbm, "set_reindexing"):
                _dbm.set_reindexing()

            # Уведомления хосту: индексация больше не «молчит» (замер 2026-11-16:
            # notifications=0 за 56 вызовов). Прогресс идёт из worker-потока,
            # поэтому отправляем его в loop через run_coroutine_threadsafe.
            from src.mcp import notifications as _notify

            loop = asyncio.get_running_loop()
            _last_pct = {"value": -10.0}

            def _on_progress(current, done, total, phase="indexing"):
                try:
                    # `current` — путь файла (строка), число обработанных — `done`.
                    pct = (done / total * 100.0) if total else 0.0
                    if pct - _last_pct["value"] < 10.0:
                        return
                    _last_pct["value"] = pct
                    message = (
                        f"Индексация {indexer.project_path.name}: "
                        f"{done}/{total} ({pct:.0f}%)"
                    )
                    _notify.schedule(
                        _notify.notify_log("info", message, "mscodebase.indexer"), loop
                    )
                except Exception:  # noqa: BLE001 — прогресс не должен ломать индексацию
                    pass

            try:
                _notify.schedule(
                    _notify.notify_log(
                        "info",
                        f"Индексация началась: {indexer.project_path}",
                        "mscodebase.indexer",
                    ),
                    loop,
                )
            except RuntimeError:  # loop уже закрыт (тесты/завершение процесса)
                pass
            try:
                import inspect

                try:
                    _accepts_progress = (
                        "progress_callback"
                        in inspect.signature(indexer.index_project).parameters
                    )
                except (TypeError, ValueError):  # встроенные/обёрнутые callable
                    _accepts_progress = False
                if _accepts_progress:
                    c = await asyncio.to_thread(
                        indexer.index_project, indexer.project_path, _on_progress
                    )
                else:
                    c = await asyncio.to_thread(
                        indexer.index_project, indexer.project_path
                    )
                logger.info(f"✅ Auto-index: completed ({c} files)")
                try:
                    await _notify.notify_log(
                        "info",
                        f"Индексация завершена: {indexer.project_path} ({c} файлов)",
                        "mscodebase.indexer",
                    )
                except Exception:  # noqa: BLE001 — уведомление не роняет индексацию
                    pass
                # State machine: get_indexer() ставил INDEXING при пустом индексе —
                # после успешной авто-индексации переводим в READY, иначе паспорт
                # вечно показывает «Project State: INDEXING» (косметический баг,
                # 2026-08-26; заодно разблокирует wait_until_ready).
                try:
                    from src.core.di_container import ProjectIndexerRegistry as _PIRKey
                    from src.core.indexing.project_indexer_registry import (
                        ProjectState as _PS,
                    )

                    _reg = services.resolve(_PIRKey)
                    if _reg is not None and hasattr(_reg, "set_state"):
                        _reg.set_state(indexer.project_path, _PS.READY)
                except Exception as _state_err:  # noqa: BLE001 — статус не роняем
                    logger.debug(f"auto-index set_state READY failed: {_state_err}")
            finally:
                if _dbm is not None and hasattr(_dbm, "clear_reindexing"):
                    _dbm.clear_reindexing()
        finally:
            _auto_state.mark_finished()
    except Exception as e:
        logger.warning(f"Auto-index: {e}", exc_info=True)


def _start_contradiction_ledger_background() -> None:
    """Фоновая проверка AGENT_DIARY.md против реального кода при старте MCP.

    Не блокирует старт сервера (stdio). Результат логируется:
    - ok=True: все "✅ done" из дневника верифицированы
    - ok=False: расхождения (устаревший диари, незапушенный коммит и т.п.)

    Ждёт 2s перед первым resolve — даёт SQLite bridge инициализироваться.
    """
    try:
        import threading

        def _run():
            try:
                import time as _time

                import scripts.verify_diary as vd
                # Ждём 2s — bridge/SQLite могут не быть готовы при冷 старте.
                # Этот паттерн повторяет _start_delayed_bridge_recheck.
                _time.sleep(2)
                _proj = _resolve_ledger_project_root()
                if _proj is None:
                    logger.warning("Contradiction Ledger: project_root не найден (resolve вернул None)")
                    return
                logger.info(f"Contradiction Ledger: project_root = {_proj}")
                # Guard: не проверяем сам расширение
                try:
                    from src.core.project_resolution import ext_root as _ext_root
                    if _proj.resolve() == _ext_root.resolve():
                        logger.warning(f"Contradiction Ledger: project_root == ext_root ({_proj}), пропускаю")
                        return
                except Exception:
                    pass
                logger.info("Contradiction Ledger: calling run_contradiction_ledger()...")
                res = vd.run_contradiction_ledger(_proj)
                if res is None:
                    logger.warning("Contradiction Ledger: run_contradiction_ledger() returned None (bridge not ready?)")
                    return
                logger.info(f"Contradiction Ledger: result received, ok={res['ok']}, claims={res['claims']}")
                if res["ok"]:
                    logger.info(
                        f"✅ Contradiction Ledger: утверждения AGENT_DIARY.md "
                        f"верифицированы ({res['claims']} claims, {res['commits']} commits)"
                    )
                else:
                    details = res.get('details', [])
                    logger.warning(
                        f"⚠️ Contradiction Ledger: {res['discrepancies']} расхождений "
                        f"в AGENT_DIARY.md:"
                    )
                    for d in details[:10]:
                        logger.warning(f"   → {d}")
            except Exception as _e:
                logger.warning(f"Contradiction Ledger не запустился: {_e}")

        t = threading.Thread(target=_run, name="contradiction-ledger", daemon=True)
        t.start()
        logger.info("🔍 Contradiction Ledger запущен в фоне (ожидание 2s для bridge init)")
    except Exception as _e:
        logger.warning(f"Не удалось запустить Contradiction Ledger: {_e}")


def _resolve_ledger_project_root():
    """Возвращает путь к проекту пользователя (где лежит AGENT_DIARY.md).

    Использует resolve_project_root() из server.py — единственный надёжный
    резолвер (CWD-first per-window → PROJECT_PATH env → Zed SQLite → fallback).
    _default_project_root в
    server_factory.py — ЛОКАЛЬНАЯ переменная (баг F811), не обновляет модуль.

    Ранее использовал самодельный резолвер, который падал из-за:
    - пустого registry при старте
    - literal string '$ZED_WORKTREE_ROOT' в env (не раскрыта shell'ом)
    - ext_root guard блокировал fallback на CWD
    """
    try:
        from src.core.project_resolution import (
            ext_root as _ext_root,
        )
        from src.core.project_resolution import (
            resolve_project_root,
        )
        p = resolve_project_root()
        if p and p.resolve() != _ext_root.resolve():
            return p
    except Exception as _e:
        logger.debug(f"resolve_project_root failed for ledger: {_e}")
    return None


def _start_llama_sync():
    """Синхронный запуск llama.cpp при старте.

    Управляется тумблером LLAMA_CPP_ENABLED (config.py / .env).
    По умолчанию выключен — embedder (порт 8080) не поднимается.

    Тумблер общий для embedder и реранкера: они используют один бинарь и
    GGUF-модели. Иначе при LLAMA_CPP_ENABLED=false реранкер всё равно лез
    спавниться и писал `ERROR GGUF модель не найдена` на каждом старте
    (замер 2026-11-16: ERROR в логе на каждом запуске).
    """
    try:
        from src.config.settings import get_config

        if not get_config().embedding.llama_cpp_enabled:
            logger.info(
                "🦙 llama.cpp отключён (LLAMA_CPP_ENABLED=false). "
                "Пропускаю авто-запуск embedder и реранкера."
            )
            return
    except Exception as _cfg_err:
        logger.warning(f"llama toggle check failed: {_cfg_err}")

    try:
        import httpx

        from src.providers.reranker.llama_install import is_compatible
        from src.providers.reranker.llama_runner import (
            DEFAULT_EMBEDDING_MODEL,
            get_global_runner,
        )
        runner = get_global_runner()
        model = os.getenv("EMBEDDING_MODEL", DEFAULT_EMBEDDING_MODEL)
        if is_compatible() and not runner.is_alive():
            logger.info(f"🦙 Запуск llama.cpp ({model})...")
            ok = runner._start_sync(model)
            if ok:
                for _ in range(40):
                    try:
                        r = httpx.get("http://127.0.0.1:8080/health", timeout=0.5)
                        if r.status_code == 200:
                            from src.mcp.context import _services_cache
                            from src.providers.embedder.remote_embedder import RemoteEmbedder
                            embedder = _services_cache.resolve(RemoteEmbedder)
                            with embedder._mode_lock:
                                embedder.mode = "llama_cpp"
                            break
                    except Exception as _e:
                        logger.warning(f"llama health check failed: {_e}")
                    time.sleep(0.5)
    except Exception as e:
        logger.warning(f"⚠️ llama.cpp embedder: {e}")

    # Всегда пытаемся запустить reranker (не зависит от embedder)
    try:
        from src.providers.reranker.llama_runner import get_global_runner
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        ok = loop.run_until_complete(get_global_runner().start_reranker())
        loop.close()
        if ok:
            logger.info("✅ Реренкер (BGE-M3) запущен")
        else:
            logger.warning("⚠️ Реренкер не запустился (будет fallback)")
    except Exception as e:
        # Не критично — search_code работает без реранкера
        logger.warning(f"⚠️ Реренкер (BGE-M3) не запустился: {e}")


def _shutdown_services():
    try:
        from src.mcp.context import _services_cache
        if _services_cache:
            import asyncio
            try:
                loop = asyncio.get_event_loop()
                if loop.is_running():
                    # In running loop (e.g., HeartbeatService._shutdown) - can't await
                    # Fire-and-forget is acceptable since process exits immediately after
                    loop.create_task(_services_cache.shutdown())
                else:
                    asyncio.run(_services_cache.shutdown())
            except RuntimeError:
                asyncio.run(_services_cache.shutdown())
    except Exception as _e:
        logger.warning("exception", exc_info=True)
        pass
