"""Judge new security events and warn about the unusual ones.

Runs every few seconds over the events that :mod:`app.services.security_events` has written. A warning says what
happened, when, how, where and why it was sent. Sign-ins from a known device stay quiet, unless the network belongs to
a country that is new for the account. Who hears it:

* the person whose account it is, in DocuElevate and on the phone, or by mail without the app;
* the operator as well (``NOTIFICATION_URLS`` and the administrators), when it concerns the whole instance.

Quiet hours do not hold back a warning. The same warning is sent at most ``MAX_PER_HOUR`` times an hour.
"""

from __future__ import annotations

import datetime as dt
import html
import json
import logging
from collections.abc import Callable, Iterable
from typing import Any

from sqlalchemy import func
from sqlalchemy.orm import Query, Session

from app.config import settings
from app.models import LocalUser, LoginDevice, MobileDevice, SecurityEvent
from app.services.security_events import (
    ACCOUNT_CREATED,
    ADMIN_GRANTED,
    BACKUP_DOWNLOAD,
    BACKUP_LIST,
    BACKUP_RESTORE,
    DATABASE_COPY,
    LOGIN,
    LOGIN_FAILED,
    SETTING_CHANGED,
)
from app.utils.fact_reminders import instance_now
from app.utils.i18n import format_datetime, translate
from app.utils.ip_origin import look_up
from app.utils.notification_plan import is_reachable, language_of, mail_address

logger = logging.getLogger(__name__)

EVENT_TYPE = "security.alert"
PAGE = "/account/activity"
MAX_PER_HOUR = 4
BATCH = 200
KEEP_DAYS = 180
KEEP_DEVICE_DAYS = 400

MANY_LOGINS, MANY_LOGINS_MINUTES = 5, 10
FAILED_MINUTES = 15
FAILED_ANYWHERE = 20
"""Failed sign-ins on the whole instance within ``FAILED_MINUTES`` that are worth a warning."""

_ACCOUNTS = (ACCOUNT_CREATED, ADMIN_GRANTED)
_BACKUPS = (BACKUP_LIST, BACKUP_DOWNLOAD, BACKUP_RESTORE, DATABASE_COPY)
_FAMILIES = {kind: kinds for kinds in (_ACCOUNTS, _BACKUPS) for kind in kinds}
_TITLES = {
    LOGIN: "login",
    LOGIN_FAILED: "failed",
    SETTING_CHANGED: "setting",
    **dict.fromkeys(_ACCOUNTS, "account"),
    **dict.fromkeys(_BACKUPS, "backup"),
}


def _family(kind: str) -> tuple[str, ...]:
    return _FAMILIES.get(kind, (kind,))


def details_of(row: SecurityEvent) -> dict[str, Any]:
    """Return what an event says about the change."""
    return dict(json.loads(str(row.details))) if row.details else {}


def reasons_of(row: SecurityEvent) -> list[str]:
    """Return why somebody was warned."""
    return list(json.loads(str(row.reasons))) if row.reasons else []


def _minutes(now: dt.datetime, minutes: int) -> dt.datetime:
    return now - dt.timedelta(minutes=minutes)


# ---------------------------------------------------------------------------
# Is it unusual?
# ---------------------------------------------------------------------------


def _reasons_for_login(db: Session, row: SecurityEvent, now: dt.datetime) -> list[str]:
    details = details_of(row)
    earlier = db.query(SecurityEvent).filter(
        SecurityEvent.kind == LOGIN, SecurityEvent.owner_id == row.owner_id, SecurityEvent.id < row.id
    )
    reasons = []
    if details.get("builtin"):
        reasons.append("builtin")
    elif details.get("first"):
        if row.is_admin:
            reasons.append("first_admin")
    elif not row.known_device:
        reasons.append("new_device")
    if row.country:
        countries = {code for (code,) in earlier.with_entities(SecurityEvent.country).distinct() if code}
        if countries and row.country not in countries:
            reasons.append("new_country")
    recent = earlier.filter(SecurityEvent.created_at >= _minutes(now, MANY_LOGINS_MINUTES)).count() + 1
    if recent >= MANY_LOGINS and not _said_lately(earlier, "many_logins", now):
        reasons.append("many_logins")
    if reasons and row.network:  # worth knowing, but alone no reason: phones change their network all day
        networks = {name for (name,) in earlier.with_entities(SecurityEvent.network).distinct() if name}
        if networks and row.network not in networks:
            reasons.append("new_network")
    return reasons


def _said_lately(events: Query[SecurityEvent], reason: str, now: dt.datetime) -> bool:
    lately = events.filter(SecurityEvent.alerted_at >= _minutes(now, 60))
    return lately.filter(SecurityEvent.reasons.contains(f'"{reason}"')).first() is not None


def _reasons_for_failure(db: Session, row: SecurityEvent, now: dt.datetime) -> tuple[list[str], dict[str, Any]]:
    """Return the reasons and the numbers for the message."""
    failed = db.query(SecurityEvent).filter(SecurityEvent.kind == LOGIN_FAILED)
    window = failed.filter(SecurityEvent.created_at >= _minutes(now, FAILED_MINUTES))
    for reason, limit, scope in (
        ("failed_account", settings.security_alert_failed_logins, SecurityEvent.owner_id == row.owner_id),
        ("failed_anywhere", FAILED_ANYWHERE, None),
    ):
        if reason == "failed_account" and row.owner_id is None:
            continue
        counted = window if scope is None else window.filter(scope)
        count = counted.count()
        if count >= limit and not _said_lately(failed if scope is None else failed.filter(scope), reason, now):
            places = counted.with_entities(func.count(func.distinct(SecurityEvent.ip_address))).scalar() or 1
            return [reason], {"count": count, "addresses": places}
    return [], {}


def _reasons_for_change(db: Session, row: SecurityEvent, now: dt.datetime) -> list[str]:
    if row.kind == SETTING_CHANGED:
        return ["setting"]
    if row.kind == ADMIN_GRANTED:
        return ["new_admin"]
    if row.kind == ACCOUNT_CREATED:
        # Somebody who signs up on their own is announced by NOTIFY_ON_USER_SIGNUP.
        return ["new_admin"] if details_of(row).get("admin") else ["new_account"] if row.owner_id else []
    if row.kind == BACKUP_LIST:
        seen = db.query(SecurityEvent).filter(
            SecurityEvent.kind == BACKUP_LIST,
            SecurityEvent.owner_id == row.owner_id,
            SecurityEvent.ip_address == row.ip_address,
            SecurityEvent.id < row.id,
            SecurityEvent.created_at >= _minutes(now, 24 * 60),
        )
        return [] if row.known_device or seen.first() is not None else ["backup_unknown_device"]
    return ["backup"] if row.kind in _BACKUPS else []


# ---------------------------------------------------------------------------
# What the message says
# ---------------------------------------------------------------------------


def _method(row: SecurityEvent, say: Callable[..., str]) -> str | None:
    """Return the way of signing in, in words."""
    method = str(row.method or "")
    if not method:
        return None
    if method.startswith("social:"):
        from app.auth import SOCIAL_PROVIDERS

        provider = method.removeprefix("social:")
        return str(SOCIAL_PROVIDERS.get(provider, {}).get("name") or provider.capitalize())
    if method.startswith("local+"):
        return say("method_second")
    return say(f"method_{method}") if method in {"local", "oauth", "passkey", "qr"} else method


def place_of(row: SecurityEvent, locale: str | None) -> str:
    """Return the network, the country and the address of an event in one line."""
    if not row.ip_address:
        return translate("security_alert.place_server", locale)
    if look_up(str(row.ip_address)).private:
        return translate("security_alert.place_private", locale, ip=row.ip_address)
    known = ", ".join(str(part) for part in (row.network, row.country) if part)
    return f"{known} ({row.ip_address})" if known else str(row.ip_address)


def what_of(row: SecurityEvent, locale: str | None) -> str:
    """Return in one sentence what happened."""
    details = details_of(row)
    actor = row.actor or translate("security_alert.nobody", locale)

    def say(key: str, **values: Any) -> str:
        return translate(f"security_alert.what_{key}", locale, actor=actor, **values)

    if row.kind == LOGIN:
        return say("login_admin" if row.is_admin else "login")
    if row.kind == LOGIN_FAILED:
        count, addresses = details.get("count"), details.get("addresses", 1)
        if not count:
            return say("failed_one")
        return say("failed_account" if "failed_account" in reasons_of(row) else "failed", n=count, places=addresses)
    if row.kind == SETTING_CHANGED:
        name = str(details.get("setting", "")).upper()
        return (
            say("setting_host", name=name, host=details["host"]) if details.get("host") else say("setting", name=name)
        )
    if row.kind in _ACCOUNTS:
        key = "admin" if row.kind == ADMIN_GRANTED or details.get("admin") else "account"
        return say(key, name=details.get("account", "?"))
    return say(str(row.kind), name=details.get("name") or "?")


def how_of(row: SecurityEvent, locale: str | None) -> str:
    """Return the way of signing in and the device."""

    def say(key: str, **values: Any) -> str:
        return translate(f"security_alert.{key}", locale, **values)

    return ", ".join(part for part in (_method(row, say), str(row.device_info or "")) if part)


def why_of(rows: Iterable[SecurityEvent], locale: str | None) -> str:
    """Return the reasons of all *rows* in words, each once."""
    reasons = dict.fromkeys(reason for row in rows for reason in reasons_of(row))
    values = {"n": MANY_LOGINS, "minutes": MANY_LOGINS_MINUTES, "failed_minutes": FAILED_MINUTES}
    return "; ".join(translate(f"security_alert.why_{reason}", locale, **values) for reason in reasons)


def when_of(row: SecurityEvent, locale: str | None) -> str:
    """Return the time of the event in the time zone of the instance."""
    created: dt.datetime = row.created_at  # type: ignore[assignment]
    if created.tzinfo is None:
        created = created.replace(tzinfo=dt.timezone.utc)
    return format_datetime(instance_now(created), locale or "en")


def _page_url() -> str:
    base = str(settings.public_base_url or f"https://{settings.external_hostname}").rstrip("/")
    return base + PAGE


def compose(rows: list[SecurityEvent], locale: str, *, last_one: bool = False) -> tuple[str, str]:
    """Return title and text of one message about *rows*, which belong together."""

    def say(key: str, **values: Any) -> str:
        return translate(f"security_alert.{key}", locale, **values)

    newest = rows[-1]
    whats = list(dict.fromkeys(what_of(row, locale) for row in rows))
    lines = [say("line_what", text=" ".join(whats[:4]))]
    if len(whats) > 4:
        lines.append(say("more_changes", n=len(whats) - 4))
    elif len(rows) > 1 and len(whats) == 1:
        lines.append(say("times", n=len(rows)))
    lines.append(say("line_when", text=when_of(newest, locale)))
    if how := how_of(newest, locale):
        lines.append(say("line_how", text=how))
    places = list(dict.fromkeys(place_of(row, locale) for row in reversed(rows)))
    lines.append(say("line_where", text="; ".join(places[:3])))
    lines.append(say("line_why", text=why_of(rows, locale)))
    if last_one:
        lines.append(say("pause"))
    return say(f"title_{_TITLES[str(newest.kind)]}"), "\n".join(lines)


# ---------------------------------------------------------------------------
# Who hears it
# ---------------------------------------------------------------------------


def _operators(db: Session) -> set[str]:
    """Return the administrators with an account of their own, also those of an external sign-in."""
    local = db.query(LocalUser.email).filter(LocalUser.is_admin.is_(True), LocalUser.is_active.is_(True))
    # The rights of an external sign-in are only known from the last time the person signed in.
    latest = db.query(func.max(SecurityEvent.id)).filter(SecurityEvent.kind == LOGIN, SecurityEvent.method == "oauth")
    seen = db.query(SecurityEvent.owner_id).filter(
        SecurityEvent.id.in_(latest.group_by(SecurityEvent.owner_id)), SecurityEvent.is_admin.is_(True)
    )
    return {str(owner) for (owner,) in [*local, *seen] if owner}


def _tell_person(db: Session, owner_id: str, write: Callable[[str], tuple[str, str]]) -> None:
    """Leave the message in DocuElevate and send it to the phone, or by mail to somebody without the app."""
    from app.utils.push_notification import send_push_to_owner
    from app.utils.user_notification import create_in_app_notification

    if not is_reachable(db, owner_id):
        return
    locale = language_of(db, owner_id)
    title, body = write(locale)
    create_in_app_notification(owner_id, EVENT_TYPE, title, body)
    has_app = db.query(MobileDevice.id).filter(MobileDevice.owner_id == owner_id, MobileDevice.is_active.is_(True))
    if has_app.first() is not None:
        send_push_to_owner(owner_id, title, body, data={"event_type": EVENT_TYPE}, urgent=True)
        return
    address = mail_address(db, owner_id)
    if address and settings.email_host:
        _send_mail(address, title, body, locale)


def _send_mail(address: str, title: str, body: str, locale: str) -> None:
    from app.utils.local_auth import _mail_button, _mail_html, _paragraph, _smtp_send

    wrong, label, url = (
        translate("security_alert.mail_wrong", locale),
        translate("security_alert.mail_open", locale),
        _page_url(),
    )
    content = "".join(_paragraph(html.escape(line)) for line in [*body.split("\n"), wrong])
    button = _mail_button(html.escape(url, quote=True), html.escape(label))
    page = _mail_html(art="invite", lang=locale, heading=html.escape(title), content=content + button)
    _smtp_send(title, page, f"{body}\n\n{wrong}\n{url}", address, art="invite")


def _guarded(what: str, send: Callable[[], object]) -> None:
    """One way of telling that fails must not stop the others."""
    try:
        send()
    except Exception:
        logger.exception("Could not send a security warning (%s)", what)


def _send(db: Session, rows: list[SecurityEvent], *, last_one: bool) -> None:
    newest = rows[-1]
    personal = newest.kind in (LOGIN, LOGIN_FAILED) and newest.owner_id and "failed_anywhere" not in reasons_of(newest)
    for_operator = not personal or bool(newest.is_admin)

    def write(locale: str) -> tuple[str, str]:
        return compose(rows, locale, last_one=last_one)

    people = {str(newest.owner_id)} if personal else set()
    if for_operator:
        from app.utils.notification import send_notification

        operators = _operators(db)
        title, body = write(language_of(db, min(operators)) if operators else settings.default_document_language)
        _guarded(
            "operator",
            lambda: send_notification(title, f"{body}\n{_page_url()}", "warning", tags=["security", "login"]),
        )
        people |= operators
    for owner_id in sorted(people):
        _guarded("person", lambda owner_id=owner_id: _tell_person(db, owner_id, write))  # type: ignore[misc]


# ---------------------------------------------------------------------------
# The round
# ---------------------------------------------------------------------------


def _messages_lately(db: Session, row: SecurityEvent, now: dt.datetime) -> int:
    same_owner = SecurityEvent.owner_id == row.owner_id if row.owner_id else SecurityEvent.owner_id.is_(None)
    return int(
        db.query(func.count(func.distinct(SecurityEvent.alerted_at)))
        .filter(SecurityEvent.kind.in_(_family(str(row.kind))), same_owner)
        .filter(SecurityEvent.alerted_at >= _minutes(now, 60))
        .scalar()
        or 0
    )


def _together(rows: Iterable[SecurityEvent]) -> list[list[SecurityEvent]]:
    """Put the events of one account and one kind into one message."""
    groups: dict[tuple[Any, ...], list[SecurityEvent]] = {}
    for row in rows:
        groups.setdefault((_family(str(row.kind)), row.owner_id), []).append(row)
    return list(groups.values())


def run(db: Session, now: dt.datetime | None = None) -> dict[str, int]:
    """Look at all new events once and send the warnings. Commits."""
    now = now or dt.datetime.now(dt.timezone.utc)
    rows = (
        db.query(SecurityEvent)
        .filter(SecurityEvent.handled_at.is_(None))
        .order_by(SecurityEvent.id)
        .limit(BATCH)
        .with_for_update(skip_locked=True)
        .all()
    )
    result = {"events": len(rows), "messages": 0}
    if not rows:
        return result
    unusual = []
    for row in rows:
        origin = look_up(str(row.ip_address or ""))
        row.network, row.country = origin.network, origin.country  # type: ignore[assignment]
        row.handled_at = now  # type: ignore[assignment]
        reasons: list[str] = []
        if settings.security_alerts_enabled:
            if row.kind == LOGIN:
                reasons = _reasons_for_login(db, row, now)
            elif row.kind == LOGIN_FAILED:
                reasons, numbers = _reasons_for_failure(db, row, now)
                if numbers:
                    row.details = json.dumps(numbers)  # type: ignore[assignment]
            else:
                reasons = _reasons_for_change(db, row, now)
        if reasons:
            row.reasons = json.dumps(reasons)  # type: ignore[assignment]
            row.alerted_at = now if row.kind == LOGIN_FAILED else None  # type: ignore[assignment]
            unusual.append(row)
        db.flush()

    messages = []
    for group in _together(unusual):
        lately = _messages_lately(db, group[-1], now)
        if group[-1].kind == LOGIN_FAILED:
            messages.append((group, False))  # has its own limit, once an hour per account
        elif lately < MAX_PER_HOUR:
            messages.append((group, lately == MAX_PER_HOUR - 1))
            for row in group:
                row.alerted_at = now  # type: ignore[assignment]
            db.flush()
    # Before sending: the in-app message is written by another connection, which SQLite would make wait for this one.
    db.commit()
    for group, last_one in messages:
        _guarded("round", lambda group=group, last_one=last_one: _send(db, group, last_one=last_one))  # type: ignore[misc]
    result["messages"] = len(messages)
    return result


def clean_up(db: Session, now: dt.datetime | None = None) -> int:
    """Delete events after half a year and devices that were not used for 400 days. Commits."""
    now = now or dt.datetime.now(dt.timezone.utc)
    old_events = db.query(SecurityEvent).filter(SecurityEvent.created_at < now - dt.timedelta(days=KEEP_DAYS))
    old_devices = db.query(LoginDevice).filter(LoginDevice.last_seen_at < now - dt.timedelta(days=KEEP_DEVICE_DAYS))
    deleted = old_events.delete(synchronize_session=False) + old_devices.delete(synchronize_session=False)
    db.commit()
    return int(deleted)
