"""
LanceDBManager — жизненный цикл LanceDB: подключение, схема, таблицы, миграции.

Выделено из Indexer.__init__ (Фаза 1 декомпозиции God-Object).
Отвечает за:
- Нормализацию путей (префикс long path на Windows)
- Синхронное и асинхронное подключение к LanceDB
- Создание/открытие таблиц с migration-ами
- Авто-детект смены размерности эмбеддинга (768↔1024)
- IndexGuard самовосстановление
"""

from __future__ import annotations

import asyncio
import gc
import logging
import os
import threading
import time
from pathlib import Path
from typing import Any, Optional, Set

import lancedb
import pyarrow as pa

from src.core.indexing.database_lock import DatabaseLock
from src.core.indexing.dim_contract import (
    EmbeddingDimMismatch,
    provider_dim,
    provider_label,
    schema_vector_dim,
)
from src.core.indexing.index_guard import IndexGuard
from src.core.platform_utils import to_win_long_path
from src.core.utils.path_safety import remove_tree_no_follow

__all__ = [
    "LanceDBManager",
]
logger = logging.getLogger("mscodebase_server.db_manager")


class LanceDBManager:
    """Управляет подключением к LanceDB и жизненным циклом таблиц.

    Используется Indexer как self.db_manager. Не содержит логики индексации —
    только управление БД.
    """

    def __init__(
        self,
        db_path: Path,
        embedder,
        project_path: Path,
        embedding_dim: int = 768,
        table_write_lock: Optional[threading.Lock] = None,
    ):
        self.db_path = db_path
        self.embedder = embedder
        self.project_path = project_path
        self.embedding_dim = embedding_dim
        self.provider_name = provider_label(embedder)

        # The schema is built from the provider's declared width; a caller that
        # passes a different number is a bug, not a migration opportunity.
        declared = provider_dim(embedder)
        if declared is not None and declared != embedding_dim:
            raise EmbeddingDimMismatch(
                f"LanceDBManager: provider '{self.provider_name}' declares "
                f"{declared}-d vectors, but the schema was requested at "
                f"{embedding_dim}-d. Build the schema from the provider."
            )

        # Async LanceDB (ленивая инициализация)
        self._async_db: Optional[Any] = None
        self._async_table: Optional[Any] = None
        # P3-12 audit: asyncio.Lock создаётся лениво при первом ensure_async_table
        # (привязка к running loop на Python 3.10+ происходит в момент acquire,
        # создание в __init__ из sync-кода даёт wrong-loop).
        self._async_db_lock: Optional[asyncio.Lock] = None

        # ─── Thread-safety: используем переданный lock для сериализации write/reconnect
        # Это гарантирует, что reset_connection и bulk_write не выполняются одновременно
        # P1-13 audit: RLock — reset_connection() вызывает _warmup_cache()
        # из-под этого же лока (реентерабельность обязательна).
        self._write_lock = table_write_lock or threading.RLock()
        # Run-level mutual exclusion, SEPARATE from _write_lock (2026-09-25).
        # run() holds this for the whole reindex to prevent two concurrent
        # indexers (auto-index + manual trigger both called index_project).
        # It must NOT be the write lock: _bounded_link runs DB ops on another
        # thread, so holding the RLock across the run deadlocked bulk_write.
        # Non-reentrant on purpose: a second run blocks (no re-entrancy).
        self._run_lock = threading.Lock()
        self._reindex_guard = threading.Event()  # set = reindex идёт, search fast-fail

        # ─── Single-writer PID lock (Layer 3 defense) ───
        # Гарантирует, что только ОДИН worker-процесс пишет в БД.
        # Второй процесс (launcher) будет ждать или работать read-only.
        # Логика вынесена в DatabaseLock (см. database_lock.py).
        self._pid_lock_path = self.db_path / ".write_lock"
        self._db_lock = DatabaseLock(self._pid_lock_path)
        # Диагностика при старте (Задача 3/5): человеческий текст с действием
        # вместо RuntimeError из глубины при живом владельце lock-а.
        # Семантика lock-а НЕ меняется — только сообщение об ошибке.
        # R3TF (2026-08-26): второе окно Zed на ту же БД НЕ падает при старте —
        # переходит в read-only режим (запись будет отвергнута в begin_write).
        self._startup_issue: Optional[str] = None
        self._pid_lock_acquired = False
        try:
            # wait=False: живой держатель (второе окно) не должен стоить
            # 8 секунд холодного старта — сразу переходим в read-only.
            # Запись по-прежнему берёт лок с ожиданием (см. begin_write).
            self._db_lock.acquire(wait=False)
            self._pid_lock_acquired = True
        except RuntimeError as _lock_err:
            self._startup_issue = (
                f"База занята другим процессом MCP — работаю read-only. "
                f"Запись/индексация будут отвергнуты до освобождения lock-а. "
                f"Детали: {_lock_err}"
            )
            logger.warning(self._startup_issue)

        self._on_recreate = None

        # Кэш состояния (для быстрого доступа без запросов к БД)
        self._cached_total_chunks = 0
        self._cached_unique_files: Set[str] = set()
        self._needs_full_reindex = False

        # ─── Normalize path ──────────────────────────────────
        raw_path = str(db_path.resolve())
        if raw_path.startswith("\\\\?\\"):
            lancedb_path = raw_path[4:]
        else:
            lancedb_path = raw_path

        Path(to_win_long_path(db_path)).mkdir(parents=True, exist_ok=True)
        try:
            self.db = lancedb.connect(lancedb_path)
        except Exception as _connect_err:
            # Задача 3/5: не Rust-трейс, а действие (обычно: файлы залочены
            # mmap живого процесса, либо директория повреждена).
            self._startup_issue = (
                f"Не удалось открыть базу LanceDB: {_connect_err}. "
                f"Закройте все окна Zed и удалите папку "
                f"{self.db_path.name} вручную, затем повторите."
            )
            logger.error(self._startup_issue)
            raise
        self._lancedb_connect_path = lancedb_path
        self.table_name = "codebase_chunks"

        # ─── Schema ──────────────────────────────────────────
        _dim = embedding_dim
        self.schema = pa.schema(
            [
                pa.field("id", pa.string()),
                pa.field("vector", pa.list_(pa.float32(), _dim)),
                pa.field("text", pa.string()),
                pa.field("text_full", pa.string()),
                pa.field("file_path", pa.string()),
                pa.field("file_hash", pa.string()),
                pa.field("chunk_index", pa.int32()),
                pa.field("source", pa.string()),
                pa.field("indexed_at", pa.string()),
                pa.field("summary", pa.string()),
                pa.field("layer", pa.string()),
                pa.field("module_name", pa.string()),
                pa.field("hierarchy_level", pa.string()),
                pa.field("is_public", pa.bool_()),
                pa.field("symbol_type", pa.string()),
                pa.field("parent_id", pa.string()),
                pa.field("callees", pa.string()),
                pa.field("health_score", pa.float64()),
                pa.field("health_band", pa.string()),
                pa.field("chunk_hash", pa.string()),
                pa.field("start_line", pa.int32()),
                pa.field("end_line", pa.int32()),
                # Incremental Hot-Reload: mtime+size для stat-first сверки
                # без чтения/хэширования содержимого (замеры 2026-09-18).
                pa.field("file_mtime_ns", pa.int64()),
                pa.field("file_size", pa.int64()),
            ]
        )

        # ─── Open or create table ────────────────────────────
        try:
            self.table = self._open_or_create_table(self.schema)
        except Exception as _table_err:
            self._startup_issue = (
                f"Не удалось открыть/создать таблицу '{self.table_name}': "
                f"{_table_err}. Индекс повреждён — выполните intel_reset_index "
                f"или удалите папку {self.db_path.name} при закрытом Zed."
            )
            logger.error(self._startup_issue)
            raise

        # ─── Index Guard ─────────────────────────────────────
        self._index_guard = IndexGuard(db_path, self.project_path)

        # ─── Warmup ──────────────────────────────────────────
        self._warmup_cache()

    def _open_or_create_table(self, schema: pa.Schema):
        """Открывает существующую таблицу или создаёт новую.

        Содержит миграции (text_full, metadata columns) и авто-детект
        смены размерности эмбеддинга.
        """
        try:
            table = self.db.open_table(self.table_name)
            existing_fields = [f.name for f in table.schema]

            if "text_full" not in existing_fields:
                logger.warning("Migration: adding text_full")
                self._migrate_text_full_inplace(table)

            self._migrate_add_metadata_columns(existing_fields, table)

            logger.info(f"Opened table: {self.table_name}")

            # Dimension mismatch → the schema must follow the provider.
            # Read the width from the SCHEMA, not from a sample row: an empty
            # table has no rows, and that is how G4's 384-vs-768 mismatch
            # reached LanceDB as a cast error instead of a named refusal.
            stored_dim = schema_vector_dim(table.schema)
            if stored_dim and stored_dim != self.embedding_dim:
                rows = int(table.count_rows())
                if rows == 0:
                    logger.warning(
                        "Dimension mismatch on an EMPTY table: schema=%sd, "
                        "provider '%s'=%sd. Recreating the schema (no rows to lose).",
                        stored_dim,
                        self.provider_name,
                        self.embedding_dim,
                    )
                    self.db.drop_table(self.table_name)
                    table = self.db.create_table(self.table_name, schema=schema)
                    self._needs_full_reindex = True
                else:
                    raise EmbeddingDimMismatch(
                        f"vector schema is {stored_dim}-d with {rows} row(s), "
                        f"but provider '{self.provider_name}' returns "
                        f"{self.embedding_dim}-d vectors. Refusing to resize "
                        "silently. Rebuild the index at the provider's width "
                        f"(intel_reset_index) or start a {stored_dim}-d provider."
                    )

        except EmbeddingDimMismatch:
            # A width mismatch is a named refusal, not a missing table.
            raise
        except Exception as open_err:
            logger.debug(f"Table not found: {open_err}. Creating new.")
            try:
                table = self.db.create_table(self.table_name, schema=schema)
                logger.info(f"Created table: {self.table_name}")
            except Exception as create_err:
                err_str = str(create_err).lower()
                if "already exists" in err_str:
                    table = self.db.open_table(self.table_name)
                    logger.info(f"Opened table (race): {self.table_name}")
                else:
                    raise

        return table

    def human_report(self) -> str:
        """Человекочитаемый отчёт о состоянии БД и lock-а (Задача 3/5).

        Read-only: не захватывает lock, не трогает файлы. Может вызываться
        в любой момент (в т.ч. когда таблица закрыта/пересоздаётся).
        """
        from src.core.indexing.startup_diagnostics import build_startup_report

        try:
            report = build_startup_report(
                db_path=self.db_path,
                table_name=self.table_name,
                lock_path=self._pid_lock_path,
                current_pid=os.getpid(),
            )
            if self._startup_issue:
                report.issues.insert(0, self._startup_issue)
            return report.to_human()
        except Exception as _diag_err:
            logger.debug(f"human_report failed: {_diag_err}")
            return (
                f"Диагностика недоступна ({_diag_err}). "
                f"Проверьте intel_get_runtime_status и логи."
            )

    def _warmup_cache(self) -> None:
        """Прогрев кэша чанков и уникальных файлов (без сканирования диска).

        P2-15 audit: чтение self.table сериализуется через _write_lock,
        чтобы не попасть на закрытую таблицу при параллельном reset_connection.
        RLock позволяет вызов из-под уже захваченного лока (reset_connection).
        """
        with self._write_lock:
            try:
                if self.table is None:
                    return
                count = self.table.count_rows()
                self._cached_total_chunks = count
                if count > 0:
                    logger.info(f"Cache warmup: {count} chunks")
                    for attempt in range(3):
                        try:
                            ds = self.table.to_lance()
                            _fp_df = ds.to_pandas(columns=["file_path"])
                            if not _fp_df.empty:
                                self._cached_unique_files = set(_fp_df["file_path"].unique())
                            break
                        except Exception:
                            if attempt == 0:
                                continue
                            break
                    logger.info(f"Cache warmup: {len(self._cached_unique_files)} files")
                else:
                    logger.debug("Cache warmup: empty database (first run)")
            except Exception as e:
                err_str = str(e).lower()
                if "not found" in err_str or "does not exist" in err_str:
                    logger.warning(f"Table not found during warmup: {e}")
                else:
                    logger.debug(f"Cache warmup failed: {e}. Cache = 0.")
                self._cached_total_chunks = 0

    def close_sync(self):
        """Синхронное закрытие (для cleanup)."""
        if hasattr(self, 'db') and self.db is not None:
            self.db = None

    def close_for_maintenance(self) -> None:
        """Закрывает ВСЕ handle'ы БД (sync + async) и освобождает mmap.

        Вызывается ПЕРЕД физическим удалением файлов индекса (rmtree).
        На Windows db.close() не освобождает mmap-хендлы немедленно —
        нужны gc.collect() + пауза, чтобы ОС сняла блокировки файлов.

        Thread-safe: сериализуется через _write_lock (RLock — реентерабельно).
        """
        with self._write_lock:
            try:
                if self.db is not None:
                    self.db.close()
            except Exception as _close_err:
                logger.debug(f"close_for_maintenance: db.close warning: {_close_err}")
            self.db = None
            self.table = None
            # Async-подключение: best-effort сброс (нет loop в sync-контексте)
            self._async_db = None
            self._async_table = None
            gc.collect()
            time.sleep(0.5)  # Windows: дать ОС освободить mmap-хендлы

    async def ensure_async_table(self):
        """Гарантирует наличие асинхронного подключения к LanceDB.

        P3-12 audit: asyncio.Lock создаётся лениво в контексте вызывающего
        event loop (привязка loop происходит при первом acquire) — создание
        в __init__ из sync-кода давало wrong-loop на Python 3.10.
        Multi-window: при переключении проекта создаётся новая async-таблица.
        """
        if self._async_db_lock is None:
            self._async_db_lock = asyncio.Lock()
        async with self._async_db_lock:
            if self._async_table is not None:
                return self._async_table

            async_db = await lancedb.connect_async(self._lancedb_connect_path)
            self._async_db = async_db

            try:
                async_table = await async_db.open_table(self.table_name)
            except Exception:
                schema = self.schema
                async_table = await async_db.create_table(
                    self.table_name, schema=schema
                )

            self._async_table = async_table
            return async_table

    async def to_pandas_async(self):
        """Асинхронное чтение всей таблицы в pandas."""
        tbl = await self.ensure_async_table()
        return await tbl.to_pandas()

    async def count_rows_async(self) -> int:
        """Асинхронный подсчёт строк."""
        tbl = await self.ensure_async_table()
        return await tbl.count_rows()

    async def close_async(self) -> None:
        """Корректное закрытие async-подключения."""
        if self._async_db is not None:
            await self._async_db.close()
            self._async_db = None
            self._async_table = None

    def switch_db(self, new_db_path: Path) -> None:
        """Переключает базу данных на новый проект.

        Вызывается из Indexer.switch_project(). Закрывает старое
        подключение и открывает новое.

        P1-4 audit: вся операция сериализуется через _write_lock,
        чтобы параллельный write не попал в закрытую БД.
        """
        with self._write_lock:
            # Sync close
            if hasattr(self, 'db') and self.db is not None:
                try:
                    self.db.close()
                except Exception as _close_err:
                    logger.debug(f"DB close warning: {_close_err}")

            # Normalize new path
            raw_path = str(new_db_path.resolve())
            if raw_path.startswith("\\\\?\\"):
                lancedb_path = raw_path[4:]
            else:
                lancedb_path = raw_path

            Path(to_win_long_path(new_db_path)).mkdir(parents=True, exist_ok=True)
            self.db_path = new_db_path
            self.db = lancedb.connect(lancedb_path)
            self._lancedb_connect_path = lancedb_path

            # Reset async
            self._async_db = None
            self._async_table = None

            # Open/create table
            self.table = self._open_or_create_table(self.schema)

            # Reset IndexGuard
            self._index_guard = IndexGuard(self.db_path, self.project_path)
            guard_report = self._index_guard.check_and_repair(self.db)
            if guard_report["status"] != "ok":
                logger.warning(
                    f"IndexGuard after switch: {guard_report['status']} — "
                    f"{', '.join(guard_report['actions_taken'])}"
                )
                try:
                    self.table = self.db.open_table(self.table_name)
                except Exception as _open_err:
                    logger.warning(f"Table re-open after switch failed: {_open_err}")

            # Синхронизируем ссылки на таблицу во всех компонентах
            # (stale ghost table, AGENT_DIARY 2026-08-02 00:26): switch_db /
            # fresh-path fallback НЕ вызывал callback — writer/runner/freshness
            # продолжали писать/читать удалённую таблицу по старому пути.
            if self._on_recreate is not None:
                try:
                    self._on_recreate(self.table)
                except Exception as _cb_err:
                    logger.debug(f"switch_db: on_recreate callback failed: {_cb_err}")

            # Warmup new cache
            self._warmup_cache()
            logger.info(f"Switched to DB: {new_db_path}")

    def _switch_to_fresh_path(self) -> None:
        """Переключает БД на новый путь с timestamp (fallback при залоченных файлах).

        Старая директория остаётся на диске (файлы залочены mmap) и требует
        ручной очистки при выключенном MCP — логируется для оператора.
        Использует существующий switch_db (закрытие → connect → таблица → guard).
        """
        fresh = self.db_path.parent / f"lancedb_v2_{int(time.time())}"
        logger.warning(
            f"⚠️ Using fresh DB path: {fresh} "
            f"(old: {self.db_path} locked — requires manual cleanup)"
        )
        self.switch_db(fresh)

    def recreate_table_physical(self) -> bool:
        """Физическое пересоздание БД с нуля (INC-6C62-v2).

        Проблема: drop_table + create_table в LanceDB НЕ удаляет физические
        файлы — новая таблица наследует цепочку версий старой, включая
        ссылки на мёртвые фрагменты (*.lance, которых нет на диске) →
        optimize падает с 'Not found'. Симптом «вечной» ошибки реиндекса.

        INC-6C62-v2 (рецидив 2026-08-03): удаление ТОЛЬКО директории таблицы
        (<db>/<table>.lance) НЕДОСТАТОЧНО — db-level манифест
        (<db>/__manifest/_versions/) несёт wrapped-версии (2^64−N) со ссылкой
        на мёртвый фрагмент, переживает удаление таблицы и отравляет каждую
        новую таблицу в той же директории БД. count_rows() читает свежую
        версию (работает), а vector_search идёт по цепочке версий → 'Not found'.

        Решение: закрыть все handle'ы → НЕ освобождая PID-lock удалить
        содержимое каталога (кроме `.write_lock`) → пересоздать с нуля
        (счётчик версий = 0). Если файлы всё ещё залочены (PermissionError)
        → новый путь БД (lancedb_v2_{timestamp}).

        Returns:
            True если таблица пересоздана (в т.ч. через fresh path).
        """
        with self._write_lock:
            # Блокер ревью 2026-12-03: read-only процесс (P2) пересоздавал БД
            # живого писателя (P1) — release() при `_acquired=False` no-op,
            # затем rmtree. Разрешаем только держателю lock-а.
            if self._db_lock is None or not self._db_lock.is_held():
                raise RuntimeError(
                    "recreate_table_physical: отклонено — этот процесс не держит "
                    "PID-lock БД (read-only окно). Пересоздание удалило бы индекс "
                    "живого писателя."
                )
            db_root = self.db_path
            # Red-team 2026-12-03 (blocker): сам db_path может быть junction.
            # Fail-closed ДО закрытия БД: lock создан через ссылку, `.write_lock`
            # живёт в цели, а `_lancedb_connect_path` резолвит цель —
            # пересоздание разорвало бы связку lock↔путь и дало второму
            # процессу писать в новый каталог.
            if db_root.is_symlink() or (
                hasattr(db_root, "is_junction") and db_root.is_junction()
            ):
                raise RuntimeError(
                    "recreate_table_physical: db_path — reparse point (junction/"
                    "symlink); сброс отклонён, чтобы не разорвать привязку lock "
                    "к пути. Укажите реальный каталог данных."
                )
            self.close_for_maintenance()
            try:
                if db_root.exists():
                    # P-102 (red-team 2026-12-03): lock НЕ отпускаем. Раньше был
                    # release → rmtree → re-acquire, и в этом окне второе окно
                    # захватывало lock и писало в удаляемый каталог. Удаляем
                    # содержимое, оставляя сам `.write_lock` (он держит открытый
                    # fd и является идентичностью владельца).
                    for child in db_root.iterdir():
                        if child.name == ".write_lock":
                            continue
                        # Red-team 2026-12-03: junction/symlink — не следовать,
                        # на любой глубине, а не только в корне (ревью M).
                        if child.is_symlink() or (
                            hasattr(child, "is_junction") and child.is_junction()
                        ):
                            child.unlink()
                        elif child.is_dir():
                            remove_tree_no_follow(child)
                        else:
                            child.unlink()
                    logger.info(f"✅ Physically removed LanceDB DB contents: {db_root}")
                # Пересоздаём чистую директорию БД (версионная цепочка = 0)
                Path(to_win_long_path(db_root)).mkdir(parents=True, exist_ok=True)
                self.reset_connection()
                return True
            except PermissionError as _perm_err:
                logger.warning(
                    f"⚠️ Table dir locked (mmap): {_perm_err} — switching to fresh DB path"
                )
                self._switch_to_fresh_path()
                return True
            except Exception as _recreate_err:
                logger.error(
                    f"❌ Physical table recreate failed: {_recreate_err} — switching to fresh DB path"
                )
                try:
                    self._switch_to_fresh_path()
                    return True
                except Exception as _fresh_err:
                    logger.error(f"❌ Fresh path switch failed: {_fresh_err}")
                    return False

    def reset_connection(self) -> None:
        """Сбрасывает handle БД и переподключается.

        Вызывать после внешних миграций (drop_table, add_columns)
        или когда таблица повреждена. Не требует перезапуска MCP.

        Thread-safe: сериализуется через _write_lock (межпотоковый race guard).
        """
        with self._write_lock:
            logger.info("🔄 DB Connection reset: переподключение к LanceDB...")

            # 1. Закрываем старое подключение
            try:
                if self.db is not None:
                    self.db.close()
            except Exception as _reset_close_err:
                logger.debug(f"reset_connection: DB close warning: {_reset_close_err}")

            # 2. Переподключаемся
            self.db = lancedb.connect(self._lancedb_connect_path)

            # 3. Сбрасываем async
            self._async_db = None
            self._async_table = None

            # 4. Открываем/пересоздаём таблицу
            try:
                self.table = self._open_or_create_table(self.schema)
            except Exception as e:
                logger.error(f"❌ reset_connection: таблица не восстановлена: {e}")
                raise

            # 5. Синхронизируем writer если есть callback
            if hasattr(self, '_on_recreate') and self._on_recreate:
                try:
                    self._on_recreate(self.table)
                except Exception as _cb_err:
                    logger.debug(f"reset_connection: on_recreate callback failed: {_cb_err}")

            # 6. Пересоздаём IndexGuard
            try:
                self._index_guard = IndexGuard(self.db_path, self.project_path)
            except Exception as _ig_err:
                logger.debug(f"reset_connection: IndexGuard rebuild failed: {_ig_err}")

            # 7. Прогрев кэша
            self._warmup_cache()

    def set_on_recreate_callback(self, callback):
        """Register callback to be called when table is recreated.

        Called after reset_connection() reopens the table.
        """
        self._on_recreate = callback

        count = self.table.count_rows() if self.table else 0
        logger.info(f"✅ DB Connection reset: таблица {self.table_name} ({count} rows)")

    # ══════════════════════════════════════════════════════════
    # Reindex guard (fast-fail для search во время reindex)
    # ══════════════════════════════════════════════════════════
    def set_reindexing(self) -> None:
        """Ставит guard: search должен fast-fail, пока идёт reindex.

        Вызывается из trigger_async_reindex перед index_project.
        """
        self._reindex_guard.set()

    def clear_reindexing(self) -> None:
        """Снимает guard после завершения reindex."""
        self._reindex_guard.clear()

    def __del__(self):
        """Ensure lock is released on object destruction."""
        db_lock = getattr(self, "_db_lock", None)
        if db_lock is not None:
            try:
                db_lock.release()
            except Exception:
                pass

    def is_reindexing(self) -> bool:
        """True, если reindex в процессе — search должен fast-fail."""
        return self._reindex_guard.is_set()

    def ensure_write_permission(self, *, wait: bool = False) -> None:
        """Гарантирует право записи: PID-lock принадлежит этому процессу.

        Единая точка для любой записи в индекс. Если процесс стартовал
        read-only (другое окно MCP держит БД), запись запрещена: иначе два
        писателя в один LanceDB/SQLite (аудит 2026-12-03, C10/C21 — read-only
        экземпляр записывал в общий индекс).

        Args:
            wait: ``False`` — не ждать живого держателя (``notify_change``
                обязан отвечать быстро); ``True`` — поведение ``begin_write``.

        Raises:
            DatabaseLockedError: lock занят живым держателем.

        Источник истины — сам lock, а не кеш-флаг: `tools_reg` отпускает
        `_db_lock`, не сбрасывая `_pid_lock_acquired`, и прежняя проверка по
        флагу пропускала запись без lock (ревью 2026-12-03). `DatabaseLock`
        сбрасывает свой `_acquired` при release, поэтому `is_held()` честен.
        """
        lock = getattr(self, "_db_lock", None)
        if lock is not None and lock.is_held():
            self._pid_lock_acquired = True
            return
        if lock is None:
            from src.core.error_handler import DatabaseLockedError

            raise DatabaseLockedError(
                "Запись в БД невозможна: PID-lock не инициализирован."
            )
        try:
            lock.acquire(wait=wait)
            self._pid_lock_acquired = True
        except RuntimeError as _lock_err:
            from src.core.error_handler import DatabaseLockedError

            raise DatabaseLockedError(
                f"Запись в БД невозможна: база занята другим процессом MCP "
                f"(read-only режим). {_lock_err}"
            ) from _lock_err

    def begin_write(self):
        """Context manager: эксклюзивный доступ к write/reconnect.

        Использовать в index_project / drop_table, чтобы search не читал
        поломанный индекс (паттерн chunkhound SerialDatabaseExecutor).

        R3TF (2026-08-26): перед записью требует PID-lock. Если старт
        прошёл в read-only (БД занята другим окном MCP) — повторная попытка
        захвата здесь, иначе RuntimeError (fail-closed: запись без lock
        означает два писателя → corruption).
        """
        self.ensure_write_permission(wait=True)
        return self._write_lock

    def begin_run(self):
        """Context manager: mutual exclusion between whole index runs.

        run() wraps its entire body in this. It is NOT the write lock, so DB
        operations executed on other threads (bulk_write via _bounded_link) can
        acquire _write_lock without deadlocking (2026-09-25).
        """
        return self._run_lock

    # ══════════════════════════════════════════════════════════
    # Migration helpers (from IndexerTableMixin)
    # ══════════════════════════════════════════════════════════

    def _migrate_text_full_inplace(self, table=None):
        """Добавляет колонку text_full (INC-53EC / REFC-07).

        Реализована локально: прежняя версия импортировала метод класса
        IndexerTableMixin как module-level функцию, что давало ImportError
        и молча отключало миграцию legacy-таблиц (прод-инцидент 2026-09-19).

        table: открытая таблица (в _open_or_create_table self.table ещё не
        назначен — таблица живёт в локальной переменной).
        """
        if table is None:
            table = getattr(self, "table", None)
        if table is None:
            raise RuntimeError("_migrate_text_full_inplace: no table handle")
        if "text_full" in [f.name for f in table.schema]:
            return
        try:
            table.add_columns(pa.field("text_full", pa.string()))
            logger.info("📦 add_columns(text_full) выполнен")
        except Exception as e:
            logger.warning(f"_migrate_text_full_inplace: {e}")

    def _migrate_add_metadata_columns(self, existing_fields, table=None):
        """Добавляет недостающие колонки до актуальной self.schema (v2.4.3+).

        Строит целевой набор полей из self.schema (источник правды), сравнивает
        с существующими колонками таблицы и добавляет недостающие через
        add_columns(pa.field). В LanceDB 0.34 add_columns принимает pa.field,
        а не строковые SQL-выражения (CAST(...) падает с 'Unsupported data type').

        table: открытая таблица (см. _migrate_text_full_inplace).
        """
        if table is None:
            table = getattr(self, "table", None)
        if table is None:
            raise RuntimeError("_migrate_add_metadata_columns: no table handle")
        target = {f.name: f for f in self.schema}
        missing = [name for name in target if name not in existing_fields]
        if not missing:
            return
        logger.info(f"📦 Миграция metadata: не хватает {len(missing)} колонок: {missing}")
        for name in missing:
            field = target[name]
            try:
                table.add_columns(pa.field(name, field.type))
                logger.info(f"📦 Миграция: добавлена колонка {name}")
            except Exception as e:
                logger.warning(
                    f"add_columns({name}) не сработал: {e}. "
                    f"Таблица останется без этой колонки до пересоздания."
                )
