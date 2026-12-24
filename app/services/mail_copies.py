"""Copies of incoming mail to the user's own mailbox, sent by the Cloudflare Email Worker (#1634).

DocuElevate only decides where a copy may go and never sends one itself:

* **Routes.** One Workers KV entry per mail address tells the Worker which kind it is and where its copy goes. The key is
  a hash of the address, the value holds no name. :func:`sync` compares all entries with the database and repairs them.
* **Destinations.** Cloudflare copies only to addresses whose owner clicked the link in a mail from Cloudflare. A
  destination DocuElevate created is removed there as soon as no mail address uses it (:class:`InboundCopyTarget`).

The API token can change every destination of the account. Addresses DocuElevate did not create are never removed.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import time
from typing import Any

import requests
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.config import settings
from app.models import InboundAddress, InboundCopyTarget
from app.services import inbound_addresses
from app.services.inbound_addresses import AddressError

logger = logging.getLogger(__name__)

SCANNER, SHOPS = "scanner", "shops"
PENDING, VERIFIED, PAUSED = "pending", "verified", "paused"
COPIED, AUTH, CAP, FAILED = "copied", "auth", "cap", "failed"
RESULTS = (COPIED, AUTH, CAP, FAILED)

API = "https://api.cloudflare.com/client/v4"
TIMEOUT = (5, 20)
PREFIX = "route:"
PAGE = 50
#: Cloudflare allows this many destination addresses per account, for all purposes together.
MAX_DESTINATIONS = 200
WARN_DESTINATIONS = 150
#: The Worker's report of this many failed copies in a row stops further ones.
MAX_FAILURES = 3
MAX_EMAIL = 90  # Cloudflare's limit
COUNT_SECONDS = 900
_counted: tuple[float, int] | None = None
_EMAIL = re.compile(r"[a-z0-9.!#$%&'*+/=?^_`{|}~-]{1,64}@(?:[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\.)+[a-z0-9-]{2,}")


class CloudflareError(RuntimeError):
    """Cloudflare did not do what was asked. The text holds a status only, never an address or the token."""


def _account() -> tuple[str, str, str] | None:
    values = (
        settings.mail_copy_cloudflare_account_id,
        settings.mail_copy_cloudflare_namespace_id,
        settings.mail_copy_cloudflare_api_token,
    )
    account, namespace, token = ((value or "").strip() for value in values)
    if not re.fullmatch(r"[0-9a-f]{32}", account) or not re.fullmatch(r"[0-9a-f]{32}", namespace) or not token:
        return None
    return account, namespace, token


def available() -> bool:
    """Whether people can set up an address for shops on this instance."""
    return inbound_addresses.available() and _account() is not None


def _call(method: str, path: str, *, missing_ok: bool = False, **options: Any) -> dict[str, Any]:
    """Send one request to the account. *path* starts behind ``/accounts/<id>``."""
    account = _account()
    if account is None:
        raise CloudflareError("not configured")
    try:
        response = requests.request(
            method,
            f"{API}/accounts/{account[0]}{path}",
            headers={"Authorization": f"Bearer {account[2]}"},
            timeout=TIMEOUT,
            allow_redirects=False,
            **options,
        )
        if missing_ok and response.status_code == 404:
            return {}
        data = response.json()
    except (requests.RequestException, ValueError) as exc:
        raise CloudflareError(type(exc).__name__) from None
    if response.status_code != 200 or not isinstance(data, dict) or data.get("success") is not True:
        raise CloudflareError(f"HTTP {response.status_code}")
    return data


# --- Destinations ------------------------------------------------------------------------------------------------


def _destinations() -> list[dict[str, Any]]:
    """All destination addresses of the account, also those of other users of the account."""
    found: list[dict[str, Any]] = []
    for page in range(1, MAX_DESTINATIONS // PAGE + 2):
        rows = _call("GET", "/email/routing/addresses", params={"page": page, "per_page": PAGE}).get("result") or []
        found += rows
        if len(rows) < PAGE:
            break
    return found


def crowded_destinations() -> int:
    """The number of destination addresses once it comes close to Cloudflare's limit, else 0 (for operators).

    Cloudflare is asked at most every 15 minutes, because the overview of the operator reloads often.
    """
    global _counted
    if not available():
        return 0
    if _counted is None or time.monotonic() - _counted[0] > COUNT_SECONDS:
        try:
            count = len(_destinations())
        except CloudflareError as exc:
            logger.warning("Destination addresses not counted: %s", exc)
            count = _counted[1] if _counted else 0
        _counted = (time.monotonic(), count)
    return _counted[1] if _counted[1] >= WARN_DESTINATIONS else 0


def _clean_email(value: str) -> str:
    email = value.strip().lower()
    if len(email) > MAX_EMAIL or not _EMAIL.fullmatch(email):
        raise AddressError("copy_form")
    pattern = inbound_addresses.address_pattern() or ""
    if email.rpartition("@")[2] == pattern.rpartition("@")[2]:
        raise AddressError("copy_loop")
    return email


def _remove_target(db: Session, target: InboundCopyTarget) -> None:
    _call("DELETE", f"/email/routing/addresses/{target.external_id}", missing_ok=True)
    db.delete(target)


def set_copy(db: Session, address: InboundAddress, value: str, login_email: str) -> None:
    """Let the copies of *address* go to *value* once its owner has confirmed that to Cloudflare. Commits.

    Asking again for an address that still waits sends the confirmation mail once more. An address that already is a
    destination of the account belongs to somebody else, unless it is the person's own sign-in address: its owner
    agreed to other mail, not to this. Raises :class:`AddressError` or :class:`CloudflareError`.
    """
    if address.kind != SHOPS:
        raise AddressError("copy_kind")
    email = _clean_email(value)
    if email == address.copy_to and address.copy_state != PENDING:
        return
    used_elsewhere = (
        db.query(InboundAddress.id).filter(InboundAddress.copy_to == email, InboundAddress.id != address.id).first()
    )
    if used_elsewhere and email != login_email.strip().lower():
        raise AddressError("copy_taken")
    known = _destinations()
    existing = next((row for row in known if str(row.get("email", "")).lower() == email), None)
    target = db.query(InboundCopyTarget).filter(InboundCopyTarget.email == email).first()
    if existing and target and not existing.get("verified") and not used_elsewhere:
        _remove_target(db, target)  # only a new destination makes Cloudflare send its mail again
        db.flush()
        known.remove(existing)
        existing = target = None
    if existing is None:
        if len(known) >= MAX_DESTINATIONS:
            raise AddressError("copy_full")
        existing = _call("POST", "/email/routing/addresses", json={"email": email}).get("result") or {}
        external_id = str(existing.get("id") or existing.get("tag") or "")
        if not re.fullmatch(r"[0-9a-zA-Z-]{1,64}", external_id):
            raise CloudflareError("no id")
        if target is None:
            target = InboundCopyTarget(email=email)
            db.add(target)
        target.external_id = external_id
    elif email != login_email.strip().lower() and address.copy_to != email:
        raise AddressError("copy_taken")
    address.copy_to = email
    address.copy_state = VERIFIED if existing.get("verified") else PENDING
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise AddressError("copy_taken") from None


def stop_copy(db: Session, address: InboundAddress) -> None:
    """Send no more copies of the mail to *address*. Commits; :func:`sync` removes the destination."""
    address.copy_to = address.copy_state = None
    db.commit()


def resume(db: Session, address: InboundAddress) -> None:
    """Send copies again after failures. Commits."""
    if address.copy_state == PAUSED:
        address.copy_state = PENDING
        db.commit()
        refresh(db, address)


def refresh(db: Session, address: InboundAddress, known: list[dict[str, Any]] | None = None) -> None:
    """Ask Cloudflare whether the waiting destination of *address* is confirmed by now. Commits."""
    if address.copy_state != PENDING:
        return
    for row in _destinations() if known is None else known:
        if str(row.get("email", "")).lower() == address.copy_to and row.get("verified"):
            address.copy_state = VERIFIED
            db.commit()


def note_failures(db: Session, address: InboundAddress, failures: int) -> bool:
    """Pause the copies after too many failures in a row; returns whether that happened now. Commits."""
    if failures < MAX_FAILURES or address.copy_state != VERIFIED:
        return False
    address.copy_state = PAUSED
    db.commit()
    logger.warning("Copies of mail address %s paused after %d failures", address.id, failures)
    return True


def paused_query(db: Session, owner_id: str | None) -> Any:
    """The person's addresses whose copies are paused."""
    return db.query(InboundAddress.id).filter(InboundAddress.owner_id == owner_id, InboundAddress.copy_state == PAUSED)


# --- Routes ------------------------------------------------------------------------------------------------------


def route_key(full_address: str) -> str:
    """The KV key of a mail address; the Worker computes the same."""
    return PREFIX + hashlib.sha256(full_address.strip().lower().encode()).hexdigest()


def route_of(address: InboundAddress) -> tuple[str, str]:
    """Key and value the Worker needs for *address*. The copy address is only passed on while copies are sent."""
    key = route_key(inbound_addresses.full_address(str(address.local_part)))
    active = address.kind == SHOPS and address.copy_state == VERIFIED
    entry = {
        "id": key[len(PREFIX) :][:16],
        "kind": address.kind,
        "copy_to": address.copy_to if active else None,
        "copy_state": address.copy_state,
    }
    return key, json.dumps(entry, sort_keys=True)


def _stored_routes(namespace: str) -> dict[str, Any]:
    """Keys in the namespace with the fingerprint of their value."""
    found: dict[str, Any] = {}
    cursor = ""
    while True:
        params: dict[str, Any] = {"prefix": PREFIX, "limit": 1000, **({"cursor": cursor} if cursor else {})}
        data = _call("GET", f"/storage/kv/namespaces/{namespace}/keys", params=params)
        for row in data.get("result") or []:
            found[str(row.get("name"))] = (row.get("metadata") or {}).get("sha")
        cursor = str((data.get("result_info") or {}).get("cursor") or "")
        if not cursor:
            return found


def _bulk(method: str, path: str, rows: list[Any]) -> None:
    for start in range(0, len(rows), 1000):
        result = _call(method, path, json=rows[start : start + 1000]).get("result") or {}
        if result.get("unsuccessful_keys"):
            raise CloudflareError("not all routes were changed")


def sync(db: Session) -> dict[str, int]:
    """Bring Cloudflare in line with the database. Safe to repeat; raises :class:`CloudflareError`."""
    account = _account()
    if account is None or not available():
        return {}
    waiting = db.query(InboundAddress).filter(InboundAddress.copy_state == PENDING).all()
    if waiting:
        known = _destinations()
        for address in waiting:
            refresh(db, address, known)
    wanted = dict(route_of(address) for address in db.query(InboundAddress).all())
    stored = _stored_routes(account[1])
    prints = {key: hashlib.sha256(value.encode()).hexdigest()[:16] for key, value in wanted.items()}
    changed = [
        {"key": key, "value": value, "metadata": {"sha": prints[key]}}
        for key, value in wanted.items()
        if stored.get(key) != prints[key]
    ]
    gone = [key for key in stored if key not in wanted]
    base = f"/storage/kv/namespaces/{account[1]}/bulk"
    _bulk("PUT", base, changed)
    _bulk("POST", f"{base}/delete", gone)
    # After the routes, so the Worker no longer copies to a destination that disappears.
    used = db.query(InboundAddress.copy_to).filter(InboundAddress.copy_to.isnot(None))
    unused = db.query(InboundCopyTarget).filter(InboundCopyTarget.email.notin_(used)).all()
    for target in unused:
        _remove_target(db, target)
        db.commit()
    return {"written": len(changed), "removed": len(gone), "destinations_removed": len(unused)}


def request_sync() -> None:
    """Bring Cloudflare up to date soon; when the broker is down, the regular run does it."""
    if not available():
        return
    from app.tasks.inbound_mail import sync_mail_copies

    try:
        sync_mail_copies.delay()
    except Exception as exc:  # noqa: BLE001 - the regular run repairs it
        logger.warning("Mail copies not synchronised at once: %s", type(exc).__name__)
