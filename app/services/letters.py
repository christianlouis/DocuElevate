"""Send a document as a printed letter or by e-mail through a letter service.

Money and paper cannot be taken back, so a letter goes out in two steps. ``prepare`` builds the print file, asks for the
price and stores both. ``send`` takes exactly that letter, once: it is marked as being sent before the upload starts, and
an upload whose answer got lost is never repeated. ``refresh`` finds out later whether it arrived.
"""

import hashlib
import json
import logging
import os
import re
import secrets
from dataclasses import asdict
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import and_, func, or_
from sqlalchemy.orm import Session

from app.models import FileRecord, LetterAccount, LetterDraft, LetterProof, SentLetter
from app.services import matters
from app.services.letter_pdf import MAX_SHEETS, Address, LetterError, build_letter, first_page_image, sheets
from app.services.letterxpress import (
    CANCEL_MINUTES,
    MAIL_ONLY,
    PRINT,
    PROVIDER,
    AnswerLost,
    Job,
    LetterXpress,
    Options,
)
from app.utils.encryption import decrypt_value, encrypt_value, is_encrypted, is_encryption_available
from app.utils.fact_reminders import language_of_owner
from app.utils.filename_utils import sanitize_filename
from app.utils.i18n import translate
from app.utils.protection import LEVEL_E

logger = logging.getLogger(__name__)

#: A prepared letter must be confirmed within this time; after that price and preview are too old.
PREPARED_FOR = timedelta(hours=1)
#: An upload takes at most about two minutes. Later the worker must have died, and nobody knows whether it arrived.
SENDING_FOR = timedelta(minutes=10)
#: How long after a lost answer the letter may still turn up at the service.
UNCLEAR_FOR = timedelta(hours=1)
#: The state of a letter is asked for during this time.
FOLLOWED_FOR = timedelta(days=30)
#: An e-mail can come back after it was sent. Its state is asked for a little longer.
MAIL_FOLLOWED_FOR = timedelta(days=3)
#: The clock of the service may differ this much from ours.
CLOCK_SLACK = timedelta(minutes=2)
OPEN = ("unclear", "accepted", "held")
#: Shows one registered letter. The number goes there only when the person follows the link.
TRACKING_URL = "https://www.deutschepost.de/de/s/sendungsverfolgung/verfolgen.html?piececode={code}"
DELIVERED = "delivered"
RETURNED = "returned"
#: What is known about a letter, in the words of ``letters.stage_<name>``. "sent" never claims that it arrived.
FAILED, UNCLEAR, HANDED_OVER, SENT = "failed", "unclear", "handed_over", "sent"


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _utc(value: Any) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def account_of(db: Session, owner_id: str) -> LetterAccount | None:
    """Return the access of *owner_id*, if it was set up."""
    return db.query(LetterAccount).filter_by(owner_id=owner_id).one_or_none()


def _client(account: LetterAccount, *, live: bool) -> LetterXpress:
    raw = decrypt_value(str(account.credentials_encrypted))
    try:
        credentials = json.loads(raw or "")
    except ValueError as exc:
        raise LetterError("sign_in") from exc
    return LetterXpress(credentials, live=live)


def save_account(
    db: Session, owner_id: str, sender: Address, username: str, apikey: str | None, live: bool
) -> int | None:
    """Store the access after a successful sign-in at the service, and return the credit in cents.

    An empty *apikey* keeps the stored one, as long as the user name stays the same.
    """
    if not is_encryption_available():
        raise LetterError("encryption")
    account = account_of(db, owner_id)
    if not apikey:
        stored = json.loads(decrypt_value(str(account.credentials_encrypted)) or "{}") if account else {}
        if stored.get("username") != username or not stored.get("apikey"):
            raise LetterError("key_missing")
        apikey = str(stored["apikey"])
    credentials = {"username": username, "apikey": apikey}
    balance = LetterXpress(credentials, live=live).balance_cents()
    encrypted = encrypt_value(json.dumps(credentials))
    if not encrypted or not is_encrypted(encrypted):
        raise LetterError("encryption")
    if account is None:
        account = LetterAccount(owner_id=owner_id, provider=PROVIDER)
        db.add(account)
    values = {
        "credentials_encrypted": encrypted,
        "sender_name": sender.name,
        "sender_street": sender.street,
        "sender_zip": sender.zip,
        "sender_city": sender.city,
        "live": live,
    }
    for name, value in values.items():
        setattr(account, name, value)
    db.commit()
    return balance


def account_view(account: LetterAccount | None) -> dict[str, Any]:
    """Return what the page may show. The key itself is never returned."""
    if account is None:
        return {"connected": False}
    stored = json.loads(decrypt_value(str(account.credentials_encrypted)) or "{}")
    return {
        "connected": True,
        "provider": account.provider,
        "username": stored.get("username", ""),
        "live": bool(account.live),
        "sender": {
            "name": account.sender_name,
            "street": account.sender_street,
            "zip": account.sender_zip,
            "city": account.sender_city,
        },
    }


def balance_of(account: LetterAccount) -> int | None:
    """Return the credit at the service in cents."""
    return _client(account, live=bool(account.live)).balance_cents()


def printable(db: Session, record: FileRecord) -> str:
    """Return the PDF to print, or raise when there is none."""
    if record.protection_level == LEVEL_E:
        raise LetterError("level_e")
    original_is_pdf = str(record.mime_type or "") == "application/pdf"
    paths = [record.processed_file_path, record.original_file_path if original_is_pdf else None]
    if db.query(LetterDraft.id).filter(LetterDraft.filed_file_id == record.id).first() is not None:
        # Written here: the original is the letter as it was set. The processed copy may still appear between preview
        # and sending, and then the letter would no longer be the one the person saw.
        paths.reverse()
    for path in paths:
        if path and str(path).lower().endswith(".pdf") and os.path.isfile(str(path)):
            return str(path)
    raise LetterError("no_pdf")


def _build(db: Session, record: FileRecord, account: LetterAccount, choice: dict[str, Any]) -> tuple[bytes, int]:
    sender = Address(
        name=str(account.sender_name),
        street=str(account.sender_street),
        zip=str(account.sender_zip),
        city=str(account.sender_city),
    )
    recipient = Address(**choice["recipient"])
    return build_letter(printable(db, record), sender, recipient, cover=choice["cover"], duplex=choice["duplex"])


def _options(choice: dict[str, Any]) -> Options:
    return Options(
        color=choice["color"],
        duplex=choice["duplex"],
        abroad=bool(choice["recipient"]["country"]),
        registered=choice["registered"],
        delivery=choice.get("delivery", PRINT),
    )


def prepare(
    db: Session,
    owner_id: str,
    record: FileRecord,
    recipient: Address | None,
    *,
    cover: bool,
    color: bool,
    duplex: bool,
    registered: str,
    delivery: str = PRINT,
    email: str = "",
    attachment: str = "",
) -> dict[str, Any]:
    """Build the letter, ask for its price and store both. Nothing leaves DocuElevate except the number of pages.

    *delivery* other than ``print`` also needs *email*. ``maildirect`` is never printed, so it has no *recipient* and
    none of the options for paper.
    """
    account = account_of(db, owner_id)
    if account is None:
        raise LetterError("not_connected")
    if delivery == MAIL_ONLY or recipient is None:
        recipient, cover, color, duplex, registered = Address("", "", "", ""), False, False, False, ""
    if registered and recipient.country:
        raise LetterError("registered_abroad")
    choice = {
        "recipient": asdict(recipient),
        "cover": cover,
        "color": color,
        "duplex": duplex,
        "registered": registered,
    }
    title = str(record.document_title or record.original_filename or "")
    if delivery != PRINT:
        name = sanitize_filename(re.sub(r"\.pdf$", "", (attachment or title).strip(), flags=re.IGNORECASE)[:100])
        choice |= {"delivery": delivery, "email": email, "attachment": f"{name}.pdf"}
    pdf, pages = _build(db, record, account, choice)
    image = first_page_image(pdf, window=delivery != MAIL_ONLY)
    quoted = _client(account, live=bool(account.live)).price_cents(pages, _options(choice))
    letter = SentLetter(
        owner_id=owner_id,
        file_id=record.id,
        title=title[:300],
        provider=PROVIDER,
        reference=f"DE-{secrets.token_hex(12)}",
        delivery=delivery,
        status="prepared",
        is_test=not account.live,
        options=json.dumps(choice, ensure_ascii=False),
        pages=pages,
        sha256=hashlib.sha256(pdf).hexdigest(),
        quoted_cents=quoted,
        created_at=_now(),
    )
    db.add(letter)
    db.commit()
    return {**letter_view(letter), "sheets": sheets(pages, duplex), "image": image}


def ordinary_price(db: Session, owner_id: str, pages: int, *, abroad: bool) -> dict[str, int]:
    """Return the price in cents of an ordinary letter with so many pages, black and white and printed on one side.

    Raises:
        LetterError: The person has no access to the service, or it does not answer.
    """
    return quote(db, owner_id, pages, Options(abroad=abroad))


def quote(db: Session, owner_id: str, pages: int, options: Options) -> dict[str, int]:
    """Return the price in cents of a letter with so many pages. Only their number goes to the service.

    Raises:
        LetterError: The person has no access to the service, or it does not answer.
    """
    account = account_of(db, owner_id)
    if account is None:
        raise LetterError("not_connected")
    if sheets(pages, options.duplex) > MAX_SHEETS:
        raise LetterError("too_long", sheets=MAX_SHEETS)
    return {"pages": pages, "price_cents": _client(account, live=bool(account.live)).price_cents(pages, options)}


def _norm(text: str) -> str:
    return re.sub(r"\W+", "", text).casefold()


def _address_matches(job: Job, recipient: dict[str, str]) -> bool:
    """Return whether the service read the recipient's town and postcode in the address window."""
    read = _norm(job.address)
    return not read or (_norm(recipient["zip"]) in read and _norm(recipient["city"]) in read)


def _wrong_target(job: Job, choice: dict[str, Any]) -> str | None:
    """Return ``address`` or ``receiver`` when the service would send the letter somewhere else."""
    if not _address_matches(job, choice["recipient"]):
        return "address"
    if job.receiver and job.receiver.casefold() != choice.get("email", "").casefold():
        return "receiver"
    return None


def tracking_url(letter: SentLetter | LetterProof) -> str | None:
    """Return the page of the Deutsche Post about a registered letter, if its number looks like one."""
    code = re.sub(r"\s", "", str(letter.tracking_code or ""))
    return TRACKING_URL.format(code=code) if re.fullmatch(r"[A-Za-z0-9]{8,40}", code) else None


def arrival(letter: SentLetter) -> str | None:
    """Return ``delivered`` or ``returned`` when the Deutsche Post says so. Everything else is still on its way."""
    text = str(letter.tracking_status or "").casefold()
    if text.startswith("zugestellt"):
        return DELIVERED
    return RETURNED if re.search(r"\bzurück(?!gestellt)|rücksendung", text) else None


def stage(letter: SentLetter) -> str:
    """Return what is known for sure: one of the names above, :data:`DELIVERED` or :data:`RETURNED`."""
    if letter.status in ("failed", "cancelled"):
        return FAILED
    if letter.status in ("sending", "unclear"):
        return UNCLEAR
    if letter.status != "sent":
        return HANDED_OVER
    return arrival(letter) or SENT


def _into_matter(db: Session, letter: SentLetter) -> None:
    """Bring the matter of the document up to date. It is optional, so it never stops a letter."""
    record = db.get(FileRecord, letter.file_id) if letter.file_id else None
    if record is None or letter.is_test:
        return
    try:
        matters.follow_sending(db, record)
        db.commit()
    except Exception as exc:  # noqa: BLE001 - the letter is on its way, whatever happens here
        db.rollback()
        logger.warning("Letter %s: its matter was not updated (%s)", letter.id, type(exc).__name__)


def _tell(db: Session, letter: SentLetter, news: str) -> None:
    """Tell the person once that a registered letter arrived or comes back. The text names nobody."""
    from app.utils.user_notification import dispatch_user_notification

    owner_id = str(letter.owner_id)
    language = language_of_owner(db, owner_id)
    dispatch_user_notification(
        owner_id,
        f"letter.{news}",
        translate(f"letters.{news}_title", language),
        translate(f"letters.{news}_text", language),
        file_id=int(letter.file_id) if letter.file_id else None,
    )


def _apply(letter: SentLetter, job: Job) -> None:
    letter.provider_id = job.id
    letter.status = job.status
    letter.error = job.error
    letter.checked_at = _now()
    if job.charged_cents is not None:
        letter.charged_cents = job.charged_cents
    letter.tracking_code = job.tracking_code or letter.tracking_code
    letter.tracking_status = job.tracking_status or letter.tracking_status


def send(db: Session, owner_id: str, letter: SentLetter, record: FileRecord | None) -> None:
    """Hand a prepared letter over, exactly once.

    Raises:
        LetterError: It was not sent. ``already`` when it had been sent before.
    """
    account = account_of(db, owner_id)
    if account is None:
        raise LetterError("not_connected")
    if record is None:
        raise LetterError("no_pdf")
    if letter.status != "prepared":
        raise LetterError("already")
    if _utc(letter.created_at) < _now() - PREPARED_FOR:
        raise LetterError("expired")
    if bool(letter.is_test) == bool(account.live) or letter.provider != account.provider:
        raise LetterError("changed")
    choice = json.loads(str(letter.options))
    pdf, _pages = _build(db, record, account, choice)
    if hashlib.sha256(pdf).hexdigest() != letter.sha256:
        raise LetterError("changed")
    client = _client(account, live=not letter.is_test)
    options = _options(choice)
    if client.price_cents(int(letter.pages), options) != letter.quoted_cents:
        raise LetterError("price_changed")
    # Whoever changes the state first sends. A second click, tab or worker finds it taken.
    taken = (
        db.query(SentLetter)
        .filter(SentLetter.id == letter.id, SentLetter.status == "prepared")
        .update({"status": "sending", "confirmed_at": _now()}, synchronize_session=False)
    )
    db.commit()
    if not taken:
        raise LetterError("already")
    db.refresh(letter)
    try:
        job = client.submit(pdf, options, str(letter.reference), choice.get("email", ""), choice.get("attachment", ""))
    except LetterError as exc:
        letter.status, letter.error = "failed", exc.key
        db.commit()
        raise
    except Exception as exc:  # noqa: BLE001 - whatever happened, the letter may be on its way
        letter.status, letter.error = "unclear", "unclear"
        db.commit()
        if not isinstance(exc, AnswerLost):
            logger.exception("Letter %s: sending ended unexpectedly", letter.id)
        _into_matter(db, letter)
        return
    _apply(letter, job)
    db.commit()
    wrong = _wrong_target(job, choice)
    if wrong:
        _stop_wrong_address(db, client, letter, wrong)
    _into_matter(db, letter)
    logger.info("Letter %s handed over (%s, %s pages)", letter.id, letter.status, letter.pages)


def _take_back(client: LetterXpress, letter: SentLetter) -> None:
    """Stop a letter, its e-mail or both, and note what could not be stopped."""
    if letter.delivery == PRINT:
        client.cancel(str(letter.provider_id))
        mail = paper = True
    else:
        mail, paper = client.cancel_mail(str(letter.provider_id), str(letter.delivery), str(letter.reference))
    if mail and paper:
        letter.status, letter.error = "cancelled", None
    else:
        letter.status, letter.error = "sent", "mail_gone" if paper else "letter_not_stopped"


def _stop_wrong_address(db: Session, client: LetterXpress, letter: SentLetter, reason: str) -> None:
    """Take a letter back that the service would send somewhere else. *reason*: ``address`` or ``receiver``."""
    try:
        _take_back(client, letter)
        letter.error = reason if letter.status == "cancelled" else f"{reason}_not_stopped"
    except LetterError:
        letter.error = f"{reason}_not_stopped"
    db.commit()


def can_cancel(letter: SentLetter) -> bool:
    """Return whether the service may still take the letter back."""
    if letter.status not in ("accepted", "held", "checked") or not letter.provider_id or not letter.confirmed_at:
        return False
    return _utc(letter.confirmed_at) > _now() - timedelta(minutes=CANCEL_MINUTES)


def cancel(db: Session, owner_id: str, letter: SentLetter) -> None:
    """Take a letter back while the service allows it."""
    account = account_of(db, owner_id)
    if account is None:
        raise LetterError("not_connected")
    if not can_cancel(letter):
        raise LetterError("too_late")
    _take_back(_client(account, live=not letter.is_test), letter)
    letter.checked_at = _now()
    db.commit()
    _into_matter(db, letter)


def _find(db: Session, client: LetterXpress, letter: SentLetter, choice: dict[str, Any]) -> Job | None:
    """Look for a letter whose upload got no answer."""
    if letter.delivery == PRINT:
        return client.find(str(letter.reference))
    others = db.query(SentLetter.provider_id).filter(
        SentLetter.owner_id == letter.owner_id, SentLetter.delivery != PRINT, SentLetter.provider_id.isnot(None)
    )
    known = {str(row.provider_id) for row in others}
    return client.find_mail(choice["email"], str(letter.delivery), _utc(letter.confirmed_at) - CLOCK_SLACK, known)


def refresh(db: Session, letter: SentLetter, account: LetterAccount) -> None:
    """Ask the service for the state of one letter."""
    client = _client(account, live=not letter.is_test)
    choice = json.loads(str(letter.options))
    before, was = arrival(letter), stage(letter)
    if letter.provider_id:
        number = str(letter.provider_id)
        job = client.get(number) if letter.delivery == PRINT else client.get_mail(number)
        _apply(letter, job)
        wrong = _wrong_target(job, choice)
        if wrong:
            letter.error = f"{wrong}_not_stopped"
    else:
        job = _find(db, client, letter, choice)
        if job is not None:
            _apply(letter, job)
        elif _utc(letter.confirmed_at) < _now() - UNCLEAR_FOR:
            letter.status, letter.error = "failed", "not_arrived"
        letter.checked_at = _now()
    news = arrival(letter)
    db.commit()
    if stage(letter) != was:
        _into_matter(db, letter)
    if news and news != before and not letter.is_test:
        _tell(db, letter, news)


def refresh_open(db: Session, limit: int = 200) -> dict[str, int]:
    """Update every letter on its way, and drop prepared ones nobody confirmed."""
    now = _now()
    db.query(SentLetter).filter(SentLetter.status == "prepared", SentLetter.created_at < now - PREPARED_FOR).delete(
        synchronize_session=False
    )
    db.query(SentLetter).filter(SentLetter.status == "sending", SentLetter.confirmed_at < now - SENDING_FOR).update(
        {"status": "unclear", "error": "unclear"}, synchronize_session=False
    )
    db.commit()
    # The number of a registered letter often comes hours after the letter was handed to the post.
    registered = SentLetter.options.like('%"registered": "drop"%') | SentLetter.options.like('%"registered": "hand"%')
    registered_on_its_way = and_(
        SentLetter.status == "sent",
        SentLetter.is_test.is_(False),
        SentLetter.tracking_code.isnot(None) | registered,
        ~func.coalesce(SentLetter.tracking_status, "").like("Zugestellt%"),
    )
    mail_may_come_back = and_(
        SentLetter.status == "sent",
        SentLetter.delivery != PRINT,
        SentLetter.error.is_(None),
        SentLetter.confirmed_at > now - MAIL_FOLLOWED_FOR,
    )
    rows = (
        db.query(SentLetter, LetterAccount)
        .join(LetterAccount, LetterAccount.owner_id == SentLetter.owner_id)
        .filter(
            or_(SentLetter.status.in_(OPEN), registered_on_its_way, mail_may_come_back),
            SentLetter.confirmed_at > now - FOLLOWED_FOR,
        )
        .order_by(SentLetter.checked_at.is_(None).desc(), SentLetter.checked_at)
        .limit(limit)
        .all()
    )
    done = failed = 0
    for letter, account in rows:
        try:
            refresh(db, letter, account)
            done += 1
        except LetterError:
            db.rollback()
            failed += 1
    return {"asked": done, "failed": failed}


def letter_view(letter: SentLetter) -> dict[str, Any]:
    """Return one letter for the page."""
    choice = json.loads(str(letter.options))
    return {
        "id": letter.id,
        "file_id": letter.file_id,
        "title": letter.title,
        "recipient": ", ".join([*Address(**choice["recipient"]).lines(), *filter(None, [choice.get("email")])]),
        "delivery": letter.delivery,
        "attachment": choice.get("attachment"),
        "status": letter.status,
        "test": bool(letter.is_test),
        "pages": letter.pages,
        "price_cents": letter.quoted_cents,
        "charged_cents": letter.charged_cents,
        "error": letter.error,
        "tracking_code": letter.tracking_code,
        "tracking_status": letter.tracking_status,
        "tracking_url": tracking_url(letter),
        "arrival": arrival(letter),
        "stage": stage(letter),
        "registered": choice.get("registered", ""),
        "can_cancel": can_cancel(letter),
        "sent_at": _utc(letter.confirmed_at) if letter.confirmed_at else None,
    }


def sent_as(db: Session, owner_id: str, file_ids: list[int]) -> dict[int, list[dict[str, Any]]]:
    """Return for each document how its owner sent it, the newest first. Tests and stopped letters are left out."""
    rows = (
        db.query(SentLetter)
        .filter(SentLetter.owner_id == owner_id, SentLetter.file_id.in_(file_ids), SentLetter.is_test.is_(False))
        .filter(SentLetter.status.notin_(("prepared", "cancelled")))
        .order_by(SentLetter.id.desc())
    )
    found: dict[int, list[dict[str, Any]]] = {}
    for row in rows:
        found.setdefault(int(row.file_id), []).append(letter_view(row))
    return found


def letters_of(db: Session, owner_id: str, limit: int = 100) -> list[dict[str, Any]]:
    """Return the letters of *owner_id*, newest first, without those that were only prepared."""
    rows = (
        db.query(SentLetter)
        .filter(SentLetter.owner_id == owner_id, SentLetter.status != "prepared")
        .order_by(SentLetter.id.desc())
        .limit(limit)
    )
    return [letter_view(row) for row in rows]
