"""Send a document by e-mail because a person asked for it, from its page.

The mail goes through an account of the person where there is one: a connected Gmail mailbox or a mail destination
with its own server. Otherwise the mail server of this installation sends it, and answers go to the person.
A mail is sent once. When the server does not confirm it, it counts as unclear and is not sent again by itself.
"""

from __future__ import annotations

import base64
import json
import logging
import re
import smtplib
import ssl
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from email.headerregistry import Address
from email.message import EmailMessage
from email.policy import SMTP
from email.utils import formatdate, make_msgid
from typing import Any

from sqlalchemy import func
from sqlalchemy.orm import Session

from app.config import settings
from app.models import (
    IntegrationDirection,
    IntegrationType,
    SentMail,
    UserImapAccount,
    UserIntegration,
    UserProfile,
)
from app.utils.branding import instance_brand
from app.utils.encryption import decrypt_value
from app.utils.mail_oauth import AUTH_GOOGLE, AUTH_PASSWORD, GOOGLE_IMAP_HOST, XOAuth2Credential, account_secret
from app.utils.network import find_blocked_integration_host

logger = logging.getLogger(__name__)

SENDING, SENT, UNCLEAR, FAILED = "sending", "sent", "unclear", "failed"

MAX_RECIPIENTS = 10
#: Receivers per person and day through the mail server of the installation, so that nobody sends bulk mail with it.
SERVER_LIMIT = 50
#: Larger files do not get through most mail servers, because an attachment grows by a third on the way.
MAX_ATTACHMENT = 18 * 1024 * 1024
_GMAIL = ("smtp.gmail.com", 587)
_TIMEOUT = 60
_ADDRESS = re.compile(
    r"[A-Za-z0-9!#$%&'*+/=?^_`{|}~-]+(?:\.[A-Za-z0-9!#$%&'*+/=?^_`{|}~-]+)*@(?:[A-Za-z0-9-]{1,63}\.)+[A-Za-z0-9-]{2,63}"
)


class MailRefused(Exception):
    """The mail did not go out. ``key`` names the reason (``send.error_<key>``)."""

    def __init__(self, key: str, **params: Any) -> None:
        super().__init__(key)
        self.key = key
        self.params = params


class MailUnclear(Exception):
    """The connection broke after the mail was handed over, so it may have gone out."""


@dataclass(frozen=True)
class Sender:
    """One way to send. ``secret`` is only read when a mail goes out."""

    key: str
    address: str
    host: str
    port: int
    tls: bool
    username: str
    secret: Callable[[], str | XOAuth2Credential | None]
    server: bool = False


def is_address(value: Any) -> bool:
    """Tell whether *value* is one plain address, without a name and without anything a mail header could trip over."""
    return bool(_ADDRESS.fullmatch(str(value or "")))


def _own_mailboxes(db: Session, owner_id: str) -> list[Sender]:
    rows = (
        db.query(UserImapAccount)
        .filter(UserImapAccount.owner_id == owner_id)
        .filter(
            (UserImapAccount.auth_type == AUTH_GOOGLE)
            | ((UserImapAccount.auth_type == AUTH_PASSWORD) & (func.lower(UserImapAccount.host) == GOOGLE_IMAP_HOST))
        )
        .order_by(UserImapAccount.id)
    )
    return [
        Sender(f"mailbox-{row.id}", str(row.username), *_GMAIL, True, str(row.username), _mailbox_secret(db, row))
        for row in rows
        if is_address(row.username)
    ]


def _mailbox_secret(db: Session, row: UserImapAccount) -> Callable[[], str | XOAuth2Credential | None]:
    return lambda: account_secret(row, db)


def _own_servers(db: Session, owner_id: str) -> list[Sender]:
    rows = (
        db.query(UserIntegration)
        .filter(
            UserIntegration.owner_id == owner_id,
            UserIntegration.direction == IntegrationDirection.DESTINATION,
            UserIntegration.integration_type == IntegrationType.EMAIL,
            UserIntegration.is_active.is_(True),
            UserIntegration.credentials_owner_id.is_(None) | (UserIntegration.credentials_owner_id == owner_id),
        )
        .order_by(UserIntegration.id)
    )
    found = []
    for row in rows:
        try:
            cfg = json.loads(str(row.config or "{}"))
            creds = json.loads(decrypt_value(str(row.credentials)) or "{}") if row.credentials else {}
            port = int(cfg.get("port") or 587)
        except (TypeError, ValueError):
            continue
        username = str(creds.get("username") or cfg.get("username") or "").strip()
        address = str(cfg.get("sender") or username).strip()
        if cfg.get("host") and is_address(address):
            password = str(creds.get("password") or "")
            use_tls = bool(cfg.get("use_tls", True))
            found.append(
                Sender(f"server-{row.id}", address, str(cfg["host"]), port, use_tls, username, _fixed(password))
            )
    return found


def _fixed(password: str) -> Callable[[], str]:
    return lambda: password


def senders(db: Session, owner_id: str) -> list[Sender]:
    """Return the ways this person can send, own accounts first. Each address appears once."""
    found = {}
    for one in [*_own_mailboxes(db, owner_id), *_own_servers(db, owner_id)]:
        found.setdefault(one.address.lower(), one)
    ways = list(found.values())
    address = str(settings.email_sender or settings.email_username or "").strip()
    if settings.email_host and is_address(address):
        ways.append(
            Sender(
                "installation",
                address,
                str(settings.email_host),
                int(settings.email_port or 587),
                bool(settings.email_use_tls),
                str(settings.email_username or ""),
                _fixed(str(settings.email_password or "")),
                server=True,
            )
        )
    return ways


def person_of(db: Session, owner_id: str, user: dict[str, Any] | None) -> tuple[str, str]:
    """Return the name and the address of the person who sends; either may be empty."""
    profile = db.query(UserProfile).filter(UserProfile.user_id == owner_id).first()
    user = user or {}
    name = str((profile.display_name if profile else "") or user.get("name") or "").strip()
    choices = (profile.contact_email if profile else None, user.get("email"), owner_id)
    return name if name.isprintable() else "", next((str(one) for one in choices if is_address(one)), "")


def earlier_recipients(db: Session, owner_id: str, limit: int = 30) -> list[str]:
    """Return the addresses this person wrote to before, latest first."""
    rows = (
        db.query(SentMail.recipients)
        .filter(SentMail.owner_id == owner_id, SentMail.status.in_((SENT, UNCLEAR)))
        .order_by(SentMail.id.desc())
        .limit(100)
    )
    return list(dict.fromkeys(address for (names,) in rows for address in json.loads(names)))[:limit]


def check_limit(db: Session, owner_id: str, adding: int) -> None:
    """Refuse a mail through the installation's server above the daily limit."""
    rows = db.query(SentMail.recipients).filter(
        SentMail.owner_id == owner_id,
        SentMail.via_server.is_(True),
        SentMail.status != FAILED,
        SentMail.created_at > datetime.now(timezone.utc) - timedelta(days=1),
    )
    if sum(len(json.loads(names)) for (names,) in rows) + adding > SERVER_LIMIT:
        raise MailRefused("limit", count=SERVER_LIMIT)


def build(
    sender: Sender,
    person: tuple[str, str],
    recipients: list[str],
    subject: str,
    text: str,
    attachment: tuple[str, bytes, str] | None,
) -> EmailMessage:
    """Return the mail. *attachment* is its name, content and type."""
    name, address = person
    mail = EmailMessage(policy=SMTP)
    if sender.server:
        name = f"{name or address} ({instance_brand().name})" if name or address else instance_brand().name
        if address:
            mail["Reply-To"] = address
    mail["From"] = Address(display_name=name, addr_spec=sender.address)
    mail["To"] = [Address(addr_spec=one) for one in recipients]
    mail["Subject"] = subject
    mail["Date"] = formatdate(localtime=False)
    mail["Message-ID"] = make_msgid(domain=sender.address.rpartition("@")[2])
    mail.set_content(text)
    if attachment:
        filename, content, kind = attachment
        main, _, sub = kind.partition("/")
        mail.add_attachment(content, maintype=main, subtype=sub, filename=filename)
    return mail


def _sign_in(server: smtplib.SMTP, sender: Sender, secret: str | XOAuth2Credential | None) -> None:
    if isinstance(secret, XOAuth2Credential):
        proof = base64.b64encode(f"user={sender.username}\x01auth=Bearer {secret.access_token}\x01\x01".encode())
        code, answer = server.docmd("AUTH", "XOAUTH2 " + proof.decode())
        if code != 235:
            raise smtplib.SMTPAuthenticationError(code, answer)
    elif sender.username and secret:
        server.login(sender.username, secret)


def deliver(sender: Sender, mail: EmailMessage) -> list[str]:
    """Hand the mail to the server and return the addresses it refused.

    Raises:
        MailRefused: The mail did not go out.
        MailUnclear: Nobody can say whether it went out.
    """
    if not sender.server and find_blocked_integration_host(IntegrationType.EMAIL, {"host": sender.host}):
        raise MailRefused("unreachable")
    try:
        secret = sender.secret()
    except Exception as exc:  # noqa: BLE001 - expired sign-in, provider not reachable
        logger.warning("Mail sign-in for %s not available: %s", sender.key, type(exc).__name__)
        raise MailRefused("sign_in") from exc
    handed_over = False
    answer: list[str] | None = None
    size = len(mail.as_bytes())
    try:
        with smtplib.SMTP(sender.host, sender.port, timeout=_TIMEOUT) as server:
            server.ehlo()
            if sender.tls:
                server.starttls(context=ssl.create_default_context())
                server.ehlo()
            _sign_in(server, sender, secret)
            allowed = str(server.esmtp_features.get("size") or "")
            if allowed.isdigit() and 0 < int(allowed) < size:
                raise MailRefused("too_large")
            handed_over = True
            answer = sorted(server.send_message(mail))
        return answer
    except smtplib.SMTPAuthenticationError as exc:
        raise MailRefused("sign_in") from exc
    except smtplib.SMTPRecipientsRefused as exc:
        raise MailRefused("recipients") from exc
    except smtplib.SMTPResponseException as exc:
        logger.warning("Mail server of %s refused a mail: %s", sender.key, exc.smtp_code)
        raise MailRefused("too_large" if exc.smtp_code == 552 else "refused") from exc
    except (smtplib.SMTPException, OSError) as exc:
        if answer is not None:  # it only broke while hanging up
            return answer
        logger.warning("Mail through %s failed: %s", sender.key, type(exc).__name__)
        if handed_over:
            raise MailUnclear from exc
        raise MailRefused("unreachable") from exc
