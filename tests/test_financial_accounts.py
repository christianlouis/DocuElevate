"""Accounts list from filed statements (#1629): detection, encryption, masking, scoping and missing months."""

import json
from datetime import date

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.config import settings
from app.models import FileRecord, FinancialAccount, FinancialAccountDocument
from app.utils.encryption import decrypt_value
from app.utils.financial_accounts import (
    apply_proposals,
    card_last4,
    detect,
    guess_kind,
    is_statement,
    missing_months,
    number_key,
    own_iban,
)

GIRO = "DE89370400440532013000"
SAVINGS = "DE02120300000000202051"
OTHER_BANK = "DE02500105170137075030"
PAYEE = "DE75512108001245126199"


def _statement(iban: str | None, header: str = "Girokonto", card: str | None = None) -> str:
    lines = [f"Kontoauszug {header}"]
    if iban:
        lines.append(f"IBAN: {iban[:4]} {iban[4:8]} {iban[8:12]} {iban[12:16]} {iban[16:20]} {iban[20:]}")
    if card:
        lines.append(f"Kartennummer {card}")
    # A transfer to someone else: their IBAN appears too, more often than the own one.
    lines += [f"Überweisung an Max Muster IBAN {PAYEE}"] * 3
    return "\n".join(lines)


def _file(
    db: Session, owner: str, text: str, month: str, institution: str, doc_type: str = "Kontoauszug"
) -> FileRecord:
    metadata = {"document_type": doc_type, "correspondent": institution, "filename": f"{month}-28_Kontoauszug"}
    record = FileRecord(
        filehash=f"h{owner}{month}{institution}{len(text)}",
        original_filename="a.pdf",
        local_filename="a.pdf",
        file_size=1,
        owner_id=owner,
        ocr_text=text,
        ai_metadata=json.dumps(metadata),
    )
    db.add(record)
    db.commit()
    return record


@pytest.fixture
def statements(db_session: Session) -> dict[str, list[FileRecord]]:
    """Two institutions, three accounts, plus a letter and another user's statement."""
    files = {
        "giro": [_file(db_session, "alice", _statement(GIRO), m, "Commerzbank") for m in ("2026-01", "2026-02")],
        "savings": [_file(db_session, "alice", _statement(SAVINGS, "Tagesgeld"), "2026-01", "Commerzbank")],
        "card": [
            _file(db_session, "alice", _statement(None, "Kreditkarte", "4111 XXXX XXXX 1234"), m, "Barclays")
            for m in ("2026-01", "2026-03")
        ],
        "letter": [_file(db_session, "alice", f"IBAN {OTHER_BANK}", "2026-01", "Stadt", doc_type="Brief")],
        "bob": [_file(db_session, "bob", _statement(OTHER_BANK), "2026-01", "ING")],
    }
    return files


@pytest.mark.unit
class TestDetection:
    def test_three_accounts_with_their_documents(self, db_session: Session, statements):
        alice = [r for key, rows in statements.items() if key != "bob" for r in rows]
        proposals = {p.last4: p for p in detect(alice)}
        assert set(proposals) == {GIRO[-4:], SAVINGS[-4:], "1234"}
        assert sorted(f for f, _ in proposals[GIRO[-4:]].files) == sorted(r.id for r in statements["giro"])
        assert proposals[GIRO[-4:]].kind == "current"
        assert proposals[SAVINGS[-4:]].kind == "savings"
        card = proposals["1234"]
        assert card.kind == "credit_card" and card.number is None and card.institution == "Barclays"
        assert [m for _, m in card.files] == ["2026-01", "2026-03"]
        assert "IBAN" not in json.dumps([p.as_dict() for p in proposals.values()])
        assert GIRO not in json.dumps([p.as_dict() for p in proposals.values()])

    def test_own_iban_beats_a_more_frequent_payee(self):
        assert own_iban(_statement(GIRO)) == GIRO
        assert own_iban(f"Zahlung an {PAYEE}, {PAYEE}") == PAYEE
        assert own_iban("IBAN DE00 0000 0000 0000 0000 00") is None

    def test_helpers(self):
        assert is_statement({"kommunikationsart": "Kontoauszug"})
        assert is_statement({"document_type": "Kreditkartenabrechnung"})
        assert not is_statement({"document_type": "Rechnung"})
        assert card_last4("Karte **** **** **** 9876") == "9876"
        assert guess_kind("Depotauszug zum 31.12.", {}) == "depot"
        with pytest.raises(ValueError):
            number_key("DE00370400440532013000")
        assert number_key(GIRO.lower())[1:] == (GIRO[-4:], GIRO)

    def test_scan_with_letters_in_the_iban(self):
        head = "Kontoauszug\nGeschäftskonto IBAN: DEO2 12O3 0000 0000 2020 51 BIC: X"
        assert own_iban(head) == SAVINGS
        assert card_last4(head) is None  # the groups of the IBAN are no card
        broken = head.replace("2020 51", "2020 57")
        assert own_iban(broken) is None and card_last4(broken) is None

    def test_business_account_is_suggested_as_one(self, db_session: Session):
        files = [
            _file(db_session, "alice", _statement(GIRO, "Geschäftskonto"), "2026-01", "Commerzbank"),
            _file(db_session, "alice", _statement(SAVINGS, "Tagesgeld"), "2026-01", "Commerzbank"),
        ]
        apply_proposals(db_session, "alice", detect(files))
        found = {a.number_last4: a.purpose for a in db_session.query(FinancialAccount)}
        assert found == {GIRO[-4:]: "business", SAVINGS[-4:]: "private"}

    def test_apply_is_idempotent_and_keeps_status(self, db_session: Session, statements):
        alice = [r for key, rows in statements.items() if key != "bob" for r in rows]
        first = apply_proposals(db_session, "alice", detect(alice))
        assert first == {"accounts_created": 3, "documents_linked": 5}
        giro = db_session.query(FinancialAccount).filter(FinancialAccount.number_last4 == GIRO[-4:]).one()
        giro.status = "confirmed"
        db_session.commit()
        again = apply_proposals(db_session, "alice", detect(alice))
        assert again == {"accounts_created": 0, "documents_linked": 0}
        db_session.refresh(giro)
        assert giro.status == "confirmed"
        assert db_session.query(FinancialAccountDocument).count() == 5

    def test_number_is_encrypted_at_rest(self, db_session: Session, statements):
        apply_proposals(db_session, "alice", detect(statements["giro"]))
        account = db_session.query(FinancialAccount).one()
        assert account.number_encrypted and GIRO not in account.number_encrypted
        assert decrypt_value(account.number_encrypted) == GIRO
        assert GIRO not in (account.number_hash or "")


@pytest.mark.unit
class TestMissingMonths:
    def test_monthly_gaps_up_to_last_month(self):
        assert missing_months(["2026-01", "2026-03"], "monthly", date(2026, 5, 10)) == ["2026-02", "2026-04"]

    def test_quarterly_and_none(self):
        assert missing_months(["2026-01"], "quarterly", date(2026, 8, 1)) == ["2026-04", "2026-07"]
        assert missing_months(["2026-01"], "none", date(2026, 8, 1)) == []
        assert missing_months([], "monthly", date(2026, 8, 1)) == []


def _login(monkeypatch, user: str) -> None:
    monkeypatch.setattr(settings, "multi_user_enabled", True)
    monkeypatch.setattr("app.auth.get_current_user", lambda request: {"sub": user, "preferred_username": user})
    monkeypatch.setattr("app.api.financial_accounts.get_current_owner_id", lambda request: user)


@pytest.mark.integration
class TestApi:
    def test_detect_is_a_dry_run_by_default(self, client: TestClient, db_session: Session, monkeypatch, statements):
        _login(monkeypatch, "alice")
        resp = client.post("/api/financial-accounts/detect", json={})
        assert resp.status_code == 200
        body = resp.json()
        assert body["dry_run"] is True and len(body["proposals"]) == 3
        assert GIRO not in resp.text and SAVINGS not in resp.text
        assert db_session.query(FinancialAccount).count() == 0

    def test_apply_then_list_masked(self, client: TestClient, db_session: Session, monkeypatch, statements):
        _login(monkeypatch, "alice")
        applied = client.post("/api/financial-accounts/detect", json={"apply": True}).json()
        assert applied["accounts_created"] == 3
        listing = client.get("/api/financial-accounts")
        accounts = listing.json()["accounts"]
        assert len(accounts) == 3 and all(a["status"] == "suggested" for a in accounts)
        assert GIRO not in listing.text
        giro = next(a for a in accounts if a["number_masked"] == f"•••• {GIRO[-4:]}")
        assert giro["months"] == ["2026-01", "2026-02"]

    def test_confirming_reads_the_filed_statements(self, client, db_session: Session, monkeypatch, statements):
        queued: list[int] = []
        monkeypatch.setattr("app.api.financial_accounts.read_bank_statement.delay", queued.append)
        _login(monkeypatch, "alice")
        client.post("/api/financial-accounts/detect", json={"apply": True})
        assert queued == []  # a suggested account is not read
        giro = db_session.query(FinancialAccount).filter(FinancialAccount.number_last4 == GIRO[-4:]).one()
        client.patch(f"/api/financial-accounts/{giro.id}", json={"status": "confirmed"})
        assert sorted(queued) == [f.id for f in statements["giro"]]
        client.patch(f"/api/financial-accounts/{giro.id}", json={"status": "confirmed", "label": "Giro"})
        assert len(queued) == 2
        late = _file(db_session, "alice", _statement(GIRO), "2026-03", "Commerzbank")
        client.post("/api/financial-accounts/detect", json={"apply": True})
        assert queued[2:] == [late.id]

    def test_second_user_sees_nothing_and_cannot_edit(
        self, client: TestClient, db_session: Session, monkeypatch, statements
    ):
        _login(monkeypatch, "alice")
        client.post("/api/financial-accounts/detect", json={"apply": True})
        account_id = db_session.query(FinancialAccount).first().id
        _login(monkeypatch, "bob")
        assert client.get("/api/financial-accounts").json()["accounts"] == []
        assert client.patch(f"/api/financial-accounts/{account_id}", json={"status": "ignored"}).status_code == 404
        # Bob's detection only finds his own statement.
        found = client.post("/api/financial-accounts/detect", json={}).json()["proposals"]
        assert [p["number_masked"] for p in found] == [f"•••• {OTHER_BANK[-4:]}"]

    def test_add_edit_and_duplicate(self, client: TestClient, monkeypatch):
        _login(monkeypatch, "alice")
        added = client.post("/api/financial-accounts", json={"institution": "ING", "number": GIRO, "purpose": "rental"})
        assert added.status_code == 201
        body = added.json()
        assert body["status"] == "confirmed" and body["number_masked"] == f"•••• {GIRO[-4:]}"
        assert GIRO not in added.text
        second = client.post("/api/financial-accounts", json={"institution": "ING", "number": SAVINGS})
        clash = client.patch(f"/api/financial-accounts/{second.json()['id']}", json={"number": GIRO})
        assert clash.status_code == 409
        bad = client.patch(f"/api/financial-accounts/{body['id']}", json={"number": "DE00370400440532013000"})
        assert bad.status_code == 422
        edited = client.patch(
            f"/api/financial-accounts/{body['id']}",
            json={"property_name": "Wohnung Süd", "rhythm": "quarterly", "status": "ignored"},
        ).json()
        assert edited["property_name"] == "Wohnung Süd" and edited["status"] == "ignored"
        cleared = client.patch(f"/api/financial-accounts/{body['id']}", json={"purpose": "private"}).json()
        assert cleared["property_name"] is None

    def test_page_renders(self, client: TestClient, monkeypatch):
        _login(monkeypatch, "alice")
        page = client.get("/account/financial-accounts")
        assert page.status_code == 200 and 'x-data="financialAccounts()"' in page.text


@pytest.mark.unit
def test_cli_backfill_is_a_dry_run_unless_applied(db_session: Session, statements):
    from unittest.mock import patch

    from click.testing import CliRunner
    from sqlalchemy.orm import sessionmaker

    from app.cli import cli

    factory = sessionmaker(autocommit=False, autoflush=False, bind=db_session.get_bind())
    with (
        patch("app.database.SessionLocal", factory),
        patch("app.cli._get_token", return_value="de_test"),
        patch("app.utils.user_scope.get_current_owner_id", return_value="alice"),
    ):
        dry = CliRunner().invoke(cli, ["accounts-detect", "--owner", "alice"])
        assert dry.exit_code == 0, dry.output
        assert json.loads(dry.output)["dry_run"] is True and GIRO not in dry.output
        assert db_session.query(FinancialAccount).count() == 0
        applied = CliRunner().invoke(cli, ["accounts-detect", "--owner", "alice", "--apply"])
        assert json.loads(applied.output)["accounts_created"] == 3
        refused = CliRunner().invoke(cli, ["accounts-detect", "--owner", "bob"])
        assert refused.exit_code != 0
