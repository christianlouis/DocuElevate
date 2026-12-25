"""Read bank accounts through Enable Banking (#1633), an account data service under PSD2.

The person gives the consent on their bank's own page; DocuElevate never sees a PIN here.  It works with the
application (id and private key) of the person or of the operator.  Three guarantees live in :class:`Client`:

* **Read only.** Only the requests in :data:`_READS` leave this module.  Payments are not among them.
* **One host.** Requests go to the service's own address, and only if it is a public one.
* **Nothing is logged** but the service's error code: answers carry account data, requests carry a signed token.

A consent ends after at most 180 days at most banks; the person then gives it again on the page.
"""

from __future__ import annotations

import hmac
import json
import logging
import re
import secrets
import time
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from typing import Any, cast

import requests
from authlib.jose import jwt
from cryptography.hazmat.primitives.asymmetric.rsa import RSAPrivateKey
from cryptography.hazmat.primitives.serialization import load_pem_private_key
from sqlalchemy.orm import Session

from app.config import settings
from app.models import BankConnection, BankServiceKey, FinancialAccount
from app.services import bank_connections as common
from app.services.bank_lines import store_lines
from app.services.fints_client import BankError, Line
from app.utils.encryption import encrypt_value
from app.utils.financial_accounts import number_key
from app.utils.learned_identifiers import digest
from app.utils.network import is_private_ip
from app.utils.payment_kind import read_kind

logger = logging.getLogger(__name__)

PROVIDER = "enable_banking"
#: Lines carry this as their source.
SOURCE = "eb"
HOST = "api.enablebanking.com"
TIMEOUT = (10, 60)
MAX_RESPONSE_BYTES = 20 * 1024 * 1024
MAX_PAGES = 200
#: The service's usual upper limit; a bank can allow less, then the service names its limit with the bank.
CONSENT_DAYS = 180
#: How long the person may take on the bank's page.
CONSENT_MINUTES = 60
BUSY_SECONDS = 600
#: Right after the consent banks open their whole history. Two tax years are enough.
FIRST_YEARS = 1

_READS = tuple(
    (method, re.compile(path))
    for method, path in (
        ("GET", r"/application"),
        ("GET", r"/aspsps"),
        ("POST", r"/auth"),
        ("POST", r"/sessions"),
        ("DELETE", r"/sessions/[A-Za-z0-9-]{1,80}"),
        ("GET", r"/accounts/[A-Za-z0-9-]{1,80}/transactions"),
    )
)
#: The service's error codes that mean something to the person.
_CODES = {
    "EXPIRED_SESSION": "consent_expired",
    "CLOSED_SESSION": "consent_expired",
    "REVOKED_SESSION": "consent_expired",
    "ASPSP_RATE_LIMIT_EXCEEDED": "service_limit",
    "RATE_LIMIT_EXCEEDED": "service_limit",
    "REDIRECT_URI_NOT_ALLOWED": "redirect_not_allowed",
}


def enabled() -> bool:
    """Return whether the operator switched the service on."""
    return bool(settings.enable_banking_enabled)


def redirect_url() -> str | None:
    """Return the address the bank sends the person back to. It has to be registered with the application."""
    from app.mcp_remote import public_base_url

    base = public_base_url()
    return f"{base}/account/financial-accounts" if base else None


# --- Keys --------------------------------------------------------------------------------------------------------


def _private_key(pem: str) -> str:
    """Return the key as clean PEM, or raise when it is not an RSA private key without a password."""
    text = pem.strip().replace("\\n", "\n")
    try:
        key = load_pem_private_key(text.encode("ascii"), password=None)
    except (ValueError, TypeError, UnicodeEncodeError):
        raise BankError("key_invalid") from None
    if not isinstance(key, RSAPrivateKey):
        raise BankError("key_invalid")
    return text


def _seal(value: str) -> str:
    sealed = encrypt_value(value)
    if not sealed or not sealed.startswith("enc:"):  # never fall back to plain text
        raise BankError("encryption_missing")
    return sealed


def key_source(db: Session, owner: str) -> str | None:
    """Return ``own``, ``operator`` or None: whose application is used for this person."""
    if db.query(BankServiceKey.id).filter(BankServiceKey.owner_id == owner).first() is not None:
        return "own"
    if (settings.enable_banking_application_id or "").strip() and (settings.enable_banking_private_key or "").strip():
        return "operator"
    return None


def client_for(db: Session, owner: str) -> Client:
    """Return a client with the person's own application, or else the operator's."""
    from app.utils.encryption import decrypt_value

    source = key_source(db, owner)
    if source == "own":
        row = db.query(BankServiceKey).filter(BankServiceKey.owner_id == owner).one()
        application = decrypt_value(row.application_encrypted) or ""
        key = decrypt_value(row.private_key_encrypted) or ""
        if not application or application.startswith("enc:") or key.startswith("enc:"):
            raise BankError("encryption_missing")
        return Client(application, key)
    if source == "operator":
        return Client(str(settings.enable_banking_application_id), str(settings.enable_banking_private_key))
    raise BankError("key_missing")


def save_key(db: Session, owner: str, application: str, private_key: str) -> dict[str, Any]:
    """Check a person's own application with the service, then store it encrypted.

    Returns:
        ``active`` (the application may be used) and ``redirect_known`` (our return address is registered there).
    """
    application, private_key = application.strip(), _private_key(private_key)
    found = Client(application, private_key).request("GET", "/application")
    row = db.query(BankServiceKey).filter(BankServiceKey.owner_id == owner).first() or BankServiceKey(owner_id=owner)
    row.application_encrypted, row.private_key_encrypted = _seal(application), _seal(private_key)
    db.add(row)
    db.commit()
    known = found.get("redirect_urls")
    return {
        "active": found.get("active") is not False,
        "redirect_known": not isinstance(known, list) or redirect_url() in known,
    }


def delete_key(db: Session, owner: str) -> None:
    """Delete a person's own application."""
    db.query(BankServiceKey).filter(BankServiceKey.owner_id == owner).delete(synchronize_session=False)
    db.commit()


# --- Requests ----------------------------------------------------------------------------------------------------


class Client:
    """Signed, read-only requests to the service."""

    def __init__(self, application: str, private_key: str) -> None:
        self._application = application.strip()
        self._key = _private_key(private_key)

    def _token(self) -> str:
        now = int(time.time())
        claims = {"iss": "enablebanking.com", "aud": HOST, "iat": now, "exp": now + 600}
        header = {"typ": "JWT", "alg": "RS256", "kid": self._application}
        token = jwt.encode(header, claims, self._key)
        return token.decode("ascii") if isinstance(token, bytes) else str(token)

    def request(
        self, method: str, path: str, *, params: dict[str, str] | None = None, body: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        """Send one allowed request and return the answer, or raise :class:`BankError`."""
        if not any(method == allowed and pattern.fullmatch(path) for allowed, pattern in _READS):
            raise RuntimeError(f"{method} is not a reading request")
        if is_private_ip(HOST):
            raise BankError("service_unreachable")
        try:
            with requests.request(
                method,
                f"https://{HOST}{path}",
                params=params,
                json=body,
                headers={"Authorization": f"Bearer {self._token()}", "Accept": "application/json"},
                timeout=TIMEOUT,
                allow_redirects=False,
                stream=True,
            ) as response:
                data = bytearray()
                for chunk in response.iter_content(65536):
                    data += chunk
                    if len(data) > MAX_RESPONSE_BYTES:
                        raise BankError("service_error")
                status = response.status_code
        except (requests.RequestException, OSError):
            raise BankError("service_unreachable") from None
        try:
            answer = json.loads(bytes(data) or b"{}")
        except ValueError:
            answer = {}
        if not isinstance(answer, dict):
            answer = {}
        if 200 <= status < 300:
            return answer
        raise self._error(status, answer)

    @staticmethod
    def _error(status: int, answer: dict[str, Any]) -> BankError:
        named = str(answer.get("error") or "")
        named = named if re.fullmatch(r"[A-Z_]{3,60}", named) else ""
        code = _CODES.get(named) or ("service_limit" if status == 429 else None)
        if code is None:
            code = "key_refused" if status in (401, 403) else "service_error"
        logger.warning("Enable Banking answered %s (%s)", status, named or "no code")
        return BankError(code, [f"{status}: {named.replace('_', ' ').lower()}"] if named else None)

    def banks(self, country: str) -> list[dict[str, Any]]:
        """Return the banks of a country with what the consent needs to know about them."""
        rows = self.request("GET", "/aspsps", params={"country": country}).get("aspsps") or []
        found = []
        for row in rows:
            if isinstance(row, dict) and row.get("name"):
                kinds = [kind for kind in row.get("psu_types") or [] if kind in ("personal", "business")]
                found.append(
                    {
                        "name": str(row["name"])[:200],
                        "psu_types": kinds or ["personal"],
                        "seconds": row.get("maximum_consent_validity"),
                    }
                )
        return sorted(found, key=lambda bank: str(bank["name"]).lower())

    def transactions(self, uid: str, start: date, first: bool) -> list[dict[str, Any]]:
        """Return the booked transactions of one account since *start*, all pages."""
        params = {"date_from": start.isoformat(), "transaction_status": "BOOK"}
        if first:
            params["strategy"] = "longest"  # the bank gives what it has instead of refusing a date too far back
        rows: list[dict[str, Any]] = []
        for _ in range(MAX_PAGES):
            answer = self.request("GET", f"/accounts/{uid}/transactions", params=params)
            rows += [row for row in answer.get("transactions") or [] if isinstance(row, dict)]
            following = answer.get("continuation_key")
            if not following:
                return rows
            params = {**params, "continuation_key": str(following)}
        raise BankError("service_error")  # a gap must not look like a complete answer


# --- Consent -----------------------------------------------------------------------------------------------------


def connections(db: Session, owner: str) -> list[BankConnection]:
    """Return the person's consents."""
    return (
        db.query(BankConnection)
        .filter(BankConnection.owner_id == owner, BankConnection.provider == PROVIDER)
        .order_by(BankConnection.id)
        .all()
    )


def start(db: Session, owner: str, *, bank: str, country: str, psu_type: str) -> str:
    """Begin a consent, or renew the one for this bank, and return the page the person has to open."""
    back = redirect_url()
    if back is None:
        raise BankError("public_address_missing")
    client = client_for(db, owner)
    chosen = next((row for row in client.banks(country) if row["name"] == bank), None)
    if chosen is None:
        raise BankError("bank_unknown")
    now = datetime.now(timezone.utc)
    seconds = CONSENT_DAYS * 86400
    if isinstance(chosen["seconds"], int) and chosen["seconds"] > 0:
        seconds = min(seconds, chosen["seconds"])
    token = secrets.token_urlsafe(32)
    answer = client.request(
        "POST",
        "/auth",
        body={
            "access": {"valid_until": (now + timedelta(seconds=seconds - 60)).isoformat(timespec="seconds")},
            "aspsp": {"name": bank, "country": country},
            "state": token,
            "redirect_url": back,
            "psu_type": psu_type,
        },
    )
    url = str(answer.get("url") or "")
    if not url.startswith("https://"):
        raise BankError("service_error")
    login_hash = digest("bank-consent", f"{country}:{bank}:{psu_type}")
    conn = (
        db.query(BankConnection)
        .filter(
            BankConnection.owner_id == owner,
            BankConnection.provider == PROVIDER,
            BankConnection.bank_code == country,
            BankConnection.login_hash == login_hash,
        )
        .first()
    )
    if conn is None:
        conn = BankConnection(
            owner_id=owner,
            provider=PROVIDER,
            bank_code=country,
            bank_name=bank,
            server_url=f"https://{HOST}",
            login_hash=login_hash,
            login_encrypted=common.seal({}),
        )
        db.add(conn)
    state = common.unseal(conn.state_encrypted)
    state["psu_type"] = psu_type
    state["consent"] = {"token": token, "until": (now + timedelta(minutes=CONSENT_MINUTES)).isoformat()}
    conn.state_encrypted = common.seal(state)
    db.commit()
    return url


def finish(db: Session, owner: str, code: str, token: str) -> BankConnection:
    """Trade the code from the bank's page for access to the accounts. Only the person who started it can do that."""
    now = datetime.now(timezone.utc)
    for conn in connections(db, owner):
        state = common.unseal(conn.state_encrypted)
        asked = state.get("consent") or {}
        if asked and hmac.compare_digest(str(asked["token"]).encode(), token.encode()):
            break
    else:
        raise BankError("consent_unknown")
    state.pop("consent")  # a code works once
    conn.state_encrypted = common.seal(state)
    db.commit()
    if datetime.fromisoformat(asked["until"]) < now:
        raise BankError("consent_unknown")
    client = client_for(db, owner)
    session = client.request("POST", "/sessions", body={"code": code})
    accounts = [row for row in session.get("accounts") or [] if isinstance(row, dict) and row.get("uid")]
    if not session.get("session_id"):
        raise BankError("service_error")
    if not accounts:
        raise BankError("no_accounts")
    old = common.unseal(conn.login_encrypted).get("session_id")
    conn.login_encrypted = common.seal({"session_id": str(session["session_id"])})
    state["accounts"] = _match_accounts(db, conn, accounts)
    conn.state_encrypted = common.seal(state)
    conn.consent_until = _moment((session.get("access") or {}).get("valid_until")) or now + timedelta(days=90)
    conn.status, conn.last_error = "active", None
    db.commit()
    if old:
        _end_session(client, str(old))
    return conn


def _moment(value: Any) -> datetime | None:
    try:
        moment = datetime.fromisoformat(str(value))
    except ValueError:
        return None
    return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)


_KINDS = {"CARD": "credit_card", "SVGS": "savings", "LOAN": "loan", "CACC": "current"}


def _match_accounts(db: Session, conn: BankConnection, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Find or add the account in the accounts list for each account of the consent."""
    matched = []
    for row in rows:
        number = row.get("account_id") or {}
        iban = str(number.get("iban") or "")
        other = str((number.get("other") or {}).get("identification") or "")
        kind = _KINDS.get(str(row.get("cash_account_type") or ""), "current")
        value = None
        try:
            key, last4, value = number_key(iban)
        except ValueError:  # a card: often only a masked number, so the service's stable name for it is the key
            last4 = "".join(re.findall(r"[0-9]", other))[-4:]
            key = digest("bank-service", str(row.get("identification_hash") or row["uid"]))
        own = db.query(FinancialAccount).filter(FinancialAccount.owner_id == conn.owner_id)
        account = own.filter(FinancialAccount.number_hash == key).first()
        if account is None and value is None and last4:
            cards = own.filter(FinancialAccount.kind == "credit_card", FinancialAccount.number_last4 == last4).all()
            account = cards[0] if len(cards) == 1 else None
        if account is None:
            name = str(row.get("details") or row.get("product") or row.get("name") or "")[:200]
            account = FinancialAccount(
                owner_id=conn.owner_id,
                institution=conn.bank_name,
                label=name or None,
                kind=common.kind_by_name(kind, name),
                number_encrypted=encrypt_value(value) if value else None,
                number_hash=key,
                number_last4=last4 or None,
                status="confirmed",
            )
            db.add(account)
        elif account.status == "ignored":
            continue
        account.status = "confirmed"
        account.bank_connection_id = conn.id
        db.flush()
        matched.append({"uid": str(row["uid"]), "account_id": account.id})
    return matched


def _end_session(client: Client, session_id: str) -> None:
    try:
        client.request("DELETE", f"/sessions/{session_id}")
    except (BankError, RuntimeError) as exc:
        logger.info("A consent could not be ended at the service (%s)", type(exc).__name__)


def remove(db: Session, conn: BankConnection) -> None:
    """End the consent at the service and delete what is stored for it. Accounts and lines stay."""
    session_id = common.unseal(conn.login_encrypted).get("session_id")
    if session_id:
        try:
            _end_session(client_for(db, str(conn.owner_id)), str(session_id))
        except BankError:
            logger.info("A consent was removed without the service, because there is no key any more")
    common.remove(db, conn)


# --- Transactions ------------------------------------------------------------------------------------------------


def _day(value: Any) -> date | None:
    try:
        return date.fromisoformat(str(value)[:10])
    except ValueError:
        return None


def _text(value: Any, limit: int) -> str | None:
    if isinstance(value, list):
        value = " ".join(str(part) for part in value if part)
    return " ".join(str(value or "").replace("\x00", "").split())[:limit] or None


def _payment_kind(code: Any) -> str | None:
    """Return how money left the account; banks fill the code, the sub-code, the description or none of them."""
    if not isinstance(code, dict):
        return None
    return read_kind([code.get("code"), code.get("sub_code")], [code.get("description")])


def read_transactions(rows: list[dict[str, Any]]) -> tuple[list[Line], int]:
    """Convert booked transactions into lines; also return how many could not be read."""
    lines, unreadable = [], 0
    for row in rows:
        if row.get("status") not in (None, "BOOK"):
            continue
        amount = row.get("transaction_amount") or {}
        value_date = _day(row.get("value_date"))
        booked = _day(row.get("booking_date")) or value_date or _day(row.get("transaction_date"))
        direction = row.get("credit_debit_indicator")
        try:
            cents = int((abs(Decimal(str(amount.get("amount")))) * 100).to_integral_value())
        except (InvalidOperation, ValueError, OverflowError):
            booked = None
        if booked is None or direction not in ("CRDT", "DBIT"):
            unreadable += 1
            continue
        side = "creditor" if direction == "DBIT" else "debtor"
        iban = "".join(str((row.get(f"{side}_account") or {}).get("iban") or "").split()).upper()
        lines.append(
            Line(
                booking_date=booked,
                value_date=value_date,
                amount_cents=-cents if direction == "DBIT" else cents,
                currency=(_text(amount.get("currency"), 3) or "EUR").upper(),
                counterparty=_text((row.get(side) or {}).get("name"), 300),
                reference=_text(row.get("remittance_information"), 2000) or _text(row.get("note"), 2000),
                counterparty_iban=iban or None,
                payment_kind=_payment_kind(row.get("bank_transaction_code")) if direction == "DBIT" else None,
            )
        )
    return lines, unreadable


def fetch(db: Session, conn: BankConnection) -> dict[str, int]:
    """Fetch new lines of every account of a consent. Idempotent. Raises :class:`BankError`."""
    common.claim(db, conn, BUSY_SECONDS)
    counts = {"new": 0, "unreadable": 0, "accounts": 0}
    error: BankError | None = None
    try:
        until = cast(datetime | None, conn.consent_until)
        if until is not None and (until if until.tzinfo else until.replace(tzinfo=timezone.utc)) < datetime.now(
            timezone.utc
        ):
            raise BankError("consent_expired")
        client = client_for(db, str(conn.owner_id))
        today = date.today()
        for item in common.unseal(conn.state_encrypted).get("accounts") or []:
            account = db.get(FinancialAccount, item["account_id"])
            if account is None or account.owner_id != conn.owner_id or account.status == "ignored":
                continue
            known = cast(date | None, account.lines_fetched_until)
            first = date(today.year - FIRST_YEARS, 1, 1)
            begin = max(first, known - timedelta(days=common.OVERLAP_DAYS)) if known else first
            db.commit()  # no open transaction while the service answers
            try:
                lines, unreadable = read_transactions(client.transactions(item["uid"], begin, known is None))
            except BankError as exc:
                if exc.code != "service_error":
                    raise
                error = exc  # this account only; the others go on
                continue
            counts["new"] += store_lines(db, account, lines, SOURCE)
            counts["unreadable"] += unreadable
            counts["accounts"] += 1
            account.lines_fetched_until = today
            db.commit()
        conn.last_fetch_at = datetime.now(timezone.utc)
    except BankError as exc:
        db.rollback()
        error = exc
    finally:
        conn.busy_until = None
        conn.last_error = error.code if error else None
        if error is not None and error.code == "consent_expired":
            conn.status = "expired"
        db.commit()
    if counts["new"]:
        common.match_payments.delay(str(conn.owner_id))
    if error is not None:
        raise error
    return counts
