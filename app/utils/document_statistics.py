"""Read-only, visibility-scoped counts for the admin statistics page."""

from collections import Counter
from typing import Any

from fastapi import Request
from sqlalchemy import ColumnElement, case, cast, extract, func
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Session

from app.config import settings
from app.models import FileRecord, TribeMembership
from app.utils.cache import cache_get, cache_set
from app.utils.metadata_prompt import filename_date
from app.utils.user_scope import apply_owner_filter, get_current_owner_id

_CACHE_SECONDS = 60
_REPORT_YEARS = range(2023, 2027)
_PLACEHOLDER_DATE = "2023-10-01"


def _date_prefix(db: Session) -> ColumnElement[str]:
    """Extract only the date part of the current AI filename, as in scripts/backlog_audit.sql."""
    raw = FileRecord.ai_metadata
    dialect = db.connection().dialect
    if dialect.name == "postgresql":
        if (dialect.server_version_info or ()) < (16,):
            # Best effort on older servers without pg_input_is_valid. Never cast unvalidated legacy text.
            return func.substring(raw, r'"filename"\s*:\s*"\s*([0-9]{4}-[0-9]{2}-[0-9]{2})(?:_|\s*")')
        valid = func.pg_input_is_valid(raw, "jsonb")
        filename = cast(case((valid, raw)), JSONB)["filename"].astext
        return func.substring(func.trim(filename), r"^([0-9]{4}-[0-9]{2}-[0-9]{2})(?:_|$)")

    safe = case((func.json_valid(raw), raw), else_="{}")
    filename = func.json_extract(safe, "$.filename")
    if dialect.name in ("mysql", "mariadb"):
        filename = func.json_unquote(filename)
    name = func.trim(filename)
    return case((name.regexp_match(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}(_|$)"), func.substr(name, 1, 10)))


def _counts(db: Session, request: Request) -> dict[str, Any]:
    """Group once in SQL, then validate each distinct date with the extraction pipeline's calendar rules."""
    intake_year = extract("year", FileRecord.created_at).label("intake_year")
    prefix = _date_prefix(db).label("date_prefix")
    missing_metadata = func.coalesce(FileRecord.ai_metadata, "").regexp_match(r"^\s*$")
    missing_embedding = func.coalesce(FileRecord.embedding, "").regexp_match(r"^\s*(null|\[\])?\s*$")
    query = db.query(
        intake_year,
        prefix,
        func.count(FileRecord.id),
        func.count(case((missing_metadata, 1))),
        func.count(case((missing_embedding, 1))),
    )
    rows = apply_owner_filter(query, request).group_by("intake_year", "date_prefix")

    intake: Counter[int] = Counter()
    documents: Counter[int] = Counter()
    total = without_metadata = without_embedding = placeholder = 0
    for year, date_prefix, count, no_metadata, no_embedding in rows:
        total += count
        without_metadata += no_metadata
        without_embedding += no_embedding
        if year is not None:
            intake[int(year)] += count
        date = filename_date(date_prefix)
        if date:
            documents[int(date[:4])] += count
            if date == _PLACEHOLDER_DATE:
                placeholder += count

    years = sorted(set(_REPORT_YEARS).union(intake, documents), reverse=True)
    return {
        "total": total,
        "without_metadata": without_metadata,
        "without_embedding": without_embedding,
        "embedding_missing_percent": 100 * without_embedding / total if total else 0,
        "placeholder": placeholder,
        "without_date": total - documents.total(),
        "without_intake": total - intake.total(),
        "years": [{"year": year, "intake": intake[year], "documents": documents[year]} for year in years],
    }


def document_statistics(db: Session, request: Request) -> dict[str, Any]:
    """Cache only the final counts, separating administrators, modes and current Tribe memberships."""
    owner = get_current_owner_id(request)
    memberships = []
    if settings.multi_user_enabled and owner:
        memberships = [
            (tenant, tribe)
            for tenant, tribe in db.query(TribeMembership.tenant_id, TribeMembership.tribe_id)
            .filter(TribeMembership.user_id == owner)
            .order_by(TribeMembership.tribe_id)
        ]
    # The key only separates scopes; it holds identifiers, no secrets, so it is not hashed.
    tribes = ",".join(f"{tenant}/{tribe}" for tenant, tribe in memberships)
    mode = f"{int(bool(settings.multi_user_enabled))}{int(bool(settings.unowned_docs_visible_to_all))}"
    key = f"admin:statistics:{mode}:{owner or '-'}:{tribes}"
    cached = cache_get(key)
    if cached is not None:
        return cached

    stats = _counts(db, request)
    cache_set(key, stats, ttl=_CACHE_SECONDS)
    return stats
