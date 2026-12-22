"""Bank connections over FinTS (#1633): read only, no stored PIN, idempotent lines, approvals, scoping."""

import base64
import io
import json
import logging
from datetime import date, datetime, timedelta, timezone

import pytest
import requests
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.config import settings
from app.models import BankConnection, BankLine, FinancialAccount
from app.services import bank_connections as service
from app.services import fints_client
from app.services.fints_client import ForbiddenOrder
from app.utils.financial_accounts import number_key
from tests.fints_fake_bank import GIRO, PIN, PRODUCT, SAVINGS, SERVER, TAN, FakeBank

API = "/api/bank-connections"
DAY = date.today() - timedelta(days=5)
LOGIN = "anmelde-name-77"


@pytest.fixture(autouse=True)
def _matching(monkeypatch) -> list:
    """New lines start the matching with receipts (#1606); there is no broker in a test."""
    queued: list = []
    monkeypatch.setattr("app.tasks.payment_matching.match_payments.delay", lambda *args: queued.append(args))
    return queued


@pytest.fixture
def bank(monkeypatch) -> FakeBank:
    """A reachable bank and a registered product."""
    fake = FakeBank()
    fake.lines[GIRO] = [
        (DAY, "D12,50", "Stadtwerke", "Abschlag Strom"),
        (DAY, "D3,00", "Baeckerei", "Danke"),
        (DAY, "D3,00", "Baeckerei", "Danke"),
        (DAY, "C1000,00", "Arbeitgeber", "Gehalt"),
    ]
    monkeypatch.setattr(settings, "fints_product_id", PRODUCT)
    monkeypatch.setattr(requests.Session, "post", lambda self, url, data=None, **kw: fake.post(self, url, data, **kw))
    monkeypatch.setattr(fints_client, "is_private_ip", lambda host: False)
    monkeypatch.setattr(service, "bank_list", lambda: {"37040044": ("Testbank", SERVER)})
    return fake


def _login(monkeypatch, user: str) -> None:
    monkeypatch.setattr(settings, "multi_user_enabled", True)
    monkeypatch.setattr("app.auth.get_current_user", lambda request: {"sub": user, "preferred_username": user})
    monkeypatch.setattr("app.api.bank_connections.get_current_owner_id", lambda request: user)
    monkeypatch.setattr("app.api.financial_accounts.get_current_owner_id", lambda request: user)


def _connect(client: TestClient, **changes) -> dict:
    response = client.post(API, json={"bank_code": "370 400 44", "login": LOGIN, "pin": PIN, **changes})
    assert response.status_code == 200, response.text
    return response.json()


def _fetch(client: TestClient, connection_id: int, **more) -> dict:
    response = client.post(f"{API}/{connection_id}/fetch", json={"pin": PIN, **more})
    assert response.status_code == 200, response.text
    return response.json()["step"]


def _approve(client: TestClient, connection_id: int, tan: str | None = None) -> dict:
    response = client.post(f"{API}/{connection_id}/approve", json={"pin": PIN, "tan": tan})
    assert response.status_code == 200, response.text
    return response.json()["step"]


@pytest.mark.unit
class TestFetch:
    def test_connect_stores_accounts_and_lines(self, client: TestClient, db_session: Session, monkeypatch, bank):
        _login(monkeypatch, "alice")
        answer = _connect(client)
        assert answer["step"]["status"] == "done", answer
        assert answer["step"]["new"] == 4
        assert bank.products and set(bank.products) == {PRODUCT}
        account = db_session.query(FinancialAccount).one()
        assert (account.owner_id, account.status, account.number_last4) == ("alice", "confirmed", GIRO[-4:])
        assert account.lines_fetched_until == date.today()
        listed = client.get(f"/api/financial-accounts/{account.id}/lines").json()
        assert listed["month"] == f"{DAY:%Y-%m}"
        amounts = sorted(line["amount_cents"] for line in listed["lines"])
        assert amounts == [-1250, -300, -300, 100000]
        salary = next(line for line in listed["lines"] if line["amount_cents"] == 100000)
        assert (salary["counterparty"], salary["reference"]) == ("Arbeitgeber", "Gehalt")
        assert salary["booking_date"] == DAY.isoformat()

    def test_second_fetch_adds_only_new_lines(self, client: TestClient, db_session: Session, monkeypatch, bank):
        _login(monkeypatch, "alice")
        connection = _connect(client)["connection"]
        assert _fetch(client, connection["id"])["new"] == 0
        bank.lines[GIRO].append((DAY, "D3,00", "Baeckerei", "Danke"))
        assert _fetch(client, connection["id"])["new"] == 1
        assert db_session.query(BankLine).count() == 5

    def test_lines_stored_with_glued_words_are_healed_not_doubled(
        self, client: TestClient, db_session: Session, monkeypatch, bank
    ):
        day = date.today() - timedelta(days=2)
        bank.lines = {GIRO: [(day, "D50,00", "FONDS AG", "WERTPAPIERE?21FONDS WORLD?22WPKNR: A1")] * 2}
        _login(monkeypatch, "alice")
        connection_id = _connect(client)["connection"]["id"]
        rows = db_session.query(BankLine).all()
        assert [r.reference for r in rows] == ["WERTPAPIERE FONDS WORLD WPKNR: A1"] * 2
        for number, row in enumerate(rows):  # as the first version stored them
            row.reference, row.line_hash = "WERTPAPIEREFONDS WORLDWPKNR: A1", f"old{number}"
        db_session.commit()
        assert _fetch(client, connection_id)["new"] == 0
        db_session.expire_all()
        assert [r.reference for r in db_session.query(BankLine)] == ["WERTPAPIERE FONDS WORLD WPKNR: A1"] * 2

    def test_known_account_is_reused_and_ignored_one_is_skipped(
        self, client: TestClient, db_session: Session, monkeypatch, bank
    ):
        bank.accounts.append((SAVINGS, "0000202051", "Tagesgeld", 10))
        bank.lines[SAVINGS] = [(DAY, "C1,00", "Bank", "Zinsen")]
        for number, status in ((GIRO, "suggested"), (SAVINGS, "ignored")):
            key, last4, _ = number_key(number)
            db_session.add(FinancialAccount(owner_id="alice", number_hash=key, number_last4=last4, status=status))
        db_session.commit()
        _login(monkeypatch, "alice")
        assert _connect(client)["step"]["new"] == 4
        rows = {row.number_last4: row.status for row in db_session.query(FinancialAccount)}
        assert rows == {GIRO[-4:]: "confirmed", SAVINGS[-4:]: "ignored"}

    def test_accounts_from_sign_in_when_the_bank_has_no_list(self, client: TestClient, monkeypatch, bank):
        bank.list_accounts = False
        _login(monkeypatch, "alice")
        step = _connect(client)["step"]
        assert step["status"] == "done" and step["new"] == 4

    def test_refused_order_is_not_an_empty_result(self, client: TestClient, db_session: Session, monkeypatch, bank):
        bank.refuse_lines = True
        _login(monkeypatch, "alice")
        step = _connect(client)["step"]
        assert step["status"] == "done"
        assert len(step["failed"]) == 1 and step["fetched"] == []
        assert "9010" in step["replies"][0]
        assert db_session.query(FinancialAccount).one().lines_fetched_until is None

    def test_no_lines_is_fine(self, client: TestClient, monkeypatch, bank):
        bank.lines.clear()
        _login(monkeypatch, "alice")
        step = _connect(client)["step"]
        assert step["status"] == "done" and step["new"] == 0 and len(step["fetched"]) == 1


@pytest.mark.unit
class TestApproval:
    @pytest.mark.parametrize("order", ["HKIDN", "HKSPA", "HKKAZ"])
    def test_app_approval_across_requests(self, client: TestClient, monkeypatch, bank, order):
        bank.tan_for = {order}
        _login(monkeypatch, "alice")
        answer = _connect(client)
        step, connection_id = answer["step"], answer["connection"]["id"]
        assert step["status"] == "approve" and step["decoupled"] is True and step["auto_poll"] is True
        assert (step["wait_first"], step["wait_next"]) == (3, 2)
        assert "<" not in step["text"] and "freigeben" in step["text"]
        waiting = _approve(client, connection_id)
        assert waiting["status"] == "approve" and waiting["waiting"] is True
        bank.approved = True
        done = _approve(client, connection_id)
        assert done["status"] == "done" and done["new"] == 4, done

    @pytest.mark.parametrize("order", ["HKIDN", "HKSPA", "HKKAZ"])
    def test_tan(self, client: TestClient, monkeypatch, bank, order):
        bank.methods, bank.tan_for = ["942"], {order}
        _login(monkeypatch, "alice")
        answer = _connect(client)
        assert answer["step"]["status"] == "approve" and answer["step"]["decoupled"] is False
        connection_id = answer["connection"]["id"]
        assert _approve(client, connection_id)["waiting"] is True  # no TAN typed: nothing is sent
        assert _approve(client, connection_id, TAN)["new"] == 4

    def test_wrong_tan_ends_the_step(self, client: TestClient, monkeypatch, bank):
        bank.methods, bank.tan_for = ["942"], {"HKIDN"}
        _login(monkeypatch, "alice")
        connection_id = _connect(client)["connection"]["id"]
        step = _approve(client, connection_id, "000000")
        assert (step["status"], step["code"]) == ("error", "tan_rejected")
        assert _approve(client, connection_id, TAN)["code"] == "approval_expired"

    def test_expired_approval(self, client: TestClient, monkeypatch, bank):
        bank.tan_for = {"HKKAZ"}
        _login(monkeypatch, "alice")
        connection_id = _connect(client)["connection"]["id"]
        monkeypatch.setattr(service, "_expired", lambda pending: True)
        assert _approve(client, connection_id)["code"] == "approval_expired"

    def test_choice_of_method(self, client: TestClient, monkeypatch, bank):
        bank.methods = ["922", "942"]
        _login(monkeypatch, "alice")
        answer = _connect(client)
        assert answer["step"]["status"] == "choose_method"
        assert [o["value"] for o in answer["step"]["options"]] == ["922", "942"]
        connection_id = answer["connection"]["id"]
        assert _fetch(client, connection_id, method="nonsense")["status"] == "choose_method"
        assert _fetch(client, connection_id, method="942")["status"] == "done"
        assert _fetch(client, connection_id)["status"] == "done"  # not asked again


@pytest.mark.unit
class TestErrors:
    def test_unregistered_product_is_explained_and_kept(self, client: TestClient, monkeypatch, bank):
        bank.unknown_product = True
        _login(monkeypatch, "alice")
        answer = _connect(client)
        assert answer["step"]["code"] == "product_not_registered"
        assert answer["connection"]["status"] == "waiting_bank"
        bank.unknown_product = False
        assert _fetch(client, answer["connection"]["id"])["status"] == "done"
        assert client.get(API).json()["connections"][0]["status"] == "active"

    def test_reason_survives_a_bank_that_hangs_up(self, client: TestClient, monkeypatch, bank):
        """DKB answers 9078 and then refuses the end of the dialog with HTTP 400."""
        bank.unknown_product = bank.hangs_up = True
        _login(monkeypatch, "alice")
        answer = _connect(client)
        assert answer["step"]["code"] == "product_not_registered"
        assert answer["connection"]["status"] == "waiting_bank"

    def test_wrong_pin_is_named_when_the_bank_hangs_up(self, client: TestClient, monkeypatch, bank):
        """Otherwise the person tries the wrong PIN again until the bank locks the sign-in."""
        bank.hangs_up = True
        _login(monkeypatch, "alice")
        assert _connect(client, pin="falsch")["step"]["code"] == "pin_rejected"

    def test_wrong_pin_leaves_nothing_behind(self, client: TestClient, db_session: Session, monkeypatch, bank):
        _login(monkeypatch, "alice")
        answer = _connect(client, pin="falsch")
        assert answer["connection"] is None and answer["step"]["code"] == "pin_rejected"
        assert db_session.query(BankConnection).count() == 0
        assert len([raw for raw in bank.raw if b"falsch" in raw]) == 1  # one wrong attempt, not three

    def test_locked_access(self, client: TestClient, monkeypatch, bank):
        bank.locked = True
        _login(monkeypatch, "alice")
        assert _connect(client)["step"]["code"] == "locked"

    def test_unreachable_bank(self, client: TestClient, monkeypatch, bank):
        def fail(*_args, **_kwargs):
            raise requests.ConnectionError("no route")

        monkeypatch.setattr(requests.Session, "post", fail)
        _login(monkeypatch, "alice")
        assert _connect(client)["step"]["code"] == "unreachable"

    def test_redirect_is_not_followed(self, client: TestClient, monkeypatch, bank):
        response = requests.Response()
        response.status_code = 302
        response.raw = io.BytesIO(b"")
        response.headers["Location"] = "http://169.254.169.254/"
        monkeypatch.setattr(requests.Session, "post", lambda *a, **k: response)
        _login(monkeypatch, "alice")
        assert _connect(client)["step"]["code"] == "unreachable"

    def test_two_requests_at_once(self, client: TestClient, db_session: Session, monkeypatch, bank):
        _login(monkeypatch, "alice")
        connection_id = _connect(client)["connection"]["id"]
        row = db_session.get(BankConnection, connection_id)
        row.busy_until = datetime.now(timezone.utc) + timedelta(seconds=30)
        db_session.commit()
        response = client.post(f"{API}/{connection_id}/fetch", json={"pin": PIN})
        assert (response.status_code, response.json()["detail"]) == (409, "busy")


@pytest.mark.unit
class TestSecrets:
    def test_pin_is_neither_stored_nor_logged_nor_returned(
        self, client: TestClient, db_session: Session, monkeypatch, bank, caplog
    ):
        bank.methods, bank.tan_for = ["942"], {"HKKAZ"}
        caplog.set_level(logging.DEBUG)
        _login(monkeypatch, "alice")
        response = client.post(API, json={"bank_code": GIRO, "login": LOGIN, "pin": PIN})
        row = db_session.query(BankConnection).one()
        assert row.login_encrypted.startswith("enc:") and row.state_encrypted.startswith("enc:")
        state = service._unseal(row.state_encrypted)
        assert state["pending"]["stage"] == "lines"
        connection_id = row.id
        _approve(client, connection_id, TAN)
        db_session.expire_all()
        after = service._unseal(db_session.get(BankConnection, connection_id).state_encrypted)
        for data in (state, after):
            blobs = [json.dumps(data).encode(), base64.b64decode(data["client"])]
            if "pending" in data:
                blobs.append(base64.b64decode(data["pending"]["dialog"]["need"]))
            for blob in blobs:
                assert PIN.encode() not in blob and TAN.encode() not in blob
        assert any(PIN.encode() in raw for raw in bank.raw)  # it did reach the bank
        for secret in (PIN, PRODUCT, LOGIN, GIRO):
            assert secret not in caplog.text
            assert secret not in response.text

    def test_nothing_is_saved_without_encryption(self, client: TestClient, db_session: Session, monkeypatch, bank):
        monkeypatch.setattr(service, "encrypt_value", lambda value: value)
        _login(monkeypatch, "alice")
        response = client.post(API, json={"bank_code": "37040044", "login": LOGIN, "pin": PIN})
        assert (response.status_code, response.json()["detail"]) == (422, "encryption_missing")
        assert db_session.query(BankConnection).count() == 0
        assert bank.raw == []

    def test_validation_error_does_not_echo_the_pin(self, client: TestClient, monkeypatch, bank):
        _login(monkeypatch, "alice")
        long_pin = "9" * 80
        response = client.post(API, json={"bank_code": "37040044", "login": LOGIN, "pin": long_pin})
        assert response.status_code == 422
        assert long_pin not in response.text
        response = client.post(API, json={"bank_code": "37040044", "pin": PIN})  # sign-in name missing
        assert response.status_code == 422
        assert PIN not in response.text


@pytest.mark.unit
class TestReadOnly:
    def test_only_reading_orders_were_sent(self, client: TestClient, monkeypatch, bank):
        _login(monkeypatch, "alice")
        _connect(client)
        assert set(bank.orders) <= {"HKIDN", "HKVVB", "HKSYN", "HKTAN", "HKEND", "HKSPA", "HKKAZ"}

    @pytest.mark.parametrize("order", ["HKCCS1", "HKCCM1", "HKDSE1", "HKIPZ1"])
    def test_a_transfer_is_never_sent(self, bank, order):
        from fints.segments import debit, transfer

        segment = getattr(transfer, order, None) or getattr(debit, order)
        client = fints_client.ReadOnlyClient(
            bank_code="37040044", login=LOGIN, customer_id=None, pin=PIN, server=SERVER, product_id=PRODUCT
        )
        dialog = client._new_dialog()
        dialog.open = True
        bank.raw.clear()
        with pytest.raises(ForbiddenOrder):
            dialog.send(segment())
        assert bank.raw == []

    def test_the_library_transfer_method_is_blocked(self, bank):
        from fints.models import SEPAAccount

        client = fints_client.ReadOnlyClient(
            bank_code="37040044", login=LOGIN, customer_id=None, pin=PIN, server=SERVER, product_id=PRODUCT
        )
        account = SEPAAccount(GIRO, "COBADEFFXXX", "0532013000", "", "37040044")
        with pytest.raises(Exception):  # noqa: B017 - any refusal is fine, sending is not
            client.simple_sepa_transfer(account, SAVINGS, "X", "Y", 1, "Z", "W")
        assert not {"HKCCS", "HKIPZ"} & set(bank.orders)


@pytest.mark.unit
class TestScoping:
    def test_other_users_see_and_reach_nothing(self, client: TestClient, db_session: Session, monkeypatch, bank):
        _login(monkeypatch, "alice")
        connection = _connect(client)["connection"]
        account_id = connection["accounts"][0]["id"]
        # bob is in the same Tribe or in another one: lines belong to the person, a Tribe opens nothing.
        _login(monkeypatch, "bob")
        assert client.get(API).json() == {"connections": []}
        assert client.get(f"/api/financial-accounts/{account_id}/lines").status_code == 404
        assert client.post(f"{API}/{connection['id']}/fetch", json={"pin": PIN}).status_code == 404
        assert client.post(f"{API}/{connection['id']}/approve", json={"pin": PIN}).status_code == 404
        assert client.delete(f"{API}/{connection['id']}").status_code == 404
        assert db_session.query(BankConnection).count() == 1

    def test_same_bank_account_of_two_people(self, client: TestClient, db_session: Session, monkeypatch, bank):
        for user in ("alice", "bob"):
            _login(monkeypatch, user)
            assert _connect(client)["step"]["new"] == 4
        assert db_session.query(FinancialAccount).count() == 2

    def test_remove_keeps_the_lines(self, client: TestClient, db_session: Session, monkeypatch, bank):
        _login(monkeypatch, "alice")
        connection = _connect(client)["connection"]
        assert client.delete(f"{API}/{connection['id']}").status_code == 204
        assert db_session.query(BankConnection).count() == 0
        assert db_session.query(BankLine).count() == 4
        assert db_session.query(FinancialAccount).one().bank_connection_id is None

    def test_everything_is_off_without_a_product_number(self, client: TestClient, monkeypatch, bank):
        monkeypatch.setattr(settings, "fints_product_id", None)
        _login(monkeypatch, "alice")
        assert client.get(API).status_code == 404
        assert client.post(API, json={"bank_code": "1", "login": "a", "pin": "b"}).status_code == 404
        assert "bankConnections()" not in client.get("/account/financial-accounts").text

    def test_page_shows_the_card(self, client: TestClient, monkeypatch, bank):
        _login(monkeypatch, "alice")
        page = client.get("/account/financial-accounts")
        assert page.status_code == 200
        assert "bankConnections()" in page.text
        assert PRODUCT not in page.text


@pytest.mark.unit
class TestBankList:
    def test_built_in_list_is_usable(self):
        banks = service.bank_list()
        assert len(banks) >= 10
        for code, (name, url) in banks.items():
            assert len(code) == 8 and code.isdigit() and name and url.startswith("https://")

    def test_operator_list(self, monkeypatch, tmp_path):
        path = tmp_path / "list.csv"
        path.write_text(
            "BLZ;Institut;PIN/TAN-Zugang URL\n11111111;Bank für Tests;https://a.example/x\n2;Kaputt;https://b.example\n"
            "33333333;Ohne TLS;http://c.example\n",
            encoding="cp1252",
        )
        monkeypatch.setattr(settings, "fints_bank_list_path", str(path))
        banks = service.bank_list()
        assert banks["11111111"] == ("Bank für Tests", "https://a.example/x")
        assert "33333333" not in banks

    def test_missing_operator_list_is_not_fatal(self, monkeypatch):
        monkeypatch.setattr(settings, "fints_bank_list_path", "/does/not/exist.csv")
        assert service.bank_list()

    @pytest.mark.parametrize(
        ("typed", "code"),
        [("370 400 44", "37040044"), (GIRO, "37040044"), ("FR7630006000011234567890189", None), ("12", None)],
    )
    def test_bank_code(self, typed, code):
        assert service.bank_code_of(typed) == code

    @pytest.mark.parametrize(
        ("url", "problem"),
        [
            ("http://bank.example/", "server_invalid"),
            ("https://user:pw@bank.example/", "server_invalid"),
            ("https://bank.example:8443/", "server_invalid"),
            ("https://127.0.0.1/", "server_blocked"),
            ("https://169.254.169.254/latest", "server_blocked"),
            ("https://10.0.0.5/", "server_blocked"),
        ],
    )
    def test_unsafe_servers(self, url, problem):
        assert fints_client.server_url_problem(url) == problem

    def test_private_server_is_checked_again_when_connecting(self, monkeypatch, bank):
        client = fints_client.ReadOnlyClient(
            bank_code="37040044", login=LOGIN, customer_id=None, pin=PIN, server=SERVER, product_id=PRODUCT
        )
        monkeypatch.setattr(fints_client, "is_private_ip", lambda host: True)
        with pytest.raises(Exception) as caught:  # noqa: B017 - the library wraps it
            client.fetch_tan_mechanisms()
        assert fints_client.classify(client, caught.value).code == "server_blocked"
        assert bank.raw == []

    def test_unknown_bank_needs_a_server(self, client: TestClient, monkeypatch, bank):
        _login(monkeypatch, "alice")
        assert client.get(f"{API}/bank?code=99999999").json()["known"] is False
        assert client.get(f"{API}/bank?code=abc").status_code == 422
        response = client.post(API, json={"bank_code": "99999999", "login": LOGIN, "pin": PIN})
        assert response.json()["detail"] == "server_needed"


@pytest.mark.unit
class TestTexts:
    @pytest.mark.parametrize(
        ("parts", "text"),
        [
            ("?20WERTPAPIERE?21FONDS WORLD?22REF. 1", "WERTPAPIERE FONDS WORLD REF. 1"),
            # A full part was cut by the bank, also inside a word.
            ("?20SVWZ+Rechnung 26-1234 Kunde?21nnummer 77", "Rechnung 26-1234 Kundennummer 77"),
            ("?20EREF+ABC-1?21SVWZ+Miete Januar", "Miete Januar"),
        ],
    )
    def test_purpose_parts(self, parts, text):
        from app.services.fints_client import parse_mt940, read_lines

        raw = f"\r\n:20:X\r\n:25:1/2\r\n:28C:0\r\n:60F:C260101EUR1,00\r\n:61:2601020102D3,00NMSCNONREF\r\n:86:166?00X{parts}?32MAX?33MUSTER\r\n:62F:C260101EUR1,00\r\n-"
        (line,) = read_lines(parse_mt940(raw)).items
        assert (line.reference, line.counterparty) == (text, "MAX MUSTER")

    @pytest.mark.parametrize(
        ("number", "name", "kind"),
        [
            (1, "Tagesgeld PLUS", "savings"),
            (1, "Girokonto", "current"),
            (None, "Sparkassenkonto", "current"),
            (30, "Spardepot", "depot"),
        ],
    )
    def test_kind_of_account(self, number, name, kind):
        from app.services.bank_connections import _kind

        assert _kind(number, name) == kind
