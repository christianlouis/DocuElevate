"""Optional chunk-level Qdrant index for retrieval-augmented applications.

The existing ``FileRecord.embedding`` remains the document-level vector used
for duplicate detection.  This module creates a separate, optional index of
overlapping OCR-text chunks so external assistants can retrieve precise,
source-backed passages without changing the stable ingestion pipeline.
"""

from __future__ import annotations

import hashlib
import logging
import time
import uuid
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Iterable

import requests

from app.config import settings
from app.utils.ai_training import ai_file_scope
from app.utils.similarity import embedding_signature, generate_embeddings, local_embeddings_active

logger = logging.getLogger(__name__)


# Chunks of a replacement stay in this state, and out of every search, until the whole replacement is stored.
# Points written before the marker existed do not have it and stay searchable.
_STATE_PENDING = "pending"
_STATE_READY = "ready"
_PENDING_CONDITION: dict[str, Any] = {"key": "index_state", "match": {"value": _STATE_PENDING}}

# Largest accepted ``vector_upsert_batch_size``, same as in ``app.config``.
_MAX_UPSERT_BATCH_SIZE = 1000


class VectorIndexError(RuntimeError):
    """Raised when the external vector index cannot satisfy a request."""


@dataclass(frozen=True)
class TextChunk:
    """A stable, ordered excerpt of a document's OCR text."""

    index: int
    text: str
    token_start: int
    token_end: int


@dataclass(frozen=True)
class IndexSource:
    """What indexing needs of a document, independent of a database session."""

    id: int
    owner_id: str | None
    tenant_id: str | None
    tribe_id: str | None
    is_private: bool
    filehash: str | None
    original_filename: str | None
    document_title: str | None
    mime_type: str | None
    created_at: datetime | None
    ocr_text: str | None

    @classmethod
    def from_record(cls, record: Any) -> IndexSource:
        """Copy the needed values, so that the session can be closed before any network call."""
        return cls(
            id=int(record.id),
            owner_id=record.owner_id,
            tenant_id=record.tenant_id,
            tribe_id=record.tribe_id,
            is_private=bool(record.is_private),
            filehash=record.filehash,
            original_filename=record.original_filename,
            document_title=record.document_title,
            mime_type=record.mime_type,
            created_at=record.created_at,
            ocr_text=record.ocr_text,
        )


def upsert_batch_size() -> int:
    """Return a usable batch size, whatever was stored as a live setting.

    Settings from the database are applied without the bounds of
    ``app.config``. Zero would stop every index job, and a negative value
    would write nothing at all.
    """
    return max(1, min(int(settings.vector_upsert_batch_size), _MAX_UPSERT_BATCH_SIZE))


def content_hash(text: str) -> str:
    """Return a stable digest used to detect stale indexed documents."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _token_chunks(text: str, model: str, size: int, overlap: int) -> list[TextChunk]:
    import tiktoken

    try:
        encoding = tiktoken.encoding_for_model(model)
    except KeyError:
        encoding = tiktoken.get_encoding("cl100k_base")

    encode = getattr(encoding, "encode_ordinary", encoding.encode)
    tokens = encode(text)
    if not tokens:
        return []

    chunks: list[TextChunk] = []
    start = 0
    step = size - overlap
    while start < len(tokens):
        end = min(start + size, len(tokens))
        chunk_text = encoding.decode(tokens[start:end]).strip()
        if chunk_text:
            chunks.append(TextChunk(len(chunks), chunk_text, start, end))
        if end >= len(tokens):
            break
        start += step
    return chunks


def _character_chunks(text: str, size: int, overlap: int) -> list[TextChunk]:
    """Conservative fallback using roughly four characters per token."""
    char_size = size * 4
    char_overlap = overlap * 4
    step = char_size - char_overlap
    chunks: list[TextChunk] = []
    start = 0
    while start < len(text):
        end = min(start + char_size, len(text))
        chunk_text = text[start:end].strip()
        if chunk_text:
            chunks.append(TextChunk(len(chunks), chunk_text, start // 4, (end + 3) // 4))
        if end >= len(text):
            break
        start += step
    return chunks


LOCAL_CHUNK_TOKENS = 300


def collection_name() -> str:
    """Return the Qdrant collection for the active embedding provider.

    Local vectors have another size and live in another space than API
    vectors, so they get their own collection. Switching back and forth
    keeps both; the old one can be deleted by the operator.
    """
    base = settings.vector_index_collection
    if local_embeddings_active():
        from app.utils.local_embeddings import current_spec

        return f"{base}__local_{current_spec().name.replace('-', '_')}"
    return base


def chunk_text(
    text: str,
    *,
    model: str | None = None,
    size: int | None = None,
    overlap: int | None = None,
) -> list[TextChunk]:
    """Split text into overlapping chunks suitable for semantic retrieval."""
    normalized = text.strip()
    if not normalized:
        return []

    model = model or settings.embedding_model
    size = size or settings.vector_chunk_tokens
    overlap = settings.vector_chunk_overlap_tokens if overlap is None else overlap
    if local_embeddings_active():
        # The local model reads at most 512 of its own tokens; keep chunks well
        # below that so nothing is cut off.
        size = min(size, LOCAL_CHUNK_TOKENS)
        overlap = min(overlap, size // 5)
    if size <= 0 or overlap < 0 or overlap >= size:
        raise ValueError("vector chunk overlap must be non-negative and smaller than chunk size")

    if settings.ai_provider == "ollama":
        # tiktoken knows no local model and downloads its word list from the internet.
        return _character_chunks(normalized, size, overlap)
    try:
        return _token_chunks(normalized, model, size, overlap)
    except Exception as exc:
        logger.warning("Token-aware chunking failed; using character fallback: %s", exc)
        return _character_chunks(normalized, size, overlap)


def _embedding_batches(chunks: list[TextChunk], token_budget: int) -> Iterable[list[TextChunk]]:
    """Group ordered chunks below a provider's aggregate request-token limit."""
    batch: list[TextChunk] = []
    batch_tokens = 0
    for chunk in chunks:
        chunk_tokens = max(1, chunk.token_end - chunk.token_start)
        if batch and batch_tokens + chunk_tokens > token_budget:
            yield batch
            batch = []
            batch_tokens = 0
        batch.append(chunk)
        batch_tokens += chunk_tokens
    if batch:
        yield batch


# One byte instead of four per dimension, always in memory. Without it Qdrant reads the vectors it compares from
# disk, a few KB at a time, as soon as the operating system needs the memory for something else. The original
# vectors stay on disk, so the copy can be dropped again at any time.
IN_MEMORY_COPY = {"scalar": {"type": "int8", "quantile": 0.99, "always_ram": True}}


class QdrantVectorIndex:
    """Small HTTP client covering the Qdrant operations DocuElevate needs."""

    def __init__(self) -> None:
        self.base_url = settings.vector_index_url.rstrip("/")
        self.collection = collection_name()
        self.timeout = settings.vector_index_timeout_seconds
        self.headers = {"Content-Type": "application/json"}
        if settings.vector_index_api_key:
            self.headers["api-key"] = settings.vector_index_api_key

    def _request(
        self,
        method: str,
        path: str,
        body: dict[str, Any] | None = None,
        *,
        expected: Iterable[int] = (200,),
    ) -> requests.Response:
        try:
            response = requests.request(
                method,
                f"{self.base_url}{path}",
                headers=self.headers,
                json=body,
                timeout=self.timeout,
            )
        except requests.RequestException as exc:
            raise VectorIndexError(f"Vector index request failed: {exc}") from exc
        if response.status_code not in expected:
            detail = response.text[:500]
            raise VectorIndexError(f"Qdrant {method} {path} returned {response.status_code}: {detail}")
        return response

    def ensure_collection(self, dimensions: int) -> None:
        response = self._request(
            "GET",
            f"/collections/{self.collection}",
            expected=(200, 404),
        )
        if response.status_code == 404:
            self._request(
                "PUT",
                f"/collections/{self.collection}",
                {
                    "vectors": {"size": dimensions, "distance": "Cosine"},
                    **({"quantization_config": IN_MEMORY_COPY} if settings.vector_index_in_memory else {}),
                },
                expected=(200, 201),
            )
        else:
            collection_config = response.json().get("result", {}).get("config", {})
            config = collection_config.get("params", {}).get("vectors", {})
            current_size = config.get("size") if isinstance(config, dict) else None
            if current_size is not None and int(current_size) != dimensions:
                raise VectorIndexError(
                    f"Collection {self.collection!r} uses {current_size} dimensions, but "
                    f"{embedding_signature()!r} returned {dimensions}"
                )
            self._apply_in_memory_copy(collection_config)

        # Qdrant needs payload indexes to evaluate tenant and document filters
        # before vector ranking without scanning the whole shared collection.
        for field_name, field_schema in (
            ("tenant_id", "keyword"),
            ("tribe_id", "keyword"),
            ("owner_id", "keyword"),
            ("document_id", "integer"),
            ("is_private", "bool"),
            ("index_state", "keyword"),
        ):
            self._request(
                "PUT",
                f"/collections/{self.collection}/index?wait=true",
                {"field_name": field_name, "field_schema": field_schema},
                expected=(200, 201),
            )

    def _apply_in_memory_copy(self, collection_config: dict[str, Any]) -> None:
        """Add or drop the compressed copy of an existing collection when the setting asks for it.

        Qdrant rebuilds its segments in the background and keeps answering from the old ones. Quantization that
        an operator set up differently is left alone. A failure only costs speed, so it never stops the indexing.
        """
        if "quantization_config" not in collection_config:
            return
        current = collection_config["quantization_config"]
        if settings.vector_index_in_memory and current is None:
            wanted: dict[str, Any] | str = IN_MEMORY_COPY
        elif not settings.vector_index_in_memory and current == IN_MEMORY_COPY:
            wanted = "Disabled"
        else:
            return
        try:
            self._request("PATCH", f"/collections/{self.collection}", {"quantization_config": wanted})
            logger.info("Changed the in-memory copy of collection %s: %s", self.collection, wanted)
        except VectorIndexError as exc:
            logger.warning("Could not change the in-memory copy of collection %s: %s", self.collection, exc)

    @staticmethod
    def _owner_condition(owner_id: str | None) -> dict[str, Any]:
        if owner_id is None:
            return {"is_null": {"key": "owner_id"}}
        return {"key": "owner_id", "match": {"value": owner_id}}

    @classmethod
    def _authorization_filter(
        cls,
        *,
        owner_id: str | None,
        shared_document_ids: list[int] | None,
        include_unowned: bool,
        tribe_scopes: list[tuple[str, str]] | None = None,
    ) -> dict[str, Any] | None:
        scope_filter: dict[str, Any] | None = None
        tenant_filter: dict[str, Any] | None = None
        if tribe_scopes is not None:
            tenant_ids = sorted({tenant_id for tenant_id, _tribe_id in tribe_scopes})
            scope_filter = (
                {
                    "should": [
                        {
                            "must": [
                                {"key": "tenant_id", "match": {"value": tenant_id}},
                                {"key": "tribe_id", "match": {"value": tribe_id}},
                            ]
                        }
                        for tenant_id, tribe_id in tribe_scopes
                    ]
                }
                if tribe_scopes
                else {"key": "tribe_id", "match": {"value": "__no_authorized_tribe__"}}
            )
            tenant_filter = (
                {"key": "tenant_id", "match": {"any": tenant_ids}}
                if tenant_ids
                else {"key": "tenant_id", "match": {"value": "__no_authorized_tenant__"}}
            )

        conditions: list[dict[str, Any]] = []
        if owner_id is not None:
            owner_condition: dict[str, Any] = cls._owner_condition(owner_id)
            conditions.append(
                {"must": [scope_filter, owner_condition]} if scope_filter is not None else owner_condition
            )
            if scope_filter is not None and tribe_scopes:
                # Points written before Tribe payloads existed remain usable
                # for their owner during the rolling reindex. Requiring both
                # fields to be absent prevents this compatibility path from
                # weakening newly scoped points.
                conditions.append(
                    {
                        "must": [
                            {"is_null": {"key": "tenant_id"}},
                            {"is_null": {"key": "tribe_id"}},
                            owner_condition,
                        ]
                    }
                )
        if scope_filter is not None:
            conditions.append(
                {
                    "must": [
                        scope_filter,
                        {"key": "is_private", "match": {"value": False}},
                    ]
                }
            )
        if shared_document_ids:
            shared_condition: dict[str, Any] = {
                "key": "document_id",
                "match": {"any": shared_document_ids},
            }
            conditions.append(
                {
                    "must": [
                        shared_condition,
                        {"key": "is_private", "match": {"value": False}},
                    ]
                }
                if scope_filter is not None
                else shared_condition
            )
            if scope_filter is not None and tribe_scopes:
                conditions.append(
                    {
                        "must": [
                            {"is_null": {"key": "tenant_id"}},
                            {"is_null": {"key": "tribe_id"}},
                            shared_condition,
                            {"key": "is_private", "match": {"value": False}},
                        ]
                    }
                )
        if include_unowned:
            unowned_conditions = [
                cls._owner_condition(None),
                {"key": "is_private", "match": {"value": False}},
            ]
            if tenant_filter is not None:
                unowned_conditions.insert(0, tenant_filter)
            conditions.append({"must": unowned_conditions})
            if tribe_scopes:
                conditions.append(
                    {
                        "must": [
                            {"is_null": {"key": "tenant_id"}},
                            {"is_null": {"key": "tribe_id"}},
                            cls._owner_condition(None),
                            {"key": "is_private", "match": {"value": False}},
                        ]
                    }
                )
        return {"should": conditions} if conditions else None

    def index_document(self, file_record: Any, *, started_at: float | None = None) -> int:
        """Replace all indexed chunks for one document and return their count.

        The new chunks are stored as pending, checked for completeness and only
        then made searchable in one request, so a failure in between leaves the
        previous index untouched. A document without text loses its chunks.

        Two jobs for the same document may overlap. The one that started last
        wins: a job removes only what an earlier job wrote, and it steps back
        when a later one is already searchable.

        Args:
            file_record: A ``FileRecord`` or an :class:`IndexSource`.
            started_at: Unix time taken before the document was read from the
                database. Defaults to now.
        """
        started_at = time.time() if started_at is None else started_at
        text = (file_record.ocr_text or "").strip()
        chunks = chunk_text(text)
        if not chunks:
            self.delete_documents([file_record.id], owner_id=file_record.owner_id)
            return 0

        vectors: list[list[float]] = []
        for batch_number, batch in enumerate(
            _embedding_batches(chunks, settings.vector_embedding_batch_tokens),
            start=1,
        ):
            logger.info(
                "Embedding vector-index batch %d for document %s (%d chunks, %d tokens)",
                batch_number,
                file_record.id,
                len(batch),
                sum(max(1, chunk.token_end - chunk.token_start) for chunk in batch),
            )
            with ai_file_scope(file_record.id):
                vectors.extend(generate_embeddings([chunk.text for chunk in batch]))
        if len(vectors) != len(chunks):
            raise VectorIndexError("Embedding provider returned an unexpected number of vectors")
        self.ensure_collection(len(vectors[0]))

        digest = content_hash(text)
        index_version = hashlib.sha256(
            (
                f"{digest}:{embedding_signature()}:"
                f"{settings.vector_chunk_tokens}:{settings.vector_chunk_overlap_tokens}"
            ).encode("utf-8")
        ).hexdigest()
        run_id = uuid.uuid4().hex
        points = []
        for chunk, vector in zip(chunks, vectors, strict=True):
            point_id = str(
                uuid.uuid5(
                    uuid.NAMESPACE_URL,
                    f"docuelevate:{file_record.id}:{run_id}:{chunk.index}",
                )
            )
            created_at = getattr(file_record, "created_at", None)
            points.append(
                {
                    "id": point_id,
                    "vector": vector,
                    "payload": {
                        "document_id": file_record.id,
                        "tenant_id": getattr(file_record, "tenant_id", "default"),
                        "tribe_id": getattr(file_record, "tribe_id", "default-quarantine"),
                        "owner_id": file_record.owner_id,
                        "is_private": bool(getattr(file_record, "is_private", False)),
                        "file_hash": file_record.filehash,
                        "content_hash": digest,
                        "index_version": index_version,
                        "index_run": run_id,
                        "index_started_at": started_at,
                        "index_state": _STATE_PENDING,
                        "filename": file_record.original_filename,
                        "title": file_record.document_title,
                        "mime_type": file_record.mime_type,
                        "created_at": created_at.isoformat() if created_at else None,
                        "chunk_index": chunk.index,
                        "chunk_count": len(chunks),
                        "token_start": chunk.token_start,
                        "token_end": chunk.token_end,
                        "text": chunk.text,
                    },
                }
            )

        document_filter = [
            {"key": "document_id", "match": {"value": file_record.id}},
            self._owner_condition(file_record.owner_id),
        ]
        run_filter = {"must": [*document_filter, {"key": "index_run", "match": {"value": run_id}}]}
        try:
            batch_size = upsert_batch_size()
            for start in range(0, len(points), batch_size):
                self._request(
                    "PUT",
                    f"/collections/{self.collection}/points?wait=true",
                    {"points": points[start : start + batch_size]},
                    expected=(200, 201),
                )
            newer = {
                "must": [*document_filter, {"key": "index_started_at", "range": {"gt": started_at}}],
                "must_not": [_PENDING_CONDITION],
            }
            if self._count(newer):
                logger.info("A later index job already covers document %s", file_record.id)
                self._delete_points(run_filter)
                return len(points)
            stored = self._count(run_filter)
            if stored != len(points):
                # Something else deleted chunks of this document in the meantime, for example the trash.
                raise VectorIndexError(f"Only {stored} of {len(points)} chunks of document {file_record.id} are stored")
            self._request(
                "POST",
                f"/collections/{self.collection}/points/payload?wait=true",
                {"payload": {"index_state": _STATE_READY}, "filter": run_filter},
            )
        except Exception:
            self._discard_run(file_record.id, run_filter)
            raise

        # From here on the replacement is complete and searchable. Remove everything that started
        # earlier, including leftovers of jobs that were killed.
        self._delete_points(
            {
                "must": document_filter,
                "must_not": [{"key": "index_started_at", "range": {"gte": started_at}}],
            }
        )
        if self._count(newer):
            # A later job became searchable between the check above and the publication.
            self._delete_points(run_filter)
        return len(points)

    def _count(self, query_filter: dict[str, Any]) -> int:
        """Return the exact number of points that match the filter."""
        response = self._request(
            "POST",
            f"/collections/{self.collection}/points/count",
            {"filter": query_filter, "exact": True},
        )
        return int(response.json()["result"]["count"])

    def _delete_points(self, query_filter: dict[str, Any]) -> None:
        self._request(
            "POST",
            f"/collections/{self.collection}/points/delete?wait=true",
            {"filter": query_filter},
        )

    def _discard_run(self, document_id: int, run_filter: dict[str, Any]) -> None:
        """Remove the hidden chunks of a failed job; the next successful job catches what stays behind."""
        try:
            self._delete_points(run_filter)
        except Exception as exc:  # noqa: BLE001 - the original error matters more
            logger.warning("Could not remove pending chunks of document %s: %s", document_id, type(exc).__name__)

    def delete_documents(self, document_ids: list[int], *, owner_id: str | None) -> None:
        """Delete derived chunks for owner-scoped documents."""
        if not document_ids:
            return
        self._request(
            "POST",
            f"/collections/{self.collection}/points/delete?wait=true",
            {
                "filter": {
                    "must": [
                        {"key": "document_id", "match": {"any": document_ids}},
                        self._owner_condition(owner_id),
                    ]
                }
            },
            expected=(200, 404),
        )

    def set_document_access(
        self, document_id: int, *, owner_id: str | None, tenant_id: str | None, tribe_id: str | None, is_private: bool
    ) -> bool:
        """Update who may find a document (Tribe and private flag) without recomputing its embeddings.

        A missing collection means no vector payload exists yet and is a clean
        no-op, not a privacy failure.
        """
        response = self._request(
            "POST",
            f"/collections/{self.collection}/points/payload?wait=true",
            {
                "payload": {"tenant_id": tenant_id, "tribe_id": tribe_id, "is_private": bool(is_private)},
                "filter": {
                    "must": [
                        {"key": "document_id", "match": {"value": document_id}},
                        self._owner_condition(owner_id),
                    ]
                },
            },
            expected=(200, 201, 404),
        )
        return response.status_code != 404

    def search(
        self,
        query: str,
        *,
        limit: int,
        score_threshold: float | None = None,
        document_ids: list[int] | None = None,
        owner_id: str | None = None,
        shared_document_ids: list[int] | None = None,
        include_unowned: bool = False,
        tribe_scopes: list[tuple[str, str]] | None = None,
    ) -> list[dict[str, Any]]:
        vector = generate_embeddings([query], purpose="query")[0]
        body: dict[str, Any] = {
            "query": vector,
            "limit": limit,
            "with_payload": True,
            "with_vector": False,
        }
        if score_threshold is not None:
            body["score_threshold"] = score_threshold
        authorization_filter = self._authorization_filter(
            owner_id=owner_id,
            shared_document_ids=shared_document_ids,
            include_unowned=include_unowned,
            tribe_scopes=tribe_scopes,
        )
        if document_ids is not None:
            if not document_ids:
                return []
            document_filter = {"key": "document_id", "match": {"any": document_ids}}
            body["filter"] = (
                {"must": [document_filter, authorization_filter]}
                if authorization_filter
                else {"must": [document_filter]}
            )
        elif authorization_filter is not None:
            body["filter"] = authorization_filter
        # Never show a replacement that is still being written.
        body["filter"] = {**body.get("filter", {}), "must_not": [_PENDING_CONDITION]}

        response = self._request(
            "POST",
            f"/collections/{self.collection}/points/query",
            body,
            expected=(200, 404),
        )
        if response.status_code == 404:
            legacy_body = dict(body)
            legacy_body["vector"] = legacy_body.pop("query")
            response = self._request(
                "POST",
                f"/collections/{self.collection}/points/search",
                legacy_body,
            )
        result = response.json().get("result", [])
        if isinstance(result, dict):
            result = result.get("points", [])
        return result if isinstance(result, list) else []

    def status(self) -> dict[str, Any]:
        response = self._request(
            "GET",
            f"/collections/{self.collection}",
            expected=(200, 404),
        )
        if response.status_code == 404:
            return {"available": True, "collection_exists": False, "points_count": 0}
        result = response.json().get("result", {})
        return {
            "available": True,
            "collection_exists": True,
            "points_count": result.get("points_count", 0),
            "status": result.get("status"),
        }
