"""A received file goes as soon as the document has its own original, and old leftovers can be found (#2170)."""

import importlib
import json
import os
import shutil
import time
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from click.testing import CliRunner

from app.cli import cli
from app.config import settings
from app.models import FileRecord, ProcessingLog
from app.utils.received_files import is_staged, leftovers, release
from app.utils.trash import delete_permanently, with_trashed
from tests.test_arrival_stamp import _document, authority, env  # noqa: F401
from tests.test_sent_files import KINDS, _pdf, _upload, pipeline  # noqa: F401

processing = importlib.import_module("app.tasks.process_document")
pytestmark = [pytest.mark.integration, pytest.mark.requires_db]
OLD = time.time() - 30 * 24 * 3600


def _everything(env: SimpleNamespace) -> list[str]:  # noqa: F811
    return sorted(str(path.relative_to(env.folder)) for path in env.folder.rglob("*") if path.is_file())


def _receive(env: SimpleNamespace, content: bytes, folder: str = "", name: str = "staged.pdf") -> Path:  # noqa: F811
    path = env.folder / folder / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    return path


def _run(path: Path, **options: object) -> dict:
    return processing.process_document.run(str(path), original_filename="Brief.pdf", owner_id="alice", **options)


def _delete_all(env: SimpleNamespace) -> None:  # noqa: F811
    env.db.expire_all()
    for record in env.db.query(FileRecord):
        record.deleted_at = datetime.now(UTC)
    env.db.commit()
    delete_permanently(env.db, with_trashed(env.db.query(FileRecord)).all())


@pytest.mark.security
@pytest.mark.parametrize("folder", ["", "uploads", "tmp/split-7", "tmp/split-7-2", "tmp/merged"])
def test_nothing_is_left_after_deleting_for_good(env, pipeline, folder):  # noqa: F811
    received = _receive(env, _pdf(), folder)
    _run(received)
    record = env.db.query(FileRecord).one()
    assert not received.exists() and Path(record.original_file_path).is_file()
    _delete_all(env)
    assert _everything(env) == []


@pytest.mark.security
@pytest.mark.parametrize("kind", KINDS)
def test_nothing_is_left_of_a_converted_file(env, pipeline, kind):  # noqa: F811
    _upload(env, pipeline, *KINDS[kind])
    _upload(env, pipeline, *KINDS[kind])  # a duplicate leaves no copy either
    assert env.db.query(FileRecord).count() == 2
    assert not [name for name in _everything(env) if "/" not in name]
    _delete_all(env)
    assert _everything(env) == []


@pytest.mark.security
def test_the_pdf_the_converter_wrote_next_to_an_original_goes_too(env):  # noqa: F811
    original = _receive(env, b"office", "bulk_uploads/batch", "1.docx")
    _receive(env, b"%PDF- converted", "bulk_uploads/batch", "1.pdf")
    other = _receive(env, b"%PDF- other", "bulk_uploads/batch", "2.pdf")
    _document(env, 1, original_file_path=str(original), local_filename=str(original)).unlink()
    _document(env, 2, original_file_path=str(other), local_filename=str(other)).unlink()
    env.db.get(FileRecord, 1).deleted_at = datetime.now(UTC)
    env.db.commit()
    delete_permanently(env.db, with_trashed(env.db.query(FileRecord)).filter(FileRecord.id == 1).all())
    assert _everything(env) == ["bulk_uploads/batch/2.pdf"]


def test_a_duplicate_is_removed_and_the_first_one_stays(env, pipeline):  # noqa: F811
    content = _pdf()
    _run(_receive(env, content))
    again = _receive(env, content, name="again.pdf")
    assert _run(again)["status"] == "duplicate_file"
    assert not again.exists()
    first = env.db.query(FileRecord).filter_by(is_duplicate=False).one()
    assert Path(first.original_file_path).read_bytes() == content


@pytest.mark.parametrize("broken", ["copy to the archive", "working copy"])
def test_a_failure_before_everything_is_stored_loses_nothing(env, pipeline, monkeypatch, broken):  # noqa: F811
    content = _pdf()
    received = _receive(env, content)
    copies = []

    def copy(source, target):
        copies.append(target)
        if len(copies) == (1 if broken == "copy to the archive" else 2):
            raise OSError("no space left")
        return shutil.copyfile(source, target)

    monkeypatch.setattr(processing.shutil, "copy", copy)
    with pytest.raises(OSError, match="no space left"):
        _run(received)
    assert received.read_bytes() == content


def test_a_damaged_original_keeps_the_received_file(env, pipeline, monkeypatch):  # noqa: F811
    received = _receive(env, _pdf())

    def damaged(source, target):
        Path(target).write_bytes(Path(source).read_bytes()[:-1] + b"x")

    monkeypatch.setattr(processing.shutil, "copy", damaged)
    _run(received)
    assert received.exists()


@pytest.mark.parametrize("duplicate", [False, True])
def test_an_interrupted_task_goes_on_from_the_original(env, pipeline, monkeypatch, duplicate):  # noqa: F811
    content = _pdf()
    if duplicate:
        _run(_receive(env, content))
    received = _receive(env, content, name="second.pdf")
    _run(received)
    assert not received.exists()
    record = env.db.query(FileRecord).order_by(FileRecord.id.desc()).first()
    monkeypatch.setattr(processing, "_record_of_earlier_attempt", lambda db, _request: db.get(FileRecord, record.id))
    processing.process_with_ocr.reset_mock()
    processing.clean_scan_pages.reset_mock()
    answer = _run(received)
    assert answer.get("error") is None and answer["file_id"] == record.id
    assert env.db.query(FileRecord).count() == (2 if duplicate else 1)


def test_a_file_that_is_really_missing_is_still_reported(env, pipeline):  # noqa: F811
    assert _run(env.folder / "never-there.pdf") == {"error": "File not found"}


def test_files_of_others_are_left_alone(env, pipeline):  # noqa: F811
    watched = _receive(env, _pdf(), "my-scans")
    _run(watched)
    assert watched.exists()  # a watch folder decides itself with its own setting
    link = env.folder / "link.pdf"
    link.symlink_to(watched)
    assert not is_staged(link) and not is_staged(env.folder / "original" / "missing.pdf")
    original = Path(env.db.query(FileRecord).one().original_file_path)
    release(str(original), SimpleNamespace(original_file_path=str(original), sent_file_path=None))
    assert original.exists()


def _left(env: SimpleNamespace, name: str, content: bytes, age: float = OLD) -> Path:  # noqa: F811
    path = _receive(env, content, name=name)
    os.utime(path, (age, age))
    return path


def _log(env: SimpleNamespace, task: str, step: str, message: str, file_id=None, status="success") -> None:  # noqa: F811
    env.db.add(ProcessingLog(task_id=task, step_name=step, status=status, message=message, file_id=file_id))
    env.db.commit()


@pytest.fixture()
def old(env, monkeypatch):  # noqa: F811
    """A work directory as earlier versions left it. The time of the last change cannot be set, so the clock runs on."""
    later = time.time() + 8 * 24 * 3600
    monkeypatch.setattr("app.utils.received_files.time", MagicMock(time=lambda: later))
    _document(env, 1)
    _document(env, 2, deleted_at=datetime.now(UTC))
    files = {
        "kept": _left(env, "a.pdf", b"letter 1"),
        "kept in the trash": _left(env, "b.pdf", b"letter 2"),
        "gone": _left(env, "c.pdf", b"deleted letter"),
        "gone photo": _left(env, "d.jpg", b"deleted photo"),
        "never finished": _left(env, "e.pdf", b"no record was made"),
        "only copy": _left(env, "f.jpg", b"photo of document 1"),
        "no log": _left(env, "g.pdf", b"nobody knows"),
        "again alive": _left(env, "h.pdf", b"deleted once, sent again"),
        "state": _left(env, "processed_mails.json", b"{}"),
    }
    for letter, task in (("c", "c"), ("d", "d"), ("e", "e"), ("h", "h")):
        _log(env, task, "process_document", f"Processing file: {env.folder}/{letter}.pdf", status="in_progress")
        _log(env, task, "create_file_record", "Creating file record", status="in_progress")
        if letter != "e":
            _log(env, task, "create_file_record", "File record ID: 99")
    for name, task in (("d", "d"), ("f", "f")):
        _log(env, f"convert-{task}", "convert_to_pdf", f"Converting file: {name}.jpg", status="in_progress")
        _log(env, f"convert-{task}", "convert_to_pdf", f"Converted to PDF: {name}.pdf")
    _log(env, "f", "process_document", f"Processing file: {env.folder}/f.pdf", status="in_progress")
    _log(env, "f", "create_file_record", "File record ID: 1", file_id=1)
    _log(env, "h2", "process_document", f"Processing file: {env.folder}/h.pdf", status="in_progress")
    _log(env, "h2", "create_file_record", "File record ID: 1", file_id=1)
    return files


@pytest.mark.parametrize("apply", [False, True])
def test_only_what_is_certain_is_removed(env, old, apply):  # noqa: F811
    report = leftovers(env.db, apply=apply)
    assert {name: counts["files"] for name, counts in report.items()} == {
        "kept": 2,
        "gone": 2,
        "unknown": 4,
        "removed": 4 if apply else 0,
    }
    assert report["kept"]["bytes"] == 16
    useless = {"kept", "kept in the trash", "gone", "gone photo"}
    assert {name for name, path in old.items() if not path.exists()} == (useless if apply else set())
    assert (env.folder / "original" / "1.pdf").exists() and (env.folder / "original" / "2.pdf").exists()


def test_what_a_document_names_or_a_worker_may_need_is_not_listed(env):  # noqa: F811
    path = _left(env, "a.pdf", b"letter 1")
    assert not any(counts["files"] for counts in leftovers(env.db).values())  # just arrived
    later = time.time() + 8 * 24 * 3600
    assert leftovers(env.db, now=later)["unknown"]["files"] == 1
    _document(env, 1, local_filename=str(path))
    assert not any(counts["files"] for counts in leftovers(env.db, apply=True, now=later).values())


def test_the_command_is_a_dry_run_by_default(env, old):  # noqa: F811
    answer = CliRunner().invoke(cli, ["received-files", "--json-output"])
    report = json.loads(answer.output)
    assert answer.exit_code == 0 and report["dry_run"] and report["removed"] == {"files": 0, "bytes": 0}
    assert all(path.exists() for path in old.values())
    assert "Dry run" in CliRunner().invoke(cli, ["received-files"]).output
    assert json.loads(CliRunner().invoke(cli, ["received-files", "--json-output", "--apply"]).output)["removed"][
        "files"
    ]
    assert not old["gone"].exists() and settings.workdir == str(env.folder)
