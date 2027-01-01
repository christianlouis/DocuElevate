"""Every version of a document and the pages it was made from (#2082)."""

import hashlib
import importlib.util
import json
import os
import re
import shutil
import sqlite3
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import pikepdf
import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations
from click.testing import CliRunner
from sqlalchemy.orm import Session, sessionmaker

from app.cli import cli
from app.config import settings
from app.database import Base
from app.models import (
    DocumentMergeProposal,
    DocumentSource,
    DocumentSplitProposal,
    DocumentVersion,
    FileRecord,
    ProcessingLog,
    VersionStamp,
)
from app.services import document_merge
from app.services.account_deletion import CONFIRMATION, delete_account
from app.tasks import document_merge as merge_task
from app.tasks import embed_metadata_into_pdf as embed
from app.tasks import split_on_ingest
from app.tasks.process_document import process_document
from app.utils import document_versions as versions
from app.utils import pdf_unlock, signed_restore, system_reset, text_layer_backfill, trash
from app.utils.page_turns import PageEdits, apply_edits
from tests.next_pages import make_letter, make_tribe, signed_in

ROOT = Path(__file__).resolve().parents[1]
pytestmark = [pytest.mark.integration, pytest.mark.requires_db]


@pytest.fixture(autouse=True)
def world(db_session: Session, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(settings, "workdir", str(tmp_path))
    monkeypatch.setattr(settings, "multi_user_enabled", True)
    monkeypatch.setattr(settings, "vector_index_enabled", False)
    monkeypatch.setattr(settings, "enable_deduplication", False)
    monkeypatch.setattr(settings, "split_on_ingest_enabled", False)
    factory = sessionmaker(bind=db_session.get_bind(), autoflush=False)
    # app.tasks.process_document as an attribute is the task, not the module.
    for module in (embed, split_on_ingest, merge_task, sys.modules["app.tasks.process_document"]):
        monkeypatch.setattr(module, "SessionLocal", factory)
    monkeypatch.setattr("app.utils.meilisearch_client.delete_document", lambda file_id: True)
    monkeypatch.setattr("app.tasks.agent_sidecar.queue_property_index", lambda *args: None)
    for name in ("original", "processed", "tmp"):
        (tmp_path / name).mkdir()
    make_tribe(db_session, "house", {"anna": "Anna", "ben": "Ben"})
    make_tribe(db_session, "other", {"zoe": "Zoe"})


def _pdf(path: Path, pages: int = 2) -> Path:
    with pikepdf.new() as pdf:
        for number in range(pages):
            page = pdf.add_blank_page(page_size=(400, 600 + number))
            page.obj.Contents = pdf.make_stream(b"0 0 m 9 9 l S % " + path.name.encode())
        pdf.save(path)
    return path


def _sha(path: str | Path) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def _document(db: Session, root: Path, name: str = "letter", pages: int = 2, **fields) -> int:
    original = _pdf(root / "original" / f"{name}.pdf", pages)
    fields = {"owner": "anna", "tribe_id": "house", "mime_type": "application/pdf"} | fields
    file_id = make_letter(db, title=name, original_file_path=str(original), **fields)
    record = db.get(FileRecord, file_id)
    record.filehash = _sha(original)
    db.commit()
    return file_id


def _file_it(db: Session, root: Path, file_id: int, name: str = "Rechnung") -> Path:
    """Run what processing does to the file: a working copy, the turns a person chose, filing."""
    db.expire_all()
    record = db.get(FileRecord, file_id)
    working = Path(shutil.copy(record.original_file_path, root / "tmp" / f"{file_id}.pdf"))
    if record.page_turns:
        apply_edits(str(working), PageEdits.turned(json.loads(record.page_turns)))
    db.add(ProcessingLog(file_id=file_id, step_name="copy_file", status="success"))
    db.commit()
    with patch.object(embed.finalize_document_storage, "delay") as finalize:
        result = embed.embed_metadata_into_pdf.run(str(working), "Text", {"filename": name}, file_id=file_id)
    assert "error" not in result
    db.expire_all()
    return Path(finalize.call_args.args[1])


def _turn(db: Session, root: Path, file_id: int, angle: int, person: str = "anna") -> Path:
    record = db.get(FileRecord, file_id)
    with pikepdf.open(record.original_file_path) as pdf:
        pages = len(pdf.pages)
    record.page_turns, record.page_turns_by = json.dumps([angle] + [0] * (pages - 1)), person
    db.commit()
    return _file_it(db, root, file_id)


def _rows(db: Session, file_id: int) -> list[DocumentVersion]:
    db.expire_all()
    return versions.versions_of(db, file_id)


def test_turning_twice_keeps_every_file(db_session, tmp_path):
    file_id = _document(db_session, tmp_path)
    first = _file_it(db_session, tmp_path, file_id)
    turned = [_turn(db_session, tmp_path, file_id, angle) for angle in (90, 180)]
    assert {first, *turned} == {first}  # one name, here and at every destination

    rows = _rows(db_session, file_id)
    assert [(row.number, row.kind, row.made_by, row.made_from) for row in rows] == [
        (0, "received", None, None),
        (1, "processed", None, 0),
        (2, "edited", "anna", 0),
        (3, "edited", "anna", 0),
    ]
    assert len({row.sha256 for row in rows}) == 4
    assert [_sha(row.path) for row in rows] == [row.sha256 for row in rows]
    assert json.loads(rows[3].steps)[0] == {"step": "turn", "angles": [180, 0], "by": "person"}
    assert rows[3].program and rows[3].media_type == "application/pdf"
    assert _sha(first) == rows[3].sha256
    assert not list((tmp_path / "processed").glob(".publish-*"))


def test_the_same_result_again_is_no_new_version(db_session, tmp_path):
    file_id = _document(db_session, tmp_path)
    _file_it(db_session, tmp_path, file_id)
    _turn(db_session, tmp_path, file_id, 90)
    count = len(_rows(db_session, file_id))
    _file_it(db_session, tmp_path, file_id)
    assert len(_rows(db_session, file_id)) == count
    # Another name in the details changes the bytes. The machine did that; Anna turned the page before.
    _file_it(db_session, tmp_path, file_id, "Mahnung")
    last = _rows(db_session, file_id)[-1]
    assert (last.number, last.kind, last.made_by) == (count, "processed", None)


def test_a_working_copy_from_another_disk_never_writes_into_a_kept_file(db_session, tmp_path, monkeypatch):
    """A move between disks copies into the file that is there, which would change the version linked to it."""

    def move(source, target):
        with open(source, "rb") as read, open(target, "r+b" if os.path.exists(target) else "wb") as write:
            write.truncate()
            shutil.copyfileobj(read, write)
        os.unlink(source)

    monkeypatch.setattr(embed.shutil, "move", move)
    file_id = _document(db_session, tmp_path)
    _file_it(db_session, tmp_path, file_id)
    _turn(db_session, tmp_path, file_id, 90)
    rows = _rows(db_session, file_id)
    assert [_sha(row.path) for row in rows] == [row.sha256 for row in rows]


@pytest.mark.parametrize("step", ["intake", "filing", "split", "merge"])
def test_nobody_waits_for_a_kept_version(tmp_path, monkeypatch, step):
    """Other sessions write while a document is processed. On SQLite one open write blocks them all (lite image)."""
    path = tmp_path / "real.db"
    engine = sa.create_engine(f"sqlite:///{path}", connect_args={"timeout": 0.2})
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, autoflush=False)
    modules = [sys.modules["app.tasks.process_document"], embed, split_on_ingest, merge_task]
    seen = []

    def write(*args, **_kwargs):
        with sqlite3.connect(path, timeout=0.2) as other:
            other.execute("BEGIN IMMEDIATE")
        seen.append(args)

    for module in modules:
        monkeypatch.setattr(module, "SessionLocal", factory)
    for module in modules[:3]:
        monkeypatch.setattr(module, "log_task_progress", write)
    monkeypatch.setattr(document_merge, "add_page", lambda writer, page: (write("page"), writer.add_page(page)))
    with factory() as db:
        make_tribe(db, "house", {"anna": "Anna"})
        if step == "intake":
            _take_in(str(_pdf(tmp_path / "new.pdf")), "new.pdf", owner_id="anna")
        else:
            file_id = _document(db, tmp_path, pages=5)
            changes = {"filing": _file_it, "split": _split, "merge": _merge}
            changes[step](db, tmp_path, file_id)
        assert db.query(DocumentVersion).count()
    assert seen
    engine.dispose()


def test_storage_without_hard_links_gets_copies(db_session, tmp_path, monkeypatch):
    monkeypatch.setattr(versions.os, "link", lambda *_args: (_ for _ in ()).throw(OSError("no links")))
    file_id = _document(db_session, tmp_path)
    filed = _file_it(db_session, tmp_path, file_id)
    row = _rows(db_session, file_id)[1]
    assert _sha(row.path) == row.sha256 == _sha(filed)
    assert os.stat(filed).st_nlink == 1
    assert [one.name for one in versions.folder_of(file_id).iterdir()] == [Path(row.path).name]


def test_the_log_says_what_the_machine_did(db_session, tmp_path):
    file_id = _document(db_session, tmp_path)
    detail = json.dumps({"pages": 2, "rotated": [1], "deskewed": True, "cropped": [0]})
    entries = (("clean_scan", '{"deskewed": true, "rotated": [0]}'), ("copy_file", None), ("clean_scan", detail))
    for step, text in entries:
        db_session.add(ProcessingLog(file_id=file_id, step_name=step, status="success", detail=text))
    for step, status in (("embed_text_layer", "success"), ("archive_pdf", "skipped")):
        db_session.add(ProcessingLog(file_id=file_id, step_name=step, status=status))
    db_session.commit()
    assert versions._machine_steps(db_session, file_id) == [
        {"step": "turn", "pages": [2], "by": "machine"},
        {"step": "straighten", "by": "machine"},
        {"step": "crop", "pages": [1], "by": "machine"},
        {"step": "text", "by": "machine"},
    ]


# --- the received file ------------------------------------------------------------------------------------------------


def _split(db: Session, root: Path, file_id: int) -> None:
    stored = {"parts": [{"start_page": 0, "end_page": 2}, {"start_page": 3, "end_page": 4}], "dropped": [1]}
    stored["ingest"] = {"manual": True, "owner_id": "anna", "people": [[], []]}
    row = DocumentSplitProposal(file_id=file_id, status="applying", detector_version=1, page_count=5)
    row.parts = json.dumps(stored)
    db.add(row)
    db.commit()
    with patch.object(process_document, "delay") as delay, patch.object(split_on_ingest, "invalidate_upcoming_counts"):
        assert split_on_ingest._hand_on_parts("task", file_id)["parts"] == 2
    for call in delay.call_args_list:
        _take_in(*call.args, **call.kwargs)


def _take_in(path: str, name: str, **kwargs) -> None:
    kwargs.pop("split_checked", None)
    with (
        patch("app.tasks.process_document.extract_metadata_with_gpt"),
        patch("app.tasks.process_document.process_with_ocr"),
        patch("app.tasks.process_document.clean_scan_pages", create=True),
    ):
        process_document.run(path, name, split_checked=True, **kwargs)


def _merge(db: Session, root: Path, file_id: int) -> int:
    second = _document(db, root, "second", 1)
    row = DocumentMergeProposal(
        owner_id="anna", first_file_id=file_id, merge_key="k", merger_version=1, status="applying"
    )
    row.file_ids = json.dumps([second, file_id])
    db.add(row)
    db.commit()
    with patch.object(process_document, "delay") as delay:
        assert merge_task.apply_document_merge.run(row.id)["status"] == "applied"
    _take_in(*delay.call_args.args, **delay.call_args.kwargs)
    return second


def _unlock(db: Session, root: Path, file_id: int) -> None:
    record = db.get(FileRecord, file_id)
    target = Path(record.original_file_path).with_suffix(pdf_unlock.UNLOCKED_SUFFIX)
    with pikepdf.open(record.original_file_path) as pdf:
        pdf.docinfo["/Title"] = "open"
        pdf.save(target)
    pdf_unlock.swap_in_unlocked_copy(db, record, str(target), continue_processing=True, asked_by="anna")


def _add_layer(db: Session, root: Path, file_id: int) -> None:
    def layered(source, target, **_kwargs):
        with pikepdf.open(source) as pdf:
            pdf.docinfo["/Title"] = "with text"
            pdf.save(target)
        return True

    db.get(FileRecord, file_id).ocr_text = "x" * 50
    db.commit()
    with (
        patch.object(text_layer_backfill, "embed_text_layer", layered),
        patch.object(text_layer_backfill, "has_text_layer", lambda path: b"with text" in Path(path).read_bytes()),
        patch.object(text_layer_backfill, "count_pages", return_value=5),
    ):
        assert text_layer_backfill.add_layer(file_id, "anna") == "added"
    assert text_layer_backfill.take_back_layer(file_id, "anna") == "taken_back"


def _restore_signed(db: Session, root: Path, file_id: int) -> None:
    with patch.object(signed_restore, "is_signed", return_value=True):
        assert signed_restore.restore(file_id, "anna") == "restored"


@pytest.mark.parametrize(
    ("change", "steps"),
    [
        (lambda db, root, file_id: _turn(db, root, file_id, 270), ["turn"]),
        (_add_layer, ["text", "take_back"]),
        (_restore_signed, ["signed_original"]),
        (_unlock, ["unlock"]),
        (_split, []),
        (_merge, []),
    ],
    ids=["turn", "text", "signed", "unlock", "split", "merge"],
)
def test_the_received_file_never_changes(db_session, tmp_path, change, steps):
    file_id = _document(db_session, tmp_path, pages=5)
    received = tmp_path / "original" / "letter.pdf"
    before = _sha(received)
    _file_it(db_session, tmp_path, file_id)
    change(db_session, tmp_path, file_id)
    rows = _rows(db_session, file_id)
    assert _sha(received) == before == rows[0].sha256
    assert rows[0].path == str(received)
    assert [json.loads(row.steps)[0]["step"] for row in rows[2:]] == steps
    assert [_sha(row.path) for row in rows] == [row.sha256 for row in rows]


# --- split and merged documents ----------------------------------------------------------------------------------------


@pytest.mark.parametrize("turned", [False, True])
def test_a_letter_names_its_stack_the_pages_and_the_checksum(db_session, tmp_path, turned):
    stack = _document(db_session, tmp_path, "stack", 5)
    if turned:
        db_session.get(FileRecord, stack).page_turns = "[90, 180, 0, 0, 0]"
        db_session.commit()
        _file_it(db_session, tmp_path, stack)
    received = _sha(tmp_path / "original" / "stack.pdf")
    _split(db_session, tmp_path, stack)
    letters = db_session.query(FileRecord).filter_by(split_parent_id=stack).order_by(FileRecord.id).all()
    found = [db_session.query(DocumentSource).filter_by(file_id=letter.id).one() for letter in letters]
    assert [json.loads(one.pages) for one in found] == [[1, 3], [4, 5]]  # page 2 was thrown away
    # Cut from the received file, also when a person turned pages of the finished copy.
    assert {(one.source_file_id, one.source_version, one.sha256) for one in found} == {(stack, 0, received)}
    assert _sha(tmp_path / "original" / "stack.pdf") == received
    assert [one.turns for one in found] == (["[90, 0]", None] if turned else [None, None])
    angles = []
    for letter in letters:
        with pikepdf.open(letter.original_file_path) as pdf:
            angles.append([int(page.get("/Rotate", 0)) for page in pdf.pages])
    assert angles == [[90 if turned else 0, 0], [0, 0]]
    assert [_rows(db_session, letter.id)[0].number for letter in letters] == [0, 0]


def _split_again(client, scan: int, parts: list[tuple[int, int]], person: str = "anna", status: int = 202, **body):
    """Cut *scan* once more on the way the page takes, and take in the letters that are new."""
    base = f"/api/document-splits/{scan}"
    with signed_in(client, person), patch.object(split_on_ingest.split_incoming_document, "delay") as asked:
        started = client.post(f"{base}/start?again=true")
        parts = [{"start": first, "end": last} for first, last in parts]
        answer = client.post(f"{base}/apply", json={"parts": parts, **body})
    if status != 202:
        return started, answer
    assert (started.status_code, answer.status_code) == (200, 202), answer.text
    asked.assert_called_once_with(scan)
    with patch.object(process_document, "delay") as delay, patch.object(split_on_ingest, "invalidate_upcoming_counts"):
        result = split_on_ingest._hand_on_parts("task", scan)
    for call in delay.call_args_list:
        _take_in(*call.args, **call.kwargs)
    return result, delay.call_count


def _letters_with_pages(db: Session, scan: int) -> dict[int, list[int]]:
    db.expire_all()
    found = db.query(FileRecord).filter_by(split_parent_id=scan).order_by(FileRecord.id)
    return {
        int(one.id): json.loads(db.query(DocumentSource).filter_by(file_id=one.id).one().pages) for one in found.all()
    }


def test_a_stack_is_split_again_and_the_old_letters_stay(client, db_session, tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "auth_enabled", True)
    stack = _document(db_session, tmp_path, "stack", 5)
    before = _sha(tmp_path / "original" / "stack.pdf")
    _split(db_session, tmp_path, stack)
    first, last = _letters_with_pages(db_session, stack)
    assert _letters_with_pages(db_session, stack) == {first: [1, 3], last: [4, 5]}

    # Page 2 comes back, pages 4 and 5 keep their borders.
    result, new = _split_again(client, stack, [(1, 2), (3, 3), (4, 5)])
    assert (result["parts"], new) == (3, 2)
    pages = _letters_with_pages(db_session, stack)
    assert list(pages.values()) == [[1, 3], [4, 5], [1, 2], [3]]
    second, third = list(pages)[2:]
    with signed_in(client, "anna"):
        made = client.get(f"/api/files/{stack}/versions").json()["made"]
        letters = client.get(f"/api/document-splits/{stack}/letters").json()
    assert [one["url"] for one in made["letters"]] == [f"/files/{one}" for one in (second, third, last)]
    assert [one["url"] for one in made["earlier"]] == [f"/files/{first}"] and made["unused"] is None
    assert letters["status"] == "applied" and [one["file_id"] for one in letters["letters"]] == [second, third, last]

    assert split_on_ingest.resume_stalled_splits.run()["cleaned"] == 2  # the part files of both divisions

    # The first borders once more: nothing new. A letter that was deleted for good is made again.
    result, new = _split_again(client, stack, [(1, 3), (4, 5)], dropped=[2])
    assert new == 0 and _letters_with_pages(db_session, stack) == pages
    trash.delete_permanently(db_session, [db_session.get(FileRecord, last)])
    result, new = _split_again(client, stack, [(1, 3), (4, 5)], dropped=[2])
    assert new == 1 and sorted(_letters_with_pages(db_session, stack).values()) == [[1, 2], [1, 3], [3], [4, 5]]
    assert _sha(tmp_path / "original" / "stack.pdf") == before


def test_until_it_is_confirmed_nothing_changes(client, db_session, tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "auth_enabled", True)
    stack = _document(db_session, tmp_path, "stack", 5)
    _split(db_session, tmp_path, stack)
    base = f"/api/document-splits/{stack}"
    with signed_in(client, "anna"):
        letters = client.get(f"{base}/letters").json()
        assert client.put(f"{base}/parts", json={"parts": [{"start": 1, "end": 5}]}).status_code == 409
        assert client.post(f"{base}/start?again=true").status_code == 200
        body = {"parts": [{"start": 1, "end": 4}, {"start": 5, "end": 5}]}
        assert client.put(f"{base}/parts", json=body).json()["status"] == "proposed"
        assert client.get(base).json()["status"] == "applied"
        assert client.get(base).json()["dropped"] == [2]
        assert client.get(f"{base}/letters").json() == letters
        assert "ingest" not in (raw := client.get(f"/api/files/{stack}/split-proposal").text)
        assert str(tmp_path) not in raw and "again" not in raw
        page = client.get(f"/files/splits?scan={stack}&cut=1")
        assert page.status_code == 200
    db_session.expire_all()
    row = db_session.query(DocumentSplitProposal).filter_by(file_id=stack).one()
    assert row.status == "applied" and len(_letters_with_pages(db_session, stack)) == 2


@pytest.mark.parametrize("person", ["ben", "zoe"])
def test_nobody_else_splits_it_again(client, db_session, tmp_path, monkeypatch, person):
    monkeypatch.setattr(settings, "auth_enabled", True)
    stack = _document(db_session, tmp_path, "stack", 5)
    _split(db_session, tmp_path, stack)
    before = db_session.query(DocumentSplitProposal.parts).filter_by(file_id=stack).scalar()
    for answer in _split_again(client, stack, [(1, 1), (2, 5)], person, status=403):
        assert answer.status_code in (403, 404)
    db_session.expire_all()
    assert db_session.query(DocumentSplitProposal.parts).filter_by(file_id=stack).scalar() == before


def test_a_new_division_that_fails_leaves_the_stack_as_it_was(client, db_session, tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "auth_enabled", True)
    stack = _document(db_session, tmp_path, "stack", 5)
    _split(db_session, tmp_path, stack)
    base = f"/api/document-splits/{stack}"
    with signed_in(client, "anna"), patch.object(split_on_ingest.split_incoming_document, "delay"):
        letters = client.get(f"{base}/letters").json()
        client.post(f"{base}/start?again=true")
        body = {"parts": [{"start": 1, "end": 4}, {"start": 5, "end": 5}]}
        assert client.post(f"{base}/apply", json=body).status_code == 202
        assert client.post(f"{base}/start?again=true").status_code in (200, 409)
        with patch.object(split_on_ingest, "write_parts", side_effect=OSError("disk full")):
            assert split_on_ingest._hand_on_parts("task", stack)["status"] == "failed"
        db_session.expire_all()
        assert client.get(f"{base}/letters").json() == letters
        item = client.get(base).json()
        assert (item["status"], item["apply_failed"], item["parts"]) == ("proposed", True, body["parts"])
        assert client.post(f"{base}/start?again=true").status_code == 200  # a new start forgets the failure
        assert client.get(base).json()["status"] == "applied"


def test_letters_that_still_wait_keep_their_files_and_their_origin(client, db_session, tmp_path, monkeypatch):
    """The queue is long: the first letters are read only after the stack was split again."""
    monkeypatch.setattr(settings, "auth_enabled", True)
    stack = _document(db_session, tmp_path, "stack", 5)
    with patch(f"{__name__}._take_in") as later:
        _split(db_session, tmp_path, stack)
    _split_again(client, stack, [(1, 1), (2, 5)])
    for call in later.call_args_list:
        _take_in(*call.args, **call.kwargs)
    assert sorted(_letters_with_pages(db_session, stack).values()) == [[1], [1, 3], [2, 3, 4, 5], [4, 5]]


def test_a_stack_split_at_the_door_is_named_as_well(db_session, tmp_path):
    stack = _document(db_session, tmp_path, "stack", 4)
    parts = [{"start_page": 0, "end_page": 0}, {"start_page": 1, "end_page": 3}]
    found = {"status": "proposed", "page_count": 4, "confidence": 0.99, "parts": json.dumps({"parts": parts})}
    with (
        patch.object(split_on_ingest, "analyse_pdf", return_value=found),
        patch.object(process_document, "delay") as delay,
    ):
        assert split_on_ingest.split_incoming_document.run(stack, owner_id="anna")["status"] == "applied"
    for call in delay.call_args_list:
        _take_in(*call.args, **call.kwargs)
    sources = db_session.query(DocumentSource).order_by(DocumentSource.id).all()
    assert [(one.source_file_id, one.source_version, one.pages) for one in sources] == [
        (stack, 0, "[1]"),
        (stack, 0, "[2, 3, 4]"),
    ]
    assert {one.sha256 for one in sources} == {_sha(tmp_path / "original" / "stack.pdf")}


def test_a_merged_document_names_its_parts_in_order(db_session, tmp_path):
    first = _document(db_session, tmp_path, "first", 1)
    second = _merge(db_session, tmp_path, first)
    sources = db_session.query(DocumentSource).order_by(DocumentSource.position).all()
    assert [(one.source_file_id, one.source_version, one.pages) for one in sources] == [
        (second, 0, "[1]"),
        (first, 0, "[1]"),
    ]
    merged = db_session.get(FileRecord, sources[0].file_id)
    assert merged.id not in (first, second) and merged.owner_id == "anna"
    assert [one.sha256 for one in sources] == [
        _sha(tmp_path / "original" / f"{name}.pdf") for name in ("second", "first")
    ]


def test_a_turned_page_is_merged_upright_from_the_received_file(db_session, tmp_path):
    first = _document(db_session, tmp_path, "first", 1)
    received = _sha(tmp_path / "original" / "first.pdf")
    db_session.get(FileRecord, first).page_turns = "[90]"
    db_session.commit()
    _file_it(db_session, tmp_path, first)
    _merge(db_session, tmp_path, first)
    source = db_session.query(DocumentSource).filter_by(source_file_id=first).one()
    assert (source.source_version, source.sha256, source.turns) == (0, received, "[90]")
    with pikepdf.open(db_session.get(FileRecord, source.file_id).original_file_path) as pdf:
        assert [int(page.get("/Rotate", 0)) for page in pdf.pages] == [0, 90]
    assert _sha(tmp_path / "original" / "first.pdf") == received
    assert not list(tmp_path.rglob("*.part"))


@pytest.mark.parametrize(("texts", "forced"), [((True, False), True), ((True, True), False), ((False, False), False)])
def test_a_merged_scan_is_read_although_the_other_page_has_text(db_session, tmp_path, texts, forced):
    """The received scan has no text. Beside a page with text the document would pass as read."""
    ids = [_document(db_session, tmp_path, name, 1) for name in ("first", "second")]
    for file_id, text in zip(ids, texts, strict=True):
        with pikepdf.open(db_session.get(FileRecord, file_id).original_file_path, allow_overwriting_input=True) as pdf:
            font = pikepdf.Dictionary(
                Type=pikepdf.Name.Font, Subtype=pikepdf.Name.Type1, BaseFont=pikepdf.Name.Helvetica
            )
            pdf.pages[0].obj.Resources = pikepdf.Dictionary(Font=pikepdf.Dictionary(F1=font))
            pdf.pages[0].obj.Contents = pdf.make_stream(b"BT /F1 12 Tf 50 50 Td (words) Tj ET" if text else b"")
            pdf.save()
    row = DocumentMergeProposal(
        owner_id="anna", first_file_id=ids[0], merge_key="k", merger_version=1, status="applying"
    )
    row.file_ids = json.dumps(ids)
    db_session.add(row)
    db_session.commit()
    with patch.object(process_document, "delay") as delay:
        assert merge_task.apply_document_merge.run(row.id)["status"] == "applied"
    assert delay.call_args.kwargs.get("force_cloud_ocr", False) is forced


def test_a_file_that_happens_to_be_the_same_gets_no_foreign_sources(db_session, tmp_path):
    """The merge is Anna's. Zoe uploads the same bytes and learns nothing about it."""
    first = _document(db_session, tmp_path, "first", 1)
    _merge(db_session, tmp_path, first)
    merged = db_session.query(DocumentSource).first().file_id
    copy = tmp_path / "upload.pdf"
    shutil.copy(db_session.get(FileRecord, merged).original_file_path, copy)
    _take_in(str(copy), "upload.pdf", owner_id="zoe")
    hers = db_session.query(FileRecord).filter_by(owner_id="zoe").one()
    assert db_session.query(DocumentSource).filter_by(file_id=hers.id).count() == 0


# --- who may see and who may delete ------------------------------------------------------------------------------------


def test_only_those_who_see_the_document_read_its_versions(db_session, tmp_path):
    shared = _document(db_session, tmp_path, "shared")
    private = _document(db_session, tmp_path, "private", is_private=True)
    for file_id in (shared, private):
        _file_it(db_session, tmp_path, file_id)
    seen = {
        person: [len(versions.visible_versions(db_session, file_id, person)) for file_id in (shared, private)]
        for person in ("anna", "ben", "zoe", None)
    }
    assert seen == {"anna": [2, 2], "ben": [2, 0], "zoe": [0, 0], None: [0, 0]}


def test_rows_are_never_changed(db_session, tmp_path):
    file_id = _document(db_session, tmp_path)
    _file_it(db_session, tmp_path, file_id)
    row = _rows(db_session, file_id)[0]
    row.sha256 = "0" * 64
    with pytest.raises(RuntimeError):
        db_session.flush()
    db_session.rollback()
    db_session.delete(_rows(db_session, file_id)[0])
    with pytest.raises(RuntimeError):
        db_session.flush()
    db_session.rollback()


def test_only_the_two_deletions_touch_the_tables():
    """Whoever changes or deletes these rows in bulk has to do it here, where it is explained."""
    writes = re.compile(r"\b(?:update|delete)\((?:DocumentVersion|DocumentSource)\b|document_(?:versions|sources)\W")
    users = {
        str(path.relative_to(ROOT))
        for path in (ROOT / "app").rglob("*.py")
        if "document_versions import" not in (text := path.read_text(encoding="utf-8"))
        and writes.search(re.sub(r"(?:import|utils\.)?\s*document_versions(?: as|[,.)\n])", "", text))
    }
    assert users <= {"app/models.py", "app/utils/document_versions.py", "app/utils/junk_cleanup.py"}
    named = {
        str(path.relative_to(ROOT))
        for path in (ROOT / "app").rglob("*.py")
        if re.search(r"\bDocument(?:Version|Source)\b", path.read_text(encoding="utf-8"))
    }
    assert named == {
        "app/api/document_versions.py",  # these three only read
        "app/services/document_history.py",
        "app/services/proof_package.py",
        "app/models.py",
        "app/utils/document_versions.py",
        "app/utils/trash.py",
        "app/utils/version_stamp.py",  # only reads them, and drops its own stamps
    }


def _delete(db: Session, *file_ids: int, **options) -> None:
    old = datetime.now(timezone.utc) - timedelta(days=400)
    records = trash.with_trashed(db.query(FileRecord)).filter(FileRecord.id.in_(file_ids)).all()
    for record in records:
        record.deleted_at = old
    db.commit()
    assert set(file_ids) <= set(trash.delete_permanently(db, records, **options))
    db.expire_all()


def test_deleting_for_good_takes_every_version_along(db_session, tmp_path):
    file_id = _document(db_session, tmp_path)
    other = _document(db_session, tmp_path, "other")
    for one in (file_id, other):
        _file_it(db_session, tmp_path, one, f"Name {one}")
    _turn(db_session, tmp_path, file_id, 90)
    paths = [Path(row.path) for row in _rows(db_session, file_id)]
    _delete(db_session, file_id)
    assert not any(path.exists() for path in paths)
    assert not versions.folder_of(file_id).exists()
    assert {row.file_id for row in db_session.query(DocumentVersion)} == {other}
    assert all(Path(row.path).exists() for row in _rows(db_session, other))


def test_the_checksum_and_the_pages_outlive_the_stack(db_session, tmp_path):
    stack = _document(db_session, tmp_path, "stack", 5)
    _file_it(db_session, tmp_path, stack)
    _split(db_session, tmp_path, stack)
    digest = _sha(tmp_path / "original" / "stack.pdf")

    _delete(db_session, stack)  # stays as proof: the received file and its row, nothing that was made from it
    assert [(row.number, row.sha256) for row in _rows(db_session, stack)] == [(0, digest)]
    assert not versions.folder_of(stack).exists()
    assert {one.source_file_id for one in db_session.query(DocumentSource)} == {stack}

    _delete(db_session, stack, with_original=True)
    assert not (tmp_path / "original" / "stack.pdf").exists()
    assert _rows(db_session, stack) == []
    left = db_session.query(DocumentSource).order_by(DocumentSource.id).all()
    assert [(one.source_file_id, one.sha256, one.pages) for one in left] == [
        (None, digest, "[1, 3]"),
        (None, digest, "[4, 5]"),
    ]


def test_deleting_an_account(db_session, tmp_path, monkeypatch):
    """Anna's versions go with their files. In Ben's document the change stays, without her name."""
    for name in ("meilisearch_deletion_mode", "vector_index_deletion_mode"):
        monkeypatch.setattr(settings, name, "never_used", raising=False)
    monkeypatch.setattr(settings, "enable_search", False)
    hers = _document(db_session, tmp_path, "hers", 5)
    his = _document(db_session, tmp_path, "his", owner="ben")
    for file_id in (hers, his):
        _file_it(db_session, tmp_path, file_id, f"Name {file_id}")
        _turn(db_session, tmp_path, file_id, 90, person="anna")
    source = DocumentSource(file_id=his, position=0, source_file_id=hers, sha256="a" * 64, pages="[1]")
    source.created_at = datetime.now(timezone.utc)
    db_session.add(source)
    db_session.commit()
    paths = [Path(row.path) for row in _rows(db_session, hers)]
    delete_account(db_session, "anna", confirmation=CONFIRMATION)
    assert not any(path.exists() for path in paths)
    assert not versions.folder_of(hers).exists()
    rows = db_session.query(DocumentVersion).order_by(DocumentVersion.number).all()
    assert {row.file_id for row in rows} == {his}
    assert (rows[-1].kind, rows[-1].made_by) == ("edited", "deleted")
    assert all(Path(row.path).exists() for row in rows)
    assert db_session.get(FileRecord, his).page_turns_by == "deleted"
    source = db_session.query(DocumentSource).one()
    assert (source.source_file_id, source.sha256, source.pages) == (None, "a" * 64, "[1]")


def test_a_reset_empties_the_folder(tmp_path):
    (tmp_path / "versions" / "1").mkdir(parents=True)
    (tmp_path / "versions" / "1" / "1-abc.pdf").write_bytes(b"x")
    system_reset._wipe_workdir_data(str(tmp_path))
    assert not list((tmp_path / "versions").rglob("*.pdf"))


# --- documents from before ---------------------------------------------------------------------------------------------


def _older(db: Session, root: Path, name: str, **fields) -> int:
    processed = _pdf(root / "processed" / f"{name}.pdf", 3)
    return _document(db, root, name, processed_file_path=str(processed), **fields)


def test_the_command_only_counts_unless_told_otherwise(db_session, tmp_path):
    older = [_older(db_session, tmp_path, f"old{number}") for number in range(3)]
    foreign = _older(db_session, tmp_path, "foreign", owner="ben")
    lost = _older(db_session, tmp_path, "lost")
    for folder in ("original", "processed"):
        (tmp_path / folder / "lost.pdf").unlink()
    before = {path: _sha(path) for path in tmp_path.rglob("*.pdf")}

    arguments = ["versions", "--owner", "anna"]
    trial = json.loads(CliRunner().invoke(cli, arguments, catch_exceptions=False).output)
    assert trial == {"dry_run": True, "documents": 3, "without_original": 1, "not_linked": 0}
    assert db_session.query(DocumentVersion).count() == 0

    first = json.loads(CliRunner().invoke(cli, [*arguments, "--apply", "--limit", "2"]).output)
    assert first["documents"] == 2 and _rows(db_session, older[0]) == []
    CliRunner().invoke(cli, [*arguments, "--apply"], catch_exceptions=False)
    for file_id in older:
        received, present = _rows(db_session, file_id)
        assert (received.number, received.kind, received.steps) == (0, "received", "[]")
        assert (present.number, present.kind) == (1, "processed")
        assert json.loads(present.steps) == [{"step": "unrecorded", "by": "machine"}]
        assert os.path.samefile(present.path, db_session.get(FileRecord, file_id).processed_file_path)
    assert _rows(db_session, foreign) == _rows(db_session, lost) == []
    assert {path: _sha(path) for path in before} == before
    again = json.loads(CliRunner().invoke(cli, [*arguments, "--apply"]).output)
    assert again["documents"] == 0


def test_the_command_never_copies_the_archive(db_session, tmp_path, monkeypatch):
    monkeypatch.setattr(versions.os, "link", lambda *_args: (_ for _ in ()).throw(OSError("no links")))
    file_id = _older(db_session, tmp_path, "old")
    assert versions.record_older(db_session, "anna", limit=5, apply=True)["not_linked"] == 1
    assert [row.number for row in _rows(db_session, file_id)] == [0]
    assert not list(versions.folder_of(file_id).iterdir())


def test_an_older_file_is_noted_before_it_is_replaced(db_session, tmp_path):
    file_id = _older(db_session, tmp_path, "Rechnung")
    before = _sha(tmp_path / "processed" / "Rechnung.pdf")
    _turn(db_session, tmp_path, file_id, 90)
    rows = _rows(db_session, file_id)
    assert [row.kind for row in rows] == ["received", "processed", "edited"]
    assert rows[1].sha256 == before == _sha(rows[1].path)


def test_an_older_unlocked_pdf_keeps_the_checksum_of_the_protected_one(db_session, tmp_path):
    file_id = _document(db_session, tmp_path, "locked.unlocked")
    record = db_session.get(FileRecord, file_id)
    record.filehash = "b" * 64
    db_session.commit()
    versions.keep_present(db_session, record)
    received, unlocked = versions.versions_of(db_session, file_id)
    assert (received.sha256, received.path, received.size_bytes) == ("b" * 64, None, None)
    assert (unlocked.number, unlocked.path, unlocked.made_from) == (1, record.original_file_path, 0)


def test_the_person_who_turns_a_page_is_remembered(client, db_session, tmp_path):
    file_id = _document(db_session, tmp_path)
    record = db_session.get(FileRecord, file_id)
    record.processed_file_path = record.original_file_path
    db_session.commit()
    with signed_in(client, "anna"), patch("app.api.files.process_document.delay") as queue:
        queue.return_value.id = "task"
        assert client.post(f"/api/files/{file_id}/page-turns", json={"turns": {"1": 90}}).status_code == 202
    db_session.expire_all()
    assert db_session.get(FileRecord, file_id).page_turns_by == "anna"


# --- migration ----------------------------------------------------------------------------------------------------------


def test_migration(tmp_path):
    """Set MIGRATION_TEST_URL to an empty PostgreSQL database to run the same check there."""
    migrations = []
    for name in ("198_document_versions", "200_version_stamps", "204_source_turns", "221_stamp_renewals"):
        path = ROOT / "migrations" / "versions" / f"{name}.py"
        spec = importlib.util.spec_from_file_location(f"migration_{name}", path)
        migrations.append(importlib.util.module_from_spec(spec))
        spec.loader.exec_module(migrations[-1])
    engine = sa.create_engine(os.environ.get("MIGRATION_TEST_URL") or f"sqlite:///{tmp_path / 'm.db'}")
    tables = [DocumentVersion.__table__, DocumentSource.__table__, VersionStamp.__table__]
    with engine.begin() as connection:
        for name in ("files", "document_merge_proposals"):
            connection.execute(sa.text(f"CREATE TABLE {name} (id INTEGER PRIMARY KEY)"))
        connection.execute(sa.text("INSERT INTO files (id) VALUES (1)"))
        for migration in migrations:
            migration.op = Operations(MigrationContext.configure(connection))
            migration.upgrade()
            migration.upgrade()  # a second run changes nothing
        inspector = sa.inspect(connection)
        for table in tables:
            assert {column["name"] for column in inspector.get_columns(table.name)} == set(table.columns.keys())
            assert {index["name"] for index in inspector.get_indexes(table.name) if not index["unique"]} == {
                index.name for index in table.indexes
            }
        assert "page_turns_by" in {column["name"] for column in inspector.get_columns("files")}
        assert connection.scalar(sa.text("SELECT count(*) FROM files")) == 1
        for migration in reversed(migrations):
            migration.downgrade()
        assert not {table.name for table in tables} & set(sa.inspect(connection).get_table_names())
        for name in ("files", "document_merge_proposals"):
            connection.execute(sa.text(f"DROP TABLE {name}"))
    engine.dispose()
    assert {table.name for table in tables} <= set(Base.metadata.tables)
