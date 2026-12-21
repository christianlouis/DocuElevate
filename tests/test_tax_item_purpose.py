"""Tax entry purpose, object, share and reason (#1581). Invented data only."""

from __future__ import annotations

import csv
import io
import json
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from pypdf import PdfReader
from sqlalchemy.orm import Session

from app.api import tax_items as tax_api
from app.config import settings
from app.models import FileRecord, TaxItem
from app.utils import tax_folder as tf
from app.utils.tax_categories import categories, share_of
from app.utils.tribe_scope import ensure_document_scope


@pytest.fixture(autouse=True)
def _env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(settings, "multi_user_enabled", True)
    monkeypatch.setattr(settings, "workdir", str(tmp_path))


def _doc(db: Session, tmp_path: Path, owner: str = "alice", name: str = "hotel.pdf") -> FileRecord:
    tenant, tribe = ensure_document_scope(db, owner)
    path = tmp_path / "processed" / f"{owner}-{name}"
    path.parent.mkdir(exist_ok=True)
    path.write_bytes(b"%PDF-1.4 fake")
    record = FileRecord(
        filehash=f"h-{owner}-{name}",
        original_filename=name,
        local_filename=name,
        processed_file_path=str(path),
        document_title=name,
        owner_id=owner,
        tenant_id=tenant,
        tribe_id=tribe,
        file_size=1,
        ai_metadata=json.dumps({"filename": "2026-05-12_Hotel"}),
    )
    db.add(record)
    db.commit()
    return record


def _item(db: Session, record: FileRecord, **fields) -> TaxItem:
    values = {"category": "travel", "amount_cents": 10000, "status": "confirmed", "source": "user",
              "share_percent": 100, **fields}  # fmt: skip
    item = TaxItem(
        file_id=record.id, owner_id=record.owner_id, person_owner_id=record.owner_id, tax_year=2026, **values
    )
    db.add(item)
    db.commit()
    return item


def test_new_categories_keep_old_keys_stable() -> None:
    keys = categories()
    assert keys[:11] == ("wage_statement", "work_expenses", "donations", "health", "insurance_pension",
                         "household_services", "childcare", "capital_income", "rental", "tax_office", "other")  # fmt: skip
    assert {"business_expense", "travel"} <= set(keys)


@pytest.mark.parametrize(("amount", "share", "expected"), [(10000, 30, 3000), (999, 50, 500), (None, 30, None),
                                                            (1000, None, 1000), (1000, 0, 0)])  # fmt: skip
def test_share_of(amount, share, expected) -> None:
    assert share_of(amount, share) == expected


def test_sum_is_amount_times_share(db_session: Session, tmp_path: Path) -> None:
    _item(db_session, _doc(db_session, tmp_path, name="a.pdf"), share_percent=40, purpose="business")
    _item(db_session, _doc(db_session, tmp_path, name="b.pdf"), amount_cents=2550, purpose="private")
    _item(db_session, _doc(db_session, tmp_path, name="c.pdf"), status="suggested", share_percent=50)
    rows = tf.visible_rows(db_session, "alice")
    travel = tf.folder_for(rows, 2026, "alice")["categories"][0]
    assert travel["category"] == "travel"
    assert travel["confirmed_cents"] == 4000 + 2550
    assert travel["suggested_cents"] == 5000
    only_business = tf.folder_for(rows, 2026, "alice", purpose="business")["categories"][0]
    assert only_business["confirmed_cents"] == 4000 and only_business["count"] == 1


def test_export_has_the_new_columns(db_session: Session, tmp_path: Path) -> None:
    doc = _doc(db_session, tmp_path)
    _item(db_session, doc, share_percent=60, purpose="business", project_label="Messe Köln",
          travel_kind="lodging", reason="Messebesuch, zwei Nächte privat verlängert")  # fmt: skip
    export = tf.create_export(db_session, "alice", 2026, "alice", False)
    assert tf.run_export(db_session, export.id) == "ready"
    db_session.refresh(export)
    with zipfile.ZipFile(export.file_path) as archive:
        rows = list(csv.reader(io.StringIO(archive.read("Uebersicht.csv").decode("utf-8-sig")), delimiter=";"))
        text = "\n".join(p.extract_text() for p in PdfReader(io.BytesIO(archive.read("Uebersicht.pdf"))).pages)
    assert rows[0][6:] == ["Zweck", "Objekt", "Anteil %", "Anteilig EUR", "Begründung"]
    assert rows[1][4] == "100,00"
    assert rows[1][6:] == ["Gewerbe", "Messe Köln", "60", "60,00", "Messebesuch, zwei Nächte privat verlängert"]
    assert "Reisekosten: 1 Belege, Summe 60,00 EUR" in text


# --------------------------------------------------------------------------- API


@pytest.fixture
def signed_in(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("app.auth.get_current_user", lambda request: {"sub": "alice"})


@pytest.fixture
def as_agent(monkeypatch: pytest.MonkeyPatch, signed_in) -> None:
    """The caller used an API token, as an assistant would."""
    monkeypatch.setattr(tax_api, "_by_token", lambda request: True)


def test_user_sets_purpose_share_and_reason(client: TestClient, db_session: Session, tmp_path: Path, signed_in) -> None:
    doc = _doc(db_session, tmp_path)
    body = {"category": "travel", "tax_year": 2026, "amount_cents": 20000, "purpose": "employee",
            "project_label": " Kunde  Nord ", "share_percent": 25, "travel_kind": "transport", "reason": "Dienstreise"}  # fmt: skip
    created = client.post(f"/api/files/{doc.id}/tax-items", json=body)
    assert created.status_code == 201
    item = created.json()
    assert item["status"] == "confirmed" and item["source"] == "user"
    assert (item["purpose"], item["project_label"], item["share_percent"], item["travel_kind"], item["reason"]) == (
        "employee",
        "Kunde Nord",
        25,
        "transport",
        "Dienstreise",
    )
    changed = client.patch(f"/api/tax-items/{item['id']}", json={"category": "work_expenses", "share_percent": None})
    assert changed.json()["share_percent"] == 100 and changed.json()["travel_kind"] is None
    for bad in ({"purpose": "hobby"}, {"travel_kind": "boat"}, {"share_percent": 101}, {"reason": "x" * 301}):
        assert client.patch(f"/api/tax-items/{item['id']}", json=bad).status_code == 422


def test_agent_can_suggest_but_never_confirm(
    client: TestClient, db_session: Session, tmp_path: Path, as_agent, monkeypatch
) -> None:
    doc = _doc(db_session, tmp_path)
    assert (
        client.post(f"/api/files/{doc.id}/tax-items", json={"category": "travel", "status": "confirmed"}).status_code
        == 403
    )
    created = client.post(f"/api/files/{doc.id}/tax-items", json={"category": "travel", "reason": "Reise"}).json()
    assert created["status"] == "suggested" and created["source"] == "agent"
    item_id = created["id"]
    assert client.patch(f"/api/tax-items/{item_id}", json={"status": "confirmed"}).status_code == 403
    refined = client.patch(f"/api/tax-items/{item_id}", json={"share_percent": 70}).json()
    assert refined["share_percent"] == 70 and refined["status"] == "suggested" and refined["source"] == "agent"
    # The user confirms in the browser; after that the agent cannot change the item.
    monkeypatch.setattr(tax_api, "_by_token", lambda request: False)
    confirmed = client.patch(f"/api/tax-items/{item_id}", json={"status": "confirmed"}).json()
    assert confirmed["status"] == "confirmed" and confirmed["source"] == "user"
    monkeypatch.setattr(tax_api, "_by_token", lambda request: True)
    assert client.patch(f"/api/tax-items/{item_id}", json={"share_percent": 10}).status_code == 409


def test_agent_cannot_change_a_users_suggestion_decision(
    client: TestClient, db_session: Session, tmp_path: Path, as_agent
) -> None:
    item = _item(db_session, _doc(db_session, tmp_path), status="rejected")
    assert client.patch(f"/api/tax-items/{item.id}", json={"status": "suggested"}).status_code == 409


def test_token_detection_reads_the_request_state() -> None:
    assert tax_api._by_token(SimpleNamespace(state=SimpleNamespace(api_token_user={"id": "alice"}))) is True
    assert tax_api._by_token(SimpleNamespace(state=SimpleNamespace())) is False


def test_other_user_cannot_change_my_item(client: TestClient, db_session: Session, tmp_path: Path, monkeypatch) -> None:
    item = _item(db_session, _doc(db_session, tmp_path, owner="bob"))
    monkeypatch.setattr("app.auth.get_current_user", lambda request: {"sub": "alice"})
    assert client.patch(f"/api/tax-items/{item.id}", json={"share_percent": 10}).status_code == 404


def test_folder_api_filters_by_purpose(client: TestClient, db_session: Session, tmp_path: Path, signed_in) -> None:
    _item(db_session, _doc(db_session, tmp_path, name="a.pdf"), purpose="rental", share_percent=50)
    _item(db_session, _doc(db_session, tmp_path, name="b.pdf"), purpose="private")
    data = client.get("/api/tax-folder", params={"year": 2026, "purpose": "rental"}).json()
    assert data["purpose"] == "rental" and data["categories"][0]["confirmed_cents"] == 5000
    assert data["categories"][0]["items"][0]["counted_cents"] == 5000
    assert client.get("/api/tax-folder", params={"year": 2026, "purpose": "hobby"}).status_code == 422


def test_pages_render(client: TestClient, db_session: Session, tmp_path: Path, signed_in) -> None:
    doc = _doc(db_session, tmp_path)
    assert client.get("/tax/2026").status_code == 200
    page = client.get(f"/files/{doc.id}")
    assert page.status_code == 200
