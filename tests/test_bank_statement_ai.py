"""Reading one bank statement with AI after a click (#1804): proof, no call without a click, scoping."""

import json
from datetime import date, datetime, timedelta, timezone
from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.config import settings
from app.models import BankLine, FinancialAccountDocument, TribeMembership, UserProfile
from app.tasks.bank_statements import read_bank_statement, read_bank_statement_with_ai
from app.utils.bank_statement_ai import MAX_TEXT_CHARS, read_answer
from app.utils.bank_statement_pdf import read_text
from app.utils.tribe_scope import ensure_document_scope
from tests.test_bank_import import DKB_PDF, GIRO, SAVINGS, _account, _login, _pdf, _record

# A layout without the words and the row form that the rules look for.
SCAN = f"""Bank Musterstadt   Konto {GIRO}   vom 01.11.2026 bis 30.11.2026
Guthaben zu Beginn 100,00
Am 05.11. ging an Druckerei Blau, Rechnung 77, ein Betrag von 49,90 ab
Am 07.11. kam von Kunde GmbH ein Betrag von 1.000,00 an
Guthaben zum Schluss 1.050,10
"""


def _answer(**changes) -> str:
    account = {
        "iban": GIRO,
        "currency": "EUR",
        "opening": "100.00",
        "closing": "1050.10",
        "lines": [
            {"date": "2026-11-05", "value_date": None, "amount": "-49.90", "name": "Druckerei Blau", "text": "Rechnung 77"},
            {"date": "2026-11-07", "value_date": "2026-11-09", "amount": "1000.00", "name": "Kunde GmbH", "text": ""},
        ],
    }  # fmt: skip
    return json.dumps({"accounts": [account | changes]})


def _lines(*rows: tuple[str, str]) -> list[dict]:
    return [{"date": day, "amount": amount, "name": "X", "text": "Y"} for day, amount in rows]


@pytest.mark.unit
class TestProof:
    def test_a_correct_answer(self):
        assert read_text(SCAN).blocks == []  # the rules cannot read it
        (block,) = read_answer("```json\n" + _answer() + "\n```", SCAN).blocks
        assert block.iban == GIRO and not block.ambiguous
        assert [(x.booking_date, x.value_date, x.amount_cents, x.counterparty) for x in block.lines] == [
            (date(2026, 11, 5), None, -4990, "Druckerei Blau"),
            (date(2026, 11, 7), None, 100000, "Kunde GmbH"),  # the 9th is not printed, so there is no value date
        ]

    @pytest.mark.parametrize(
        "changes",
        [
            {"closing": "1000.00"},  # printed, but the sum is wrong
            {"closing": "1050.11"},
            {"lines": _lines(("2026-11-05", "-49.90"))},  # one left out
            {"lines": _lines(("2026-11-05", "-49.90"), ("2026-11-07", "900.00"), ("2026-11-07", "100.00"))},  # invented
            {"lines": _lines(("2026-11-05", "-49.90"), ("2026-11-08", "1000.00"))},  # a day that is not printed
            {"lines": _lines(("2025-11-05", "-49.90"), ("2025-11-07", "1000.00"))},  # another year
            {"lines": _lines(("05.11.2026", "-49.90"), ("2026-11-07", "1000.00"))},
            {"lines": _lines(("2026-11-05", "NaN"), ("2026-11-07", "Infinity"))},
            {"lines": ["x"]},
            {"currency": "USD"},
            {"opening": None},
        ],
    )
    def test_anything_that_does_not_fit_gives_nothing(self, changes):
        statement = read_answer(_answer(**changes), SCAN)
        assert statement.blocks == [] and statement.unproven

    @pytest.mark.parametrize("raw", ["", "Sorry, I cannot do that.", "{broken}", "[]", '{"accounts": 1}'])
    def test_no_json(self, raw):
        assert read_answer(raw, SCAN).unproven

    def test_nothing_in_it(self):
        statement = read_answer('{"accounts": []}', SCAN)
        assert statement.blocks == [] and not statement.unproven

    def test_one_wrong_account_spoils_the_answer(self):
        good = json.loads(_answer())["accounts"][0]
        raw = json.dumps({"accounts": [good, good | {"iban": SAVINGS, "closing": "1000.00"}]})
        assert read_answer(raw, SCAN).unproven

    def test_a_number_that_is_not_printed_names_no_account(self):
        good = json.loads(_answer())["accounts"][0]
        first, second = read_answer(json.dumps({"accounts": [good, good | {"iban": SAVINGS}]}), SCAN).blocks
        assert not first.ambiguous and second.iban is None and second.ambiguous

    def test_card_debt_and_english_print(self):
        text = (
            "Statement 2026\nPrevious balance USD 1,200.50\nNov 5 Shop 20.00\n9 Nov Payment 1,200.50\nNew balance 20.00"
        )
        account = {"currency": "USD", "opening": "1200.50", "closing": "20.00"}
        account["lines"] = _lines(("2026-11-05", "-20.00"), ("2026-11-09", "1200.50"))
        (block,) = read_answer(json.dumps({"accounts": [account]}), text).blocks
        assert [(x.amount_cents, x.currency) for x in block.lines] == [(-2000, "USD"), (120050, "USD")]


@pytest.fixture
def world(client: TestClient, db_session: Session, tmp_path, monkeypatch):
    """Alice's statement that the rules cannot read, and a counted AI that answers correctly."""
    monkeypatch.setattr(settings, "workdir", str(tmp_path))
    monkeypatch.setattr(settings, "openai_api_key", "test-key")

    class Same:
        def __enter__(self):
            return db_session

        def __exit__(self, *_):
            return False

    monkeypatch.setattr("app.tasks.bank_statements.SessionLocal", Same)
    monkeypatch.setattr("app.utils.ai_consent.ai_enabled_for_file.__defaults__", (db_session,))
    ai = Mock(return_value=(_answer(), "model"))
    monkeypatch.setattr("app.utils.bank_statement_ai.ask_model", ai)
    matched: list = []
    monkeypatch.setattr("app.tasks.bank_statements.match_payments.delay", lambda *args: matched.append(args))
    queued: list[int] = []
    monkeypatch.setattr("app.api.bank_lines.read_bank_statement_with_ai.delay", queued.append)
    # No poppler in CI: the text next to the PDF stands in for the text layer.
    monkeypatch.setattr("app.utils.bank_statement_pdf.pdf_text", _text_beside)
    monkeypatch.setattr("app.tasks.bank_statements.pdf_text", _text_beside)
    account = _account(db_session)
    record = _record(db_session, _pdf(tmp_path / "scan.pdf", SCAN), account)
    _login(monkeypatch, "alice")
    base = f"/api/financial-accounts/{account.id}"
    return Mock(
        ai=ai, matched=matched, queued=queued, account=account, record=record, id=int(record.id),
        lines=f"{base}/lines", url=f"{base}/statements/{record.id}/read-with-ai",
    )  # fmt: skip


def _text_beside(path) -> str:
    with open(str(path).removesuffix(".pdf") + ".txt", encoding="utf-8") as file:
        return file.read()


def _state(client: TestClient, world) -> tuple[str, str | None]:
    (entry,) = client.get(world.lines).json()["unread"]
    return entry["ai"], entry["state"]


@pytest.mark.integration
class TestClick:
    def test_click_reads_and_stores(self, client, db_session: Session, world):
        assert _state(client, world) == ("yes", None)
        assert client.post(world.url).status_code == 202
        assert client.post(world.url).status_code == 202  # a second click does not queue it again
        assert world.queued == [world.id] and _state(client, world) == ("yes", "waiting")
        assert read_bank_statement_with_ai(world.id) == {"status": "read", "new": 2}
        rows = db_session.query(BankLine).order_by(BankLine.booking_date).all()
        assert [(r.amount_cents, r.owner_id, r.file_id) for r in rows] == [
            (-4990, "alice", world.id),
            (100000, "alice", world.id),
        ]
        assert client.get(world.lines).json()["unread"] == []
        assert world.matched == [("alice",)]
        answer = client.post(world.url)
        assert (answer.status_code, answer.json()["detail"]) == (409, "has_lines")
        assert read_bank_statement_with_ai(world.id)["status"] == "not_asked"  # delivered twice
        assert world.ai.call_count == 1

    def test_wrong_sum_stores_nothing_and_the_page_says_so(self, client, db_session: Session, world):
        world.ai.return_value = (_answer(closing="1000.00"), "model")
        client.post(world.url)
        assert read_bank_statement_with_ai(world.id) == {"status": "unproven", "new": 0}
        assert db_session.query(BankLine).count() == 0 and world.matched == []
        assert _state(client, world) == ("yes", "unproven")
        assert client.post(world.url).status_code == 202 and len(world.queued) == 2  # may be tried again

    def test_no_call_without_a_click(self, client, db_session: Session, world):
        assert read_bank_statement_with_ai(world.id)["status"] == "not_asked"
        assert read_bank_statement(world.id)["new"] == 0
        client.get(world.lines)
        assert world.ai.call_count == 0 and db_session.query(BankLine).count() == 0

    def test_no_call_when_ai_is_off(self, client, db_session: Session, world):
        client.post(world.url)
        db_session.add(UserProfile(user_id="alice", ai_processing_enabled=False))
        db_session.commit()
        assert read_bank_statement_with_ai(world.id)["status"] == "off"  # switched off after the click
        answer = client.post(world.url)
        assert (answer.status_code, answer.json()["detail"]) == (409, "ai_off")
        assert _state(client, world)[0] == "off"
        assert world.ai.call_count == 0 and len(world.queued) == 1

    def test_no_call_for_level_e(self, client, db_session: Session, world):
        client.post(world.url)
        world.record.protection_level = "E"
        db_session.commit()
        assert read_bank_statement_with_ai(world.id)["status"] == "off"
        assert client.post(world.url).json()["detail"] == "protected"
        assert _state(client, world)[0] == "protected" and world.ai.call_count == 0

    def test_without_an_ai_provider(self, client, world, monkeypatch):
        monkeypatch.setattr("app.services.bank_lines.is_ai_provider_configured", lambda: False)
        assert _state(client, world) == ("off", None)
        assert client.post(world.url).json()["detail"] == "ai_off"

    def test_the_rules_go_first(self, client, db_session: Session, world, tmp_path):
        client.post(world.url)
        (tmp_path / "scan.txt").write_text(DKB_PDF, "utf-8")
        assert read_bank_statement_with_ai(world.id) == {"status": "read", "new": 3}
        assert world.ai.call_count == 0

    @pytest.mark.parametrize(
        ("layer", "ocr", "status", "calls"),
        [
            ("", SCAN, "read", 1),
            ("", "", "no_lines", 0),
            ("x" * (MAX_TEXT_CHARS + 1), None, "too_long", 0),
        ],
    )
    def test_which_text_is_sent(self, client, db_session: Session, world, tmp_path, layer, ocr, status, calls):
        (tmp_path / "scan.txt").write_text(layer, "utf-8")
        world.record.ocr_text = ocr
        db_session.commit()
        client.post(world.url)
        assert read_bank_statement_with_ai(world.id)["status"] == status
        assert world.ai.call_count == calls

    def test_a_failed_call_can_be_repeated(self, client, db_session: Session, world, caplog):
        world.ai.side_effect = RuntimeError("Druckerei Blau")
        client.post(world.url)
        assert read_bank_statement_with_ai(world.id) == {"status": "failed", "new": 0}
        assert _state(client, world) == ("yes", "failed") and "Druckerei" not in caplog.text

    def test_a_lost_run_does_not_block_the_button(self, client, db_session: Session, world):
        client.post(world.url)
        link = db_session.query(FinancialAccountDocument).one()
        link.ai_asked_at = datetime.now(timezone.utc) - timedelta(hours=1)
        db_session.commit()
        assert _state(client, world) == ("yes", "failed")
        client.post(world.url)
        assert len(world.queued) == 2

    @pytest.mark.parametrize("stranger", ["bob", "carol"])  # bob is in alice's Tribe, carol in her own
    def test_nobody_else_can_start_it(self, client, db_session: Session, world, monkeypatch, stranger):
        tenant, tribe = ensure_document_scope(db_session, "alice")
        db_session.add(TribeMembership(tenant_id=tenant, tribe_id=tribe, user_id="bob", role="member"))
        ensure_document_scope(db_session, "carol")
        db_session.commit()
        _login(monkeypatch, stranger)
        assert client.post(world.url).status_code == 404
        own = _account(db_session, stranger, SAVINGS)  # an own account does not open the document of another person
        assert client.post(f"/api/financial-accounts/{own.id}/statements/{world.id}/read-with-ai").status_code == 404
        assert client.get(f"/api/financial-accounts/{own.id}/lines").json()["unread"] == []
        assert world.queued == []
