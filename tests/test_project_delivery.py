"""Extra destinations for projects, and suggestions by similarity and AI (#1564, part 2)."""

import json
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session, sessionmaker

from app.models import FileProcessingStep, FileRecord, Project, ProjectDocument, UserIntegration
from app.tasks import projects as project_tasks
from app.tasks import send_to_all
from app.tasks.upload_to_user_integration import upload_to_user_integration
from app.utils import project_delivery as pd
from app.utils import project_similar as ps
from app.utils.destination_rules import describe_skip, skip_message
from app.utils.tribe_scope import ensure_document_scope


def _doc(
    db: Session, path: Path | None = None, owner: str = "alice", vector: list | None = None, **extra
) -> FileRecord:
    count = db.query(FileRecord).count()
    if path is not None:
        path = path / f"d{count}.pdf"
        path.write_bytes(b"%PDF-1.4")
    record = FileRecord(
        **{
            "filehash": f"h{count}",
            "original_filename": f"d{count}.pdf",
            "local_filename": str(path or f"d{count}.pdf"),
            "file_size": 1,
            "owner_id": owner,
            "document_title": f"Letter {count}",
            "protection_level": "B",
            "embedding": json.dumps(vector) if vector else None,
            "embedding_model": "m1" if vector else None,
            "ai_metadata": json.dumps({"title": f"Letter {count}", "summary": f"Summary {count}"}),
        }
        | extra
    )
    db.add(record)
    db.flush()
    record.tenant_id, record.tribe_id = ensure_document_scope(db, owner)
    db.commit()
    return record


def _project(db: Session, *records: FileRecord, owner: str = "alice", status: str = "active") -> Project:
    project = Project(owner_id=owner, name="Dünenweg 32", kind="rental", status=status)
    db.add(project)
    db.flush()
    db.add_all(ProjectDocument(project_id=project.id, file_id=r.id, status="confirmed") for r in records)
    db.commit()
    return project


def _destination(db: Session, project: Project | None = None, owner: str = "alice", **config) -> UserIntegration:
    config = {"folder": "/Shared"} | ({"project_ids": [project.id]} if project else {}) | config
    row = UserIntegration(
        owner_id=owner,
        direction="DESTINATION",
        integration_type="DROPBOX",
        name="Shared folder",
        config=json.dumps(config),
        is_active=True,
    )
    db.add(row)
    db.commit()
    return row


def _factory(db: Session):
    return sessionmaker(autocommit=False, autoflush=False, bind=db.get_bind())


@pytest.fixture
def uploads():
    with patch.object(upload_to_user_integration, "delay") as delay:
        yield delay


@pytest.fixture
def signed_in(client: TestClient):
    with patch("app.api.projects.get_current_owner_id", side_effect=lambda _request: signed_in_as[0]):
        from app.api.integrations import _get_owner_id
        from app.main import app

        signed_in_as = ["alice"]
        app.dependency_overrides[_get_owner_id] = lambda: signed_in_as[0]
        yield client, signed_in_as
        app.dependency_overrides.pop(_get_owner_id, None)


# ---- which documents go there


@pytest.mark.unit
def test_only_documents_of_the_project_go_to_its_destination(db_session: Session, uploads, tmp_path) -> None:
    inside, outside = _doc(db_session, tmp_path), _doc(db_session, tmp_path)
    project = _project(db_session, inside)
    destination = _destination(db_session, project)
    assert pd.queue_for_files(db_session, "alice", [inside.id, outside.id]) == 1
    uploads.assert_called_once_with(inside.local_filename, destination.id, inside.id)


@pytest.mark.unit
@pytest.mark.parametrize("extra", [{"is_private": True}, {"protection_level": "E"}, {"superseded_by_id": 1}])
def test_protected_and_replaced_documents_stay_out(db_session: Session, uploads, tmp_path, extra: dict) -> None:
    _doc(db_session)
    _destination(db_session, _project(db_session, _doc(db_session, tmp_path, **extra)))
    assert pd.queue_for_files(db_session, "alice", [2]) == 0


@pytest.mark.unit
def test_blocked_when_undecided_archived_foreign_or_unusable(db_session: Session) -> None:
    record = _doc(db_session)
    project = _project(db_session, record)
    limit = {"project_ids": [project.id]}
    assert not pd.blocked(db_session, limit, record, "alice")
    assert not pd.blocked(db_session, {}, record, "bob")  # a normal destination is not affected
    assert pd.blocked(db_session, limit, record, "bob")
    for broken in ([], "1", [True], {}):
        assert pd.blocked(db_session, {"project_ids": broken}, record, "alice")
    project.status = "archived"
    db_session.commit()
    assert pd.blocked(db_session, limit, record, "alice")
    project.status = "active"
    db_session.query(ProjectDocument).update({"status": "suggested"})
    db_session.commit()
    assert pd.blocked(db_session, limit, record, "alice")


@pytest.mark.unit
def test_the_upload_itself_checks_again(db_session: Session, tmp_path) -> None:
    record = _doc(db_session, tmp_path)
    destination = _destination(db_session, _project(db_session))
    module = "app.tasks.upload_to_user_integration"
    with (
        patch(f"{module}.SessionLocal", _factory(db_session)),
        patch(f"{module}.log_task_progress") as log,
        patch.dict(f"{module}._UPLOAD_HANDLERS", {"DROPBOX": None}),
    ):
        result = upload_to_user_integration.run(record.local_filename, destination.id, record.id)
    assert result == {"status": "Skipped", "reason": "rule"}
    text = describe_skip(log.call_args.args[3], "en")
    assert text and "project" in text
    assert describe_skip(skip_message(pd.NOT_IN_PROJECT), "de") != text


@pytest.mark.unit
def test_normal_filing_ignores_project_destinations(db_session: Session, uploads, tmp_path) -> None:
    record = _doc(db_session, tmp_path)
    project = _project(db_session, record)
    shared = _destination(db_session, project)
    with patch.object(send_to_all, "SessionLocal", _factory(db_session)):
        assert send_to_all.get_user_destination_count("alice") == 0  # so the usual route is still used
        normal = _destination(db_session)
        assert send_to_all.get_user_destination_count("alice") == 1
        with patch.object(send_to_all, "log_task_progress"):
            send_to_all.send_to_user_destinations.run(record.local_filename, "alice", record.id)
        assert [call.args[1] for call in uploads.call_args_list] == [normal.id]
        uploads.reset_mock()
        with patch.object(send_to_all.send_to_user_destinations, "delay") as usual:
            send_to_all.dispatch_document_destinations(record.local_filename, "alice", record.id)
        usual.assert_called_once()
        assert [call.args[1] for call in uploads.call_args_list] == [shared.id]


@pytest.mark.unit
def test_no_files_about_other_documents_in_a_shared_folder(db_session: Session) -> None:
    from app.tasks.agent_notes import load_destination
    from app.tasks.agent_sidecar import _load_destination

    project = _project(db_session)
    extra = {"agent_sidecar": True, "notes": {"actions": True, "since": "2026-01-01"}}
    shared, normal = _destination(db_session, project, **extra), _destination(db_session, **extra)
    assert _load_destination(db_session, shared.id) is None and load_destination(db_session, shared.id) is None
    assert _load_destination(db_session, normal.id) and load_destination(db_session, normal.id)


@pytest.mark.unit
def test_a_project_folder_is_not_shown_as_the_place_of_new_documents(db_session: Session) -> None:
    from app.services.document_places import places_for

    _destination(db_session, _project(db_session))
    assert places_for(db_session, "alice") == []
    _destination(db_session, folder="/Post")
    assert [place.label for place in places_for(db_session, "alice")] == ["Dropbox › Post"]


# ---- API


@pytest.mark.unit
def test_a_yes_sends_the_copy_and_a_no_does_not(signed_in, db_session: Session, uploads, tmp_path) -> None:
    client, _ = signed_in
    first, second = _doc(db_session, tmp_path), _doc(db_session, tmp_path)
    project = _project(db_session)
    _destination(db_session, project)
    url = f"/api/projects/{project.id}/documents"
    assert client.post(url, json={"file_ids": [first.id], "belongs": True}).status_code == 200
    assert [call.args[2] for call in uploads.call_args_list] == [first.id]
    client.post(url, json={"file_ids": [second.id], "belongs": False})
    assert uploads.call_count == 1


@pytest.mark.unit
def test_earlier_documents_are_counted_before_they_are_sent(signed_in, db_session: Session, uploads, tmp_path) -> None:
    client, person = signed_in
    records = [_doc(db_session, tmp_path) for _ in range(3)]
    project = _project(db_session, *records)
    destination = _destination(db_session, project)
    step = f"upload_to_user_integration_{destination.id}"
    db_session.add(FileProcessingStep(file_id=records[0].id, step_name=step, status="success"))
    db_session.commit()
    url = f"/api/projects/{project.id}/deliver"
    assert client.post(url, json={}).json() == {"documents": 2, "queued": 0, "slice": pd.SLICE, "dry_run": True}
    uploads.assert_not_called()
    with patch("app.api.projects.SLICE", 1):
        assert client.post(url, json={"apply": True}).json()["queued"] == 1
    assert [call.args[2] for call in uploads.call_args_list] == [records[2].id]
    [listed] = client.get("/api/projects").json()["projects"]
    assert listed["destinations"] == ["Shared folder"]
    person[0] = "bob"
    assert client.post(url, json={}).status_code == 404


@pytest.mark.unit
def test_a_destination_takes_own_projects_only_and_no_notes(signed_in, db_session: Session) -> None:
    client, _ = signed_in
    own, foreign = _project(db_session), _project(db_session, owner="bob")
    url = f"/api/integrations/{_destination(db_session).id}"
    saved = client.put(url, json={"config": {"folder": "/A", "project_ids": [own.id, own.id]}})
    assert saved.json()["config"]["project_ids"] == [own.id]
    for bad in ([foreign.id], ["1"], "1", [999]):
        assert client.put(url, json={"config": {"project_ids": bad}}).status_code == 400
    both = {"project_ids": [own.id], "notes": {"actions": True}}
    assert client.put(url, json={"config": both}).status_code == 400
    assert client.put(url, json={"config": {"folder": "/A", "project_ids": []}}).json()["config"] == {"folder": "/A"}


@pytest.mark.unit
def test_documents_a_trusted_mark_assigns_are_sent(db_session: Session, uploads, tmp_path) -> None:
    record = _doc(db_session, tmp_path)
    project = _project(db_session)
    destination = _destination(db_session, project)

    def assign(db: Session, _project: Project, confirmed: list[int]) -> dict[str, int]:
        db.add(ProjectDocument(project_id=project.id, file_id=record.id, status="confirmed"))
        confirmed.append(record.id)
        return {"confirmed": 1, "suggested": 0}

    with (
        patch.object(project_tasks, "SessionLocal", _factory(db_session)),
        patch.object(project_tasks, "match_project", side_effect=assign),
    ):
        project_tasks.match_project_documents.run(project.id)
    uploads.assert_called_once_with(record.local_filename, destination.id, record.id)


# ---- similarity and AI


NEAR, FAR = [1.0, 0.05, 0.0], [0.0, 0.0, 1.0]


def _archive(db: Session, inside: int, others_near: int = 0) -> Project:
    project = _project(db, *[_doc(db, vector=NEAR) for _ in range(inside)])
    for _ in range(others_near):
        _doc(db, vector=[1.0, 0.0, 0.0])
    for _ in range(5):
        _doc(db, vector=FAR)
    return project


@pytest.mark.unit
def test_a_similar_document_is_suggested_once_and_never_assigned(db_session: Session) -> None:
    project = _archive(db_session, 5)
    record = _doc(db_session, vector=NEAR)
    row = ps.suggest_for(db_session, record, use_ai=False)
    db_session.commit()
    assert row is not None and (row.project_id, row.status, row.source) == (project.id, "suggested", "similar")
    assert json.loads(row.reason)[0]["value"].startswith("Letter")
    assert ps.suggest_for(db_session, record, use_ai=False) is None


@pytest.mark.unit
@pytest.mark.parametrize(
    ("inside", "record"),
    [
        (4, {"vector": NEAR}),  # too few documents to speak for the project
        (5, {"vector": FAR}),
        (5, {"vector": None}),
        (5, {"vector": NEAR, "protection_level": "E"}),
        (5, {"vector": NEAR, "owner": "bob"}),
        (5, {"vector": NEAR, "embedding_model": "another"}),
    ],
)
def test_no_suggestion_without_a_clear_answer(db_session: Session, inside: int, record: dict) -> None:
    _archive(db_session, inside)
    with patch.object(ps, "ask_model") as ask:
        assert ps.suggest_for(db_session, _doc(db_session, **record), use_ai=False) is None
    ask.assert_not_called()


@pytest.mark.unit
def test_ai_answers_only_unclear_cases_and_only_with_a_known_project(db_session: Session) -> None:
    project = _archive(db_session, 5, others_near=5)
    vector = [1.0, 0.02, 0.0]
    with patch.object(ps, "ai_enabled_for_file", return_value=True), patch.object(ps, "ask_model") as ask:
        for answer in ("0", "999", "I think 1", None):
            ask.return_value = (answer, "m1")
            assert ps.suggest_for(db_session, _doc(db_session, vector=vector), use_ai=True) is None
        assert ask.call_count == 4
        ask.return_value = (f" {project.id}.", "m1")
        row = ps.suggest_for(db_session, _doc(db_session, vector=vector), use_ai=True)
        assert row is not None and (row.source, row.status) == ("ai", "suggested")
        question = ask.call_args.args[1][1]["content"]
        assert "Dünenweg 32" in question and "Summary" in question


@pytest.mark.unit
def test_ai_never_sees_what_it_may_not(db_session: Session) -> None:
    _archive(db_session, 5, others_near=5)
    vector = [1.0, 0.02, 0.0]
    with patch.object(ps, "ask_model", return_value=("0", "m1")) as ask:
        with patch.object(ps, "ai_enabled_for_file", return_value=False):
            ps.suggest_for(db_session, _doc(db_session, vector=vector), use_ai=True)
        with patch.object(ps, "ai_enabled_for_file", return_value=True):
            ps.suggest_for(db_session, _doc(db_session, vector=vector, is_private=True), use_ai=True)
            ask.assert_not_called()
            ps.suggest_for(db_session, _doc(db_session, vector=vector, protection_level="D2"), use_ai=True)
        question = ask.call_args.args[1][1]["content"].split("Document: ")[1]
        assert "Letter" in question and "Summary" not in question


@pytest.mark.unit
def test_the_task_suggests_and_is_safe_to_repeat(db_session: Session) -> None:
    project = _archive(db_session, 5)
    record, stranger = _doc(db_session, vector=NEAR), _doc(db_session, vector=NEAR, owner="bob")
    with patch.object(project_tasks, "SessionLocal", _factory(db_session)), patch.object(ps, "ask_model") as ask:
        assert project_tasks.suggest_similar_project.run(record.id) == "similar"
        assert project_tasks.suggest_similar_project.run(record.id) == "none"
        assert project_tasks.suggest_similar_project.run(99999) == "none"
    ask.assert_not_called()  # switched off by default
    rows = db_session.query(ProjectDocument).filter_by(file_id=record.id).all()
    assert [(row.project_id, row.status) for row in rows] == [(project.id, "suggested")]
    with patch.object(project_tasks.suggest_similar_project, "delay") as delay:
        assert project_tasks.queue_similar(db_session, record)
        assert not project_tasks.queue_similar(db_session, stranger)  # has no projects
    delay.assert_called_once_with(record.id)
