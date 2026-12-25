"""Read-only FinTS access to a bank (#1633), a thin layer over python-fints.

Three guarantees live here and nowhere else:

* **Read only.** :func:`assert_read_only` looks at every outgoing message and refuses any order that is not in
  :data:`READ_ORDERS`. DocuElevate has no code that builds a transfer, and this check stops one that would be added
  by mistake or by a library update.
* **The PIN never leaves memory.** python-fints can pause a dialog, but its paused form contains the sent messages
  and with them the PIN. :func:`pause` therefore keeps only the dialog number and the message counters.
* **Nothing is logged.** Messages carry account data and the product registration number. Only response codes leave
  this module; the texts of the bank go to the person who asked and are never logged.
"""

from __future__ import annotations

import base64
import logging
import re
import time
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import date
from typing import Any
from urllib.parse import urlsplit

import mt940
import requests
from fints.client import FinTS3PinTanClient, NeedRetryResponse, NeedTANResponse
from fints.connection import FinTSHTTPSConnection
from fints.exceptions import FinTSConnectionError, FinTSUnsupportedOperation
from fints.fields import DataElementField, DataElementGroupField
from fints.formals import KTI1, ReportPeriod2, StatementFormat
from fints.message import FinTSInstituteMessage, MessageDirection
from fints.models import SEPAAccount
from fints.segments.base import FinTS3Segment
from fints.segments.statement import HKEKA3, HKEKA4, HKEKA5

from app.utils.network import is_private_ip
from app.utils.payment_kind import DIRECT_DEBIT, read_kind

logger = logging.getLogger(__name__)

#: Orders that only read: accounts, statement lines (two formats), the list of TAN devices, and electronic statements
#: (their list, and one statement in either of two orders, #1781). The order that confirms a statement is not here.
READ_ORDERS = frozenset({"HKSPA", "HKKAZ", "HKCAZ", "HKTAB", "HKKAU", "HKEKA", "HKEKP"})
#: Segments every dialog needs: envelope, signature, encryption, sign-in, synchronisation, TAN step, end.
_DIALOG_SEGMENTS = frozenset(
    {"HNHBK", "HNHBS", "HNVSK", "HNVSD", "HNSHK", "HNSHA", "HKIDN", "HKVVB", "HKSYN", "HKTAN", "HKEND"}
)
#: What a TAN step may be about: signing in or one of the read orders.
_TAN_SUBJECTS = READ_ORDERS | {"HKIDN"}

TIMEOUT = (10, 25)
#: One step must answer before a reverse proxy gives up on the request.
STEP_SECONDS = 50
MAX_RESPONSE_BYTES = 10 * 1024 * 1024

_NOT_REGISTERED = {"9078"}
_LOCKED = {"3938", "9930", "9931"}
_PIN_REJECTED = {"9340", "9910", "9942"}
_TAN_REJECTED = {"9941", "9943", "9951"}
#: Replies that explain a connection that fails right after them: the bank ended the dialog and refuses the goodbye.
_ENDED_BY_BANK = _NOT_REGISTERED | _LOCKED | _PIN_REJECTED | _TAN_REJECTED | {"9800"}
_IMAGE_TYPES = ("image/png", "image/jpeg", "image/gif")


class BankError(Exception):
    """A step failed. ``code`` selects the text the user sees; ``replies`` are the bank's own words."""

    def __init__(self, code: str, replies: list[str] | None = None) -> None:
        super().__init__(code)
        self.code = code
        self.replies = replies or []


class ForbiddenOrder(RuntimeError):
    """An outgoing message contained an order that does not only read."""


def _flatten(segments: Iterable[Any]) -> Iterable[Any]:
    for segment in segments:
        yield segment
        inner = getattr(getattr(segment, "data", None), "segments", None)
        if inner:
            yield from _flatten(inner)


def assert_read_only(message: Any) -> None:
    """Raise :class:`ForbiddenOrder` unless every segment of *message* is allowed."""
    for segment in _flatten(message.segments):
        name = str(segment.header.type)
        if name not in READ_ORDERS and name not in _DIALOG_SEGMENTS:
            raise ForbiddenOrder(name)
        if name == "HKTAN":
            subject = getattr(segment, "segment_type", None)
            if subject and str(subject) not in _TAN_SUBJECTS:
                raise ForbiddenOrder(f"HKTAN for {subject}")


def server_url_problem(url: str) -> str | None:
    """Return why *url* must not be used as a bank server, or None. Banks are public: no private-host exceptions."""
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        return "server_invalid"
    if parts.scheme != "https" or not parts.hostname or parts.username or parts.password or port not in (None, 443):
        return "server_invalid"
    return "server_blocked" if is_private_ip(parts.hostname) else None


class ReadOnlyConnection(FinTSHTTPSConnection):
    """HTTPS transport with the read-only check, limits and no logging.

    It replaces ``send`` completely. The original hides the PIN in its log output through a flag shared by all
    threads; a second request sent at that moment would carry ``***`` as its PIN and count as a wrong attempt.
    """

    def __init__(self, url: str) -> None:
        super().__init__(url)
        self.deadline = time.monotonic() + STEP_SECONDS

    def send(self, msg: Any) -> FinTSInstituteMessage:
        """Check, send and parse one message."""
        assert_read_only(msg)
        problem = server_url_problem(self.url)
        if problem:
            raise BankError(problem)
        if time.monotonic() > self.deadline:
            raise BankError("unreachable")
        try:
            with self.session.post(
                self.url,
                data=base64.b64encode(msg.render_bytes()),
                headers={"Content-Type": "text/plain"},
                timeout=TIMEOUT,
                allow_redirects=False,
                stream=True,
            ) as response:
                if response.status_code != 200:
                    raise BankError("unreachable")
                body = bytearray()
                for chunk in response.iter_content(65536):
                    body += chunk
                    if len(body) > MAX_RESPONSE_BYTES or time.monotonic() > self.deadline:
                        raise BankError("unreachable")
        except (requests.RequestException, OSError):
            raise BankError("unreachable") from None
        return FinTSInstituteMessage(segments=base64.b64decode(bytes(body)))


#: Banks cut a long text after 27 characters, some after 35, also inside a word.
_CUT_WIDTHS = (27, 35)
_TEXT_PART = re.compile(r"(\?[236]\d)([^?]*)(?=\?([236])\d)")


def _separate_parts(transactions: Any, tag: Any, tag_dict: dict[str, Any], result: dict[str, Any]) -> dict[str, Any]:
    """Keep the words of neighbouring text parts apart, then let the MT940 parser do its work.

    The parser joins the parts of a purpose without a space. That is right where the bank cut a full line and wrong
    where a part ended early, because then the bank started a new line: ``WERTPAPIERE`` + ``FONDS WORLD``.
    """
    details = "".join(part.strip("\r\n") for part in tag_dict["transaction_details"].splitlines())

    def end(part: re.Match[str]) -> str:
        same_text = part[1][1] == part[3] and part[1] not in ("?30", "?31")
        return part[0] + (" " if same_text and part[2] and len(part[2]) not in _CUT_WIDTHS else "")

    spaced = {**tag_dict, "transaction_details": _TEXT_PART.sub(end, details)}
    if not re.match(r"\d{3}\?\d{2}", details):
        spaced = tag_dict
    return mt940.processors.transaction_details_post_processor(transactions, tag, spaced, result)


def parse_mt940(data: str) -> Any:
    """Parse the bank's statement text; the first two steps are those of the FinTS library."""
    data = data.replace("@@", "\r\n").replace("-0000", "+0000")
    return mt940.models.Transactions(processors={"post_transaction_details": [_separate_parts]}).parse(data)


# python-fints has no classes for the PDF statement order. It finds these by their names when it reads an answer.


class HKEKP1(FinTS3Segment):
    """Ask for a statement as PDF, version 1."""

    account = DataElementGroupField(type=KTI1)
    statement_number = DataElementField(type="num", max_length=5, required=False)
    statement_year = DataElementField(type="num", length=4, required=False)
    max_number_responses = DataElementField(type="num", max_length=4, required=False)
    touchdown_point = DataElementField(type="an", max_length=35, required=False)


class HKEKP2(HKEKP1):
    """Ask for a statement as PDF, version 2."""


class HIEKP1(FinTS3Segment):
    """A statement as PDF, version 1."""

    data = DataElementField(type="bin")
    confirmation_code = DataElementField(type="bin", required=False)


class HIEKP2(FinTS3Segment):
    """A statement as PDF, version 2. What follows the number (names, IBAN) is not needed."""

    data = DataElementField(type="bin")
    statement_period = DataElementGroupField(type=ReportPeriod2, required=False)
    date_created = DataElementField(type="dat", required=False)
    statement_year = DataElementField(type="num", length=4, required=False)
    statement_number = DataElementField(type="num", max_length=5, required=False)


#: A statement request needs this much time before the step's deadline, or it waits for the next fetch.
_STATEMENT_SECONDS = TIMEOUT[1] + 3


@dataclass
class StatementFile:
    """One statement as the bank delivered it."""

    data: bytes
    number: str | None = None
    month: str | None = None


class ReadOnlyClient(FinTS3PinTanClient):
    """python-fints client that sends through :class:`ReadOnlyConnection` and remembers the bank's replies."""

    def __init__(self, *, bank_code: str, login: str, customer_id: str | None, pin: str, server: str, **kwargs: Any):
        self.replies: list[tuple[str, str]] = []
        self._prime_only = False
        super().__init__(bank_code, login, pin, server, customer_id=customer_id or None, **kwargs)
        self.connection = ReadOnlyConnection(server)

    def process_response_message(self, dialog: Any, message: Any, internal_send: bool = True) -> None:
        """Collect all reply codes first: the library raises at the first one it knows."""
        for kind in ("HIRMG", "HIRMS"):
            for segment in message.find_segments(kind):  # also looks inside the encrypted part
                for reply in segment.responses:
                    self.replies.append((str(reply.code), str(reply.text or "")))
        super().process_response_message(dialog, message, internal_send=internal_send)

    def _log_response(self, segment: Any, response: Any) -> None:
        """Bank texts can name accounts and people, so they are not logged."""

    def _get_transactions_mt940(
        self, dialog: Any, hkkaz: Any, account: SEPAAccount, start: Any, end: Any, _pending: Any
    ):
        """Fetch booked lines like the library does, but parse them with :func:`parse_mt940`."""
        return self._fetch_with_touchdowns(
            dialog,
            lambda touchdown: hkkaz(
                account=hkkaz._fields["account"].type.from_sepa_account(account),
                all_accounts=False,
                date_start=start,
                date_end=end,
                touchdown_point=touchdown,
            ),
            # Banks split the text anywhere, so the segments are joined before parsing.
            lambda segments: parse_mt940("".join(s.statement_booked.decode("iso-8859-1") for s in segments)),
            "HIKAZ",
        )

    def _fetch_with_touchdowns(self, dialog: Any, segment_factory: Any, response_processor: Any, *args, **kwargs):
        if not self._prime_only:
            return super()._fetch_with_touchdowns(dialog, segment_factory, response_processor, *args, **kwargs)
        # Set what the library remembers between "send order" and "TAN accepted", without sending anything.
        self._touchdown_responses = []
        self._touchdown_counter = 1
        self._touchdown = None
        self._touchdown_dialog = dialog
        self._touchdown_segment_factory = segment_factory
        self._touchdown_response_processor = response_processor
        self._touchdown_args = args
        self._touchdown_kwargs = kwargs
        return [], []

    def prime_lines(self, account: SEPAAccount, start: date, end: date) -> None:
        """Prepare a client that was rebuilt from storage to continue :meth:`get_transactions` after a TAN."""
        self._prime_only = True
        try:
            self.get_transactions(account, start, end)
        finally:
            self._prime_only = False

    # --- electronic statements (#1781) ---

    def statement_order(self) -> Any:
        """Return the newest order both sides know for a statement as PDF, or None when the bank offers none."""
        for prefix, versions in (("HIEKPS", {1: HKEKP1, 2: HKEKP2}), ("HIEKAS", {3: HKEKA3, 4: HKEKA4, 5: HKEKA5})):
            offer = self.bpd.find_segment_highest_version(prefix, versions.keys())
            if offer is None:
                continue
            if prefix == "HIEKAS" and not _offers_pdf(offer):
                continue
            return versions[offer.header.version]
        return None

    def lists_statements(self) -> bool:
        """Return whether the bank offers a list of statements."""
        return self.bpd.find_segment_first("HIKAUS") is not None

    def prime_statement_list(self, account: SEPAAccount) -> None:
        """Prepare a client that was rebuilt from storage to continue :meth:`get_statements` after a TAN."""
        self._prime_only = True
        try:
            self.get_statements(account)
        finally:
            self._prime_only = False

    def _statement_files(self, command: Any, response: Any) -> list[Any]:
        """Called by the library with the answer, also after a TAN; it stores the name of this method."""
        name = "HIEKP" if str(command.header.type) == "HKEKP" else "HIEKA"
        return list(response.response_segments(command, name))

    def statement_files(self, account: SEPAAccount, number: int | None = None, year: int | None = None) -> Any:
        """Ask for one statement, or without a number for those the person has not collected yet."""
        order = self.statement_order()
        if order is None:
            raise FinTSUnsupportedOperation("no PDF statements")
        values = {"account": order._fields["account"].type.from_sepa_account(account)}
        if number is not None:
            values |= {"statement_number": number, "statement_year": year}
        if order.TYPE == "HKEKA":
            values["statement_format"] = StatementFormat.PDF
        with self._get_dialog() as dialog:
            return self._send_with_possible_retry(dialog, order(**values), self._statement_files)

    def time_for_a_statement(self) -> bool:
        """Return whether another statement fits into this step."""
        return self.connection.deadline - time.monotonic() > _STATEMENT_SECONDS

    def in_later_part(self) -> bool:
        """Return whether a long answer was already partly received, so a new approval could not continue it."""
        return bool(getattr(self, "_touchdown_responses", None))

    def bank_name(self) -> str | None:
        """Return the name the bank gives itself."""
        return str(self.bpa.bank_name) if self.bpa and self.bpa.bank_name else None

    def error_codes(self, since: int = 0) -> list[str]:
        """Return the error codes (9xxx) received after position *since*."""
        return [code for code, _ in self.replies[since:] if code.startswith("9")]


def classify(client: ReadOnlyClient | None, exc: Exception | None = None) -> BankError:
    """Turn whatever went wrong into a :class:`BankError` without account data, PIN or product number."""
    replies = client.replies if client else []
    codes = {code for code, _ in replies}
    cause: BaseException | None = exc
    while cause is not None:  # the library wraps errors that happen while a dialog opens
        if isinstance(cause, BankError):
            if cause.code == "unreachable" and codes & _ENDED_BY_BANK:
                break  # the bank did answer; what it said matters more than the refused goodbye
            return cause
        cause = cause.__cause__
    shown = list(dict.fromkeys(f"{code}: {text}"[:300] for code, text in replies if code[:1] == "9" or code == "3938"))
    # "Not registered" comes first: some banks add a general sign-in error that looks like a wrong PIN.
    refused = [text.lower() for code, text in replies if code.startswith("9")]
    if codes & _NOT_REGISTERED or any("produkt" in text and "regist" in text for text in refused):
        code = "product_not_registered"
    elif codes & _LOCKED:
        code = "locked"
    elif codes & _PIN_REJECTED:
        code = "pin_rejected"
    elif codes & _TAN_REJECTED:
        code = "tan_rejected"
    elif isinstance(exc, FinTSUnsupportedOperation):
        code = "unsupported"
    elif isinstance(exc, FinTSConnectionError):
        code = "unreachable"
    else:
        code = "bank_error"
    logger.warning(
        "FinTS step failed: %s (%s, reply codes %s)",
        code,
        type(exc).__name__ if exc else "no exception",
        ",".join(sorted(c for c in codes if re.fullmatch(r"\d{4}", c))) or "none",
    )
    return BankError(code, shown[:5])


@dataclass
class Challenge:
    """What the user has to do to approve a step."""

    text: str
    decoupled: bool
    image: str | None = None
    wait_first: int = 5
    wait_next: int = 5
    auto_poll: bool = True

    def as_dict(self) -> dict[str, Any]:
        """Return the challenge for the page."""
        return self.__dict__.copy()


def challenge_of(client: ReadOnlyClient, need: NeedTANResponse) -> Challenge:
    """Describe a TAN request as plain text plus an optional picture (photoTAN, QR-TAN)."""
    text = re.sub(r"<[^>]{0,200}>", " ", str(need.challenge or ""))
    image = None
    if need.challenge_matrix and need.challenge_matrix[0].lower() in _IMAGE_TYPES:
        kind, data = need.challenge_matrix
        image = f"data:{kind.lower()};base64,{base64.b64encode(data).decode('ascii')}"
    method = client.get_tan_mechanisms().get(client.get_current_tan_mechanism())

    def seconds(name: str) -> int:
        value = getattr(method, name, None)
        return min(max(int(value), 2), 60) if value is not None else 5

    return Challenge(
        text=re.sub(r"\s+", " ", text).strip()[:1000],
        decoupled=bool(need.decoupled),
        image=image,
        wait_first=seconds("wait_before_first_poll"),
        wait_next=seconds("wait_before_next_poll"),
        auto_poll=getattr(method, "automated_polling_allowed", None) is not False,
    )


def pause(client: ReadOnlyClient, need: NeedTANResponse) -> dict[str, Any]:
    """Return what is needed to continue an open dialog in another process. It never contains the PIN or a TAN."""
    dialog = client._standing_dialog
    return {
        "dialog_id": dialog.dialog_id,
        "next_out": dialog.next_message_number[MessageDirection.FROM_CUSTOMER],
        "next_in": dialog.next_message_number[MessageDirection.FROM_INSTITUTE],
        "need": base64.b64encode(need.get_data()).decode("ascii"),
        # python-fints does not store this flag; without it an app approval would be sent as an empty TAN.
        "decoupled": bool(need.decoupled),
    }


def resume(client: ReadOnlyClient, paused: dict[str, Any]) -> NeedTANResponse:
    """Reopen the dialog described by :func:`pause` on *client* and return the pending TAN request."""
    dialog = client._new_dialog()
    dialog.dialog_id = paused["dialog_id"]
    dialog.next_message_number[MessageDirection.FROM_CUSTOMER] = int(paused["next_out"])
    dialog.next_message_number[MessageDirection.FROM_INSTITUTE] = int(paused["next_in"])
    dialog.open, dialog.need_init = True, False
    dialog._context_count = 1
    client._standing_dialog = dialog
    need = NeedRetryResponse.from_data(base64.b64decode(paused["need"]))
    if not isinstance(need, NeedTANResponse):
        raise BankError("bank_error")
    need.decoupled = bool(paused["decoupled"])
    return need


def close(client: ReadOnlyClient) -> None:
    """End the dialog; the data is already here, so a failing goodbye is ignored."""
    if client._standing_dialog is None:
        return
    try:
        client.__exit__(None, None, None)
    except Exception as exc:
        logger.info("FinTS dialog did not end cleanly (%s)", type(exc).__name__)
        client._standing_dialog = None


@dataclass
class Line:
    """One booked line of an account."""

    booking_date: date
    value_date: date | None
    amount_cents: int
    currency: str
    counterparty: str | None = None
    reference: str | None = None
    counterparty_iban: str | None = None
    #: standing_order, transfer or direct_debit for money that went out, if the bank says so.
    payment_kind: str | None = None


@dataclass
class Lines:
    """Lines of one account; ``unreadable`` counts entries without a date or an amount."""

    items: list[Line] = field(default_factory=list)
    unreadable: int = 0


def _clean(value: Any, limit: int) -> str | None:
    if isinstance(value, (list, tuple)):
        value = " ".join(str(v) for v in value if v)
    text = " ".join(str(value or "").replace("\x00", "").split())
    return text[:limit] or None


_IBAN_LENGTHS = {
    "AT": 20, "BE": 16, "CH": 21, "CZ": 24, "DE": 22, "DK": 18, "ES": 24, "FR": 27, "GB": 22, "IE": 22,
    "IT": 27, "LI": 21, "LT": 20, "LU": 20, "NL": 18, "PL": 28, "PT": 25, "SE": 24,
}  # fmt: skip


def _counterparty(value: Any) -> str | None:
    """Return the name without the account number that the MT940 parser puts directly in front of it."""
    text = _clean(value, 400) or ""
    length = _IBAN_LENGTHS.get(text[:2], 0)
    if length and re.fullmatch(r"\d{2}[A-Z0-9]+", text[2:length]) and len(text) >= length:
        text = text[length:]
    else:
        text = re.sub(r"^\d{6,}", "", text)
    return text.strip()[:300] or None


def _counterparty_iban(data: dict[str, Any]) -> str | None:
    """Return the other side's IBAN: its own field, or the number the MT940 parser puts in front of the name."""
    for value in (data.get("applicant_iban"), data.get("applicant_name")):
        text = "".join(str(value or "").split()).upper()
        found = text[: _IBAN_LENGTHS.get(text[:2], 0)]
        if len(found) == _IBAN_LENGTHS.get(text[:2]) and re.fullmatch(r"[A-Z]{2}\d{2}[A-Z0-9]+", found):
            return found
    return None


def _payment_kind(data: dict[str, Any]) -> str | None:
    """Return how money left the account, from the booking code and the booking text (MT940 or CAMT)."""
    codes = [data.get("transaction_code"), *(v for k, v in data.items() if str(k).startswith("BankTransactionCode"))]
    kind = read_kind(codes, [_clean(data.get("posting_text"), 200), data.get("AdditionalEntryInformation")])
    # Only a direct debit names the creditor who collects it.
    return kind or (DIRECT_DEBIT if data.get("applicant_creditor_id") else None)


def _as_date(value: Any) -> date | None:
    return date(value.year, value.month, value.day) if isinstance(value, date) else None


def read_lines(result: Any) -> Lines:
    """Convert the library's result (MT940 or CAMT, also the raw CAMT streams after a TAN) into :class:`Lines`."""
    if isinstance(result, tuple):
        from fints.camt_parser import camt053_to_dict

        result = [entry for stream in result[0] for entry in camt053_to_dict(stream)]
    lines = Lines()
    for entry in result or []:
        data = entry if isinstance(entry, dict) else entry.data
        amount = getattr(data.get("amount"), "amount", None)
        value_date = _as_date(data.get("date"))
        booked = _as_date(data.get("guessed_entry_date")) or _as_date(data.get("entry_date")) or value_date
        if amount is None or booked is None:
            lines.unreadable += 1
            continue
        lines.items.append(
            Line(
                booking_date=booked,
                value_date=value_date,
                amount_cents=int((amount * 100).to_integral_value()),
                currency=(_clean(data["amount"].currency, 3) or "EUR").upper(),
                counterparty=_counterparty(data.get("applicant_name")),
                reference=_clean(data.get("purpose"), 2000)
                or _clean(data.get("transaction_details"), 2000)
                or _clean(data.get("posting_text"), 2000),
                counterparty_iban=_counterparty_iban(data),
                payment_kind=_payment_kind(data) if amount < 0 else None,
            )
        )
    return lines


# --- Electronic statements ---------------------------------------------------------------------------------------


def _offers_pdf(offer: Any) -> bool:
    """Return whether HIEKAS names format 3 (PDF). An answer we cannot read counts as yes: the bank then says no."""
    try:
        parameters = offer._additional_data[3]
        return "3" in [str(value) for value in parameters[3:]]
    except (AttributeError, IndexError, TypeError):
        return True


def listed_statements(result: Any, since: date) -> list[tuple[int, int]]:
    """Return (number, year) of the statements that can be fetched and are not older than *since*, newest first."""
    found = set()
    for row in result or []:
        created = _as_date(row.date_created)
        year = int(row.year) if row.year else created.year if created else None
        if year is None or not row.statement_number or row.collection_possible is False:
            continue
        if (created or date(year, 12, 31)) >= since:
            found.add((int(row.statement_number), year))
    return sorted(found, key=lambda item: (item[1], item[0]), reverse=True)


def read_statement_files(segments: Any) -> tuple[list[StatementFile], int]:
    """Return the PDFs in the bank's answer and how many entries were something else."""
    files, other = [], 0
    for segment in segments or []:
        data = bytes(segment.data or b"")
        if not data.startswith(b"%PDF"):
            try:  # some banks wrap the file once more
                data = base64.b64decode(data, validate=False)
            except ValueError:
                data = b""
        if not data.startswith(b"%PDF"):
            other += 1
            continue
        period = getattr(segment, "statement_period", None)
        last = _as_date(getattr(period, "end_date", None)) or _as_date(getattr(period, "start_date", None))
        year, number = getattr(segment, "statement_year", None), getattr(segment, "statement_number", None)
        files.append(
            StatementFile(
                data=data,
                number=f"{int(year):04d}-{int(number):02d}" if year and number else None,
                month=last.strftime("%Y-%m") if last else None,
            )
        )
    return files, other
