"""
MSCodebase Intelligence — Продакшен инкрементальный индекс на LanceDB с авто-очисткой (Pruning)
"""

import contextlib
import hashlib
import logging
import os
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from src.core.indexing.chunk_summarizer import ChunkSummarizer
from src.core.indexing.indexer_table import IndexerTableMixin
from src.core.interfaces.workspace_source import WorkspaceSource

__all__ = [
    "Indexer",
]
logger = logging.getLogger("mscodebase_server.indexer")

def _generate_unique_db_path(project_path: Path) -> Path:
    """Генерирует уникальный путь к базе данных на основе пути проекта.

    Задача 4/5: БД живёт ВНЕ проекта — в системной папке пользователя
    (см. src/core/artifact_paths.py), с per-project изоляцией через хэш.
    Миграция legacy-данных из .codebase_indices/ проекта выполняется
    автоматически при первом создании проектной папки.
    """
    from src.core.artifact_paths import get_db_path

    return get_db_path(project_path)


def _symbol_layer_is_empty(symbol_index) -> bool:
    """True when the persisted symbol layer has no nodes.

    Used by the text-only path to decide whether the chunk hash-skip may skip
    parsing. A non-int/unknown answer is treated as "not empty" so a mocked or
    degraded symbol index cannot trigger a surprise full reparse.
    """
    if symbol_index is None:
        return False
    try:
        if hasattr(symbol_index, "get_symbol_count"):
            count = symbol_index.get_symbol_count()
            if isinstance(count, int):
                return count == 0
        graph = getattr(symbol_index, "graph", None)
        if graph is not None and hasattr(graph, "count_nodes"):
            return int(graph.count_nodes()) == 0
    except Exception as exc:  # noqa: BLE001 — диагностика не должна ронять индекс
        logger.debug(f"[text-index] symbol layer probe failed: {exc}")
    return False


class Indexer(IndexerTableMixin):
    def __init__(
        self,
        db_path: Path,
        embedder,
        file_guard,
        project_path: Optional[Path] = None,
        parser=None,
        enable_summaries: bool = True,
        symbol_index=None,
        notification_broker=None,
        searcher=None,
        source: Optional[WorkspaceSource] = None,
    ):
        self.db_path = db_path
        self.embedder = embedder
        self.file_guard = file_guard
        # Фаза 1 (ТЗ §2.1): обработка путей — деталь WorkspaceSource.
        # Фаза 2 (2026-11-08): core больше не конструирует конкретный источник —
        # его передаёт composition root (di_container) или вызывающий скрипт/тест.
        # Это последний шаг «core не импортирует src.sources» (гейт слоёв).
        if source is None:
            raise ValueError(
                "Indexer requires an explicit WorkspaceSource: pass "
                "source=LocalFsSource(project_root) from src.sources.local_fs "
                "(core must not construct a concrete source)."
            )
        self._source: WorkspaceSource = source
        self.path_manager = self._source.path_manager
        self.searcher = searcher
        self.project_path = project_path or db_path.parent.parent.parent
        self.parser = parser
        self._notification_broker = notification_broker
        self._last_reported_progress = -1

        import threading
        self._index_lock = threading.Lock()
        # P1-13 audit: RLock — read-секции (_index_single_file, _parse_file_only)
        # захватывают тот же lock, что и write-секции (реентерабельность).
        self._table_write_lock = threading.RLock()
        self._symbol_index_lock = threading.Lock()

        # IndexParser — чистый парсер без БД и SymbolIndex
        from src.core.indexing.index_parser import IndexParser
        self._index_parser = IndexParser(
            parser=self.parser,
            path_manager=self.path_manager,
            project_path=self.project_path,
        )

        # Watchdog
        self._watchdog_heartbeat = time.time()
        self._watchdog_ever_beat = False
        self._watchdog_label = "idle"
        self._watchdog_lock = threading.Lock()
        from src.core.indexing.watchdog import Watchdog
        self._watchdog = Watchdog()

        # ─── LanceDB Manager ────────────────────────────────
        _dim = getattr(self.embedder, 'embedding_dim', None) or 768
        from src.core.indexing.db_manager import LanceDBManager
        self.db_manager = LanceDBManager(
            db_path=db_path,
            embedder=embedder,
            project_path=self.project_path,
            embedding_dim=_dim,
            table_write_lock=self._table_write_lock,
        )
        # Прокси для обратной совместимости
        self.db = self.db_manager.db
        self.table = self.db_manager.table
        self.schema = self.db_manager.schema
        self._cached_total_chunks = self.db_manager._cached_total_chunks
        self._cached_unique_files = self.db_manager._cached_unique_files
        self._needs_full_reindex = self.db_manager._needs_full_reindex
        self._index_guard = self.db_manager._index_guard

        # ─── SymbolIndex (persistent graph) ─────────────────
        if symbol_index is not None:
            self._symbol_index = symbol_index
        else:
            from src.core.artifact_paths import get_graph_db_path
            from src.core.graph import PropertyGraph
            from src.core.search.graph_adapter import SymbolIndexAdapter

            _graph_db = get_graph_db_path(self.project_path)
            _pg = PropertyGraph(_graph_db)
            self._symbol_index = SymbolIndexAdapter(
                _pg,
                mode=SymbolIndexAdapter.MODE_PURE,
                project_root=self.project_path,
            )
            logger.info(f"PropertyGraph: {_pg.count_nodes()} nodes, {_pg.count_edges()} edges")
            self._property_graph = _pg

        # ─── IndexPipeline (parse -> embed)
        from src.core.indexing.index_pipeline import IndexPipeline
        self._pipeline = IndexPipeline(
            embedder=self.embedder,
            parser=self.parser,
            index_parser=self._index_parser,
            symbol_index=self._symbol_index,
            symbol_index_lock=self._symbol_index_lock,
            project_path=self.project_path,
            table=self.table,  # для chunk-level кэша
        )

        # ─── Phase 3: SQLite/FTS5 text store (dual-write while LanceDB is alive)
        # Создаётся ДО status reporter: статус обязан считать активный store.
        self._chunk_store = None
        try:
            from src.config.settings import get_config as _get_cfg

            _search_cfg = _get_cfg().search
            if getattr(_search_cfg, "sqlite_chunks", False) or getattr(
                _search_cfg, "dense_off", False
            ):
                from src.core.indexing.chunk_store import (
                    SQLiteChunkStore,
                    get_chunks_db_path,
                )

                self._chunk_store = SQLiteChunkStore(
                    get_chunks_db_path(self.project_path)
                )
                logger.info(
                    f"Phase 3 SQLite chunk store: {get_chunks_db_path(self.project_path)}"
                )
        except Exception as _cs_err:
            logger.warning(f"SQLite chunk store init failed: {_cs_err}")

        # ─── IndexStatusReporter
        from src.core.indexing.index_status import IndexStatusReporter
        self._status_reporter = IndexStatusReporter(
            table=self.table,
            project_path=self.project_path,
            file_guard=self.file_guard,
            watchdog_callback=self.watchdog_status,
            table_write_lock=self._table_write_lock,
            # Reindex fast-fail (инцидент 2026-08-25): get_status() обязан
            # вернуть кэш мгновенно, пока begin_write() держит _write_lock
            # весь reindex — иначе event loop замерзает на минуты.
            reindex_check=lambda: bool(
                getattr(self, "db_manager", None)
                and callable(getattr(self.db_manager, "is_reindexing", None))
                and self.db_manager.is_reindexing() is True
            ),
            chunk_store=self._chunk_store,
        )
        self._cached_total_chunks = self._status_reporter._cached_total_chunks
        self._cached_unique_files = self._status_reporter._cached_unique_files

        # ─── LanceDBWriter
        from src.core.indexing.db_writer import LanceDBWriter

        self._db_writer = LanceDBWriter(
            table=self.table,
            table_write_lock=self._table_write_lock,
            index_lock=self._index_lock,
            embedder=self.embedder,
            db_manager=self.db_manager,  # INC-6C62: физическое пересоздание таблицы
            chunk_store=self._chunk_store,
        )
        # Регистрируем callback для синхронизации таблицы при пересоздании
        self._db_writer.set_on_recreate_callback(self._sync_table_ref)

        # db_manager тоже обязан синхронизировать table-ссылки: switch_db
        # (fresh-path fallback при залоченных файлах, switch_project) и
        # reset_connection вызывают _on_recreate — без регистрации writer/runner/
        # freshness продолжают смотреть на старую удалённую таблицу
        # (stale ghost table, AGENT_DIARY 2026-08-02 00:26).
        self.db_manager.set_on_recreate_callback(self._sync_table_ref)

        # ─── FreshnessChecker
        from src.config.settings import get_config
        from src.core.indexing.freshness import FreshnessChecker
        self._freshness_checker = FreshnessChecker(
            table=self.table,
            file_guard=self.file_guard,
            index_single_file=self._index_single_file,
            calculate_file_hash=self._calculate_file_hash,
            interval_sec=get_config().performance.freshness_interval_sec,
            is_reindexing=self.db_manager.is_reindexing,
            chunk_store=self._chunk_store,
        )

        # ─── Chunk Summarizer ───────────────────────────────
        self.enable_summaries = enable_summaries
        self.summarizer = None
        if enable_summaries:
            cache_dir = db_path.parent / "summaries_cache"
            self.summarizer = ChunkSummarizer(embedder=embedder, cache_dir=cache_dir)

        # ─── FileMoveManager
        from src.core.indexing.file_move_manager import FileMoveManager
        self._file_move_manager = FileMoveManager(
            table=self.table,
            searcher=self.searcher,
            table_write_lock=self._table_write_lock,
        )

        # ─── IndexProjectRunner
        from src.core.indexing.index_project_runner import IndexProjectRunner
        self._project_runner = IndexProjectRunner(
            parse_file_only=self._parse_file_only,
            write_file_records=self._write_file_records,
            embedder=self.embedder,
            file_guard=self.file_guard,
            searcher=self.searcher,
            table=self.table,
            path_manager=self.path_manager,
            project_path=self.project_path,
            notification_broker=self._notification_broker,
            summarizer=self.summarizer,
            last_reported_progress=self._last_reported_progress,
            db_manager=self.db_manager,
            db_writer=self._db_writer,
        )

        # ─── Load SymbolIndex from disk ─────────────────────
        try:
            if self._index_guard.load_symbol_index(self._symbol_index):
                logger.info(f"SymbolIndex: {self._symbol_index.get_symbol_count()} symbols")
        except Exception as _e:
            logger.debug(f"SymbolIndex load skipped: {_e}")
    def watchdog_heartbeat(self, label: str = ""):
        self._watchdog.heartbeat(label)

    def watchdog_status(self) -> dict:
        return self._watchdog.status()

    def set_searcher(self, searcher) -> None:
        """Ленивая инжекция Searcher (см. INC-53EC / REFC-05).

        Документированная альтернатива прямому присваиванию
        `indexer.searcher = ...` — не нарушает инкапсуляцию.
        Идемпотентен: повторный вызов заменяет ссылку.
        """
        self.searcher = searcher

    def _sync_table_ref(self, new_table) -> None:
        """Синхронизирует self.table во всех компонентах после пересоздания таблицы.

        Вызывается из LanceDBWriter._safe_recreate_table() через callback.
        Обновляет table в:
        - Indexer.table
        - Indexer._db_writer.table (уже обновлён в _safe_recreate_table)
        - Indexer._status_reporter.table
        - Indexer._freshness_checker.table
        - Indexer._file_move_manager.table
        - Indexer._project_runner.table
        """
        self.table = new_table
        if hasattr(self, '_status_reporter') and self._status_reporter is not None:
            self._status_reporter.table = new_table
            self._status_reporter.reset_cache()
        if hasattr(self, '_freshness_checker') and self._freshness_checker is not None:
            self._freshness_checker.table = new_table
        if hasattr(self, '_file_move_manager') and self._file_move_manager is not None:
            self._file_move_manager.table = new_table
        if hasattr(self, '_project_runner') and self._project_runner is not None:
            self._project_runner.table = new_table
            # Also sync the runner's internal db_writer
            if hasattr(self._project_runner, '_db_writer') and self._project_runner._db_writer is not None:
                self._project_runner._db_writer.table = new_table
        logger.info("🔄 Table reference synced across all components")

    # ══════════════════════════════════════════════════════════
        # Async LanceDB API (delegated to LanceDBManager)
    async def _ensure_async_table(self):
        return await self.db_manager.ensure_async_table()

    async def to_pandas_async(self):
        return await self.db_manager.to_pandas_async()

    async def count_rows_async(self) -> int:
        return await self.db_manager.count_rows_async()

    async def close_async(self) -> None:
        await self.db_manager.close_async()

    def _warmup_status(self) -> None:
        self.db_manager._warmup_cache()
        self._cached_total_chunks = self.db_manager._cached_total_chunks
        self._cached_unique_files = self.db_manager._cached_unique_files

    def switch_project(self, project_path: Path) -> None:
        self.project_path = project_path
        new_db_path = _generate_unique_db_path(project_path)
        self.db_manager.switch_db(new_db_path)
        self.db = self.db_manager.db
        self.table = self.db_manager.table
        self._cached_total_chunks = self.db_manager._cached_total_chunks
        self._cached_unique_files = self.db_manager._cached_unique_files
        self._needs_full_reindex = self.db_manager._needs_full_reindex
        self._index_guard = self.db_manager._index_guard
    def _calculate_file_hash(self, safe_path: Path) -> str:
        """Вычисляет хэш файла для отслеживания изменений (SHA256)."""
        hasher = hashlib.sha256()
        with open(str(safe_path), "rb") as f:
            while chunk := f.read(8192):
                hasher.update(chunk)
        return hasher.hexdigest()

    def get_status(self) -> Dict[str, Any]:
        """Делегировано IndexStatusReporter."""
        return self._status_reporter.get_status()

    def _write_file_records(
        self,
        parsed: Dict,
        embeddings: List[List[float]],
    ) -> bool:
        """Запись результатов эмбеддинга в LanceDB (делегировано LanceDBWriter)."""
        rel_path_str = parsed["rel_path"]
        records = self._db_writer.write_records(
            parsed=parsed,
            embeddings=embeddings,
            summarizer=self.summarizer,
            enable_summaries=self.enable_summaries,
            parser=self.parser,
        )
        if not records:
            return False

        # Синхронизация кэша
        with self._index_lock:
            self._cached_total_chunks += len(records)
            self._cached_unique_files.add(rel_path_str)

        # Сохраняем SymbolIndex на диск
        try:
            self._index_guard.save_symbol_index(self._symbol_index)
        except Exception as _e:
            logger.warning("exception", exc_info=True)
            pass

        logger.info(f"Записано в БД: {rel_path_str} ({len(records)} чанков)")
        return True

    def _write_text_file_records(self, parsed: Dict) -> bool:
        """Phase 3: write text-only chunks to the SQLite store (no LanceDB)."""
        rel_path_str = parsed["rel_path"]
        records = self._db_writer.write_text_records(parsed)
        if not records:
            return False
        with self._index_lock:
            self._cached_total_chunks += len(records)
            self._cached_unique_files.add(rel_path_str)
        try:
            self._index_guard.save_symbol_index(self._symbol_index)
        except Exception:
            pass
        logger.info(f"Записано в SQLite: {rel_path_str} ({len(records)} чанков)")
        return True

    def _parse_file_only(
        self,
        full_path: Path,
        rel_path_str: str,
        source: str = "filesystem",
        known_hashes: Optional[Dict[str, str]] = None,
    ) -> Optional[Dict]:
        """Только парсинг файла (без эмбеддинга и записи в БД).

        Делегирует чтение и AST-чанкинг в IndexParser, затем
        добавляет LanceDB-специфичные поля и обновляет SymbolIndex.

        Returns:
            Dict с данными чанков или None если файл не изменился.
        """
        # Normalise to POSIX. Full reindex used to write "\" while hot-reload
        # wrote "/", so the SAME file produced TWO rows (known_hashes miss ->
        # re-add on every incremental pass -> ~2x index bloat, 2026-09-25).
        from src.core.relpath import normalize_rel_path

        rel_path_str = normalize_rel_path(rel_path_str)
        try:
            # 1. Получаем existing_hash (из bulk-кэша или через self.table)
            existing_hash = None
            if known_hashes is not None:
                existing_hash = known_hashes.get(rel_path_str)
            elif self._chunk_store is not None:
                try:
                    existing_hash = self._chunk_store.file_hash(rel_path_str)
                except Exception as _cs_err:
                    logger.debug(
                        f"_parse_file_only: SQLite hash check failed: {_cs_err}"
                    )
            else:
                try:
                    if self.table is not None:
                        escaped_path = self._escape_file_path_for_lance(rel_path_str)
                        # P1-3 audit: чтение под _table_write_lock (RLock —
                        # reset_connection ниже reentrant).
                        with self._table_write_lock:
                            existing_df = (
                                self.table.search()
                                .where(f"file_path = '{escaped_path}'", prefilter=True)
                                .limit(1)
                                .to_pandas()
                            )
                            if not existing_df.empty:
                                existing_hash = str(existing_df["file_hash"].iloc[0])
                except Exception as _e:
                    err_str = str(_e).lower()
                    if "not found" in err_str or "lanceerror" in err_str:
                        # Таблица повреждена (reindex в процессе) — self-heal
                        logger.warning(
                            "_parse_file_only: таблица повреждена, "
                            "reset_connection и повторная попытка"
                        )
                        try:
                            if hasattr(self, "db_manager") and self.db_manager is not None:
                                self.db_manager.reset_connection()
                                self.table = self.db_manager.table
                                existing_df = (
                                    self.table.search()
                                    .where(f"file_path = '{escaped_path}'", prefilter=True)
                                    .limit(1)
                                    .to_pandas()
                                )
                                if not existing_df.empty:
                                    existing_hash = str(existing_df["file_hash"].iloc[0])
                        except Exception as _e2:
                            logger.debug(f"_parse_file_only retry failed: {_e2}")
                            pass
                    else:
                        logger.warning("exception", exc_info=True)
                        pass

            # 2. Чистый парсинг через IndexParser
            parsed = self._index_parser.parse_file(
                full_path=full_path,
                rel_path_str=rel_path_str,
                source=source,
                existing_hash=existing_hash,
            )
            if parsed is None:
                return None

            # Incremental Hot-Reload: stat-метаданные для stat-first сверки.
            try:
                _st = full_path.stat()
                parsed["file_mtime_ns"] = int(_st.st_mtime_ns)
                parsed["file_size"] = int(_st.st_size)
            except OSError:
                parsed["file_mtime_ns"] = 0
                parsed["file_size"] = 0

            # 3. LanceDB-специфичное экранирование пути
            parsed["escaped_path"] = self._escape_file_path_for_lance(rel_path_str)

            # 4. Обновление SymbolIndex
            if self.parser is not None:
                try:
                    # Вся graph-запись файла (remove + add_*) — ОДНА транзакция
                    # (E18, 2026-09-25): per-row named-mutex + BEGIN/commit давал
                    # 142 ent/s; батч — ~67k. PropertyGraph.batch() открывает tx
                    # один раз, add_node/add_edge/delete_node её переиспользуют.
                    _pg = getattr(self._symbol_index, "graph", None)
                    _sym_ctx = (
                        _pg.batch() if _pg is not None else contextlib.nullcontext()
                    )
                    with _sym_ctx:
                        # Очистка PropertyGraph
                        if _pg is not None:
                            self._symbol_index.remove_file(str(full_path))

                        # AST-символы из кэша IndexParser (без повторного парсинга)
                        _ast_chunks, symbols = parsed.get("_ast_symbols", (None, None))
                        if symbols:
                            with self._symbol_index_lock:
                                self._symbol_index.add_definitions(str(full_path), symbols)
                            calls = self.parser.extract_calls(full_path)
                            if calls:
                                with self._symbol_index_lock:
                                    self._symbol_index.add_references(str(full_path), calls)
                            assignments = self.parser.extract_assignments(full_path)
                            if assignments:
                                with self._symbol_index_lock:
                                    self._symbol_index.add_assignments(str(full_path), assignments)
                            imports = self.parser.extract_imports(full_path)
                            if imports:
                                with self._symbol_index_lock:
                                    self._symbol_index.add_imports(str(full_path), imports)
                            # DECORATES/OVERRIDES (PropertyGraph-only, legacy SymbolIndex не имеет)
                            if hasattr(self._symbol_index, "add_decorators"):
                                decorators = self.parser.extract_decorators(full_path)
                                if decorators:
                                    with self._symbol_index_lock:
                                        self._symbol_index.add_decorators(str(full_path), decorators)
                                overrides = self.parser.extract_overrides(full_path)
                                if overrides:
                                    with self._symbol_index_lock:
                                        self._symbol_index.add_overrides(str(full_path), overrides)
                except Exception as sym_err:
                    logger.warning(f"SymbolIndex update failed for {rel_path_str}: {sym_err}")

            return parsed

        except Exception as e:
            logger.warning(f"⚠️ Ошибка парсинга {rel_path_str}: {e}")
            return None

    def remove_file_from_index(self, rel_path_str: str) -> Optional[bool]:
        """Убирает файл из всех слоёв индекса (P1-2, аудит 2026-12-03).

        Returns:
            ``True`` — удалён из всех слоёв; ``False`` — записи не было,
            удалять нечего; ``None`` — удалён частично (слой упал, см. лог).

        Guard: живой файл не удаляется. Red-team 2026-12-03 (D3): файл может
        быть пересоздан между `exists()` в туле и вызовом; удалять чанки живого
        файла нельзя.
        """
        try:
            if (self.project_path / rel_path_str).exists():
                logger.warning(
                    f"remove_file_from_index refused: file exists on disk: {rel_path_str}"
                )
                return False
        except OSError:
            pass
        try:
            self.db_manager.ensure_write_permission(wait=False)
        except Exception as exc:  # noqa: BLE001 — read-only не пишет и тут
            logger.warning(
                f"remove_file_from_index refused (read-only): {rel_path_str}: {exc}"
            )
            return False

        removed = False
        failures: list[str] = []
        if self._chunk_store is not None:
            try:
                removed = self._chunk_store.delete_file(rel_path_str) > 0 or removed
            except Exception as exc:  # noqa: BLE001
                failures.append(f"chunk_store:{exc}")
        try:
            with self._table_write_lock:
                if self.delete_file(rel_path_str):
                    removed = True
        except Exception as exc:  # noqa: BLE001
            failures.append(f"lance:{exc}")
        try:
            if self.searcher is not None and hasattr(self.searcher, "remove_from_fts5"):
                self.searcher.remove_from_fts5(rel_path_str)
        except Exception as exc:  # noqa: BLE001
            failures.append(f"fts5:{exc}")
        try:
            if self._symbol_index is not None and hasattr(self._symbol_index, "remove_file"):
                self._symbol_index.remove_file(str(self.project_path / rel_path_str))
        except Exception as exc:  # noqa: BLE001
            failures.append(f"symbols:{exc}")
        if self.searcher is not None and hasattr(self.searcher, "invalidate_cache"):
            try:
                self.searcher.invalidate_cache()
            except Exception:  # noqa: BLE001
                pass
        if failures:
            # Ревью 2026-12-03: нельзя отвечать «удалён», если слой упал.
            logger.warning(
                f"remove_file_from_index partial: {rel_path_str} failures={failures}"
            )
            return None
        logger.info(f"🗑️ remove_file_from_index: {rel_path_str} (removed={removed})")
        return removed

    def _sync_fts5_for_file(self, rel_path_str: str, parsed: dict) -> None:
        """Синхронизирует FTS5 для одного файла: удалить старое, затем добавить.

        Ревью 2026-12-03 (major): добавлять новые чанки после неудачного
        удаления нельзя — это дубли. Сбой уходит наверх, вызывающий логирует
        WARNING и не считает файл полностью синхронизированным.
        """
        if self.searcher is None or not hasattr(
            self.searcher, "incremental_update_fts5"
        ):
            return
        if hasattr(self.searcher, "remove_from_fts5"):
            try:
                self.searcher.remove_from_fts5(rel_path_str)
            except Exception as _fts5_rm_err:
                raise RuntimeError(
                    f"FTS5 remove failed for {rel_path_str}: {_fts5_rm_err}"
                ) from _fts5_rm_err
        fts5_chunks = self._build_fts5_chunks_from_parsed(rel_path_str, parsed)
        if fts5_chunks:
            self.searcher.incremental_update_fts5(fts5_chunks)

    def _index_single_file(
        self,
        full_path: Path,
        rel_path_str: str,
        content: Optional[str] = None,
        source: str = "filesystem",
    ) -> bool:
        """Индексирует один файл: проверка хэша -> IndexPipeline -> запись."""
        # P0-1 (аудит 2026-12-03): запись без PID-lock запрещена. Процесс,
        # стартовавший read-only, раньше писал сюда и портил общий индекс.
        _dbm = getattr(self, "db_manager", None)
        if _dbm is not None:
            try:
                _dbm.ensure_write_permission(wait=False)
            except Exception as _ro_err:  # noqa: BLE001 — отказ, не падение
                logger.warning(
                    f"index_single_file skipped (read-only): {rel_path_str}: {_ro_err}"
                )
                return False
        try:
            safe_read_path = self.path_manager.get_safe_path(full_path)
            if content is None:
                with open(str(safe_read_path), "rb") as f:
                    raw_data = f.read()
                content = raw_data.decode("utf-8", errors="replace")

            current_hash = hashlib.sha256(content.encode("utf-8")).hexdigest()
            escaped_path = self._escape_file_path_for_lance(rel_path_str)

            # Проверка хэша — файл не изменился?
            # P1-3 audit: чтение self.table под _table_write_lock, чтобы не
            # поймать stale reference при параллельном reset_connection().
            existing_hash = None
            if self._chunk_store is not None:
                try:
                    existing_hash = self._chunk_store.file_hash(rel_path_str)
                except Exception as _cs_err:
                    logger.debug(f"SQLite hash check failed for {rel_path_str}: {_cs_err}")
            else:
                try:
                    with self._table_write_lock:
                        existing_df = (
                            self.table.search()
                            .where(f"file_path = '{escaped_path}'", prefilter=True)
                            .limit(1)
                            .to_pandas()
                        )
                        if not existing_df.empty:
                            existing_hash = str(existing_df["file_hash"].iloc[0])
                except Exception as _cache_err:
                    logger.debug(f"Chunk cache check failed for {rel_path_str}: {_cache_err}")

            if existing_hash == current_hash:
                return False  # Файл не изменился, пропускаем

            # Incremental Hot-Reload (Фаза 1): перед записью нового содержимого
            # убираем СТАРОЕ содержимое файла из SymbolIndex/PropertyGraph,
            # чтобы hot-reload не накапливал устаревшие узлы/рёбра.
            try:
                if hasattr(self._symbol_index, "remove_file"):
                    self._symbol_index.remove_file(str(full_path))
            except Exception as _sym_err:
                logger.debug(f"SymbolIndex remove_file failed for {rel_path_str}: {_sym_err}")

            # ─── IndexPipeline: парсинг -> эмбеддинг ────────
            parsed = self._pipeline.process_file(
                rel_path_str=rel_path_str,
                full_path=full_path,
                content=content,
                current_hash=current_hash,
                source=source,
            )
            if parsed is None:
                return False

            # Phase 3: vector-free path — write text chunks to SQLite only.
            if parsed.get("skip_vectors"):
                if not self._write_text_file_records(parsed):
                    return False
                if self.searcher is not None and hasattr(self.searcher, "invalidate_cache"):
                    self.searcher.invalidate_cache()
                return True

            # ─── Delete old + Write new ──────────────────────
            # Сначала удаляем старые записи, потом добавляем новые.
            # Такой порядок гарантирует, что файл не пропадёт из индекса
            # при таймауте между delete и add (INC-TIMEOUT-FIX v3.1).
            with self._table_write_lock:
                self.table.delete(f"file_path = '{escaped_path}'")
                self._write_file_records(parsed, parsed["embeddings"])

            # LOGIC-5: инвалидируем кэш поиска сразу после записи
            # (TTL 30с слишком долго — stale-результаты после правки файла).
            if self.searcher is not None and hasattr(self.searcher, "invalidate_cache"):
                self.searcher.invalidate_cache()

            # ─── FTS5 incremental sync (А: не рассинхронизироваться с LanceDB) ───
            # Только если FTS5 уже построен (иначе lazy-rebuild при поиске).
            if self.searcher is not None and hasattr(self.searcher, "incremental_update_fts5"):
                try:
                    self._sync_fts5_for_file(rel_path_str, parsed)
                except Exception as _fts5_err:
                    logger.warning(f"FTS5 sync partial for {rel_path_str}: {_fts5_err}")

            import gc
            # Collect garbage only periodically (every 50 files) to avoid
            # performance hit from 1000+ gc.collect() calls during large indexing.
            # Full GC runs automatically via index_project_runner after embedding.
            if not hasattr(self, '_gc_counter'):
                self._gc_counter = 0
            self._gc_counter += 1
            if self._gc_counter % 50 == 0:
                gc.collect()
            return True

        except Exception as e:
            logger.error(f"Index failed for {rel_path_str}: {e}")
            return False

    def _build_fts5_chunks_from_parsed(
        self, rel_path_str: str, parsed: dict
    ) -> List[dict]:
        """Собирает FTS5-совместимые чанки из результата IndexPipeline.process_file.

        FTS5 ожидает: file_path, chunk_index, text, symbol_name, symbol_kind,
        docstring, layer. symbol_name/kind/docstring извлекаются из текста
        теми же хелперами, что и в FTS5Mixin._build_fts5_index.
        """
        from src.core.search.fts5_mixin import FTS5Mixin

        texts = parsed.get("chunk_texts", [])
        metas = parsed.get("chunk_metadatas", [])
        chunks = []
        for i, text in enumerate(texts):
            meta = metas[i] if i < len(metas) else {}
            symbol_name, symbol_kind = FTS5Mixin._extract_symbol_from_text(text)
            docstring = FTS5Mixin._extract_docstring(text)
            chunks.append({
                "file_path": rel_path_str,
                "chunk_index": i,
                "text": text,
                "symbol_name": symbol_name,
                "symbol_kind": symbol_kind,
                "docstring": docstring,
                "layer": meta.get("layer", ""),
            })
        return chunks

    def move_chunks_metadata(self, old_path: str, new_path: str) -> int:
        """P0 Meta-patching: update file_path in LanceDB WITHOUT re-embedding.

        Extracts old chunks, changes file_path metadata, re-inserts same vectors.
        Returns count of affected chunks for BM25 sync.

        Args:
            old_path: Old relative file path
            new_path: New relative file path

        Returns:
            Number of chunks moved
        """
        # Sanitize paths for LanceDB SQL filter
        safe_old = IndexerTableMixin._escape_sql_value(old_path.replace(chr(92), "/"))
        safe_new = IndexerTableMixin._escape_sql_value(new_path.replace(chr(92), "/"))

        if safe_old == safe_new:
            return 0

        try:
            # P1-5 audit: read→delete→add сериализуется через _table_write_lock
            # (RLock — read и write секции используют один lock). Это исключает
            # «чтение чужого половинчатого состояния» и stale table reference.
            with self._table_write_lock:
                # 1. Read old chunks with vectors and metadata
                old_df = self.table.search().where(f"file_path = '{safe_old}'").limit(10000).to_pandas()

                if old_df.empty:
                    logger.debug(f"move_chunks_metadata: no chunks found for {old_path}")
                    return 0

                count = len(old_df)

                # 2. Delete old entries from vector index
                self.table.delete(f"file_path = '{safe_old}'")

                # 3. Mutate metadata
                old_df['file_path'] = safe_new
                old_df['module_name'] = self._infer_module_name(new_path)
                old_df['layer'] = self._infer_layer(new_path)
                old_df['indexed_at'] = datetime.now().isoformat()

                # 4. Re-insert same vectors with new metadata
                self.table.add(old_df.to_dict('records'))

            # 5. Invalidate cache
            self._cached_total_chunks = None
            self._cached_unique_files.discard(old_path)

            logger.info(f"\u267b\ufe0f Meta-patched {count} chunks: {old_path} \u2192 {new_path}")
            return count

        except Exception as e:
            logger.error(f"move_chunks_metadata failed: {old_path} \u2192 {new_path}: {e}")
            return 0

    def apply_file_move(self, old_path: str, new_path: str) -> dict:
        """Coordinate file rename across all index layers.

        Instead of notify_change (which triggers full reindex),
        this does fast meta-patching in all layers.

        Args:
            old_path: Old relative file path
            new_path: New relative file path

        Returns:
            Dict with status, chunks_moved, symbol_updates
        """
        results = {"status": "ok", "chunks_moved": 0, "symbol_updates": 0, "bm25": "invalidated"}

        # 1. LanceDB meta-patching
        chunks = self.move_chunks_metadata(old_path, new_path)
        results["chunks_moved"] = chunks

        # 2. SymbolIndex remap
        try:
            symbol_updates = self._symbol_index.remap_file(old_path, new_path)
            results["symbol_updates"] = symbol_updates
        except Exception as e:
            logger.warning(f"SymbolIndex remap failed: {e}")
            results["symbol_updates"] = -1

        # 3. BM25 invalidation (next search will rebuild from LanceDB)
        if self.searcher is not None and hasattr(self.searcher, '_reset_bm25'):
            try:
                self.searcher._reset_bm25()
                results["bm25"] = "invalidated"
            except Exception as e:
                logger.debug(f"BM25 reset failed: {e}")

        # 4. FTS5: удаляем старый путь (FTS5 перестроится lazy при поиске,
        # т.к. move_chunks_metadata меняет file_path в LanceDB — source of truth)
        if self.searcher is not None and hasattr(self.searcher, 'remove_from_fts5'):
            try:
                self.searcher.remove_from_fts5(old_path)
                results["fts5"] = "old_path_removed"
            except Exception as e:
                # Red-team 2026-12-03: сбой FTS5 при move оставлял старый путь
                # в индексе, а сообщение об успехе — нет. Фиксируем явно.
                logger.warning(f"FTS5 remove failed on move: {e}")
                results["fts5"] = f"old_path_stale: {e}"

        # 5. Notify file guard
        try:
            if hasattr(self.file_guard, 'notify_file_renamed'):
                self.file_guard.notify_file_renamed(old_path, new_path)
        except Exception as _e:
            logger.warning("exception", exc_info=True)
            pass
        return results

    def _infer_module_name(self, file_path: str) -> str:
        """Infer Python module name from relative file path.

        E.g., 'src/core/indexer.py' \u2192 'core.indexer'
        """
        p = Path(file_path.replace("\\", "/"))
        stem = p.stem
        parts = p.parts
        # Find package root (src/, app/, lib/, or first meaningful dir)
        skip_dirs = {"src", "app", "lib"}
        module_parts = []
        in_package = False
        for part in parts[:-1]:  # exclude filename
            if not in_package:
                if part in skip_dirs:
                    in_package = True
                continue
            module_parts.append(part)
        module_parts.append(stem)
        return ".".join(module_parts)

    def _infer_layer(self, file_path: str) -> str:
        """Infer architectural layer from file path.

        E.g., 'src/core/foo.py' \u2192 'core', 'src/mcp/tools/bar.py' \u2192 'mcp_tools'
        """
        parts = file_path.replace("\\", "/").split("/")
        if "core" in parts:
            return "core"
        if "mcp" in parts:
            if "tools" in parts:
                return "mcp_tools"
            return "mcp"
        if "tests" in parts:
            return "tests"
        if "utils" in parts:
            return "utils"
        if "docs" in parts:
            return "docs"
        return "root"

    def verify_index_freshness(self, project_path: Path) -> int:
        """Быстрая проверка: переиндексирует только файлы с изменившимся hash."""
        return self._freshness_checker.verify(project_path)

    def _safe_recreate_table(self):
        """Fallback: пересоздать таблицу физически (INC-6C62).

        drop_table+create_table наследует цепочку версий старой таблицы
        со ссылками на мёртвые фрагменты — делегируем физическую очистку
        (close → gc → rmtree → reconnect) в LanceDBManager.
        """
        if getattr(self, "db_manager", None) is not None:
            return self.db_manager.recreate_table_physical()
        try:
            schema = self.table.schema
            self.db.drop_table("codebase_chunks")
            self.table = self.db.create_table("codebase_chunks", schema=schema)
            return True
        except Exception as e:
            logger.error(f"Table recreation failed: {e}")
            return False

    def index_project(
        self,
        project_path: Path,
        progress_callback: Optional[Callable] = None,
        phase_callback: Optional[Callable] = None,
        force_rebuild: bool = False,
    ) -> int:
        """Полная индексация проекта (делегировано IndexProjectRunner)."""
        # P0-1 (аудит 2026-12-03, B1 ревью): полная индексация пишет в тот же
        # SQLite/FTS/graph store, что и одиночный файл. Без PID-lock второй
        # (read-only) сервер индексировал и прунил общий индекс.
        self.db_manager.ensure_write_permission(wait=False)

        # Phase 3: vector reindex запрещён (dense_off=true), но ПУСТОЙ индекс
        # обязан наполняться текстом — иначе гейт готовности вечно «empty» и
        # все инструменты блокируются (инцидент 2026-11-07: 7 314 чанков в
        # chunks.db при total_chunks=0). Текстовая индексация: чанки -> SQLite/
        # FTS5 + AST-граф, без эмбеддингов.
        #
        # ВАЖНО: try оборачивает ТОЛЬКО чтение конфига. Раньше он оборачивал и
        # сам text-only прогон: любая ошибка внутри (например, «unable to open
        # database file») глушилась, и код молча уходил в dense-конвейер,
        # которому нужен эмбеддер. С выключенным эмбеддером это давало
        # «reindexing» и 0 чанков вместо настоящей ошибки (аудит engraphis,
        # репро 2026-11-17: 5 файлов → RuntimeError: Embedder returned 0
        # vectors). Ошибка text-only обязана дойти до вызывающего.
        try:
            from src.config.settings import get_config as _get_cfg

            _dense_off = bool(getattr(_get_cfg().search, "dense_off", False))
        except Exception as _cfg_err:  # noqa: BLE001 — без конфига считаем dense
            logger.debug(f"dense_off guard failed: {_cfg_err}")
            _dense_off = False

        if _dense_off:
            logger.info(
                "Phase 3: dense_off=true → text-only full index "
                "(no embeddings; chunks + graph only)."
            )
            return self._index_text_only_project(
                project_path,
                progress_callback,
                phase_callback,
                force_rebuild=force_rebuild,
            )

        res = self._project_runner.run(
            project_path=project_path,
            progress_callback=progress_callback,
            phase_callback=phase_callback,
            watchdog_heartbeat=self.watchdog_heartbeat,
            prune_deleted_files=self.prune_deleted_files,
            get_status=self.get_status,
            save_symbol_index=lambda: self._index_guard.save_symbol_index(self._symbol_index),
        )
        # Run Symbol Resolution Pass
        if self._symbol_index and hasattr(self._symbol_index, "graph"):
            from src.core.search.graph_resolver import GraphSymbolResolver
            resolved = GraphSymbolResolver.resolve_all(self._symbol_index.graph)
            logger.info(f"[index_project] GraphSymbolResolver resolved {resolved} nodes.")
            # Record freshness stamp (issue #21/#22, commit B): the HEAD this
            # index was built on. Written ONLY on a full successful completion
            # (control reached the final resolve pass without an early exit),
            # so a build_head in meta means "built on this exact HEAD".
            # read-time uses evaluate_freshness() + resolve_head_dirty().
            from src.core.intelligence.verify_on_read import resolve_head_dirty
            try:
                fresh = resolve_head_dirty(project_path)
                if fresh is not None:
                    head, _dirty = fresh
                    self._symbol_index.graph.set_meta("build_head", head)
                    logger.info(f"[index_project] build_head recorded: {head[:8]}")
            except Exception as exc:
                logger.warning("[index_project] build_head record skipped: %s", exc)
        return res

    def _index_text_only_project(
        self,
        project_path: Path,
        progress_callback: Optional[Callable] = None,
        phase_callback: Optional[Callable] = None,
        force_rebuild: bool = False,
    ) -> int:
        """Phase 3: полная индексация без эмбеддингов (SQLite/FTS5 + AST-граф).

        Вызывается из index_project(), когда dense_off=true. Возвращает число
        файлов, у которых записаны чанки. Инкрементальная индексация
        (notify_change) продолжает работать независимо.

        force_rebuild=True (mode='full') отключает hash-skip. Это же происходит
        автоматически, когда symbol-слой пуст: иначе свежий data-dir над уже
        проиндексированным проектом пропускал все файлы по hash из chunks.db и
        оставлял graph.db пустым при статусе job='completed' (F1, 2026-12-05).

        Прогресс: отдаётся в progress_callback(current, done, total, phase) —
        иначе UI висит на 10% весь прогон (наблюдение 2026-11-07).
        """
        from src.core.relpath import normalize_rel_path

        project_path = Path(project_path)

        # Сначала собираем список файлов: без total прогресс не посчитать.
        files: list[Path] = []
        for root, dirs, names in os.walk(str(project_path)):
            dirs[:] = [d for d in dirs if not self.file_guard.should_skip_dir(d)]
            for name in names:
                full_path = Path(root) / name
                if self.file_guard.should_skip_file(full_path):
                    continue
                files.append(full_path)
        total = len(files)

        # A full reindex request may arrive as an attribute (so indexers with
        # the two-argument index_project signature keep working) or as the
        # explicit argument. Consume it once.
        force_rebuild = bool(
            force_rebuild or getattr(self, "_force_text_rebuild", False)
        )
        try:
            self._force_text_rebuild = False
        except Exception:  # noqa: BLE001 — optional hint
            pass

        # F1: hash-skip is valid only when the symbol layer is already built.
        # With an empty graph, "unchanged chunks" means "symbols were never
        # parsed", so every file must be parsed again.
        _symbol_layer_empty = _symbol_layer_is_empty(
            getattr(self, "_symbol_index", None)
        )
        _force_parse = bool(force_rebuild or _symbol_layer_empty)
        if _force_parse:
            logger.info(
                "[text-index] symbol rebuild forced (full=%s, symbols_empty=%s): "
                "hash-skip disabled",
                force_rebuild,
                _symbol_layer_empty,
            )

        files_indexed = 0
        symbols_parsed = 0
        errors = 0
        from contextlib import nullcontext as _nullcontext
        seen: set[str] = set()
        t0 = time.perf_counter()

        def _report(current: str, done: int, phase: str) -> None:
            if progress_callback is None:
                return
            try:
                progress_callback(current, done, total, phase)
            except Exception as cb_err:  # noqa: BLE001 — прогресс не роняет индексацию
                logger.debug(f"[text-index] progress callback failed: {cb_err}")

        if phase_callback is not None:
            try:
                phase_callback("parsing")
            except Exception:  # noqa: BLE001
                pass

        for idx, full_path in enumerate(files, 1):
            try:
                from src.core.indexing.index_parser import decode_source_bytes

                content = decode_source_bytes(full_path.read_bytes())
            except OSError:
                continue
            if not content.strip():
                _report(str(full_path), idx, "parsing")
                continue
            try:
                rel = normalize_rel_path(full_path.relative_to(project_path))
            except ValueError:
                continue
            seen.add(rel)
            current_hash = hashlib.sha256(content.encode("utf-8")).hexdigest()

            # Инкрементальность Phase 3: файл с тем же содержимым не переписываем.
            # Без этой проверки полная индексация заново писала ВСЕ чанки на
            # каждом вызове (index_project дважды подряд → count=4, а не 0;
            # тест tests/test_integration.py::test_incremental_indexing).
            if self._chunk_store is not None and not _force_parse:
                try:
                    if self._chunk_store.file_hash(rel) == current_hash:
                        _report(rel, idx, "skipped")
                        continue
                except Exception as _hash_err:  # noqa: BLE001 — hash-чек не роняет прогон
                    logger.debug(f"[text-index] hash check failed for {rel}: {_hash_err}")

            try:
                # Граф писать пачкой: PropertyGraph.batch() держит одну
                # транзакцию вместо commit на каждый узел/ребро. Без него
                # полный индекс engraphis писал 214k записей по 288/с
                # (12.4 мин только на граф, 2026-11-17).
                _graph = getattr(self._symbol_index, "graph", None)
                _batch_ok = (
                    _graph is not None
                    and hasattr(_graph, "batch")
                    and os.environ.get("MSCODEBASE_GRAPH_BATCH", "1") != "0"
                )
                _ctx = _graph.batch() if _batch_ok else _nullcontext()
                with _ctx:
                    parsed = self._pipeline.process_file(
                        rel_path_str=rel,
                        full_path=full_path,
                        content=content,
                        current_hash=current_hash,
                    )
            except Exception as exc:  # noqa: BLE001 — один файл не роняет прогон
                errors += 1
                logger.debug(f"[text-index] parse error {rel}: {exc}")
                _report(rel, idx, "parsing")
                continue
            if parsed and parsed.get("skip_vectors"):
                # Postcondition evidence: definitions were actually parsed in
                # this run, so an empty graph after save is a failure, not an
                # honest docs-only corpus (red-team 2026-12-05, A2).
                try:
                    _ast = parsed.get("_ast_symbols")
                    if isinstance(_ast, tuple) and len(_ast) > 1 and _ast[1]:
                        symbols_parsed += len(_ast[1])
                except Exception:  # noqa: BLE001 — evidence is best-effort
                    pass
                records = self._db_writer.write_text_records(parsed)
                if records:
                    files_indexed += 1
                    # Кэш статуса: text-only писал в SQLite в обход
                    # `_write_text_file_records`, поэтому total_chunks мог
                    # оставаться нулём, пока чанки уже записаны.
                    with self._index_lock:
                        self._cached_total_chunks += len(records)
                        self._cached_unique_files.add(rel)
            if idx % 10 == 0:
                self.watchdog_heartbeat(f"text-index:{idx}/{total}")
            _report(rel, idx, "parsing")

        # Prune удалённых файлов: индекс не должен врать о несуществующем.
        if self._chunk_store is not None:
            try:
                existing = {
                    str(r.get("file_path") or "").replace("\\", "/")
                    for r in self._chunk_store.all_records()
                }
                stale = sorted(existing - seen)
                if stale:
                    self._chunk_store.delete_files(stale)
                    logger.info(f"[text-index] pruned {len(stale)} stale files")
            except Exception as exc:  # noqa: BLE001 — prune не роняет индексацию
                logger.warning(f"[text-index] prune failed: {exc}")

        # Символьный индекс: pipeline пополнил его в памяти, но text-only путь
        # никогда его не сохранял (это делал только `_write_text_file_records`).
        # Итог на реальном корне: 49 558 чанков и 0 узлов в graph.db →
        # get_symbol_info/impact_analysis/graph_query отвечали «not found».
        try:
            if not self._index_guard.save_symbol_index(self._symbol_index):
                logger.warning("[text-index] save_symbol_index вернул False")
        except Exception as _sym_err:  # noqa: BLE001 — индексация чанков важнее
            logger.warning(f"[text-index] save_symbol_index failed: {_sym_err}")

        # Postcondition: if definitions were parsed but the persisted symbol
        # layer is still empty, the job must fail — not report `completed`.
        if symbols_parsed and self._symbol_index is not None:
            try:
                _saved_symbols = self._symbol_index.get_symbol_count()
            except Exception:  # noqa: BLE001 — diagnostic must not mask the error
                _saved_symbols = -1
            if _saved_symbols == 0:
                raise RuntimeError(
                    f"text-index: parsed {symbols_parsed} definitions but the "
                    f"symbol layer is empty after save"
                )

        # Тихая катастрофа: если ни один файл не обработан, «done: 0 files» —
        # это не успех. Так выглядел баг с nullcontext (2026-11-17): job
        # рапортовал done, а индекс оставался пустым.
        if total and files_indexed == 0 and errors:
            raise RuntimeError(
                f"text-index: ни один файл не проиндексирован "
                f"({errors} ошибок из {total})"
            )

        logger.info(
            f"[text-index] done: {files_indexed} files, {errors} errors, "
            f"{time.perf_counter() - t0:.1f}s"
        )
        return files_indexed

    def index_file(
        self, full_path: Path, project_path: Path, content: Optional[str] = None
    ) -> bool:
        """Публичный метод для индексации одного файла (вызывается из LSP-сервера).

        Args:
            full_path: Абсолютный путь к файлу
            project_path: Корневая директория проекта
            content: Готовый текст файла из памяти LSP (didSave). Если None — читает с диска.

        Returns:
            True если файл был проиндексирован, False если пропущен
        """
        try:
            if not self.path_manager.is_safe_to_process(full_path):
                return False
            if self.file_guard.should_skip_file(full_path):
                return False

            from src.core.relpath import normalize_rel_path

            rel_path_str = normalize_rel_path(full_path.relative_to(project_path))
            return self._index_single_file(full_path, rel_path_str, content=content)
        except Exception as e:
            logger.error(f"[index_file] Ошибка индексации {full_path}: {e}")
            return False
