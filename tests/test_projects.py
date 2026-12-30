"""Projects (#1564): marks, suggestions, learning from decisions, and that nobody sees another person's projects."""

import json

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.config import settings
from app.models import Contract, FileRecord, Project, ProjectDocument, ProjectIdentifier
from app.utils import projects as pj
from app.utils.tribe_scope import ensure_document_scope

HOUSE = "Dünenweg 32"
LETTERHEAD = (
    "Hausverwaltung Nordlicht\nKontorplatz 1\n20000 Musterstadt\n\nAlex Beispiel\nAhornallee 7\n20000 Musterstadt\n"
)


def _doc(
    db: Session,
    body: str,
    *,
    owner: str = "alice",
    sender: str = "Hausverwaltung Nordlicht",
    recipient: str = "Alex Beispiel",
    number: str | None = None,
    level: str | None = "B",
    **metadata: object,
) -> FileRecord:
    count = db.query(FileRecord).count()
    record = FileRecord(
        filehash=f"h{count}",
        original_filename=f"d{count}.pdf",
        local_filename=f"d{count}.pdf",
        file_size=1,
        owner_id=owner,
        document_title=f"Letter {count}",
        ocr_text=LETTERHEAD.replace("Hausverwaltung Nordlicht", sender) + body,
        protection_level=level,
        ai_metadata=json.dumps(
            {"correspondent": sender, "empfaenger": recipient, "reference_number": number} | metadata
        ),
    )
    db.add(record)
    db.flush()
    record.tenant_id, record.tribe_id = ensure_document_scope(db, owner)
    db.commit()
    return record


def _project(db: Session, name: str = "House", address: str | None = HOUSE, owner: str = "alice") -> Project:
    project = pj.create_project(db, owner, name, address=address)
    db.commit()
    return project


def _status(db: Session, project: Project, record: FileRecord) -> str | None:
    row = db.query(ProjectDocument).filter_by(project_id=project.id, file_id=record.id).first()
    return row.status if row else None


# ---- marks


@pytest.mark.unit
@pytest.mark.parametrize(
    "text",
    ["Objekt: Dünenstraße 32", "Duenenstrasse 32", "DÜNENSTR. 32, 1. OG", "Dünen-Str. 32", "Dünen Straße\n32"],
)
def test_one_address_in_all_spellings(text: str) -> None:
    mark = ProjectIdentifier(kind="address", value="Dünenstr. 32", value_key=pj.address_key("Dünenstr. 32"))
    assert pj.mark_matches(mark, pj.document_text(None, {}, text))


@pytest.mark.unit
@pytest.mark.parametrize(
    "text", ["Dünenstraße 320", "Dünenstraße 32a", "Dünenstraße 32 b", "Neudünenstraße 32", "Dünenstraße"]
)
def test_another_house_is_not_the_address(text: str) -> None:
    mark = ProjectIdentifier(kind="address", value="Dünenstr. 32", value_key=pj.address_key("Dünenstr. 32"))
    assert not pj.mark_matches(mark, pj.document_text(None, {}, text))


@pytest.mark.unit
def test_streets_are_found_as_written() -> None:
    assert pj.street_of("WEG Gartenweg 5, 20000 Musterstadt") == "Gartenweg 5"
    assert pj.street_of("Objekt Neue Straße 3a") == "Neue Straße 3a"
    assert pj.street_of("The flat at 12 Main Street") == "12 Main Street"
    assert pj.street_of("Rechnung 2026 über 15 Euro") is None
    assert pj.address_key("Neue Straße 3") == pj.address_key("Neue Str. 3") == "neuestr3"


@pytest.mark.unit
@pytest.mark.parametrize(
    ("kind", "value"),
    [("number", "12"), ("number", "abcdef"), ("address", "Musterstadt"), ("name", "a"), ("x", "abcdef")],
)
def test_marks_that_match_everything_are_refused(kind: str, value: str) -> None:
    with pytest.raises(pj.ProjectError):
        pj.clean_mark(kind, value)


@pytest.mark.integration
def test_address_blocks_of_recipient_and_sender_do_not_count(db_session: Session) -> None:
    home = _project(db_session, "Home", "Ahornallee 7")
    office = _project(db_session, "Office", "Kontorplatz 1")
    plain = _doc(db_session, "Guten Tag, anbei die Rechnung.")
    about = _doc(db_session, "Guten Tag,\n\nam Haus\nAhornallee 7\nwird gebaut.")
    greeting = _doc(db_session, "Sehr geehrte Alex Beispiel,\nAhornallee 7 wird gebaut.")
    window = _doc(db_session, "Hausverwaltung Nordlicht · Ahornallee 7 · 20000 Musterstadt")
    for record in (plain, about, greeting, window):
        pj.assign_document(db_session, record)
    db_session.commit()
    assert _status(db_session, home, plain) is None and _status(db_session, office, plain) is None
    assert _status(db_session, home, about) == _status(db_session, home, greeting) == "suggested"
    assert _status(db_session, home, window) is None


# ---- one document


@pytest.mark.integration
def test_document_can_be_suggested_for_several_projects_and_a_sender_alone_is_not_enough(db_session: Session) -> None:
    house, garden, other = (
        _project(db_session),
        _project(db_session, "Garden", "Gartenweg 5"),
        _project(db_session, "Other", None),
    )
    pj.add_mark(db_session, other, "sender", "Hausverwaltung Nordlicht GmbH")
    record = _doc(db_session, "Text\nObjekte Dünenweg 32 und Gartenweg 5")
    assert len(pj.assign_document(db_session, record)) == 2
    db_session.commit()
    assert _status(db_session, house, record) == _status(db_session, garden, record) == "suggested"
    pj.add_mark(db_session, other, "person", "Kim Muster")
    both = _doc(db_session, "Miteigentümer: Muster, Kim")
    pj.assign_document(db_session, both)
    db_session.commit()
    assert _status(db_session, other, both) == "suggested"
    assert pj.assign_document(db_session, record) == []


@pytest.mark.integration
def test_number_is_found_with_spaces_and_not_inside_another_number(db_session: Session) -> None:
    project = _project(db_session, address=None)
    pj.add_mark(db_session, project, "number", "4711-0815")
    good, bad = _doc(db_session, "Zähler 4711 0815"), _doc(db_session, "Zähler 947110815")
    for record in (good, bad):
        pj.assign_document(db_session, record)
    db_session.commit()
    assert _status(db_session, project, good) == "suggested" and _status(db_session, project, bad) is None


@pytest.mark.integration
def test_three_confirmations_assign_and_a_rejection_stops_it(db_session: Session) -> None:
    project = _project(db_session)
    body = "Guten Tag\nObjekt Dünenweg 32"
    records = [_doc(db_session, body) for _ in range(3)]
    for record in records:
        assert pj.assign_document(db_session, record)[0].status == "suggested"
        db_session.commit()
        pj.decide(db_session, project, [record], confirm=True)
        db_session.commit()
    automatic = _doc(db_session, body)
    row = pj.assign_document(db_session, automatic)[0]
    assert (row.status, row.source) == ("confirmed", "rule")
    db_session.commit()

    pj.decide(db_session, project, [automatic], confirm=False)
    db_session.commit()
    assert pj.assign_document(db_session, _doc(db_session, body))[0].status == "suggested"
    # Changing one's mind takes the earlier decision back instead of counting twice.
    pj.decide(db_session, project, [automatic], confirm=True)
    mark = db_session.query(ProjectIdentifier).filter_by(kind="address").one()
    assert (mark.confirmed, mark.rejected) == (4, 0)


@pytest.mark.integration
def test_learns_contract_numbers_but_not_invoice_numbers(db_session: Session) -> None:
    project = _project(db_session, address=None)
    db_session.add(
        Contract(owner_id="alice", provider="Power", provider_key="power", reference="V-555-1", reference_key="v5551")
    )
    invoice = _doc(db_session, "x", sender="Tischlerei Holz", number="RE-2026-001")
    contract = _doc(db_session, "x", sender="Power", number="V-555-1")
    first, second = (_doc(db_session, "x", sender="Water", number="K 77 88 99") for _ in range(2))
    pj.decide(db_session, project, [invoice, contract, first, second], confirm=True)
    db_session.commit()
    marks = {(m.kind, m.value) for m in db_session.query(ProjectIdentifier)}
    assert marks == {
        ("sender", "Tischlerei Holz"), ("sender", "Power"), ("sender", "Water"),
        ("number", "V-555-1"), ("number", "K 77 88 99"),
    }  # fmt: skip
    # A sender is worth a suggestion after three confirmed documents, never more.
    pj.decide(db_session, project, [_doc(db_session, "x", sender="Water") for _ in range(2)], confirm=True)
    water = db_session.query(ProjectIdentifier).filter_by(value="Water").one()
    water.confirmed = 9
    assert pj.assign_document(db_session, _doc(db_session, "x", sender="Water"))[0].status == "suggested"


# ---- new projects


@pytest.mark.integration
def test_suggests_an_address_several_senders_write_about(db_session: Session) -> None:
    about = "Guten Tag\nObjekt Dünenweg 32"
    files = [
        _doc(db_session, about, number="WEG-9001"),
        _doc(db_session, about, number="WEG-9001"),
        _doc(db_session, about, sender="Stadtwerke"),
    ]
    for _ in range(3):
        _doc(db_session, "Guten Tag\n\n\n\nBaustelle Einzelweg 9", sender="Only One")
        _doc(db_session, "Guten Tag", sender="Stadtwerke")
        _doc(db_session, about, owner="bob")
    assert pj.suggest_projects(db_session, "alice") == 1
    db_session.commit()
    project = db_session.query(Project).one()
    assert (project.name, project.status, project.owner_id) == (HOUSE, "suggested", "alice")
    linked = {r.file_id for r in db_session.query(ProjectDocument).filter_by(status="suggested")}
    assert linked == {f.id for f in files}
    marks = {(m.kind, m.value) for m in db_session.query(ProjectIdentifier)}
    assert marks == {("address", HOUSE), ("sender", "Hausverwaltung Nordlicht"), ("number", "WEG-9001")}
    # A suggested project assigns nothing yet, and a refused one does not come back.
    assert pj.assign_document(db_session, _doc(db_session, about)) == []
    project.status = "dismissed"
    db_session.commit()
    assert pj.suggest_projects(db_session, "alice") == 0


@pytest.mark.integration
def test_home_address_is_not_a_suggestion(db_session: Session) -> None:
    for index in range(40):
        body = "Guten Tag\n\n\n\nLieferung an Heimweg 3" if index < 25 else "Guten Tag"
        _doc(db_session, body, sender=f"Shop {index % 5}")
    assert pj.suggest_projects(db_session, "alice") == 0


@pytest.mark.integration
def test_large_archive_needs_more_senders(db_session: Session, monkeypatch) -> None:
    monkeypatch.setattr(pj, "LARGE_ARCHIVE", 40)
    for index in range(80):
        about = {0: "Objekt Dünenweg 32", 1: "Sitz Gartenweg 5"}.get(index // 6, "Guten Tag")
        _doc(
            db_session,
            f"Guten Tag\n{about}",
            sender=f"Firm {'ABCDEF'[index % 6] * 4}" if index < 6 else f"Firm {'AB'[index % 2] * 4}",
        )
    assert pj.suggest_projects(db_session, "alice") == 1
    db_session.commit()
    assert db_session.query(Project).one().name == HOUSE


@pytest.mark.integration
def test_match_project_finds_the_archive(db_session: Session) -> None:
    found = _doc(db_session, "Guten Tag\nObjekt Dünenweg 32")
    _doc(db_session, "Guten Tag\nObjekt Dünenweg 32", owner="bob")
    project = _project(db_session)
    assert pj.match_project(db_session, project) == {"suggested": 1, "confirmed": 0}
    db_session.commit()
    assert _status(db_session, project, found) == "suggested"
    assert pj.match_project(db_session, project) == {"suggested": 0, "confirmed": 0}


@pytest.mark.integration
def test_context_profile_properties_are_projects(db_session: Session) -> None:
    other = _project(db_session, "Renovation", None)
    pj.replace_property_objects(db_session, "alice", [{"name": "Flat", "address": HOUSE, "kind": "rental"}])
    db_session.commit()
    flat = db_session.query(Project).filter_by(name="Flat").one()
    assert pj.property_objects(db_session, "alice") == [
        {"id": flat.id, "name": "Flat", "address": HOUSE, "kind": "rental", "tax_person_id": None}
    ]
    pj.replace_property_objects(db_session, "alice", [])
    db_session.commit()
    assert pj.property_objects(db_session, "alice") == []
    assert {p.name: p.status for p in db_session.query(Project)} == {"Renovation": "active", "Flat": "archived"}
    pj.replace_property_objects(db_session, "alice", [{"name": "flat", "address": "", "kind": "own_use"}])
    db_session.commit()
    assert db_session.query(Project).count() == 2 and other.status == "active"


@pytest.mark.integration
def test_companion_file_names_only_confirmed_projects(db_session: Session) -> None:
    from app.utils.agent_sidecar import render_sidecar

    record = _doc(db_session, "x")
    one, two = _project(db_session, "One", None), _project(db_session, "Two", None)
    pj.decide(db_session, one, [record], confirm=True)
    db_session.add(ProjectDocument(project_id=two.id, file_id=record.id, status="suggested"))
    db_session.commit()
    names = pj.names_for_file(db_session, record)
    assert names == ["One"]
    assert 'projekt: "One"' in render_sidecar(record, base_url="", projects=names)
    assert "projekt: null" in render_sidecar(record, base_url="")


# ---- API


@pytest.fixture
def as_user(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(settings, "multi_user_enabled", True)
    for name in ("queue_match", "queue_suggestions", "queue_context_mirror"):
        monkeypatch.setattr(f"app.api.projects.{name}", lambda *_: True)

    def login(user: str) -> None:
        monkeypatch.setattr("app.auth.get_current_user", lambda request: {"sub": user})

    return login


@pytest.mark.integration
def test_api_round_trip(client: TestClient, db_session: Session, as_user) -> None:
    as_user("alice")
    record = _doc(db_session, "x")
    body = {"name": "House", "address": HOUSE, "marks": [{"kind": "person", "value": "Kim Muster"}]}
    created = client.post("/api/projects", json=body)
    assert created.status_code == 201, created.text
    pid = created.json()["id"]
    assert [m["kind"] for m in created.json()["marks"]] == ["address", "person"]
    assert client.get(f"/api/files/{record.id}/projects").json()["available"] == [{"id": pid, "name": "House"}]

    done = client.post(f"/api/projects/{pid}/documents", json={"file_ids": [record.id]}).json()
    assert done["changed"] == 1 and done["documents"] == 1
    listing = client.get(f"/api/projects/{pid}/documents").json()
    assert listing["total"] == 1 and listing["documents"][0]["id"] == record.id
    assert client.get(f"/api/files/{record.id}/projects").json()["projects"][0]["status"] == "confirmed"

    mark = done["marks"][1]["id"]
    assert client.delete(f"/api/projects/{pid}/marks/{mark}").status_code == 200
    changed = client.patch(f"/api/projects/{pid}", json={"address": "Gartenweg 5"}).json()
    assert [m["value"] for m in changed["marks"] if m["kind"] == "address"] == ["Gartenweg 5"]
    assert client.post(f"/api/projects/{pid}/marks", json={"kind": "number", "value": "1"}).status_code == 422
    assert client.patch(f"/api/projects/{pid}", json={"status": "dismissed"}).status_code == 422
    assert client.patch(f"/api/projects/{pid}", json={"status": "archived"}).json()["status"] == "archived"
    assert client.get("/api/projects").json()["projects"] == []
    assert len(client.get("/api/projects?status=all").json()["projects"]) == 1
    assert client.post(f"/api/projects/{pid}/documents", json={"file_ids": [record.id]}).status_code == 409


@pytest.mark.integration
def test_all_suggestions_at_once(client: TestClient, db_session: Session, as_user) -> None:
    as_user("alice")
    for _ in range(3):
        _doc(db_session, "Guten Tag\nObjekt Dünenweg 32")
    project = _project(db_session)
    pj.match_project(db_session, project)
    db_session.commit()
    done = client.post(f"/api/projects/{project.id}/documents", json={"all_suggested": True}).json()
    assert (done["documents"], done["suggested_documents"], done["changed"]) == (3, 0, 3)
    assert next(m for m in done["marks"] if m["kind"] == "address")["automatic"] is True


@pytest.mark.integration
def test_another_person_reaches_nothing(client: TestClient, db_session: Session, as_user) -> None:
    project, record = _project(db_session), _doc(db_session, "x")
    mark = db_session.query(ProjectIdentifier).one()
    theirs = _project(db_session, "Theirs", None, owner="bob")
    as_user("bob")
    url = f"/api/projects/{project.id}"
    assert [p["id"] for p in client.get("/api/projects").json()["projects"]] == [theirs.id]
    assert client.patch(url, json={"name": "x"}).status_code == 404
    assert client.get(f"{url}/documents").status_code == 404
    assert client.post(f"{url}/documents", json={"file_ids": [record.id]}).status_code == 404
    assert client.post(f"{url}/marks", json={"kind": "name", "value": "Something"}).status_code == 404
    assert client.delete(f"{url}/marks/{mark.id}").status_code == 404
    assert client.get(f"/api/files/{record.id}/projects").status_code == 404
    # Nor can they put somebody else's document into their own project.
    assert client.post(f"/api/projects/{theirs.id}/documents", json={"file_ids": [record.id]}).status_code == 404
    assert client.delete(f"/api/projects/{theirs.id}/marks/{mark.id}").status_code == 404


@pytest.mark.integration
def test_level_e_does_not_exist_for_limited_tokens(
    client: TestClient, db_session: Session, as_user, monkeypatch
) -> None:
    as_user("alice")
    project = _project(db_session)
    secret = _doc(db_session, "x", level="E")
    pj.decide(db_session, project, [secret], confirm=True)
    db_session.commit()
    assert client.get(f"/api/projects/{project.id}/documents").json()["total"] == 1
    monkeypatch.setattr("app.utils.user_scope.is_limited_token", lambda request: True)
    assert client.get(f"/api/projects/{project.id}/documents").json()["total"] == 0
    assert client.get("/api/projects").json()["projects"][0]["documents"] == 0
    assert client.get(f"/api/files/{secret.id}/projects").status_code == 404


@pytest.mark.unit
def test_limited_tokens_only_read() -> None:
    from app.utils.token_scopes import token_allows

    assert token_allows(["read"], "GET", "/api/projects") and token_allows(["read"], "GET", "/api/projects/3/documents")
    assert not token_allows(["read"], "POST", "/api/projects/3/documents")
    assert not token_allows(["read"], "PATCH", "/api/projects/3")


@pytest.mark.integration
def test_page_renders(client: TestClient, as_user) -> None:
    as_user("alice")
    response = client.get("/projects")
    assert response.status_code == 200 and "projectsPage" in response.text


@pytest.mark.integration
def test_tasks(db_session: Session, monkeypatch) -> None:
    from sqlalchemy.orm import sessionmaker

    from app.tasks import projects as task

    monkeypatch.setattr(task, "SessionLocal", sessionmaker(bind=db_session.get_bind()))
    for sender in ("A Company", "B Company", "C Company"):
        _doc(db_session, "Guten Tag\nObjekt Dünenweg 32", sender=sender)
    queued: list[str] = []
    monkeypatch.setattr(task.suggest_projects_for_owner, "delay", queued.append)
    assert task.suggest_projects_for_all() == 1 and queued == ["alice"]
    assert task.suggest_projects_for_owner("alice") == 1
    project = db_session.query(Project).one()
    assert task.match_project_documents(project.id) == {"suggested": 0, "confirmed": 0}
    monkeypatch.setattr(settings, "project_suggestions_enabled", False)
    assert task.suggest_projects_for_all() == 0
