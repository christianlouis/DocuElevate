"""Property year file (#1621): completeness list, index rewrite and access. Invented data only."""

from __future__ import annotations

import json
from unittest.mock import MagicMock, patch

import pytest
import yaml
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.config import settings
from app.models import FileRecord, PropertyYearSetting, TaxItem, UserContextProfile, UserIntegration
from app.utils import property_year as py
from app.utils.binder import property_code
from app.utils.tribe_scope import ensure_document_scope

YEAR = 2026
HOUSE = "Gartenweg 5"
CODE = property_code(HOUSE)


@pytest.fixture(autouse=True)
def _env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "multi_user_enabled", True)


def _profile(db: Session, owner: str, *names: str) -> None:
    db.add(UserContextProfile(owner_id=owner, objects=json.dumps([{"name": n, "kind": "rental"} for n in names])))
    db.commit()


def _doc(
    db: Session,
    label: str,
    date: str | None,
    *,
    owner: str = "alice",
    area: str | None = None,
    kind: str = "year",
    house: str = HOUSE,
    **fields,
) -> FileRecord:
    tenant, tribe = ensure_document_scope(db, owner)
    metadata: dict = {"title": label, "filename": f"{date}_{label}" if date else label, "absender": "Absender"}
    if area is not None:
        metadata["ablage"] = {"sphere": "property", "file_kind": kind, "area": area, "property": house}
    record = FileRecord(
        filehash=f"h-{owner}-{label}",
        original_filename=f"{label}.pdf",
        local_filename=f"{label}.pdf",
        owner_id=owner,
        tenant_id=tenant,
        tribe_id=tribe,
        file_size=1,
        ai_metadata=json.dumps(metadata),
        **fields,
    )
    db.add(record)
    db.commit()
    return record


def _rental(db: Session, record: FileRecord, year: int = YEAR, house: str = HOUSE) -> TaxItem:
    item = TaxItem(
        file_id=record.id,
        owner_id=record.owner_id,
        tax_year=year,
        category="other",
        purpose="rental",
        project_label=house,
        amount_cents=12345,
        status="confirmed",
        source="user",
    )
    db.add(item)
    db.commit()
    return item


@pytest.fixture
def house(db_session: Session) -> Session:
    """Gartenweg 5 in 2026: property tax, 12 bank statements, a repair receipt (tax entry only), a lease from 2023.

    Missing by default: building insurance and the service charge statement.
    """
    _profile(db_session, "alice", HOUSE, "Seeblick 2")
    _doc(db_session, "GRUNDSTEUER", "2026-02-15", area="property_tax")
    for month in range(1, 13):
        _doc(db_session, f"AUSZUG{month:02d}", f"2026-{month:02d}-28", area="bank")
    receipt = _doc(db_session, "HANDWERKER", "2026-07-03")  # placed nowhere, only the tax entry names the house
    _rental(db_session, receipt)
    _doc(db_session, "MIETVERTRAG", "2023-04-01", area="tenants")  # in force, counted for 2026
    # Not in Gartenweg 5 / 2026: other year, other property, duplicate, superseded, another owner.
    _doc(db_session, "GRUNDSTEUER2025", "2025-02-15", area="property_tax")
    _doc(db_session, "SEEBLICK", "2026-03-01", area="property_tax", house="Seeblick 2")
    _doc(db_session, "DOPPELT", "2026-02-15", area="property_tax", is_duplicate=True)
    _profile(db_session, "bob", HOUSE)
    _doc(db_session, "FREMD", "2026-02-15", owner="bob", area="property_tax")
    return db_session


def _report(db: Session, owner: str = "alice", locale: str = "de") -> py.Report:
    query = db.query(FileRecord).filter(FileRecord.owner_id == owner)
    return py.build_report(db, query, owner, py.property_by_code(db, owner, CODE), YEAR, locale)


def _titles(report: py.Report) -> list[str]:
    return [e.title for entries in report.groups.values() for e in entries]


# --------------------------------------------------------------------------- the list


def test_every_document_once_and_two_missing(house: Session) -> None:
    report = _report(house)
    titles = _titles(report)
    assert sorted(titles) == sorted(["GRUNDSTEUER", "HANDWERKER", *[f"AUSZUG{m:02d}" for m in range(1, 13)]])
    assert len(titles) == len(set(titles)) == report.documents == 14
    assert [m["key"] for m in report.missing] == ["building_insurance", "service_charge_statement"]
    assert not report.complete
    bank = next(i for i in report.expected if i["key"] == "bank_statements")
    assert bank["missing_months"] == [] and bank["found"] == 12
    lease = next(i for i in report.expected if i["key"] == "tenancy_agreement")
    assert lease["found"] == 1  # the 2023 lease is still in force
    assert list(report.groups) == ["Grundsteuer und Abgaben", "Bank", "Sonstiges"]
    assert next(e for e in report.groups["Sonstiges"]).amount == "123.45"


def test_statement_of_last_year_is_listed_in_the_year_it_is_about(house: Session) -> None:
    late = _doc(house, "NEBENKOSTEN", "2027-03-10", area="service_charges")
    _rental(house, late, year=YEAR)
    report = _report(house)
    entry = next(e for entries in report.groups.values() for e in entries if e.title == "NEBENKOSTEN")
    assert "2027-03-10" in entry.note
    assert [m["key"] for m in report.missing] == ["building_insurance"]


def test_monthly_gaps_and_not_applicable(house: Session) -> None:
    house.query(FileRecord).filter(FileRecord.original_filename == "AUSZUG05.pdf").delete()
    house.commit()
    py.save_not_applicable(house, "alice", CODE, YEAR, ["building_insurance"])
    report = _report(house)
    bank = next(i for i in report.expected if i["key"] == "bank_statements")
    assert bank["missing_months"] == [5]
    assert [m["key"] for m in report.missing] == ["service_charge_statement", "bank_statements"]
    with pytest.raises(ValueError):
        py.save_not_applicable(house, "alice", CODE, YEAR, ["unknown_key"])


def test_own_expected_list(house: Session) -> None:
    items = py.save_expected(house, "alice", CODE, [{"key": "elevator", "area": "maintenance", "count": 2,
                                                      "label": "Aufzugswartung"}])  # fmt: skip
    assert items == [{"key": "elevator", "area": "maintenance", "kind": "year", "count": 2, "label": "Aufzugswartung"}]
    report = _report(house)
    assert [(m["label"], m["found"], m["needed"]) for m in report.missing] == [("Aufzugswartung", 0, 2)]
    assert py.save_expected(house, "alice", CODE, []) == py.DEFAULT_EXPECTED
    for bad in ([{"key": "x", "area": "nowhere"}], [{"key": "Bad Key", "area": "bank"}],
                [{"key": "a", "area": "bank", "count": 0}], "nope"):  # fmt: skip
        with pytest.raises(ValueError):
            py.clean_expected(bad)


def test_index_has_version_and_lists_documents(house: Session) -> None:
    report = _report(house)
    text = py.render_index(report, "de", lambda e: f"/Archiv/{e.title}.pdf")
    header = yaml.safe_load(text.split("---")[1])
    assert header["format"] == py.FORMAT_NAME and header["version"] == py.FORMAT_VERSION == 1
    assert header["property"] == HOUSE and header["year"] == YEAR and header["documents"] == 14
    assert header["complete"] is False
    assert text.count("| /Archiv/GRUNDSTEUER.pdf |") == 1
    assert "## Fehlt" in text and "Gebäudeversicherung" in text


def test_memberships() -> None:
    record = FileRecord(id=1, ai_metadata=json.dumps({"filename": "2026-01-01_x", "ablage": {
        "sphere": "property", "file_kind": "year", "area": "bank", "property": HOUSE}}))  # fmt: skip
    assert py.memberships(record) == {(HOUSE, 2026)}
    private = FileRecord(id=2, ai_metadata=json.dumps({"filename": "2026-01-01_x"}))
    assert py.memberships(private) == set()
    item = TaxItem(file_id=2, tax_year=2025, purpose="rental", project_label=HOUSE, category="other")
    assert py.memberships(private, [item]) == {(HOUSE, 2025)}


# --------------------------------------------------------------------------- index rewrite


def test_index_is_rewritten_on_add_reassign_and_remove(
    client: TestClient, house: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("app.auth.get_current_user", lambda request: {"sub": "alice"})
    queued: list[tuple] = []
    monkeypatch.setattr(
        "app.tasks.agent_sidecar.write_property_index.apply_async", lambda args, countdown: queued.append(args)
    )
    monkeypatch.setattr("app.tasks.agent_sidecar.queue_sidecar_refresh", lambda *a, **k: None)
    monkeypatch.setattr("app.api.files.queue_sidecar_refresh", lambda *a, **k: None)
    monkeypatch.setattr("app.api.tax_items.queue_sidecar_refresh", lambda *a, **k: None)
    monkeypatch.setattr("app.api.tax_items.queue_after_confirm", lambda *a, **k: None)

    # Added: a tax entry puts a private receipt into the house's year.
    receipt = _doc(house, "MALER", "2026-09-01")
    response = client.post(
        f"/api/files/{receipt.id}/tax-items",
        json={"category": "other", "tax_year": YEAR, "purpose": "rental", "project_label": HOUSE},
    )
    assert response.status_code in (200, 201), response.text
    assert queued == [("alice", HOUSE, YEAR)]

    # Reassigned to another year: a corrected date moves the notice from 2026 to 2025.
    queued.clear()
    notice = house.query(FileRecord).filter(FileRecord.original_filename == "GRUNDSTEUER.pdf").one()
    response = client.patch(f"/api/files/{notice.id}/metadata", json={"filename": "2025-12-30_GRUNDSTEUER"})
    assert response.status_code == 200, response.text
    assert sorted(queued) == [("alice", HOUSE, 2025), ("alice", HOUSE, YEAR)]

    # Reassigned to another property: the tax entry now names Seeblick 2, both year files are rewritten.
    queued.clear()
    item_id = response_item = client.get(f"/api/files/{receipt.id}/tax-items").json()
    item_id = (response_item.get("items") if isinstance(response_item, dict) else response_item)[0]["id"]
    response = client.patch(f"/api/tax-items/{item_id}", json={"project_label": "Seeblick 2"})
    assert response.status_code == 200, response.text
    assert sorted(queued) == [("alice", HOUSE, YEAR), ("alice", "Seeblick 2", YEAR)]

    # Removed: deleting a bank statement rewrites the house's year.
    queued.clear()
    statement = house.query(FileRecord).filter(FileRecord.original_filename == "AUSZUG03.pdf").one()
    monkeypatch.setattr("app.api.files.discard_delivery_copies", lambda *a: None, raising=False)
    assert client.delete(f"/api/files/{statement.id}").status_code == 200
    assert queued == [("alice", HOUSE, YEAR)]


def test_write_property_index_uploads_to_companion_destinations(house: Session, monkeypatch) -> None:
    from app import database
    from app.models import FileProcessingStep
    from app.tasks import agent_sidecar as module

    monkeypatch.setattr(module, "SessionLocal", database.SessionLocal)
    monkeypatch.setattr(module, "find_blocked_integration_host", lambda itype, cfg: None)
    on = UserIntegration(owner_id="alice", direction="DESTINATION", integration_type="WEBDAV", name="Dav",
                         config=json.dumps({"url": "https://dav.example", "folder": "Archiv", "agent_sidecar": True}),
                         is_active=True)  # fmt: skip
    off = UserIntegration(owner_id="alice", direction="DESTINATION", integration_type="WEBDAV", name="Off",
                          config=json.dumps({"url": "https://off.example", "agent_sidecar": False}), is_active=True)  # fmt: skip
    house.add_all([on, off])
    house.commit()
    notice = house.query(FileRecord).filter(FileRecord.original_filename == "GRUNDSTEUER.pdf").one()
    house.add(FileProcessingStep(file_id=notice.id, step_name=f"upload_to_user_integration_{on.id}", status="success"))
    house.commit()
    uploads: list[tuple[str, dict, str, str]] = []
    monkeypatch.setattr(
        module, "_upload_text", lambda itype, cfg, creds, name, text, task_id: uploads.append((itype, cfg, name, text))
    )
    result = module.write_property_index.run("alice", HOUSE, YEAR)
    assert result == {"status": "Completed", "written": 1}
    (_, cfg, name, text) = uploads[0]
    assert name == "2026.md" and cfg["folder"].endswith("_index/Immobilie Gartenweg 5")
    assert "Archiv/" in text and "GRUNDSTEUER" in text
    # A property that is no longer in the profile is skipped.
    assert module.write_property_index.run("alice", "Gibt es nicht", YEAR) == {"status": "Skipped"}


def test_queue_never_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.tasks import agent_sidecar as module

    def boom(*a, **k):
        raise RuntimeError("redis down")

    monkeypatch.setattr(module.write_property_index, "apply_async", boom)
    assert module.queue_property_index("alice", {(HOUSE, YEAR)}) == 0
    assert module.queue_property_index(None, {(HOUSE, YEAR)}) == 0


# --------------------------------------------------------------------------- API and access


def _as(monkeypatch: pytest.MonkeyPatch, user: str) -> None:
    monkeypatch.setattr("app.auth.get_current_user", lambda request: {"sub": user})


def test_api_for_the_owner(client: TestClient, house: Session, monkeypatch: pytest.MonkeyPatch) -> None:
    _as(monkeypatch, "alice")
    monkeypatch.setattr("app.tasks.agent_sidecar.queue_property_index", lambda *a: 0)
    props = client.get("/api/properties").json()["properties"]
    assert [p["name"] for p in props] == [HOUSE, "Seeblick 2"] and props[0]["code"] == CODE
    data = client.get(f"/api/properties/{CODE}/years/{YEAR}", headers={"Accept-Language": "de"}).json()
    assert data["version"] == 1 and data["documents"] == 14
    assert data["missing"] == ["building_insurance", "service_charge_statement"]
    index = client.get(f"/api/properties/{CODE}/years/{YEAR}/index.md")
    assert index.status_code == 200 and index.text.startswith("---\nformat: docuelevate-property-year")
    assert "FREMD" not in index.text
    put = client.put(f"/api/properties/{CODE}/years/{YEAR}/not-applicable", json={"keys": ["building_insurance"]})
    assert put.json() == {"not_applicable": ["building_insurance"]}
    assert client.get(f"/api/properties/{CODE}/years/{YEAR}").json()["missing"] == ["service_charge_statement"]
    assert (
        client.put(f"/api/properties/{CODE}/expected", json={"items": [{"key": "x", "area": "?"}]}).status_code == 422
    )
    assert client.get(f"/api/properties/{CODE}/expected").json()["items"] == py.DEFAULT_EXPECTED
    page = client.get(f"/properties/{CODE}/{YEAR}")
    assert page.status_code == 200 and HOUSE in page.text


def test_second_user_without_the_property_gets_nothing(
    client: TestClient, house: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    _as(monkeypatch, "carol")  # own account, own Tribe, no property
    ensure_document_scope(house, "carol")
    assert client.get(f"/api/properties/{CODE}/years/{YEAR}").status_code == 404
    assert client.get(f"/api/properties/{CODE}/years/{YEAR}/index.md").status_code == 404
    assert client.get(f"/api/properties/{CODE}/expected").status_code == 404
    assert client.put(f"/api/properties/{CODE}/years/{YEAR}/not-applicable", json={"keys": []}).status_code == 404
    assert client.get(f"/properties/{CODE}/{YEAR}").status_code == 404
    assert house.query(PropertyYearSetting).count() == 0


def test_second_tribe_with_same_property_name_sees_only_own_documents(
    client: TestClient, house: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    _as(monkeypatch, "bob")  # another Tribe; his profile names a house with the same name
    alice_tribe = house.query(FileRecord.tribe_id).filter(FileRecord.owner_id == "alice").first()[0]
    bob_tribe = house.query(FileRecord.tribe_id).filter(FileRecord.owner_id == "bob").first()[0]
    assert alice_tribe != bob_tribe
    data = client.get(f"/api/properties/{CODE}/years/{YEAR}").json()
    assert [d["title"] for g in data["groups"] for d in g["documents"]] == ["FREMD"]
    index = client.get(f"/api/properties/{CODE}/years/{YEAR}/index.md").text
    assert "GRUNDSTEUER" not in index and "AUSZUG" not in index


def test_bad_codes_and_years(client: TestClient, house: Session, monkeypatch: pytest.MonkeyPatch) -> None:
    _as(monkeypatch, "alice")
    assert client.get(f"/api/properties/XYZ/years/{YEAR}").status_code == 422
    assert client.get(f"/api/properties/{CODE}/years/1800").status_code == 422
    assert client.get("/properties/zzzzzz/2026").status_code == 404


def test_property_writer_is_routed() -> None:
    from app.celery_app import celery

    routes = celery.conf.task_routes
    assert "app.tasks.agent_sidecar.write_property_index" in routes


def test_no_settings_when_no_task_queue(monkeypatch: pytest.MonkeyPatch) -> None:
    """``queue_property_index`` with nothing to do queues nothing."""
    from app.tasks import agent_sidecar as module

    called = MagicMock()
    monkeypatch.setattr(module.write_property_index, "apply_async", called)
    assert module.queue_property_index("alice", set()) == 0
    called.assert_not_called()


def test_property_memberships_survives_errors(db_session: Session) -> None:
    from app.tasks.agent_sidecar import property_memberships

    with patch("app.utils.property_year.record_memberships", side_effect=RuntimeError):
        record = _doc(db_session, "X", "2026-01-01", area="bank")
        assert property_memberships(db_session, record.id) == set()
    assert property_memberships(db_session, 999999) == set()
