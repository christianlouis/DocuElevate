"""Notes for a second brain (#1775): what they may show, that they are updated in place, and the AI text."""

import datetime as dt
import json
from contextlib import contextmanager
from unittest.mock import patch

import pytest
import yaml
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session, sessionmaker

from app.models import (
    AgentNote,
    Contract,
    ContractDocument,
    ContractPrice,
    DocumentFact,
    FileRecord,
    Project,
    ProjectDocument,
    UserIntegration,
)
from app.tasks import agent_notes as task
from app.utils import agent_notes as an

LONG_AGO = "2020-01-01"


def _doc(db: Session, *, owner: str = "alice", level: str | None = "B", **extra: object) -> FileRecord:
    count = db.query(FileRecord).count()
    metadata = {
        "title": f"Letter {count}",
        "absender": "Stadtwerke",
        "document_type": "Rechnung",
        "filename": f"2026-03-{count + 1:02d}_letter",
        "summary": f"Secret summary {count}",
    } | dict(extra.pop("metadata", {}))
    record = FileRecord(
        filehash=f"h{count}",
        original_filename=f"d{count}.pdf",
        local_filename=f"d{count}.pdf",
        file_size=1,
        owner_id=owner,
        protection_level=level,
        ai_metadata=json.dumps(metadata),
        **extra,
    )
    db.add(record)
    db.commit()
    return record


def _fact(db: Session, record: FileRecord, kind: str = "payment_due", status: str = "open") -> DocumentFact:
    fact = DocumentFact(
        file_id=record.id,
        owner_id=record.owner_id,
        kind=kind,
        due_date=dt.date(2026, 4, 1),
        amount_cents=12345,
        currency="EUR",
        payee="Stadtwerke",
        iban="encrypted-iban",
        label="Pay the invoice",
        status=status,
    )
    db.add(fact)
    db.commit()
    return fact


def _destination(db: Session, owner: str = "alice", **notes: object) -> UserIntegration:
    settings = {"actions": True, "summaries": True, "since": LONG_AGO, "folder": "/Brain"} | notes
    row = UserIntegration(
        owner_id=owner,
        direction="DESTINATION",
        integration_type="DROPBOX",
        name="Dropbox",
        config=json.dumps({"folder": "/Archive/{Eingangsjahr}", "notes": settings}),
        is_active=True,
    )
    db.add(row)
    db.commit()
    return row


def _contract(db: Session, *records: FileRecord, owner: str = "alice") -> Contract:
    contract = Contract(
        owner_id=owner,
        provider="Stadtwerke",
        provider_key="stadtwerke",
        reference="K-77",
        price_cents=5000,
        currency="EUR",
        period="month",
        cancel_by=dt.date(2026, 9, 30),
        status="active",
    )
    db.add(contract)
    db.flush()
    db.add_all(ContractDocument(contract_id=contract.id, file_id=r.id) for r in records)
    db.add(ContractPrice(contract_id=contract.id, price_cents=4500, currency="EUR", valid_until=dt.date(2025, 12, 31)))
    db.commit()
    return contract


def _project(db: Session, *records: FileRecord, owner: str = "alice", status: str = "confirmed") -> Project:
    project = Project(owner_id=owner, name="Dünenweg 32", kind="rental", status="active")
    db.add(project)
    db.flush()
    db.add_all(ProjectDocument(project_id=project.id, file_id=r.id, status=status) for r in records)
    db.commit()
    return project


@contextmanager
def _worker(db: Session):
    """Run the task on the test database and collect what it uploads as ``{(folder, name): text}``."""
    files: dict[tuple[str, str], str] = {}

    def upload(_itype: str, cfg: dict, _creds: dict, name: str, text: str, _task_id: str) -> dict:
        files[(cfg["folder"], name)] = text
        return {"status": "Completed"}

    factory = sessionmaker(autocommit=False, autoflush=False, bind=db.get_bind())
    with (
        patch.object(task, "SessionLocal", factory),
        patch.object(task, "_upload_text", side_effect=upload),
        patch.object(task, "ai_enabled_for_file", return_value=True),
        patch.object(task, "ask_model", return_value=("The price went up. [x](http://evil)", "m1")) as ask,
    ):
        yield files, ask
    db.expire_all()


def _header(text: str) -> dict:
    return yaml.safe_load(text.split("---\n")[1])


# ---- settings


@pytest.mark.unit
def test_notes_are_off_until_switched_on() -> None:
    assert an.notes_config({}) is None
    assert an.clean_notes({"actions": False, "summaries": False}) is None
    today = dt.date(2026, 12, 22)
    clean = an.clean_notes({"actions": True, "folder": " /Brain//Inbox/ "}, today)
    assert clean == {
        "actions": True,
        "summaries": False,
        "folder": "/Brain/Inbox",
        "ai_text": "off",
        "since": "2026-12-22",
    }


@pytest.mark.unit
@pytest.mark.parametrize(
    "raw",
    [
        "yes",
        {"actions": "yes"},
        {"actions": True, "folder": "../x"},
        {"actions": True, "folder": "/a/{Eingangsjahr}"},
        {"actions": True, "ai_text": "always"},
        {"actions": True, "since": "soon"},
        {"actions": True, "language": "xx"},
        {"actions": True, "language": ["de"]},
    ],
)
def test_unusable_settings_are_refused(raw: object) -> None:
    with pytest.raises(an.NotesConfigError):
        an.clean_notes(raw)
    assert an.notes_config({"notes": raw}) is None


@pytest.mark.unit
def test_folder_is_inside_the_destination_unless_chosen() -> None:
    notes = an.notes_config({"notes": {"actions": True}})
    assert notes is not None
    cfg = an.upload_config("DROPBOX", {"folder": "/Archive/{Eingangsjahr}"}, notes, "action:1", "en")
    assert cfg["folder"] == "/Archive/Notes/To do"
    notes.folder = "/Brain"
    assert an.upload_config("S3", {"bucket": "b"}, notes, "contract:1", "en")["folder_prefix"] == "Brain/Contracts"
    assert an.upload_config("EMAIL", {}, notes, "action:1", "en") is None


@pytest.mark.unit
@pytest.mark.parametrize(("account", "folder"), [(None, "/Brain/Zu erledigen"), ("en", "/Brain/To do")])
def test_language_is_the_account_or_the_one_of_the_switch(
    db_session: Session, account: str | None, folder: str
) -> None:
    _fact(db_session, _doc(db_session))
    destination = _destination(db_session, language="de")
    with _worker(db_session) as (files, _), patch("app.utils.default_tree._owner_locale", return_value=account):
        task.write_notes(destination.id)
    assert [path for path, _name in files] == [folder]


@pytest.mark.unit
def test_api_keeps_the_language_in_which_notes_were_switched_on(as_owner, db_session: Session) -> None:
    client = as_owner("alice")
    url = f"/api/integrations/{_destination(db_session, actions=False, summaries=False).id}"
    body = {"config": {"folder": "/A", "notes": {"actions": True}}}
    for header in ("de", "fr"):
        saved = client.put(url, json=body, headers={"Accept-Language": header}).json()["config"]["notes"]
        assert saved["language"] == "de"


# ---- action notes


@pytest.mark.unit
def test_action_note_is_written_once_and_marked_done_in_place(db_session: Session) -> None:
    record = _doc(db_session)
    fact = _fact(db_session, record)
    destination = _destination(db_session, summaries=False)
    with _worker(db_session) as (files, _):
        assert task.write_notes.run(destination.id)["written"] == 1
        [(where, text)] = files.items()
        assert where == ("/Brain/To do", f"To do {record.id}.md")
        assert _header(text)["status"] == "offen" and str(_header(text)["faellig"]) == "2026-04-01"
        assert "- [ ] 2026-04-01 · Payment due · 123.45 EUR" in text
        assert "encrypted-iban" not in text
        assert task.write_notes.run(destination.id)["written"] == 0  # nothing changed

        fact.status = "done"
        db_session.commit()
        files.clear()
        assert task.write_notes.run(destination.id)["written"] == 1
        assert _header(files[where])["status"] == "erledigt" and "- [x]" in files[where]


@pytest.mark.unit
def test_done_dismissed_and_other_kinds_start_no_note(db_session: Session) -> None:
    _fact(db_session, _doc(db_session), status="done")
    _fact(db_session, _doc(db_session), status="dismissed")
    _fact(db_session, _doc(db_session), kind="price_change")
    _fact(db_session, _doc(db_session, owner="bob"))
    destination = _destination(db_session)
    with _worker(db_session) as (files, _), patch.object(an.settings, "multi_user_enabled", True):
        task.write_notes.run(destination.id)
    assert files == {}


@pytest.mark.unit
@pytest.mark.parametrize("change", [{"level": "D2"}, {"level": None}, {"level": "B", "is_private": True}])
def test_protected_documents_give_header_data_only(db_session: Session, change: dict) -> None:
    record = _doc(db_session, **change)
    _fact(db_session, record)
    destination = _destination(db_session)
    with _worker(db_session) as (files, _):
        task.write_notes.run(destination.id)
    [text] = files.values()
    assert "Letter 0" in text
    for hidden in ("Secret summary", "Pay the invoice", "123.45", "2026-04-01"):
        assert hidden not in text


@pytest.mark.unit
def test_level_e_gives_nothing_and_empties_an_earlier_note(db_session: Session) -> None:
    record = _doc(db_session, level="E")
    _fact(db_session, record)
    _contract(db_session, record)
    _project(db_session, record)
    destination = _destination(db_session)
    with _worker(db_session) as (files, _):
        task.write_notes.run(destination.id)
        assert files == {}
        record.protection_level = "B"
        db_session.commit()
        task.write_notes.run(destination.id)
        assert len(files) == 3
        record.protection_level = "E"
        db_session.commit()
        assert task.write_notes.run(destination.id)["withdrawn"] == 3
        assert len(files) == 3  # the same files, now empty
        for text in files.values():
            assert "Letter" not in text and "Stadtwerke" not in text and _header(text)["status"] == "entfallen"
        assert task.write_notes.run(destination.id)["written"] == 0


@pytest.mark.unit
def test_a_document_the_destination_does_not_take_is_left_out(db_session: Session) -> None:
    record = _doc(db_session, level="C")
    _fact(db_session, record)
    destination = _destination(db_session)
    destination.config = json.dumps(json.loads(destination.config) | {"max_protection_level": "B"})
    db_session.commit()
    with _worker(db_session) as (files, _):
        task.write_notes.run(destination.id)
    assert files == {}


@pytest.mark.unit
def test_document_text_cannot_add_links_or_headings(db_session: Session) -> None:
    title = "![x](http://evil/a.png)\n# Heading [[Wiki]]"
    record = _doc(db_session, metadata={"title": title, "summary": "<script>1</script> [a](b)"})
    _fact(db_session, record)
    destination = _destination(db_session, summaries=False)
    with _worker(db_session) as (files, _):
        task.write_notes.run(destination.id)
    [text] = files.values()
    body = text.split("---\n", 2)[2]
    for active in ("![", "[[", "[a](", "\n# Heading"):
        assert active not in body
    assert "\\<script" in body


# ---- contracts and projects


@pytest.mark.unit
def test_contract_note_has_price_history_and_documents(db_session: Session) -> None:
    contract = _contract(db_session, _doc(db_session), _doc(db_session))
    destination = _destination(db_session, actions=False)
    with _worker(db_session) as (files, ask):
        task.write_notes.run(destination.id)
    text = files[("/Brain/Contracts", f"Stadtwerke - {contract.id}.md")]
    assert "50.00 EUR / month" in text and "45.00 EUR until 2025-12-31" in text
    assert "Letter 0" in text and "Letter 1" in text
    ask.assert_not_called()  # AI text is off


@pytest.mark.unit
def test_contract_details_stay_out_when_one_document_is_protected(db_session: Session) -> None:
    _contract(db_session, _doc(db_session), _doc(db_session, level="E"))
    destination = _destination(db_session, actions=False)
    with _worker(db_session) as (files, _):
        task.write_notes.run(destination.id)
    [text] = files.values()
    assert "Letter 0" in text
    for hidden in ("Letter 1", "50.00", "K-77", "2026-09-30"):
        assert hidden not in text


@pytest.mark.unit
def test_project_note_per_year_with_confirmed_documents_only(db_session: Session) -> None:
    this_year = _doc(db_session)
    _fact(db_session, this_year)
    earlier = _doc(db_session, metadata={"filename": "2024-05-05_old"})
    project = _project(db_session, this_year, earlier)
    db_session.add(ProjectDocument(project_id=project.id, file_id=_doc(db_session).id, status="suggested"))
    db_session.commit()
    destination = _destination(db_session, actions=False, since="2026-01-01")
    with _worker(db_session) as (files, _):
        task.write_notes.run(destination.id)
        [(where, text)] = files.items()
        assert where[0] == "/Brain/Projects" and "2026" in where[1]
        assert "Letter 0" in text and "Pay the invoice" in text
        assert "Letter 1" not in text and "Letter 2" not in text


@pytest.mark.unit
def test_nothing_of_another_person_gets_into_a_note(db_session: Session) -> None:
    foreign = _doc(db_session, owner="bob")
    _contract(db_session, foreign, owner="bob")
    _project(db_session, foreign, owner="bob")
    _project(db_session, foreign)  # a wrong link must not leak the document either
    destination = _destination(db_session)
    with _worker(db_session) as (files, _), patch.object(an.settings, "multi_user_enabled", True):
        task.write_notes.run(destination.id)
    assert files == {}


# ---- the AI text


@pytest.mark.unit
def test_ai_text_is_kept_and_dropped_with_its_documents(db_session: Session) -> None:
    first, second = _doc(db_session), _doc(db_session)
    _contract(db_session, first, second)
    destination = _destination(db_session, actions=False, ai_text="on")
    with _worker(db_session) as (files, ask):
        assert task.write_notes.run(destination.id)["ai_texts"] == 1
        [text] = files.values()
        assert "written by AI" in text and "The price went up." in text and "[x](" not in text
        assert task.write_notes.run(destination.id) == {
            "status": "Completed", "written": 0, "withdrawn": 0, "failed": 0, "ai_texts": 0, "left": 0,
        }  # fmt: skip
        # One of its documents gets stricter: the old text goes at once, also when the AI cannot be reached.
        second.protection_level = "D2"
        db_session.commit()
        ask.side_effect = RuntimeError("down")
        task.write_notes.run(destination.id)
        [text] = files.values()
        assert "The price went up." not in text and "Secret summary 1" not in text


@pytest.mark.unit
def test_ai_text_is_not_asked_again_when_the_upload_fails(db_session: Session) -> None:
    _contract(db_session, _doc(db_session))
    destination = _destination(db_session, actions=False, ai_text="on")
    with _worker(db_session) as (_, ask):
        with patch.object(task, "_upload_text", side_effect=RuntimeError("down")):
            assert task.write_notes.run(destination.id)["failed"] == 1
        assert task.write_notes.run(destination.id)["written"] == 1
        assert ask.call_count == 1


@pytest.mark.unit
def test_ai_sample_stops_after_five_and_respects_the_ai_switch(db_session: Session) -> None:
    for _ in range(7):
        _contract(db_session, _doc(db_session))
    destination = _destination(db_session, actions=False, ai_text="sample")
    with _worker(db_session) as (files, ask):
        with patch.object(task, "ai_enabled_for_file", return_value=False):
            assert task.write_notes.run(destination.id)["ai_texts"] == 0
        assert len(files) == 7
        assert task.plan(db_session, destination.id)["ai_texts"] == 5
        assert task.write_notes.run(destination.id)["ai_texts"] == 5
        assert task.write_notes.run(destination.id)["ai_texts"] == 0
        assert ask.call_count == 5


# ---- run and API


@pytest.mark.unit
def test_a_run_writes_a_slice_and_stops_at_a_broken_destination(db_session: Session) -> None:
    for _ in range(5):
        _fact(db_session, _doc(db_session))
    destination = _destination(db_session)
    with _worker(db_session) as (files, _), patch.object(task, "SLICE", 2):
        assert task.write_notes.run(destination.id)["left"] == 3
        assert len(files) == 2
        with patch.object(task, "_upload_text", side_effect=RuntimeError("down")):
            assert task.write_notes.run(destination.id)["failed"] == task.MAX_FAILURES
        task.write_notes.run(destination.id)
        task.write_notes.run(destination.id)
        assert len(files) == 5 and db_session.query(AgentNote).count() == 5


@pytest.mark.unit
def test_hourly_run_takes_only_destinations_with_notes(db_session: Session) -> None:
    on = _destination(db_session)
    _destination(db_session, actions=False, summaries=False)
    with _worker(db_session), patch.object(task.write_notes, "delay") as delay:
        assert task.write_all_notes.run() == 1
    delay.assert_called_once_with(on.id)


@pytest.fixture
def as_owner(client: TestClient):
    from app.api.integrations import _get_owner_id
    from app.main import app

    def _as(owner: str) -> TestClient:
        app.dependency_overrides[_get_owner_id] = lambda: owner
        return client

    yield _as
    app.dependency_overrides.pop(_get_owner_id, None)


@pytest.mark.unit
def test_api_counts_first_and_keeps_the_start_day(as_owner, db_session: Session) -> None:
    client = as_owner("alice")
    record = _doc(db_session, created_at=dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=30))
    _fact(db_session, record)
    destination = _destination(db_session, actions=False, summaries=False)
    url = f"/api/integrations/{destination.id}"
    assert client.post(f"{url}/notes", json={}).status_code == 409
    today = dt.date.today().isoformat()
    notes = {"actions": True, "folder": "/Brain", "since": LONG_AGO}
    saved = client.put(url, json={"config": {"folder": "/A", "notes": notes}}).json()["config"]["notes"]
    assert saved["since"] == today  # the form cannot widen it
    with patch.object(task, "queue_notes", return_value=True) as queue:
        assert client.post(f"{url}/notes", json={"days": 10}).json()["actions"] == 0
        counted = client.post(f"{url}/notes", json={"days": 90}).json()
        assert (counted["actions"], counted["new_or_changed"], counted["dry_run"]) == (1, 1, True)
        queue.assert_not_called()
        assert client.post(f"{url}/notes", json={"days": 90, "apply": True}).json()["queued"] is True
        queue.assert_called_once_with(destination.id)
    db_session.expire_all()
    widened = json.loads(destination.config)["notes"]["since"]
    assert widened < today
    again = client.put(url, json={"config": {"folder": "/A", "notes": notes}}).json()["config"]["notes"]
    assert again["since"] == widened
    assert as_owner("bob").post(f"{url}/notes", json={}).status_code == 404


@pytest.mark.unit
def test_api_refuses_notes_without_folders_or_with_a_bad_path(as_owner, db_session: Session) -> None:
    client = as_owner("alice")
    url = f"/api/integrations/{_destination(db_session).id}"
    assert client.put(url, json={"config": {"notes": {"actions": True, "folder": "../x"}}}).status_code == 400
    mail = {"recipient": "a@example.com", "notes": {"actions": True}}
    body = {"direction": "DESTINATION", "integration_type": "EMAIL", "name": "Mail", "config": mail}
    with patch("app.api.integrations._check_quota"):
        assert client.post("/api/integrations/", json=body).status_code == 400
