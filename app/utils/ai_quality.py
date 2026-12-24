"""Metadata quality choices. Only a reprocessing request can carry an explicit choice."""

import json
from collections.abc import Iterable
from functools import lru_cache
from typing import Any

from sqlalchemy.orm import Session

from app.config import settings
from app.utils.ai_consent import ai_allowed_for, files_allowing_ai
from app.utils.user_ai import effective_ai_config

_KEYS = ("standard", "gruendlich", "maximal")


def levels() -> dict[str, str]:
    """Return a server-only ordered mapping. Invalid configuration cannot enable upgrades."""
    fallback = {"standard": settings.ai_model or settings.openai_model}
    raw = settings.ai_quality_levels
    if not raw:
        return fallback
    try:
        entries = json.loads(raw)
        if not isinstance(entries, list) or not entries:
            return fallback
        result: dict[str, str] = {}
        for entry in entries:
            key, model = entry["key"], entry["model"]
            if key not in _KEYS or key in result or not isinstance(model, str) or not model.strip():
                return fallback
            result[key] = model.strip()
        start = _KEYS.index(next(iter(result)))
        if tuple(result) != _KEYS[start : start + len(result)]:
            return fallback
        return result
    except (ValueError, KeyError, TypeError):
        return fallback


def allow_unbound_document() -> bool:
    """Only legacy single-account jobs may process a file outside the document table."""
    return not settings.multi_user_enabled


def default_level() -> str:
    """Return the operator's default, or the first available level."""
    configured = levels()
    key = settings.ai_quality_default_level
    return key if key in configured else next(iter(configured))


def model_for(level_key: str) -> str:
    """Resolve a key on the server only."""
    return levels()[level_key]


def next_level(level_key: str) -> str | None:
    """Return the adjacent configured level, with no wraparound."""
    keys = list(levels())
    if level_key not in keys or level_key == keys[-1]:
        return None
    return keys[keys.index(level_key) + 1]


def superseded_level(requested: str | None, stored: str | None) -> bool:
    """An older queued click must not overwrite progress made by a later click."""
    return bool(requested in _KEYS and stored in _KEYS and _KEYS.index(requested) < _KEYS.index(stored))


def current_level(file_record: Any) -> str:
    """A missing or retired key is displayed as the configured default."""
    key = file_record.ai_quality_level
    return key if key in levels() else default_level()


def resolve_level(file_record: Any, requested: str | None) -> str:
    """A stored choice alone never authorizes a stronger model on an automatic run."""
    if requested and file_record is not None and requested == current_level(file_record):
        return requested
    return default_level()


def quality_kwargs(task: Any, quality_level: str | None) -> dict[str, str]:
    """Celery retries reuse kwargs. Strip the click on every retry, including intermediate steps."""
    # A broker can restore the original message with the retry count still
    # at zero after a worker loss or a requeue.
    if quality_level and not task.request.retries and not (task.request.delivery_info or {}).get("redelivered"):
        return {"quality_level": quality_level}
    return {}


def quality_info(db: Session, records: Iterable[Any]) -> dict[int, dict[str, Any]]:
    """Expose keys and eligibility to the UI for already scoped records. Cache only per request."""

    @lru_cache(maxsize=None)
    def allowed(owner: str | None, source: int | None, tribe: str | None) -> bool:
        return ai_allowed_for(owner, source, tribe, db=db)

    @lru_cache(maxsize=None)
    def own_key(owner: str | None, tribe: str | None) -> bool:
        try:
            return effective_ai_config(owner, db=db, tribe_id=tribe) is not None
        except RuntimeError:
            # An unreadable own key must not offer an instance upgrade.
            return True

    records = list(records)
    # For documents of a Tribe's shared intake the recipients decide, so they are looked up one by one.
    intake = {record.id for record in records if getattr(record, "tribe_intake", False) is True}
    intake_allowed = files_allowing_ai(intake, db)
    result = {}
    for record in records:
        if record.id in intake:
            ok = record.id in intake_allowed
        else:
            ok = not record.ai_source_locked and allowed(record.owner_id, record.source_integration_id, record.tribe_id)
        own = ok and own_key(record.owner_id, record.tribe_id)
        level = current_level(record)
        result[record.id] = {
            "quality_level": level,
            "next_quality_level": next_level(level) if ok and not own else None,
            "ai_allowed": ok,
            "uses_own_key": own,
        }
    return result
