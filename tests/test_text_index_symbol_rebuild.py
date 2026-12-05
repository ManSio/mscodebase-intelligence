"""F1: full text-only index must rebuild symbols when the graph is empty.

Repro (2026-12-05): a fresh MSCODEBASE_DATA_DIR over an existing project
``.mscodebase/chunks.db`` leaves ``graph.db`` empty. The hash-skip in
``_index_text_only_project`` then skips every file, so the symbol layer is
never rebuilt; the job still reports ``completed`` and get_symbol_info says
"not found".
"""
from __future__ import annotations

import hashlib
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from src.core.indexing.file_guard import FileGuard
from src.core.indexing.indexer import Indexer
from src.sources.local_fs import LocalFsSource


def _indexer(tmp_path: Path) -> Indexer:
    db = tmp_path / ".mscodebase" / "chunks.db"
    db.parent.mkdir(parents=True, exist_ok=True)
    embedder = MagicMock()
    embedder.embedding_dim = 768
    return Indexer(
        db,
        embedder,
        FileGuard(tmp_path),
        project_path=tmp_path,
        source=LocalFsSource(tmp_path),
    )


def _prepare(tmp_path: Path, indexer: Indexer, symbol_count: int) -> MagicMock:
    source = "def target():\n    return 1\n"
    # write_bytes: write_text translates \n to \r\n on Windows, so the stored
    # hash would never match and the hash-skip path would not be exercised.
    (tmp_path / "m.py").write_bytes(source.encode("utf-8"))
    content_hash = hashlib.sha256(source.encode("utf-8")).hexdigest()

    indexer._chunk_store = MagicMock()
    # The chunk store still has the file from the previous data dir: unchanged.
    indexer._chunk_store.file_hash.return_value = content_hash
    indexer._chunk_store.all_records.return_value = []
    indexer._pipeline = MagicMock()
    indexer._pipeline.process_file.return_value = {"skip_vectors": True}
    indexer._db_writer = MagicMock()
    indexer._db_writer.write_text_records.return_value = []
    indexer._index_guard = MagicMock()
    indexer._index_guard.save_symbol_index.return_value = True
    indexer._symbol_index = MagicMock()
    indexer._symbol_index.get_symbol_count.return_value = symbol_count
    indexer._symbol_index.graph.count_nodes.return_value = symbol_count
    return indexer._pipeline.process_file


def test_empty_graph_forces_parse_of_hash_unchanged_files(tmp_path, monkeypatch):
    """symbols=0 + existing chunks → hash-skip must be disabled."""
    monkeypatch.setenv("MSCODEBASE_DENSE_OFF", "true")
    indexer = _indexer(tmp_path)
    process_file = _prepare(tmp_path, indexer, symbol_count=0)

    indexer._index_text_only_project(tmp_path)

    assert process_file.called, (
        "empty graph must force a re-parse; hash-skip left symbols at 0"
    )


def test_non_empty_graph_keeps_hash_skip(tmp_path, monkeypatch):
    """symbols>0 → unchanged files are still skipped (no full rebuild cost)."""
    monkeypatch.setenv("MSCODEBASE_DENSE_OFF", "true")
    indexer = _indexer(tmp_path)
    process_file = _prepare(tmp_path, indexer, symbol_count=3)

    indexer._index_text_only_project(tmp_path)

    assert not process_file.called, (
        "a healthy symbol layer must keep incremental hash-skip"
    )


def test_explicit_force_rebuild_ignores_hash_skip(tmp_path, monkeypatch):
    """mode='full' asks for a rebuild even when symbols are already present."""
    monkeypatch.setenv("MSCODEBASE_DENSE_OFF", "true")
    indexer = _indexer(tmp_path)
    process_file = _prepare(tmp_path, indexer, symbol_count=3)

    indexer._index_text_only_project(tmp_path, force_rebuild=True)

    assert process_file.called, "explicit full reindex must re-parse"


def test_parsed_definitions_with_empty_saved_graph_is_an_error(tmp_path, monkeypatch):
    """A job must not report completed when definitions were parsed but lost."""
    monkeypatch.setenv("MSCODEBASE_DENSE_OFF", "true")
    indexer = _indexer(tmp_path)
    _prepare(tmp_path, indexer, symbol_count=0)
    indexer._pipeline.process_file.return_value = {
        "skip_vectors": True,
        "_ast_symbols": (None, [{"name": "target", "line": 1}]),
    }

    with pytest.raises(RuntimeError, match="definitions but the symbol layer is empty"):
        indexer._index_text_only_project(tmp_path)


def test_force_rebuild_still_prunes_deleted_files(tmp_path, monkeypatch):
    """A forced rebuild must not resurrect the prune-skip interaction."""
    monkeypatch.setenv("MSCODEBASE_DENSE_OFF", "true")
    indexer = _indexer(tmp_path)
    _prepare(tmp_path, indexer, symbol_count=0)
    indexer._chunk_store.all_records.return_value = [
        {"file_path": "deleted.py"},
        {"file_path": "m.py"},
    ]

    indexer._index_text_only_project(tmp_path)

    indexer._chunk_store.delete_files.assert_called_once_with(["deleted.py"])
