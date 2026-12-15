"""Per-account switch for AI processing.

An account can turn off every AI feature (metadata extraction, translation,
text refinement, AI text-quality checks, AI OCR merge, the AI boundary check
for multi-document scans, embeddings and semantic search, cloud OCR). When it
is off, no text or page image of that account's documents is sent to an AI or
cloud OCR provider. Local processing (Tesseract, rule-based checks) keeps
running.

The value lives in ``UserProfile.ai_processing_enabled``. ``NULL`` means "use
the instance default" (``AI_PROCESSING_DEFAULT_ENABLED``).

A source integration (mailbox, watch folder, cloud folder) can also be set to
"never use AI" with ``"ai_processing": false`` in its config. Documents that
came in through such a source get no AI processing, whatever their owner chose.

Two layers enforce the switch:

* Callers that know the owner check :func:`ai_enabled_for_owner` /
  :func:`ai_enabled_for_file` and skip the AI step cleanly.
* Every Celery task that carries a ``file_id`` or ``owner_id`` argument runs
  inside :func:`ai_blocked_scope` when that owner has AI off (see
  :func:`install_celery_guard`). The AI provider, the embedding call and the
  cloud OCR providers call :func:`ensure_ai_allowed`, which raises
  :class:`AIProcessingDisabledError` inside such a scope. This catches any AI
  call a task makes that has no explicit check of its own.
"""

from __future__ import annotations

import contextlib
import contextvars
import inspect
import json
import logging
from collections.abc import Iterator
from typing import Any

from app.config import settings

logger = logging.getLogger(__name__)

# Cloud OCR engines. Tesseract and EasyOCR run locally and stay allowed.
CLOUD_OCR_PROVIDERS = frozenset({"azure", "mistral", "google_docai", "aws_textract"})

_ai_blocked: contextvars.ContextVar[bool] = contextvars.ContextVar("docuelevate_ai_blocked", default=False)
# Account whose documents the current task or request works on (for its own AI key, see app.utils.user_ai).
_ai_owner: contextvars.ContextVar[str | None] = contextvars.ContextVar("docuelevate_ai_owner", default=None)


class AIProcessingDisabledError(RuntimeError):
    """Raised when an AI call is attempted for an account that has AI processing turned off."""


def default_ai_enabled() -> bool:
    """Return the instance-wide default for accounts without an explicit choice."""
    return bool(getattr(settings, "ai_processing_default_enabled", True))


def ai_enabled_for_owner(owner_id: str | None, db: Any = None) -> bool:
    """Return whether AI processing is allowed for *owner_id*.

    Files without an owner (single-user installs) follow the instance default.
    A failed lookup returns ``False`` so a database problem never sends text out
    for an account that might have opted out.
    """
    if not owner_id:
        return default_ai_enabled()
    from app.models import UserProfile

    try:
        if db is not None:
            value = db.query(UserProfile.ai_processing_enabled).filter(UserProfile.user_id == owner_id).scalar()
        else:
            from app.database import SessionLocal

            with SessionLocal() as own_db:
                value = own_db.query(UserProfile.ai_processing_enabled).filter(UserProfile.user_id == owner_id).scalar()
    except Exception as exc:  # noqa: BLE001 - fail closed
        logger.warning("Could not read the AI setting of an account, treating it as off: %s", type(exc).__name__)
        return False
    return default_ai_enabled() if value is None else bool(value)


def _config_allows_ai(raw_config: Any) -> bool:
    """Return False only when a source config explicitly says ``"ai_processing": false``."""
    if not raw_config:
        return True
    config = json.loads(raw_config) if isinstance(raw_config, str) else raw_config
    return not (isinstance(config, dict) and config.get("ai_processing") is False)


def source_allows_ai(source_integration_id: int | None, db: Any = None) -> bool:
    """Return whether documents from the source integration *source_integration_id* may go to AI.

    No source (upload, API, instance-wide source) allows AI. An unreadable
    source config returns ``False`` (fail closed).
    """
    if source_integration_id is None:
        return True
    from app.models import UserIntegration

    try:
        if db is not None:
            raw = db.query(UserIntegration.config).filter(UserIntegration.id == source_integration_id).scalar()
        else:
            from app.database import SessionLocal

            with SessionLocal() as own_db:
                raw = own_db.query(UserIntegration.config).filter(UserIntegration.id == source_integration_id).scalar()
        return _config_allows_ai(raw)
    except Exception as exc:  # noqa: BLE001 - fail closed
        logger.warning(
            "Could not read the AI setting of source %s, treating it as off: %s",
            source_integration_id,
            type(exc).__name__,
        )
        return False


def sources_without_ai(db: Any) -> list[int]:
    """Return the IDs of source integrations set to "never use AI"."""
    from app.models import UserIntegration

    rows = db.query(UserIntegration.id, UserIntegration.config).filter(UserIntegration.direction == "SOURCE").all()
    blocked: list[int] = []
    for integration_id, raw in rows:
        try:
            allowed = _config_allows_ai(raw)
        except (TypeError, ValueError):
            allowed = False
        if not allowed:
            blocked.append(integration_id)
    return blocked


def ai_enabled_for_file(file_id: int | None, db: Any = None) -> bool:
    """Return whether AI processing is allowed for *file_id* (its owner and its source must allow it)."""
    if file_id is None:
        return not ai_blocked()
    from app.models import FileRecord

    try:
        if db is not None:
            row = (
                db.query(FileRecord.owner_id, FileRecord.source_integration_id).filter(FileRecord.id == file_id).first()
            )
        else:
            from app.database import SessionLocal

            with SessionLocal() as own_db:
                row = (
                    own_db.query(FileRecord.owner_id, FileRecord.source_integration_id)
                    .filter(FileRecord.id == file_id)
                    .first()
                )
    except Exception as exc:  # noqa: BLE001 - fail closed
        logger.warning("Could not read the owner of file_id=%s, treating AI as off: %s", file_id, type(exc).__name__)
        return False
    owner_id, source_id = row if row is not None else (None, None)
    return ai_enabled_for_owner(owner_id, db=db) and source_allows_ai(source_id, db=db)


def ai_enabled_file_condition(db: Any = None) -> Any:
    """Return a SQLAlchemy condition on ``FileRecord`` that keeps only files whose owner and source allow AI."""
    from sqlalchemy import and_, false, or_, select

    from app.models import FileRecord, UserProfile

    if default_ai_enabled():
        opted_out = select(UserProfile.user_id).where(UserProfile.ai_processing_enabled.is_(False))
        owner_condition = or_(FileRecord.owner_id.is_(None), FileRecord.owner_id.not_in(opted_out))
    else:
        opted_in = select(UserProfile.user_id).where(UserProfile.ai_processing_enabled.is_(True))
        owner_condition = FileRecord.owner_id.in_(opted_in)

    try:
        if db is not None:
            blocked_sources = sources_without_ai(db)
        else:
            from app.database import SessionLocal

            with SessionLocal() as own_db:
                blocked_sources = sources_without_ai(own_db)
    except Exception as exc:  # noqa: BLE001 - fail closed
        logger.warning("Could not read the AI settings of sources, treating AI as off: %s", type(exc).__name__)
        return false()
    if not blocked_sources:
        return owner_condition
    source_condition = or_(
        FileRecord.source_integration_id.is_(None), FileRecord.source_integration_id.not_in(blocked_sources)
    )
    return and_(owner_condition, source_condition)


def require_ai_for_request(request: Any, db: Any = None) -> None:
    """Raise HTTP 403 when the signed-in account has AI processing turned off."""
    from fastapi import HTTPException, status

    from app.utils.user_scope import get_current_owner_id

    if not ai_enabled_for_owner(get_current_owner_id(request), db=db):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="AI processing is turned off for this account. You can turn it on in your profile.",
        )


def owners_allowing_ai(owner_ids: set[str | None], db: Any = None) -> set[str | None]:
    """Return the subset of *owner_ids* whose accounts allow AI processing."""
    return {owner_id for owner_id in owner_ids if ai_enabled_for_owner(owner_id, db=db)}


def ai_blocked() -> bool:
    """Return True inside an :func:`ai_blocked_scope`."""
    return _ai_blocked.get()


def ensure_ai_allowed(purpose: str = "AI call") -> None:
    """Raise :class:`AIProcessingDisabledError` when the current scope blocks AI."""
    if _ai_blocked.get():
        raise AIProcessingDisabledError(f"{purpose} blocked: AI processing is turned off for this account")


@contextlib.contextmanager
def ai_blocked_scope(blocked: bool = True) -> Iterator[None]:
    """Block (or explicitly allow) AI calls for the code inside the ``with`` block."""
    token = _ai_blocked.set(blocked)
    try:
        yield
    finally:
        _ai_blocked.reset(token)


def current_ai_owner() -> str | None:
    """Return the account the current task or request processes, when known."""
    return _ai_owner.get()


@contextlib.contextmanager
def ai_owner_scope(owner_id: str | None) -> Iterator[None]:
    """Mark the code inside the ``with`` block as working for *owner_id* (selects its own AI key)."""
    token = _ai_owner.set(owner_id)
    try:
        yield
    finally:
        _ai_owner.reset(token)


def bind_ai_owner_for_task(owner_id: str | None) -> None:
    """Inside a Celery task: name the account the task works for (the guard resets it after the task)."""
    _ai_owner.set(owner_id or None)


# ---------------------------------------------------------------------------
# Celery guard
# ---------------------------------------------------------------------------

_task_tokens: dict[str, contextvars.Token[bool]] = {}
_owner_tokens: dict[str, contextvars.Token[str | None]] = {}


def _task_argument(task: Any, args: tuple, kwargs: dict, name: str) -> Any:
    if name in kwargs:
        return kwargs[name]
    try:
        bound = inspect.signature(task.run).bind_partial(*args, **kwargs)
    except (TypeError, ValueError):
        return None
    return bound.arguments.get(name)


def task_owner(task: Any, args: tuple, kwargs: dict) -> tuple[bool, str | None]:
    """Return ``(found, owner_id)`` from the task's ``owner_id`` or ``file_id`` argument."""
    owner_id = _task_argument(task, args or (), kwargs or {}, "owner_id")
    if isinstance(owner_id, str) and owner_id:
        return True, owner_id
    file_id = _task_argument(task, args or (), kwargs or {}, "file_id")
    if isinstance(file_id, int) and not isinstance(file_id, bool):
        from app.database import SessionLocal
        from app.models import FileRecord

        with SessionLocal() as db:
            return True, db.query(FileRecord.owner_id).filter(FileRecord.id == file_id).scalar()
    return False, None


def task_source_allows_ai(task: Any, args: tuple, kwargs: dict) -> bool:
    """Return False when the task's ``source_integration_id`` or ``file_id`` points to a source with AI off."""
    source_id = _task_argument(task, args or (), kwargs or {}, "source_integration_id")
    if isinstance(source_id, int) and not isinstance(source_id, bool):
        return source_allows_ai(source_id)
    file_id = _task_argument(task, args or (), kwargs or {}, "file_id")
    if isinstance(file_id, int) and not isinstance(file_id, bool):
        from app.database import SessionLocal
        from app.models import FileRecord

        with SessionLocal() as db:
            source_id = db.query(FileRecord.source_integration_id).filter(FileRecord.id == file_id).scalar()
            return source_allows_ai(source_id, db=db)
    return True


def blocked_for_task(task: Any, args: tuple, kwargs: dict) -> bool:
    """Return True when the task's owner or source has AI processing turned off."""
    found, owner_id = task_owner(task, args, kwargs)
    if found and not ai_enabled_for_owner(owner_id):
        return True
    return not task_source_allows_ai(task, args, kwargs)


def _on_task_prerun(
    task_id: str | None = None, task: Any = None, args: Any = None, kwargs: Any = None, **_: Any
) -> None:
    if task is None or task_id is None:
        return
    owner_id: str | None = None
    try:
        found, owner_id = task_owner(task, tuple(args or ()), dict(kwargs or {}))
        blocked = (found and not ai_enabled_for_owner(owner_id)) or not task_source_allows_ai(
            task, tuple(args or ()), dict(kwargs or {})
        )
    except Exception as exc:  # noqa: BLE001 - fail closed
        logger.warning("AI guard could not check task %s, blocking AI: %s", task.name, type(exc).__name__)
        blocked = True
    if blocked:
        _task_tokens[task_id] = _ai_blocked.set(True)
    # Always set (also to None), so a worker process never carries one task's account into the next.
    _owner_tokens[task_id] = _ai_owner.set(owner_id or None)


def _on_task_postrun(task_id: str | None = None, **_: Any) -> None:
    token = _task_tokens.pop(task_id or "", None)
    if token is not None:
        try:
            _ai_blocked.reset(token)
        except ValueError:
            _ai_blocked.set(False)
    owner_token = _owner_tokens.pop(task_id or "", None)
    if owner_token is not None:
        try:
            _ai_owner.reset(owner_token)
        except ValueError:
            _ai_owner.set(None)


def install_celery_guard() -> None:
    """Connect the task signals that apply the per-account AI switch to every task."""
    from celery.signals import task_postrun, task_prerun

    task_prerun.connect(_on_task_prerun, weak=False, dispatch_uid="docuelevate_ai_guard_prerun")
    task_postrun.connect(_on_task_postrun, weak=False, dispatch_uid="docuelevate_ai_guard_postrun")
