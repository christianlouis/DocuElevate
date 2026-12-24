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
``"scope": "tribe"`` is a shared intake of that Tribe. For its files the people a
document is for decide, not the admin who set the source up:

* Assigned documents (sheet, inbox, learned number): every recipient must allow AI.
* Waiting documents whose text names the people for certain: the same.
* Waiting documents that name nobody for certain: the Tribe admin's policy
  decides. ``default_on`` uses AI unless a person the text may be about objected,
  ``all_consent`` keeps them away from AI until somebody assigned them.

The people are recognised from locally read text (:mod:`app.utils.intake_people`).
Before that, a document only goes to AI when the answer cannot depend on them.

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
from collections.abc import Iterable, Iterator
from typing import Any

from app.config import settings
from app.utils.ai_training import _ai_file

logger = logging.getLogger(__name__)

# Cloud OCR engines. Tesseract and EasyOCR run locally and stay allowed.
CLOUD_OCR_PROVIDERS = frozenset({"azure", "mistral", "google_docai", "aws_textract"})

# AI rule of a Tribe for its shared sources (``TribeSettings.tribe_source_ai_policy``).
POLICY_DEFAULT_ON = "default_on"
POLICY_ALL_CONSENT = "all_consent"
# ``FileRecord.intake_people_state``; NULL means the text was not checked yet.
PEOPLE_CLEAR = "clear"
PEOPLE_UNCLEAR = "unclear"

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


def _tribe_policy(tribe_id: str, db: Any) -> str:
    from app.models import TribeSettings

    value = db.query(TribeSettings.tribe_source_ai_policy).filter(TribeSettings.tribe_id == tribe_id).scalar()
    return str(value or POLICY_DEFAULT_ON)


def tribe_source_decision(tribe_id: str, db: Any) -> bool:
    """Return whether a file from a shared source of *tribe_id* may go to AI before anybody knows whom it is for.

    ``default_on``: only when the Tribe default is on and no member objected, because then the answer is the
    same for every recipient. ``all_consent``: never, the recipients have to be known first.
    """
    from app.models import TribeMembership, UserProfile

    if _tribe_policy(tribe_id, db) == POLICY_ALL_CONSENT or not tribe_ai_default(tribe_id, db=db):
        return False
    objection = (
        db.query(TribeMembership.id)
        .join(UserProfile, UserProfile.user_id == TribeMembership.user_id)
        .filter(TribeMembership.tribe_id == tribe_id, UserProfile.ai_processing_enabled.is_(False))
        .first()
    )
    return objection is None


def _intake_decision(record: Any, db: Any) -> bool:
    """Return whether a document of a Tribe's shared intake may go to AI (its people decide, see the module text)."""
    from app.models import DocumentRecipient, IntakePerson

    tribe_id = str(record.tribe_id)
    if not record.assignment_pending:
        people = [row[0] for row in db.query(DocumentRecipient.user_id).filter(DocumentRecipient.file_id == record.id)]
        return all(ai_enabled_for_owner(p, db=db, tribe_id=tribe_id) for p in [record.owner_id, *people])
    if record.intake_people_state is None:
        return tribe_source_decision(tribe_id, db)
    if record.intake_people_state != PEOPLE_CLEAR and (
        _tribe_policy(tribe_id, db) == POLICY_ALL_CONSENT or not tribe_ai_default(tribe_id, db=db)
    ):
        return False
    people = [row[0] for row in db.query(IntakePerson.user_id).filter(IntakePerson.file_id == record.id)]
    if record.intake_people_state == PEOPLE_CLEAR and not people:
        return False  # the recognised person's row is gone: nobody is left who could allow it
    return all(ai_enabled_for_owner(p, db=db, tribe_id=tribe_id) for p in people)


def source_decision(source_integration_id: int | None, db: Any = None) -> bool | None:
    """Return the source's own AI decision, or ``None`` when the owner's choice applies.

    ``False``: the source is set to never use AI (or its config cannot be read).
    ``True``/``False`` for a Tribe source: the answer before the recipients are known
    (:func:`tribe_source_decision`); :func:`ai_enabled_for_file` looks at the recipients.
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


def source_switched_off(source_integration_id: int | None, db: Any) -> bool:
    """Return True when the source itself never uses AI, or when its config cannot be read."""
    if source_integration_id is None:
        return False
    from app.models import UserIntegration

    raw = db.query(UserIntegration.config).filter(UserIntegration.id == source_integration_id).scalar()
    try:
        return _load_config(raw).get("ai_processing") is False
    except (TypeError, ValueError):
        return True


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


def _sources_switched_off(db: Any) -> list[int]:
    """Return the sources that never use AI themselves (own switch, or a config that cannot be read)."""
    from app.models import UserIntegration

    off: list[int] = []
    for source_id, raw in db.query(UserIntegration.id, UserIntegration.config).filter(
        UserIntegration.direction == "SOURCE"
    ):
        try:
            if _load_config(raw).get("ai_processing") is False:
                off.append(source_id)
        except (TypeError, ValueError):
            off.append(source_id)
    return off


def ai_enabled_for_file(file_id: int | None, db: Any = None) -> bool:
    """Return whether AI processing is allowed for *file_id* (source, recipients or owner, Tribe settings)."""
    if file_id is None:
        return not ai_blocked()
    try:
        return bool(_session_call(db, lambda s: _file_decision(s, file_id)))
    except Exception as exc:  # noqa: BLE001 - fail closed
        logger.warning(
            "Could not read the AI settings of file_id=%s, treating AI as off: %s", file_id, type(exc).__name__
        )
        return False


def _file_decision(db: Any, file_id: int) -> bool:
    from app.models import FileRecord

    row = (
        db.query(
            FileRecord.id,
            FileRecord.owner_id,
            FileRecord.source_integration_id,
            FileRecord.tribe_id,
            FileRecord.ai_source_locked,
            FileRecord.tribe_intake,
            FileRecord.assignment_pending,
            FileRecord.intake_people_state,
        )
        .filter(FileRecord.id == file_id)
        .first()
    )
    if row is None:
        return ai_allowed_for(None, None, None, db=db)
    if row.ai_source_locked:
        return False
    if row.tribe_intake:
        return not source_switched_off(row.source_integration_id, db) and _intake_decision(row, db)
    return ai_allowed_for(row.owner_id, row.source_integration_id, row.tribe_id, db=db)


def lock_files_of_source(source_integration_id: int, db: Any) -> int:
    """Before a source is deleted: keep its AI block on its files.

    Deleting a source sets ``source_integration_id`` of its files to NULL, which
    would let queued or retried work fall back to the owner's choice. When the
    source keeps documents away from AI (its own switch, or its Tribe's policy),
    its files are marked ``ai_source_locked`` in the same transaction. Documents
    of a Tribe's intake need the lock only for the source's own switch: the
    Tribe's rule and their recipients stay with them. Fails closed: when the
    decision cannot be read, the files are locked.

    Returns the number of files that were locked. Does not commit.
    """
    from app.models import FileRecord

    try:
        decision = source_decision(source_integration_id, db=db)
        switched_off = source_switched_off(source_integration_id, db)
    except Exception:  # noqa: BLE001 - fail closed (source_decision already fails closed)
        decision, switched_off = False, True
    if decision is not False:
        return 0
    files = db.query(FileRecord).filter(
        FileRecord.source_integration_id == source_integration_id, FileRecord.ai_source_locked.is_(False)
    )
    if not switched_off:
        files = files.filter(FileRecord.tribe_intake.is_(False))
    count = files.update({FileRecord.ai_source_locked: True}, synchronize_session=False)
    logger.info("Kept the AI block of source %s on %d file(s) before deleting it", source_integration_id, count)
    return int(count or 0)


def ai_enabled_file_condition(db: Any = None) -> Any:
    """Return a SQLAlchemy condition on ``FileRecord`` that keeps only files that may go to AI.

    Mirrors :func:`ai_enabled_for_file`: the recipients decide for documents of a
    Tribe's shared intake; for all others a source decision wins, otherwise the
    owner's choice, the Tribe default and the instance default.
    """
    from sqlalchemy import and_, false, not_, or_, select, true

    from app.models import DocumentRecipient, FileRecord, IntakePerson, TribeMembership, TribeSettings, UserProfile

    try:
        decisions = _session_call(db, _source_decisions)
        switched_off = _session_call(db, _sources_switched_off)
        tribe_rows = _session_call(
            db,
            lambda s: s.query(
                TribeSettings.tribe_id, TribeSettings.ai_default_enabled, TribeSettings.tribe_source_ai_policy
            ).all(),
        )
    except Exception as exc:  # noqa: BLE001 - fail closed
        logger.warning("Could not read the AI settings of sources, treating AI as off: %s", type(exc).__name__)
        return false()

    explicit_on = select(UserProfile.user_id).where(UserProfile.ai_processing_enabled.is_(True))
    explicit_off = select(UserProfile.user_id).where(UserProfile.ai_processing_enabled.is_(False))
    default_ok: Any
    if default_ai_enabled():
        default_ok = FileRecord.tribe_id.not_in([row[0] for row in tribe_rows if row[1] is False])
    else:
        default_ok = FileRecord.tribe_id.in_([row[0] for row in tribe_rows if row[1] is True])

    def allows(user_column: Any) -> Any:
        """The person in *user_column* allows AI: own choice, else the default of the document's Tribe."""
        no_choice = or_(user_column.is_(None), user_column.not_in(explicit_off))
        return or_(user_column.in_(explicit_on), and_(no_choice, default_ok))

    owner_condition = allows(FileRecord.owner_id)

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

    def nobody_objects(model: Any) -> Any:
        """No person recorded for the document in *model* keeps it away from AI."""
        return ~(select(model.id).where(model.file_id == FileRecord.id, not_(allows(model.user_id))).exists())

    consent_tribes = [row[0] for row in tribe_rows if row[2] == POLICY_ALL_CONSENT]
    tribe_rule = and_(FileRecord.tribe_id.not_in(consent_tribes), default_ok)
    tribes_with_objection = (
        select(TribeMembership.tribe_id)
        .join(UserProfile, UserProfile.user_id == TribeMembership.user_id)
        .where(UserProfile.ai_processing_enabled.is_(False))
    )
    has_people = select(IntakePerson.id).where(IntakePerson.file_id == FileRecord.id).exists()
    waiting = or_(
        and_(FileRecord.intake_people_state.is_(None), tribe_rule, FileRecord.tribe_id.not_in(tribes_with_objection)),
        and_(FileRecord.intake_people_state == PEOPLE_CLEAR, has_people, nobody_objects(IntakePerson)),
        and_(FileRecord.intake_people_state == PEOPLE_UNCLEAR, tribe_rule, nobody_objects(IntakePerson)),
    )
    intake = or_(
        and_(FileRecord.assignment_pending.is_(False), owner_condition, nobody_objects(DocumentRecipient)),
        and_(FileRecord.assignment_pending.is_(True), waiting),
    )
    source_on: Any = true()
    if switched_off:
        source_on = or_(
            FileRecord.source_integration_id.is_(None), FileRecord.source_integration_id.not_in(switched_off)
        )
    return and_(
        FileRecord.ai_source_locked.is_not(True),
        or_(
            and_(FileRecord.tribe_intake.is_(False), conditions),
            and_(FileRecord.tribe_intake.is_(True), source_on, intake),
        ),
    )


def files_allowing_ai(file_ids: Iterable[int], db: Any) -> set[int]:
    """Return which of *file_ids* may go to AI, with one query."""
    from app.models import FileRecord

    ids = list(file_ids)
    if not ids:
        return set()
    return {row[0] for row in db.query(FileRecord.id).filter(FileRecord.id.in_(ids), ai_enabled_file_condition(db))}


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


def set_task_ai(allowed: bool) -> None:
    """Allow or block AI for the rest of the running task.

    The guard decides when a task starts. A task that then finds out whom a shared document is for corrects
    that here, before its AI step. The guard's cleanup after the task undoes the change.
    """
    from celery import current_task

    task_id = getattr(getattr(current_task, "request", None), "id", None)
    if task_id and allowed == _ai_blocked.get():
        _task_tokens.setdefault(task_id, _ai_blocked.set(not allowed))


def install_celery_guard() -> None:
    """Connect the task signals that apply the per-account AI switch to every task."""
    from celery.signals import task_postrun, task_prerun

    task_prerun.connect(_on_task_prerun, weak=False, dispatch_uid="docuelevate_ai_guard_prerun")
    task_postrun.connect(_on_task_postrun, weak=False, dispatch_uid="docuelevate_ai_guard_postrun")
