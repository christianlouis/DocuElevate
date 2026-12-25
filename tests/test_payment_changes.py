"""Reminders to change a standing order or transfer: only when both the payment kind and the change are known."""

import datetime as dt
import importlib.util
import json
from pathlib import Path
from unittest.mock import MagicMock

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.config import settings
from app.models import BankLine, Contract, ContractDocument, ContractPrice, DocumentFact, FileRecord, FinancialAccount
from app.services.bank_lines import lines_of_month, store_lines
from app.services.enable_banking import read_transactions
from app.services.fints_client import Line, parse_mt940, read_lines
from app.utils import payment_changes as module
from app.utils.bank_import import read_file
from app.utils.contracts import attach_document
from app.utils.encryption import encrypt_value
from app.utils.payment_changes import change_line, payment_changes, send_payment_changes
from app.utils.payment_kind import DIRECT_DEBIT, STANDING_ORDER, TRANSFER, read_kind
from tests.test_fact_reminders import NOW, TODAY, _file, channels  # noqa: F401 - channels is a fixture

IBAN = "DE02120300000000202051"
OTHER = "DE02500105170137075030"
NOTHING = {"owners": 0, "changes": 0}


def _day(days: int) -> dt.date:
    return TODAY + dt.timedelta(days=days)


def _letter(db: Session, owner: str = "alice", **metadata) -> FileRecord:
    record = _file(db, owner)
    record.ai_metadata = json.dumps({"correspondent": "Hausverwaltung Beispiel GmbH", **metadata})
    record.protection_level = "B"
    db.commit()
    return record


def _fact(db: Session, record: FileRecord, days: int, cents: int, kind: str = "price_change", **extra) -> DocumentFact:
    iban = extra.pop("iban", IBAN)
    fact = DocumentFact(
        file_id=record.id,
        owner_id=record.owner_id,
        kind=kind,
        due_date=_day(days),
        amount_cents=cents,
        currency="EUR",
        label="Hausgeld",
        payee=extra.pop("payee", "WEG Musterweg 1"),
        iban=encrypt_value(iban) if iban else None,
        source="ai",
        **{"status": "open", **extra},
    )
    db.add(fact)
    db.commit()
    return fact


def _paid(db: Session, days: int, cents: int, kind: str | None = STANDING_ORDER, owner: str = "alice", **extra) -> None:
    account = db.query(FinancialAccount).filter_by(owner_id=owner).first()
    if account is None:
        account = FinancialAccount(owner_id=owner, kind="bank", institution="Bank", status="confirmed")
        db.add(account)
        db.flush()
    line = Line(
        booking_date=_day(days),
        value_date=None,
        amount_cents=-cents,
        currency="EUR",
        counterparty=extra.get("name", "WEG Musterweg 1"),
        reference=extra.get("text", "Hausgeld"),
        counterparty_iban=extra.get("iban", IBAN),
        payment_kind=kind,
    )
    store_lines(db, account, [line])
    db.commit()


def _found(db: Session, owner: str = "alice", today: dt.date = TODAY) -> list[tuple[int | None, int, str]]:
    return [(c.old_cents, c.new_cents, c.kind) for c in payment_changes(db, today).get(owner, [])]


# --- What the bank says ---------------------------------------------------------------------------------------------


@pytest.mark.unit
@pytest.mark.parametrize(
    ("codes", "names", "kind"),
    [
        (["117"], [], STANDING_ORDER),
        (["NSTO+117+9310"], [], STANDING_ORDER),
        (["PMNT", "ICDT-STDO"], [], STANDING_ORDER),
        (["177"], ["ONLINE-UEBERWEISUNG"], TRANSFER),
        (["ICDT", "ESCT"], [], TRANSFER),
        (["105"], [], DIRECT_DEBIT),
        (["PMNT.RDDT.ESDD"], [], DIRECT_DEBIT),
        ([], ["DAUERAUFTRAG"], STANDING_ORDER),
        ([], ["Übertrag / Überweisung"], TRANSFER),
        ([], ["FOLGELASTSCHRIFT"], DIRECT_DEBIT),
        ([], ["Rücklastschrift"], None),
        ([], ["Rücküberweisung"], None),
        (["106"], ["KARTENZAHLUNG"], None),
        ([None], [None, ""], None),
    ],
)
def test_read_kind(codes, names, kind) -> None:
    assert read_kind(codes, names) == kind


def _mt940(code: str, name: str, mark: str = "D") -> str | None:
    text = (
        f":20:X\n:25:{OTHER}\n:28C:0\n:60F:C261130EUR900,00\n:61:2612011201{mark}100,00NMSCNONREF\n"
        f":86:{code}?00{name}?20Hausgeld?30X?31{IBAN}?32WEG\n:62F:C261201EUR800,00\n-\n"
    )
    return read_lines(parse_mt940(text)).items[0].payment_kind


@pytest.mark.unit
def test_kind_from_mt940() -> None:
    assert _mt940("117", "SB-DAUERAUFTRAG") == STANDING_ORDER
    assert _mt940("999", "DAUERAUFTRAG") == STANDING_ORDER
    assert _mt940("105", "BASISLASTSCHRIFT") == DIRECT_DEBIT
    assert _mt940("152", "DAUERAUFTRAG", "C") is None  # money that came in


@pytest.mark.unit
def test_kind_from_camt_file_and_fints_camt() -> None:
    code = (
        "<BkTxCd><Domn><Cd>PMNT</Cd><Fmly><Cd>ICDT</Cd><SubFmlyCd>STDO</SubFmlyCd></Fmly></Domn>"
        "<Prtry><Cd>NSTO+117+1</Cd></Prtry></BkTxCd>"
    )
    entry = (
        '<Ntry><Amt Ccy="EUR">10.00</Amt><CdtDbtInd>DBIT</CdtDbtInd><Sts>BOOK</Sts><BookgDt><Dt>2026-12-01</Dt>'
        f"</BookgDt><ValDt><Dt>2026-12-01</Dt></ValDt>{code}</Ntry>"
    )
    acct = f"<Acct><Id><IBAN>{OTHER}</IBAN></Id><Ccy>EUR</Ccy></Acct>"
    xml = f'<Document xmlns="urn:x"><R><Rpt>{acct}{entry}</Rpt></R></Document>'.encode()
    assert read_file(xml).lines[0].payment_kind == STANDING_ORDER
    assert read_lines(([xml], [])).items[0].payment_kind == STANDING_ORDER


@pytest.mark.unit
def test_kind_from_csv() -> None:
    header = "Buchungstag;Wertstellung;Umsatzart;Buchungstext;Betrag;Währung\n"
    rows = "01.12.2026;01.12.2026;Dauerauftrag;Miete;-10,00;EUR\n02.12.2026;02.12.2026;Dauerauftrag;Miete;10,00;EUR\n"
    assert [line.payment_kind for line in read_file((header + rows).encode()).lines] == [STANDING_ORDER, None]
    dkb = (
        "Buchungsdatum;Wertstellung;Status;Zahlungspflichtige*r;Zahlungsempfänger*in;Verwendungszweck;Umsatztyp;IBAN;"
        "Betrag (€);Gläubiger-ID\n"
        "01.12.26;01.12.26;Gebucht;Ich;Strom;x;Ausgang;;-5,00;DE98ZZZ09999999999\n"
        "01.12.26;01.12.26;Gebucht;Ich;WEG;Dauerauftrag laut mir;Ausgang;;-6,00;\n"
    )
    # The purpose is the payer's own text and proves nothing.
    assert [line.payment_kind for line in read_file(dkb.encode()).lines] == [DIRECT_DEBIT, None]


@pytest.mark.unit
def test_kind_from_enable_banking() -> None:
    row = {
        "transaction_amount": {"currency": "EUR", "amount": "5.00"},
        "credit_debit_indicator": "DBIT",
        "booking_date": "2026-12-01",
    }
    kinds = [
        read_transactions([{**row, "bank_transaction_code": code}])[0][0].payment_kind
        for code in (None, "x", {"code": "PMNT", "sub_code": "ICDT-STDO"}, {"description": "Lastschrift"})
    ]
    assert kinds == [None, None, STANDING_ORDER, DIRECT_DEBIT]


@pytest.mark.integration
def test_a_stored_line_learns_its_kind_and_the_list_shows_it(db_session: Session) -> None:
    _paid(db_session, -5, 100, kind=None)
    _paid(db_session, -5, 100, kind=STANDING_ORDER)
    _paid(db_session, -5, 100, kind=None)
    assert [line.payment_kind for line in db_session.query(BankLine)] == [STANDING_ORDER]
    account = db_session.query(FinancialAccount).one()
    assert lines_of_month(db_session, account, "2026-12")[0]["payment_kind"] == STANDING_ORDER


# --- When there is a reminder --------------------------------------------------------------------------------------


@pytest.mark.integration
@pytest.mark.parametrize(
    ("kind", "expected"),
    [
        (STANDING_ORDER, [(50000, 52000, STANDING_ORDER)]),
        (TRANSFER, [(50000, 52000, TRANSFER)]),
        (DIRECT_DEBIT, []),
        (None, []),
    ],
)
def test_only_known_standing_orders_and_transfers(db_session: Session, kind, expected) -> None:
    _fact(db_session, _letter(db_session), 13, 52000)
    _paid(db_session, -18, 50000, kind)
    assert _found(db_session) == expected


@pytest.mark.integration
def test_nothing_without_any_payment(db_session: Session) -> None:
    _fact(db_session, _letter(db_session), 13, 52000)
    assert _found(db_session) == []


@pytest.mark.integration
def test_the_newest_payment_decides(db_session: Session) -> None:
    _fact(db_session, _letter(db_session), 13, 52000)
    _paid(db_session, -80, 50000, STANDING_ORDER)
    _paid(db_session, -18, 50000, DIRECT_DEBIT)
    assert _found(db_session) == []


@pytest.mark.integration
def test_nothing_when_the_amount_was_changed_already(db_session: Session) -> None:
    _fact(db_session, _letter(db_session), -5, 52000)
    _paid(db_session, -40, 50000)
    assert _found(db_session) == [(50000, 52000, STANDING_ORDER)]
    _paid(db_session, -2, 52000)
    assert _found(db_session) == []


@pytest.mark.integration
@pytest.mark.parametrize(("days", "count"), [(15, 0), (14, 1), (0, 1), (-31, 1), (-32, 0)])
def test_two_weeks_before_and_a_month_after(db_session: Session, days, count) -> None:
    _fact(db_session, _letter(db_session), days, 52000)
    _paid(db_session, -60, 50000)
    assert len(_found(db_session)) == count


@pytest.mark.integration
def test_unsure_done_and_deleted_ones_stay_out(db_session: Session) -> None:
    _paid(db_session, -18, 50000)
    _fact(db_session, _letter(db_session), 10, 52000, confidence=40)
    _fact(db_session, _letter(db_session), 10, 52000, status="done")
    gone = _letter(db_session)
    _fact(db_session, gone, 10, 52000)
    gone.deleted_at = dt.datetime.now(dt.timezone.utc)
    db_session.commit()
    assert _found(db_session) == []


@pytest.mark.integration
def test_payee_by_name_needs_more_than_one_word(db_session: Session) -> None:
    _fact(db_session, _letter(db_session), 10, 52000, iban=None, payee="Stadt Musterstadt")
    _paid(db_session, -30, 50000, iban=OTHER, name="Sparkasse Musterstadt")
    assert _found(db_session) == []
    _paid(db_session, -29, 50000, iban=OTHER, name="STADT MUSTERSTADT KASSE")
    assert _found(db_session) == [(50000, 52000, STANDING_ORDER)]


@pytest.mark.integration
def test_two_agreements_with_one_payee(db_session: Session) -> None:
    letter = _letter(db_session, reference_number="WE-20417")
    _fact(db_session, letter, 10, 52000)
    _paid(db_session, -18, 50000, text="Hausgeld WE 1")
    _paid(db_session, -18, 30000, text="Hausgeld WE 2")
    assert _found(db_session) == []
    _paid(db_session, -17, 49000, text="Hausgeld WE-20417")
    assert _found(db_session) == [(49000, 52000, STANDING_ORDER)]


@pytest.mark.integration
def test_an_extra_transfer_does_not_hide_the_standing_order(db_session: Session) -> None:
    _fact(db_session, _letter(db_session), 10, 52000)
    _paid(db_session, -18, 50000)
    _paid(db_session, -10, 7000, TRANSFER, text="Nachzahlung")
    assert _found(db_session) == [(50000, 52000, STANDING_ORDER)]


@pytest.mark.integration
def test_property_tax_with_several_instalments(db_session: Session) -> None:
    letter = _letter(db_session, correspondent="Stadt Musterstadt")
    for days in (-20, 10, 100, 190):
        _fact(db_session, letter, days, 57000, "payment_due")
    assert _found(db_session) == []
    _paid(db_session, -80, 58000, TRANSFER)
    assert _found(db_session) == [(58000, 57000, TRANSFER)]
    assert payment_changes(db_session, TODAY)["alice"][0].day == _day(10)


@pytest.mark.integration
def test_a_single_bill_is_no_change(db_session: Session) -> None:
    _fact(db_session, _letter(db_session), 10, 57000, "payment_due")
    _paid(db_session, -80, 58000)
    assert _found(db_session) == []


@pytest.mark.integration
def test_a_price_for_another_period_is_not_compared(db_session: Session) -> None:
    _fact(db_session, _letter(db_session), 10, 624000)
    _paid(db_session, -18, 50000)
    assert _found(db_session) == [(None, 624000, STANDING_ORDER)]


@pytest.mark.integration
def test_owners_stay_apart(db_session: Session) -> None:
    _fact(db_session, _letter(db_session, "alice"), 10, 52000)
    _paid(db_session, -18, 50000, owner="bob")
    assert payment_changes(db_session, TODAY) == {}


# --- What the person says at the contract ----------------------------------------------------------------------------


def _contract(db: Session, letter: FileRecord, kind: str | None, **extra) -> Contract:
    contract = Contract(
        owner_id=letter.owner_id, provider="Hausverwaltung", provider_key="hv", payment_kind=kind, status="active"
    )
    for name, value in extra.items():
        setattr(contract, name, value)
    db.add(contract)
    db.flush()
    db.add(ContractDocument(contract_id=contract.id, file_id=letter.id))
    db.commit()
    return contract


@pytest.mark.integration
def test_the_word_of_the_person_works_without_transactions(db_session: Session) -> None:
    letter = _letter(db_session)
    _fact(db_session, letter, 10, 52000)
    contract = _contract(db_session, letter, STANDING_ORDER, price_cents=52000, currency="EUR")
    assert _found(db_session) == [(None, 52000, STANDING_ORDER)]
    db_session.add(ContractPrice(contract_id=contract.id, price_cents=50000, currency="EUR", valid_until=_day(9)))
    db_session.commit()
    assert _found(db_session) == [(50000, 52000, STANDING_ORDER)]


@pytest.mark.integration
def test_the_word_of_the_person_wins(db_session: Session) -> None:
    letter = _letter(db_session)
    _fact(db_session, letter, 10, 52000)
    _paid(db_session, -18, 50000, STANDING_ORDER)
    contract = _contract(db_session, letter, DIRECT_DEBIT)
    assert _found(db_session) == []
    contract.payment_kind = None
    db_session.commit()
    assert _found(db_session) == [(50000, 52000, STANDING_ORDER)]


@pytest.mark.integration
def test_api_sets_the_kind_and_keeps_the_contract_automatic(client: TestClient, db_session: Session) -> None:
    contract = Contract(provider="HV", provider_key="hv", status="active", source="ai")
    foreign = Contract(owner_id="bob", provider="HV", provider_key="hv", status="active", source="ai")
    db_session.add_all([contract, foreign])
    db_session.commit()
    answer = client.patch(f"/api/contracts/{contract.id}", json={"payment_kind": "standing_order"})
    assert answer.status_code == 200 and answer.json()["payment_kind"] == "standing_order"
    db_session.refresh(contract)
    assert contract.source == "ai"
    assert client.patch(f"/api/contracts/{contract.id}", json={"payment_kind": "cash"}).status_code == 422
    assert client.patch(f"/api/contracts/{contract.id}", json={"payment_kind": None}).json()["payment_kind"] is None
    assert client.patch(f"/api/contracts/{foreign.id}", json={"payment_kind": "transfer"}).status_code == 404


@pytest.mark.integration
def test_an_older_letter_that_arrives_later_is_history(db_session: Session) -> None:
    metadata = {"correspondent": "HV", "reference_number": "7001", "document_type": "Preisänderung"}
    for days, cents in ((365, 52000), (0, 50000), (-365, 48000)):
        letter = _letter(db_session)
        _fact(db_session, letter, days, cents)
        contract = attach_document(db_session, letter, metadata)
        db_session.commit()
    assert contract.price_cents == 52000
    prices = db_session.query(ContractPrice).order_by(ContractPrice.valid_until).all()
    assert [(p.price_cents, p.valid_until) for p in prices] == [(48000, _day(-1)), (50000, _day(364))]


# --- The message -----------------------------------------------------------------------------------------------------


@pytest.mark.integration
def test_one_message_to_the_owner_and_none_again(db_session: Session, channels: dict[str, MagicMock]) -> None:  # noqa: F811
    letter = _letter(db_session)
    _fact(db_session, letter, 13, 52000)
    _paid(db_session, -18, 50000)
    assert send_payment_changes(db_session, NOW.replace(hour=2)) == NOTHING
    assert send_payment_changes(db_session, NOW) == {"owners": 1, "changes": 1}
    assert send_payment_changes(db_session, NOW) == NOTHING
    assert send_payment_changes(db_session, NOW + dt.timedelta(days=3)) == NOTHING
    channels["in_app"].assert_called_once()
    told = channels["in_app"].call_args.kwargs
    assert told["owner_id"] == "alice" and "520.00 €" in told["message"] and "500.00 €" in told["message"]
    assert f"/files/{letter.id}" in told["message"]
    push = channels["push"].call_args.kwargs
    assert "520" not in push["title"] + push["body"] and "WEG" not in push["title"] + push["body"]
    # The daily mail of the same day lists it as well, the one of the next day does not.
    assert len(payment_changes(db_session, TODAY, again=True)["alice"]) == 1
    assert payment_changes(db_session, _day(1), again=True) == {}


@pytest.mark.integration
def test_a_failed_message_is_tried_again(db_session: Session, channels: dict[str, MagicMock]) -> None:  # noqa: F811
    _fact(db_session, _letter(db_session), 13, 52000)
    _paid(db_session, -18, 50000)
    channels["in_app"].side_effect = RuntimeError("down")
    assert send_payment_changes(db_session, NOW) == NOTHING
    channels["in_app"].side_effect = None
    assert send_payment_changes(db_session, NOW)["changes"] == 1


@pytest.mark.integration
def test_german_line_and_a_sensitive_letter(db_session: Session) -> None:
    letter = _letter(db_session)
    _fact(db_session, letter, 13, 52000)
    _paid(db_session, -18, 50000)
    change = payment_changes(db_session, TODAY)["alice"][0]
    line = change_line(change, "de")
    assert line.startswith("Ab ") and "WEG Musterweg 1, 520,00 € statt 500,00 € (Dauerauftrag)" in line
    letter.is_private = True
    db_session.commit()
    assert "WEG" not in change_line(change, "de") and "520" not in change_line(change, "de")


@pytest.mark.integration
def test_daily_mail_lists_the_change(db_session: Session, monkeypatch: pytest.MonkeyPatch) -> None:
    from app.utils import attention_digest

    today = module.instance_now().date()
    letter = _letter(db_session)
    fact = _fact(db_session, letter, 0, 52000)
    fact.due_date = today + dt.timedelta(days=10)
    _paid(db_session, (today - TODAY).days - 18, 50000)
    db_session.commit()
    assert "alice" in attention_digest._people(db_session, today)
    seen = MagicMock(return_value=(True, False))
    monkeypatch.setattr(attention_digest, "run_round", seen)
    attention_digest.run_rounds(db_session)
    assert [change.new_cents for change in seen.call_args.args[5]] == [52000]
    monkeypatch.setattr(settings, "public_base_url", "http://localhost")
    sent = MagicMock()
    monkeypatch.setattr("app.utils.local_auth._smtp_send", sent)
    todo = attention_digest.Round([], [], [], changes=seen.call_args.args[5])
    attention_digest._send_mail(db_session, attention_digest.stored_plan(db_session, "alice"), todo, "a@example.com")
    assert "WEG Musterweg 1" in sent.call_args.args[2]


@pytest.mark.unit
def test_migration_runs_twice_and_back(tmp_path: Path) -> None:
    path = Path(__file__).parents[1] / "migrations" / "versions" / "174_payment_kind.py"
    spec = importlib.util.spec_from_file_location("payment_kind_migration", path)
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    engine = sa.create_engine(f"sqlite:///{tmp_path / 'm.db'}")
    with engine.begin() as connection:
        for table in ("bank_lines", "contracts", "document_facts"):
            connection.execute(sa.text(f"CREATE TABLE {table} (id INTEGER PRIMARY KEY)"))
        migration.op = Operations(MigrationContext.configure(connection))
        migration.upgrade()
        migration.upgrade()
        columns = {t: {c["name"] for c in sa.inspect(connection).get_columns(t)} for t in ("contracts", "bank_lines")}
        assert columns == {"contracts": {"id", "payment_kind"}, "bank_lines": {"id", "payment_kind"}}
        migration.downgrade()
        assert {c["name"] for c in sa.inspect(connection).get_columns("document_facts")} == {"id"}
    engine.dispose()
