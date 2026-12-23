"""Bank connections of a person (#1633): connect, fetch lines, wait for the bank's approval, store the lines.

Every step runs while the person is on the page: they type the PIN, the browser keeps it until the step is done and
sends it with each request.  The server keeps it only if the person asks for that and the operator allows it, and then
encrypted.  A bank step is therefore a short request in the API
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
import os
import re
import uuid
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
from app.models import BankConnection, FetchedStatement, FileRecord, FinancialAccount
from app.services import fints_client as bank
from app.services.bank_lines import store_lines
from app.services.fints_client import BankError
from app.tasks.payment_matching import match_payments
from app.utils.encryption import decrypt_value, encrypt_value
from app.utils.filename_utils import sanitize_filename
from app.utils.financial_accounts import link_statement, mask, number_key
from app.utils.learned_identifiers import digest
from app.utils.tribe_subscriptions import closed_reason

logger = logging.getLogger(__name__)

BUILT_IN_BANKS = Path(__file__).resolve().parent.parent / "data" / "fints_banks.json"
#: Banks answer up to 90 days without an extra approval.
FIRST_DAYS = 89
#: Lines can be booked late, so each fetch looks back a little; the hash drops what is already there.
OVERLAP_DAYS = 10
#: Older statements stay at the bank: they are often there already, as downloads.
STATEMENT_DAYS = 366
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


def seal(data: dict[str, Any]) -> str:
    """Encrypt what is stored for a connection, or refuse: it is never written as plain text."""
    sealed = encrypt_value(json.dumps(data))
    # encrypt_value falls back to plain text when no key is available; a bank sign-in must not.
    if not sealed or not sealed.startswith("enc:"):
        raise BankError("encryption_missing")
    return sealed


def unseal(value: str | None) -> dict[str, Any]:
    """Decrypt what :func:`seal` wrote."""
    if not value:
        return {}
    if not value.startswith("enc:"):
        raise BankError("encryption_missing")
    try:
        data = json.loads(decrypt_value(value) or "{}")
    except ValueError:
        raise BankError("encryption_missing") from None
    return data if isinstance(data, dict) else {}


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
    return kind_by_name("current", name)


def kind_by_name(kind: str, name: str) -> str:
    """Return ``savings`` for a current account whose name says so, else *kind*."""
    return "savings" if kind == "current" and _SAVINGS_NAME.search(name) else kind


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
            {
                "account_id": account.id,
                "sepa": list(sepa),
                "start": start.isoformat(),
                "end": today.isoformat(),
                "statements": bool(account.fetch_statements),
            }
        )
    db.commit()
    return queue


# --- Steps -----------------------------------------------------------------------------------------------------


def pin_storage_allowed() -> bool:
    """Return whether people may have their PIN kept (operator setting)."""
    return bool(settings.bank_pin_storage_allowed)


def stored_pin(db: Session, conn: BankConnection) -> str | None:
    """Return the kept PIN. When the operator does not allow keeping PINs any more, delete it instead."""
    if conn.pin_encrypted and not pin_storage_allowed():
        forget_pin(db, conn)
    return unseal(conn.pin_encrypted).get("pin") if conn.pin_encrypted else None


def forget_pin(db: Session, conn: BankConnection) -> None:
    """Delete the kept PIN."""
    conn.pin_encrypted = None
    db.commit()


def _keep_pin(conn: BankConnection, pin: str, result: dict[str, Any], keep: bool) -> None:
    """Keep the PIN once the bank accepted it, and drop a kept one that the bank refused.

    A wrong PIN must not be sent again by itself: most banks lock the access after three attempts.
    """
    if result["status"] == "error" and result["code"] in ("pin_rejected", "locked"):
        conn.pin_encrypted = None
    elif keep and pin_storage_allowed() and result["status"] in ("done", "approve"):
        conn.pin_encrypted = seal({"pin": pin})


def claim(db: Session, conn: BankConnection, seconds: int = BUSY_SECONDS) -> None:
    """Reserve the connection for one request at a time; raise ``busy`` when it is taken."""
    now = datetime.now(timezone.utc)
    claimed = db.execute(
        update(BankConnection)
        .where(
            BankConnection.id == conn.id,
            or_(BankConnection.busy_until.is_(None), BankConnection.busy_until < now),
        )
        .values(busy_until=now + timedelta(seconds=seconds))
        .execution_options(synchronize_session=False)
    )
    db.commit()
    if not claimed.rowcount:
        raise BankError("busy")


def _client(conn: BankConnection, state: dict[str, Any], pin: str) -> bank.ReadOnlyClient:
    login = unseal(conn.login_encrypted)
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


def _fetch_lines(
    db: Session, client: bank.ReadOnlyClient, item: dict[str, Any], report: dict[str, Any], answer: Any, mark: int
) -> Any:
    """Fetch and store the lines of one account, or return the TAN request."""
    if answer is None:
        answer = client.get_transactions(
            SEPAAccount(*item["sepa"]), date.fromisoformat(item["start"]), date.fromisoformat(item["end"])
        )
    if isinstance(answer, NeedTANResponse):
        return answer
    # The library returns an empty list when the bank refuses an order. That must not look like "no lines".
    if client.error_codes(mark):
        raise bank.classify(client)
    lines = bank.read_lines(answer)
    account = db.get(FinancialAccount, item["account_id"])
    if account is not None:
        report["new"] += store_lines(db, account, lines.items)
        report["unreadable"] += lines.unreadable
        account.lines_fetched_until = date.fromisoformat(item["end"])
        db.commit()
        report["fetched"].append(item["account_id"])
    return None


def _list_statements(
    db: Session, client: bank.ReadOnlyClient, item: dict[str, Any], report: dict[str, Any], answer: Any, mark: int
) -> Any:
    """Note in *item* which statements of one account are missing here, or return the TAN request."""
    if answer is None:
        if client.statement_order() is None:
            raise FinTSUnsupportedOperation("no PDF statements")
        if not client.lists_statements():
            item["wanted"] = [[None, None]]  # the bank then sends what was not collected yet
            return None
        answer = client.get_statements(SEPAAccount(*item["sepa"]))
    if isinstance(answer, NeedTANResponse):
        return answer
    if client.error_codes(mark):
        raise bank.classify(client)
    known = {
        row[0] for row in db.query(FetchedStatement.number).filter(FetchedStatement.account_id == item["account_id"])
    }
    since = date.today() - timedelta(days=STATEMENT_DAYS)
    item["wanted"] = [
        [number, year]
        for number, year in bank.listed_statements(answer, since)
        if f"{year:04d}-{number:02d}" not in known
    ]
    return None


def _fetch_statement(
    db: Session, client: bank.ReadOnlyClient, item: dict[str, Any], report: dict[str, Any], answer: Any, mark: int
) -> Any:
    """Fetch the next missing statement of one account and hand it to the intake, or return the TAN request."""
    number, year = item["wanted"][0]
    if answer is None:
        if not client.time_for_a_statement():
            report["statements_left"] += len(item["wanted"])
            item["wanted"] = []
            return None
        answer = client.statement_files(SEPAAccount(*item["sepa"]), number, year)
    if isinstance(answer, NeedTANResponse):
        return answer
    if client.error_codes(mark):
        raise bank.classify(client)
    files, other = bank.read_statement_files(answer)
    account = db.get(FinancialAccount, item["account_id"])
    for file in files:
        file.number = file.number or (f"{year:04d}-{number:02d}" if number else None)
        if account is not None and take_in(db, account, file):
            report["statements"] += 1
    report["statements_unreadable"] += other
    item["wanted"].pop(0)
    return None


def take_in(db: Session, account: FinancialAccount, file: bank.StatementFile) -> bool:
    """Hand a statement to the normal intake as a document of the account's owner; return False if it is known."""
    from app.tasks.process_document import process_document

    sha = hashlib.sha256(file.data).hexdigest()
    seen = db.query(FetchedStatement.id).filter(FetchedStatement.account_id == account.id)
    if seen.filter(FetchedStatement.sha256 == sha).first() is not None:
        return False
    db.add(
        FetchedStatement(
            account_id=account.id, owner_id=account.owner_id, number=file.number, month=file.month, sha256=sha
        )
    )
    db.flush()
    present = (
        db.query(FileRecord)
        .filter(FileRecord.owner_id == account.owner_id, FileRecord.filehash == sha, FileRecord.is_duplicate.is_(False))
        .first()
    )
    if present is not None:  # the person had already downloaded and uploaded it
        link_statement(db, present)
        db.commit()
        return False
    if closed_reason(account.owner_id, db=db):
        db.rollback()  # the plan ended: not remembered, so a later fetch brings it (#1504)
        return False
    parts = ["Kontoauszug", account.institution or "", account.number_last4 or "", file.number or file.month or ""]
    name = sanitize_filename(" ".join(part for part in parts if part) + ".pdf")
    path = os.path.join(settings.workdir, f"statement_{uuid.uuid4().hex}.pdf")
    with open(path, "wb") as handle:
        handle.write(file.data)
    try:
        process_document.delay(path, original_filename=name, owner_id=account.owner_id)
    except Exception:
        db.rollback()  # not remembered, so the next fetch tries again
        os.remove(path)
        raise
    db.commit()
    return True


_PHASES = {"lines": _fetch_lines, "statement_list": _list_statements, "statement": _fetch_statement}


def _advance(queue: list[dict[str, Any]], failed: bool) -> None:
    """Move the first account of the queue to its next phase, or drop it when it has none left."""
    item = queue[0]
    phase = item["phase"]
    if phase == "lines" and item.get("statements"):
        item["phase"] = "statement_list"  # also after refused lines: the two orders are independent
    elif phase != "lines" and not failed and item.get("wanted"):
        item["phase"] = "statement"
    else:
        queue.pop(0)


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
        phase = item.setdefault("phase", "lines")
        mark = len(client.replies)
        failed = False
        try:
            need = _PHASES[phase](db, client, item, report, answer, mark)
            if need is not None:
                if phase != "statement" and client.in_later_part():
                    raise BankError("bank_error")  # the first part would be lost; the next fetch starts again
                return _approval(client, need, state, phase, queue=queue, report=report)
        except Exception as exc:
            db.rollback()
            failed = True
            error = bank.classify(client, None if client.error_codes(mark) else exc)
            if error.code in _FATAL:
                raise error from None
            if phase != "lines":
                key = "statements_failed"
            else:
                key = "unsupported" if isinstance(exc, FinTSUnsupportedOperation) else "failed"
            if phase == "lines" or not isinstance(exc, FinTSUnsupportedOperation):
                report[key].append(item["account_id"])
                report["replies"] = list(dict.fromkeys(report["replies"] + error.replies))[:5]
        _advance(queue, failed)
        answer = None
    bank.close(client)
    if report["new"] and (read := db.get(FinancialAccount, report["fetched"][0])) is not None:
        match_payments.delay(str(read.owner_id))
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
    conn.offers_statements = client.statement_order() is not None
    queue = _plan(db, conn, client, accounts)
    report = {
        "new": 0,
        "unreadable": 0,
        "fetched": [],
        "failed": [],
        "unsupported": [],
        "statements": 0,
        "statements_left": 0,
        "statements_unreadable": 0,
        "statements_failed": [],
        "replies": [],
    }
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
    elif pending["stage"] == "statement_list":
        client.prime_statement_list(SEPAAccount(*pending["queue"][0]["sepa"]))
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


def _run(
    db: Session, conn: BankConnection, pin: str, step: Callable[[bank.ReadOnlyClient, dict], dict], keep_pin: bool
) -> dict:
    """Run one step under the connection's lock, then store the new state and the outcome."""
    claim(db, conn)
    client: bank.ReadOnlyClient | None = None
    state: dict[str, Any] = {}
    before: dict[str, Any] = {}
    try:
        state = unseal(conn.state_encrypted)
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
        conn.state_encrypted = seal(state)
        _keep_pin(conn, pin, result, keep_pin)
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
    db: Session,
    owner: str,
    *,
    code: str,
    server_url: str | None,
    login: str,
    customer_id: str | None,
    pin: str,
    keep_pin: bool = False,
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
    conn.login_encrypted = seal({"login": login, "customer_id": customer_id or None})
    db.commit()
    result = fetch(db, conn, pin, keep_pin=keep_pin)
    if created and result["status"] == "error" and result["code"] != "product_not_registered":
        remove(db, conn)
        return None, result
    return conn, result


def fetch(
    db: Session,
    conn: BankConnection,
    pin: str,
    *,
    method: str | None = None,
    medium: str | None = None,
    keep_pin: bool = False,
) -> dict[str, Any]:
    """Sign in and fetch new lines of all accounts of this connection. An open approval is dropped."""

    def step(client: bank.ReadOnlyClient, state: dict[str, Any]) -> dict[str, Any]:
        state.pop("pending", None)
        return _begin(db, conn, client, state, method, medium)

    return _run(db, conn, pin, step, keep_pin)


def approve(
    db: Session, conn: BankConnection, pin: str, tan: str | None = None, *, keep_pin: bool = False
) -> dict[str, Any]:
    """Continue after the person approved in the banking app or typed a TAN."""

    def step(client: bank.ReadOnlyClient, state: dict[str, Any]) -> dict[str, Any]:
        pending = state.pop("pending", None)
        if not pending or _expired(pending):
            raise BankError("approval_expired")
        return _continue(db, conn, client, state, pending, tan)

    return _run(db, conn, pin, step, keep_pin)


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
        "provider": conn.provider,
        "consent_until": conn.consent_until.isoformat() if conn.consent_until else None,
        "bank_code": conn.bank_code,
        "bank_name": conn.bank_name,
        "status": conn.status,
        "last_error": conn.last_error,
        "pin_kept": bool(conn.pin_encrypted) and pin_storage_allowed(),
        "offers_statements": conn.offers_statements,
        "last_fetch_at": conn.last_fetch_at.isoformat() if conn.last_fetch_at else None,
        "accounts": [
            {
                "id": account.id,
                "name": account.label or account.institution,
                "number_masked": mask(account.number_last4),
                "ignored": account.status == "ignored",
                "fetch_statements": bool(account.fetch_statements),
                "lines_fetched_until": (
                    account.lines_fetched_until.isoformat() if account.lines_fetched_until else None
                ),
            }
            for account in accounts
        ],
    }
