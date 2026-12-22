"""Which of the instance's two AI keys a document may use (#1555).

``OPENAI_API_KEY`` may belong to a provider account that shares data for training.
``OPENAI_NO_TRAINING_API_KEY`` is a second key for the same endpoint without that. When the second key is
set, it is the default for every AI call and every embedding. The first key is used only while the code works
on one known document (:func:`ai_file_scope`) that belongs to nobody but an account that allowed training.
In every other case, also when something cannot be read, the key without training is used.

An account's or a Tribe's own key (``app.utils.user_ai``) comes before both.
"""

from __future__ import annotations

import contextlib
import contextvars
import json
import logging
from collections.abc import Iterator
from typing import Any

from app.config import settings

logger = logging.getLogger(__name__)

# Document the current task or call works on. The Celery guard in app.utils.ai_consent sets it per task.
_ai_file: contextvars.ContextVar[int | None] = contextvars.ContextVar("docuelevate_ai_file", default=None)


@contextlib.contextmanager
def ai_file_scope(file_id: int | None) -> Iterator[None]:
    """Mark the code inside the ``with`` block as working on the document *file_id* only."""
    token = _ai_file.set(file_id)
    try:
        yield
    finally:
        _ai_file.reset(token)


def no_training_key() -> str | None:
    """Return the instance key without training, or ``None`` when the operator set none."""
    return getattr(settings, "openai_no_training_api_key", None) or None


def required_no_training_key() -> str | None:
    """Return the key without training when the current work must use it, else ``None`` (OPENAI_API_KEY is fine)."""
    private = no_training_key()
    return None if private is None or training_allowed_for_file(_ai_file.get()) else private


def training_allowed_for_file(file_id: int | None) -> bool:
    """Return whether *file_id* belongs only to an account that allowed training. Fails closed."""
    if file_id is None:
        return False
    from app.database import SessionLocal

    try:
        with SessionLocal() as db:
            return _belongs_only_to_an_allowing_account(db, file_id)
    except Exception as exc:  # noqa: BLE001 - fail closed
        logger.warning("Could not check who file_id=%s belongs to: %s", file_id, type(exc).__name__)
        return False


def _belongs_only_to_an_allowing_account(db: Any, file_id: int) -> bool:
    from app.models import DocumentRecipient, FileRecord, RecipientClassification, UserIntegration, UserProfile

    row = (
        db.query(FileRecord.owner_id, FileRecord.assignment_pending, FileRecord.source_integration_id)
        .filter(FileRecord.id == file_id)
        .first()
    )
    if row is None or not row.owner_id or row.assignment_pending:
        return False
    allowed = db.query(UserProfile.ai_training_allowed).filter(UserProfile.user_id == row.owner_id).scalar()
    if allowed is not True:
        return False
    if row.source_integration_id is not None:
        raw = db.query(UserIntegration.config).filter(UserIntegration.id == row.source_integration_id).scalar()
        config = json.loads(raw) if isinstance(raw, str) and raw else raw or {}
        if config.get("ai_training") is False:
            return False
    others = (
        db.query(DocumentRecipient.id)
        .filter(DocumentRecipient.file_id == file_id, DocumentRecipient.user_id != row.owner_id)
        .first()
    )
    if others is not None:
        return False
    checks = (
        db.query(
            RecipientClassification.decision,
            RecipientClassification.recipients,
            RecipientClassification.confirmed_recipients,
        )
        .filter(RecipientClassification.file_id == file_id)
        .all()
    )
    for check in checks:
        if check.confirmed_recipients is None and check.decision == "review":
            return False
        people = json.loads(check.confirmed_recipients or check.recipients or "[]")
        if any(person != row.owner_id for person in people):
            return False
    return True
