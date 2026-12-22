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

Tribes (#1431): an account without its own choice follows its Tribe's default
(``TribeSettings.ai_default_enabled``), then the instance default. A source with
``"scope": "tribe"`` is a shared intake of that Tribe; the Tribe admin's policy
(``default_on`` or ``all_consent``) decides AI for its files.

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
from app.utils.ai_training import _ai_file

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


def _session_call(db: Any, fn: Any) -> Any:
    """Run ``fn(db)`` with the given session, or with a short-lived own session."""
    if db is not None:
        return fn(db)
    from app.database import SessionLocal

    with SessionLocal() as own_db:
        return fn(own_db)


def tribe_ai_default(tribe_id: str | None, db: Any = None) -> bool:
    """Return the AI default of *tribe_id* (Tribe setting, else the instance default)."""
    if not tribe_id:
        return default_ai_enabled()
    from app.models import TribeSettings

    value = _session_call(
        db,
        lambda s: s.query(TribeSettings.ai_default_enabled).filter(TribeSettings.tribe_id == tribe_id).scalar(),
    )
    return default_ai_enabled() if value is None else bool(value)


def ai_enabled_for_owner(owner_id: str | None, db: Any = None, tribe_id: str | None = None) -> bool:
    """Return whether AI processing is allowed for *owner_id*.

    AI is opt-out: an account without its own choice follows its Tribe's
    default (*tribe_id*), else the instance default. Files without an owner
    follow the Tribe or instance default. A failed lookup returns ``False`` so a
    database problem never sends text out for an account that might have opted out.
    """
    from app.models import UserProfile

    try:
        value = None
        if owner_id:
            value = _session_call(
                db,
                lambda s: s.query(UserProfile.ai_processing_enabled).filter(UserProfile.user_id == owner_id).scalar(),
            )
        if value is not None:
            return bool(value)
        return tribe_ai_default(tribe_id, db=db)
    except Exception as exc:  # noqa: BLE001 - fail closed
        logger.warning("Could not read the AI setting of an account, treating it as off: %s", type(exc).__name__)
        return False


def _load_config(raw_config: Any) -> dict:
    config = json.loads(raw_config) if isinstance(raw_config, str) and raw_config else raw_config
    return config if isinstance(config, dict) else {}


def tribe_source_decision(tribe_id: str, db: Any) -> bool:
    """Return whether files from a shared source of *tribe_id* may go to AI.

    Until recipient detection (#1143/#1144) names the people a document is for,
    every recipient is unknown: ``default_on`` follows the Tribe default,
    ``all_consent`` needs every member of the Tribe to allow AI.
    """
    from app.models import TribeMembership, TribeSettings

    settings_row = db.query(TribeSettings).filter(TribeSettings.tribe_id == tribe_id).first()
    policy = getattr(settings_row, "tribe_source_ai_policy", None) or "default_on"
    if policy == "all_consent":
        members = [row[0] for row in db.query(TribeMembership.user_id).filter(TribeMembership.tribe_id == tribe_id)]
        return bool(members) and all(ai_enabled_for_owner(m, db=db, tribe_id=tribe_id) for m in members)
    return tribe_ai_default(tribe_id, db=db)


def source_decision(source_integration_id: int | None, db: Any = None) -> bool | None:
    """Return the source's own AI decision, or ``None`` when the owner's choice applies.

    ``False``: the source is set to never use AI (or its config cannot be read).
    ``True``/``False`` for a Tribe source: the Tribe's policy decides.
    ``None``: no source or a user source, so the file owner's choice applies.
    """
    if source_integration_id is None:
        return None
    from app.models import UserIntegration

    def _decide(s: Any) -> bool | None:
        raw = s.query(UserIntegration.config).filter(UserIntegration.id == source_integration_id).scalar()
        if raw is None:
            return None
        config = _load_config(raw)
        if config.get("ai_processing") is False:
            return False
        if config.get("scope") == "tribe" and config.get("tribe_id"):
            return tribe_source_decision(str(config["tribe_id"]), s)
        return None

    try:
        return _session_call(db, _decide)
    except Exception as exc:  # noqa: BLE001 - fail closed
        logger.warning(
            "Could not read the AI setting of source %s, treating it as off: %s",
            source_integration_id,
            type(exc).__name__,
        )
        return False


def source_allows_ai(source_integration_id: int | None, db: Any = None) -> bool:
    """Return False when the source (or its Tribe policy) keeps its documents away from AI."""
    return source_decision(source_integration_id, db=db) is not False


def ai_allowed_for(
    owner_id: str | None, source_integration_id: int | None, tribe_id: str | None = None, db: Any = None
) -> bool:
    """Combine source, owner and Tribe: a source decision wins, otherwise the owner's choice applies."""
    decision = source_decision(source_integration_id, db=db)
    if decision is not None:
        return decision
    return ai_enabled_for_owner(owner_id, db=db, tribe_id=tribe_id)


def sources_without_ai(db: Any) -> list[int]:
    """Return the IDs of source integrations whose documents must not go to AI."""
    return [source_id for source_id, decision in _source_decisions(db).items() if decision is False]


def _source_decisions(db: Any) -> dict[int, bool]:
    """Return every source with its own decision (sources that defer to the owner are left out)."""
    from app.models import UserIntegration

    rows = db.query(UserIntegration.id, UserIntegration.config).filter(UserIntegration.direction == "SOURCE").all()
    tribe_cache: dict[str, bool] = {}
    decisions: dict[int, bool] = {}
    for integration_id, raw in rows:
        try:
            config = _load_config(raw)
        except (TypeError, ValueError):
            decisions[integration_id] = False
            continue
        if config.get("ai_processing") is False:
            decisions[integration_id] = False
        elif config.get("scope") == "tribe" and config.get("tribe_id"):
            tribe = str(config["tribe_id"])
            if tribe not in tribe_cache:
                tribe_cache[tribe] = tribe_source_decision(tribe, db)
            decisions[integration_id] = tribe_cache[tribe]
    return decisions


def ai_enabled_for_file(file_id: int | None, db: Any = None) -> bool:
    """Return whether AI processing is allowed for *file_id* (source, owner and Tribe settings)."""
    if file_id is None:
        return not ai_blocked()
    from app.models import FileRecord

    try:
        row = _session_call(
            db,
            lambda s: (
                s.query(
                    FileRecord.owner_id,
                    FileRecord.source_integration_id,
                    FileRecord.tribe_id,
                    FileRecord.ai_source_locked,
                )
                .filter(FileRecord.id == file_id)
                .first()
            ),
        )
    except Exception as exc:  # noqa: BLE001 - fail closed
        logger.warning("Could not read the owner of file_id=%s, treating AI as off: %s", file_id, type(exc).__name__)
        return False
    owner_id, source_id, tribe_id, locked = row if row is not None else (None, None, None, False)
    if locked:
        return False
    return ai_allowed_for(owner_id, source_id, tribe_id, db=db)


def lock_files_of_source(source_integration_id: int, db: Any) -> int:
    """Before a source is deleted: keep its AI block on its files.

    Deleting a source sets ``source_integration_id`` of its files to NULL, which
    would let queued or retried work fall back to the owner's choice. When the
    source keeps documents away from AI (its own switch, or its Tribe's policy),
    its files are marked ``ai_source_locked`` in the same transaction. Fails
    closed: when the decision cannot be read, the files are locked.

    Returns the number of files that were locked. Does not commit.
    """
    from app.models import FileRecord

    try:
        decision = source_decision(source_integration_id, db=db)
    except Exception:  # noqa: BLE001 - fail closed (source_decision already fails closed)
        decision = False
    if decision is not False:
        return 0
    count = (
        db.query(FileRecord)
        .filter(FileRecord.source_integration_id == source_integration_id, FileRecord.ai_source_locked.is_(False))
        .update({FileRecord.ai_source_locked: True}, synchronize_session=False)
    )
    logger.info("Kept the AI block of source %s on %d file(s) before deleting it", source_integration_id, count)
    return int(count or 0)


def ai_enabled_file_condition(db: Any = None) -> Any:
    """Return a SQLAlchemy condition on ``FileRecord`` that keeps only files that may go to AI.

    Mirrors :func:`ai_enabled_for_file`: a source decision wins, otherwise the
    owner's choice, otherwise the Tribe default, otherwise the instance default.
    """
    from sqlalchemy import and_, false, not_, or_, select

    from app.models import FileRecord, TribeSettings, UserProfile

    try:
        decisions = _session_call(db, _source_decisions)
        tribe_rows = _session_call(
            db, lambda s: s.query(TribeSettings.tribe_id, TribeSettings.ai_default_enabled).all()
        )
    except Exception as exc:  # noqa: BLE001 - fail closed
        logger.warning("Could not read the AI settings of sources, treating AI as off: %s", type(exc).__name__)
        return false()

    explicit_on = select(UserProfile.user_id).where(UserProfile.ai_processing_enabled.is_(True))
    explicit_off = select(UserProfile.user_id).where(UserProfile.ai_processing_enabled.is_(False))
    if default_ai_enabled():
        tribes_off = [tribe for tribe, value in tribe_rows if value is False]
        default_ok = FileRecord.tribe_id.not_in(tribes_off) if tribes_off else None
    else:
        tribes_on = [tribe for tribe, value in tribe_rows if value is True]
        default_ok = FileRecord.tribe_id.in_(tribes_on)
    no_choice = or_(FileRecord.owner_id.is_(None), FileRecord.owner_id.not_in(explicit_off))
    owner_condition = or_(
        FileRecord.owner_id.in_(explicit_on), no_choice if default_ok is None else and_(no_choice, default_ok)
    )

    blocked = [source_id for source_id, allowed in decisions.items() if not allowed]
    allowed = [source_id for source_id, value in decisions.items() if value]
    conditions = owner_condition
    if allowed:
        conditions = or_(FileRecord.source_integration_id.in_(allowed), conditions)
    if blocked:
        conditions = and_(
            or_(FileRecord.source_integration_id.is_(None), not_(FileRecord.source_integration_id.in_(blocked))),
            conditions,
        )
    return and_(FileRecord.ai_source_locked.is_not(True), conditions)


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
_file_tokens: dict[str, contextvars.Token[int | None]] = {}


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


def task_ai_allowed(task: Any, args: tuple, kwargs: dict) -> bool:
    """Return whether the task may make AI calls (file, else source, else owner)."""
    args, kwargs = args or (), kwargs or {}
    file_id = _task_argument(task, args, kwargs, "file_id")
    if isinstance(file_id, int) and not isinstance(file_id, bool):
        return ai_enabled_for_file(file_id)
    source_id = _task_argument(task, args, kwargs, "source_integration_id")
    if isinstance(source_id, int) and not isinstance(source_id, bool):
        decision = source_decision(source_id)
        if decision is not None:
            return decision
    found, owner_id = task_owner(task, args, kwargs)
    return not found or ai_enabled_for_owner(owner_id)


def task_source_allows_ai(task: Any, args: tuple, kwargs: dict) -> bool:
    """Return False when the task's source (or its file's source) keeps documents away from AI."""
    source_id = _task_argument(task, args or (), kwargs or {}, "source_integration_id")
    if isinstance(source_id, int) and not isinstance(source_id, bool):
        return source_allows_ai(source_id)
    return True


def blocked_for_task(task: Any, args: tuple, kwargs: dict) -> bool:
    """Return True when the task's file, source or owner keeps documents away from AI."""
    return not task_ai_allowed(task, args, kwargs)


def _on_task_prerun(
    task_id: str | None = None, task: Any = None, args: Any = None, kwargs: Any = None, **_: Any
) -> None:
    if task is None or task_id is None:
        return
    owner_id: str | None = None
    try:
        call_args, call_kwargs = tuple(args or ()), dict(kwargs or {})
        _found, owner_id = task_owner(task, call_args, call_kwargs)
        blocked = not task_ai_allowed(task, call_args, call_kwargs)
    except Exception as exc:  # noqa: BLE001 - fail closed
        logger.warning("AI guard could not check task %s, blocking AI: %s", task.name, type(exc).__name__)
        blocked = True
    if blocked:
        _task_tokens[task_id] = _ai_blocked.set(True)
    # Always set (also to None), so a worker process never carries one task's account into the next.
    _owner_tokens[task_id] = _ai_owner.set(owner_id or None)
    file_id = _task_argument(task, tuple(args or ()), dict(kwargs or {}), "file_id")
    _file_tokens[task_id] = _ai_file.set(file_id if type(file_id) is int else None)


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
    file_token = _file_tokens.pop(task_id or "", None)
    if file_token is not None:
        try:
            _ai_file.reset(file_token)
        except ValueError:
            _ai_file.set(None)


def install_celery_guard() -> None:
    """Connect the task signals that apply the per-account AI switch to every task."""
    from celery.signals import task_postrun, task_prerun

    task_prerun.connect(_on_task_prerun, weak=False, dispatch_uid="docuelevate_ai_guard_prerun")
    task_postrun.connect(_on_task_postrun, weak=False, dispatch_uid="docuelevate_ai_guard_postrun")
