"""Bank accounts through Enable Banking (#1633) against a mocked service: consent, lines, keys, scoping."""

import base64
import io
import json
import logging
import re
from datetime import date, datetime, timedelta, timezone
from urllib.parse import urlsplit

import pytest
import requests
from cryptography.hazmat.primitives.asymmetric import ec, rsa
from cryptography.hazmat.primitives.serialization import Encoding, NoEncryption, PrivateFormat
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.config import settings
from app.models import BankConnection, BankLine, BankServiceKey, FinancialAccount
from app.services import enable_banking as service
from app.services.fints_client import BankError
from app.tasks import bank_consents as tasks

API = "/api/bank-consents"
APP_ID = "0a1b2c3d-1111-2222-3333-444455556666"
IBAN, OTHER_IBAN = "DE89370400440532013000", "DE02120300000000202051"
DAY = date.today() - timedelta(days=4)


def _pem(key) -> str:
    return key.private_bytes(Encoding.PEM, PrivateFormat.PKCS8, NoEncryption()).decode()


KEY = _pem(rsa.generate_private_key(public_exponent=65537, key_size=2048))


def _row(amount: str, name: str, text: str, direction: str = "DBIT", status: str = "BOOK", **more) -> dict:
    side = "creditor" if direction == "DBIT" else "debtor"
    return {
        "transaction_amount": {"currency": "EUR", "amount": amount},
        "credit_debit_indicator": direction,
        "status": status,
        "booking_date": DAY.isoformat(),
        side: {"name": name},
        f"{side}_account": {"iban": OTHER_IBAN},
        "remittance_information": [text],
        **more,
    }


class FakeService:
    """Answers like api.enablebanking.com."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str, dict, dict | None]] = []
        self.tokens: list[str] = []
        self.active = True
        self.fail: dict[str, tuple[int, str]] = {}  # part of a path: status and error code
        self.pages = [
            [
                _row("12.50", "Stadtwerke", "Abschlag"),
                _row("3.00", "Baecker", "Danke"),
                _row("3.00", "Baecker", "Danke"),
            ],
            [_row("1000", "Arbeitgeber", "Gehalt", "CRDT"), _row("9.99", "Offen", "vorgemerkt", status="PDNG")],
        ]
        self.accounts = [
            {
                "uid": "uid-giro-1",
                "account_id": {"iban": IBAN},
                "cash_account_type": "CACC",
                "identification_hash": "hash-giro",
                "product": "Girokonto",
            },
            {
                "uid": "uid-card-1",
                "account_id": {"other": {"identification": "XXXXXXXXXXXX4242", "scheme_name": "CPAN"}},
                "cash_account_type": "CARD",
                "identification_hash": "hash-card",
                "name": "Visa",
            },
        ]

    def request(self, method: str, url: str, params=None, json=None, headers=None, **kwargs) -> requests.Response:  # noqa: A002
        parts = urlsplit(url)
        assert (parts.scheme, parts.netloc) == ("https", service.HOST)
        assert kwargs["allow_redirects"] is False and kwargs["timeout"]
        self.tokens.append(headers["Authorization"].removeprefix("Bearer "))
        self.calls.append((method, parts.path, dict(params or {}), json))
        for part, (status, code) in self.fail.items():
            if part in parts.path:
                return self._reply(status, {"code": status, "message": f"secret {IBAN}", "error": code})
        return self._reply(200, self._answer(method, parts.path, params or {}, json or {}))

    @staticmethod
    def _reply(status: int, data: dict) -> requests.Response:
        response = requests.Response()
        response.status_code, response.raw = status, io.BytesIO(json.dumps(data).encode())
        return response

    def _answer(self, method: str, path: str, params: dict, body: dict) -> dict:
        if path == "/application":
            return {"active": self.active, "redirect_urls": ["https://docs.example.org/account/financial-accounts"]}
        if path == "/aspsps":
            return {
                "aspsps": [
                    {"name": "Testbank", "psu_types": ["personal", "business"], "maximum_consent_validity": 7776000},
                    {"name": "Andere Bank", "psu_types": ["personal"]},
                ]
            }
        if path == "/auth":
            return {"url": "https://tilisy.enablebanking.com/welcome?sessionid=1"}
        if path == "/sessions":
            until = datetime.now(timezone.utc) + timedelta(days=90)
            return {
                "session_id": f"sess-{len(self.calls)}",
                "accounts": self.accounts,
                "access": {"valid_until": until.isoformat()},
            }
        if method == "DELETE":
            return {"message": "OK"}
        if "uid-card" in path:
            return {"transactions": [_row("20.00", "Laden", "Einkauf")], "continuation_key": None}
        page = int(params.get("continuation_key") or 0)
        following = str(page + 1) if page + 1 < len(self.pages) else None
        return {"transactions": self.pages[page], "continuation_key": following}


@pytest.fixture
def eb(monkeypatch) -> FakeService:
    fake = FakeService()
    fake.queued = []
    monkeypatch.setattr(settings, "enable_banking_enabled", True)
    monkeypatch.setattr(settings, "enable_banking_application_id", APP_ID)
    monkeypatch.setattr(settings, "enable_banking_private_key", KEY)
    monkeypatch.setattr(settings, "public_base_url", "https://docs.example.org")
    monkeypatch.setattr(requests, "request", fake.request)
    monkeypatch.setattr(service, "is_private_ip", lambda host: False)
    monkeypatch.setattr(tasks.fetch_bank_consent, "delay", fake.queued.append)
    monkeypatch.setattr("app.tasks.payment_matching.match_payments.delay", lambda *args: None)
    return fake


def _login(monkeypatch, user: str) -> None:
    monkeypatch.setattr(settings, "multi_user_enabled", True)
    monkeypatch.setattr("app.auth.get_current_user", lambda request: {"sub": user, "preferred_username": user})
    monkeypatch.setattr("app.api.bank_connections.get_current_owner_id", lambda request: user)


def _start(client: TestClient, eb: FakeService, bank: str = "Testbank") -> str:
    response = client.post(API, json={"bank": bank})
    assert response.status_code == 200, response.text
    assert response.json()["url"].startswith("https://")
    return next(call[3]["state"] for call in reversed(eb.calls) if call[1] == "/auth")


def _connect(client: TestClient, eb: FakeService) -> dict:
    response = client.post(f"{API}/finish", json={"code": "code-1", "state": _start(client, eb)})
    assert response.status_code == 200, response.text
    return response.json()


def _fetch(db: Session, connection_id: int) -> dict:
    db.expire_all()
    return service.fetch(db, db.get(BankConnection, connection_id))


@pytest.mark.unit
class TestConsent:
    def test_lines_arrive_once(self, client: TestClient, db_session: Session, monkeypatch, eb):
        _login(monkeypatch, "alice")
        connection = _connect(client, eb)
        assert eb.queued == [connection["id"]]
        assert connection["consent_until"] and connection["status"] == "active"
        assert [row["name"] for row in connection["accounts"]] == ["Girokonto", "Visa"]
        assert _fetch(db_session, connection["id"])["new"] == 5  # the pending one is left out
        first = [call for call in eb.calls if "uid-giro" in call[1]]
        assert first[0][2]["strategy"] == "longest" and first[0][2]["date_from"] == f"{date.today().year - 1}-01-01"
        assert first[1][2]["continuation_key"] == "1"
        rows = db_session.query(BankLine).order_by(BankLine.id).all()
        assert [row.amount_cents for row in rows] == [-1250, -300, -300, 100000, -2000]
        assert (rows[0].counterparty, rows[0].reference, rows[0].source) == ("Stadtwerke", "Abschlag", "eb")
        assert rows[0].counterparty_key and OTHER_IBAN not in rows[0].counterparty_key
        assert _fetch(db_session, connection["id"])["new"] == 0
        again = [call for call in eb.calls if "uid-giro" in call[1]][-1]
        assert "strategy" not in again[2]
        assert again[2]["date_from"] == (date.today() - timedelta(days=10)).isoformat()

    def test_request_for_the_consent(self, client: TestClient, monkeypatch, eb):
        _login(monkeypatch, "alice")
        _start(client, eb)
        body = next(call[3] for call in eb.calls if call[1] == "/auth")
        assert body["redirect_url"] == "https://docs.example.org/account/financial-accounts"
        assert body["aspsp"] == {"name": "Testbank", "country": "DE"} and body["psu_type"] == "personal"
        left = datetime.fromisoformat(body["access"]["valid_until"]) - datetime.now(timezone.utc)
        assert timedelta(days=89) < left < timedelta(days=90)  # the bank's own limit
        header = json.loads(base64.urlsafe_b64decode(eb.tokens[-1].split(".")[0] + "=="))
        assert header["kid"] == APP_ID and header["alg"] == "RS256"

    def test_state_works_once_and_only_for_the_person(self, client: TestClient, monkeypatch, eb):
        _login(monkeypatch, "alice")
        state = _start(client, eb)
        _login(monkeypatch, "bob")
        foreign = client.post(f"{API}/finish", json={"code": "c", "state": state})
        assert (foreign.status_code, foreign.json()["detail"]) == (422, "consent_unknown")
        _login(monkeypatch, "alice")
        assert client.post(f"{API}/finish", json={"code": "c", "state": state}).status_code == 200
        assert client.post(f"{API}/finish", json={"code": "c", "state": state}).status_code == 422
        assert len([call for call in eb.calls if call[1] == "/sessions"]) == 1

    def test_renewal_keeps_the_accounts_and_ends_the_old_consent(
        self, client: TestClient, db_session: Session, monkeypatch, eb
    ):
        _login(monkeypatch, "alice")
        first = _connect(client, eb)
        _fetch(db_session, first["id"])
        eb.accounts[0]["uid"], eb.accounts[1]["uid"] = "uid-giro-2", "uid-card-2"  # new with every consent
        second = _connect(client, eb)
        assert second["id"] == first["id"]
        assert [row["id"] for row in second["accounts"]] == [row["id"] for row in first["accounts"]]
        assert any(call[0] == "DELETE" and call[1].startswith("/sessions/sess-") for call in eb.calls)
        assert _fetch(db_session, first["id"])["new"] == 0
        assert any("uid-giro-2" in call[1] for call in eb.calls)

    def test_known_accounts_are_reused(self, client: TestClient, db_session: Session, monkeypatch, eb):
        _login(monkeypatch, "alice")
        db_session.add(FinancialAccount(owner_id="alice", kind="credit_card", number_last4="4242", number_hash="x"))
        db_session.commit()
        _connect(client, eb)
        assert db_session.query(FinancialAccount).filter(FinancialAccount.kind == "credit_card").count() == 1

    def test_ended_consent(self, client: TestClient, db_session: Session, monkeypatch, eb):
        _login(monkeypatch, "alice")
        connection = _connect(client, eb)
        eb.fail = {"/transactions": (401, "EXPIRED_SESSION")}
        with pytest.raises(BankError):
            _fetch(db_session, connection["id"])
        listed = client.get(API).json()["connections"][0]
        assert (listed["status"], listed["last_error"]) == ("expired", "consent_expired")
        assert client.post(f"{API}/{connection['id']}/fetch").status_code == 422

    def test_date_of_the_consent_has_passed(self, client: TestClient, db_session: Session, monkeypatch, eb):
        _login(monkeypatch, "alice")
        connection = _connect(client, eb)
        db_session.get(BankConnection, connection["id"]).consent_until = datetime.now(timezone.utc) - timedelta(days=1)
        db_session.commit()
        before = len(eb.calls)
        with pytest.raises(BankError):
            _fetch(db_session, connection["id"])
        assert len(eb.calls) == before

    def test_one_broken_account_does_not_stop_the_other(self, client: TestClient, db_session: Session, monkeypatch, eb):
        _login(monkeypatch, "alice")
        connection = _connect(client, eb)
        eb.fail = {"uid-giro": (500, "ASPSP_ERROR")}
        with pytest.raises(BankError, match="service_error"):
            _fetch(db_session, connection["id"])
        assert db_session.query(BankLine).count() == 1
        eb.fail = {"uid-giro": (429, "ASPSP_RATE_LIMIT_EXCEEDED")}
        with pytest.raises(BankError, match="service_limit"):
            _fetch(db_session, connection["id"])
        row = db_session.get(BankConnection, connection["id"])
        assert (row.status, row.busy_until) == ("active", None)

    def test_remove(self, client: TestClient, db_session: Session, monkeypatch, eb):
        _login(monkeypatch, "alice")
        connection = _connect(client, eb)
        _fetch(db_session, connection["id"])
        assert client.delete(f"{API}/{connection['id']}").status_code == 204
        assert eb.calls[-1][0] == "DELETE"
        assert db_session.query(BankConnection).count() == 0
        assert db_session.query(BankLine).count() == 5

    def test_unreadable_rows_are_counted(self):
        rows = [
            _row("x", "a", "b"),
            _row("1.00", "a", "b", booking_date=None),
            _row("1.00", "a", "b", "??"),
            _row("1", "a", "b"),
        ]
        lines, unreadable = service.read_transactions(rows)
        assert (len(lines), unreadable) == (1, 3)


@pytest.mark.unit
class TestTasks:
    def test_daily_run(self, client: TestClient, db_session: Session, monkeypatch, eb):
        _login(monkeypatch, "alice")
        connection = _connect(client, eb)
        _start(client, eb, "Andere Bank")  # never finished
        eb.queued.clear()

        class Same:
            def __enter__(self):
                return db_session

            def __exit__(self, *_):
                return None

        monkeypatch.setattr(tasks, "SessionLocal", Same)
        assert tasks.fetch_all_bank_consents() == 1
        assert eb.queued == [connection["id"]]
        assert tasks.fetch_bank_consent(connection["id"])["new"] == 5
        monkeypatch.setattr(settings, "enable_banking_enabled", False)
        assert tasks.fetch_all_bank_consents() == 0
        assert tasks.fetch_bank_consent(connection["id"]) == {"status": "off"}


@pytest.mark.unit
class TestKeys:
    def test_own_key(self, client: TestClient, db_session: Session, monkeypatch, eb, caplog):
        caplog.set_level(logging.DEBUG)
        monkeypatch.setattr(settings, "enable_banking_application_id", None)
        _login(monkeypatch, "alice")
        assert client.get(API).json()["key"] is None
        assert client.get(f"{API}/banks").json()["detail"] == "key_missing"
        answer = client.put(f"{API}/key", json={"application_id": APP_ID, "private_key": KEY})
        assert answer.json() == {"active": True, "redirect_known": True}
        row = db_session.query(BankServiceKey).one()
        assert row.application_encrypted.startswith("enc:") and row.private_key_encrypted.startswith("enc:")
        assert client.get(API).json()["key"] == "own"
        assert [bank["name"] for bank in client.get(f"{API}/banks").json()["banks"]] == ["Andere Bank", "Testbank"]
        connection = _connect(client, eb)
        _fetch(db_session, connection["id"])
        stored = db_session.query(BankConnection).one()
        assert stored.login_encrypted.startswith("enc:") and stored.state_encrypted.startswith("enc:")
        secret = KEY.splitlines()[3]
        listed = client.get(API).text
        for text in (secret, IBAN, "code-1", "sess-", "uid-giro", *eb.tokens):
            assert text not in caplog.text and text not in listed
        _login(monkeypatch, "bob")  # a key belongs to one person
        assert client.get(API).json()["key"] is None
        assert client.delete(f"{API}/key").status_code == 204
        assert db_session.query(BankServiceKey).count() == 1

    def test_wrong_keys(self, client: TestClient, db_session: Session, monkeypatch, eb):
        _login(monkeypatch, "alice")
        curve = _pem(ec.generate_private_key(ec.SECP256R1()))
        for key in ("x" * 200, curve):
            response = client.put(f"{API}/key", json={"application_id": APP_ID, "private_key": key})
            assert (response.status_code, response.json()["detail"]) == (422, "key_invalid")
        eb.fail = {"/application": (401, "UNAUTHORIZED")}
        response = client.put(f"{API}/key", json={"application_id": APP_ID, "private_key": KEY})
        assert response.json()["detail"] == "key_refused"
        response = client.put(f"{API}/key", json={"application_id": "a b", "private_key": "short-secret"})
        assert response.status_code == 422 and "short-secret" not in response.text
        assert db_session.query(BankServiceKey).count() == 0

    def test_nothing_is_saved_without_encryption(self, client: TestClient, db_session: Session, monkeypatch, eb):
        monkeypatch.setattr(service, "encrypt_value", lambda value: value)
        _login(monkeypatch, "alice")
        response = client.put(f"{API}/key", json={"application_id": APP_ID, "private_key": KEY})
        assert response.json()["detail"] == "encryption_missing"
        assert db_session.query(BankServiceKey).count() == 0


@pytest.mark.unit
class TestLimits:
    @pytest.mark.parametrize(
        ("method", "path"),
        [
            ("POST", "/payments"),
            ("GET", "/payments/1"),
            ("POST", "/payments/1/submit"),
            ("GET", "/accounts/../payments"),
        ],
    )
    def test_payments_never_leave(self, eb, method, path):
        with pytest.raises(RuntimeError):
            service.Client(APP_ID, KEY).request(method, path)
        assert eb.calls == []

    def test_private_address_is_refused(self, monkeypatch, eb):
        monkeypatch.setattr(service, "is_private_ip", lambda host: True)
        with pytest.raises(BankError, match="service_unreachable"):
            service.Client(APP_ID, KEY).request("GET", "/application")
        assert eb.calls == []

    def test_off_by_default(self, client: TestClient, monkeypatch, eb):
        assert type(settings).model_fields["enable_banking_enabled"].default is False
        monkeypatch.setattr(settings, "enable_banking_enabled", False)
        _login(monkeypatch, "alice")
        assert client.get(API).status_code == 404
        assert client.post(API, json={"bank": "Testbank"}).status_code == 404
        assert "bankConsents()" not in client.get("/account/financial-accounts").text
        names = [row["name"] for row in client.get("/api/data-processors").json()["processors"]]
        assert "Enable Banking" not in names

    def test_shown_when_on(self, client: TestClient, monkeypatch, eb):
        _login(monkeypatch, "alice")
        page = client.get("/account/financial-accounts").text
        assert "bankConsents()" in page
        assert not re.search(r">consent\.[a-z_]+<", page)
        names = [row["name"] for row in client.get("/api/data-processors").json()["processors"]]
        assert "Enable Banking" in names

    def test_other_users_reach_nothing(self, client: TestClient, db_session: Session, monkeypatch, eb):
        """Also a member of the same Tribe or of another one: a consent belongs to one person."""
        _login(monkeypatch, "alice")
        connection = _connect(client, eb)
        _login(monkeypatch, "bob")
        assert client.get(API).json()["connections"] == []
        assert client.post(f"{API}/{connection['id']}/fetch").status_code == 404
        assert client.delete(f"{API}/{connection['id']}").status_code == 404
        # and the FinTS routes do not take a consent for one of theirs, not even the owner's own
        monkeypatch.setattr(settings, "fints_product_id", "X")
        _login(monkeypatch, "alice")
        assert client.get("/api/bank-connections").json()["connections"] == []
        assert client.delete(f"/api/bank-connections/{connection['id']}").status_code == 404
        assert db_session.query(BankConnection).count() == 1
