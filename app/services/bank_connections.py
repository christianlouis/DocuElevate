"""Bank connections of a person (#1633): connect, fetch lines, wait for the bank's approval, store the lines.

Every step runs while the person is on the page: they type the PIN, the browser keeps it until the step is done and
sends it with each request, and nothing on the server stores it.  A bank step is therefore a short request in the API
and not a Celery task; a task argument would put the PIN into Redis.

A step ends in one of these ways (``status`` in the answer): ``choose_method`` or ``choose_medium`` (several TAN
methods or devices), ``approve`` (confirm in the banking app or enter a TAN), ``done`` or ``error``.
"""

from __future__ import annotations

import base64
import csv
import hashlib
import json
import logging
import re
from collections import Counter
from collections.abc import Callable
from datetime import date, datetime, timedelta, timezone
from functools import lru_cache
from pathlib import Path
from typing import Any

from fints.client import NeedTANResponse
from fints.exceptions import FinTSUnsupportedOperation
from fints.models import SEPAAccount
from sqlalchemy import or_, update
from sqlalchemy.orm import Session

from app.config import settings
from app.models import BankConnection, BankLine, FinancialAccount
from app.services import fints_client as bank
from app.services.fints_client import BankError
from app.utils.encryption import decrypt_value, encrypt_value
from app.utils.financial_accounts import mask, number_key
from app.utils.learned_identifiers import digest

logger = logging.getLogger(__name__)

BUILT_IN_BANKS = Path(__file__).resolve().parent.parent / "data" / "fints_banks.json"
#: Banks answer up to 90 days without an extra approval.
FIRST_DAYS = 89
#: Lines can be booked late, so each fetch looks back a little; the hash drops what is already there.
OVERLAP_DAYS = 10
APPROVAL_MINUTES = 10
BUSY_SECONDS = 90
#: Errors that end the whole step because the bank refused the person or the product, not one account.
_FATAL = frozenset({"product_not_registered", "locked", "pin_rejected", "unreachable", "server_blocked"})


def enabled() -> bool:
    """Return whether this instance can talk to banks (a product registration number is set)."""
    return bool((settings.fints_product_id or "").strip())


# --- Bank list -------------------------------------------------------------------------------------------------


@lru_cache(maxsize=4)
def _load_banks(path: str, _mtime: float) -> dict[str, tuple[str, str]]:
    banks: dict[str, tuple[str, str]] = {}
    with open(path, encoding="cp1252", newline="") as handle:
        for row in csv.DictReader(handle, delimiter=";"):
            code, url = (row.get("BLZ") or "").strip(), (row.get("PIN/TAN-Zugang URL") or "").strip()
            if len(code) == 8 and code.isdigit() and url.startswith("https://"):
                banks.setdefault(code, ((row.get("Institut") or "").strip()[:200], url))
    return banks


def bank_list() -> dict[str, tuple[str, str]]:
    """Return bank code → (name, server address): the built-in banks plus the operator's list."""
    data = json.loads(BUILT_IN_BANKS.read_text(encoding="utf-8"))
    banks = {code: (entry["name"], entry["url"]) for entry in data["banks"] for code in entry["codes"]}
    path = (settings.fints_bank_list_path or "").strip()
    if path:
        try:
            # The built-in names win: the official list has one name per bank code, often of a merged bank.
            banks = {**_load_banks(path, Path(path).stat().st_mtime), **banks}
        except (OSError, UnicodeDecodeError, csv.Error) as exc:
            logger.warning("Could not read FINTS_BANK_LIST_PATH (%s)", type(exc).__name__)
    return banks


def bank_code_of(value: str) -> str | None:
    """Return the bank code in a typed bank code or German IBAN."""
    text = "".join(value.split()).upper()
    if text.startswith("DE") and len(text) == 22:
        text = text[4:12]
    return text if len(text) == 8 and text.isdigit() else None


# --- Encrypted state -------------------------------------------------------------------------------------------


def _seal(data: dict[str, Any]) -> str:
    sealed = encrypt_value(json.dumps(data))
    # encrypt_value falls back to plain text when no key is available; a bank sign-in must not.
    if not sealed or not sealed.startswith("enc:"):
        raise BankError("encryption_missing")
    return sealed


def _unseal(value: str | None) -> dict[str, Any]:
    if not value:
        return {}
    if not value.startswith("enc:"):
        raise BankError("encryption_missing")
    try:
        data = json.loads(decrypt_value(value) or "{}")
    except ValueError:
        raise BankError("encryption_missing") from None
    return data if isinstance(data, dict) else {}


# --- Lines -----------------------------------------------------------------------------------------------------


def _identity(line: bank.Line | BankLine) -> str:
    """What makes a line the same line. Spaces do not count: how a bank's text is joined may improve over time."""
    texts = ["".join((text or "").split()) for text in (line.counterparty, line.reference)]
    return json.dumps([line.booking_date.isoformat(), line.amount_cents, line.currency, *texts])


def store_lines(db: Session, account: FinancialAccount, lines: list[bank.Line], source: str = "fints") -> int:
    """Add the lines that are not there yet and return how many were new.

    Two identical payments on one day are two lines, so equal lines are counted and the hash contains their number.
    A line that is already there takes over the newly read texts if only their spaces differ.
    """
    if not lines:
        return 0
    first = min(line.booking_date for line in lines)
    known: dict[str, list[BankLine]] = {}
    for row in (
        db.query(BankLine)
        .filter(BankLine.account_id == account.id, BankLine.booking_date >= first)
        .order_by(BankLine.id)
    ):
        known.setdefault(_identity(row), []).append(row)
    seen: Counter[str] = Counter()
    new = 0
    for line in lines:
        key = _identity(line)
        number = seen[key]
        seen[key] += 1
        if number < len(known.get(key, [])):
            row = known[key][number]
            row.counterparty, row.reference = line.counterparty, line.reference
            continue
        new += 1
        db.add(
            BankLine(
                account_id=account.id,
                owner_id=account.owner_id,
                booking_date=line.booking_date,
                value_date=line.value_date,
                amount_cents=line.amount_cents,
                currency=line.currency,
                counterparty=line.counterparty,
                reference=line.reference,
                source=source,
                line_hash=hashlib.sha256(f"{key}#{number}".encode()).hexdigest(),
            )
        )
    return new


# --- Accounts --------------------------------------------------------------------------------------------------


_SAVINGS_NAME = re.compile(r"tagesgeld|festgeld|spar(?!kasse)", re.IGNORECASE)


def _kind(fints_type: Any, name: str = "") -> str:
    """Return our kind of account. Some banks report savings as a current account, then the name decides."""
    try:
        number = int(fints_type)
    except (TypeError, ValueError):
        number = 0
    for low, high, kind in ((10, 19, "savings"), (30, 39, "depot"), (40, 49, "loan"), (50, 59, "credit_card")):
        if low <= number <= high:
            return kind
    return "savings" if _SAVINGS_NAME.search(name) else "current"


def _sepa_accounts(client: bank.ReadOnlyClient) -> Any:
    """Return the accounts of the sign-in, or the TAN request. Falls back to the list sent at sign-in."""
    mark = len(client.replies)
    try:
        found = client.get_sepa_accounts()
    except BankError:
        raise
    except Exception as exc:
        logger.info("Bank does not list SEPA accounts (%s)", type(exc).__name__)
        found = []
    if isinstance(found, NeedTANResponse):
        return found
    return _with_fallback(client, found, mark)


def _with_fallback(client: bank.ReadOnlyClient, found: Any, mark: int) -> list[SEPAAccount]:
    if found:
        return list(found)
    accounts = [
        SEPAAccount(
            info["iban"],
            None,
            info["account_number"],
            info["subaccount_number"],
            info["bank_identifier"].bank_code if info["bank_identifier"] else client.bank_identifier.bank_code,
        )
        for info in client.get_information()["accounts"]
        if info["iban"] and info["account_number"]
    ]
    if not accounts:
        raise bank.classify(client) if client.error_codes(mark) else BankError("no_accounts")
    return accounts


def _plan(
    db: Session, conn: BankConnection, client: bank.ReadOnlyClient, accounts: list[SEPAAccount]
) -> list[dict[str, Any]]:
    """Match the bank's accounts to the accounts list, add missing ones, and return what to fetch."""
    details = {info["iban"]: info for info in client.get_information()["accounts"] if info["iban"]}
    today = date.today()
    queue = []
    for sepa in accounts:
        number = sepa.iban or f"{sepa.blz or ''}{sepa.accountnumber or ''}"
        try:
            key, last4, value = number_key(number)
        except ValueError:
            continue
        account = (
            db.query(FinancialAccount)
            .filter(FinancialAccount.owner_id == conn.owner_id, FinancialAccount.number_hash == key)
            .first()
        )
        if account is None:
            info = details.get(sepa.iban, {})
            name = str(info.get("product_name") or "")[:200]
            account = FinancialAccount(
                owner_id=conn.owner_id,
                institution=conn.bank_name,
                label=name or None,
                kind=_kind(info.get("type"), name),
                number_encrypted=encrypt_value(value),
                number_hash=key,
                number_last4=last4,
                status="confirmed",
            )
            db.add(account)
        elif account.status == "ignored":
            continue
        account.status = "confirmed"
        account.bank_connection_id = conn.id
        db.flush()
        start = today - timedelta(days=FIRST_DAYS)
        if account.lines_fetched_until:
            start = account.lines_fetched_until - timedelta(days=OVERLAP_DAYS)
        queue.append(
            {"account_id": account.id, "sepa": list(sepa), "start": start.isoformat(), "end": today.isoformat()}
        )
    db.commit()
    return queue


# --- Steps -----------------------------------------------------------------------------------------------------


def _claim(db: Session, conn: BankConnection) -> None:
    now = datetime.now(timezone.utc)
    claimed = db.execute(
        update(BankConnection)
        .where(
            BankConnection.id == conn.id,
            or_(BankConnection.busy_until.is_(None), BankConnection.busy_until < now),
        )
        .values(busy_until=now + timedelta(seconds=BUSY_SECONDS))
        .execution_options(synchronize_session=False)
    )
    db.commit()
    if not claimed.rowcount:
        raise BankError("busy")


def _client(conn: BankConnection, state: dict[str, Any], pin: str) -> bank.ReadOnlyClient:
    login = _unseal(conn.login_encrypted)
    saved = state.get("client")
    return bank.ReadOnlyClient(
        bank_code=conn.bank_code,
        login=login["login"],
        customer_id=login.get("customer_id"),
        pin=pin,
        server=conn.server_url,
        product_id=(settings.fints_product_id or "").strip(),
        product_version=str(settings.version or "1")[:5],
        from_data=base64.b64decode(saved) if saved else None,
    )


def _keep(client: bank.ReadOnlyClient, state: dict[str, Any]) -> None:
    state["client"] = base64.b64encode(client.deconstruct(including_private=True)).decode("ascii")


def _stop_if_refused(client: bank.ReadOnlyClient) -> None:
    """Raise when the bank refused the person or the product; other errors are normal while asking for methods."""
    if client.error_codes():
        error = bank.classify(client)
        if error.code in _FATAL:
            raise error


def _methods(client: bank.ReadOnlyClient) -> dict[str, str]:
    return {
        str(key): str(method.name)
        for key, method in client.get_tan_mechanisms().items()
        if key != "999" and str(method.tan_process) == "2"
    }


def _choose(client: bank.ReadOnlyClient, state: dict[str, Any], method: str | None, medium: str | None) -> dict | None:
    """Settle the TAN method and device; return the question when only the person can answer it."""
    if not client.get_current_tan_mechanism():
        client.fetch_tan_mechanisms()
        _stop_if_refused(client)
    methods = _methods(client)
    if not state.get("method_set") and len(methods) > 1:
        if method not in methods:
            return {"status": "choose_method", "options": [{"value": k, "name": v} for k, v in methods.items()]}
        client.set_tan_mechanism(method)
    state["method_set"] = True
    if client.get_current_tan_mechanism() not in methods:
        return None  # a bank with sign-in by PIN only
    if client.selected_tan_medium is None and client.is_tan_media_required():
        if state.get("media"):
            if medium not in state["media"]:
                return _medium_question(state["media"])
            client.selected_tan_medium = medium
        else:
            answer = client.get_tan_media()
            _stop_if_refused(client)
            names = [str(m.tan_medium_name) for m in (answer[1] if answer else []) if m.tan_medium_name]
            if len(names) > 1:
                state["media"] = names[:20]
                return _medium_question(state["media"])
            client.selected_tan_medium = names[0] if names else ""
    return None


def _medium_question(names: list[str]) -> dict[str, Any]:
    return {"status": "choose_medium", "options": [{"value": name, "name": name} for name in names]}


def _approval(client: bank.ReadOnlyClient, need: NeedTANResponse, state: dict[str, Any], stage: str, **more) -> dict:
    expires = datetime.now(timezone.utc) + timedelta(minutes=APPROVAL_MINUTES)
    challenge = bank.challenge_of(client, need).as_dict()
    state["pending"] = {
        "stage": stage,
        "dialog": bank.pause(client, need),
        "expires": expires.isoformat(),
        "challenge": challenge,
        **more,
    }
    return {"status": "approve", "waiting": False, **challenge}


def _fetch(
    db: Session,
    client: bank.ReadOnlyClient,
    state: dict[str, Any],
    queue: list[dict[str, Any]],
    report: dict[str, Any],
    answer: Any = None,
) -> dict[str, Any]:
    """Fetch the queued accounts one after the other. *answer* is the result of the first one after its approval."""
    while queue:
        item = queue[0]
        mark = len(client.replies)
        try:
            if answer is None:
                answer = client.get_transactions(
                    SEPAAccount(*item["sepa"]), date.fromisoformat(item["start"]), date.fromisoformat(item["end"])
                )
            if isinstance(answer, NeedTANResponse):
                if client.in_later_part():
                    raise BankError("bank_error")  # the first part would be lost; the next fetch starts again
                return _approval(client, answer, state, "lines", queue=queue, report=report)
            # The library returns an empty list when the bank refuses an order. That must not look like "no lines".
            if client.error_codes(mark):
                raise bank.classify(client)
            lines = bank.read_lines(answer)
        except Exception as exc:
            error = bank.classify(client, None if client.error_codes(mark) else exc)
            if error.code in _FATAL:
                raise error from None
            key = "unsupported" if isinstance(exc, FinTSUnsupportedOperation) else "failed"
            report[key].append(item["account_id"])
            report["replies"] = list(dict.fromkeys(report["replies"] + error.replies))[:5]
        else:
            account = db.get(FinancialAccount, item["account_id"])
            if account is not None:
                report["new"] += store_lines(db, account, lines.items)
                report["unreadable"] += lines.unreadable
                account.lines_fetched_until = date.fromisoformat(item["end"])
                db.commit()
                report["fetched"].append(item["account_id"])
        queue.pop(0)
        answer = None
    bank.close(client)
    return {"status": "done", **report}


def _begin(
    db: Session,
    conn: BankConnection,
    client: bank.ReadOnlyClient,
    state: dict[str, Any],
    method: str | None,
    medium: str | None,
) -> dict[str, Any]:
    question = _choose(client, state, method, medium)
    if question:
        return question
    state.pop("media", None)
    client.init_tan_response = None
    mark = len(client.replies)
    client.__enter__()
    if client.error_codes(mark):
        raise bank.classify(client)
    if client.init_tan_response:
        return _approval(client, client.init_tan_response, state, "sign_in")
    return _after_sign_in(db, conn, client, state)


def _after_sign_in(
    db: Session, conn: BankConnection, client: bank.ReadOnlyClient, state: dict[str, Any], accounts: Any = None
) -> dict[str, Any]:
    if accounts is None:
        accounts = _sepa_accounts(client)
    if isinstance(accounts, NeedTANResponse):
        return _approval(client, accounts, state, "accounts")
    conn.bank_name = conn.bank_name or client.bank_name()
    queue = _plan(db, conn, client, accounts)
    report = {"new": 0, "unreadable": 0, "fetched": [], "failed": [], "unsupported": [], "replies": []}
    return _fetch(db, client, state, queue, report)


def _continue(
    db: Session,
    conn: BankConnection,
    client: bank.ReadOnlyClient,
    state: dict[str, Any],
    pending: dict[str, Any],
    tan: str | None,
) -> dict[str, Any]:
    need = bank.resume(client, pending["dialog"])
    if not need.decoupled and not tan:
        state["pending"] = pending
        return {"status": "approve", "waiting": True, **pending["challenge"]}
    if pending["stage"] == "lines":
        first = pending["queue"][0]
        client.prime_lines(
            SEPAAccount(*first["sepa"]), date.fromisoformat(first["start"]), date.fromisoformat(first["end"])
        )
    mark = len(client.replies)
    answer = client.send_tan(need, tan or "")
    if client.error_codes(mark):
        raise bank.classify(client)
    if need.decoupled and isinstance(answer, NeedTANResponse) and _still_waiting(client, mark):
        pending["dialog"] = bank.pause(client, need)
        state["pending"] = pending
        return {"status": "approve", "waiting": True, **pending["challenge"]}
    if pending["stage"] == "sign_in":
        client.init_tan_response = None
        return _after_sign_in(db, conn, client, state)
    if pending["stage"] == "accounts":
        return _after_sign_in(db, conn, client, state, _with_fallback(client, answer, mark))
    return _fetch(db, client, state, pending["queue"], pending["report"], answer)


def _still_waiting(client: bank.ReadOnlyClient, mark: int) -> bool:
    return any(code == "3956" for code, _ in client.replies[mark:])


def _expired(pending: dict[str, Any]) -> bool:
    return datetime.fromisoformat(pending["expires"]) < datetime.now(timezone.utc)


def _run(db: Session, conn: BankConnection, pin: str, step: Callable[[bank.ReadOnlyClient, dict], dict]) -> dict:
    """Run one step under the connection's lock, then store the new state and the outcome."""
    _claim(db, conn)
    client: bank.ReadOnlyClient | None = None
    state: dict[str, Any] = {}
    before: dict[str, Any] = {}
    try:
        state = _unseal(conn.state_encrypted)
        before = {key: value for key, value in state.items() if key != "pending"}
        client = _client(conn, state, pin)
        db.commit()  # no open transaction while the bank answers
        result = step(client, state)
        _keep(client, state)
    except Exception as exc:
        db.rollback()
        error = bank.classify(client, exc)
        result = {"status": "error", "code": error.code, "replies": error.replies}
        state = before
    try:
        conn.state_encrypted = _seal(state)
        if result["status"] == "done":
            conn.status, conn.last_error = "active", None
            conn.last_fetch_at = datetime.now(timezone.utc)
        elif result["status"] == "error":
            conn.last_error = result["code"]
            if result["code"] == "product_not_registered":
                conn.status = "waiting_bank"
    finally:
        conn.busy_until = None
        db.commit()
    return result


def connect(
    db: Session, owner: str, *, code: str, server_url: str | None, login: str, customer_id: str | None, pin: str
) -> tuple[BankConnection | None, dict[str, Any]]:
    """Add a bank sign-in (or reuse the same one) and start the first fetch.

    A sign-in that fails at once is not kept, so a typo leaves nothing behind. The exception is a bank that does not
    know the product registration yet: that one is kept to try again later.
    """
    name, known_url = bank_list().get(code, (None, None))
    url = known_url or (server_url or "").strip()
    if not url:
        raise BankError("server_needed")
    problem = bank.server_url_problem(url)
    if problem:
        raise BankError(problem)
    login_hash = digest("bank-login", f"{code}:{login}:{customer_id or ''}")
    conn = (
        db.query(BankConnection)
        .filter(
            BankConnection.owner_id == owner,
            BankConnection.bank_code == code,
            BankConnection.login_hash == login_hash,
        )
        .first()
    )
    created = conn is None
    if conn is None:
        conn = BankConnection(owner_id=owner, bank_code=code, bank_name=name, login_hash=login_hash)
        db.add(conn)
    conn.server_url = url
    conn.login_encrypted = _seal({"login": login, "customer_id": customer_id or None})
    db.commit()
    result = fetch(db, conn, pin)
    if created and result["status"] == "error" and result["code"] != "product_not_registered":
        remove(db, conn)
        return None, result
    return conn, result


def fetch(
    db: Session, conn: BankConnection, pin: str, *, method: str | None = None, medium: str | None = None
) -> dict[str, Any]:
    """Sign in and fetch new lines of all accounts of this connection. An open approval is dropped."""

    def step(client: bank.ReadOnlyClient, state: dict[str, Any]) -> dict[str, Any]:
        state.pop("pending", None)
        return _begin(db, conn, client, state, method, medium)

    return _run(db, conn, pin, step)


def approve(db: Session, conn: BankConnection, pin: str, tan: str | None = None) -> dict[str, Any]:
    """Continue after the person approved in the banking app or typed a TAN."""

    def step(client: bank.ReadOnlyClient, state: dict[str, Any]) -> dict[str, Any]:
        pending = state.pop("pending", None)
        if not pending or _expired(pending):
            raise BankError("approval_expired")
        return _continue(db, conn, client, state, pending, tan)

    return _run(db, conn, pin, step)


def remove(db: Session, conn: BankConnection) -> None:
    """Delete the sign-in with everything stored for it. Accounts and lines already fetched stay."""
    db.query(FinancialAccount).filter(
        FinancialAccount.owner_id == conn.owner_id, FinancialAccount.bank_connection_id == conn.id
    ).update({"bank_connection_id": None}, synchronize_session=False)
    db.delete(conn)
    db.commit()


# --- Views -----------------------------------------------------------------------------------------------------


def view(db: Session, conn: BankConnection) -> dict[str, Any]:
    """Return a connection for the page: no sign-in name, no server state, masked account numbers."""
    accounts = (
        db.query(FinancialAccount)
        .filter(FinancialAccount.owner_id == conn.owner_id, FinancialAccount.bank_connection_id == conn.id)
        .order_by(FinancialAccount.id)
        .all()
    )
    return {
        "id": conn.id,
        "bank_code": conn.bank_code,
        "bank_name": conn.bank_name,
        "status": conn.status,
        "last_error": conn.last_error,
        "last_fetch_at": conn.last_fetch_at.isoformat() if conn.last_fetch_at else None,
        "accounts": [
            {
                "id": account.id,
                "name": account.label or account.institution,
                "number_masked": mask(account.number_last4),
                "ignored": account.status == "ignored",
                "lines_fetched_until": (
                    account.lines_fetched_until.isoformat() if account.lines_fetched_until else None
                ),
            }
            for account in accounts
        ],
    }


def months_with_lines(db: Session, account: FinancialAccount) -> list[str]:
    """Return the months (``YYYY-MM``) that have lines, newest first."""
    rows = db.query(BankLine.booking_date).filter(BankLine.account_id == account.id).distinct()
    return sorted({row[0].strftime("%Y-%m") for row in rows}, reverse=True)


def lines_of_month(db: Session, account: FinancialAccount, month: str) -> list[dict[str, Any]]:
    """Return the lines of one month, newest first."""
    first = date(int(month[:4]), int(month[5:7]), 1)
    end = date(first.year + first.month // 12, first.month % 12 + 1, 1)
    rows = (
        db.query(BankLine)
        .filter(BankLine.account_id == account.id, BankLine.booking_date >= first, BankLine.booking_date < end)
        .order_by(BankLine.booking_date.desc(), BankLine.id.desc())
        .all()
    )
    return [
        {
            "id": row.id,
            "booking_date": row.booking_date.isoformat(),
            "value_date": row.value_date.isoformat() if row.value_date else None,
            "amount_cents": row.amount_cents,
            "currency": row.currency,
            "counterparty": row.counterparty,
            "reference": row.reference,
        }
        for row in rows
    ]
