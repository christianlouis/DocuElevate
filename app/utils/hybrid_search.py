"""Combine keyword search and search by meaning into one ranking (#871).

How a document is ranked, see also ``docs/SearchRanking.md``:

* **Keyword**: its place in the Meilisearch result.
* **Semantic**: its place among the documents whose text is closest in meaning.
* **Fields**: a bonus when the words of the query are in the title or file name,
  in the sender, or when a number of the query is the amount or the reference.
* **Recency**: an optional bonus for documents that arrived recently.

Places are combined, not raw scores, because the scores of the two searches are
not comparable. Everything in this module works on documents that the caller
has already been allowed to see.
"""

import json
import logging
import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from fastapi import Request
from sqlalchemy.orm import Session

from app.config import settings
from app.models import FileRecord
from app.utils.active_tribe import apply_tribe_view
from app.utils.meilisearch_client import search_documents, search_ranked_ids
from app.utils.similarity import cosine_similarity, generate_embedding, signature_matches_condition
from app.utils.user_scope import apply_owner_filter

logger = logging.getLogger(__name__)

# Damping of reciprocal rank fusion: how slowly the value of a place falls. 60 is the usual choice.
_RANK_DAMPING = 60
_TITLE_BONUS = 0.15
_SENDER_BONUS = 0.10
_NUMBER_BONUS = 0.20
_RECENCY_HALF_LIFE_DAYS = 365.0

# Passages asked from Qdrant, and documents kept from them.
_SEMANTIC_PASSAGES = 250
_SEMANTIC_DOCUMENTS = 50
# Without Qdrant the stored document vectors are compared one by one, so only the newest are used.
_CACHED_VECTORS = 1000
# Field bonuses are looked up for this many keyword results; the ones after that keep their order.
_FIELD_WINDOW = 200

_WORD_RE = re.compile(r"[^\W_]+", re.UNICODE)
_NUMBER_RE = re.compile(r"[\d.,]+")
# Longer digit runs are account numbers and the like, not amounts.
_MAX_AMOUNT_LENGTH = 20


@dataclass
class RankedDocument:
    """A document with the parts of its score."""

    file_id: int
    score: float = 0.0
    components: dict[str, dict[str, Any]] = field(default_factory=dict)


@dataclass(frozen=True)
class DocumentFields:
    """The fields of a document that can earn a bonus."""

    title: str = ""
    filename: str = ""
    sender: str = ""
    reference: str = ""
    amount: str = ""
    created_at: datetime | None = None


def _weight(value: Any) -> float:
    """Settings from the database are applied without the bounds of ``app.config``."""
    return max(0.0, min(float(value), 1.0))


def _words(text: str) -> set[str]:
    """Words worth comparing: numbers, and words of at least three letters."""
    return {
        word
        for word in _WORD_RE.findall(text.casefold())
        if len(word) >= 3 or any(character.isdigit() for character in word)
    }


def _cents(text: str) -> set[int]:
    """Read amounts in German and English notation, e.g. ``1.234,56``, ``1,234.56`` and ``89``."""
    amounts = set()
    for number in _NUMBER_RE.findall(text):
        number = number.strip(".,")
        if not number or len(number) > _MAX_AMOUNT_LENGTH:
            continue
        separator = max(number.rfind("."), number.rfind(","))
        decimals = number[separator + 1 :] if separator >= 0 else ""
        if 1 <= len(decimals) <= 2:
            whole = number[:separator]
        else:
            whole, decimals = number, ""
        amounts.add(int(whole.replace(".", "").replace(",", "") + decimals.ljust(2, "0")))
    return amounts


def _has_quoted_phrase(query: str) -> bool:
    """Whether the query contains a phrase in straight, English or German quotation marks."""
    if query.count('"') >= 2:
        return True
    start = min((position for mark in "„“" if (position := query.find(mark)) >= 0), default=-1)
    return start >= 0 and any(mark in query[start + 1 :] for mark in "“”")


def _compact(text: str) -> str:
    return "".join(_WORD_RE.findall(text.casefold()))


def _field_bonuses(query: str, fields: DocumentFields) -> dict[str, float]:
    """Return the bonus of each field that fits the query."""
    bonuses: dict[str, float] = {}
    words = _words(query)
    if words:
        for name, text, bonus in (
            ("title", f"{fields.title} {fields.filename}", _TITLE_BONUS),
            ("sender", fields.sender, _SENDER_BONUS),
        ):
            share = len(words & _words(text)) / len(words)
            if share:
                bonuses[name] = bonus * share
    reference = _compact(fields.reference)
    if len(reference) >= 4 and any(
        _compact(part) == reference for part in query.split() if any(character.isdigit() for character in part)
    ):
        bonuses["reference"] = _NUMBER_BONUS
    if fields.amount and _cents(query) & _cents(fields.amount):
        bonuses["amount"] = _NUMBER_BONUS
    return bonuses


def _recency(created_at: datetime | None, now: datetime) -> float:
    """1 for a document from today, half of it for every year of age."""
    if created_at is None:
        return 0.0
    if created_at.tzinfo is None:
        created_at = created_at.replace(tzinfo=timezone.utc)
    age_days = max(0.0, (now - created_at).total_seconds() / 86400)
    return float(0.5 ** (age_days / _RECENCY_HALF_LIFE_DAYS))


def hybrid_rank(
    query: str,
    keyword: Sequence[tuple[int, float]],
    semantic: Sequence[tuple[int, float]],
    fields: dict[int, DocumentFields] | None = None,
    *,
    now: datetime | None = None,
) -> list[RankedDocument]:
    """Combine two ranked lists of ``(file_id, score)`` with the bonuses, best first."""
    fields = fields or {}
    now = now or datetime.now(timezone.utc)
    semantic_weight = _weight(settings.hybrid_search_semantic_weight)
    recency_weight = _weight(settings.hybrid_search_recency_weight)
    combined: dict[int, RankedDocument] = {}
    for source, weight, results in (
        ("keyword", 1.0 - semantic_weight, keyword),
        ("semantic", semantic_weight, semantic),
    ):
        for rank, (file_id, raw_score) in enumerate(results, start=1):
            entry = combined.setdefault(file_id, RankedDocument(file_id))
            points = weight * (_RANK_DAMPING + 1) / (_RANK_DAMPING + rank)
            entry.score += points
            entry.components[source] = {"rank": rank, "raw_score": raw_score, "points": round(points, 6)}
    for file_id, entry in combined.items():
        document = fields.get(file_id)
        if document is None:
            continue
        bonuses = _field_bonuses(query, document)
        if recency_weight:
            bonuses["recency"] = recency_weight * _recency(document.created_at, now)
        for name, points in bonuses.items():
            entry.score += points
            entry.components[name] = {"points": round(points, 6)}
    return sorted(combined.values(), key=lambda entry: (-entry.score, entry.file_id))


def _allowed_documents(
    db: Session, request: Request, file_ids: Sequence[int], accessible: set[int] | None
) -> dict[int, DocumentFields]:
    """Read the fields of the documents the caller may see; the others are missing from the answer."""
    if accessible is not None:
        file_ids = [file_id for file_id in file_ids if file_id in accessible]
    if not file_ids:
        return {}
    rows = apply_tribe_view(
        apply_owner_filter(
            db.query(
                FileRecord.id,
                FileRecord.document_title,
                FileRecord.original_filename,
                FileRecord.ai_metadata,
                FileRecord.created_at,
            ).filter(FileRecord.id.in_(file_ids)),
            request,
        ),
        request,
    ).all()
    documents = {}
    for row in rows:
        try:
            metadata = json.loads(row.ai_metadata or "{}")
        except (TypeError, json.JSONDecodeError):
            metadata = {}
        if not isinstance(metadata, dict):
            metadata = {}
        documents[row.id] = DocumentFields(
            title=str(row.document_title or metadata.get("title") or ""),
            filename=str(row.original_filename or ""),
            sender=str(metadata.get("absender") or ""),
            reference=str(metadata.get("reference_number") or ""),
            amount=str(metadata.get("amount") or metadata.get("total_amount") or metadata.get("betrag") or ""),
            created_at=row.created_at,
        )
    return documents


def semantic_candidates(db: Session, request: Request, query: str) -> list[tuple[int, float]]:
    """Return the documents closest in meaning as ``(file_id, similarity)``, best first.

    Uses the passages in Qdrant when the vector index is on, else the stored
    vectors of the newest documents. The result still has to pass the access
    check of the caller.
    """
    if settings.vector_index_enabled:
        from app.api.knowledge import _qdrant_authorization_scope
        from app.utils.vector_index import QdrantVectorIndex

        best: dict[int, float] = {}
        for hit in QdrantVectorIndex().search(
            query, limit=_SEMANTIC_PASSAGES, **_qdrant_authorization_scope(db, request)
        ):
            file_id = (hit.get("payload") or {}).get("document_id")
            if isinstance(file_id, int):
                best[file_id] = max(best.get(file_id, 0.0), float(hit.get("score") or 0.0))
    else:
        query_vector = generate_embedding(query, purpose="query")
        rows = apply_tribe_view(
            apply_owner_filter(
                db.query(FileRecord.id, FileRecord.embedding).filter(
                    FileRecord.embedding.isnot(None),
                    FileRecord.embedding != "",
                    signature_matches_condition(FileRecord.embedding_model),
                ),
                request,
            ),
            request,
        )
        best = {}
        for row in rows.order_by(FileRecord.id.desc()).limit(_CACHED_VECTORS):
            try:
                best[row.id] = cosine_similarity(query_vector, json.loads(row.embedding))
            except (TypeError, ValueError):
                continue
    minimum = settings.rag_research_semantic_min_score
    ranked = [(file_id, round(score, 6)) for file_id, score in best.items() if score >= minimum]
    return sorted(ranked, key=lambda item: (-item[1], item[0]))[:_SEMANTIC_DOCUMENTS]


def keyword_only_reason(query: str, sort_by: str, *, ai_enabled: bool) -> str | None:
    """Say why a search has to stay a pure keyword search, or return ``None``."""
    if settings.hybrid_search_mode == "off":
        return "disabled"
    if sort_by != "relevance":
        return "sorted"
    if _has_quoted_phrase(query):
        return "quoted"
    return None if ai_enabled else "ai_disabled"


def ranked_search(
    db: Session,
    request: Request,
    query: str,
    *,
    semantic_only: bool,
    accessible_file_ids: list[int] | None,
    filters: dict[str, Any],
    page: int,
    per_page: int,
    debug: bool,
) -> dict[str, Any] | None:
    """Search by meaning, combined with keywords unless *semantic_only*.

    Returns the same shape as :func:`app.utils.meilisearch_client.search_documents`,
    or ``None`` when one of the two searches does not answer, so that the caller
    can fall back to the keyword search.
    """
    try:
        candidates = semantic_candidates(db, request, query)
    except Exception as exc:  # noqa: BLE001 - a missing AI provider or Qdrant must not break the search
        logger.warning("Search by meaning is unavailable: %s", type(exc).__name__)
        return None
    keyword = [] if semantic_only else search_ranked_ids(query, file_ids=accessible_file_ids, **filters)
    if keyword is None:
        return None

    accessible = None if accessible_file_ids is None else set(accessible_file_ids)
    wanted = [file_id for file_id, _score in candidates] + [file_id for file_id, _score in keyword[:_FIELD_WINDOW]]
    documents = _allowed_documents(db, request, list(dict.fromkeys(wanted)), accessible)
    semantic_ids = [file_id for file_id, _score in candidates if file_id in documents]
    if semantic_ids:
        # An empty query matches everything, so this applies the filters of the search page to the candidates.
        matching = search_ranked_ids("", file_ids=semantic_ids, **filters)
        if matching is None:
            return None
        kept = {file_id for file_id, _score in matching}
        semantic = [candidate for candidate in candidates if candidate[0] in kept]
    else:
        semantic = []

    ranked = hybrid_rank(query, keyword, semantic, documents)
    start = (page - 1) * per_page
    page_entries = ranked[start : start + per_page]
    return {
        "results": _page_results(query, page_entries, debug=debug),
        "total": len(ranked),
        "page": page,
        "pages": (len(ranked) + per_page - 1) // per_page,
        "query": query,
        "sort_by": "relevance",
        "sort_order": "desc",
        "mode": "semantic" if semantic_only else "hybrid",
    }


def _page_results(query: str, entries: list[RankedDocument], *, debug: bool) -> list[dict[str, Any]]:
    """Fetch what the page shows, with highlighted words for the documents that contain them."""
    hits: dict[int, dict[str, Any]] = {}
    with_words = [entry.file_id for entry in entries if "keyword" in entry.components]
    without_words = [entry.file_id for entry in entries if "keyword" not in entry.components]
    for text, file_ids in ((query, with_words), ("", without_words)):
        if file_ids:
            found = search_documents(text, file_ids=file_ids, page=1, per_page=len(file_ids))
            hits.update({int(hit["file_id"]): hit for hit in found["results"]})
    results = []
    for entry in entries:
        hit = hits.get(entry.file_id)
        if hit is None:
            continue
        sources = [name for name in ("keyword", "semantic") if name in entry.components]
        item = {**hit, "match_sources": sources, "hybrid_score": round(entry.score, 6)}
        if "keyword" not in sources:
            # The score of an empty query says nothing.
            for key in ("ranking_score", "ranking_details", "ranking_explanation"):
                item.pop(key, None)
        if debug:
            item["ranking_components"] = entry.components
        results.append(item)
    return results
