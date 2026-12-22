"""PDF statements over FinTS (#1781) and the PIN a person may choose to keep (#1633)."""

import hashlib
import logging
from datetime import date, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.config import settings
from app.models import BankConnection, FetchedStatement, FileRecord, FinancialAccount, FinancialAccountDocument
from app.tasks.process_document import process_document
from app.utils.financial_accounts import link_statement
from tests.fints_fake_bank import GIRO, PIN, TAN, FakeBank
from tests.test_bank_connections import (  # noqa: F401 - fixtures
    API,
    LOGIN,
    _approve,
    _connect,
    _fetch,
    _login,
    _matching,
    bank,
)

NEW = date.today() - timedelta(days=20)
OLD = date.today() - timedelta(days=500)
FIRST, SECOND = b"%PDF-1.4 first 'file'+:?@", b"%PDF-1.4 second"


@pytest.fixture
def intake(monkeypatch, tmp_path) -> list[dict]:
    """Collect what reaches the normal intake."""
    taken: list[dict] = []
    monkeypatch.setattr(settings, "workdir", str(tmp_path))

    def delay(path: str, **kwargs) -> None:
        taken.append({"data": Path(path).read_bytes(), "path": path, **kwargs})

    monkeypatch.setattr(process_document, "delay", delay)
    return taken


@pytest.fixture
def statements(bank: FakeBank) -> FakeBank:  # noqa: F811
    """A bank with two statements of the last year and an old one."""
    bank.pdf_order = "HKEKP"
    bank.pdfs[GIRO] = [
        (1, OLD.year, OLD, b"%PDF-1.4 old"),
        (2, NEW.year, NEW, FIRST),
        (3, NEW.year, NEW + timedelta(days=5), SECOND),
    ]
    return bank


def _switch_on(client: TestClient, connection: dict, on: bool = True) -> dict:
    account_id = connection["accounts"][0]["id"]
    response = client.patch(f"{API}/{connection['id']}/accounts/{account_id}", json={"fetch_statements": on})
    assert response.status_code == 200, response.text
    return response.json()


@pytest.mark.unit
class TestStatements:
    def test_off_until_switched_on(self, client: TestClient, monkeypatch, statements, intake):
        _login(monkeypatch, "alice")
        connection = _connect(client)["connection"]
        assert connection["offers_statements"] is True
        assert connection["accounts"][0]["fetch_statements"] is False
        _fetch(client, connection["id"])
        assert intake == []
        assert not {"HKKAU", "HKEKP", "HKEKA"} & set(statements.orders)

    @pytest.mark.parametrize("order", ["HKEKP", "HKEKA"])
    @pytest.mark.parametrize("listed", [True, False])
    @pytest.mark.parametrize("wrapped", [True, False])
    def test_taken_in_once(
        self, client: TestClient, db_session: Session, monkeypatch, statements, intake, order, listed, wrapped
    ):
        statements.pdf_order, statements.pdf_list, statements.pdf_wrapped = order, listed, wrapped
        _login(monkeypatch, "alice")
        connection = _connect(client)["connection"]
        assert _switch_on(client, connection)["accounts"][0]["fetch_statements"] is True
        step = _fetch(client, connection["id"])
        # With a list only what is not older than a year is asked for, newest first; without one the bank decides.
        expected = [SECOND, FIRST] if listed else [b"%PDF-1.4 old", FIRST, SECOND]
        assert [taken["data"] for taken in intake] == expected
        assert (step["status"], step["statements"], step["statements_failed"]) == ("done", len(expected), [])
        assert {taken["owner_id"] for taken in intake} == {"alice"}
        assert all(
            taken["original_filename"].endswith(".pdf") and "3000" in taken["original_filename"] for taken in intake
        )
        asked = len(statements.asked_pdfs)
        assert _fetch(client, connection["id"])["statements"] == 0
        assert len(intake) == len(expected)
        if listed:  # known numbers are not even asked for again
            assert len(statements.asked_pdfs) == asked
        assert db_session.query(FetchedStatement).count() == len(expected)

    def test_only_reading_orders(self, client: TestClient, monkeypatch, statements, intake):
        _login(monkeypatch, "alice")
        connection = _connect(client)["connection"]
        _switch_on(client, connection)
        _fetch(client, connection["id"])
        sign_in = {"HKIDN", "HKVVB", "HKSYN", "HKTAN", "HKEND"}
        assert set(statements.orders) <= sign_in | {"HKSPA", "HKKAZ", "HKKAU", "HKEKP"}
        assert b"HKQTG" not in b"".join(statements.raw)  # a statement is never confirmed to the bank

    @pytest.mark.parametrize("order", ["HKKAU", "HKEKP"])
    def test_approval_for_statements(
        self, client: TestClient, db_session: Session, monkeypatch, statements, intake, order
    ):
        _login(monkeypatch, "alice")
        connection = _connect(client)["connection"]
        _switch_on(client, connection)
        statements.methods, statements.tan_for = ["922"], {order}
        step = _fetch(client, connection["id"])
        assert (step["status"], step["waiting"]) == ("approve", False)
        assert _approve(client, connection["id"])["waiting"] is True
        statements.approved = True
        for _ in range(3):
            step = _approve(client, connection["id"])
            if step["status"] == "done":
                break
        assert (step["status"], step["statements"]) == ("done", 2)
        assert [taken["data"] for taken in intake] == [SECOND, FIRST]

    def test_refused_statement_does_not_stop_the_lines(self, client: TestClient, monkeypatch, statements, intake):
        _login(monkeypatch, "alice")
        connection = _connect(client)["connection"]
        _switch_on(client, connection)
        statements.pdf_refused = {3}
        step = _fetch(client, connection["id"])
        account_id = connection["accounts"][0]["id"]
        assert (step["status"], step["fetched"], step["statements_failed"]) == ("done", [account_id], [account_id])
        assert "9210" in step["replies"][0]

    def test_time_runs_out(self, client: TestClient, monkeypatch, statements, intake):
        _login(monkeypatch, "alice")
        connection = _connect(client)["connection"]
        _switch_on(client, connection)
        with monkeypatch.context() as patch:
            patch.setattr("app.services.fints_client.ReadOnlyClient.time_for_a_statement", lambda self: False)
            step = _fetch(client, connection["id"])
        assert (step["statements"], step["statements_left"]) == (0, 2)
        assert _fetch(client, connection["id"])["statements"] == 2

    @pytest.mark.parametrize(("order", "fmt"), [(None, "3"), ("HKEKA", "1")])
    def test_bank_without_pdf_statements(self, client: TestClient, monkeypatch, statements, intake, order, fmt):
        statements.pdf_order, statements.pdf_format = order, fmt
        _login(monkeypatch, "alice")
        connection = _connect(client)["connection"]
        assert connection["offers_statements"] is False
        _switch_on(client, connection)
        step = _fetch(client, connection["id"])
        assert (step["status"], step["statements"], step["statements_failed"]) == ("done", 0, [])

    def test_broken_queue_is_tried_again(
        self, client: TestClient, db_session: Session, monkeypatch, statements, intake
    ):
        _login(monkeypatch, "alice")
        connection = _connect(client)["connection"]
        _switch_on(client, connection)

        def down(*_args, **_kwargs):
            raise ConnectionError("no broker")

        with monkeypatch.context() as patch:
            patch.setattr(process_document, "delay", down)
            assert _fetch(client, connection["id"])["statements"] == 0
        assert db_session.query(FetchedStatement).count() == 0
        assert not list(Path(settings.workdir).glob("statement_*"))
        assert _fetch(client, connection["id"])["statements"] == 2

    def test_document_is_linked_to_the_account(
        self, client: TestClient, db_session: Session, monkeypatch, statements, intake
    ):
        """Also when the text of the statement names no account, and also when the file was uploaded before."""
        _login(monkeypatch, "alice")
        connection = _connect(client)["connection"]
        _switch_on(client, connection)
        uploaded = _document(db_session, "alice", SECOND)
        assert _fetch(client, connection["id"])["statements"] == 1
        fetched = _document(db_session, "alice", FIRST)
        foreign = _document(db_session, "bob", FIRST)
        link_statement(db_session, fetched)
        assert link_statement(db_session, foreign) is None
        db_session.commit()
        links = {row.file_id: row for row in db_session.query(FinancialAccountDocument)}
        assert set(links) == {uploaded.id, fetched.id}
        assert links[fetched.id].account_id == connection["accounts"][0]["id"]
        assert links[fetched.id].statement_month == NEW.strftime("%Y-%m")

    def test_other_users(self, client: TestClient, db_session: Session, monkeypatch, statements):
        _login(monkeypatch, "alice")
        connection = _connect(client)["connection"]
        _login(monkeypatch, "bob")
        other = _connect(client)["connection"]
        account_id = connection["accounts"][0]["id"]
        for path in (f"{API}/{connection['id']}/accounts/{account_id}", f"{API}/{other['id']}/accounts/{account_id}"):
            assert client.patch(path, json={"fetch_statements": True}).status_code == 404
        assert client.delete(f"{API}/{connection['id']}/pin").status_code == 404
        assert db_session.get(FinancialAccount, account_id).fetch_statements is False


def _document(db: Session, owner: str, data: bytes) -> FileRecord:
    record = FileRecord(
        owner_id=owner,
        filehash=hashlib.sha256(data).hexdigest(),
        original_filename="s.pdf",
        local_filename="/tmp/s.pdf",
        file_size=len(data),
        mime_type="application/pdf",
    )
    db.add(record)
    db.commit()
    return record


@pytest.mark.unit
class TestKeptPin:
    def test_not_kept_unless_asked(self, client: TestClient, db_session: Session, monkeypatch, bank):  # noqa: F811
        _login(monkeypatch, "alice")
        connection = _connect(client)["connection"]
        assert connection["pin_kept"] is False
        assert db_session.query(BankConnection).one().pin_encrypted is None
        response = client.post(f"{API}/{connection['id']}/fetch", json={})
        assert (response.status_code, response.json()["detail"]) == (422, "pin_needed")

    def test_kept_encrypted_and_used(
        self,
        client: TestClient,
        db_session: Session,
        monkeypatch,
        bank,  # noqa: F811
        caplog,
    ):
        caplog.set_level(logging.DEBUG)
        bank.methods, bank.tan_for = ["942"], {"HKKAZ"}
        _login(monkeypatch, "alice")
        connection = _connect(client, keep_pin=True)["connection"]
        assert connection["pin_kept"] is True
        stored = db_session.query(BankConnection).one().pin_encrypted
        assert stored.startswith("enc:") and PIN not in stored
        answer = client.post(f"{API}/{connection['id']}/approve", json={"tan": TAN})
        assert answer.json()["step"]["status"] == "done"
        answer = client.post(f"{API}/{connection['id']}/fetch", json={})
        assert answer.json()["step"]["status"] == "approve"
        listed = client.get(API)
        assert listed.json()["pin_storage_allowed"] is True
        for text in (caplog.text, answer.text, listed.text):
            assert PIN not in text and LOGIN not in text

    def test_forget(self, client: TestClient, db_session: Session, monkeypatch, bank):  # noqa: F811
        _login(monkeypatch, "alice")
        connection = _connect(client, keep_pin=True)["connection"]
        assert client.delete(f"{API}/{connection['id']}/pin").status_code == 204
        db_session.expire_all()
        assert db_session.query(BankConnection).one().pin_encrypted is None
        assert client.delete(f"{API}/{connection['id']}").status_code == 204

    def test_refused_pin_is_dropped(self, client: TestClient, db_session: Session, monkeypatch, bank):  # noqa: F811
        """A changed PIN must not be sent again and again: the bank would lock the access."""
        _login(monkeypatch, "alice")
        connection = _connect(client, keep_pin=True)["connection"]
        monkeypatch.setattr("tests.fints_fake_bank.PIN", "changed")
        answer = client.post(f"{API}/{connection['id']}/fetch", json={}).json()
        assert answer["step"]["code"] == "pin_rejected"
        assert answer["connection"]["pin_kept"] is False
        sent = len(bank.raw)
        assert client.post(f"{API}/{connection['id']}/fetch", json={}).status_code == 422
        assert len(bank.raw) == sent

    def test_wrong_pin_is_never_kept(self, client: TestClient, db_session: Session, monkeypatch, bank):  # noqa: F811
        _login(monkeypatch, "alice")
        connection = _connect(client)["connection"]
        assert _fetch(client, connection["id"], pin="falsch", keep_pin=True)["code"] == "pin_rejected"
        db_session.expire_all()
        assert db_session.query(BankConnection).one().pin_encrypted is None

    def test_operator_forbids_it(self, client: TestClient, db_session: Session, monkeypatch, bank):  # noqa: F811
        _login(monkeypatch, "alice")
        connection = _connect(client, keep_pin=True)["connection"]
        monkeypatch.setattr(settings, "bank_pin_storage_allowed", False)
        assert client.post(f"{API}/{connection['id']}/fetch", json={}).status_code == 422
        db_session.expire_all()
        assert db_session.query(BankConnection).one().pin_encrypted is None
        _fetch(client, connection["id"], keep_pin=True)
        db_session.expire_all()
        assert db_session.query(BankConnection).one().pin_encrypted is None
        assert client.get(API).json()["pin_storage_allowed"] is False
