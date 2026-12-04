"""Identifiers extracted from a question must not be hashes or commit trailers.

E71, discovered by the external benchmark: a Gerrit `Change-Id` took the first
slot in `_identifiers`, the gate counted it as "0 occurrences", and every
sqlalchemy commit abstained (0/40 at hit@5).
"""

from __future__ import annotations

from src.mcp.tools.investigate_tool import (
    _df_cap,
    _drop_generic_identifiers,
    _identifiers,
)

GERRIT_MESSAGE = (
    "discard pooled connection when its close is interrupted\n\n"
    "Fixed issue where a task was cancelled while closing.\n\n"
    "Fixes: #13673\n"
    "Change-Id: Iaf8be4a9f4cc0f4435ae97ef8d961ce89375ffcc\n"
)


def test_gerrit_change_id_is_not_an_identifier():
    ids = _identifiers(GERRIT_MESSAGE)

    assert not any(len(i) >= 32 for i in ids), ids
    assert "Iaf8be4a9f4cc0f4435ae97ef8d961ce89375ffcc" not in ids


def test_commit_trailers_are_not_identifiers():
    ids = [i.lower() for i in _identifiers(GERRIT_MESSAGE)]

    for word in ("fixed", "fixes", "issue", "issues", "closes", "resolves"):
        assert word not in ids, ids


def test_a_real_method_name_still_survives():
    ids = _identifiers("where is _ConnectionRecord.__close defined")

    assert ids == ["_ConnectionRecord.__close"]


def test_close_is_still_an_identifier():
    # Left out of the stopword list on purpose: `close` is a real method name.
    assert "close" in _identifiers("where is close defined")


def test_a_plain_question_still_yields_its_identifier():
    assert _identifiers("where is get_progress_file defined") == ["get_progress_file"]


class _FakeStore:
    def __init__(self, counts, total=10000):
        self._counts = counts
        self._total = total

    def count(self):
        return self._total

    def document_frequency(self, term):
        return self._counts.get(term, 0)

    def search(self, query, limit=20):
        return [{}] * min(self._counts.get(query, 0), limit)


class _FakeSearcher:
    def __init__(self, counts):
        self._chunk_store = _FakeStore(counts)


def test_generic_word_is_dropped_when_a_rare_identifier_exists():
    """C5: `gate` (760 chunks) must not compete with `precommit` (2)."""
    ids = _identifiers("where is the precommit gate")

    kept = _drop_generic_identifiers(ids, _FakeSearcher({"precommit": 2, "gate": 760}))

    assert kept == ["precommit"]


def test_single_identifier_is_never_dropped():
    assert _drop_generic_identifiers(
        ["gate"], _FakeSearcher({"gate": 760})
    ) == ["gate"]


def test_all_generic_identifiers_keep_the_rarest():
    ids = ["gate", "hook"]

    kept = _drop_generic_identifiers(
        ids, _FakeSearcher({"gate": 760, "hook": 300})
    )

    assert kept == ["hook"]


def test_df_cap_pins_floor_percent_and_ceiling():
    """Direct values: a `return 120` mutant or a zero floor must go red."""
    assert _df_cap(_FakeStore({}, total=0)) == 20
    assert _df_cap(_FakeStore({}, total=1000)) == 20
    assert _df_cap(_FakeStore({}, total=5000)) == 100
    assert _df_cap(_FakeStore({}, total=10000)) == 120
    assert _df_cap(_FakeStore({}, total=100000)) == 120


def test_cap_floor_applies_to_a_small_corpus():
    """1000 chunks -> cap 20 (floor), not the 120 upper clamp."""
    searcher = _FakeSearcher({"rare": 10, "common": 21})
    searcher._chunk_store._total = 1000

    assert _drop_generic_identifiers(["rare", "common"], searcher) == ["rare"]


def test_cap_follows_two_percent_between_the_clamps():
    """5000 chunks -> cap 100: 99 is rare, 101 is generic."""
    searcher = _FakeSearcher({"rare": 99, "common": 101})
    searcher._chunk_store._total = 5000

    assert _drop_generic_identifiers(["rare", "common"], searcher) == ["rare"]


def test_cap_floor_when_store_count_is_unknown():
    searcher = _FakeSearcher({"rare": 10, "common": 21})
    searcher._chunk_store._total = 0

    assert _drop_generic_identifiers(["rare", "common"], searcher) == ["rare"]
