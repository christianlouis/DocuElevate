"""Meilisearch client utilities for full-text document search.

This module provides functions for indexing documents into Meilisearch
and searching across OCR text, AI metadata, filenames, and tags.

The search index is designed to support future RAG (Retrieval Augmented
Generation) workflows by storing full document text alongside structured
metadata fields.
"""

import logging
from collections.abc import Sequence
from typing import TYPE_CHECKING, Any, Optional

if TYPE_CHECKING:
    from app.models import FileRecord

logger = logging.getLogger(__name__)

# Index settings applied once at index creation / first use
_INDEX_SETTINGS = {
    "searchableAttributes": [
        "document_title",
        "original_filename",
        "ocr_text",
        "tags",
        "sender",
        "recipient",
        "document_type",
        "correspondent",
    ],
    "filterableAttributes": [
        "mime_type",
        "document_type",
        "language",
        "tags",
        "sender",
        "created_at_ts",
        "file_id",
        "ocr_text_length",
        "confidence_score",
        "is_private",
    ],
    "sortableAttributes": [
        "created_at_ts",
        "file_size",
        "confidence_score",
    ],
    "displayedAttributes": [
        "file_id",
        "original_filename",
        "document_title",
        "document_type",
        "tags",
        "sender",
        "recipient",
        "correspondent",
        "language",
        "reference_number",
        "mime_type",
        "file_size",
        "confidence_score",
        "created_at_ts",
        "ocr_text",
        "ocr_text_length",
        "is_private",
    ],
    "rankingRules": [
        "words",
        "typo",
        "proximity",
        "attribute",
        "sort",
        "exactness",
    ],
}


def _escape_filter_value(value: str) -> str:
    """Escape a string for Meilisearch quoted filter expressions."""
    return value.replace("\\", "\\\\").replace('"', '\\"')


# A search server that vanished must not hold up a worker or a request without end.
_DEFAULT_TIMEOUT_SECONDS = 60
_SEARCH_TIMEOUT_SECONDS = 10


def get_meilisearch_client(timeout: int = _DEFAULT_TIMEOUT_SECONDS) -> Any | None:
    """Return a configured Meilisearch client, or None if unavailable/disabled.

    Args:
        timeout: Request timeout in seconds. The default suits workers; a page that
            must still render when Meilisearch does not answer passes a shorter one.
    """
    try:
        import meilisearch

        from app.config import settings

        if not settings.enable_search:
            return None

        kwargs: dict[str, Any] = {"url": settings.meilisearch_url, "timeout": timeout}
        if settings.meilisearch_api_key:
            kwargs["api_key"] = settings.meilisearch_api_key

        client = meilisearch.Client(**kwargs)
        return client
    except ImportError:
        logger.warning("meilisearch package not installed; search disabled")
        return None
    except Exception as exc:
        logger.warning(f"Could not connect to Meilisearch: {exc}")
        return None


def _get_or_create_index(client: Any) -> Any:
    """Get the documents index, creating it with settings if it doesn't exist."""
    from app.config import settings

    index_name = settings.meilisearch_index_name
    try:
        index = client.get_index(index_name)
    except Exception:
        # Index doesn't exist – create it with file_id as primary key
        task = client.create_index(index_name, {"primaryKey": "file_id"})
        client.wait_for_task(task.task_uid)
        index = client.get_index(index_name)
        # Apply search settings
        try:
            task = index.update_settings(_INDEX_SETTINGS)
            client.wait_for_task(task.task_uid)
        except Exception as exc:
            logger.warning(f"Could not update Meilisearch index settings: {exc}")
    return index


def _build_document(file_record: "FileRecord", text: str, metadata: dict) -> dict:
    """Build a Meilisearch document from a FileRecord and extracted content."""

    tags = metadata.get("tags", [])
    if isinstance(tags, str):
        tags = [t.strip() for t in tags.split(",") if t.strip()]

    confidence_score = metadata.get("confidence_score")
    try:
        confidence_score = int(confidence_score) if confidence_score is not None else None
    except (TypeError, ValueError):
        confidence_score = None

    # Unix timestamp for sorting/filtering
    created_at_ts = 0
    if file_record.created_at:
        try:
            created_at_ts = int(file_record.created_at.timestamp())
        except Exception as ts_exc:  # noqa: BLE001
            logger.debug(f"Could not convert created_at to timestamp: {ts_exc}")

    return {
        "file_id": file_record.id,
        "original_filename": file_record.original_filename or "",
        "document_title": metadata.get("title") or metadata.get("filename") or file_record.original_filename or "",
        "document_type": metadata.get("document_type") or metadata.get("kommunikationsart") or "",
        "tags": tags,
        "sender": metadata.get("absender") or "",
        "recipient": metadata.get("empfaenger") or "",
        "correspondent": metadata.get("correspondent") or "",
        "language": metadata.get("language") or "",
        "reference_number": metadata.get("reference_number") or "",
        "mime_type": file_record.mime_type or "",
        "file_size": file_record.file_size or 0,
        "confidence_score": confidence_score,
        "created_at_ts": created_at_ts,
        "ocr_text": text or "",
        "ocr_text_length": len(text) if text else 0,
        "is_private": bool(getattr(file_record, "is_private", False)),
    }


def index_document(file_record: "FileRecord", text: str, metadata: dict) -> bool:
    """Index a document in Meilisearch.

    Args:
        file_record: FileRecord ORM instance with at minimum .id set.
        text: Full OCR / extracted text for the document.
        metadata: AI-extracted metadata dict.

    Returns:
        True if indexing succeeded, False otherwise.
    """
    client = get_meilisearch_client()
    if client is None:
        return False

    try:
        index = _get_or_create_index(client)
        doc = _build_document(file_record, text, metadata)
        task = index.add_documents([doc])
        logger.info(f"Queued Meilisearch indexing for file_id={file_record.id} (task_uid={task.task_uid})")
        return True
    except Exception as exc:
        logger.warning(f"Meilisearch indexing failed for file_id={file_record.id}: {exc}")
        return False


def index_documents(documents: Sequence[tuple["FileRecord", str, dict]]) -> int:
    """Index a batch of documents in one Meilisearch update.

    The function waits for Meilisearch to finish the update before returning.
    This makes a reconciliation run safely resumable: a subsequent run only
    observes IDs that Meilisearch has actually committed.

    Returns:
        Number of documents committed to the index, or ``0`` on failure.
    """
    if not documents:
        return 0

    client = get_meilisearch_client()
    if client is None:
        return 0

    try:
        index = _get_or_create_index(client)
        payload = [_build_document(file_record, text, metadata) for file_record, text, metadata in documents]
        task = index.add_documents(payload)
        completed_task = client.wait_for_task(task.task_uid, timeout_in_ms=120_000)
        if completed_task.status != "succeeded":
            logger.warning(
                "Meilisearch batch task %s finished with status=%s",
                task.task_uid,
                completed_task.status,
            )
            return 0
        logger.info(
            "Committed %s document(s) to Meilisearch (task_uid=%s)",
            len(payload),
            task.task_uid,
        )
        return len(payload)
    except Exception as exc:
        logger.warning("Meilisearch batch indexing failed for %s document(s): %s", len(documents), exc)
        return 0


def delete_document(file_id: int) -> bool:
    """Remove a document from the Meilisearch index.

    Args:
        file_id: The database ID of the file to remove.

    Returns:
        True if deletion succeeded, False otherwise.
    """
    client = get_meilisearch_client()
    if client is None:
        return False

    try:
        from app.config import settings

        index = client.get_index(settings.meilisearch_index_name)
        task = index.delete_document(file_id)
        logger.info(f"Queued Meilisearch deletion for file_id={file_id} (task_uid={task.task_uid})")
        return True
    except Exception as exc:
        logger.warning(f"Meilisearch deletion failed for file_id={file_id}: {exc}")
        return False


#: Meilisearch returns at most this many hits per search (its default ``maxTotalHits``).
MAX_ID_HITS = 1000


#: Everything that can be searched except the text itself.
_HEADER_ATTRIBUTES = [
    "document_title",
    "original_filename",
    "tags",
    "sender",
    "recipient",
    "document_type",
    "correspondent",
]


def _id_search(query: str, file_ids: list[int], **options: Any) -> list[dict[str, Any]] | None:
    """Search within *file_ids* and return the hits, or ``None`` when the search service does not answer."""
    client = get_meilisearch_client(timeout=20)
    if client is None:
        return None
    try:
        result = _get_or_create_index(client).search(
            query,
            {
                "filter": f"file_id IN [{', '.join(str(int(file_id)) for file_id in file_ids)}]",
                "attributesToRetrieve": ["file_id"],
                **options,
            },
        )
    except Exception as exc:
        logger.warning("Meilisearch id search failed: %s", exc)
        return None
    return list(result.get("hits", []))


def search_document_ids(
    query: str, file_ids: list[int], *, matching_strategy: str = "all", header_only: bool = False
) -> list[tuple[int, float]] | None:
    """Return ``(file_id, score)`` for every match within *file_ids*, best first.

    Unlike :func:`search_documents` this returns up to :data:`MAX_ID_HITS` matches at once without any text, and
    ``None`` instead of an empty result when the search service does not answer. Snippets for so many documents
    would make the search many times slower; get them with :func:`search_snippets` for the few that are shown.
    With *header_only* the text of the documents is not searched (#1577).
    """
    if not file_ids:
        return []
    options: dict[str, Any] = {"attributesToSearchOn": _HEADER_ATTRIBUTES} if header_only else {}
    hits = _id_search(
        query, file_ids, limit=MAX_ID_HITS, matchingStrategy=matching_strategy, showRankingScore=True, **options
    )
    if hits is None:
        return None
    return [(int(hit["file_id"]), float(hit.get("_rankingScore") or 0.0)) for hit in hits]


def search_snippets(query: str, file_ids: list[int], *, matching_strategy: str = "all") -> dict[int, str]:
    """Return the text around the match for a few documents; empty when the search service does not answer."""
    if not file_ids:
        return {}
    hits = _id_search(
        query,
        file_ids,
        limit=len(file_ids),
        matchingStrategy=matching_strategy,
        attributesToCrop=["ocr_text"],
        cropLength=40,
    )
    return {
        int(hit["file_id"]): " ".join(str((hit.get("_formatted") or {}).get("ocr_text") or "").split())
        for hit in hits or []
    }


def _filter_expressions(
    *,
    file_ids: Optional[list[int]] = None,
    mime_type: Optional[str] = None,
    document_type: Optional[str] = None,
    language: Optional[str] = None,
    tags: Optional[str] = None,
    sender: Optional[str] = None,
    text_quality: Optional[str] = None,
    date_from: Optional[int] = None,
    date_to: Optional[int] = None,
) -> list[str]:
    """Build the Meilisearch filter of a search; all expressions have to match."""
    filters: list[str] = []
    if file_ids is not None:
        filters.append(f"file_id IN [{', '.join(str(file_id) for file_id in file_ids)}]")
    if mime_type:
        filters.append(f'mime_type = "{_escape_filter_value(mime_type)}"')
    if document_type:
        filters.append(f'document_type = "{_escape_filter_value(document_type)}"')
    if language:
        filters.append(f'language = "{_escape_filter_value(language)}"')
    if tags:
        filters.append(f'tags = "{_escape_filter_value(tags)}"')
    if sender:
        filters.append(f'sender = "{_escape_filter_value(sender)}"')
    if text_quality:
        # Translate text_quality labels into ocr_text_length ranges
        _tq_filters = {
            "no_text": "ocr_text_length = 0",
            "low": "ocr_text_length > 0 AND ocr_text_length < 500",
            "medium": "ocr_text_length >= 500 AND ocr_text_length < 2000",
            "high": "ocr_text_length >= 2000",
        }
        tq_expr = _tq_filters.get(text_quality)
        if tq_expr:
            filters.append(tq_expr)
    if date_from is not None:
        filters.append(f"created_at_ts >= {date_from}")
    if date_to is not None:
        filters.append(f"created_at_ts <= {date_to}")
    return filters


def search_ranked_ids(
    query: str, *, file_ids: list[int] | None = None, **filters: Any
) -> list[tuple[int, float]] | None:
    """Return ``(file_id, score)`` of the best matches, up to :data:`MAX_ID_HITS`, with the filters of a search.

    Takes the filters of :func:`search_documents`. Returns ``None`` when the search service does not answer.
    """
    if file_ids is not None and not file_ids:
        return []
    client = get_meilisearch_client(timeout=20)
    if client is None:
        return None
    params: dict[str, Any] = {
        "limit": MAX_ID_HITS,
        "attributesToRetrieve": ["file_id"],
        "showRankingScore": True,
    }
    expressions = _filter_expressions(file_ids=file_ids, **filters)
    if expressions:
        params["filter"] = " AND ".join(expressions)
    try:
        hits = _get_or_create_index(client).search(query, params).get("hits", [])
    except Exception as exc:
        logger.warning("Meilisearch ranked id search failed: %s", type(exc).__name__)
        return None
    return [(int(hit["file_id"]), float(hit.get("_rankingScore") or 0.0)) for hit in hits]


def search_documents(
    query: str,
    *,
    file_ids: Optional[list[int]] = None,
    mime_type: Optional[str] = None,
    document_type: Optional[str] = None,
    language: Optional[str] = None,
    tags: Optional[str] = None,
    sender: Optional[str] = None,
    text_quality: Optional[str] = None,
    date_from: Optional[int] = None,
    date_to: Optional[int] = None,
    sort_by: str = "relevance",
    sort_order: str = "desc",
    matching_strategy: str | None = None,
    page: int = 1,
    per_page: int = 20,
    timeout: int = _SEARCH_TIMEOUT_SECONDS,
) -> dict:
    """Search documents in Meilisearch.

    Args:
        query: Full-text search query string.
        file_ids: Optional allowlist of document IDs. This is used to scope
            retrieval before ranking in multi-user contexts.
        mime_type: Optional MIME-type filter.
        document_type: Optional document type filter.
        language: Optional language filter (ISO 639-1, e.g. "de").
        tags: Optional tag filter (exact match on a single tag).
        sender: Optional sender/absender filter (exact match).
        text_quality: Optional text quality filter: no_text, low, medium, high.
        date_from: Optional lower bound Unix timestamp for created_at.
        date_to: Optional upper bound Unix timestamp for created_at.
        sort_by: Relevance or a supported sortable document field.
        sort_order: Ascending or descending when ``sort_by`` is not relevance.
        matching_strategy: Optional Meilisearch term-matching strategy. Use
            ``"all"`` to require every query term, or ``"last"`` to retain
            Meilisearch's fallback behavior.
        page: 1-based page number.
        per_page: Results per page (max 100).
        timeout: Request timeout in seconds for this search.

    Returns:
        Dict with keys: results, total, page, pages, query.
        On any error the results are empty and ``unavailable`` is true.
    """
    empty: dict = {
        "results": [],
        "total": 0,
        "page": page,
        "pages": 0,
        "query": query,
        "sort_by": sort_by,
        "sort_order": sort_order,
    }

    client = get_meilisearch_client(timeout=timeout)
    if client is None:
        return empty

    try:
        index = _get_or_create_index(client)

        if file_ids is not None and not file_ids:
            return empty
        filters = _filter_expressions(
            file_ids=file_ids,
            mime_type=mime_type,
            document_type=document_type,
            language=language,
            tags=tags,
            sender=sender,
            text_quality=text_quality,
            date_from=date_from,
            date_to=date_to,
        )

        search_params: dict[str, Any] = {
            "offset": (page - 1) * per_page,
            "limit": per_page,
            "attributesToHighlight": ["document_title", "original_filename", "ocr_text", "tags"],
            "highlightPreTag": "<mark>",
            "highlightPostTag": "</mark>",
            "attributesToCrop": ["ocr_text"],
            "cropLength": 200,
            "showRankingScore": True,
            "showRankingScoreDetails": True,
        }

        if filters:
            search_params["filter"] = " AND ".join(filters)
        if matching_strategy in {"all", "last"}:
            search_params["matchingStrategy"] = matching_strategy

        sort_fields = {
            "created_at": "created_at_ts",
            "file_size": "file_size",
            "confidence_score": "confidence_score",
        }
        if sort_by in sort_fields:
            direction = "asc" if sort_order == "asc" else "desc"
            search_params["sort"] = [f"{sort_fields[sort_by]}:{direction}"]

        result = index.search(query, search_params)

        hits = result.get("hits", [])
        total = result.get("estimatedTotalHits", result.get("nbHits", len(hits)))

        # Attach highlights to each hit
        formatted_results = []
        for hit in hits:
            formatted = dict(hit)
            if "_rankingScore" in hit:
                formatted["ranking_score"] = hit["_rankingScore"]
            if "_rankingScoreDetails" in hit:
                formatted["ranking_details"] = hit["_rankingScoreDetails"]
                formatted["ranking_explanation"] = {
                    "source": "meilisearch",
                    "summary": "Meilisearch ranking score details for this result.",
                }
            # Include formatted (highlighted) snippets if available
            if "_formatted" in hit:
                formatted["_formatted"] = hit["_formatted"]
            # Exclude raw ocr_text from results (use _formatted snippet instead)
            formatted.pop("ocr_text", None)
            formatted.pop("_rankingScore", None)
            formatted.pop("_rankingScoreDetails", None)
            formatted_results.append(formatted)

        pages = (total + per_page - 1) // per_page if total > 0 else 0

        return {
            "results": formatted_results,
            "total": total,
            "page": page,
            "pages": pages,
            "query": query,
            "sort_by": sort_by,
            "sort_order": sort_order,
        }

    except Exception as exc:
        logger.warning(f"Meilisearch search failed for query '{query}': {exc}")
        return {**empty, "unavailable": True}
