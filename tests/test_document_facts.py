"""Document facts (#1523): validation, replacement rules, the API and the evaluation metric."""

import datetime as dt
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.config import settings
from app.models import DocumentFact, FileRecord
from app.tasks.extract_metadata_with_gpt import _store_facts
from app.utils.document_facts import facts_allowed, parse_facts, replace_ai_facts, valid_iban
from app.utils.encryption import decrypt_value
from app.utils.extraction_evaluation import evaluate_examples, load_dataset, render_markdown
from app.utils.tribe_scope import ensure_document_scope

VALID_IBAN = "DE89 3704 0044 0532 0130 00"
TODAY = dt.date(2026, 12, 19)


def _fact(**extra):
    base = {"kind": "payment_due", "due_date": "2026-12-30", "amount_cents": 4200, "currency": "EUR", "label": "Pay"}
    base.update(extra)
    return base


def _file(db: Session, owner: str = "alice") -> FileRecord:
    tenant, tribe = ensure_document_scope(db, owner)
    record = FileRecord(
        filehash=f"h-{owner}-{db.query(FileRecord).count()}",
        original_filename="a.pdf",
        local_filename="a.pdf",
        owner_id=owner,
        tenant_id=tenant,
        tribe_id=tribe,
        file_size=1,
    )
    db.add(record)
    db.commit()
    return record


def test_iban_mod97() -> None:
    assert valid_iban(VALID_IBAN) == "DE89370400440532013000"
    assert valid_iban("DE89 3704 0044 0532 0130 01") is None
    assert valid_iban(None) is None


@pytest.mark.parametrize(
    "bad",
    [
        _fact(kind="invoice"),
        _fact(due_date="2026-02-30"),
        _fact(due_date="not a date"),
        _fact(amount_cents=100, currency=None),
        _fact(iban="DE00 0000 0000 0000 0000 00"),
        _fact(label=""),
        _fact(kind="deadline", due_date=None),
        "not an object",
    ],
)
def test_invalid_facts_are_dropped(bad) -> None:
    assert parse_facts([bad]) == []


def test_valid_facts_pass_and_duplicates_collapse() -> None:
    facts = parse_facts([_fact(iban=VALID_IBAN), _fact(), _fact(due_date=None, amount_cents=None, currency=None)])
    assert len(facts) == 2
    assert facts[0]["iban"] == "DE89370400440532013000"
    assert facts[1]["due_date"] is None


def test_parse_ignores_a_non_list() -> None:
    assert parse_facts(None) == []
    assert parse_facts({"kind": "deadline"}) == []


def test_advertising_and_newsletters_have_no_facts() -> None:
    assert not facts_allowed({"kommunikationsart": "Werbung"})
    assert not facts_allowed({"kommunikationsart": "Newsletter"})
    assert facts_allowed({"kommunikationsart": "Rechnung"})
    assert facts_allowed({})


def test_old_due_dates_are_stored_as_done(db_session: Session) -> None:
    record = _file(db_session)
    facts = parse_facts([_fact(due_date="2026-10-01"), _fact(due_date="2026-12-01", amount_cents=1)])
    replace_ai_facts(db_session, record, facts, today=TODAY)
    states = {f.due_date.isoformat(): f.status for f in db_session.query(DocumentFact).all()}
    assert states == {"2026-10-01": "done", "2026-12-01": "open"}


def test_iban_is_stored_encrypted(db_session: Session) -> None:
    record = _file(db_session)
    replace_ai_facts(db_session, record, parse_facts([_fact(iban=VALID_IBAN)]), today=TODAY)
    stored = db_session.query(DocumentFact).one().iban
    assert stored
    assert decrypt_value(stored) == "DE89370400440532013000"


def test_reprocessing_keeps_what_a_person_decided(db_session: Session) -> None:
    record = _file(db_session)
    first = parse_facts([_fact(), _fact(kind="deadline", due_date="2027-01-10", amount_cents=None, currency=None)])
    replace_ai_facts(db_session, record, first, today=TODAY)
    dismissed, edited = db_session.query(DocumentFact).order_by(DocumentFact.id).all()
    dismissed.status = "dismissed"
    edited.label = "My own label"
    edited.source = "user"
    db_session.commit()
    again = parse_facts([_fact(), _fact(kind="deadline", due_date="2027-01-10", amount_cents=None, currency=None)])
    assert replace_ai_facts(db_session, record, again, today=TODAY) == 0
    rows = db_session.query(DocumentFact).order_by(DocumentFact.id).all()
    assert [r.status for r in rows] == ["dismissed", "open"]
    assert rows[1].label == "My own label"


def test_reprocessing_replaces_open_ai_facts(db_session: Session) -> None:
    record = _file(db_session)
    replace_ai_facts(db_session, record, parse_facts([_fact()]), today=TODAY)
    replace_ai_facts(db_session, record, parse_facts([_fact(amount_cents=999)]), today=TODAY)
    assert [f.amount_cents for f in db_session.query(DocumentFact).all()] == [999]


def test_store_facts_without_ai_output_is_quiet(db_session: Session) -> None:
    record = _file(db_session)
    with patch("app.tasks.extract_metadata_with_gpt.SessionLocal", return_value=db_session):
        _store_facts(record.id, {"kommunikationsart": "Rechnung"}, None)
        _store_facts(None, {}, [_fact()])
    assert db_session.query(DocumentFact).count() == 0


@pytest.fixture
def signed_in(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "multi_user_enabled", True)
    monkeypatch.setattr("app.auth.get_current_user", lambda request: {"sub": "alice"})


@pytest.mark.usefixtures("signed_in")
def test_api_lifecycle(client: TestClient, db_session: Session) -> None:
    record = _file(db_session)
    created = client.post(
        f"/api/files/{record.id}/facts",
        json={"kind": "deadline", "due_date": "2027-02-01", "label": "Widerspruch"},
    )
    assert created.status_code == 201
    fact_id = created.json()["id"]
    assert client.get(f"/api/files/{record.id}/facts").json()["facts"][0]["label"] == "Widerspruch"
    done = client.patch(f"/api/facts/{fact_id}", json={"status": "done"}).json()
    assert done["status"] == "done" and done["resolved_at"]
    reopened = client.patch(f"/api/facts/{fact_id}", json={"status": "open", "iban": VALID_IBAN}).json()
    assert reopened["status"] == "open" and reopened["iban"] == "DE89370400440532013000"
    assert client.patch(f"/api/facts/{fact_id}", json={"iban": "DE00"}).status_code == 422
    assert client.patch(f"/api/facts/{fact_id}", json={"kind": "bogus"}).status_code == 422
    assert client.delete(f"/api/facts/{fact_id}").status_code == 204


@pytest.mark.usefixtures("signed_in")
def test_api_ai_facts_cannot_be_deleted_only_dismissed(client: TestClient, db_session: Session) -> None:
    record = _file(db_session)
    replace_ai_facts(db_session, record, parse_facts([_fact()]), today=TODAY)
    fact_id = db_session.query(DocumentFact).one().id
    assert client.delete(f"/api/facts/{fact_id}").status_code == 409
    assert client.patch(f"/api/facts/{fact_id}", json={"status": "dismissed"}).json()["status"] == "dismissed"


@pytest.mark.usefixtures("signed_in")
def test_api_hides_other_owners_documents(client: TestClient, db_session: Session) -> None:
    other = _file(db_session, owner="bob")
    replace_ai_facts(db_session, other, parse_facts([_fact()]), today=TODAY)
    fact_id = db_session.query(DocumentFact).one().id
    assert client.get(f"/api/files/{other.id}/facts").status_code == 404
    assert (
        client.post(
            f"/api/files/{other.id}/facts", json={"kind": "deadline", "due_date": "2027-01-01", "label": "x"}
        ).status_code
        == 404
    )
    assert client.patch(f"/api/facts/{fact_id}", json={"status": "done"}).status_code == 404
    assert client.delete(f"/api/facts/{fact_id}").status_code == 404


def test_no_fact_content_in_logs(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level("DEBUG")
    parse_facts([_fact(label="SECRET-LABEL", iban="DE00 0000 0000 0000 0000 00", payee="SECRET-PAYEE")])
    assert "SECRET" not in caplog.text and "DE00" not in caplog.text


def test_evaluation_scores_facts_per_kind() -> None:
    cases = [c for c in load_dataset(__import__("app.utils.extraction_evaluation", fromlist=["x"]).DEFAULT_DATASET)]
    with_gold = [c for c in cases if "facts" in c["expected"]]
    assert len(with_gold) >= 15
    perfect = [
        {
            **c,
            "actual": {
                "kommunikationsart": c["expected"].get("kommunikationsart"),
                "facts": [_gold_to_fact(f) for f in c["expected"]["facts"]],
            },
        }
        for c in with_gold
    ]
    report = evaluate_examples(perfect)
    assert report["facts"]["overall"]["precision"] == 1.0
    assert report["facts"]["overall"]["recall"] == 1.0
    assert {"payment_due", "deadline", "appointment", "contract_end", "cancel_by", "price_change"} <= set(
        report["facts"]["per_kind"]
    )
    missed = [{**perfect[0], "actual": {"facts": []}}] + perfect[1:]
    assert evaluate_examples(missed)["facts"]["overall"]["recall"] < 1.0
    assert "Facts all kinds" in render_markdown({"m": report}, "x")


def _gold_to_fact(gold: dict) -> dict:
    return {**gold, "currency": "EUR" if gold.get("amount_cents") is not None else None, "label": "x"}


def test_migration_creates_and_drops_the_table_and_is_repeatable() -> None:
    import importlib.util
    from pathlib import Path

    import sqlalchemy as sa
    from alembic.migration import MigrationContext
    from alembic.operations import Operations

    path = Path(__file__).parents[1] / "migrations" / "versions" / "097_document_facts.py"
    spec = importlib.util.spec_from_file_location("m097", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    engine = sa.create_engine("sqlite:///:memory:")
    with engine.begin() as connection:
        connection.execute(sa.text("CREATE TABLE files (id INTEGER PRIMARY KEY)"))
        module.op = Operations(MigrationContext.configure(connection))
        module.upgrade()
        module.upgrade()
        columns = {column["name"] for column in sa.inspect(connection).get_columns("document_facts")}
        assert {"file_id", "owner_id", "kind", "due_date", "amount_cents", "iban", "status", "source"} <= columns
        module.downgrade()
        assert "document_facts" not in sa.inspect(connection).get_table_names()
