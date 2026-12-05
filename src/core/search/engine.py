import asyncio

# Shared executor for sync→async bridge (avoids per-call ThreadPoolExecutor + asyncio.run)
import concurrent.futures
import hashlib
import inspect
import json
import logging
import os
import re
import threading
import time
from collections import OrderedDict
from pathlib import PurePath
from typing import Any, Dict, List, Optional, Tuple

import httpx

from src.config.settings import (
    MAX_RERANKER_INPUT,
    get_config,
)
from src.core.indexing.indexer_table import IndexerTableMixin
from src.core.interfaces.searcher import ISearcher
from src.core.search.doc_paths import is_doc_path
from src.providers.reranker.multi_provider import MultiProviderReranker
from src.providers.reranker.search_result_reranker import SearchResultReranker
from src.utils.i18n import _

# ── Extracted sub-modules ──────────────────────────────────────
from .agentic_search import AgenticSearchMixin
from .bm25 import BM25Mixin
from .fts5_mixin import FTS5Mixin
from .ondemand_rerank import rerank_by_cosine, split_embed_inputs
from .scoring import (
    _apply_co_change_boost,
    apply_bucket_weights,
    apply_mmr_diversity,
    auto_detect_intent,
    reciprocal_rank_fusion,
    reciprocal_rank_fusion_3way,
)
from .token_savings import calculate_token_savings
from .trace import SearchTracer
from .utils import (
    _expand_query,
    _extract_key_terms,
    _extract_symbol_name,
    _filter_by_time,
    _tokenize,
)

_sync_executor = concurrent.futures.ThreadPoolExecutor(
    max_workers=2, thread_name_prefix="search_sync"
)

__all__ = [
    "Searcher",
]
logger = logging.getLogger(__name__)


def _cache_key(*parts: str) -> str:
    """Deterministic cache key via blake2b (stable across processes).

    hashlib.blake2b is faster than md5 and avoids PYTHONHASHSEED
    randomization that makes built-in hash() non-deterministic.
    """
    return hashlib.blake2b(":".join(parts).encode(), digest_size=8
    ).hexdigest()


# Идентификатор-запрос: одно слово snake_case/CamelCase (не фраза).
# Для таких запросов «get_db» точное совпадение имени — сильный сигнал,
# который обязан перевешивать семантический мусор dense-поиска
# (аудит Bot_snow BS-2/BS-4: точные хиты вытеснялись случайными чанками).
_IDENTIFIER_QUERY_RE = re.compile(
    r"^[A-Za-z_][A-Za-z0-9_]{1,63}(?:\.[A-Za-z_][A-Za-z0-9_]{0,63}){0,4}$"
)

# E33: non-code directories demoted in the fused pool (tests/docs/etc.).
_NON_CODE_PREFIXES = (
    "tests/",
    "test/",
    "docs/",
    "experiments/",
    "fixtures/",
)

# Вариант A (2026-08-17): doc-чанки не бустуются точным именем символа.
# KNOWN_ISSUES/docs/adr цитируют имена кода ("class PropagationEngine") и раньше
# получали тот же boost ×100, что и исходник — доки вытесняли сам код из топа
# при идентификатор-запросе (fast "PropagationEngine" → 5 doc + 1 code).
# C24: a token that looks like a code identifier, not an English hyphenated
# word. Strong evidence: `_`, `/`, `::`, a CLI flag, or a dotted name whose
# segments start with a letter (`engine.Searcher`, `config.yaml` — but not a
# version `v1.2.3`). A hyphen is weak: `real2-stress-0` has a letter-digit
# transition, while `state-of-the-art` / `background-color` are decided by the
# corpus (an exact occurrence in code keeps the code route).
_IDENT_DOTTED_RE = re.compile(
    r"^[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)+\.?$"
)
_IDENT_HYPHEN_CODE_RE = re.compile(r"[A-Za-z]\d|\d[A-Za-z]")
_IDENT_ABBREV = frozenset({"e.g.", "i.e.", "etc.", "vs.", "mr.", "dr.", "fig.", "no."})
# Only documentation-shaped names are exempted from the code route. A generic
# `.txt` (requirements, CMakeLists) or `src/config.md` stays a code lookup:
# docs-only search would otherwise be unable to return it.
_DOC_STEM = (
    r"(?:readme|changelog|contributing|security|license|known_issues|"
    r"agent_diary|agents)"
)
# A file name needs a documentation extension. A bare stem is a root doc only
# when it is conventionally all-caps (`README`, `LICENSE`): `License` or
# `Security` can be a real symbol, so they stay code lookups.
_DOC_NAME_RE = re.compile(rf"^{_DOC_STEM}\.(?:md|markdown|rst|txt)$", re.I)
_DOC_BARE_RE = re.compile(rf"^{_DOC_STEM}$", re.I)
_ACRONYM_RE = re.compile(r"^[A-Z][A-Z0-9]*[A-Z][a-z]")


def _is_doc_lookup(token: str) -> bool:
    low = token.lower().lstrip("./").rstrip(".")
    if low.startswith(("docs/", "doc/")):
        return True
    if _DOC_NAME_RE.match(low):
        return True
    # Bare `README`/`LICENSE`/`CHANGELOG`; a title-case `License` is a symbol.
    return bool(_DOC_BARE_RE.match(low)) and token.lstrip("./").isupper()


def _looks_like_identifier_lookup(query: str) -> bool:
    """True when any query token is strongly shaped like a code identifier."""
    for raw in (query or "").split():
        # A Windows path pasted from Explorer is as much a lookup as a POSIX
        # one; a backticked identifier is an explicit code reference.
        token = raw.strip("\"'`()[],;!?").replace("\\", "/")
        if not token:
            continue
        if token.lower() in _IDENT_ABBREV:
            continue
        # A documentation-shaped name is a docs lookup, even when it contains
        # `_` or a path (`KNOWN_ISSUES.md`, `docs/en/CLIENTS.md`). Generic
        # `.txt`/`.md` files stay code lookups (requirements.txt, src/config.md).
        if _is_doc_lookup(token):
            continue
        # `License`/`Security` are symbol names, unlike bare `LICENSE`.
        _bare = token.rstrip(".")
        if _DOC_BARE_RE.match(_bare.lower()) and _bare[:1].isupper():
            return True
        if (
            "_" in token
            or "::" in token
            or token.startswith("/")
            or re.match(r"--?[A-Za-z]", token)
        ):
            return True
        if "/" in token:
            # `src/core/engine.py` is a path; `and/or` is prose decided by the
            # corpus (see _weak_identifier_tokens).
            if (
                token.count("/") >= 2
                or "." in token
                or "_" in token
                or re.search(r"\d", token)
            ):
                return True
            base = token.rsplit("/", 1)[-1]
            if re.search(r"[a-z][A-Z]", base) or _ACRONYM_RE.match(base):
                return True
            continue
        if _IDENT_DOTTED_RE.match(token):
            return True
        # camelCase, PascalCase, and acronym/digit-initial names (XMLParser,
        # S3Client) are code; all-caps prose (`API`, `HTTP`) is not.
        if re.search(r"[a-z][A-Z]", token) or _ACRONYM_RE.match(token):
            return True
        if "-" in token and (
            _IDENT_HYPHEN_CODE_RE.search(token) or any(c.isupper() for c in token)
        ):
            return True
    return False


def _weak_identifier_tokens(query: str) -> List[str]:
    """Tokens with no code signal, to be checked against the corpus.

    Covers ambiguous hyphenated words (`state-of-the-art`) and single-slash
    prose (`and/or`). A literal occurrence in code keeps the code route.
    """
    out: List[str] = []
    for raw in (query or "").split():
        token = raw.strip("\"'`()[],;!?").replace("\\", "/")
        if not token or token.lower() in _IDENT_ABBREV:
            continue
        if "-" in token and not re.match(r"--?[A-Za-z]", token):
            if not (
                _IDENT_HYPHEN_CODE_RE.search(token)
                or any(c.isupper() for c in token)
            ):
                out.append(token.casefold())
        elif "/" in token and not (
            token.startswith("/")
            or token.count("/") >= 2
            or "." in token
            or "_" in token
            or re.search(r"\d", token)
        ):
            out.append(token.casefold())
    return out


def _is_doc_chunk(meta: Dict[str, Any]) -> bool:
    """Doc-чанк — не бустуется точным именем (Вариант A).

    Uses the shared row predicate so a `docs/api.yaml` chunk is a doc here too.
    """
    return is_doc_path(meta.get("file"))


def _norm_symbol_name(name: object) -> str:
    """Last qualifier of a symbol name: ``TaskQueue.ensure_started`` →
    ``ensure_started``.  Used for exact ranking and for dedupe."""
    raw = str(name or "").strip()
    return raw.rsplit(".", 1)[-1].strip() if raw else ""


def _norm_result_file(path: object) -> str:
    """Case/slash-normalized result path (Windows-safe, Linux unchanged)."""
    return os.path.normcase(str(path or "").replace("\\", "/"))


def _result_key(r: Dict) -> tuple:
    """Identity of a result: file + line range, else file + normalized symbol."""
    meta = r.get("metadata") or {}
    file = _norm_result_file(meta.get("file", ""))
    start = meta.get("start_line")
    if start is not None:
        try:
            end = meta.get("end_line")
            return ("range", file, int(start), int(end if end is not None else start))
        except (TypeError, ValueError):
            pass
    sym = _norm_symbol_name(meta.get("symbol_name", ""))
    if not sym:
        sym = _norm_symbol_name(_extract_symbol_name(str(r.get("text", "") or "")))
    if sym:
        return ("symbol", file, sym)
    return ("anonymous", file, meta.get("chunk_index"), r.get("text", ""))


def _is_definition_chunk(r: Dict, query: str = "") -> bool:
    """True when this chunk contains the definition, not a body/call site."""
    meta = r.get("metadata") or {}
    if meta.get("is_definition") is True:
        return True
    kind = str(meta.get("symbol_kind") or meta.get("symbol_type") or "").lower()
    if "definition" in kind:
        return True
    text = str(r.get("text", "") or "")
    sym = _norm_symbol_name(meta.get("symbol_name", ""))
    target = _norm_symbol_name(query) or sym
    if not target:
        return False
    return bool(
        re.search(
            rf"\b(?:def|class|struct|interface|enum|fn|function|func|type)\s+"
            rf"{re.escape(target)}\b",
            text,
        )
    )


def _exact_name_match(r: Dict, query: str) -> bool:
    """True, если чанк точно совпадает с именем идентификатора-запроса.

    Логика извлечена из _boost_exact_name_matches: точное имя символа
    (get_db → symbol "get_db") или вызов вида def <query>( / <query>(.
    """
    q = (query or "").strip()
    if not q:
        return False
    meta = r.get("metadata") or {}
    text = str(r.get("text", "") or "")
    sym = _norm_symbol_name(meta.get("symbol_name", ""))
    if not sym:
        sym = _norm_symbol_name(_extract_symbol_name(text))
    if not sym:
        return False
    sym_l = sym.lower()
    ql = _norm_symbol_name(q).lower()
    if not ql:
        return False
    # Exact definition, not substring and not a bare call site:
    # `_ensure_started` must not receive the `ensure_started` boost, and a
    # `self.ensure_started()` line inside `submit` must rank below the
    # definition (live trial 2026-12-05: line 267 outranked line 107).
    # Definition keywords cover class/struct/fn too, not only `def`.
    def_re = re.compile(
        rf"\b(?:def|class|struct|interface|enum|fn|function|func)\s+"
        rf"{re.escape(q)}\b"
    )
    return sym_l == ql or bool(def_re.search(text))


def _boost_exact_name_matches(results: List[dict], query: str) -> List[dict]:
    """Поднимает результаты, чьё имя символа точно совпадает с запросом.

    Мотивация (BS-2/BS-4, 2026-08-07): dense-эмбеддинги слабо различают
    релевантность, поэтому точный токен имени — самый надёжный сигнал.
    Применяется ТОЛЬКО к одиночному идентификатору.
    """
    q = (query or "").strip()
    if not _IDENTIFIER_QUERY_RE.match(q):
        return results
    for r in results:
        # Вариант A (2026-08-17): doc-чанки (KNOWN_ISSUES/docs/adr цитируют символы
        # кода) НЕ бустуются точным именем — иначе они вытесняли бы сам код из топа.
        if _is_doc_chunk(r.get("metadata") or {}):
            continue
        if (
            _exact_name_match(r, q)
            and _is_definition_chunk(r, q)
            and not r.get("exact_name_boost")
        ):
            # Idempotent: an accidental second pass must not turn x100 into
            # x10000 (review round 2, I1-R05).
            r["final_score"] = (r.get("final_score", 0) or 0) * 100.0
            r["exact_name_boost"] = True

    # Стабильная сортировка: бустнутые впереди (в исходном порядке), остальные
    # сзади (в исходном порядке). НЕ сортируем по final_score — у dense-хитов
    # в fast-mode скор = distance (меньше = лучше), у RRF/rerank — больше = лучше.
    results.sort(key=lambda r: 0 if r.get("exact_name_boost") else 1)
    return results


# O1 (2026-09-28): identifier boost for MULTI-token queries at pre-rerank pool.
# Single-identifier queries are served by _boost_exact_name_matches (+ graph
# short-circuit); multi-token queries ("hybrid_search_async reciprocal_rank_fusion
# FTS5 BM25") never reach it (_IDENTIFIER_QUERY_RE rejects spaces), so a rare
# identifier inside them drowned in multi-tier RRF noise. Red-team defenses
# (mandatory acceptance criteria):
#   D1 rarity gate — candidate only if it is the STRICTLY rarest query term
#      (df from existing BM25 stats, no new index structures); a common-term
#      collision (H2-style: `BM25` frequent in index) never boosts.
#   D2 exact gate — full-token equality token == symbol_name, never substring;
#      _is_doc_chunk exclusion inherited (docs never boosted).
#   D3 pre-rerank application — runs on the pre-rerank pool (before
#      _apply_multi_reranker_async), never post-cut; the x100 only guarantees
#      pool survival past the reranker's top_n cut (reranker re-sorts itself).
# Shape classes mirror CodeJury _identifiers: --flag, UPPER, _ in name, CamelCase.
_IDENTIFIER_TOKEN_RES = (
    re.compile(r"^--[A-Za-z][A-Za-z0-9_-]*$"),  # --flag
    re.compile(r"^[A-Z][A-Z0-9_]{1,63}$"),  # CONSTANT / BM25 / FTS5
    re.compile(r"^[A-Za-z_][A-Za-z0-9_]*_[A-Za-z0-9_]+$"),  # snake_case
    re.compile(r"^[a-z]+[A-Z][A-Za-z0-9]*$"),  # camelCase
    re.compile(r"^[A-Z][a-z0-9]+[A-Z][A-Za-z0-9]*$"),  # PascalCase
)

# Proven x100 factor convention (cf. _boost_exact_name_matches).
_O1_BOOST_FACTOR = 100.0

# Same split pattern as Searcher._tokenizer_re: BM25 terms and O1 query terms
# must share tokenization, otherwise df comparison is meaningless.
_O1_TOKENIZER_RE = re.compile(r"\W+")


def _extract_identifier_tokens(query: str) -> List[str]:
    """Identifier-shaped raw tokens of the query (O1/D1 shape classes)."""
    toks = re.findall(
        r"--[A-Za-z][A-Za-z0-9_-]*|[A-Za-z_][A-Za-z0-9_]*", query or ""
    )
    return [t for t in toks if any(rx.match(t) for rx in _IDENTIFIER_TOKEN_RES)]


def _identifier_norm(tok: str) -> str:
    """Normalized form comparable with BM25 terms (lowercase, no leading dashes)."""
    return tok.lower().lstrip("-")


def _pick_rare_identifier(query: str, df_of) -> Optional[str]:
    """O1 candidate: identifier-shaped token that is the STRICTLY rarest query term.

    Args:
        query: raw multi-token query.
        df_of: callable term -> int, document frequency from existing BM25 stats.

    Returns:
        Normalized candidate or None. None covers: no identifier-shaped token,
        single-term query (served by _boost_exact_name_matches), tie for rarest,
        and H2-style collision (identifier-shaped but common term).
    """
    idents = _extract_identifier_tokens(query)
    if not idents:
        return None
    qtokens = _tokenize(query, _O1_TOKENIZER_RE)
    uniq = set(qtokens)
    if len(uniq) < 2:
        return None
    df_cache: Dict[str, int] = {}

    def df(t: str) -> int:
        if t not in df_cache:
            try:
                df_cache[t] = int(df_of(t) or 0)
            except Exception:  # noqa: BLE001 — broken stats never break search
                df_cache[t] = 0
        return df_cache[t]

    for raw in idents:
        norm = _identifier_norm(raw)
        others = uniq - {norm}
        if not others:
            continue
        if df(norm) < min(df(t) for t in others):
            return norm
    return None


def _identifier_exact_match(r: Dict, candidate_norm: str) -> bool:
    """True only on full-token equality symbol == candidate (O1/D2, never substring)."""
    if _is_doc_chunk(r.get("metadata") or {}):
        return False
    meta = r.get("metadata") or {}
    text = str(r.get("text", "") or "")
    sym = str(meta.get("symbol_name", "") or "")
    if not sym:
        sym = _extract_symbol_name(text)
    return bool(sym) and sym.lower() == candidate_norm


def _boost_rare_identifier(pool: List[dict], candidate_norm: str) -> List[dict]:
    """Applies the O1 x100 boost to exact symbol matches inside the pool."""
    for r in pool:
        if _identifier_exact_match(r, candidate_norm):
            r["final_score"] = (r.get("final_score", 0) or 0) * _O1_BOOST_FACTOR
            r["identifier_boost"] = True
    # Stable: boosted first (input order), rest follow (input order).
    pool.sort(key=lambda r: 0 if r.get("identifier_boost") else 1)
    return pool


# P2 pool-entry fix (2026-09-28): identifier-token anchoring for the pre-rerank
# pool. O1 boosts exact symbol matches INSIDE the pool, but for P2 the gold
# chunk (src/core/search/engine.py#hybrid_search_async) never ENTERS the pool:
# multi-term RRF buries it at BM25#126 / FTS#74 (measured live), while the cut
# is rrf_results[:limit] with raw_limit=min(limit*2,30). Widening the pool to
# depth 126 would cost ~126x0.4s rerank time — refuted by measurement.
# Anchors instead resolve exact-symbol chunks DIRECTLY (single-token FTS fetch,
# ~70ms warm) and append them pre-rerank, capped. Red-team defenses (inherited
# from O1's D1/D2 + doc-guard e8ffb671 + H2-collision lesson):
#   A1 rarity cap — token anchored only if df <= _O1_ANCHOR_MAX_DF (BM25 stats);
#      H2-style ubiquitous terms (BM25 df=327, FTS5 df=140) never anchor.
#   A2 exact gate — full-token equality symbol == token, never substring;
#      _is_doc_chunk exclusion (docs never anchor, even when they cite symbols).
#   A3 cost cap — per-token and total anchor caps + pool never exceeds
#      MAX_RERANKER_INPUT; FTS failure degrades to unanchored pool (never breaks
#      search). Per-tier top-1 anchoring (PR52-branch idea) was refuted live:
#      tier tops are polluted-junk (experiments/*.txt), gold sits at #74-126.
_O1_ANCHOR_MAX_DF = 120
_O1_ANCHOR_FETCH_LIMIT = 30
_O1_ANCHOR_PER_TOKEN = 2
_O1_ANCHOR_TOTAL = 3


# Anchor-eligible files are symbol definitions, which live in real code —
# never in docs or data (canary_set.json carries a bogus `hybrid_search_async`
# symbol from fallback scope-splitting; docs cite symbols without defining).
_ANCHOR_BLOCKED_EXTS = frozenset(
    {".md", ".markdown", ".rst", ".txt", ".log", ".ipynb",
     ".json", ".jsonl", ".csv", ".toml", ".yaml", ".yml"}
)


def _is_anchor_eligible(r: Dict) -> bool:
    """Code file whose extension can host a symbol definition (P2/A2)."""
    if _is_doc_chunk(r.get("metadata") or {}):
        return False
    fname = str((r.get("metadata") or {}).get("file", "") or "")
    ext = "." + fname.rsplit(".", 1)[-1].lower() if "." in fname else ""
    return ext not in _ANCHOR_BLOCKED_EXTS


def _is_symbol_definition(text: str, tok_norm: str) -> bool:
    """True if the chunk text DEFINES the symbol (def/class line, P2/A2).

    Distinguishes the defining chunk (engine.py#hybrid_search_async) from
    caller chunks that merely reference it (live_search_audit.py) — both
    carry the same symbol_name in FTS metadata.
    """
    try:
        return bool(re.search(
            rf"^\s*(?:async\s+def|def|class)\s+{re.escape(tok_norm)}\b",
            text or "", re.MULTILINE | re.IGNORECASE,
        ))
    except re.error:  # noqa: BLE001 — bad token never breaks search
        return False


def _rare_identifier_tokens(query: str, df_of, max_df: int) -> List[str]:
    """Identifier-shaped query tokens passing the rarity cap (P2/A1).

    Multi-token queries only (single identifiers are served by
    _boost_exact_name_matches). Order-preserving, deduplicated, normalized.
    """
    idents = _extract_identifier_tokens(query)
    if not idents:
        return []
    qtokens = _tokenize(query, _O1_TOKENIZER_RE)
    if len(set(qtokens)) < 2:
        return []
    out: List[str] = []
    for raw in idents:
        norm = _identifier_norm(raw)
        if norm in out:
            continue
        try:
            df = int(df_of(norm) or 0)
        except Exception:  # noqa: BLE001 — broken stats never break search
            continue
        if df <= max_df:
            out.append(norm)
    return out


def _prepend_code_name_matches(
    results: List[dict], pool: Optional[List[dict]], query: str, limit: int
) -> List[dict]:
    """Вариант A' (2026-08-17): возвращает точные КОДОВЫЕ совпадения из пула.

    RRF-фьюжен + limit на этапе отбора кандидатов могут выбросить кодовый чанк
    с точным именем (class PropagationEngine), тогда как doc-чанки, цитирующие
    символ, занимают топ. Этот хелпер prep'ендит точные кодовые совпадения из
    широкого поискового пула (fts5_raw в fast-пути) поверх уже отобранных
    результатов, если они отсутствуют в выдаче.
    """
    q = (query or "").strip()
    if not _IDENTIFIER_QUERY_RE.match(q) or not pool:
        return results

    def _key(r: Dict) -> tuple:
        return _result_key(r)

    exact = [
        r for r in pool
        if (not _is_doc_chunk(r.get("metadata") or {})) and _exact_name_match(r, q)
    ]
    if not exact:
        return results
    have = {_key(r) for r in results}
    fresh = [r for r in exact if _key(r) not in have]
    if not fresh:
        return results
    return (fresh + results)[:limit]


def _dedupe_by_symbol(results: List[dict]) -> List[dict]:
    """Оставляет один лучший чанк на (файл, символ).

    Убирает «дубли» из аудита BS-2: несколько чанков одного файла про одну
    функцию (определение + тело/вызовы) показывались как два результата.
    Безымянные чанки (fallback_lines и т.п.) не трогаются.

    Порядок: позиция первого вхождения ключа сохраняется, содержимое —
    чанк с максимальным final_score. Не сортируем по final_score:
    у dense-хитов в fast-mode скор = distance (меньше = лучше), у RRF —
    больше = лучше; пересортировка инвертировала бы dense-порядок.
    """
    best: Dict[tuple, dict] = {}
    for r in results:
        meta = r.get("metadata") or {}
        sym = _norm_symbol_name(meta.get("symbol_name", ""))
        if not sym:
            sym = _norm_symbol_name(_extract_symbol_name(str(r.get("text", "") or "")))
        if not sym:
            continue  # безымянные чанки всегда проходят
        key = _result_key(r)
        score = r.get("final_score", 0) or 0
        if key not in best:
            best[key] = r
            continue
        cur = best[key]
        # A definition beats a body/call-site chunk even with a lower score;
        # only compare scores inside the same definition class.
        if _is_definition_chunk(r) != _is_definition_chunk(cur):
            if _is_definition_chunk(r):
                best[key] = r
        elif score > (cur.get("final_score", 0) or 0):
            best[key] = r

    seen: set = set()
    out: List[dict] = []
    for r in results:
        meta = r.get("metadata") or {}
        sym = _norm_symbol_name(meta.get("symbol_name", ""))
        if not sym:
            sym = _norm_symbol_name(_extract_symbol_name(str(r.get("text", "") or "")))
        if not sym:
            out.append(r)
            continue
        # Range identity collapses qualified/bare spellings and path variants;
        # one chunk must not reach the formatter twice under two symbol names.
        key = _result_key(r)
        if key not in seen:
            seen.add(key)
            out.append(best[key])
    return out


class Searcher(BM25Mixin, FTS5Mixin, ISearcher, AgenticSearchMixin):
    """Выполняет гибридный семантический поиск по кодовой базе."""

    # Режимы поиска
    MODE_FAST = "fast"  # ~2300ms: embed + vector only (ONNX CPU)
    MODE_QUALITY = "quality"  # ~5600ms: embed + vector + rerank (ONNX CPU)
    MODE_DEEP = "deep"  # ~2-5s: full analysis + graph

    def __init__(self, indexer, embedder):
        self.indexer = indexer
        self.embedder = embedder
        self._bm25: Optional[Dict[str, Dict[str, float]]] = None
        self._bm25_ids: List[str] = []
        self._bm25_lock = threading.Lock()
        self._fts5 = None  # FTS5IndexManager (lazy)
        self._fts5_lock = threading.Lock()
        self._bm25_df: Any = None
        self._bm25_rows = None
        self._bm25_idf: Dict[str, float] = {}
        self._bm25_doc_len: Dict[str, int] = {}
        self._bm25_avgdl: float = 0.0
        _search_cfg = get_config().search
        self._code_bm25 = bool(getattr(_search_cfg, "code_bm25", False))
        self._code_bm25_k1 = float(getattr(_search_cfg, "code_bm25_k1", 1.2))
        self._code_bm25_b = float(getattr(_search_cfg, "code_bm25_b", 0.45))
        self._code_bm25_stopwords = bool(
            getattr(_search_cfg, "code_bm25_stopwords", True)
        )
        self._demote_non_code = bool(
            getattr(_search_cfg, "demote_non_code", False)
        )
        self._demote_intent_aware = bool(
            getattr(_search_cfg, "demote_intent_aware", False)
        )
        self._p3_anchor = bool(getattr(_search_cfg, "p3_anchor", False))
        self._docs_margin = float(getattr(_search_cfg, "docs_margin", 4.0))
        self._ru_synonyms = bool(getattr(_search_cfg, "ru_synonyms", False))
        self._tokenizer_re = re.compile(r"\W+")
        self._reranker = SearchResultReranker(
            bm25_weight=get_config().search.bm25_weight,
            dense_weight=get_config().search.dense_weight
        )
        # Late enrichment (WS3, эксперимент): MSCODEBASE_LATE_ENRICHMENT=true.
        # По умолчанию выключено — поиск ведёт себя как раньше.
        self._late_enrichment = bool(
            getattr(get_config().search, "late_enrichment", False)
        )
        # TESTS-сигнал (E17, эксперимент): MSCODEBASE_TESTS_SIGNAL=true.
        # Добавляет покрывающие тесты в graph-stage. Off по умолчанию.
        self._tests_signal = bool(
            getattr(get_config().search, "tests_signal", False)
        )
        # On-demand rerank (E25, Фаза 2): MSCODEBASE_ONDEMAND_RERANK=true.
        # Скорит top-N fused-кандидатов живыми эмбеддингами вместо BGE.
        # Off по умолчанию — поведение поиска неизменно без флага.
        self._ondemand_rerank = bool(
            getattr(get_config().search, "ondemand_rerank", False)
        )
        self._ondemand_rerank_top_n = int(
            getattr(get_config().search, "ondemand_rerank_top_n", 10) or 10
        )
        self._ondemand_rerank_max_chars = int(
            getattr(get_config().search, "ondemand_rerank_max_chars", 1600) or 1600
        )
        # Dense-off (E28, Фаза 3): MSCODEBASE_DENSE_OFF=true → dense-тир выключен,
        # кандидаты только из BM25/FTS5/graph. Off по умолчанию.
        self._dense_off = bool(
            getattr(get_config().search, "dense_off", False)
        )
        # Phase 3: SQLite/FTS5 chunk store (text only, no stored vectors).
        # When enabled, candidate retrieval bypasses LanceDB entirely.
        self._sqlite_chunks = bool(
            getattr(get_config().search, "sqlite_chunks", False)
        )
        self._chunk_store = None
        if self._sqlite_chunks or self._dense_off:
            try:
                from src.core.indexing.chunk_store import (
                    SQLiteChunkStore,
                    get_chunks_db_path,
                )

                _project = getattr(self.indexer, "project_path", None)
                # Only real paths may become a storage location. A mock/test
                # double used to produce ``<cwd>/MagicMock/.../chunks.db``
                # (491 files / 16.3 MB per tree, audit 2026-11-24).
                # isinstance(MagicMock(), os.PathLike) is True (it fakes
                # __fspath__), so accept only str/pathlib paths, not arbitrary
                # PathLike objects. A blank string resolves to CWD.
                _is_path = isinstance(_project, PurePath) or (
                    isinstance(_project, str) and bool(_project.strip())
                )
                if _is_path:
                    self._chunk_store = SQLiteChunkStore(get_chunks_db_path(_project))
                elif _project is not None:
                    logger.debug(
                        "SQLite chunk store disabled: project_path is %s, not a path",
                        type(_project).__name__,
                    )
            except Exception as _cs_err:
                logger.warning(f"SQLite chunk store init failed: {_cs_err}")
        self._multi_reranker: Optional[MultiProviderReranker] = None
        self._multi_reranker_initialized: bool = False
        self._multi_reranker_lock: Optional[asyncio.Lock] = None  # lazy: создаётся при первом async-вызове (привязка к event loop)

        # ── Multi-level cache ──
        # P2-5 audit: entries хранят (timestamp, results) — TTL 30с, чтобы
        # stale-результаты после reindex само-истекали (нет явной инвалидации
        # из indexer).
        self._cache_ttl_sec = 30.0
        self._cache: Dict[str, Tuple[float, List[dict]]] = {}
        self._cache_max_size = 500  # было 100
        self._cache_lock = threading.Lock()
        self._embedding_cache: OrderedDict[str, List[float]] = OrderedDict()  # deterministic hash -> vector, LRU
        self._embedding_cache_max = 1000  # ~1MB для 768d векторов
        self._embedding_cache_lock = threading.Lock()
        self._reranker_cache: OrderedDict[str, List[dict]] = OrderedDict()  # LRU
        self._reranker_cache_max = 200
        self._reranker_cache_lock = threading.Lock()

    async def close(self) -> None:
        """Освобождает ресурсы реранкера и кэш.

        Безопасно для многократного вызова.
        """
        with self._cache_lock:
            self._cache.clear()
        with self._embedding_cache_lock:
            self._embedding_cache.clear()
        with self._reranker_cache_lock:
            self._reranker_cache.clear()
        if self._multi_reranker is not None:
            try:
                await self._multi_reranker.close()
            except Exception as e:
                logger.debug(f"Close MultiProviderReranker: {e}")
            finally:
                self._multi_reranker = None
        if getattr(self, "_chunk_store", None) is not None:
            try:
                self._chunk_store.close()
            except Exception:
                pass
                self._multi_reranker_initialized = False
        # Закрываем async LanceDB соединение Indexer-а
        if self.indexer is not None and hasattr(self.indexer, "close_async"):
            try:
                await self.indexer.close_async()
            except Exception as e:
                logger.debug(f"Close async LanceDB Indexer: {e}")

    def vector_search(
        self,
        query_vector: List[float],
        limit: int = 5,
        filter_expr: str = "",
    ) -> List[dict]:
        """Прямой векторный поиск через таблицу LanceDB.

        Args:
            filter_expr: SQL-выражение для фильтрации (например, "layer = 'core'")
        """
        if self.indexer.table is None:
            return []
        try:
            # Проверяем доступность таблицы лёгким count_rows
            try:
                if self.indexer.table.count_rows() == 0:
                    return []
            except Exception as _count_err:
                logger.debug(f"count_rows failed (empty index assumed): {_count_err}")
                return []

            search_obj = self.indexer.table.search(
                query_vector, vector_column_name="vector"
            )
            if filter_expr:
                search_obj = search_obj.where(filter_expr, prefilter=True)
            df = search_obj.limit(limit).to_pandas()

            results = []
            for _, row in df.iterrows():
                # LanceDB _distance при cosine-метрике = 1 − cosine_similarity
                # (диапазон [0,2], МЕНЬШЕ = БЛИЖЕ; сам вектор = 0.0). LanceDB
                # сортирует ASC (ближайшие первыми) — порядок строк сохраняем.
                # Проверено экспериментом lancedb 0.34.0 (IVF_FLAT cosine).
                l2_score = row.get("_distance", 0.0)
                results.append(
                    {
                        "text": row["text"],
                        "text_full": row.get("text_full", row["text"]),
                        "score": l2_score,
                        "final_score": l2_score,
                        "metadata": {
                            "file": row["file_path"],
                            "chunk_index": row["chunk_index"],
                            "indexed_at": row.get("indexed_at", ""),
                            "layer": row.get("layer", ""),
                            "hierarchy_level": row.get("hierarchy_level", ""),
                            "parent_id": row.get("parent_id", ""),
                            # BS-3 (аудит Bot_snow): координаты строк существовали
                            # в таблице, но не доезжали до рендера → search_code
                            # показывал chunk_index как «line 0/2». 0-based.
                            "start_line": row.get("start_line", 0),
                            "end_line": row.get("end_line", 0),
                            "symbol_type": row.get("symbol_type", ""),
                            "module_name": row.get("module_name", ""),
                        },
                    }
                )
            return results
        except Exception as e:
            logger.error(f"Ошибка векторного поиска LanceDB: {e}")
            # НЕ возвращаем data-shaped error dict: он рендерится как пустой
            # результат «📄 — (line , —)» и блокирует grep-fallback
            # (results_count == 1 вместо 0). Консистентно с _vector_search_async.
            return []

    async def _vector_search_async(
        self,
        query_vector: List[float],
        limit: int = 5,
        filter_expr: str = "",
    ) -> List[dict]:
        """Асинхронный векторный поиск через Indexer.search_async.

        Использует нативный async LanceDB API (без asyncio.to_thread).
        """
        if query_vector is None:
            return []
        try:
            return await self.indexer.search_async(
                query_vector, limit=limit, filter_expr=filter_expr
            )
        except Exception as e:
            logger.warning(f"Async векторный поиск упал: {e}")
            return []

    def get_chunks_by_parent_id(self, parent_id: str, limit: int = 10) -> List[dict]:
        """Multi-granularity retrieval: находит дочерние чанки по parent_id.

        Позволяет подняться по иерархии (модуль → класс → функция):
        если найден чанк с parent_id, можно запросить все его дочерние
        элементы и получить полный контекст.

        Args:
            parent_id: Хеш родительского элемента (md5).
            limit: Максимум результатов.

        Returns:
            Список чанков с текстом и метаданными.
        """
        if self.indexer.table is None:
            return []
        try:
            # Проверяем доступность таблицы
            try:
                if self.indexer.table.count_rows() == 0:
                    return []
            except Exception as _count_err2:
                logger.debug(f"count_rows failed (empty index assumed): {_count_err2}")
                return []

            df = (
                self.indexer.table.search()
                .where(f"parent_id = '{IndexerTableMixin._escape_sql_value(parent_id)}'", prefilter=True)
                .limit(limit)
                .to_pandas()
            )
            results = []
            for _, row in df.iterrows():
                results.append(
                    {
                        "text": row["text"],
                        "text_full": row.get("text_full", row["text"]),
                        "metadata": {
                            "file": row["file_path"],
                            "chunk_index": row["chunk_index"],
                            "hierarchy_level": row.get("hierarchy_level", ""),
                            "layer": row.get("layer", ""),
                            "symbol_type": row.get("symbol_type", ""),
                        },
                    }
                )
            return results
        except Exception as e:
            logger.error(f"Ошибка get_chunks_by_parent_id: {e}")
            return []

    def _reindex_fast_fail(self) -> bool:
        """True, если идёт переиндексация — поиск обязан мгновенно вернуть пусто,
        а не висеть на lock'ах БД/FTS5 (инцидент 2026-08-13: search_code таймаутил
        во время full reindex; паттерн hybrid_search fast-fail / chunkhound guard)."""
        if self.indexer is None:
            return False
        dbm = getattr(self.indexer, "db_manager", None)
        if dbm is None:
            return False
        reindexing = getattr(dbm, "is_reindexing", None)
        if callable(reindexing) and reindexing():
            logger.warning(
                "search: reindex in progress, fast-fail (retry in a few seconds)"
            )
            return True
        return False

    def hybrid_search(
        self,
        query: str,
        limit: int = 5,
        use_rrf: bool = True,
        expand: bool = True,
        since: Optional[str] = None,
        before: Optional[str] = None,
        layer: Optional[str] = None,
        intent_hint: str = "auto",
        tracer: Optional[SearchTracer] = None,
    ) -> List[dict]:
        """Гибридный поиск: комбинирует BM25 (sparse) и векторный (dense) поиск.

        Синхронная обёртка для обратной совместимости.
        Используйте hybrid_search_async() для async контекста.

        Args:
            since: ISO datetime — только чанки проиндексированные после
            before: ISO datetime — только чанки проиндексированные до
            layer: Фильтрация по архитектурному слою (core/mcp/utils/tests/...)
        """
        # Reindex-guard (AGENTS.md §5.13): если index_project рвёт self.db
        # в executor-потоке, search fast-fail (пустой результат), а не падает
        # с RuntimeError 'Not found' (паттерн chunkhound SerialDatabaseExecutor/guard).
        # Reindex-guard (AGENTS.md §5.13): если index_project рвёт self.db
        # в executor-потоке, search fast-fail (пустой результат), а не падает
        # с RuntimeError 'Not found' (паттерн chunkhound SerialDatabaseExecutor/guard).
        # B4/B12: callable check вместо getattr safe-default — если is_reindexing
        # переименовали/убрали, мы узнаем об этом, а не молча теряем fast-fail.
        if self.indexer is not None and hasattr(self.indexer, "db_manager"):
            dbm = self.indexer.db_manager
            if dbm is not None:
                reindexing = getattr(dbm, "is_reindexing", None)
                if callable(reindexing) and reindexing():
                    logger.warning(
                        "hybrid_search: reindex in progress, fast-fail (retry in a few seconds)"
                    )
                    return []
                elif not callable(reindexing) and reindexing is not None:
                    logger.error(
                        "db_manager.is_reindexing is NOT callable — fast-fail DISABLED"
                    )

        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = None

        if loop and loop.is_running():
            # Bound without joining (timeout-class audit, 2026-09-25): a hung
            # search must not leak a non-daemon pool worker.
            from src.core.run_bounded import run_bounded

            return run_bounded(
                lambda: asyncio.run(
                    self.hybrid_search_async(
                        query, limit, use_rrf, expand, since, before, layer,
                        intent_hint, tracer,
                    )
                ),
                timeout=30,
                label="hybrid_search",
                default=[],
            )
        else:
            return asyncio.run(
                self.hybrid_search_async(
                    query, limit, use_rrf, expand, since, before, layer, intent_hint, tracer
                )
            )

    def _apply_o1_identifier_boost(
        self, pool: List[dict], query: str
    ) -> List[dict]:
        """O1: rare-identifier x100 boost on the pre-rerank pool (defenses D1-D3).

        Builds df from the EXISTING BM25 stats (no new index structures),
        picks the strictly-rarest identifier-shaped query token and boosts
        exact symbol matches. Any failure degrades to unboosted pool.
        """
        if not pool:
            return pool
        try:
            self._build_bm25_index()
        except Exception:  # noqa: BLE001 — degraded BM25 never breaks search
            return pool
        bm25 = getattr(self, "_bm25", None) or {}
        if not bm25:
            return pool

        def df_of(term: str) -> int:
            n = 0
            for doc_terms in bm25.values():
                if term in doc_terms:
                    n += 1
            return n

        candidate = _pick_rare_identifier(query, df_of)
        if not candidate:
            return pool
        logger.debug(f"[O1] rare-identifier boost: '{candidate}' x{_O1_BOOST_FACTOR:g}")
        return _boost_rare_identifier(pool, candidate)

    def _df_of(self):
        """Document-frequency callable over EXISTING BM25 stats (shared O1/anchors)."""
        try:
            self._build_bm25_index()
        except Exception:  # noqa: BLE001 — degraded BM25 never breaks search
            return None
        bm25 = getattr(self, "_bm25", None) or {}
        if not bm25:
            return None

        def df_of(term: str) -> int:
            n = 0
            for doc_terms in bm25.values():
                if term in doc_terms:
                    n += 1
            return n

        return df_of

    async def _anchor_identifier_chunks_async(
        self, pool: List[dict], query: str, limit: int
    ) -> List[dict]:
        """P2: anchor exact-symbol chunks for rare identifier tokens (defenses A1-A3).

        For each identifier-shaped query token with df <= _O1_ANCHOR_MAX_DF, a
        single-token FTS fetch retrieves exact symbol matches that multi-term
        RRF buried (P2 gold at FTS#74). Definition chunks outrank caller chunks
        sharing the symbol_name; non-code files are ineligible. Matches are
        appended pre-rerank (tail, no re-sort — the reranker re-sorts by its own
        scores), deduplicated by file:chunk_index, capped at _O1_ANCHOR_TOTAL
        and MAX_RERANKER_INPUT. Any failure degrades to the unanchored pool.
        limit<=0 keeps the empty contract (no anchors on a zero pool).
        """
        if limit <= 0:
            return pool
        df_of = self._df_of()
        if df_of is None:
            return pool
        tokens = _rare_identifier_tokens(query, df_of, _O1_ANCHOR_MAX_DF)
        if not tokens:
            return pool
        have = set()
        for r in pool:
            meta = r.get("metadata") or {}
            have.add(f"{meta.get('file', '?')}:{meta.get('chunk_index', 0)}")
        added = 0
        for tok in tokens:
            if added >= _O1_ANCHOR_TOTAL or len(pool) >= MAX_RERANKER_INPUT:
                break
            try:
                fetched = await self._fts5_search_async(tok, limit=_O1_ANCHOR_FETCH_LIMIT)
            except Exception:  # noqa: BLE001 — degraded FTS never breaks search
                continue
            per = 0
            # Definition-first ordering: the defining chunk (def/class line in
            # code) outranks caller chunks sharing the same symbol_name and
            # FTS order; non-code files (docs/data with bogus or citing
            # symbols) are ineligible outright.
            exact = [r for r in fetched
                     if _identifier_exact_match(r, tok) and _is_anchor_eligible(r)]
            exact.sort(key=lambda r: (not _is_symbol_definition(
                str(r.get("text", "") or ""), tok),))
            for r in exact:
                if added >= _O1_ANCHOR_TOTAL or len(pool) >= MAX_RERANKER_INPUT:
                    break
                if per >= _O1_ANCHOR_PER_TOKEN:
                    break
                meta = r.get("metadata") or {}
                key = f"{meta.get('file', '?')}:{meta.get('chunk_index', 0)}"
                if key in have:
                    continue
                pool.append(r)
                have.add(key)
                added += 1
                per += 1
        if added:
            logger.debug(f"[P2-anchor] +{added} exact-symbol chunks for {tokens}")
        return pool

    async def _anchor_module_head_chunks_async(
        self, pool: List[dict], query: str, limit: int
    ) -> List[dict]:
        """P3: anchor each candidate file's module-head chunk pre-rerank.

        The reranker scores module-head/docstring chunks highest (persisted
        probes: experiments/reranker_p3/rerank_probe_run{1,2}.json — gold_doc
        #1 on 6/6 holdout-style queries; the eval code-chunk logit is P3
        -0.99 / R2 -2.60 per EXPERIMENTS_LOG.md:2809), but the head never
        enters the pool when multi-term RRF surfaces only a code chunk of
        the file. For each distinct pool file (pool order), the chunk_index-0
        head is resolved from the cached BM25 DataFrame (no new index
        structures) and appended pre-rerank (tail, no re-sort — the reranker
        re-sorts by its own scores), deduplicated by file:chunk_index,
        capped at _O1_ANCHOR_TOTAL and MAX_RERANKER_INPUT — same bounds as
        the P2 anchor above. Doc/data files are ineligible (P2/A2 doc-guard:
        docs cite symbols without defining them). Any failure degrades to
        the unanchored pool. limit<=0 keeps the empty contract.
        """
        if limit <= 0:
            return pool
        df = None
        try:
            self._build_bm25_index()
            df = self._bm25_df
        except Exception:  # noqa: BLE001 — degraded BM25 never breaks search
            df = None
        if df is None and getattr(self, "_chunk_store", None) is None:
            return pool
        have = set()
        for r in pool:
            meta = r.get("metadata") or {}
            have.add(f"{meta.get('file', '?')}:{meta.get('chunk_index', 0)}")
        added = 0
        seen_files = set()
        for r in pool:
            if added >= _O1_ANCHOR_TOTAL or len(pool) >= MAX_RERANKER_INPUT:
                break
            meta = r.get("metadata") or {}
            fname = str(meta.get("file", "") or "")
            if not fname or fname in seen_files:
                continue
            seen_files.add(fname)
            if not _is_anchor_eligible(r):
                continue
            try:
                row = None
                if df is not None:
                    match = df[(df["file_path"] == fname) & (df["chunk_index"] == 0)]
                    if not match.empty:
                        row = match.iloc[0]
                if row is None and self._chunk_store is not None:
                    chunk = self._chunk_store.get_file_head(fname)
                    if chunk:
                        hmeta = chunk.get("metadata") or {}
                        row = {
                            "file_path": fname,
                            "chunk_index": hmeta.get("chunk_index", 0),
                            "text": chunk.get("text", ""),
                            "text_full": chunk.get("text_full", chunk.get("text", "")),
                            "indexed_at": hmeta.get("indexed_at", ""),
                            "layer": hmeta.get("layer", ""),
                        }
                if row is None:
                    continue
            except Exception:  # noqa: BLE001 — one bad file never breaks search
                continue
            key = f"{row['file_path']}:{row['chunk_index']}"
            if key in have:
                continue
            pool.append(
                {
                    "text": str(row["text"]),
                    "text_full": str(row.get("text_full", row["text"])),
                    "metadata": {
                        "file": str(row["file_path"]),
                        "chunk_index": int(row["chunk_index"]),
                        "indexed_at": str(row.get("indexed_at", "")),
                        "layer": str(row.get("layer", "")),
                    },
                    "module_head_anchor": True,
                }
            )
            have.add(key)
            added += 1
        if added:
            logger.debug(f"[P3-anchor] +{added} module-head chunks")
        return pool

    def _resolve_ondemand_rerank(self, rerank: Optional[bool]) -> bool:
        """Per-call override for the on-demand cosine rerank.

        None -> the configured default. The result is returned, never assigned
        to self, so concurrent calls with different values stay independent.
        """
        if rerank is None:
            return bool(self._ondemand_rerank)
        return bool(rerank)

    async def _sqlite_hybrid_search_async(
        self,
        query: str,
        limit: int,
        layer: Optional[str] = None,
        tracer: Optional[SearchTracer] = None,
        rerank: Optional[bool] = None,
    ) -> List[dict]:
        """Phase 3 candidate retrieval: SQLite FTS5 + on-demand rerank.

        No LanceDB table access: candidates come from the persistent SQLite
        chunk store, vectors are recomputed only for the top-N pool.
        """
        raw_limit = min(max(int(limit) * 4, 20), 50)
        candidates = await asyncio.to_thread(
            self._chunk_store.search, query, raw_limit
        )
        if layer:
            candidates = [
                r
                for r in candidates
                if (r.get("metadata") or {}).get("layer") == layer
            ]

        # Deterministic graph bucket (PropertyGraph is a separate SQLite DB).
        _symbolish = bool(re.search(r"[_\.::/]", query)) or _IDENTIFIER_QUERY_RE.match(
            query.strip()
        )
        if _symbolish:
            try:
                graph_results = self._graph_stage(query, raw_limit, layer=layer)
            except Exception:
                graph_results = []
            if graph_results:
                seen = {
                    f"{r.get('metadata', {}).get('file', '')}:"
                    f"{r.get('metadata', {}).get('chunk_index', '')}"
                    for r in candidates
                }
                for gr in graph_results:
                    meta = gr.get("metadata", {})
                    key = f"{meta.get('file', '')}:{meta.get('chunk_index', '')}"
                    if key not in seen:
                        seen.add(key)
                        candidates.append(gr)

        if not candidates:
            self._last_rerank_timing = {}
            return []

        # E33 on the SQLite path (2026-11-09). The non-code demotion lived only
        # in the LanceDB branch, so with dense_off=true (the default) docs kept
        # leading code questions at full score: 6 code questions -> docs top-1
        # 4/6, docs in top-5 10/30. Same rule, same factor, before the cut.
        if getattr(self, "_demote_non_code", False):
            _d_intent = auto_detect_intent(query)
            _prefixes = _NON_CODE_PREFIXES
            if getattr(self, "_demote_intent_aware", False) and _d_intent == "docs":
                _prefixes = tuple(p for p in _NON_CODE_PREFIXES if p != "docs/")
            for _row in candidates:
                _meta = _row.get("metadata") or {}
                _file = str(_meta.get("file", "") or "").replace("\\", "/")
                if _file.startswith(_prefixes):
                    _row["final_score"] = (
                        _row.get("final_score", 0.0) or 0.0
                    ) * 0.3
            candidates.sort(
                key=lambda r: r.get("final_score", 0.0) or 0.0, reverse=True
            )

        # On-demand rerank: embed only top-N live (E25), no stored vectors.
        if self._resolve_ondemand_rerank(rerank):
            final_results = await self._apply_ondemand_reranker_async(
                query, candidates, limit
            )
        else:
            self._last_rerank_timing = {"mode": "sqlite_fts5", "ms": 0.0}
            final_results = candidates[: max(int(limit), 0)]

        final_results = _boost_exact_name_matches(final_results, query)
        final_results = _dedupe_by_symbol(final_results)
        if tracer:
            tracer.record_final(final_results)
        return final_results[: max(int(limit), 0)]

    async def hybrid_search_async(
        self,
        query: str,
        limit: int = 5,
        use_rrf: bool = True,
        expand: bool = True,
        since: Optional[str] = None,
        before: Optional[str] = None,
        layer: Optional[str] = None,
        intent_hint: str = "auto",
        tracer: Optional[SearchTracer] = None,
        rerank: Optional[bool] = None,
    ) -> List[dict]:
        """Асинхронный гибридный поиск: BM25 + векторный + реранкинг.

        Args:
            layer: Фильтрация по архитектурному слою (core/mcp/utils/tests/...).
                   Если указан — поиск идёт ТОЛЬКО в этом слое.

        Алгоритм:
        1. (Опционально) Расширяем запрос синонимами через query expansion
        2. Выполняем BM25 поиск для точных совпадений терминов
        3. Выполняем векторный поиск для семантически релевантных результатов
        4. Объединяем через RRF (Reciprocal Rank Fusion) или реранкер
        5. Опциональный мульти-провайдерный реранкинг
        6. Фильтрация по indexed_at (since/before)

        Note:
            Все синхронные LanceDB/BM25 вызовы оборачиваются в asyncio.to_thread,
            чтобы не блокировать event loop при параллельных MCP-запросах.

            rerank: True/False forces the on-demand cosine rerank on/off for THIS
            call; None uses the config default. The value is passed down, never
            stored on self, so two concurrent calls with opposite values cannot
            change each other (guarded by tests/test_ondemand_rerank_control.py).
        """
        # Fast-fail (2026-08-25, живое воспроизведение): пока идёт переиндексация
        # (`db_manager.is_reindexing()`), чтение LanceDB небезопасно/долго — вместо
        # зависания отвечаем мгновенным статусом, а не молчим минуты.
        # ⚠️ строго `is True`: в тестах db_manager — MagicMock, его is_reindexing()
        # truthy (та же ловушка MagicMock-truthy, инцидент 2026-08-13).
        _dbm = getattr(self.indexer, "db_manager", None)
        if _dbm is not None and callable(getattr(_dbm, "is_reindexing", None)):
            try:
                _busy = _dbm.is_reindexing()
            except Exception:  # noqa: BLE001 — ломаный мок не роняет поиск
                _busy = False
            if _busy is True:
                raise RuntimeError(
                    "⏳ Индекс перестраивается (reindex в процессе) — "
                    "повторите поисковый запрос через несколько секунд."
                )

        if not query or not query.strip():
            return []

        # ── Phase 3: SQLite/FTS5 path (no LanceDB vector table) ─────────────
        # Candidate retrieval is done by SQLite FTS5; vectors are computed
        # on demand only for the top-N candidates (E25). This path never
        # touches self.indexer.table.
        #
        # Условие — `dense_off`, а НЕ `table is None`: Indexer создаёт объект
        # LanceDB-таблицы даже при dense_off=true (пустую), и старое условие
        # молча уводило запрос в пустой dense-тир → «ничего не найдено» при
        # 2 чанках в chunks.db (tests/test_integration.py, 2026-11-08).
        if self._chunk_store is not None and (
            self._dense_off or getattr(self.indexer, "table", None) is None
        ):
            try:
                if self._chunk_store.count() > 0:
                    return await self._sqlite_hybrid_search_async(
                        query, limit, layer=layer, tracer=tracer,
                        rerank=self._resolve_ondemand_rerank(rerank),
                    )
            except Exception as _sq_err:
                logger.warning(f"SQLite chunk store path failed: {_sq_err}")

        # ── Symbol Graph Path (Вариант А, Step 2): deterministic short-circuit ──
        # Для идентификатор-запросов граф даёт точную локацию за ~6.8ms и полностью
        # заменяет векторный поиск (~3600ms). NL-запросы → graph [], идём вниз.
        _q_strip = query.strip()
        if _IDENTIFIER_QUERY_RE.match(_q_strip):
            _g = self._graph_stage(_q_strip, limit, layer=layer)
            if _g:
                logger.debug(f"[graph_stage] short-circuit '{_q_strip}': {len(_g)} refs")
                return _g

        # Строим filter_expr для LanceDB (если указан layer)
        # Экранируем layer через _escape_sql_value, т.к. LanceDB
        # не поддерживает параметризованные запросы (см. indexer_table.py)
        _esc = IndexerTableMixin._escape_sql_value(layer)
        filter_expr = f"layer = '{_esc}'" if layer else ""

        # Query Expansion: генерируем варианты запроса
        if expand:
            query_variants = _expand_query(query, max_expansions=3)
            if self._ru_synonyms:
                from .synonyms_ru import expand_ru_variants

                query_variants = expand_ru_variants(
                    query, query_variants, max_expansions=4
                )
        else:
            query_variants = [query]

        # === Multi-Bucket RAG (v2.6.0): Safety Cap для overfetch ===
        perf_config = get_config().performance
        # raw_limit всегда >= 1 и <= MAX_RERANKER_INPUT, даже при limit=0/1
        raw_limit = min(
            max(limit * perf_config.overfetch_factor, 1),
            MAX_RERANKER_INPUT,
        )

        # Собираем результаты от всех вариантов
        all_bm25_results = []
        all_dense_results = []
        all_fts5_results: List[dict] = []
        query_vector = None  # для MMR

        # ── Tracer: query expansion ──
        if tracer:
            tracer.record_query_expansion(query_variants)

        for variant in query_variants:
            # BM25 поиск (sparse) — пост-фильтрация по layer
            bm25_results = await self._bm25_search_async(variant, limit=raw_limit)
            if tracer:
                tracer.record_bm25_batch(bm25_results)
            if layer:
                bm25_results = [
                    r
                    for r in bm25_results
                    if r.get("metadata", {}).get("layer") == layer
                ]
            all_bm25_results.extend(bm25_results)

            # Векторный поиск (dense) — с prefilter в LanceDB
            # (варианты синонимов дают те же эмбеддинги)
            # MSCODEBASE_DENSE_OFF=true (E28, Фаза 3): гасит dense-тир целиком —
            # и эмбеддинг запроса, и vector search. Default OFF.
            if variant == query and not all_dense_results and not self._dense_off:
                try:
                    # ── Embedding cache ──
                    query_hash = _cache_key(variant)
                    with self._embedding_cache_lock:
                        cached_vector = self._embedding_cache.get(query_hash)
                        if cached_vector is not None:
                            self._embedding_cache.move_to_end(query_hash)

                    if cached_vector is not None:
                        query_vector = cached_vector
                        logger.debug(f"[Cache] Embedding HIT: {variant[:40]}...")
                    else:
                        embed_async = getattr(self.embedder, "embed_batch_async", None)
                        if embed_async is not None and inspect.iscoroutinefunction(embed_async):
                            query_vectors = await embed_async([variant], is_query=True)
                            query_vector = query_vectors[0] if query_vectors else None
                        else:
                            query_vector = self.embedder.embed(variant)
                        if query_vector:
                            with self._embedding_cache_lock:
                                if len(self._embedding_cache) >= self._embedding_cache_max:
                                    self._embedding_cache.popitem(last=False)  # evict oldest
                                self._embedding_cache[query_hash] = query_vector
                    # Dense-поиск — при ЛЮБОМ источнике вектора (кэш-хит или свежий
                    # эмбеддинг). Ранее выполнялся только в else-ветке: кэш-хит
                    # молча терял vector-тир (KNOWN_ISSUES#2026-08-11).
                    if query_vector is not None:
                        dense_results = await self._vector_search_async(
                            query_vector, limit=raw_limit, filter_expr=filter_expr
                        )
                        all_dense_results = [
                            r for r in dense_results if "error" not in r
                        ]
                    if tracer:
                        tracer.record_dense_batch(all_dense_results)
                except Exception as e:
                    logger.warning(f"Не удалось выполнить dense поиск: {e}")

        # FTS5 (full-text) — build вне таймаута, поиск под wait_for(2s).
        # Замер 2026-09-28: холодный build (to_pandas всего индекса) = 2.47s >
        # 2.0s — первый поиск в свежем процессе МОЛЧА терял FTS-тир
        # (flaky A/B: пилот 18/20 vs 8/20 на тех же запросах). Build идемпотентен
        # (double-checked lock в _build_fts5_index), поиск — быстрый (~0.05s).
        await asyncio.to_thread(self._build_fts5_index)
        try:
            fts5_raw = await asyncio.wait_for(
                self._fts5_search_async(query, limit=raw_limit * 2),
                timeout=2.0,
            )
            all_fts5_results.extend(fts5_raw)
        except asyncio.TimeoutError:
            logger.warning("FTS5 search timed out (>2s), skipping FTS5 tier")
        except Exception as e:
            logger.debug(f"FTS5 search error: {e}")
        seen_keys = set()
        unique_bm25 = []
        for r in all_bm25_results:
            key = f"{r['metadata']['file']}:{r['metadata']['chunk_index']}"
            if key not in seen_keys:
                seen_keys.add(key)
                unique_bm25.append(r)

        # Symbol Graph Path (Вариант А): детерминированный бакет в RRF.
        # Для NL/сложных запросов graph_results=[] → поведение идентично 3-way.
        # Пропускаем граф-вызов для чистого NL (экономим ~6ms на каждом поиске).
        _symbolish = bool(re.search(r"[_\.::/]", query)) or _IDENTIFIER_QUERY_RE.match(_q_strip)
        graph_results = self._graph_stage(query, raw_limit, layer=layer) if _symbolish else []

        if use_rrf:
            rrf_results = reciprocal_rank_fusion_3way(
                unique_bm25, all_dense_results, all_fts5_results, raw_limit,
                graph_results=graph_results,
            )
            if tracer:
                tracer.record_rrf(rrf_results)
        else:
            reranked = self._reranker.rerank_results(
                query, unique_bm25, all_dense_results, limit=raw_limit
            )
            rrf_results = [
                {
                    "text": res["text"],
                    "metadata": res["metadata"],
                    "bm25_score": res.get("bm25_score", 0.0),
                    "dense_score": res.get("dense_score", 0.0),
                    "final_score": res.get("final_score", 0.0),
                }
                for res in reranked
            ]

        # === v3.2.1 B1: Auto-detect intent ===
        if intent_hint == "auto":
            intent_hint = auto_detect_intent(query)
            if intent_hint != "auto":
                logger.debug(f"[Intent] {query[:40]}... → {intent_hint}")

        # === Multi-Bucket RAG: Soft Weighting + Cut to limit ===
        rrf_results = apply_bucket_weights(rrf_results, intent_hint)
        if tracer:
            tracer.record_bucket(rrf_results, intent_hint)

        # === v3.0: Co-change boost (git coupling) ===
        # Копируем результаты перед модификацией для Co-change boost.
        # Используем id()-индекс для быстрого поиска (chunk может быть изменён _apply_co_change_boost).
        _cc_before = {id(r): dict(r) for r in rrf_results} if tracer else None
        rrf_results = self._apply_co_change_boost(rrf_results)
        if tracer and _cc_before:
            _boosts = {}
            for ch in rrf_results:
                key = f"{ch.get('metadata', {}).get('file', '?')}:{ch.get('metadata', {}).get('chunk_index', '?')}"
                before = _cc_before.get(id(ch), {}).get("final_score", 0) or 0
                after = ch.get("final_score", 0) or 0
                if before > 0:
                    _boosts[key] = after / before
                else:
                    _boosts[key] = 1.0
            tracer.record_co_change(rrf_results, _boosts)

        # E33: deterministic non-code demotion in the fused pool (before cut).
        if self._demote_non_code:
            _prefixes = _NON_CODE_PREFIXES
            if self._demote_intent_aware:
                _d_intent = (
                    auto_detect_intent(query)
                    if intent_hint == "auto"
                    else intent_hint
                )
                if _d_intent == "docs":
                    _prefixes = tuple(
                        p for p in _NON_CODE_PREFIXES if p != "docs/"
                    )
            for r in rrf_results:
                meta = r.get("metadata") or {}
                f = str(meta.get("file", "") or "").replace("\\", "/")
                if f.startswith(_prefixes):
                    r["final_score"] = (r.get("final_score", 0.0) or 0.0) * 0.3

        # Сортируем и обрезаем (чистый Python, на 30 элементах — микросекунды)
        rrf_results.sort(key=lambda x: x.get("final_score", 0.0), reverse=True)
        pre_rerank_results = rrf_results[:limit]

        # === v3.2.1: MMR diversification (убирает дубли, сохраняя релевантность) ===
        # v3.4 (C-2/Qwen): перемещено ПОСЛЕ sort+cut — раньше финальный sort
        # по final_score отменял MMR-переупорядочивание. Теперь при отсутствии
        # reranker'а MMR-порядок доживает до выдачи без искажения скоров.
        _mmr_before = list(pre_rerank_results) if tracer else None
        pre_rerank_results = apply_mmr_diversity(
            pre_rerank_results,
            query_vector=query_vector,
            lambda_param=0.6,
            top_k=limit,
        )
        if tracer and _mmr_before:
            tracer.record_mmr(_mmr_before, pre_rerank_results, lambda_param=0.6)

        # === P2 (2026-09-28): identifier-token anchors at PRE-RERANK pool ===
        # O1 boosts exact matches inside the pool but cannot rescue chunks that
        # never enter it (P2 gold at BM25#126/FTS#74 vs [:limit] cut). Anchors
        # resolve exact-symbol chunks directly (single-token FTS, ~70ms warm)
        # and append them pre-rerank; O1 then boosts exact matches as usual.
        pre_rerank_results = await self._anchor_identifier_chunks_async(
            pre_rerank_results, query, limit
        )

        # === P3 (2026-09-29): module-head anchors at PRE-RERANK pool ===
        # The reranker scores docstring heads highest (probes in
        # experiments/reranker_p3/), but RRF surfaces code chunks only —
        # the head of each candidate file is anchored so it reaches the
        # reranker; O1/doc-guard/caps conventions inherited from P2.
        if self._p3_anchor:
            pre_rerank_results = await self._anchor_module_head_chunks_async(
                pre_rerank_results, query, limit
            )

        # === O1 (2026-09-28): rare-identifier boost at PRE-RERANK pool (D3) ===
        # Runs here — after sort+cut/MMR, before the reranker — never post-cut:
        # the x100 guarantees a rare exact symbol match survives the reranker's
        # top_n cut; the reranker itself still re-sorts by its own scores.
        # (On PR52 this site hosts anchor_tier_winners; O1 composes after it.)
        pre_rerank_results = self._apply_o1_identifier_boost(
            pre_rerank_results, query
        )

        # Мульти-провайдерный реранкинг (Ollama / LM Studio) — опциональный
        # Реранкер перезаписывает final_score своими семантическими весами
        _pre_rerank = list(pre_rerank_results) if tracer else None
        if self._resolve_ondemand_rerank(rerank) and pre_rerank_results:
            # Фаза 2 (E25): on-demand cosine вместо BGE — параллельный путь,
            # включается только флагом. При ошибке — пул как есть (как BGE).
            final_results = await self._apply_ondemand_reranker_async(
                query, pre_rerank_results, limit
            )
        else:
            final_results = await self._apply_multi_reranker_async(
                query, pre_rerank_results, limit
            )
        if tracer and _pre_rerank:
            tracer.record_reranker(_pre_rerank, final_results)

        # BS-2/BS-4 (аудит Bot_snow): точные совпадения имени и дедуп дублей
        # одного (файл, символ) — см. helpers выше.
        final_results = _boost_exact_name_matches(final_results, query)
        final_results = _dedupe_by_symbol(final_results)

        # Фильтрация по времени (since/before) — чистый Python
        if tracer:
            tracer.record_final(final_results)

        # ── v3.3.2: Token Savings (CRG pattern) ───────────────────────────────
        token_savings = calculate_token_savings(final_results)
        for r in final_results:
            r["_token_savings"] = token_savings

        # === Late Enrichment (WS3, эксперимент): флаг MSCODEBASE_LATE_ENRICHMENT ===
        if self._late_enrichment and final_results:
            _t_enrich = time.perf_counter()
            final_results = self._late_enrich_results(final_results, query)
            if tracer:
                tracer.record_stage_timing(
                    "enrichment_ms", (time.perf_counter() - _t_enrich) * 1000
                )

        # === Security metadata (WS7): trust + instruction-флаги ===
        if final_results:
            final_results = self._stamp_security_metadata(final_results)

        return _filter_by_time(final_results, since=since, before=before)

    # === mode=ask: генерация ответа через phi-4 ===
    async def ask_async(self, query: str, limit: int = 5) -> str:
        """mode=ask: поиск + генерация ответа через phi-4.

        Args:
            query: Поисковый запрос
            limit: Максимум чанков для контекста

        Returns:
            Ответ phi-4 с цитатами или fallback на обычный поиск.
        """
        try:
            # Шаг 1: ищем релевантные чанки
            results = await self.hybrid_search_async(
                query, limit=limit, intent_hint="auto"
            )
            if not results:
                return _(
                    "🔍 По запросу ничего не найдено (база пуста или эмбеддер недоступен)."
                )

            # Шаг 2: собираем контекст
            context_parts = []
            for i, r in enumerate(results, 1):
                file_path = r.get("metadata", {}).get("file", "unknown")
                text = r.get("text_full") or r.get("text", "")
                context_parts.append(f"[Чанк {i}] File: {file_path}\n```\n{text}\n```")
            context = "\n---\n".join(context_parts)

            # Шаг 3: системный промпт (phi-4-mini-instruct)
            # Температура минимальна, stop-токены предотвращают зацикливание/повторы.
            system_prompt = (
                "You are a precise coding assistant for the MSCodeBase repository.\n"
                "Rules:\n"
                "1. Answer ONLY from the provided code chunks.\n"
                "2. If the context does not contain the answer, write exactly: "
                "'В предоставленном контексте нет информации для ответа.'\n"
                "3. Cite files as (File: path).\n"
                "4. Answer in Russian, concisely, and stop after the answer.\n"
                "5. Do not repeat the question or add explanations beyond the answer.\n"
                "6. Do not invent code or facts not present in the context."
            )
            user_prompt = (
                f"Контекст кодовой базы:\n{context}\n\n"
                f"Вопрос: {query}\n\n"
                "Ответь кратко на русском языке, используя ТОЛЬКО контекст выше."
            )

            # Шаг 4: зовём phi-4 через LM Studio
            config = get_config()
            chat_url = (
                f"http://{config.embedding.lm_studio_host}:"
                f"{config.embedding.lm_studio_port}/v1/chat/completions"
            )
            payload = {
                "model": config.performance.ask_model,
                "messages": [
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": user_prompt},
                ],
                "temperature": 0.1,
                "max_tokens": 512,
                "stream": False,
                "stop": ["Контекст кодовой базы:", "Вопрос:", "\n\n\n"],
            }

            async with httpx.AsyncClient(
                timeout=config.performance.ask_timeout
            ) as client:
                resp = await client.post(chat_url, json=payload)
                if resp.status_code != 200:
                    logger.warning(
                        f"phi-4 вернул {resp.status_code}: {resp.text[:200]}"
                    )
                    return _("❌ LLM недоступен. Используйте mode=quality.")

                data = resp.json()
                answer = (
                    data.get("choices", [{}])[0]
                    .get("message", {})
                    .get("content", "")
                    .strip()
                )
                if not answer:
                    return _("❌ LLM вернул пустой ответ.")

                return _(
                    "🤖 **Ответ (phi-4):**\n\n{answer}\n\n"
                    "---\n*Ответ сгенерирован на основе {count} чанков кодовой базы.*",
                    answer=answer,
                    count=len(results),
                )

        except httpx.TimeoutException:
            logger.warning(
                f"phi-4 timeout ({config.performance.ask_timeout}s) для запроса: {query[:80]}"
            )
            return _("❌ LLM не ответил за отведённое время. Попробуйте mode=quality.")
        except Exception as e:
            logger.error(f"Ошибка в ask_async: {e}")
            return _("❌ Ошибка генерации ответа: {error}", error=str(e))

    def prefers_docs(self, query: str) -> bool:
        """Cheap docs/code routing by BM25 score margin (no LLM).

        E57: docs top score minus code top score > 4.0 gave 0 code false
        positives and +10 p.p. hit@1 (same-basename gold) on the 48-query panel.

        Russian questions are excluded (audit 2026-11-09): the code is English,
        so the only BM25 matches are `docs/ru/**`, every Russian question routed
        to docs-only and looked answered (0/3 gold). A question that explicitly
        asks for documentation keeps the docs route.
        """
        if re.search(r"[А-Яа-яЁё]", query or "") and not re.search(
            r"докум|инструкц|руководств|справк|\breadme\b|\bdocs?\b",
            query or "",
            re.I,
        ):
            return False
        # C24 (audit 2026-12-03): an identifier-shaped lookup is not a docs
        # question. `real2-stress-0` is tokenized to `real2 OR stress OR 0`,
        # archive docs win the BM25 margin (14.03 vs 0.73 on the real index),
        # and the docs-only route hides the code the caller asked for. The
        # check is per token, so "real2-stress-0 usage" is covered too.
        if _looks_like_identifier_lookup(query):
            return False
        store = getattr(self, "_chunk_store", None)
        if store is None or not (query or "").strip():
            return False
        try:
            raw = store.search(query, limit=1000)
        except Exception as exc:
            logger.debug(f"prefers_docs failed: {exc}")
            return False
        docs_max = 0.0
        code_max = 0.0
        code_prefixes = (
            "src/", "tools/", "scripts/", "tests/",
            "adapters/", "extensions/", "deploy/", "examples/",
        )
        # Ambiguous hyphenated words ("background-color", "state-of-the-art")
        # are decided by the corpus: a literal occurrence in code means the
        # caller is naming code, not asking for prose.
        weak_tokens = _weak_identifier_tokens(query)
        for r in raw:
            meta = r.get("metadata") or {}
            fp = str(meta.get("file") or "").replace("\\", "/")
            score = float(r.get("final_score") or 0.0)
            is_doc_row = is_doc_path(fp)
            if is_doc_row:
                docs_max = max(docs_max, score)
            elif fp.lower().startswith(code_prefixes) or (
                "/" not in fp and fp.lower().endswith(".py")
            ):
                code_max = max(code_max, score)
            # The weak-token check is not limited to src/tools/scripts/tests:
            # a literal in adapters/, examples/ or a root .py is code too.
            # Root prose (README.md, AGENT_DIARY.md) is a doc, not code: an
            # occurrence there must not force the code-only route.
            if weak_tokens and not is_doc_row:
                text = str(r.get("text") or "").casefold()
                if any(token in text for token in weak_tokens):
                    return False
        return (docs_max - code_max) > self._docs_margin

    def search_docs(self, query: str, limit: int = 5) -> List[Dict[str, Any]]:
        """Docs-only FTS5 channel for explicit ``intent="docs"``.

        E56: docs are absent from the hybrid candidate pool; a dedicated
        ``docs/**`` FTS query is cheap (~50 ms) and needs no LLM/router.
        Returns results in BM25 order, one chunk per file.
        """
        store = getattr(self, "_chunk_store", None)
        if store is None or not (query or "").strip():
            return []
        try:
            raw = store.search(query, limit=max(limit * 8, 40))
        except Exception as exc:
            logger.debug(f"search_docs failed: {exc}")
            return []
        # Collapse language variants of the same doc (docs/en/X, docs/ru/X, ...)
        # so one document does not occupy 3 of 5 slots. Prefer the query language.
        langs = {"en", "ru", "zh", "de", "es", "fr", "ja", "ko", "pt", "it"}
        prefer = "ru" if re.search(r"[А-Яа-яЁё]", query or "") else "en"

        def _key(fp: str) -> str:
            parts = fp.split("/")
            if len(parts) >= 3 and parts[0] == "docs" and parts[1] in langs:
                return "docs/__lang__/" + "/".join(parts[2:])
            return fp

        order: List[str] = []
        chosen: Dict[str, Dict[str, Any]] = {}
        chosen_lang: Dict[str, str] = {}
        for r in raw:
            meta = r.get("metadata") or {}
            fp = str(meta.get("file") or "").replace("\\", "/")
            # Same predicate as the router: a root README selected by
            # `prefers_docs` must be returnable here, not filtered away.
            if not is_doc_path(fp):
                continue
            key = _key(fp)
            parts = fp.split("/")
            lang = parts[1] if len(parts) >= 3 and parts[0] == "docs" else ""
            item = dict(r)
            item["source"] = "docs_fts"
            if key not in chosen:
                chosen[key] = item
                chosen_lang[key] = lang
                order.append(key)
            elif lang == prefer and chosen_lang[key] != prefer:
                chosen[key] = item
                chosen_lang[key] = lang
            if len(order) >= limit * 2:
                break
        out = [chosen[k] for k in order[:limit]]
        return out

    def search(
        self,
        query: str,
        limit: int = 5,
        since: Optional[str] = None,
        before: Optional[str] = None,
        layer: Optional[str] = None,
    ) -> str:
        """Гибридный поиск для MCP-инструмента search_code.

        Args:
            query: Поисковый запрос
            limit: Максимум результатов
            since: ISO datetime — только чанки проиндексированные после
            before: ISO datetime — только чанки проиндексированные до
            layer: Фильтрация по архитектурному слою (core/mcp/utils/tests/...)
        """
        try:
            results = self.hybrid_search(
                query, limit=limit, since=since, before=before, layer=layer
            )
            # Graph context expansion для auto-simple (Задача 5/5):
            # граф участвует в каждом запросе, не только quality/deep.
            results = self._expand_graph_context(results, query)
            if not results:
                return _(
                    "🔍 По запросу ничего не найдено (база пуста или эмбеддер недоступен)."
                )

            output = [
                f"📊 Найдено {len(results)} релевантных фрагментов кода (гибридный поиск):\n"
            ]
            for i, res in enumerate(results, 1):
                # Используем text_full если есть (полный код функции), иначе text
                code_text = res.get("text_full") or res["text"]
                output.append(
                    f"{i}. 📄 {res['metadata']['file']} [Чанк #{res['metadata']['chunk_index']}]\n"
                    f"```\n{code_text}\n```\n"
                )
                # Связи из графа вызовов (если найдены)
                callers = res.get("metadata", {}).get("callers")
                if callers:
                    caller_names = ", ".join(c.get("symbol", "?") for c in callers[:3])
                    output.append(f"🔗 Вызывается из: {caller_names}\n")
                output.append(f"{'-' * 60}\n")
            return "".join(output)
        except Exception as e:
            return _("❌ Search engine error: {error}", error=str(e))

    def invalidate_cache(self) -> None:
        """Сбрасывает кэш результатов поиска (P2-5 audit).

        Вызывать после reindex/переиндексации, чтобы поиск не возвращал
        stale-данные. Дополнительно к TTL 30с.
        """
        with self._cache_lock:
            self._cache.clear()

    def search_with_mode(
        self,
        query: str,
        mode: str = "quality",
        limit: int = 10,
        layer: Optional[str] = None,
        intent_hint: str = "",
        explain: bool = False,
    ) -> Dict[str, Any]:
        """Поиск с выбором режима (fast/quality/deep).

        Args:
            query: Поисковый запрос
            mode: Режим поиска
                - fast: ~2300ms, только embedding + vector (ONNX CPU)
                - quality: ~5600ms, + reranker (ONNX CPU)
                - deep: ~2-5s, + graph analysis
                Timings with ONNX Runtime on CPU. LM Studio (GPU) can be faster.
            limit: Максимум результатов
            layer: Фильтрация по архитектурному слою (core/mcp/utils/tests/...)

        Returns:
            {
                results: [...],
                mode: str,
                timing_ms: {...},
                cache_hit: bool,
            }
        """

        t0 = time.perf_counter()
        timing = {}
        cache_hit = False

        # ── Tracer for explainability ──
        tracer = SearchTracer(query, enabled=explain) if explain else None

        # Reindex fast-fail (инцидент 2026-08-13): fast-ветка (vector+FTS5) шла
        # в БД напрямую и висела на lock'ах индексации (search_code таймаутил).
        # Мгновенный пустой ответ — как hybrid_search (chunkhound guard).
        if self._reindex_fast_fail():
            return {
                "results": [],
                "mode": mode,
                "timing_ms": {"total_ms": 0.0},
                "cache_hit": False,
                "model_info": None,
                "rerank_timing": {},
                "trace": tracer.to_dict() if tracer else None,
            }

        # Проверяем кэш (изолируем по режиму, запросу, лимиту, слою и intent)
        cache_key = f"{mode}:{query}:{limit}:{layer or ''}:{intent_hint}"
        with self._cache_lock:
            cached = self._cache.get(cache_key)
            if cached is not None:
                ts, results = cached
                if time.monotonic() - ts <= self._cache_ttl_sec:
                    cache_hit = True
                    timing["total_ms"] = (time.perf_counter() - t0) * 1000
                    return {
                        "results": results,
                        "mode": mode,
                        "timing_ms": timing,
                        "cache_hit": cache_hit,
                        "model_info": self._multi_reranker.model_info
                        if self._multi_reranker
                        else "cached",
                        "rerank_timing": getattr(self, "_last_rerank_timing", {}),
                        "trace": tracer.to_dict() if tracer else None,
                    }
                # P2-5 audit: истёкший entry удаляем
                del self._cache[cache_key]

        results = []

        _esc = IndexerTableMixin._escape_sql_value(layer)
        filter_expr = f"layer = '{_esc}'" if layer else ""

        if mode == self.MODE_FAST:
            # FAST: embed + vector + FTS5 (без реранкера, но с bucketing)
            t1 = time.perf_counter()
            # E24 (2026-10-08): без обёртки смерть эмбеддера роняла весь fast
            # (10/10 ERR), тогда как quality деградирует (engine.py:963).
            # Контракт выравниваем: нет вектора — идём на FTS5+граф.
            try:
                query_vector = self.embedder.embed(query)
            except Exception as e:
                logger.warning(f"Fast mode: embedder unavailable, dense skipped: {e}")
                query_vector = None
            timing["embed_ms"] = (time.perf_counter() - t1) * 1000

            if query_vector:
                t1 = time.perf_counter()
                raw_results = self.vector_search(
                    query_vector, limit=limit, filter_expr=filter_expr
                )
                timing["search_ms"] = (time.perf_counter() - t1) * 1000
                # v2.6.0: Bucket weighting для fast mode
                results = apply_bucket_weights(raw_results, intent_hint)
                # _distance: меньше = ближе (cosine) → сортировка ПО ВОЗРАСТАНИЮ.
                # v3.4.1: было reverse=True — инверсия топ-результатов
                # (LanceDB сортирует ASC, комментарий выше утверждал обратное).
                results.sort(key=lambda x: x.get("final_score", 0.0))
            else:
                results = []

            # FTS5 (full-text) — синхронно (search_with_mode сам sync).
            # В fast-mode нет reranker, поэтому FTS5-метка гарантированно видна.
            # _fts5_search делает lazy build (~0.6s на первом вызове) — принимаем,
            # т.к. search_with_mode и так блокирующий (вызывается через asyncio.run).
            fts5_raw: List[dict] = []
            try:
                fts5_raw = self._fts5_search(query, limit=limit * 2)
                if fts5_raw:
                    # Сливаем dense + fts5 через 3-way RRF (bm25 пуст в fast-mode)
                    results = reciprocal_rank_fusion_3way([], results, fts5_raw, limit)
            except Exception as e:
                logger.debug(f"FTS5 search error in fast mode: {e}")

            # BS-2/BS-4: точные совпадения имени + дедуп (fast-mode не проходит
            # через hybrid_search_async, поэтому повторяем здесь).
            results = _boost_exact_name_matches(results, query)
            results = _dedupe_by_symbol(results)

            # A' (2026-08-17): идентификатор-запрос — возвращаем точные кодовые
            # совпадения из fts5-пула, если RRF+limit их выбросил: doc не занимает
            # топ вместо самого кода (Эмпир.: fast "PropagationEngine" → 5 doc + 1 code).
            results = _prepend_code_name_matches(results, fts5_raw, query, limit)

            # Symbol Graph Path (Вариант А, Step 2): детерминированные symbol-указатели
            # поверх fast-конвейера (short-circuit для identifier уже в hybrid-пути;
            # здесь — merge, т.к. fast-mode опционален и лёгкий).
            _gs = self._graph_stage(query, limit, layer=layer)
            if _gs:
                _have = {
                    (
                        _norm_result_file(r.get("metadata", {}).get("file")),
                        _norm_symbol_name(r.get("metadata", {}).get("symbol_name")),
                    )
                    for r in results
                }
                _fresh = [
                    r for r in _gs
                    if (
                        _norm_result_file(r["metadata"]["file"]),
                        _norm_symbol_name(r["metadata"].get("symbol_name")),
                    ) not in _have
                ]
                if _fresh:
                    results = _fresh + results
                    # The graph stage can re-add the same chunk under another
                    # symbol spelling; dedupe again after the merge.
                    results = _dedupe_by_symbol(results)

            # Graph context expansion для fast mode (Задача 5/5): связи из
            # графа вызовов (callers/callees) видны агенту без reranker'а.
            # Запускается ПОСЛЕ graph-merge, чтобы единым проходом обогатить
            # и symbol-указатели (Вариант А), и кодовые чанки.
            # Стоимость измерена ~7ms на 10 результатов (SQLite граф).
            t1 = time.perf_counter()
            results = self._expand_graph_context(results, query)
            timing["graph_expansion_ms"] = (time.perf_counter() - t1) * 1000

            # Final exact pass: graph expansion may prepend a substring symbol
            # (`_ensure_started`) above the exact one (`ensure_started`).
            results = _boost_exact_name_matches(results, query)
            results = _dedupe_by_symbol(results)

            # WS7: trust + instruction-флаги (fast-mode не идёт через hybrid).
            if results:
                results = self._stamp_security_metadata(results)

        elif mode == self.MODE_DEEP:
            # DEEP: quality + graph context
            t1 = time.perf_counter()
            results = self.hybrid_search(
                query, limit=limit, layer=layer, intent_hint=intent_hint, tracer=tracer
            )
            timing["search_ms"] = (time.perf_counter() - t1) * 1000

            # Graph context expansion: добавляем связанные символы из графа вызовов
            t1 = time.perf_counter()
            results = self._expand_graph_context(results, query)
            timing["graph_expansion_ms"] = (time.perf_counter() - t1) * 1000

        else:
            # QUALITY (default): hybrid with rerank
            t1 = time.perf_counter()
            results = self.hybrid_search(
                query, limit=limit, layer=layer, intent_hint=intent_hint, tracer=tracer
            )
            timing["search_ms"] = (time.perf_counter() - t1) * 1000

            # Graph context expansion для quality mode (было только для deep)
            t1 = time.perf_counter()
            results = self._expand_graph_context(results, query)
            timing["graph_expansion_ms"] = (time.perf_counter() - t1) * 1000

        timing["total_ms"] = (time.perf_counter() - t0) * 1000

        # Сохраняем в кэш (без tracer чтобы не кэшировать explain-данные)
        if not explain:
            with self._cache_lock:
                if len(self._cache) >= self._cache_max_size:
                    oldest_key = next(iter(self._cache))
                    del self._cache[oldest_key]
                self._cache[cache_key] = (time.monotonic(), results)

        # Добавляем trace в результат
        trace_dict = tracer.to_dict() if tracer else None
        if tracer:
            # Explain used to publish only total_ms, so "where did 5 s go?"
            # could not be answered from the tool (audit 2026-11-09).
            for _stage, _ms in timing.items():
                tracer.record_stage_timing(_stage, _ms)
            tracer.record_stage_timing("total_ms", timing.get("total_ms", 0))

        return {
            "results": results,
            "mode": mode,
            "timing_ms": timing,
            "cache_hit": cache_hit,
            "model_info": self._multi_reranker.model_info
            if self._multi_reranker
            else "no-reranker",
            "rerank_timing": getattr(self, "_last_rerank_timing", {}),
            "trace": trace_dict,
        }

    def context_search(self, selected_code: str, limit: int = 5) -> str:
        """Поиск похожего кода по выделенному фрагменту.

        Эмбеддит выделенный код и ищет семантически похожие чанки.
        Полезно для: поиска дубликатов, похожих реализаций, альтернативных подходов.

        Args:
            selected_code: Выделенный фрагмент кода
            limit: Максимальное число результатов
        """
        if self._reindex_fast_fail():
            return ""
        if not selected_code.strip():
            return _("❌ Empty code fragment for search.")

        try:
            query_vector = self.embedder.embed(selected_code)
            if not query_vector:
                return _("❌ Embedder unavailable. Cannot vectorize code.")

            results = self.vector_search(query_vector, limit=limit)
            results = [r for r in results if "error" not in r]

            if not results:
                return _("🔍 Similar code not found.")

            # Фильтруем точные совпадения (тот же текст = дубликат)
            unique_results = []
            seen_texts = set()
            for r in results:
                text_key = r["text"].strip()[:200]
                if (
                    text_key not in seen_texts
                    and r["text"].strip() != selected_code.strip()
                ):
                    seen_texts.add(text_key)
                    unique_results.append(r)

            if not unique_results:
                return _("🔍 Exact matches found, but no unique similar fragments.")

            output = [f"🔍 Найдено {len(unique_results)} похожих фрагментов кода:\n"]
            for i, res in enumerate(unique_results, 1):
                # Используем text_full если есть (полный код функции), иначе text
                code_text = res.get("text_full") or res["text"]
                # Smart truncation: up to 2000 chars
                if len(code_text) > 2000:
                    cut = code_text[:2000]
                    last_nl = cut.rfind("\n")
                    if last_nl > 1500:
                        cut = cut[:last_nl]
                    code_text = cut + "\n... [truncated]"
                output.append(
                    f"{i}. 📄 {res['metadata']['file']} [Chunk #{res['metadata']['chunk_index']}]\n"
                    f"```\n{code_text}\n```\n"
                    f"{'-' * 60}\n"
                )
            return "".join(output)
        except Exception as e:
            logger.error(f"Ошибка context_search: {e}")
            return _("❌ Code search error: {error}", error=str(e))







    def _layer_from_path(self, file_path: str) -> str:
        """Эвристический слой из пути файла (для metadata граф-результатов)."""
        p = (file_path or "").replace("\\", "/")
        if "/tests/" in p:
            return "tests"
        for layer in ("core", "mcp", "providers", "utils", "interfaces",
                     "sources", "adapters", "cli", "plugins"):
            if f"/{layer}/" in p:
                return layer
        return "src"

    def _graph_stage(self, query: str, limit: int, layer: Optional[str] = None) -> List[dict]:
        """Symbol Graph Path (Вариант А, Step 2): детерминированный первичный retrieval.

        Обходит PropertyGraph (`SymbolIndexAdapter.search_symbols`) и возвращает
        SymbolRef-указатели (symbol/file/line/kind) как search-result dict.

        Свойства:
        - Для NL-запросов search_symbols возвращает [] (не загрязняет выдачу) — Proof of Origin.
        - Граф недоступен (None / нет атрибута) → [] (graceful degradation).
        - Если указан `layer`, фильтрует результаты по слою.
        - Защита от перематчинга: сначала определения (is_definition), потом использования.
        """
        try:
            si = getattr(self.indexer, "_symbol_index", None)
            if si is None:
                si = getattr(self.indexer, "symbol_index", None)
            if si is None or not hasattr(si, "search_symbols"):
                return []
            refs = si.search_symbols(query, top_k=max(limit, 10))
            if not refs:
                return []
            # Deterministic order: definitions first, then exact symbol names,
            # then usages (matches the (is_definition, exact) sort key below).
            # `search_symbols` is substring-based; without this,
            # `_ensure_started` outranked `ensure_started` (live trial 2026-12-05).
            q_norm = _norm_symbol_name(query).lower()

            def _ref_rank(r) -> tuple:
                sym = _norm_symbol_name(getattr(r, "symbol", "")).lower()
                return (
                    0 if getattr(r, "is_definition", False) else 1,
                    0 if sym == q_norm else 1,
                )

            refs_sorted = sorted(refs, key=_ref_rank)
            out: List[dict] = []
            project_path = getattr(self.indexer, "project_path", None)
            from pathlib import Path as _Path

            from src.core.relpath import normalize_rel_path

            for ref in refs_sorted[:limit]:
                ref_file = str(ref.file_path or "")
                if ref_file:
                    try:
                        _p = _Path(ref_file)
                        if _p.is_absolute() and project_path:
                            ref_file = (
                                _p.resolve()
                                .relative_to(_Path(project_path).resolve())
                                .as_posix()
                            )
                        else:
                            ref_file = normalize_rel_path(ref_file)
                    except Exception:
                        try:
                            ref_file = normalize_rel_path(ref_file)
                        except Exception:
                            ref_file = ref_file.replace("\\", "/")
                ref_layer = self._layer_from_path(ref_file)
                if layer and ref_layer != layer:
                    continue

                # Hydrate the graph pointer with the real chunk text when the
                # SQLite store has it; otherwise keep the (short) pointer.
                hydrated = None
                if self._chunk_store is not None and ref_file:
                    try:
                        hydrated = self._chunk_store.get_symbol_chunk(
                            ref_file, ref.symbol
                        )
                        if hydrated is None and "." in str(ref.symbol):
                            hydrated = self._chunk_store.get_symbol_chunk(
                                ref_file, str(ref.symbol).rsplit(".", 1)[-1]
                            )
                        if hydrated is None:
                            hydrated = self._chunk_store.get_chunk_near_line(
                                ref_file, int(ref.line)
                            )
                    except Exception:
                        hydrated = None
                hmeta = (hydrated or {}).get("metadata") or {}
                text = (hydrated or {}).get("text") or (
                    f"{ref.kind} {ref.symbol}\n📍 {ref_file}:{ref.line}"
                )
                meta = {
                    "file": ref_file,
                    "chunk_index": int(
                        hmeta.get("chunk_index", -(10_000_000 + ref.line))
                    ),
                    "layer": ref_layer,
                    "symbol": ref.symbol,
                    "symbol_name": ref.symbol,
                    "line": ref.line,
                    "kind": ref.kind,
                    "graph_stage": True,
                    "is_symbol_ref": True,
                    "is_definition": ref.is_definition,
                }
                for k, v in hmeta.items():
                    meta.setdefault(k, v)
                meta.update({
                    "graph_stage": True,
                    "is_symbol_ref": True,
                    "is_definition": ref.is_definition,
                })
                out.append({
                    "text": text,
                    "text_full": (hydrated or {}).get("text_full") or text,
                    "metadata": meta,
                    "bm25_score": 0.0,
                    "dense_score": 0.0,
                    "fts5_score": 0.0,
                    "graph_score": 1.0 if ref.is_definition else 0.5,
                    "final_score": 1.0 if ref.is_definition else 0.5,
                })
            # E17 (TESTS-сигнал): если включён, добавить к найденным определениям
            # функций покрывающие их тесты. Пониженный graph_score (0.4) — тесты
            # не вытесняют функции; отдельный sentinel-диапазон (-20_000_000+line),
            # чтобы не коллайдить с symbol-указателями (-10_000_000) и чанками.
            if self._tests_signal and out:
                out = self._append_tests_signal(out, si)
            return out
        except Exception as e:
            logger.debug(f"graph_stage error: {e}")
            return []

    def _append_tests_signal(self, out: List[dict], si) -> List[dict]:
        """E17: добавляет покрывающие тесты (TESTS-рёбра) к найденным определениям.

        Def-рефы (is_definition=True) обогащаются тестами из PropertyGraph.
        Безопасно при отсутствии метода/графа/рёбер: возвращает out без изменений.
        """
        try:
            get_tests = getattr(si, "get_tests_for_symbol", None)
            if get_tests is None:
                return out

            test_limit = max(1, min(len(out), 6))  # потолок тестов на запрос
            result: List[dict] = []
            added = 0
            for r in out:
                result.append(r)
                meta = r.get("metadata", {})
                if not meta.get("is_definition") or added >= test_limit:
                    continue
                refs = get_tests(meta["symbol"], meta["file"], limit=3)
                for t in refs:
                    if added >= test_limit:
                        break
                    t_layer = self._layer_from_path(t.file_path)
                    result.append({
                        "text": f"test {t.symbol}\n📍 {t.file_path}:{t.line}",
                        "metadata": {
                            "file": t.file_path,
                            "chunk_index": -(20_000_000 + t.line),
                            "layer": t_layer,
                            "symbol": t.symbol,
                            "symbol_name": t.symbol,
                            "line": t.line,
                            "kind": t.kind,
                            "graph_stage": True,
                            "is_symbol_ref": True,
                            "is_definition": False,
                            "tests_signal": True,
                            "covers": meta["symbol"],
                        },
                        "bm25_score": 0.0,
                        "dense_score": 0.0,
                        "fts5_score": 0.0,
                        "graph_score": 0.4,
                        "final_score": 0.4,
                    })
                    added += 1
            return result
        except Exception as e:
            logger.debug(f"tests_signal error: {e}")
            return out

    def _expand_graph_context(
        self, results: List[dict], original_query: str
    ) -> List[dict]:
        """Расширяет результаты контекстом из графа вызовов (v3.0).

        Для каждого результата добавляет в metadata:
        - callers: список функций, которые вызывают этот символ
        - callees: список функций, которые вызывает этот символ

        Вместо создания синтетических [CALLER]-записей (как было раньше)
        обогащает существующие метаданные — агент видит связи прямо
        в ответе search_code без лишних вызовов.
        """
        try:
            expanded_results = list(results)

            # SymbolIndex для поиска связей (ленивый, может быть None)
            si = (
                getattr(self.indexer, "_symbol_index", None)
                if hasattr(self.indexer, "_symbol_index")
                else None
            )
            if si is None:
                # Пробуем достать через indexer.searcher.symbol_index
                try:
                    si = getattr(self.indexer, "symbol_index", None)
                except Exception as _si_err:
                    logger.debug(f"symbol_index fallback failed: {_si_err}")
                    si = None

            if si is None or not hasattr(si, "find_references"):
                return results

            for r in results[:10]:  # только топ-10 результатов
                meta = r.get("metadata", {})
                if not isinstance(meta, dict):
                    meta = {}

                # Имя символа: приоритет — из metadata (graph-stage / symbol-указатели),
                # иначе извлекаем из текста чанка (обратная совместимость).
                name = (
                    meta.get("symbol_name")
                    or meta.get("symbol")
                    or _extract_symbol_name(r.get("text", ""))
                )
                if not name or len(name) < 2:
                    continue

                # Находим callers (кто вызывает этот символ)
                refs = si.find_references(name)
                if not refs and "." in name:
                    # qualified-имя не резолвится (адаптер ключует reference по
                    # bare-имени) → фолбэк на последний компонент.
                    refs = si.find_references(name.rsplit(".", 1)[-1])
                callers_list = []
                for ref in refs[:3]:
                    if not ref.is_definition and ref.symbol != name:
                        callers_list.append({
                            "symbol": ref.symbol,
                            "file": ref.file_path,
                            "line": ref.line,
                        })
                if callers_list:
                    meta["callers"] = callers_list

                # Находим callees (что вызывает этот символ) из metadata
                callees_raw = meta.get("callees", "")
                if callees_raw and isinstance(callees_raw, str):
                    try:
                        callees_list = json.loads(callees_raw)
                        meta["callee_count"] = len(callees_list)
                    except (json.JSONDecodeError, TypeError):
                        pass

                r["metadata"] = meta

            return expanded_results
        except Exception as e:
            logger.debug(f"Graph context expansion error: {e}")
            return results

    def _late_enrich_results(self, results: List[dict], original_query: str) -> List[dict]:
        """Late enrichment (WS3, эксперимент): обогащает топ-N результатов.

        Концепция Late Code Chunking (ACL 2026): chunk не обязан быть
        самодостаточным — контекст добавляется ПОСЛЕ retrieval. Здесь
        обогащение дешёвое и безопасное: только метаданные из самого чанка,
        без зависимостей от графа (безопасно при любом состоянии consistency).

        Добавляет в metadata (НЕ меняет text/final_score):
        - module: модуль файла (путь без расширения, '/' -> '.')
        - parent_symbol: имя символа, извлечённое из текста чанка
        - imports: список импортов из metadata чанка (если индексированы)
        - chunk_headline: первая непустая строка (дешёвый заменитель summary)
        - enrichment_tokens: оценка добавленных токенов (chars/4)
        """
        try:
            enriched = list(results)
            total_chars = 0
            for r in enriched[:10]:
                meta = r.get("metadata", {})
                if not isinstance(meta, dict):
                    continue
                added: Dict[str, Any] = {}

                # module из пути файла.
                fpath = str(meta.get("file", "")).replace("\\", "/")
                if fpath and fpath != "unknown":
                    mod = fpath.rsplit("/", 1)[-1]
                    mod = mod.rsplit(".", 1)[0] if "." in mod else mod
                    added["module"] = mod

                # parent_symbol из текста чанка.
                text = r.get("text", "") or r.get("text_full", "")
                name = _extract_symbol_name(text) if text else None
                if name and len(name) >= 2:
                    added["parent_symbol"] = name

                # imports из metadata (если индексированы).
                imports = meta.get("imports")
                if imports:
                    if isinstance(imports, str):
                        try:
                            imports = json.loads(imports)
                        except (json.JSONDecodeError, TypeError):
                            imports = [imports]
                    if isinstance(imports, list):
                        added["imports"] = imports[:8]

                # headline: первая непустая строка чанка.
                if text:
                    for line in text.splitlines():
                        line = line.strip()
                        if line:
                            added["chunk_headline"] = line[:120]
                            break

                if added:
                    meta["context_extra"] = added
                    total_chars += sum(len(str(v)) for v in added.values())

            if total_chars:
                # Оценка добавленных токенов (chars/4) для эксперимента.
                for r in enriched[:10]:
                    meta = r.get("metadata", {})
                    if isinstance(meta, dict) and meta.get("context_extra"):
                        meta["enrichment_tokens"] = total_chars // 4

            if enriched and total_chars:
                logger.debug(
                    f"[LateEnrichment] {original_query[:40]!r}: +{total_chars} chars "
                    f"(~{total_chars // 4} tokens) на топ-{min(len(enriched), 10)}"
                )
            return enriched
        except Exception as e:
            logger.debug(f"Late enrichment error: {e}")
            return results

    def _stamp_security_metadata(self, results: List[dict]) -> List[dict]:
        """Trust + instruction-risk флаги на результаты (WS7).

        Адвизорная маркировка (SoK arXiv 2601.17548: фильтрация не работает —
        работает видимость): чанки недоверенного корня и тексты с инструкционными
        паттернами помечаются в metadata. Агент видит предупреждение и трактует
        чанк как ДАННЫЕ, а не authority (docs/TRUST_BOUNDARY.md).

        Никогда не блокирует выдачу; стоимость микросекундная (10×1KB, regex).
        """
        try:
            from pathlib import Path as _Path

            from src.core.instruction_scan import scan_instruction_risk
            from src.core.trust_boundary import classify

            root = getattr(self.indexer, "project_path", None)
            trust = classify(_Path(root) if root else _Path.cwd()).value
            for r in results:
                meta = r.get("metadata")
                if not isinstance(meta, dict):
                    continue
                meta.setdefault("trust", trust)
                text = r.get("text", "") or r.get("text_full", "")
                if text:
                    flags = scan_instruction_risk(text)
                    if flags:
                        meta["instruction_flags"] = flags
            return results
        except Exception as e:
            logger.debug(f"Security metadata stamp error: {e}")
            return results

    async def _ensure_multi_reranker_async(self) -> Optional[MultiProviderReranker]:
        """Ленивая thread-safe async инициализация мульти-провайдерного реранкера.

        Перед инициализацией проверяет, запущен ли llama-server с --reranking.
        Если процесс выгружен (idle timeout) — запускает его по требованию.
        Если запуск не удался — возвращает None с логом ошибки.
        """
        if self._multi_reranker_initialized:
            return self._multi_reranker

        if self._multi_reranker_lock is None:
            self._multi_reranker_lock = asyncio.Lock()

        async with self._multi_reranker_lock:
            # Double-check после захвата блокировки
            if self._multi_reranker_initialized:
                return self._multi_reranker

            # ─── Убеждаемся, что llama-server с --reranking запущен ───
            reranker_url = None
            try:
                from src.providers.reranker.llama_runner import get_global_runner

                runner = get_global_runner()
                status = await runner.ensure_reranker_started()
                if not status["success"]:
                    logger.warning(
                        f"Реренкер недоступен: {status.get('error', 'неизвестная ошибка')}. "
                        f"Quality mode будет без реранкинга (BM25+RRF)."
                    )
                    self._multi_reranker = None
                    return None
                # ─── Передаём ПРАВИЛЬНЫЙ URL реранкера (порт 8081, не 8080) ───
                reranker_url = runner.reranker_url
            except Exception as e:
                logger.warning(f"Не удалось проверить/запустить реранкер: {e}")
                # fall through — quality mode без реранкера

            try:
                reranker = MultiProviderReranker(llama_cpp_url=reranker_url)
                await reranker.initialize()
                self._multi_reranker = reranker
                return reranker
            except Exception as e:
                logger.warning(
                    f"Не удалось инициализировать MultiProviderReranker: {e}"
                )
                self._multi_reranker = None
                return None
            finally:
                self._multi_reranker_initialized = True

    async def _apply_ondemand_reranker_async(
        self,
        query: str,
        pool: List[dict],
        limit: int,
    ) -> List[dict]:
        """On-demand cosine-rerank (E25, Фаза 2): живые эмбеддинги вместо BGE.

        Берёт top-N fused-пула, эмбеддит [query]+texts ОДНИМ батчем и сортирует
        по косинусу. Ничего не пишет в индекс. При любой ошибке возвращает пул
        как есть (тот же контракт, что у BGE-фолбэка ниже).
        """
        t0 = time.perf_counter()
        try:
            top_n = max(1, min(self._ondemand_rerank_top_n, len(pool)))
            _, usable, texts, skipped = split_embed_inputs(
                query, pool[:top_n], max_chars=self._ondemand_rerank_max_chars
            )
            if not usable:
                return pool
            embed_async = getattr(self.embedder, "embed_batch_async", None)
            if embed_async is not None and inspect.iscoroutinefunction(embed_async):
                vectors = await embed_async(texts, is_query=False)
            else:
                vectors = self.embedder.embed_batch(texts)
            if not vectors or len(vectors) != len(texts):
                raise RuntimeError(
                    f"ondemand embed returned {len(vectors) if vectors else 0}/"
                    f"{len(texts)} vectors"
                )
            ranked = rerank_by_cosine(usable, vectors[0], vectors[1:], top_n=top_n)
            self._last_rerank_timing = {
                "mode": "ondemand_cosine",
                "ms": (time.perf_counter() - t0) * 1000,
                "skipped_no_text": skipped,
            }
            # Добираем хвост пула за пределами top-N в исходном порядке,
            # итог не длиннее limit (контракт как у BGE-пути).
            ranked_ids = {id(r) for r in ranked}
            tail = [r for r in pool if id(r) not in ranked_ids]
            return (ranked + tail)[: max(limit, 0)]
        except Exception as e:
            logger.warning(f"On-demand rerank ошибка: {e}. Fallback к RRF-порядку.")
            return pool

    async def _apply_multi_reranker_async(
        self,
        query: str,
        rrf_results: List[dict],
        top_n: int,
    ) -> List[dict]:
        """Асинхронный мульти-провайдерный реранкинг с кэшем."""
        self._last_rerank_timing = {}

        if not rrf_results:
            return rrf_results

        # ── Reranker cache ──
        chunk_keys = "|".join(
            f"{r.get('metadata', {}).get('file', '')}:{r.get('metadata', {}).get('chunk_index', '')}"
            for r in rrf_results[:top_n]
        )
        cache_key = _cache_key(query, chunk_keys, str(top_n))

        with self._reranker_cache_lock:
            cached = self._reranker_cache.get(cache_key)
        if cached is not None:
            logger.debug(f"[Cache] Reranker HIT: {len(cached)} results")
            return cached

        reranker = await self._ensure_multi_reranker_async()
        if reranker is None or not reranker.is_available:
            return rrf_results

        try:
            results = await reranker.rerank(query, rrf_results, top_n=top_n)
            if hasattr(reranker, "last_timing"):
                self._last_rerank_timing = reranker.last_timing
            # Сохраняем в кэш
            with self._reranker_cache_lock:
                if len(self._reranker_cache) >= self._reranker_cache_max:
                    self._reranker_cache.popitem(last=False)  # evict oldest
                self._reranker_cache[cache_key] = results
            return results
        except Exception as e:
            logger.warning(f"MultiProviderReranker ошибка: {e}. Fallback к RRF.")
            return rrf_results




# ── Assign scoring/utility functions as Searcher methods (backward compat) ──
Searcher._apply_co_change_boost = _apply_co_change_boost
Searcher._reciprocal_rank_fusion = staticmethod(reciprocal_rank_fusion)
Searcher._apply_bucket_weights = staticmethod(apply_bucket_weights)
Searcher._extract_key_terms = staticmethod(_extract_key_terms)
Searcher._extract_symbol_name = staticmethod(_extract_symbol_name)
