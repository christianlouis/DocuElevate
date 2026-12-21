"""Sort an imported archive as copies (#1610): proposal, dry run, copies with a mocked Dropbox, access. Invented data."""

from __future__ import annotations

import datetime as dt
import json

import pytest
from dropbox import files as dbx_files
from dropbox.exceptions import ApiError
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.config import settings
from app.models import (
    ArchiveSortItem,
    ArchiveSortRun,
    DropboxImportObject,
    FileRecord,
    ProcessingLog,
    UserIntegration,
)
from app.utils import archive_sort as sort
from app.utils import default_tree
from app.utils.tribe_scope import ensure_document_scope

TODAY = dt.date(2026, 12, 21)


@pytest.fixture(autouse=True)
def _env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "multi_user_enabled", True)
    monkeypatch.setattr(sort, "owner_locale", lambda owner_id: "de")


def _placement(sphere: str, kind: str, area: str, **extra) -> dict:
    return {"sphere": sphere, "file_kind": kind, "area": area, **extra}


def _archive_file(
    db: Session,
    integration: UserIntegration,
    path: str,
    title: str,
    placement: dict | None,
    day: str = "2026-11-02",
    processed: bool = True,
) -> FileRecord | None:
    owner = integration.owner_id
    row = DropboxImportObject(
        integration_id=integration.id,
        dropbox_file_id=f"id:{path}",
        revision="1",
        remote_path=path,
        task_id=f"task-{path}",
        state="done",
    )
    db.add(row)
    if not processed:
        db.commit()
        return None
    tenant, tribe = ensure_document_scope(db, owner)
    metadata = {"title": title, "filename": f"{day}_{title}"}
    if placement:
        metadata[default_tree.METADATA_KEY] = placement
    record = FileRecord(
        filehash=f"h-{owner}-{path}",
        original_filename=path.rsplit("/", 1)[-1],
        local_filename=title,
        owner_id=owner,
        tenant_id=tenant,
        tribe_id=tribe,
        file_size=1,
        ai_metadata=json.dumps(metadata),
    )
    db.add(record)
    db.flush()
    db.add(ProcessingLog(file_id=record.id, task_id=row.task_id, step_name="process", status="success"))
    db.commit()
    return record


@pytest.fixture
def archive(db_session: Session) -> UserIntegration:
    """Alice's imported Dropbox archive: eight files, two with the same name, one not processed, one old."""
    db = db_session
    ensure_document_scope(db, "alice")
    integration = UserIntegration(owner_id="alice", direction="SOURCE", integration_type="DROPBOX", name="Altablage")
    db.add(integration)
    db.commit()
    _archive_file(db, integration, "/Scans/hausrat.pdf", "Hausrat", _placement("private", "permanent", "insurance"))
    _archive_file(db, integration, "/Scans/kamera.pdf", "Kamera", _placement("business", "year", "invoices_in"))
    _archive_file(db, integration, "/Alt/kamera.pdf", "Kamera Zubehoer", _placement("business", "year", "invoices_in"))
    _archive_file(db, integration, "/Scans/zahnarzt.pdf", "Zahnarzt", _placement("private", "year", "health"))
    _archive_file(
        db, integration, "/Scans/hausgeld.pdf", "Hausgeld", _placement("property", "year", "service_charges",
                                                                        property="Gartenweg")
    )  # fmt: skip
    _archive_file(db, integration, "/Scans/notiz.pdf", "Notiz", None)
    _archive_file(db, integration, "/Scans/foto.jpg", "Foto", None, processed=False)
    _archive_file(
        db, integration, "/Scans/alt.pdf", "Altvertrag", _placement("private", "year", "other"), day="2019-03-01"
    )
    # Bob's archive in another Tribe.
    ensure_document_scope(db, "bob")
    other = UserIntegration(owner_id="bob", direction="SOURCE", integration_type="DROPBOX", name="Bob")
    db.add(other)
    db.commit()
    _archive_file(db, other, "/Bob/geheim.pdf", "Geheim", _placement("private", "year", "tax"))
    return integration


def _folders(db: Session, integration: UserIntegration, days: int | None = None) -> dict[str, list[str]]:
    result: dict[str, list[str]] = {}
    for entry in sort.entries(db, "alice", integration.id, days=days, today=TODAY, locale="de"):
        result.setdefault(entry.folder, []).append(entry.title)
    return result


def test_proposal_groups_into_expected_folders(db_session: Session, archive: UserIntegration) -> None:
    folders = _folders(db_session, archive)
    expected = {
        default_tree.path_for({"ablage": _placement("private", "permanent", "insurance")}, "de"): ["Hausrat"],
        default_tree.path_for(
            {"ablage": _placement("business", "year", "invoices_in"), "filename": "2026-11-02_x"}, "de"
        ): ["Kamera Zubehoer", "Kamera"],
        default_tree.path_for({"ablage": _placement("private", "year", "health"), "filename": "2026-11-02_x"}, "de"): [
            "Zahnarzt"
        ],
        default_tree.path_for(
            {
                "ablage": _placement("property", "year", "service_charges", property="Gartenweg"),
                "filename": "2026-11-02_x",
            },
            "de",
        ): ["Hausgeld"],  # fmt: skip
        default_tree.path_for({"ablage": _placement("private", "year", "other"), "filename": "2019-03-01_x"}, "de"): [
            "Altvertrag"
        ],
        "Noch nicht zugeordnet": ["foto.jpg", "Notiz"],
    }
    assert folders == expected
    assert any(folder.startswith("Privat/2026/") for folder in folders)
    assert any(folder.startswith("Immobilie Gartenweg/2026/") for folder in folders)
    preview = sort.proposal(sort.entries(db_session, "alice", archive.id, today=TODAY, locale="de"))
    assert preview["total"] == 8
    reasons = {s["title"]: s["reason"] for s in preview["samples"]}
    assert reasons["Notiz"] == "no_place" and reasons["foto.jpg"] == "not_processed" and reasons["Hausrat"] == "placed"


def test_slice_keeps_only_the_newest_days(db_session: Session, archive: UserIntegration) -> None:
    titles = [t for group in _folders(db_session, archive, days=90).values() for t in group]
    assert "Altvertrag" not in titles and "foto.jpg" not in titles and "Kamera" in titles


def test_dry_run_lists_every_file_once(db_session: Session, archive: UserIntegration) -> None:
    rows = sort.plan_rows(sort.entries(db_session, "alice", archive.id, today=TODAY, locale="de"))
    sources = [r["source_path"] for r in rows]
    targets = [r["target_path"].lower() for r in rows]
    assert len(sources) == len(set(sources)) == 8
    assert len(targets) == len(set(targets))
    assert all(r["target_path"].startswith("/DocuElevate sortiert/") for r in rows)
    kamera = sorted(r["target_path"] for r in rows if r["source_path"].endswith("kamera.pdf"))
    assert kamera[0].endswith("/kamera (2).pdf") and kamera[1].endswith("/kamera.pdf")
    text = sort.plan_csv(rows)
    assert text.splitlines()[0] == "source_path;target_path" and len(text.splitlines()) == 9
    assert sort.plan_csv([{"source_path": "=cmd", "target_path": "/x"}]).splitlines()[1] == "'=cmd;/x"


class FakeDropbox:
    """Dropbox with a dict of files; only server-side copy is allowed."""

    def __init__(self, paths: list[str]) -> None:
        self.files = {p.lower(): f"content of {p}" for p in paths}
        self.calls: list[tuple] = []

    def files_copy_v2(self, from_path: str, to_path: str, autorename: bool = False) -> None:
        self.calls.append(("copy", from_path, to_path, autorename))
        if to_path.lower() in self.files:
            error = dbx_files.RelocationError.to(dbx_files.WriteError.conflict(dbx_files.WriteConflictError.file))
            raise ApiError("req", error, None, None)
        self.files[to_path.lower()] = self.files[from_path.lower()]

    def __getattr__(self, name: str):  # any move, delete or upload is a test failure
        raise AssertionError(f"unexpected Dropbox call {name}")


def test_copies_leave_originals_untouched_and_resume(db_session: Session, archive: UserIntegration) -> None:
    rows = sort.plan_rows(sort.entries(db_session, "alice", archive.id, today=TODAY, locale="de"))
    originals = [r["source_path"] for r in rows]
    client = FakeDropbox(originals)
    before = {p.lower(): client.files[p.lower()] for p in originals}
    taken = rows[0]["target_path"]
    client.files[taken.lower()] = "something the person already had"
    run = sort.start_run(db_session, "alice", archive.id, rows, None)
    assert sort.copy_pending(db_session, run, client, batch=3) == 5  # stops after a batch
    assert sort.copy_pending(db_session, run, client) == 0  # and continues where it stopped
    assert sort.copy_pending(db_session, run, client) == 0  # nothing copied twice
    assert len(client.calls) == 8 and all(call[3] is False for call in client.calls)
    assert {p: client.files[p] for p in before} == before
    assert client.files[taken.lower()] == "something the person already had"
    states = sorted(i.state for i in db_session.query(ArchiveSortItem).filter(ArchiveSortItem.run_id == run.id))
    assert states == ["copied"] * 7 + ["exists"]
    state = sort.run_state(db_session, run)
    assert state["counts"] == {"copied": 7, "exists": 1} and state["total"] == 8


def _as(monkeypatch: pytest.MonkeyPatch, user: str) -> None:
    monkeypatch.setattr("app.auth.get_current_user", lambda request: {"sub": user})


def test_api_flow_needs_the_switch(
    client: TestClient, db_session: Session, archive: UserIntegration, monkeypatch: pytest.MonkeyPatch
) -> None:
    _as(monkeypatch, "alice")
    queued: list[int] = []
    monkeypatch.setattr("app.tasks.archive_sort.run_archive_sort.delay", queued.append)
    sources = client.get("/api/archive-sort/sources").json()
    assert sources == {"sources": [{"integration_id": archive.id, "name": "Altablage", "files": 8}], "enabled": False}
    preview = client.get(f"/api/archive-sort/preview?integration_id={archive.id}").json()
    assert preview["total"] == 8
    csv_response = client.get(f"/api/archive-sort/plan.csv?integration_id={archive.id}")
    assert csv_response.status_code == 200 and csv_response.text.count("/DocuElevate sortiert/") == 8
    body = {"integration_id": archive.id, "days": None, "expected_total": 8}
    assert client.post("/api/archive-sort/runs", json=body).status_code == 403  # switched off by default
    monkeypatch.setattr(settings, "archive_sort_enabled", True)
    assert client.post("/api/archive-sort/runs", json={**body, "expected_total": 7}).status_code == 409
    started = client.post("/api/archive-sort/runs", json=body).json()
    assert started["total"] == 8 and started["counts"] == {"pending": 8} and queued == [started["id"]]
    assert client.get(f"/api/archive-sort/runs/{started['id']}").json()["state"] == "queued"
    assert client.get("/files/archive-sort").status_code == 200


def test_second_user_and_second_tribe_see_nothing(
    client: TestClient, db_session: Session, archive: UserIntegration, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "archive_sort_enabled", True)
    run = sort.start_run(db_session, "alice", archive.id, [], None)
    for user in ("carol", "bob"):  # carol: own account and Tribe; bob: another Tribe with his own archive
        ensure_document_scope(db_session, user)
        _as(monkeypatch, user)
        assert archive.id not in [
            s["integration_id"] for s in client.get("/api/archive-sort/sources").json()["sources"]
        ]
        assert client.get(f"/api/archive-sort/preview?integration_id={archive.id}").status_code == 404
        assert client.get(f"/api/archive-sort/plan.csv?integration_id={archive.id}").status_code == 404
        body = {"integration_id": archive.id, "days": None, "expected_total": 8}
        assert client.post("/api/archive-sort/runs", json=body).status_code == 404
        assert client.get(f"/api/archive-sort/runs/{run.id}").status_code == 404
    assert sort.entries(db_session, "alice", archive.id, today=TODAY) and not any(
        e.title == "Geheim" for e in sort.entries(db_session, "alice", archive.id, today=TODAY)
    )
    assert db_session.query(ArchiveSortRun).count() == 1


def test_task_copies_in_batches_until_done(
    db_session: Session, archive: UserIntegration, monkeypatch: pytest.MonkeyPatch
) -> None:
    import contextlib

    from app.tasks import archive_sort as task

    rows = sort.plan_rows(sort.entries(db_session, "alice", archive.id, today=TODAY, locale="de"))
    client = FakeDropbox([r["source_path"] for r in rows])
    run = sort.start_run(db_session, "alice", archive.id, rows, None)
    monkeypatch.setattr(task, "SessionLocal", lambda: contextlib.nullcontext(db_session))
    monkeypatch.setattr(task, "BATCH", 5)
    monkeypatch.setattr("app.tasks.dropbox_corpus_import._dropbox_client", lambda integration: client)
    again: list[int] = []
    monkeypatch.setattr(task.run_archive_sort, "delay", again.append)
    assert task.run_archive_sort.run(run.id) == "running" and again == [run.id]
    assert task.run_archive_sort.run(run.id) == "done"
    assert task.run_archive_sort.run(run.id) == "skipped"
    assert sort.run_state(db_session, run)["counts"] == {"copied": 8}
