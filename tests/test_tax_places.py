"""Tax receipts sorted by person and by property. All names and addresses are invented."""

import csv
import io
import json
import zipfile
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.config import settings
from app.models import FileRecord, Project, TaxItem, TaxPerson, UserProfile
from app.utils import tax_folder as tf
from app.utils import tax_places as tp
from app.utils.projects import ProjectError, property_objects, rename_project, replace_property_objects
from app.utils.tax_items import replace_ai_items
from app.utils.tax_learning import similar_key
from tests.browser import launch_browser
from tests.live_app import live_app
from tests.next_pages import make_letter, make_tribe, signed_in

ME, MUM, WEG = "Jan Muster", "Erna Muster", "WEG Dünenstraße 32"
YEAR = 2025
pytestmark = pytest.mark.integration


@pytest.fixture(autouse=True)
def _env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(settings, "multi_user_enabled", True)
    monkeypatch.setattr(settings, "workdir", str(tmp_path))
    monkeypatch.setattr("app.tasks.agent_sidecar.queue_sidecar_refresh", lambda *a, **k: None)
    monkeypatch.setattr("app.api.tax_items.queue_sidecar_refresh", lambda *a, **k: None)
    monkeypatch.setattr("app.api.tax_items.queue_after_confirm", lambda *a, **k: None)
    monkeypatch.setattr("app.api.tax_items.queue_property_index", lambda *a, **k: None)
    monkeypatch.setattr("app.tasks.agent_sidecar.queue_context_mirror", lambda owner: None)


@pytest.fixture
def houses(db_session: Session) -> dict[str, str]:
    """Jan rents out a flat, lives elsewhere, belongs to an association and does the return of Erna."""
    make_tribe(db_session, "muster", {"jan": "Jan"}, admin="jan")
    make_tribe(db_session, "other", {"zoe": "Zoe"}, admin="zoe")
    db_session.query(UserProfile).filter_by(user_id="jan").update({"display_name": ME})
    tp.replace_people(db_session, "jan", [{"name": MUM, "names": ["Muster, Erna"]}])
    mum = db_session.query(TaxPerson).one()
    replace_property_objects(
        db_session,
        "jan",
        [
            {"name": "Association", "address": "Dünenstraße 32", "kind": "association"},
            {"name": "My flat", "address": "Dünenstraße 32", "kind": "rental"},
            {"name": "My home", "address": "Alter Weg 3", "kind": "own_use"},
            {"name": "Mum's flat", "address": "Birkenweg 7", "kind": "rental", "tax_person_id": mum.id},
            {"name": "Mum's home", "address": "Oberdorf 95", "kind": "own_use", "tax_person_id": mum.id},
        ],
    )
    db_session.commit()
    keys = {str(p.name): tp.property_key(p.id) for p in db_session.query(Project)}
    return {**keys, "mum": tp.person_key_of(mum.id)}


def _letter(db: Session, recipient: str, text: str, address: str = "", owner: str = "jan") -> FileRecord:
    meta = {"title": "Repair", "absender": "Plumber Ltd", "correspondent": "Plumber Ltd", "empfaenger": recipient}
    meta |= {"date": f"{YEAR}-05-12", "document_type": "Rechnung"}
    ocr = f"{recipient}\n{address}\n\nRechnung\nSehr geehrte Damen und Herren,\n{text}\n"
    tribe = "muster" if owner == "jan" else "other"
    letter = make_letter(db, owner, "Repair", tribe, is_private=True, ai_metadata=json.dumps(meta))
    record = db.get(FileRecord, letter)
    record.ocr_text = ocr
    db.commit()
    return record


def _suggest(db: Session, record: FileRecord, category: str = "household_services") -> TaxItem:
    suggestion = {"tax_year": YEAR, "category": category, "amount_cents": 10000, "note": None, "confidence": 0.8}
    replace_ai_items(db, record, suggestion, json.loads(str(record.ai_metadata)))
    return db.query(TaxItem).filter_by(file_id=record.id).one()


def _where(item: TaxItem) -> tuple[str | None, str | None, str]:
    return item.person_owner_id, item.project_label, str(item.category)


@pytest.mark.parametrize(
    ("recipient", "text", "address", "person", "label", "category"),
    [
        (WEG, "Work in the staircase", "Dünenstr. 32", "Association", "Association", "household_services"),
        (ME, "Objekt: Dünenstraße 32", "Alter Weg 3", "jan", "My flat", "rental"),
        (ME, "Work in the kitchen", "Alter Weg 3", "jan", "My home", "household_services"),
        (MUM, "Objekt: Birkenweg 7", "Oberdorf 95", "mum", "Mum's flat", "rental"),
        ("Muster, Erna", "Work in the kitchen", "Oberdorf 95", "mum", "Mum's home", "household_services"),
        (MUM, "Work in the kitchen", "", "mum", None, "household_services"),
        (ME, "Work in the kitchen", "", "jan", None, "household_services"),
        (ME, "Objekt: Birkenweg 7", "Alter Weg 3", "mum", "Mum's flat", "rental"),
        (ME, "Objekt: Dünenstraße 32\nObjekt: Alter Weg 3", "", "jan", "My flat", "rental"),
        ("WEG Tannenweg 1", "Work in the staircase", "", "jan", None, "household_services"),
    ],
)
def test_the_same_invoice_by_person_and_property(
    db_session: Session, houses, recipient, text, address, person, label, category
) -> None:
    item = _suggest(db_session, _letter(db_session, recipient, text, address))
    assert _where(item) == (houses.get(person, person), label, category)
    assert item.owner_id == "jan" and item.status == "suggested"


def test_other_groups_keep_their_group_but_change_the_person(db_session: Session, houses) -> None:
    item = _suggest(db_session, _letter(db_session, MUM, "Thank you", "Oberdorf 95"), "donations")
    assert _where(item) == (houses["mum"], None, "donations")


def test_without_settings_nothing_changes(db_session: Session, houses) -> None:
    item = _suggest(db_session, _letter(db_session, MUM, "Objekt: Birkenweg 7", owner="zoe"))
    assert _where(item) == ("zoe", None, "household_services")


def test_learning_keeps_properties_apart() -> None:
    details = {"correspondent": "Plumber Ltd", "document_type": "Rechnung"}
    assert similar_key(details, "My flat") != similar_key(details, "My home")
    assert similar_key(details, None) == similar_key(details)


def test_open_suggestions_are_sorted_again_and_answers_stay(db_session: Session, houses) -> None:
    letters = [_letter(db_session, MUM, "Objekt: Birkenweg 7") for _ in range(4)]
    fields = {"owner_id": "jan", "person_owner_id": "jan", "tax_year": YEAR, "category": "other"}
    states = [("ai", "suggested"), ("user", "confirmed"), ("ai", "rejected"), ("ai", "confirmed")]
    items = [
        TaxItem(file_id=letter.id, source=source, status=status, **fields)
        for letter, (source, status) in zip(letters, states, strict=True)
    ]
    db_session.add_all(items)
    db_session.commit()
    assert tp.sort_again(db_session, "jan") == [letters[0].id, letters[3].id]
    assert [_where(i) for i in items] == [
        (houses["mum"], "Mum's flat", "rental"),
        ("jan", None, "other"),
        ("jan", None, "other"),
        (houses["mum"], None, "other"),
    ]
    assert tp.sort_again(db_session, "jan") == []


def test_a_flat_that_is_no_longer_rented_out(db_session: Session, houses) -> None:
    item = _suggest(db_session, _letter(db_session, ME, "Objekt: Dünenstraße 32"))
    objects = property_objects(db_session, "jan")
    for one in objects:
        one["kind"] = "own_use" if one["name"] == "My flat" else one["kind"]
    replace_property_objects(db_session, "jan", objects)
    db_session.commit()
    tp.sort_again(db_session, "jan")
    assert _where(item) == ("jan", "My flat", "household_services")


def test_a_new_name_reaches_the_entries(db_session: Session, houses) -> None:
    item = _suggest(db_session, _letter(db_session, ME, "Objekt: Dünenstraße 32"))
    rename_project(db_session, db_session.query(Project).filter_by(name="My flat").one(), "Flat 32")
    db_session.commit()
    db_session.refresh(item)
    assert item.project_label == "Flat 32"


def test_a_person_with_answered_receipts_stays(db_session: Session, houses) -> None:
    item = _suggest(db_session, _letter(db_session, MUM, "Work"))
    item.status, item.source = "confirmed", "user"
    db_session.commit()
    with pytest.raises(ProjectError):
        tp.replace_people(db_session, "jan", [])
    db_session.rollback()
    item.status, item.source = "suggested", "ai"
    db_session.commit()
    tp.replace_people(db_session, "jan", [])
    db_session.commit()
    db_session.expire_all()
    assert item.person_owner_id == "jan" and not db_session.query(TaxPerson).count()
    assert not db_session.query(Project).filter(Project.tax_person_id.isnot(None)).count()


def test_the_folder_has_one_part_per_property(db_session: Session, houses, tmp_path: Path) -> None:
    for text in ("Objekt: Birkenweg 7", "Work"):
        record = _letter(db_session, MUM, text, "Oberdorf 95")
        path = tmp_path / f"{record.id}.pdf"
        path.write_bytes(b"%PDF-1.4 x")
        record.processed_file_path = str(path)
        _suggest(db_session, record).status = "confirmed"
    db_session.commit()
    export = tf.create_export(db_session, "jan", YEAR, houses["mum"], False)
    assert tf.run_export(db_session, export.id) == "ready"
    with zipfile.ZipFile(export.file_path) as archive:
        folders = {name.rsplit("/", 1)[0] for name in archive.namelist() if "/" in name}
        rows = list(csv.reader(io.StringIO(archive.read("Uebersicht.csv").decode("utf-8-sig")), delimiter=";"))
    assert len(folders) == 2 and all(folder.count("/") == 1 for folder in folders)
    assert {row[7] for row in rows[1:]} == {"Mum's flat", "Mum's home"}


# --------------------------------------------------------------------------- API and pages


def test_settings_over_the_api(client: TestClient, db_session: Session, houses, monkeypatch) -> None:
    queued: list[str] = []
    monkeypatch.setattr("app.tasks.tax_review.queue_tax_sorting", queued.append)
    mum = int(houses["mum"].split(":")[1])
    with signed_in(client, "zoe"):
        assert client.get("/api/account/context").json()["tax_people"] == []
        body = {"objects": [{"name": "Mine now", "kind": "rental", "tax_person_id": mum}]}
        assert client.put("/api/account/context", json=body).status_code == 422
        assert client.put("/api/account/context", json={"tax_people": [{"id": mum, "name": "New"}]}).status_code == 200
    assert db_session.get(TaxPerson, mum).name == MUM  # another account's id makes a new person
    with signed_in(client, "jan"):
        view = client.get("/api/account/context").json()
        assert [p["name"] for p in view["tax_people"]] == [MUM]
        view["objects"][0]["name"] = "Whole building"
        saved = client.put("/api/account/context", json={k: view[k] for k in ("tax_people", "objects")})
        assert saved.status_code == 200, saved.text
        assert [o["id"] for o in saved.json()["objects"]] == [o["id"] for o in view["objects"]]
    assert queued == ["zoe", "jan"]


def test_changing_the_place_by_hand(client: TestClient, db_session: Session, houses, monkeypatch) -> None:
    item = _suggest(db_session, _letter(db_session, ME, "Work"))
    foreign = _suggest(db_session, _letter(db_session, "Zoe Else", "Work", owner="zoe"))
    body = {"status": "confirmed", "category": "rental", "place": houses["Mum's flat"]}
    with signed_in(client, "jan"):
        assert client.patch(f"/api/tax-items/{item.id}", json=body).status_code == 200
        assert client.patch(f"/api/tax-items/{item.id}", json={"place": "property:99999"}).status_code == 422
        assert client.patch(f"/api/tax-items/{foreign.id}", json=body).status_code in (403, 404)
    db_session.expire_all()
    assert _where(item) == (houses["mum"], "Mum's flat", "rental") and item.status == "confirmed"
    with signed_in(client, "zoe"):
        own = client.patch(f"/api/tax-items/{foreign.id}", json={"place": houses["mum"]})
        assert own.status_code == 422


def test_the_page_names_people_and_properties(client: TestClient, db_session: Session, houses, monkeypatch) -> None:
    monkeypatch.setattr(settings, "ui_interface_mode", "optional")
    monkeypatch.setattr(settings, "auth_enabled", True)
    _suggest(db_session, _letter(db_session, ME, "Objekt: Dünenstraße 32"))
    _suggest(db_session, _letter(db_session, ME, "Work", "Alter Weg 3"))
    _suggest(db_session, _letter(db_session, MUM, "Objekt: Birkenweg 7"))
    _suggest(db_session, _letter(db_session, WEG, "Work"))
    with signed_in(client, "jan"):
        mine = client.get(f"/tax/{YEAR}?ui=next&person=jan").text
        mums = client.get(f"/tax/{YEAR}?ui=next&person={houses['mum']}").text
        building = client.get(f"/tax/{YEAR}?ui=next&person={houses['Association']}").text
        folder = client.get(f"/api/tax-folder?year={YEAR}").json()
    assert 'data-group="rental|My flat"' in mine and 'data-group="household_services|My home"' in mine
    assert ">Erna Muster</a>" in mine and ">Association</a>" in mine and 'id="where-place"' in mine
    assert "tax return of Erna Muster" in mums and "owners" in building
    assert 'data-group="household_services"' in building
    assert {p.get("name") for p in folder["persons"]} == {None, MUM, "Association"}


@pytest.fixture(scope="module")
def browser():
    with launch_browser() as instance:
        yield instance


def test_moving_a_receipt_in_the_browser(client, db_session: Session, houses, monkeypatch, browser) -> None:
    monkeypatch.setattr(settings, "ui_interface_mode", "optional")
    monkeypatch.setattr(settings, "auth_enabled", True)
    item = _suggest(db_session, _letter(db_session, ME, "Objekt: Dünenstraße 32"))
    with signed_in(client, "jan"), live_app(client) as address:
        page = browser.new_context(viewport={"width": 390, "height": 844}).new_page()
        page.goto(f"{address}/tax/{YEAR}?person=jan")
        assert "My flat" in page.locator("#check-question").inner_text()
        page.locator('[data-answer="other"]').click()
        assert page.locator("#where-place").input_value() == houses["My flat"]
        page.locator("#where-place").select_option(houses["Mum's flat"])
        page.locator('#where-list [data-category="rental"]').click()
        with page.expect_request_finished(lambda one: one.method == "PATCH"):
            page.evaluate("window.dispatchEvent(new Event('pagehide'))")  # leaving sends the last answer
    db_session.expire_all()
    assert _where(item) == (houses["mum"], "Mum's flat", "rental") and item.status == "confirmed"


def test_the_settings_page_in_the_browser(client, db_session: Session, houses, monkeypatch, browser) -> None:
    monkeypatch.setattr(settings, "auth_enabled", True)
    monkeypatch.setattr("app.tasks.tax_review.queue_tax_sorting", lambda owner: None)
    with signed_in(client, "jan", interface="classic"), live_app(client) as address:
        page = browser.new_context(viewport={"width": 1100, "height": 1400}).new_page()
        page.goto(f"{address}/account/context")
        written = page.get_by_label("Other spellings on letters, separated by ;")
        written.first.wait_for()
        assert written.first.input_value() == "Muster, Erna"
        page.get_by_role("button", name="Add person").click()
        page.get_by_label("Name", exact=True).nth(1).fill("Otto Muster")
        written.nth(1).fill("O. Muster; Muster Otto")
        with page.expect_response(lambda answer: answer.request.method == "PUT") as answer:
            page.locator("button[type=submit]").last.click()
        assert answer.value.status == 200
    db_session.expire_all()
    people = tp.people_of(db_session, "jan")
    assert [(p["name"], p["names"]) for p in people] == [
        (MUM, ["Muster, Erna"]),
        ("Otto Muster", ["O. Muster", "Muster Otto"]),
    ]
    objects = {o["name"]: o["tax_person_id"] for o in property_objects(db_session, "jan")}
    assert objects["Mum's flat"] == people[0]["id"] and objects["My flat"] is None and len(objects) == 5
