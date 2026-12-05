"""Reads must not create <project>/.mscodebase/chunks.db.

Status/search probes run for every workspace; creating the store there was an
implicit write into foreign projects (review 2026-12-05).
"""
from __future__ import annotations

from src.core.indexing.chunk_store import SQLiteChunkStore


def test_reads_do_not_create_the_database(tmp_path):
    path = tmp_path / ".mscodebase" / "chunks.db"
    store = SQLiteChunkStore(path)

    assert store.count() == 0
    assert store.files_count() == 0
    assert store.file_hash("a.py") is None
    assert store.indexed_state() == {"_has_stat": True, "_paths": {}}
    assert store.search("anything") == []
    assert store.document_frequency("anything") == 0
    # Review 2026-12-05: graph hydration reaches these four through
    # engine.py:1144/2299 and bm25.py:84 — they must stay read-only too.
    assert store.get_symbol_chunk("a.py", "X") is None
    assert store.get_file_head("a.py") is None
    assert store.get_chunk_near_line("a.py", 1) is None
    assert store.all_records() == []
    assert not path.exists(), "a read created the chunk database"
