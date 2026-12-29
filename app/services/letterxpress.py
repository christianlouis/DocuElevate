"""Client for the letter service LetterXpress, API v3 (documentation as of July 2026).

Every call carries the sign-in and the mode in its JSON body, also a GET. In ``test`` mode a letter only lands in the
"Postbox" of the customer area, is not printed and is deleted there after seven days.

SMART@MAIL sends the same PDF by e-mail, alone or together with the printed letter. The service writes the e-mail: its
sender, subject and text come from the customer area there.
"""

import base64
import hashlib
import logging
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal, InvalidOperation
from typing import Any
from zoneinfo import ZoneInfo

import requests

from app.services.letter_pdf import LetterError

logger = logging.getLogger(__name__)

PROVIDER = "letterxpress"
BASE_URL = "https://api.letterxpress.de/v3"
#: A letter can be taken back this long after it was handed over.
CANCEL_MINUTES = 15
REGISTERED = {"": None, "drop": "r1", "hand": "r2"}
_STATUS = {"queue": "accepted", "hold": "held", "done": "sent", "canceled": "cancelled", "draft": "checked"}
_FIND_PAGES = 5
PRINT = "print"
MAIL_ONLY = "maildirect"
MAIL_THEN_LETTER = "mailsecure"
MAIL_AND_LETTER = "mailplus"
#: The documentation shows queue, hold and success for e-mails and names no word for a failed one.
_MAIL_STATUS = {**_STATUS, "success": "sent", "sent": "sent"}
_MAIL_FAILED = ("fail", "error", "bounce", "undeliver", "reject", "block")
_SERVICE_TIME = ZoneInfo("Europe/Berlin")


class AnswerLost(Exception):
    """The upload may or may not have arrived. It must not be repeated before that is clear."""


@dataclass(frozen=True)
class Options:
    """How the letter is printed and sent."""

    color: bool = False
    duplex: bool = False
    abroad: bool = False
    registered: str = ""
    delivery: str = PRINT

    def specification(self) -> dict[str, Any]:
        """Return the options in the words of the API."""
        return {
            "color": "4" if self.color else "1",
            "mode": "duplex" if self.duplex else "simplex",
            "shipping": "international" if self.abroad else "national",
        }


@dataclass(frozen=True)
class Job:
    """What the service says about one letter."""

    id: str
    status: str
    address: str = ""
    charged_cents: int | None = None
    tracking_code: str | None = None
    tracking_status: str | None = None
    receiver: str = ""
    print_id: str | None = None
    error: str | None = None


def _cents(value: Any) -> int | None:
    try:
        return int((Decimal(str(value)) * 100).quantize(Decimal(1)))
    except (InvalidOperation, ValueError, OverflowError):
        return None


def _job(data: dict[str, Any]) -> Job:
    items = data.get("items")
    item = items[0] if isinstance(items, list) and items and isinstance(items[0], dict) else {}
    amount, vat = _cents(item.get("amount")), _cents(item.get("vat"))
    tracking = str(item.get("tracking_status") or "").strip("- ")
    return Job(
        id=str(data["id"]),
        status=_STATUS.get(str(data.get("status")), "accepted"),
        address=str(item.get("address") or ""),
        charged_cents=None if amount is None else amount + (vat or 0),
        tracking_code=str(item.get("tracking_code") or "")[:40] or None,
        tracking_status=tracking[:300] or None,
    )


def _mail_job(data: dict[str, Any]) -> Job:
    """Read an e-mail job. With ``mailplus`` it carries the job of the printed letter, whose state then counts."""
    printed = data.get("printjob")
    letter = _job(printed) if isinstance(printed, dict) and printed.get("id") else None
    word = str(data.get("status") or "").lower()
    status, error = _MAIL_STATUS.get(word), None
    if status is None:
        status = "accepted"
        if any(part in word for part in _MAIL_FAILED):
            on_paper = letter is not None or data.get("email_option") == MAIL_THEN_LETTER
            status, error = ("accepted", "mail_to_letter") if on_paper else ("failed", "undeliverable")
        else:
            logger.warning("LetterXpress reports an unknown e-mail state: %s", word[:30])
    if letter is not None and (error or status == "sent"):
        status = letter.status
    amounts = [_cents(data.get("amount")), _cents(data.get("vat")), letter.charged_cents if letter else None]
    return Job(
        id=str(data["id"]),
        status=status,
        address=letter.address if letter else "",
        charged_cents=None if amounts[0] is None else sum(amount or 0 for amount in amounts),
        tracking_code=letter.tracking_code if letter else None,
        tracking_status=letter.tracking_status if letter else None,
        receiver=str(data.get("email_receiver") or ""),
        print_id=letter.id if letter else str(data["printjob_id"]) if data.get("printjob_id") else None,
        error=error,
    )


class LetterXpress:
    """One person's access. ``live`` false never prints anything."""

    def __init__(self, credentials: dict[str, str], *, live: bool) -> None:
        self._auth = {
            "username": credentials.get("username", ""),
            "apikey": credentials.get("apikey", ""),
            "mode": "live" if live else "test",
        }

    def _call(self, method: str, path: str, timeout: tuple[int, int] = (10, 30), **fields: Any) -> Any:
        """Return ``data`` of the answer. Raise ``LetterError`` for a refusal, ``AnswerLost`` when it is unclear."""
        try:
            answer = requests.request(
                method,
                BASE_URL + path,
                json={"auth": self._auth, **fields},
                timeout=timeout,
                allow_redirects=False,
            )
        except (requests.ConnectTimeout, requests.exceptions.SSLError) as exc:
            raise LetterError("unreachable") from exc
        except requests.RequestException as exc:
            raise AnswerLost from exc
        if answer.status_code >= 500:
            raise AnswerLost
        if answer.status_code == 429:
            raise LetterError("busy")
        if answer.status_code in (401, 403):
            raise LetterError("sign_in")
        try:
            body = answer.json()
        except ValueError as exc:
            raise AnswerLost from exc
        code = body.get("status", answer.status_code) if isinstance(body, dict) else 0
        if answer.status_code != 200 or code != 200:
            # The message can repeat the address, so only the code is logged.
            logger.warning("LetterXpress refused %s %s with HTTP %s", method, path, answer.status_code)
            raise LetterError("sign_in" if code in (401, 403) else "refused")
        return body.get("data")

    def _ask(self, method: str, path: str, **fields: Any) -> Any:
        """Like ``_call`` for questions that can simply be repeated."""
        try:
            return self._call(method, path, **fields)
        except AnswerLost as exc:
            raise LetterError("unreachable") from exc

    def balance_cents(self) -> int | None:
        """Return the credit left. It also shows whether the sign-in works."""
        data = self._ask("GET", "/balance")
        return _cents(data.get("balance")) if isinstance(data, dict) else None

    def price_cents(self, pages: int, options: Options) -> int:
        """Return the price the service quotes for one letter."""
        letter: dict[str, Any] = {"specification": {"pages": pages, **options.specification()}}
        if options.delivery != PRINT:
            letter["specification"]["email_option"] = options.delivery
        if options.registered:
            letter["registered"] = REGISTERED[options.registered]
        data = self._ask("GET", "/price", letter=letter)
        cents = _cents(data.get("price")) if isinstance(data, dict) else None
        if cents is None:
            raise LetterError("no_price")
        return cents

    def submit(self, pdf: bytes, options: Options, reference: str, email: str = "", attachment: str = "") -> Job:
        """Hand the letter over. Call it once per confirmed letter.

        An e-mail also needs its receiver and the name of the attachment, which the receiver sees.

        Raises:
            LetterError: The service refused it; nothing will be printed.
            AnswerLost: Nobody knows whether it arrived. Use ``find`` or ``find_mail`` before anything else.
        """
        encoded = base64.b64encode(pdf).decode()
        letter: dict[str, Any] = {
            "base64_file": encoded,
            "base64_file_checksum": hashlib.md5(encoded.encode(), usedforsecurity=False).hexdigest(),
            "specification": options.specification(),
            "filename_original": f"{reference}.pdf",
            "notice": reference,
        }
        if options.registered:
            letter["registered"] = REGISTERED[options.registered]
        if options.delivery != PRINT:
            letter["filename_original"] = attachment
            letter["email_letter"] = {"email_option": options.delivery, "email_receiver": email}
            data = self._call("POST", "/emailjobs", timeout=(10, 120), letter=letter)
            if not isinstance(data, dict) or not data.get("id"):
                raise AnswerLost
            return _mail_job(data)
        data = self._call("POST", "/printjobs", timeout=(10, 120), letter=letter)
        if not isinstance(data, dict) or not data.get("id"):
            raise AnswerLost
        return _job(data)

    def get(self, job_id: str) -> Job:
        """Return the present state of a letter."""
        data = self._ask("GET", f"/printjobs/{int(job_id)}")
        if not isinstance(data, dict) or not data.get("id"):
            raise LetterError("refused")
        return _job(data)

    def find(self, reference: str) -> Job | None:
        """Look for a letter by our reference among the newest ones. ``None`` when it never arrived."""
        for page in range(1, _FIND_PAGES + 1):
            data = self._ask("GET", f"/printjobs?page={page}")
            if not isinstance(data, dict) or not isinstance(data.get("printjobs"), list):
                raise LetterError("refused")
            for entry in data["printjobs"]:
                if isinstance(entry, dict) and entry.get("notice") == reference and entry.get("id"):
                    return _job(entry)
            if page >= int((data.get("pagination") or {}).get("last_page") or 1):
                return None
        raise LetterError("refused")

    def cancel(self, job_id: str) -> None:
        """Take a letter back. The service allows it for ``CANCEL_MINUTES``."""
        self._ask("DELETE", f"/printjobs/{int(job_id)}")

    def get_mail(self, job_id: str) -> Job:
        """Return the present state of an e-mail."""
        data = self._ask("GET", f"/emailjobs/{int(job_id)}")
        if not isinstance(data, dict) or not data.get("id"):
            raise LetterError("refused")
        return _mail_job(data)

    def find_mail(self, receiver: str, delivery: str, since: datetime, known: set[str]) -> Job | None:
        """Look for an e-mail handed over after *since*. The service keeps no reference for e-mails.

        *known* are the jobs that belong to other letters. ``None`` when it never arrived. Whatever is not certain
        raises ``LetterError``, so that nobody is told to send again.
        """
        for page in range(1, _FIND_PAGES + 1):
            data = self._ask("GET", f"/emailjobs?page={page}")
            entries = data.get("emailjobs") if isinstance(data, dict) else data
            if not isinstance(entries, list):
                raise LetterError("refused")
            for entry in entries:
                if not isinstance(entry, dict) or not entry.get("id") or str(entry["id"]) in known:
                    continue
                if str(entry.get("email_receiver")).casefold() != receiver.casefold():
                    continue
                if entry.get("email_option") != delivery:
                    continue
                try:
                    created = datetime.fromisoformat(str(entry.get("created_at")))
                except ValueError as exc:
                    raise LetterError("refused") from exc
                if created.tzinfo is None:
                    created = created.replace(tzinfo=_SERVICE_TIME)
                if created >= since:
                    return _mail_job(entry)
            pages = data.get("pagination") if isinstance(data, dict) else None
            if page >= int((pages or {}).get("last_page") or 1):
                return None
        raise LetterError("refused")

    def _stopped(self, path: str) -> bool:
        try:
            self._ask("DELETE", path)
        except LetterError:
            return False
        return True

    def cancel_mail(self, job_id: str, delivery: str, reference: str) -> tuple[bool, bool]:
        """Take an e-mail back, and with ``mailplus`` the printed letter too.

        Returns:
            Whether the e-mail and whether the letter was stopped. Without a printed letter the second is true.
        """
        if delivery != MAIL_AND_LETTER:
            self._ask("DELETE", f"/emailjobs/{int(job_id)}")
            return True, True
        print_id = self.get_mail(job_id).print_id
        if print_id is None:
            found = self.find(reference)
            print_id = found.id if found else None
        # The letter first: it costs more, and an e-mail is often gone within seconds.
        letter = print_id is not None and self._stopped(f"/printjobs/{int(print_id)}")
        mail = self._stopped(f"/emailjobs/{int(job_id)}")
        if not mail and not letter:
            raise LetterError("too_late")
        return mail, letter
