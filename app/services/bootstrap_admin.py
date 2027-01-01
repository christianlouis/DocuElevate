"""Replace the bootstrap admin (``ADMIN_USERNAME`` / start password) with a person's own account (#1723).

The bootstrap admin is not a row in ``local_users``: its documents, sources and settings hang on
the user name typed at sign-in. :func:`replace_bootstrap_admin` creates the own admin account and
moves everything stored under the old owner id to it in one transaction. From then on ``auth()``
refuses the start password, because an active admin exists in the database.

The columns to move are found by name in the ORM metadata, so a new table is covered without a
change here. ``tests/test_bootstrap_admin.py`` fails when a new column looks like an owner id but
is neither moved nor listed as history.
"""

from __future__ import annotations

import json
import logging
import re
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import Table, func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.config import settings
from app.database import Base
from app.models import (
    FileProcessingStep,
    FileRecord,
    LocalUser,
    LoginIdentity,
    Tribe,
    TribeMembership,
    UserIntegration,
    UserProfile,
    UserSession,
)
from app.services.account_deletion import deletion_blocked
from app.utils.features import home_mode
from app.utils.local_auth import hash_password
from app.utils.tribe_scope import ensure_personal_scope, personal_tribe_id

logger = logging.getLogger(__name__)

BOOTSTRAP_USER_ID = "admin"
BOOTSTRAP_EMAIL_SUFFIX = "@local.docuelevate"

#: Columns that hold an owner id, wherever they appear.
OWNER_COLUMNS = frozenset(
    {
        "accepted_by",
        "ai_key_set_by",
        "answered_by",
        "applied_by",
        "confirmed_by",
        "created_by",
        "credentials_owner_id",
        "decided_by",
        "deleted_by",
        "invited_by",
        "invitee_id",
        "made_by",
        "owner_id",
        "owner_key",
        "page_turns_by",
        "text_corrections_by",
        "person_owner_id",
        "principal_id",
        "published_by",
        "recipient_id",
        "removed_by",
        "resolved_by",
        "reviewed_by",
        "run_by",
        "shared_with_user_id",
        "updated_by",
        "user_id",
    }
)

#: Text columns that hold a JSON list of owner ids.
OWNER_LIST_COLUMNS = frozenset({"answerable_by", "confirmed_recipients", "member_ids", "recipient_ids", "recipients"})

#: Tables that stay as they are: hashes of deleted accounts, and sessions, which are revoked instead.
KEPT_TABLES = frozenset({"account_deletion_tombstones", "user_sessions"})

#: Documents touched within this time count as being processed. Older open steps are stuck, not running.
PROCESSING_WINDOW = timedelta(minutes=30)


class BootstrapAdminError(Exception):
    """The own admin account cannot be created. ``code`` names the reason for the user interface."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def is_bootstrap_admin(user: Any) -> bool:
    """Return whether *user* is the admin that signed in with the start password."""
    return (
        isinstance(user, dict)
        and user.get("id") == BOOTSTRAP_USER_ID
        and bool(user.get("is_admin"))
        and str(user.get("email") or "").endswith(BOOTSTRAP_EMAIL_SUFFIX)
    )


def _active_admin_exists(db: Session) -> bool:
    return (
        db.query(LocalUser.id).filter(LocalUser.is_admin.is_(True), LocalUser.is_active.is_(True)).first() is not None
    )


def needs_own_admin_account(db: Session, user: Any) -> bool:
    """Return whether *user* still works with the start password of an installation at home."""
    return (
        home_mode() and bool(settings.multi_user_enabled) and is_bootstrap_admin(user) and not _active_admin_exists(db)
    )


def _documents_in_progress(db: Session, owner_id: str) -> bool:
    """Return whether documents of *owner_id* are being processed.

    Queued tasks carry the owner id and skip a document that changed hands, so the move waits.
    """
    cutoff = datetime.now(timezone.utc) - PROCESSING_WINDOW
    return (
        db.query(FileProcessingStep.id)
        .join(FileRecord, FileRecord.id == FileProcessingStep.file_id)
        .filter(
            FileRecord.owner_id == owner_id,
            FileProcessingStep.status == "in_progress",
            FileProcessingStep.updated_at > cutoff,
        )
        .first()
        is not None
    )


def _free_username(db: Session, email: str) -> str:
    """Derive a user name from the mail address; people sign in with either of the two."""
    base = re.sub(r"[^a-zA-Z0-9_-]+", "-", email.split("@", 1)[0]).strip("-")[:56]
    if len(base) < 3:
        base = f"user-{base}".rstrip("-")
    name, number = base, 2
    while db.query(LocalUser.id).filter(func.lower(LocalUser.username) == name.lower()).first() is not None:
        name, number = f"{base}-{number}", number + 1
    return name


def _replace_value(db: Session, table: Table, column: str, old: str, new: str) -> None:
    """Set *column* from *old* to *new*. A row that collides with one of the new owner stays behind."""
    col = table.c[column]
    try:
        with db.begin_nested():
            db.execute(update(table).where(col == old).values({column: new}))
        return
    except IntegrityError:
        logger.info("Moving %s.%s row by row because some rows collide", table.name, column)
    keys = list(table.primary_key.columns)
    for row in db.execute(select(*keys).where(col == old)).all():
        try:
            with db.begin_nested():
                match = [key == value for key, value in zip(keys, row, strict=True)]
                db.execute(update(table).where(*match).values({column: new}))
        except IntegrityError:
            logger.warning("Kept one row of %s under the old owner: the new owner has the same entry", table.name)


def _replace_in_json_lists(db: Session, table: Table, column: str, old: str, new: str) -> None:
    col = table.c[column]
    keys = list(table.primary_key.columns)
    for *key, raw in db.execute(select(*keys, col).where(col.contains(json.dumps(old)[1:-1], autoescape=True))).all():
        try:
            values = json.loads(raw)
        except (TypeError, ValueError):
            continue
        if not isinstance(values, list) or old not in values:
            continue
        changed = list(dict.fromkeys(new if value == old else value for value in values))
        match = [name == value for name, value in zip(keys, key, strict=True)]
        db.execute(update(table).where(*match).values({column: json.dumps(changed)}))


def _move_personal_tribe(db: Session, old: str, new: str) -> None:
    """Move what belongs to the personal Tribe of *old*; its id is derived from the owner id."""
    old_id = personal_tribe_id(old)
    _tenant, new_id = ensure_personal_scope(db, new)
    db.flush()
    old_tribe = db.get(Tribe, old_id)
    if old_tribe is None:
        return
    # The new owner already is a member of the new personal Tribe.
    db.query(TribeMembership).filter(
        TribeMembership.tribe_id == old_id, TribeMembership.user_id.in_([old, new])
    ).delete(synchronize_session=False)
    tables = [table for table in Base.metadata.sorted_tables if "tribe_id" in table.c]
    for table in tables:
        _replace_value(db, table, "tribe_id", old_id, new_id)

    for profile in db.query(UserProfile).filter(UserProfile.onboarding_journey_state.contains(old_id)):
        profile.onboarding_journey_state = str(profile.onboarding_journey_state).replace(old_id, new_id)
    for integration in db.query(UserIntegration).filter(UserIntegration.config.contains(old_id)):
        integration.config = str(integration.config).replace(old_id, new_id)

    # Deleting a Tribe removes its rows, so an old Tribe that still holds something stays.
    if any(db.execute(select(func.count()).select_from(t).where(t.c.tribe_id == old_id)).scalar() for t in tables):
        logger.warning("Kept the old personal Tribe because some of its rows could not be moved")
        return
    custom_name = str(old_tribe.name)
    db.delete(old_tribe)
    db.flush()
    if custom_name != f"Personal space for {old}":
        new_tribe = db.get(Tribe, new_id)
        if new_tribe is not None:
            new_tribe.name = custom_name  # type: ignore[assignment]


def move_owner(db: Session, old: str, new: str) -> list[int]:
    """Move everything stored under owner id *old* to *new* and return the ids of the moved documents.

    The caller commits. Calling it again is safe and picks up what arrived in the meantime.
    """
    if not old or not new or old == new:
        return []
    db.flush()
    file_ids = [int(row.id) for row in db.query(FileRecord.id).filter(FileRecord.owner_id == old)]
    for table in Base.metadata.sorted_tables:
        if table.name in KEPT_TABLES:
            continue
        for column in table.columns:
            if column.name in OWNER_COLUMNS:
                _replace_value(db, table, column.name, old, new)
            elif column.name in OWNER_LIST_COLUMNS:
                _replace_in_json_lists(db, table, column.name, old, new)
    # A connected sign-in brings the old name along. Without one it uses the new owner id, where the data is now.
    db.query(LoginIdentity).filter(LoginIdentity.username == old).update({"username": None})
    # The statements above went past the identity map.
    db.expire_all()
    _move_personal_tribe(db, old, new)
    db.flush()
    db.expire_all()
    return file_ids


def refresh_search(file_ids: list[int]) -> None:
    """Rebuild the search entries of moved documents; they carry the owner id. Call it after the commit."""
    from app.utils.document_transfer import queue_vector_reindex
    from app.utils.file_privacy import queue_privacy_reconciliation

    queue_privacy_reconciliation(file_ids)
    if settings.vector_index_enabled:
        queue_vector_reindex(file_ids)


def _move_default_owner(db: Session, old: str, new: str) -> None:
    """Point the instance settings that name an owner to the new account."""
    from app.utils.settings_service import save_setting_to_db
    from app.utils.settings_sync import notify_settings_updated

    keys = [
        key for key in ("default_owner_id", "document_intake_shared_owner_id") if getattr(settings, key, None) == old
    ]
    for key in keys:
        if not save_setting_to_db(db, key, new, changed_by=new):
            logger.error("Could not point the setting %s to the new admin account", key)
    if keys:
        notify_settings_updated()


def _with_account_done(raw: Any) -> str:
    """Mark the account step of the wizard as completed in the stored journey."""
    try:
        journey = json.loads(raw or "{}")
    except (TypeError, ValueError):
        journey = {}
    if not isinstance(journey, dict):
        journey = {}
    completed = journey.get("completed")
    journey["completed"] = sorted({*(completed if isinstance(completed, list) else []), "account"})
    return json.dumps(journey, separators=(",", ":"))


def replace_bootstrap_admin(db: Session, *, old_owner: str, email: str, display_name: str, password: str) -> LocalUser:
    """Create the own admin account and move everything of the bootstrap admin to it.

    Raises:
        BootstrapAdminError: ``email_taken`` or ``documents_processing``. Nothing was changed then.
    """
    email = email.strip()
    known = (
        db.query(LocalUser.id).filter(func.lower(LocalUser.email) == email.lower()).first()
        or db.query(UserProfile.id)
        .filter(func.lower(UserProfile.user_id) == email.lower(), UserProfile.user_id != old_owner)
        .first()
    )
    if known or deletion_blocked(db, email):
        raise BootstrapAdminError("email_taken")
    if _documents_in_progress(db, old_owner):
        raise BootstrapAdminError("documents_processing")

    user = LocalUser(
        email=email,
        username=_free_username(db, email),
        display_name=display_name.strip() or None,
        hashed_password=hash_password(password),
        is_active=True,
        is_admin=True,
    )
    try:
        db.add(user)
        file_ids = move_owner(db, old_owner, email)
        profile = db.query(UserProfile).filter(UserProfile.user_id == email).first()
        if profile is None:
            profile = UserProfile(user_id=email)
            db.add(profile)
        profile.display_name = user.display_name or user.username
        profile.contact_email = email  # type: ignore[assignment]
        # The bootstrap admin may have finished the older wizard. The new steps follow in any case.
        profile.onboarding_completed = False  # type: ignore[assignment]
        profile.onboarding_current_step = 2  # type: ignore[assignment]
        profile.onboarding_journey_state = _with_account_done(profile.onboarding_journey_state)  # type: ignore[assignment]
        now = datetime.now(timezone.utc)
        db.query(UserSession).filter(
            UserSession.user_id.in_({old_owner, settings.admin_username or BOOTSTRAP_USER_ID}),
            UserSession.is_revoked.is_(False),
        ).update({"is_revoked": True, "revoked_at": now}, synchronize_session=False)
        db.commit()
        db.refresh(user)
    except IntegrityError as exc:
        db.rollback()
        raise BootstrapAdminError("email_taken") from exc
    except Exception:
        db.rollback()
        raise

    logger.info("[SECURITY] BOOTSTRAP_ADMIN_REPLACED documents=%d", len(file_ids))
    _move_default_owner(db, old_owner, email)
    refresh_search(file_ids)
    _queue_late_arrivals(old_owner, email)
    return user


def _queue_late_arrivals(old: str, new: str) -> None:
    from app.tasks.bootstrap_admin import move_late_arrivals

    try:
        move_late_arrivals.apply_async(args=[old, new], countdown=900)
    except Exception as exc:  # noqa: BLE001 - the account exists; only the second look is missing
        logger.warning("Could not queue the second look for late documents: %s", type(exc).__name__)
