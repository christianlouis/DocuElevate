"""Document similarity detection using text embeddings and cosine similarity.

Provides functions to generate text embeddings via the configured AI provider
(OpenAI-compatible) and compute cosine similarity scores between documents.
Embeddings are cached in the ``FileRecord.embedding`` column to avoid
redundant API calls.
"""

import json
import logging
import math
from typing import Any

from sqlalchemy.orm import Session

from app.config import settings
from app.utils.ai_training import ai_file_scope
from app.utils.tribe_usage import book_ai_call

logger = logging.getLogger(__name__)

EMBEDDING_MODEL_TOKEN_LIMITS = {
    "text-embedding-3-small": 8192,
    "text-embedding-3-large": 8192,
    "text-embedding-ada-002": 8192,
}
EMBEDDING_TOKEN_SAFETY_MARGIN = 64


def embeddings_would_leave_network() -> bool:
    """Return whether a local AI is configured while embeddings still point to OpenAI."""
    base_url = str(settings.openai_base_url or "").rstrip("/")
    return settings.ai_provider == "ollama" and base_url in ("", "https://api.openai.com/v1")


def _get_embedding_client() -> Any:
    """Create an OpenAI client for embedding generation.

    Returns:
        An ``openai.OpenAI`` client instance configured from application settings.

    Raises:
        RuntimeError: If the ``openai`` package is not installed, or a local AI is configured and
            the text would go to OpenAI.
    """
    try:
        import openai
    except ImportError as exc:
        raise RuntimeError("The 'openai' package is required for embedding generation") from exc

    from app.utils.ai_training import required_no_training_key

    base_url = str(settings.openai_base_url or "").rstrip("/")
    if embeddings_would_leave_network():
        # The operator chose a local AI. A left-over OpenAI key must not send document text out.
        raise RuntimeError(
            "AI_PROVIDER=ollama keeps documents on this network, so embeddings are not sent to OpenAI. "
            "Set EMBEDDING_PROVIDER=local, or OPENAI_BASE_URL to a server of your own."
        )
    uses_keyless_compatible_endpoint = bool(base_url and base_url != "https://api.openai.com/v1")

    return openai.OpenAI(
        # The OpenAI SDK requires a non-empty value even when a local or proxy
        # endpoint does not authenticate requests.  Never invent a credential
        # for the public OpenAI endpoint; the readiness probe must fail closed
        # there when no real key is configured.
        api_key=required_no_training_key()
        or settings.openai_api_key
        or ("not-required" if uses_keyless_compatible_endpoint else None),
        base_url=settings.openai_base_url,
    )


def _effective_embedding_token_limit(model: str, configured_limit: int) -> int:
    """Return a token limit that stays below known model context windows."""
    limit = max(1, int(configured_limit))
    normalized_model = model.lower()

    for model_name, model_limit in EMBEDDING_MODEL_TOKEN_LIMITS.items():
        if normalized_model.endswith(model_name):
            return min(limit, max(1, model_limit - EMBEDDING_TOKEN_SAFETY_MARGIN))

    return limit


def _truncate_utf8_bytes(text: str, max_bytes: int) -> str:
    """Safely truncate text by UTF-8 bytes without splitting a codepoint."""
    encoded = text.encode("utf-8")
    if len(encoded) <= max_bytes:
        return text
    return encoded[:max_bytes].decode("utf-8", errors="ignore")


def _truncate_text_for_embedding(text: str, model: str, configured_limit: int) -> str:
    """Truncate embedding input by tokens, with a safe fallback when unavailable."""
    token_limit = _effective_embedding_token_limit(model, configured_limit)
    if settings.ai_provider == "ollama":
        # tiktoken knows no local model and downloads its word list from the internet.
        return _truncate_utf8_bytes(text, token_limit)

    try:
        import tiktoken

        try:
            encoding = tiktoken.encoding_for_model(model)
        except KeyError:
            encoding = tiktoken.get_encoding("cl100k_base")

        if hasattr(encoding, "encode_ordinary"):
            tokens = encoding.encode_ordinary(text)
        else:
            tokens = encoding.encode(text, disallowed_special=())

        if len(tokens) <= token_limit:
            return text

        logger.debug(
            "Truncating embedding input from %d to %d tokens for model %s",
            len(tokens),
            token_limit,
            model,
        )
        return encoding.decode(tokens[:token_limit])
    except Exception as exc:
        logger.warning(
            "Falling back to UTF-8 byte truncation for embedding input because tokenization failed: %s",
            exc,
        )
        return _truncate_utf8_bytes(text, token_limit)


def local_embeddings_active() -> bool:
    """Return True when embeddings are computed on this machine's CPU."""
    return (getattr(settings, "embedding_provider", "api") or "api") == "local"


def embedding_signature() -> str:
    """Return the provider and model identifier stored next to every embedding.

    Vectors from different models live in different spaces, so similarity
    only compares vectors with the same signature, and a change of provider
    or model makes the backfill recompute the stored ones.
    """
    if local_embeddings_active():
        from app.utils.local_embeddings import signature

        return signature()
    return f"api:{settings.embedding_model}"


def signature_matches_condition(column: Any) -> Any:
    """SQL condition: the stored embedding was made with the current provider and model.

    Rows written before signatures existed (NULL) count as API vectors of the
    configured ``embedding_model``.
    """
    from sqlalchemy import or_

    current = embedding_signature()
    if current.startswith("api:"):
        return or_(column == current, column.is_(None))
    return column == current


def signature_stale_condition(column: Any) -> Any:
    """SQL condition: the stored embedding was made with another provider or model.

    The exact negation of :func:`signature_matches_condition`, written out so
    that NULL rows are classified correctly (SQL ``NOT`` of NULL is NULL).
    """
    from sqlalchemy import and_, or_

    current = embedding_signature()
    if current.startswith("api:"):
        return and_(column.isnot(None), column != current)
    return or_(column.is_(None), column != current)


def signature_is_current(stored: str | None) -> bool:
    """Python counterpart of :func:`signature_matches_condition`."""
    current = embedding_signature()
    if not isinstance(stored, str):
        return current.startswith("api:")
    return stored == current


def effective_near_duplicate_threshold() -> float:
    """Return the near-duplicate threshold for the active embedding provider."""
    if local_embeddings_active():
        return float(settings.local_near_duplicate_threshold)
    return float(settings.near_duplicate_threshold)


def generate_embedding(text: str, model: str | None = None, purpose: str = "document") -> list[float]:
    """Generate a text embedding vector.

    With ``EMBEDDING_PROVIDER=local`` the vector is computed on this
    machine's CPU and no text leaves it; otherwise the OpenAI-compatible
    API is called.

    Args:
        text: The input text to embed.  Truncated to stay within the
            model's context window based on ``settings.embedding_max_tokens``
            and the model tokenizer.
        model: The API embedding model to use.  When ``None`` (the default),
            the value of ``settings.embedding_model`` is used.  Ignored for
            local embeddings.
        purpose: ``"document"`` for stored texts, ``"query"`` for search
            queries.  Local models that are trained with prefixes use it.

    Returns:
        A list of floats representing the embedding vector.

    Raises:
        RuntimeError: If the OpenAI client cannot be created.
        Exception: If the API call fails.
    """
    if local_embeddings_active():
        from app.utils.local_embeddings import embed_texts

        return embed_texts([text], "query" if purpose == "query" else "document")[0]

    model = model or settings.embedding_model
    client = _get_embedding_client()
    truncated = _truncate_text_for_embedding(text, model, settings.embedding_max_tokens)
    logger.debug("Generating embedding for %d chars using model=%s", len(truncated), model)
    response = client.embeddings.create(input=truncated, model=model)
    book_ai_call(model, getattr(response, "usage", None))
    return response.data[0].embedding


def generate_embeddings(texts: list[str], model: str | None = None, purpose: str = "document") -> list[list[float]]:
    """Generate embeddings for a batch while preserving input order.

    Local embeddings never leave the machine, so they need no AI consent;
    API embeddings do.
    """
    if not texts:
        return []
    if local_embeddings_active():
        from app.utils.local_embeddings import embed_texts

        return embed_texts(texts, "query" if purpose == "query" else "document")

    from app.utils.ai_consent import ensure_ai_allowed

    ensure_ai_allowed("Embedding")
    model = model or settings.embedding_model
    client = _get_embedding_client()
    truncated = [_truncate_text_for_embedding(text, model, settings.embedding_max_tokens) for text in texts]
    logger.debug("Generating %d embeddings using model=%s", len(truncated), model)
    response = client.embeddings.create(input=truncated, model=model)
    book_ai_call(model, getattr(response, "usage", None))
    rows = list(response.data)
    if all(isinstance(getattr(row, "index", None), int) for row in rows):
        rows.sort(key=lambda row: row.index)
    return [row.embedding for row in rows]


def cosine_similarity(vec_a: list[float], vec_b: list[float]) -> float:
    """Compute cosine similarity between two vectors.

    Args:
        vec_a: First embedding vector.
        vec_b: Second embedding vector.

    Returns:
        A similarity score between 0 and 1.  Returns 0.0 if either vector
        has zero magnitude.
    """
    if len(vec_a) != len(vec_b):
        return 0.0

    dot_product = sum(a * b for a, b in zip(vec_a, vec_b, strict=True))
    magnitude_a = math.sqrt(sum(a * a for a in vec_a))
    magnitude_b = math.sqrt(sum(b * b for b in vec_b))

    if magnitude_a == 0.0 or magnitude_b == 0.0:
        return 0.0

    similarity = dot_product / (magnitude_a * magnitude_b)
    # Clamp to [0, 1] to handle floating-point drift
    return max(0.0, min(1.0, similarity))


def _get_cached_embedding(file_record: Any) -> list[float] | None:
    """Return the cached embedding for a file record, or ``None``.

    This is a **read-only** helper — it never triggers an API call.  Use
    :func:`compute_and_store_embedding` when you need to generate a new
    embedding.

    Args:
        file_record: A ``FileRecord`` instance (or any object with ``id``
            and ``embedding`` attributes).

    Returns:
        The parsed embedding vector, or ``None`` if no valid cached
        embedding exists.
    """
    raw = file_record.embedding if hasattr(file_record, "embedding") else None
    if not raw:
        return None
    if not signature_is_current(getattr(file_record, "embedding_model", None)):
        return None
    try:
        cached = json.loads(raw)
        logger.debug("Using cached embedding for file %s (%d dimensions)", file_record.id, len(cached))
        return cached
    except (json.JSONDecodeError, TypeError):
        logger.warning("Invalid cached embedding for file %s", file_record.id)
        return None


def compute_and_store_embedding(db: Session, file_record: Any) -> list[float] | None:
    """Generate an embedding for a file and persist it in the database.

    Called during document ingestion (Celery task) or via the manual
    ``POST /api/files/{id}/compute-embedding`` debug endpoint.  The
    similarity query path (:func:`find_similar_documents`) intentionally
    does **not** call this — it only reads pre-computed embeddings so
    that it returns instantly without blocking on external API calls.

    Args:
        db: Active database session.
        file_record: A ``FileRecord`` instance.

    Returns:
        The embedding vector, or ``None`` if the document has no OCR text
        or embedding generation fails.
    """
    # Return cached embedding if already present and made by the current model
    if file_record.embedding and signature_is_current(getattr(file_record, "embedding_model", None)):
        try:
            cached = json.loads(file_record.embedding)
            logger.debug("Embedding already cached for file %s (%d dims)", file_record.id, len(cached))
            return cached
        except (json.JSONDecodeError, TypeError):
            logger.warning("Invalid cached embedding for file %s, recomputing", file_record.id)

    # Need OCR text to generate an embedding
    if not file_record.ocr_text or not file_record.ocr_text.strip():
        logger.debug("No OCR text for file %s, cannot generate embedding", file_record.id)
        return None

    try:
        logger.info("Computing embedding for file %s (%d chars of OCR text)", file_record.id, len(file_record.ocr_text))
        with ai_file_scope(file_record.id):
            embedding = generate_embedding(file_record.ocr_text)
        # Persist in the database
        file_record.embedding = json.dumps(embedding)
        file_record.embedding_model = embedding_signature()
        db.commit()
        logger.info("Embedding computed and cached for file %s (%d dimensions)", file_record.id, len(embedding))
        return embedding
    except Exception as e:
        db.rollback()
        logger.error("Failed to generate embedding for file %s: %s", file_record.id, e)
        return None


# Keep the legacy alias so that existing callers (e.g. tests) keep working.
_get_or_compute_embedding = compute_and_store_embedding


def find_similar_documents(
    db: Session,
    file_id: int,
    limit: int = 5,
    threshold: float = 0.3,
    accessible_file_ids: list[int] | None = None,
) -> list[dict[str, Any]]:
    """Find documents similar to the given file using **pre-computed** embeddings.

    Only documents whose embeddings were already generated (during
    ingestion or via the debug endpoint) are considered.  No external API
    calls are made — the function reads cached vectors from the database
    and computes cosine similarity in-process.

    To keep memory usage bounded for large corpora (100 k+ documents) the
    candidate query fetches only the columns needed for scoring and
    iterates in chunks via ``yield_per``.

    Args:
        db: Active database session.
        file_id: The ID of the target ``FileRecord``.
        limit: Maximum number of similar documents to return.
        threshold: Minimum similarity score (0–1) to include in results.

    Returns:
        A list of dicts, each containing:
        - ``file_id``: The similar document's ID.
        - ``original_filename``: The document's original filename.
        - ``document_title``: The document's AI-extracted title (may be None).
        - ``similarity_score``: Cosine similarity (0–1, rounded to 4 decimals).
        - ``mime_type``: The document's MIME type.
        - ``created_at``: ISO-formatted creation timestamp.
    """
    from app.models import FileRecord

    # Get the target document's cached embedding (read-only, no API call)
    target = db.query(FileRecord).filter(FileRecord.id == file_id).first()
    if not target:
        return []

    target_embedding = _get_cached_embedding(target)
    if not target_embedding:
        logger.info("No cached embedding for target file %s — skipping similarity search", file_id)
        return []

    # Query only candidates that already have a pre-computed embedding.
    # Fetch only the columns needed for scoring to minimise memory use.
    # yield_per streams rows in chunks so we never materialise all 100k+
    # records at once.
    candidates = db.query(
        FileRecord.id,
        FileRecord.original_filename,
        FileRecord.document_title,
        FileRecord.mime_type,
        FileRecord.created_at,
        FileRecord.embedding,
    ).filter(
        FileRecord.id != file_id,
        FileRecord.embedding.isnot(None),
        FileRecord.embedding != "",
        signature_matches_condition(FileRecord.embedding_model),
    )
    if accessible_file_ids is not None:
        candidates = candidates.filter(FileRecord.id.in_(accessible_file_ids))
    candidates = candidates.yield_per(500)

    results: list[dict[str, Any]] = []
    for row in candidates:
        try:
            candidate_embedding: list[float] = json.loads(row.embedding)
        except (json.JSONDecodeError, TypeError):
            continue

        score = cosine_similarity(target_embedding, candidate_embedding)
        if score >= threshold:
            results.append(
                {
                    "file_id": row.id,
                    "original_filename": row.original_filename,
                    "document_title": row.document_title,
                    "similarity_score": round(score, 4),
                    "mime_type": row.mime_type,
                    "created_at": row.created_at.isoformat() if row.created_at else None,
                }
            )

    # Sort by similarity score descending
    results.sort(key=lambda x: x["similarity_score"], reverse=True)
    return results[:limit]
