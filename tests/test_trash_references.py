"""Deleting a document for good with foreign keys enforced, as PostgreSQL does (#1706)."""

import os
import uuid
from collections.abc import Iterator
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from sqlalchemy import create_engine, event, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.config import settings
from app.database import Base
from app.models import (
    DocumentAnnotation,
    DocumentComment,
    DocumentReviewItem,
    FileProcessingStep,
    FileRecord,
    FileShare,
    InboundMail,
    InboundMailFile,
    ProcessingLog,
    SharedLink,
    Tenant,
    Tribe,
)
from app.utils import trash

POSTGRES_URL = os.environ.get("IMAP_PIPELINE_TEST_DATABASE_URL")


@pytest.fixture(
    params=[
        "sqlite",
        pytest.param("postgresql", marks=pytest.mark.skipif(not POSTGRES_URL, reason="no PostgreSQL configured")),
    ]
)
def strict_db(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[Session]:
    """A database that enforces foreign keys."""
    monkeypatch.setattr(settings, "vector_index_enabled", False)
    monkeypatch.setattr(settings, "workdir", str(tmp_path))
    monkeypatch.setattr("app.tasks.agent_sidecar.queue_property_index", lambda *args: None)
    if request.param == "sqlite":
        engine = create_engine("sqlite://")
        event.listen(engine, "connect", lambda connection, _: connection.execute("PRAGMA foreign_keys=ON"))
        Base.metadata.create_all(engine)
        with Session(engine) as db:
            _add_tribe(db)
            yield db
        engine.dispose()
        return
    schema = f"trash_test_{uuid.uuid4().hex}"
    url = POSTGRES_URL.replace("postgresql://", "postgresql+psycopg://", 1)
    admin = create_engine(url)
    with admin.begin() as connection:
        connection.execute(text(f'CREATE SCHEMA "{schema}"'))
    engine = create_engine(url, connect_args={"options": f"-csearch_path={schema}"})
    try:
        Base.metadata.create_all(engine)
        with Session(engine) as db:
            _add_tribe(db)
            yield db
    finally:
        engine.dispose()
        with admin.begin() as connection:
            connection.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
        admin.dispose()


def _trashed(db: Session, name: str, workdir: Path, **values: object) -> FileRecord:
    (workdir / name).write_bytes(b"x")
    record = FileRecord(
        owner_id="alice",
        filehash=name,
        file_size=1,
        original_filename=name,
        local_filename=str(workdir / name),
        deleted_at=datetime.now(timezone.utc) - timedelta(days=400),
        **values,
    )
    db.add(record)
    db.commit()
    return record


def _add_tribe(db: Session) -> None:
    db.add(Tenant(id="default", name="default"))
    db.flush()
    db.add(Tribe(id="default-quarantine", tenant_id="default", name="default"))
    db.commit()


def _refer_to(db: Session, file_id: int) -> None:
    """One row in every table that blocks the deletion of a document."""
    comment = DocumentComment(file_id=file_id, user_id="alice", body="?")
    db.add(comment)
    db.flush()
    db.add_all(
        [
            DocumentComment(file_id=file_id, user_id="bob", body="!", parent_id=comment.id),
            DocumentAnnotation(file_id=file_id, user_id="alice", page=1, x=0, y=0, content="note"),
            DocumentReviewItem(file_id=file_id, reason="low_confidence"),
            FileShare(file_id=file_id, owner_id="alice", shared_with_user_id="bob"),
            SharedLink(file_id=file_id, owner_id="alice", token=f"token-{file_id}"),
            FileProcessingStep(file_id=file_id, step_name="ocr", status="success"),
            ProcessingLog(file_id=file_id, task_id="t", step_name="ocr", status="success"),
        ]
    )
    db.commit()


def test_a_document_goes_with_everything_that_refers_to_it(strict_db: Session, tmp_path: Path) -> None:
    db = strict_db
    record = _trashed(db, "a.pdf", tmp_path)
    file_id = record.id
    _refer_to(db, file_id)
    twin = _trashed(db, "twin.pdf", tmp_path, duplicate_of_id=file_id)

    covered = {column.table.name for column in trash._blocking_references()}
    for table in covered - {"files"}:
        assert db.query(Base.metadata.tables[table]).filter_by(file_id=file_id).count(), table

    assert trash.delete_permanently(db, [record]) == [file_id]
    assert not (tmp_path / "a.pdf").exists()
    db.expire_all()
    assert trash.with_trashed(db.query(FileRecord)).one().id == twin.id
    assert twin.duplicate_of_id is None
    for model in (DocumentComment, DocumentAnnotation, DocumentReviewItem, FileShare, SharedLink, FileProcessingStep):
        assert db.query(model).count() == 0, model.__name__
    assert db.query(ProcessingLog).one().file_id is None


def test_rows_of_other_documents_stay(strict_db: Session, tmp_path: Path) -> None:
    db = strict_db
    record, other = _trashed(db, "a.pdf", tmp_path), _trashed(db, "b.pdf", tmp_path)
    for document in (record, other):
        _refer_to(db, document.id)
    trash.delete_permanently(db, [record])
    for model in (DocumentAnnotation, DocumentReviewItem, FileShare, SharedLink):
        assert [row.file_id for row in db.query(model)] == [other.id], model.__name__


def test_one_refused_document_does_not_hold_up_the_purge(
    strict_db: Session, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = strict_db
    first, stuck, last = (_trashed(db, name, tmp_path) for name in ("a.pdf", "b.pdf", "c.pdf"))
    stuck_id = stuck.id
    release = trash._release_references

    def refuse(session: Session, file_id: int) -> None:
        if file_id == stuck_id:
            raise IntegrityError("DELETE", {}, Exception("still referenced"))
        release(session, file_id)

    monkeypatch.setattr(trash, "_release_references", refuse)
    assert trash.purge_expired(db) == 2
    db.expire_all()
    assert trash.trashed_only(db.query(FileRecord)).one().id == stuck_id
    assert [path.name for path in tmp_path.glob("*.pdf")] == ["b.pdf"]


def _with_mail(db: Session, file_id: int, folder: Path) -> Path:
    """The original mail that brought the document."""
    folder.mkdir(exist_ok=True)
    path = folder / f"{file_id}.eml"
    path.write_bytes(b"mail")
    mail = InboundMail(owner_id="alice", provider="postmark", message_key=str(file_id), raw_path=str(path))
    db.add(mail)
    db.flush()
    db.add(InboundMailFile(mail_id=mail.id, file_id=file_id))
    db.commit()
    return path


@pytest.mark.parametrize("error", [IntegrityError("DELETE", {}, Exception("still referenced")), OSError("read-only")])
def test_a_refused_document_keeps_its_mail_and_history(
    strict_db: Session, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, error: Exception
) -> None:
    db = strict_db
    monkeypatch.setattr("app.services.inbound_mail._storage_dir", lambda: tmp_path / "mails")
    stuck, other = _trashed(db, "a.pdf", tmp_path), _trashed(db, "b.pdf", tmp_path)
    stuck_id, other_id = stuck.id, other.id
    mails = {}
    for file_id in (stuck_id, other_id):
        _refer_to(db, file_id)
        mails[file_id] = _with_mail(db, file_id, tmp_path / "mails")
    release = trash._release_references

    def refuse(session: Session, file_id: int) -> None:
        release(session, file_id)
        if file_id == stuck_id:
            raise error

    monkeypatch.setattr(trash, "_release_references", refuse)
    assert trash.delete_permanently(db, [stuck, other]) == [other_id]
    db.expire_all()

    assert mails[stuck_id].exists() and not mails[other_id].exists()
    assert {mail.message_key: mail.raw_path for mail in db.query(InboundMail)} == {
        str(stuck_id): str(mails[stuck_id]),
        str(other_id): None,
    }
    assert (tmp_path / "a.pdf").exists() and not (tmp_path / "b.pdf").exists()
    for model in (InboundMailFile, FileProcessingStep, DocumentReviewItem, FileShare, DocumentAnnotation):
        assert [row.file_id for row in db.query(model)] == [stuck_id], model.__name__
    assert {row.file_id for row in db.query(ProcessingLog)} == {stuck_id, None}


def test_an_unexpected_error_leaves_earlier_documents_deleted(
    strict_db: Session, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The files of the first document are gone, so its row must not come back."""
    db = strict_db
    first, second = _trashed(db, "a.pdf", tmp_path), _trashed(db, "b.pdf", tmp_path)
    second_id = second.id
    release = trash._release_references

    def fail(session: Session, file_id: int) -> None:
        if file_id == second_id:
            raise RuntimeError("connection lost")
        release(session, file_id)

    monkeypatch.setattr(trash, "_release_references", fail)
    with pytest.raises(RuntimeError):
        trash.delete_permanently(db, [first, second])
    db.rollback()
    assert trash.with_trashed(db.query(FileRecord)).one().id == second_id
    assert [path.name for path in tmp_path.glob("*.pdf")] == ["b.pdf"]


def test_a_kept_original_keeps_its_row_but_nothing_that_refers_to_it(strict_db: Session, tmp_path: Path) -> None:
    """The scan of living letters stays as proof (#2083); shares, comments and the like still go."""
    db = strict_db
    scan = _trashed(db, "scan.pdf", tmp_path)
    scan_id = scan.id
    _refer_to(db, scan_id)
    twin = _trashed(db, "twin.pdf", tmp_path, duplicate_of_id=scan_id)
    letter = _trashed(db, "letter.pdf", tmp_path, split_parent_id=scan_id)

    assert trash.delete_permanently(db, [scan]) == [scan_id]
    db.expire_all()
    assert (tmp_path / "scan.pdf").exists() and twin.duplicate_of_id is None
    for model in (DocumentComment, DocumentAnnotation, DocumentReviewItem, FileShare, SharedLink, FileProcessingStep):
        assert db.query(model).count() == 0, model.__name__

    trash.delete_permanently(db, [letter])
    assert not (tmp_path / "scan.pdf").exists()
    assert trash.with_trashed(db.query(FileRecord)).one().id == twin.id
