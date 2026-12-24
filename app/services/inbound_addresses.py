"""Own mail addresses for documents (#1557): choose, check, change and give up.

Every person can have one address and every Tribe can have one, managed by its admins. The operator sets the form of
all addresses with ``INBOUND_MAIL_ADDRESS_PATTERN``; people choose what replaces ``{name}``. By default a random part
follows the name, because sender addresses can be forged and a guessable address is easy to spam.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import secrets
from typing import Any

from sqlalchemy import or_
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.config import settings
from app.models import (
    InboundAddress,
    InboundMail,
    IntegrationDirection,
    IntegrationType,
    RetiredInboundName,
    TribeMembership,
    UserIntegration,
)

logger = logging.getLogger(__name__)

PLACEHOLDER = "{name}"
MIN_SECRET_LENGTH = 16
MIN_NAME, MAX_NAME = 3, 40
MAX_SENDERS = 100
_NAME = re.compile(r"[a-z0-9](?:[a-z0-9.-]*[a-z0-9])")
_SENDER = re.compile(r"[^@\s<>\"',;]{0,64}@[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?\.[a-z0-9-]{2,}")
_ALPHABET = "abcdefghjkmnpqrstuvwxyz23456789"
#: Names people expect to belong to the operator (RFC 2142 and similar).
RESERVED = frozenset(
    "abuse admin administrator billing contact docuelevate help hostmaster info mail mailer-daemon no-reply noreply "
    "postmaster root sales security support webmaster".split()
)


class AddressError(ValueError):
    """The request cannot be fulfilled; ``code`` is the suffix of a ``mail_address.error_…`` translation."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def address_pattern() -> str | None:
    """The configured address form, or ``None`` when it is missing or unusable."""
    pattern = (settings.inbound_mail_address_pattern or "").strip().lower()
    local, _, domain = pattern.rpartition("@")
    return pattern if local.count(PLACEHOLDER) == 1 and domain and PLACEHOLDER not in domain else None


def shared_secret() -> str | None:
    """The provider secret, or ``None`` when it is missing or too short to protect a public endpoint."""
    secret = (settings.inbound_mail_secret or "").strip()
    return secret if len(secret) >= MIN_SECRET_LENGTH else None


def available() -> bool:
    """Whether people can have a mail address on this instance."""
    return bool(address_pattern() and shared_secret())


def full_address(local_part: str) -> str:
    """The complete mail address for *local_part*."""
    return (address_pattern() or PLACEHOLDER).replace(PLACEHOLDER, local_part)


def local_part_of(recipient: str) -> str | None:
    """What stands at ``{name}`` in *recipient*, or ``None`` if the address has another form."""
    pattern = address_pattern()
    if not pattern:
        return None
    before, after = pattern.split(PLACEHOLDER)
    value = recipient.strip().lower()
    if not (value.startswith(before) and value.endswith(after)) or len(value) <= len(before) + len(after):
        return None
    return value[len(before) : len(value) - len(after)]


def _hash(value: str) -> str:
    """Hash a name or owner for the list of retired addresses.

    These rows outlive the account, so the hash is slow on purpose: nobody should find the former address or its
    owner by trying likely ones. The salt is fixed because equal names have to give equal hashes.
    """
    digest = hashlib.scrypt(value.encode("utf-8"), salt=b"docuelevate-retired-address", n=2**14, r=8, p=1, dklen=32)
    return digest.hex()


def _holder(owner_id: str, tribe_id: str | None) -> str:
    """Who may take a retired address again: the same person, or any admin of the same Tribe."""
    return _hash(f"tribe:{tribe_id}" if tribe_id else f"person:{owner_id}")


def clean_name(name: str) -> str:
    """Normalise and check a chosen name; raises :class:`AddressError`."""
    value = (name or "").strip().lower()
    if not MIN_NAME <= len(value) <= MAX_NAME or not _NAME.fullmatch(value) or ".." in value:
        raise AddressError("name_form")
    return value


def is_free(db: Session, local_part: str, owner_id: str, tribe_id: str | None = None) -> bool:
    """Whether *local_part* can be taken: not reserved, not in use and not given up by somebody else."""
    if local_part in RESERVED:
        return False
    if db.query(InboundAddress.id).filter(InboundAddress.local_part == local_part).first():
        return False
    retired = db.query(RetiredInboundName).filter(RetiredInboundName.local_part_hash == _hash(local_part)).first()
    return retired is None or retired.holder_hash == _holder(owner_id, tribe_id)


def suggest(db: Session, name: str, owner_id: str, tribe_id: str | None = None) -> str | None:
    """A free name close to *name*."""
    for number in range(2, 30):
        candidate = f"{name[: MAX_NAME - 3]}-{number}"
        if is_free(db, candidate, owner_id, tribe_id):
            return candidate
    return None


def clean_senders(values: list[str]) -> list[str]:
    """Normalise allowed senders (``name@domain`` or ``@domain``); raises :class:`AddressError`."""
    result: list[str] = []
    for raw in values:
        value = str(raw).strip().lower()
        if not value:
            continue
        if len(value) > 320 or not _SENDER.fullmatch(value):
            raise AddressError("sender_form")
        if value not in result:
            result.append(value)
    if len(result) > MAX_SENDERS:
        raise AddressError("too_many_senders")
    return result


def allowed_senders(address: InboundAddress) -> list[str]:
    """The allow-list of *address*."""
    try:
        value = json.loads(address.allowed_senders or "[]")
    except ValueError:
        return []
    return [str(entry) for entry in value] if isinstance(value, list) else []


def sender_allowed(address: InboundAddress, sender: str) -> bool:
    """Whether *sender* or its domain is on the allow-list of *address*."""
    sender = sender.strip().lower()
    if "@" not in sender:
        return False
    return bool({sender, "@" + sender.rpartition("@")[2]} & set(allowed_senders(address)))


def admin_tribe_ids(db: Session, user_id: str) -> list[str]:
    """Tribes *user_id* administers."""
    rows = db.query(TribeMembership.tribe_id).filter(
        TribeMembership.user_id == user_id, TribeMembership.role == "admin"
    )
    return [str(row.tribe_id) for row in rows]


def manageable(db: Session, user_id: str) -> list[InboundAddress]:
    """The person's own address and those of the Tribes they administer."""
    return (
        db.query(InboundAddress)
        .filter(
            or_(
                InboundAddress.tribe_id.is_(None) & (InboundAddress.owner_id == user_id),
                InboundAddress.tribe_id.in_(admin_tribe_ids(db, user_id)),
            )
        )
        .order_by(InboundAddress.tribe_id.isnot(None), InboundAddress.id)
        .all()
    )


def can_manage(db: Session, address: InboundAddress | None, user_id: str) -> bool:
    """Whether *user_id* may see and change *address*."""
    if address is None:
        return False
    if address.tribe_id:
        return address.tribe_id in admin_tribe_ids(db, user_id)
    return address.owner_id == user_id


def _new_secret() -> str:
    return "".join(secrets.choice(_ALPHABET) for _ in range(8))


def _retire(db: Session, address: InboundAddress) -> None:
    key = _hash(str(address.local_part))
    row = db.query(RetiredInboundName).filter(RetiredInboundName.local_part_hash == key).first()
    if row is None:
        row = RetiredInboundName(local_part_hash=key)
        db.add(row)
    row.holder_hash = _holder(str(address.owner_id), address.tribe_id)


def _tell_worker() -> None:
    """Pass a changed address on to the Cloudflare Email Worker, where one sends copies (#1634)."""
    from app.services.mail_copies import request_sync

    request_sync()


def _sync_source(db: Session, address: InboundAddress) -> None:
    """Create or update the source the documents of *address* carry."""
    source = db.get(UserIntegration, address.integration_id) if address.integration_id else None
    if source is None:
        source = UserIntegration(
            direction=IntegrationDirection.SOURCE, integration_type=IntegrationType.MAIL_ADDRESS, is_active=True
        )
        source.config = json.dumps({"scope": "tribe", "tribe_id": address.tribe_id} if address.tribe_id else {})
        db.add(source)
    source.owner_id = address.owner_id
    source.name = full_address(str(address.local_part))[:255]
    db.flush()
    address.integration_id = source.id


def create(
    db: Session,
    owner_id: str,
    name: str,
    *,
    with_secret: bool,
    tribe_id: str | None,
    senders: list[str],
    kind: str = "scanner",
) -> InboundAddress:
    """Create an address of *owner_id*, or of a Tribe they administer. Commits; raises :class:`AddressError`.

    A person can have one address per *kind*. The one for ``shops`` takes mail from every confirmed sender (#1634).
    """
    if kind != "scanner" and tribe_id is not None:
        raise AddressError("copy_kind")
    name = clean_name(name)
    senders = clean_senders(senders)
    if tribe_id is not None and tribe_id not in admin_tribe_ids(db, owner_id):
        raise AddressError("not_tribe_admin")
    existing = db.query(InboundAddress.id)
    if tribe_id is not None:
        existing = existing.filter(InboundAddress.tribe_id == tribe_id)
    else:
        existing = existing.filter(
            InboundAddress.owner_id == owner_id, InboundAddress.tribe_id.is_(None), InboundAddress.kind == kind
        )
    if existing.first():
        raise AddressError("exists")
    secret = _new_secret() if with_secret else None
    local_part = f"{name}.{secret}" if secret else name
    if not is_free(db, local_part, owner_id, tribe_id):
        raise AddressError("taken")
    address = InboundAddress(
        owner_id=owner_id,
        tribe_id=tribe_id,
        name=name,
        secret_part=secret,
        local_part=local_part,
        allowed_senders=json.dumps(senders),
        hold_unknown=kind != "shops",
        kind=kind,
    )
    db.add(address)
    try:
        db.flush()
        _sync_source(db, address)
        db.commit()
    except IntegrityError:
        db.rollback()
        raise AddressError("taken") from None
    logger.info("Mail address %s created", address.id)
    _tell_worker()
    return address


def rotate(db: Session, address: InboundAddress) -> InboundAddress:
    """Give *address* a new random part. The old address stops working at once. Commits."""
    _retire(db, address)
    address.secret_part = _new_secret()
    address.local_part = f"{address.name}.{address.secret_part}"
    _sync_source(db, address)
    db.commit()
    _tell_worker()
    return address


def remove(db: Session, address: InboundAddress) -> None:
    """Give up *address*: stored mails without documents go, documents and their mails stay readable. Commits."""
    from app.services.inbound_mail import discard_mails
    from app.utils.ai_consent import lock_files_of_source

    _retire(db, address)
    paths = discard_mails(db, address)
    if address.integration_id and (source := db.get(UserIntegration, address.integration_id)):
        # Like removing any source: files keep a source's AI block after their reference is gone.
        lock_files_of_source(int(source.id), db)
        db.delete(source)
    db.delete(address)
    db.commit()
    _tell_worker()
    for path in paths:
        path.unlink(missing_ok=True)


def ensure_tribe_owner(db: Session, address: InboundAddress) -> bool:
    """Keep a Tribe's address with a current admin; ``False`` when the Tribe has none.

    Without this the source would fall back to a personal one and hand the Tribe's post to a former admin.
    """
    from app.utils.tribe_inbox import admins

    if not address.tribe_id:
        return True
    people = admins(db, str(address.tribe_id))
    if not people:
        return False
    if address.owner_id not in people:
        address.owner_id = people[0]
        _sync_source(db, address)
        db.commit()
    return True


def set_ai_allowed(db: Session, address: InboundAddress, allowed: bool) -> None:
    """Set the AI switch of the address's source. The caller commits."""
    _sync_source(db, address)
    source = db.get(UserIntegration, address.integration_id)
    config: dict[str, Any] = json.loads(source.config or "{}")
    config["ai_processing"] = allowed
    source.config = json.dumps(config)


def ai_allowed(db: Session, address: InboundAddress) -> bool:
    """Whether documents of this address may go to AI services."""
    source = db.get(UserIntegration, address.integration_id) if address.integration_id else None
    try:
        return json.loads((source.config if source else None) or "{}").get("ai_processing") is not False
    except ValueError:
        return True


def release_for_account_deletion(db: Session, owner_id: str) -> None:
    """Hand Tribe addresses to another admin and retire the rest. The caller commits."""
    from app.utils.tribe_inbox import admins

    for address in db.query(InboundAddress).filter(InboundAddress.owner_id == owner_id).all():
        others = (
            [person for person in admins(db, str(address.tribe_id)) if person != owner_id] if address.tribe_id else []
        )
        if not others:
            _retire(db, address)
            continue
        address.owner_id = others[0]
        _sync_source(db, address)
        db.query(InboundMail).filter(InboundMail.address_id == address.id).update(
            {InboundMail.owner_id: others[0]}, synchronize_session=False
        )
    db.flush()
