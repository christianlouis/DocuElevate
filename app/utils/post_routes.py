"""Where a person's post comes in and where it goes, for the new interface (#1859, #1860).

Every statement comes from stored data. A time that was never stored is ``None``, and the page says so. Error messages
of providers stay out, because they can contain addresses or tokens.
"""

from __future__ import annotations

import json
import os
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import func
from sqlalchemy.orm import Session

from app.config import settings
from app.models import (
    FileRecord,
    ImapMessageLedger,
    InboundMail,
    IntegrationDirection,
    IntegrationType,
    MobileDevice,
    SftpCredential,
    UserImapAccount,
    UserIntegration,
)
from app.services import inbound_addresses, scan_apps
from app.services.document_places import PROVIDER_NAMES, describe_destination
from app.utils.borrowed_credentials import lender_name
from app.utils.destination_health import REASON_AUTH, REASON_QUOTA, REASON_UNREACHABLE, deferred_deliveries
from app.utils.fact_reminders import instance_now
from app.utils.project_delivery import everyday_destinations
from app.utils.tribe_people import Person

SOURCES_PATH = "/integrations#sources"
DESTINATIONS_PATH = "/integrations#destinations"
MAILBOXES_PATH = "/imap-accounts"
ADDRESS_PATH = "/account/mail-address"
DEVICES_PATH = "/account/devices"
SFTP_PATH = "/account/sftp"
SCAN_APPS_PATH = "/account/scan-apps"

_REASONS = {REASON_AUTH, REASON_QUOTA, REASON_UNREACHABLE}
#: Mails in these states brought nothing into the person's post.
_NO_POST = ("held", "rejected", "expired", "no_documents", "failed")


@dataclass(frozen=True)
class Moment:
    """A point in time in the zone of this installation. ``day`` is ``today``, ``yesterday`` or ``date``."""

    day: str
    at: datetime


@dataclass(frozen=True)
class Source:
    """One way in.

    Attributes:
        kind: ``mailbox``, ``folder``, ``webhook``, ``address``, ``scanner``, ``scan_app`` or ``phone``.
        name: What the person called it.
        href: Page that changes it.
        last: When post last arrived; for ``scanner``, ``scan_app`` and ``phone`` the last contact, because arrivals are not stored.
        broken: The last attempt to fetch post failed.
    """

    kind: str
    name: str
    href: str
    last: Moment | None = None
    broken: bool = False


@dataclass(frozen=True)
class Destination:
    """One storage of the person; ``place`` is a line such as "Dropbox › Post"."""

    name: str
    place: str
    last: Moment | None
    paused: bool
    broken: bool


@dataclass(frozen=True)
class Stop:
    """A storage that takes nothing at the moment.

    Attributes:
        storage: Name of the storage.
        owner: Name of the person whose post waits, or ``None`` for the signed-in person.
        reason: ``auth``, ``quota``, ``unreachable`` or ``other``.
        waiting: Number of letters that go out by themselves once it works again.
        fixer: Name of somebody else who has to act, or ``None`` when the signed-in person can.
    """

    storage: str
    owner: str | None
    reason: str
    waiting: int
    fixer: str | None


def moment(value: datetime | None, now: datetime | None = None) -> Moment | None:
    """Return *value* in the zone of this installation, with how far away it is in days."""
    if value is None:
        return None
    local = instance_now(value if value.tzinfo else value.replace(tzinfo=timezone.utc))
    today = instance_now(now).date()
    day = {today: "today", today - timedelta(days=1): "yesterday"}.get(local.date(), "date")
    return Moment(day, local)


def _config(row: UserIntegration) -> dict[str, Any]:
    try:
        config = json.loads(str(row.config or "{}"))
    except ValueError:
        return {}
    return config if isinstance(config, dict) else {}


def _latest(db: Session, key: Any, value: Any, keys: Iterable[Any], *conditions: Any) -> dict[Any, datetime]:
    """Return the latest *value* per *key* in one query."""
    wanted = list(keys)
    if not wanted:
        return {}
    rows = db.query(key, func.max(value)).filter(key.in_(wanted), *conditions).group_by(key)
    return {found: latest for found, latest in rows if latest is not None}


def sources(db: Session, owner_id: str | None) -> list[Source]:
    """Return what brings post to *owner_id*. What is switched off is left out."""
    if not owner_id:
        return []
    rows = (
        db.query(UserIntegration)
        .filter(
            UserIntegration.owner_id == owner_id,
            UserIntegration.direction == IntegrationDirection.SOURCE,
            UserIntegration.is_active.is_(True),
            UserIntegration.integration_type != IntegrationType.MAIL_ADDRESS,
        )
        .order_by(UserIntegration.id)
        .all()
    )
    arrived = _latest(db, FileRecord.source_integration_id, FileRecord.created_at, [row.id for row in rows])
    kinds = {IntegrationType.IMAP: "mailbox", IntegrationType.WEBHOOK: "webhook"}
    found = [
        Source(
            kinds.get(str(row.integration_type), "folder"),
            str(row.name),
            SOURCES_PATH,
            moment(arrived.get(row.id)),
            bool(row.last_error),
        )
        for row in rows
    ]

    boxes = (
        db.query(UserImapAccount)
        .filter(UserImapAccount.owner_id == owner_id, UserImapAccount.is_active.is_(True))
        .order_by(UserImapAccount.id)
        .all()
    )
    fetched = _latest(
        db,
        ImapMessageLedger.account_ref,
        ImapMessageLedger.downloaded_at,
        [f"user_{owner_id}_{box.id}" for box in boxes],
        ImapMessageLedger.owner_key == owner_id,
    )
    for box in boxes:
        last = fetched.get(f"user_{owner_id}_{box.id}")
        found.append(Source("mailbox", str(box.name), MAILBOXES_PATH, moment(last), bool(box.last_error)))

    if inbound_addresses.available():
        own = inbound_addresses.manageable(db, owner_id)
        mails = _latest(
            db,
            InboundMail.address_id,
            InboundMail.received_at,
            [one.id for one in own],
            InboundMail.state.notin_(_NO_POST),
        )
        for one in own:
            address = inbound_addresses.full_address(str(one.local_part))
            found.append(Source("address", address, ADDRESS_PATH, moment(mails.get(one.id))))

    if settings.sftp_intake_enabled:
        login = db.query(SftpCredential).filter(SftpCredential.owner_id == owner_id).first()
        if login is not None:
            found.append(Source("scanner", str(login.username), SFTP_PATH, moment(login.last_login_at)))

    if settings.scan_app_intake_enabled:
        for app in scan_apps.connections(db, owner_id):
            found.append(Source("scan_app", str(app.name), SCAN_APPS_PATH, moment(app.last_used_at)))

    phones = (
        db.query(MobileDevice)
        .filter(MobileDevice.owner_id == owner_id, MobileDevice.is_active.is_(True))
        .order_by(MobileDevice.id)
    )
    # A phone gets a new row with each new push token, so the same name can be there more than once.
    latest: dict[str, datetime | None] = {}
    for phone in phones:
        name = str(phone.device_name or "")
        seen = phone.last_seen_at or phone.created_at
        if name not in latest or (seen and (latest[name] is None or seen > latest[name])):
            latest[name] = seen
    found.extend(Source("phone", name, DEVICES_PATH, moment(seen)) for name, seen in latest.items())
    return found


def _storages(db: Session, owner_ids: Iterable[str]) -> list[UserIntegration]:
    return (
        db.query(UserIntegration)
        .filter(
            UserIntegration.owner_id.in_(list(owner_ids)),
            UserIntegration.direction == IntegrationDirection.DESTINATION,
            UserIntegration.is_active.is_(True),
            UserIntegration.integration_type.in_(PROVIDER_NAMES),
            everyday_destinations(),
        )
        .order_by(UserIntegration.id)
        .all()
    )


def destinations(db: Session, owner_id: str | None) -> list[Destination]:
    """Return the storages that get the post of *owner_id*. Folders of single projects are left out."""
    if not owner_id:
        return []
    found = []
    for row in _storages(db, [owner_id]):
        place, _ = describe_destination(str(row.integration_type), _config(row))
        paused = row.paused_at is not None
        found.append(
            Destination(str(row.name), place, moment(row.last_used_at), paused, bool(row.last_error) and not paused)
        )
    return found


def stops(db: Session, people: list[Person]) -> list[Stop]:
    """Return the storages that take nothing right now: one's own, and those of the Tribes one administers.

    Args:
        db: Database session.
        people: The result of :func:`app.utils.tribe_people.tribe_people`; the signed-in person comes first.
    """
    me = people[0]
    if me.user_id is None:
        return []
    names = {str(one.user_id): one.name for one in people if one.is_self or one.tribe_ids & me.administers}
    found = []
    for row in _storages(db, names):
        if row.paused_at is None:
            continue
        owner = str(row.owner_id)
        holder = str(row.credentials_owner_id or owner)
        fixer = None if holder == me.user_id else names.get(holder) or lender_name(db, row) or names[owner]
        found.append(
            Stop(
                storage=str(row.name),
                owner=None if owner == me.user_id else names[owner],
                reason=str(row.paused_reason) if row.paused_reason in _REASONS else "other",
                waiting=len(deferred_deliveries(db, int(row.id))),
                fixer=fixer,
            )
        )
    return sorted(found, key=lambda stop: stop.owner is not None)


def last_file_name(db: Session, owner_id: str | None) -> str | None:
    """Return the name under which the newest finished letter of *owner_id* was filed."""
    if not owner_id:
        return None
    path = (
        db.query(FileRecord.processed_file_path)
        .filter(
            FileRecord.owner_id == owner_id,
            FileRecord.processed_file_path.isnot(None),
            FileRecord.deleted_at.is_(None),
        )
        .order_by(FileRecord.id.desc())
        .limit(1)
        .scalar()
    )
    return os.path.basename(str(path)) if path else None
