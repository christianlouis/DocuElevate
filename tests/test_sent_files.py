"""Photos, Office files and mail texts get a time stamp on the bytes that were sent, not only on the PDF (#2107)."""

import hashlib
import importlib
import io
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, patch

import pytest
from fpdf import FPDF
from PIL import Image
from sqlalchemy.orm import sessionmaker

from app.config import settings
from app.models import ArrivalStamp, DocumentVersion, FileRecord
from app.services.document_history import sources
from app.tasks import imap_intake
from app.tasks.arrival_stamp import stamp_new_originals
from app.utils.trash import delete_permanently, with_trashed
from app.utils.tribe_scope import ensure_document_scope
from app.utils.version_stamp import arrival_of
from tests.next_pages import make_tribe, signed_in
from tests.test_arrival_stamp import _container, _document, authority, env  # noqa: F401
from tests.test_proof_package import _parts

# The package gives the tasks the names of their modules.
conversion = importlib.import_module("app.tasks.convert_to_pdf")
processing = importlib.import_module("app.tasks.process_document")
pytestmark = [pytest.mark.integration, pytest.mark.requires_db]


def _photo() -> bytes:
    data = io.BytesIO()
    Image.new("RGB", (40, 30), "red").save(data, format="JPEG")
    return data.getvalue()


def _pdf() -> bytes:
    pdf = FPDF()
    pdf.add_page()
    return bytes(pdf.output())


KINDS = {
    "photo": ("Foto.jpg", _photo()),
    "office": ("Vertrag.docx", b"PK\x03\x04 an office file"),
    "mail text": ("Nachricht.txt", "Hallo, hier der Vertrag.\r\n".encode()),
}


@pytest.fixture()
def pipeline(env, monkeypatch):  # noqa: F811
    """Everything up to the first stored copy is real; Gotenberg and the steps after it are not."""
    factory = sessionmaker(bind=env.db.get_bind(), expire_on_commit=False)
    for module in (processing, imap_intake):
        monkeypatch.setattr(module, "SessionLocal", factory)
    for module in (processing, conversion):
        monkeypatch.setattr(module, "log_task_progress", lambda *_args, **_options: None)
    for name in ("process_with_ocr", "clean_scan_pages"):
        monkeypatch.setattr(processing, name, MagicMock())
    monkeypatch.setattr(settings, "gotenberg_url", "http://gotenberg")

    def convert(start: Callable[[], object]) -> None:
        answer = Mock(status_code=200, content=_pdf())
        with (
            patch.object(conversion.requests, "post", return_value=answer),
            patch.object(conversion.process_document, "delay") as queued,
        ):
            start()
        processing.process_document.run(*queued.call_args.args, **queued.call_args.kwargs)

    return convert


def _upload(env: SimpleNamespace, pipeline: Callable, name: str, content: bytes) -> FileRecord:  # noqa: F811
    """Like the upload page, a watch folder or a scan app: converted first, and only then a document."""
    staged = env.folder / f"staged{Path(name).suffix}"
    staged.write_bytes(content)
    pipeline(lambda: conversion.convert_to_pdf.run(str(staged), original_filename=name, owner_id="alice"))
    env.db.expire_all()
    return env.db.query(FileRecord).order_by(FileRecord.id.desc()).first()


def _stamped(env: SimpleNamespace) -> dict[str, str]:  # noqa: F811
    env.db.expire_all()
    return {row.source_path: row.sha256 for row in env.db.query(ArrivalStamp)}


@pytest.mark.parametrize("kind", KINDS)
def test_the_bytes_that_were_sent_get_a_stamp(env, pipeline, kind):  # noqa: F811
    name, content = KINDS[kind]
    record = _upload(env, pipeline, name, content)
    sent = Path(record.sent_file_path)
    assert sent.parent == env.folder / "original" and sent.suffix == Path(name).suffix
    assert sent.read_bytes() == content
    assert Path(record.original_file_path).read_bytes().startswith(b"%PDF-")
    assert not (env.folder / f"staged{sent.suffix}").exists()  # one copy, which goes with the document

    assert stamp_new_originals()["stamped"] == 2
    assert not any(stamp_new_originals().values())
    assert _stamped(env)[str(sent)] == hashlib.sha256(content).hexdigest()
    # What is said about the original stays about the original.
    assert arrival_of(env.db, record.id).source_path == record.original_file_path
    assert env.db.query(DocumentVersion).filter_by(file_id=record.id, number=0).one().steps == (
        '[{"step": "convert", "by": "machine"}]'
    )


@pytest.mark.parametrize("kind", KINDS)
def test_what_comes_with_a_mail_is_its_own_original(env, pipeline, kind):  # noqa: F811
    name, content = KINDS[kind]
    with patch.object(imap_intake.process_imap_intake, "apply_async"):
        intake = imap_intake.prepare_imap_attachment(
            owner_id="alice",
            source_integration_id=None,
            idempotency_key="mail-1",
            filename=name,
            payload=content,
            mime_type="application/octet-stream",
            is_pdf=False,
        )
    pipeline(lambda: imap_intake.process_imap_intake.run(intake))
    assert stamp_new_originals()["stamped"] == 1
    env.db.expire_all()
    record = env.db.query(FileRecord).one()
    assert record.sent_file_path is None
    assert _stamped(env) == {record.original_file_path: hashlib.sha256(content).hexdigest()}


def test_the_same_photo_again_leaves_the_first_one_alone(env, pipeline):  # noqa: F811
    first = _upload(env, pipeline, *KINDS["photo"])
    again = _upload(env, pipeline, *KINDS["photo"])
    assert again.is_duplicate and again.sent_file_path is None
    assert Path(first.sent_file_path).is_file()


def _sent(env, number: int = 1, **values) -> Path:  # noqa: F811
    path = env.folder / "original" / f"{number}.sent.jpg"
    path.write_bytes(KINDS["photo"][1])
    _document(env, number, sent_file_path=str(path), original_filename="Foto.pdf", **values)
    return path


def test_the_file_and_its_stamp_can_be_downloaded(env, client):  # noqa: F811
    _sent(env)
    assert client.get("/api/files/1/download?version=sent-stamped").status_code == 404
    stamp_new_originals()
    page = client.get("/files/1").text
    assert "/api/files/1/download?version=sent-stamped" in page and "Foto.jpg" in page
    plain = client.get("/api/files/1/download?version=sent")
    assert plain.content == KINDS["photo"][1]
    assert plain.headers["content-disposition"].startswith("attachment") and "Foto.jpg" in str(plain.headers)
    answer = client.get("/api/files/1/download?version=sent-stamped")
    parts = _container(answer.content)
    assert parts["Foto.jpg"] == KINDS["photo"][1] and parts["META-INF/timestamp.tst"]


def test_the_proof_package_holds_it_too(env, client):  # noqa: F811
    path = _sent(env)
    stamp_new_originals()
    parts = _parts(client)
    assert parts["files/sent.jpg"] == KINDS["photo"][1]
    assert b"-data files/sent.jpg -in stamps/sent.tst" in parts["check.txt"]
    path.write_bytes(b"another photo")
    assert client.get("/api/files/1/versions/proof").status_code != 200


@pytest.mark.security
def test_other_people_get_nothing_of_it(env, client, monkeypatch):  # noqa: F811
    monkeypatch.setattr(settings, "multi_user_enabled", True)
    monkeypatch.setattr(settings, "auth_enabled", True)
    make_tribe(env.db, "sonntag", {"alice": "Alice", "ben": "Ben"}, admin="alice")
    make_tribe(env.db, "other", {"zoe": "Zoe"}, admin="zoe")
    tenant, _ = ensure_document_scope(env.db, "alice")
    _sent(env, tenant_id=tenant, tribe_id="sonntag", is_private=True)
    stamp_new_originals()
    for version in ("sent", "sent-stamped"):
        url = f"/api/files/1/download?version={version}"
        with signed_in(client, "alice"):
            assert client.get(url).status_code == 200
        for other in ("ben", "zoe"):
            with signed_in(client, other):
                assert client.get(url).status_code == 404


def test_it_goes_with_the_document(env):  # noqa: F811
    path = _sent(env, deleted_at=datetime.now(UTC))
    stamp_new_originals()
    assert len(_stamped(env)) == 2
    delete_permanently(env.db, with_trashed(env.db.query(FileRecord)).all())
    assert not path.exists() and not _stamped(env)


def test_it_stays_with_a_stack_that_is_kept_as_proof(env):  # noqa: F811
    path = _sent(env, deleted_at=datetime.now(UTC))
    _document(env, 2, split_parent_id=1)
    stamp_new_originals()
    stack = with_trashed(env.db.query(FileRecord)).filter_by(id=1)
    delete_permanently(env.db, stack.all())
    assert path.is_file() and str(path) in _stamped(env)
    letter = env.db.query(FileRecord).filter_by(id=2).one()
    letter.deleted_at = datetime.now(UTC)
    env.db.commit()
    delete_permanently(env.db, [letter])
    assert not path.exists() and not _stamped(env)


def test_the_page_names_it_in_german(env):  # noqa: F811
    _sent(env)
    record = env.db.query(FileRecord).one()
    (source,) = sources(env.db, record, "alice", "de")
    assert source["text"] == "Als PDF angelegt aus der gesendeten Datei Foto.jpg."
    assert source["proof_url"] is None
