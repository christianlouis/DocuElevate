"""The received file of a deleted stack stays as proof while letters made from it exist (#2083)."""

import hashlib
import io
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.config import settings
from app.models import (
    ArrivalStamp,
    DocumentSplitProposal,
    FileRecord,
    FileShare,
    InboundMail,
    InboundMailFile,
    TribeMembership,
)
from app.services.inbound_mail import mail_of_document
from app.utils import trash
from app.utils.trash import with_trashed
from tests.browser import launch_browser
from tests.live_app import live_app
from tests.next_pages import make_tribe, signed_in

SCAN = b"%PDF-1.4 the whole stack"
OLD = datetime.now(timezone.utc) - timedelta(days=400)


@pytest.fixture(autouse=True)
def world(db_session: Session, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    for name in ("multi_user_enabled", "allow_file_delete"):
        monkeypatch.setattr(settings, name, True)
    monkeypatch.setattr(settings, "vector_index_enabled", False)
    monkeypatch.setattr(settings, "workdir", str(tmp_path))
    monkeypatch.setattr("app.utils.meilisearch_client.delete_document", lambda file_id: True)
    monkeypatch.setattr("app.tasks.agent_sidecar.queue_property_index", lambda *args: None)
    for user in ("alice", "bob"):
        db_session.add(TribeMembership(user_id=user, tenant_id="t", tribe_id="family"))
    db_session.commit()


def _file(db: Session, root: Path, name: str, content: bytes = b"x", owner: str = "alice", **values) -> FileRecord:
    paths = {"original_file_path": f"original/{name}", "processed_file_path": f"processed/{name}"}
    for path in paths.values():
        (root / path).parent.mkdir(exist_ok=True)
        (root / path).write_bytes(content if path.startswith("original") else b"processed")
    record = FileRecord(
        owner_id=owner,
        tenant_id="t",
        tribe_id="family",
        filehash=name,
        file_size=1,
        original_filename=name,
        local_filename=f"tmp/{name}",
        ocr_text="secret text",
        ai_metadata='{"title": "Stack"}',
        **{key: str(root / path) for key, path in paths.items()},
        **values,
    )
    db.add(record)
    db.commit()
    return record


def _stack(db: Session, root: Path, letters: int = 2, owner: str = "alice") -> tuple[FileRecord, list[FileRecord]]:
    scan = _file(db, root, "scan.pdf", SCAN, deleted_at=OLD)
    db.add(DocumentSplitProposal(file_id=scan.id, status="applied", detector_version=1, parts='[{"start": 1}]'))
    db.add(FileShare(file_id=scan.id, owner_id="alice", shared_with_user_id="bob"))
    db.commit()
    return scan, [_file(db, root, f"letter{n}.pdf", owner=owner, split_parent_id=scan.id) for n in range(letters)]


def _rows(db: Session) -> set[int]:
    db.expire_all()
    return {row.id for row in with_trashed(db.query(FileRecord.id))}


def _as(monkeypatch: pytest.MonkeyPatch, user: str) -> None:
    monkeypatch.setattr("app.auth.get_current_user", lambda request: {"sub": user})


def _trash_letter(db: Session, letter: FileRecord) -> None:
    letter.deleted_at = OLD
    db.commit()


def test_the_original_outlives_the_stack_until_the_last_letter_goes(db_session: Session, tmp_path: Path):
    scan, letters = _stack(db_session, tmp_path)
    scan_id, letter_ids = scan.id, [letter.id for letter in letters]
    assert trash.purge_expired(db_session) == 1
    original = tmp_path / "original/scan.pdf"
    assert original.read_bytes() == SCAN
    assert not (tmp_path / "processed/scan.pdf").exists()
    assert db_session.get(FileRecord, scan_id, populate_existing=True) is None  # hidden everywhere
    kept = with_trashed(db_session.query(FileRecord)).filter_by(id=scan_id).one()
    assert (kept.ocr_text, kept.ai_metadata, kept.processed_file_path) == (None, None, None)
    assert db_session.query(FileShare).count() == 0
    assert db_session.query(DocumentSplitProposal).filter_by(file_id=scan_id).one().parts  # which pages became what
    assert trash.purge_expired(db_session) == 0

    _trash_letter(db_session, db_session.get(FileRecord, letter_ids[0]))
    trash.purge_expired(db_session)
    assert original.exists() and _rows(db_session) == {scan_id, letter_ids[1]}
    # The last letter can still be restored from the trash, so the original waits for its final deletion.
    last = db_session.get(FileRecord, letter_ids[1])
    last.deleted_at = datetime.now(timezone.utc)
    db_session.commit()
    trash.purge_expired(db_session)
    assert original.exists()
    trash.delete_permanently(db_session, [with_trashed(db_session.query(FileRecord)).filter_by(id=letter_ids[1]).one()])
    assert _rows(db_session) == set()
    assert not [path for path in tmp_path.rglob("*") if path.is_file()]


def test_a_stack_and_all_its_letters_leave_nothing_behind(db_session: Session, tmp_path: Path):
    _, letters = _stack(db_session, tmp_path)
    for letter in letters:
        _trash_letter(db_session, letter)
    assert trash.purge_expired(db_session) == 3
    assert _rows(db_session) == set()
    assert not [path for path in tmp_path.rglob("*") if path.is_file()]


def test_a_scan_that_was_cut_from_a_scan_keeps_the_whole_chain(db_session: Session, tmp_path: Path):
    scan, (part,) = _stack(db_session, tmp_path, letters=1)
    letter = _file(db_session, tmp_path, "inner.pdf", split_parent_id=part.id)
    ids = {scan.id, part.id, letter.id}
    _trash_letter(db_session, part)
    trash.purge_expired(db_session)
    assert _rows(db_session) == ids
    _trash_letter(db_session, db_session.get(FileRecord, letter.id))
    trash.purge_expired(db_session)
    assert _rows(db_session) == set()


def test_a_stack_without_a_stored_original_is_deleted_as_before(db_session: Session, tmp_path: Path):
    scan, letters = _stack(db_session, tmp_path)
    (tmp_path / "original/scan.pdf").unlink()
    ids = {letter.id for letter in letters}
    trash.purge_expired(db_session)
    assert _rows(db_session) == ids


def test_a_file_the_letter_shares_with_the_stack_is_left_alone(db_session: Session, tmp_path: Path):
    scan, (letter, _) = _stack(db_session, tmp_path)
    letter.original_file_path = scan.original_file_path
    _trash_letter(db_session, letter)
    trash.purge_expired(db_session)
    assert (tmp_path / "original/scan.pdf").exists()


def test_the_api_keeps_shows_and_removes_the_original(client: TestClient, db_session: Session, monkeypatch, tmp_path):
    scan, letters = _stack(db_session, tmp_path)
    scan_id = scan.id
    body = {"file_ids": [scan_id]}
    _as(monkeypatch, "alice")
    listed = client.get("/api/trash").json()
    assert [(item["id"], item["proof_for"]) for item in listed["items"]] == [(scan_id, 2)] and listed["kept"] == []
    assert client.get(f"/api/trash/{scan_id}/original").status_code == 404  # still an ordinary document in the trash
    assert client.post("/api/trash/delete", json=body).json()["deleted_ids"] == [scan_id]

    listed = client.get("/api/trash").json()
    assert listed["items"] == []
    assert [(item["id"], item["filename"], item["letters"]) for item in listed["kept"]] == [(scan_id, "scan.pdf", 2)]
    assert client.get(f"/api/trash/{scan_id}/original").content == SCAN
    # It is no document any more: it cannot be restored, and an ordinary delete does not touch it.
    assert client.post("/api/trash/restore", json=body).status_code == 404
    assert client.post("/api/trash/delete", json=body).status_code == 404
    assert client.get(f"/api/files/{scan_id}").status_code == 404

    assert client.post("/api/trash/delete", json=body | {"with_original": True}).status_code == 200
    assert not (tmp_path / "original/scan.pdf").exists()
    assert _rows(db_session) == {letter.id for letter in letters}


def test_the_time_stamp_stays_with_the_original(client: TestClient, db_session: Session, monkeypatch, tmp_path):
    scan, letters = _stack(db_session, tmp_path)
    scan_id = scan.id
    values = {"token": b"token", "stamped_at": OLD, "authority": "Test Authority", "issuer_state": "qualified"}
    digest = hashlib.sha256(SCAN).hexdigest()
    db_session.add(ArrivalStamp(file_id=scan_id, source_path=scan.original_file_path, sha256=digest, **values))
    db_session.commit()
    trash.purge_expired(db_session)
    _as(monkeypatch, "alice")
    assert [item["stamped"] for item in client.get("/api/trash").json()["kept"]] == [True]
    url = f"/api/trash/{scan_id}/original?stamped=true"
    with zipfile.ZipFile(io.BytesIO(client.get(url).content)) as package:
        assert (package.read("scan.pdf"), package.read("META-INF/timestamp.tst")) == (SCAN, b"token")
    _as(monkeypatch, "bob")
    assert client.get(url).status_code == 404

    for letter in letters:
        _trash_letter(db_session, letter)
    trash.purge_expired(db_session)
    assert db_session.query(ArrivalStamp).count() == 0


def test_everything_can_go_at_once(client: TestClient, db_session: Session, monkeypatch, tmp_path):
    scan, letters = _stack(db_session, tmp_path)
    _as(monkeypatch, "alice")
    assert client.post("/api/trash/delete", json={"file_ids": [scan.id], "with_original": True}).status_code == 200
    assert not (tmp_path / "original/scan.pdf").exists()
    assert _rows(db_session) == {letter.id for letter in letters}


@pytest.mark.parametrize("tribe", ["family", "neighbours"])
def test_whoever_holds_a_letter_does_not_get_the_stack(client, db_session: Session, monkeypatch, tmp_path, tribe):
    scan, _ = _stack(db_session, tmp_path, owner="bob")
    db_session.query(TribeMembership).filter_by(user_id="bob").update({"tribe_id": tribe})
    trash.delete_permanently(db_session, [scan])
    scan_id = with_trashed(db_session.query(FileRecord)).filter(FileRecord.kept_as_proof_at.isnot(None)).one().id
    _as(monkeypatch, "bob")
    listed = client.get("/api/trash").json()
    assert (listed["items"], listed["kept"]) == ([], [])
    for path in (f"/api/trash/{scan_id}/original", f"/api/files/{scan_id}/download?version=original"):
        assert client.get(path).status_code == 404
    body = {"file_ids": [scan_id], "with_original": True}
    assert client.post("/api/trash/delete", json=body).status_code == 404
    assert (tmp_path / "original/scan.pdf").exists()


def test_the_question_before_deleting_names_the_proof(client: TestClient, db_session: Session, monkeypatch, tmp_path):
    scan, letters = _stack(db_session, tmp_path)
    scan.deleted_at = None
    db_session.commit()
    _as(monkeypatch, "alice")
    ask = lambda *ids: client.post("/api/files/copies", json={"file_ids": list(ids)}).json()["proof_for"]  # noqa: E731
    assert ask(scan.id) == 2
    assert ask(scan.id, letters[0].id) == 1
    assert ask(letters[0].id) == 0


def _mail(db: Session, root: Path, monkeypatch, *owners: str) -> tuple[InboundMail, list[FileRecord]]:
    monkeypatch.setattr("app.services.inbound_mail._storage_dir", lambda: root / "mails")
    (root / "mails").mkdir()
    (root / "mails/1.eml").write_bytes(b"mail")
    mail = InboundMail(owner_id="alice", provider="x", message_key="k", raw_path=str(root / "mails/1.eml"))
    db.add(mail)
    files = [_file(db, root, f"attachment{n}.pdf", owner=owner) for n, owner in enumerate(owners)]
    db.flush()
    db.add_all([InboundMailFile(mail_id=mail.id, file_id=record.id) for record in files])
    db.commit()
    return mail, files


def test_a_mail_stays_until_its_last_document_goes(db_session: Session, tmp_path: Path, monkeypatch):
    mail, (first, second) = _mail(db_session, tmp_path, monkeypatch, "alice", "alice")
    trash.delete_permanently(db_session, [first])
    assert (tmp_path / "mails/1.eml").exists()
    assert mail_of_document(db_session, second.id, "alice").id == mail.id
    trash.delete_permanently(db_session, [second])
    assert not (tmp_path / "mails/1.eml").exists()


def test_a_mail_can_go_with_the_first_document(db_session: Session, tmp_path: Path, monkeypatch):
    _, (first, _) = _mail(db_session, tmp_path, monkeypatch, "alice", "alice")
    trash.delete_permanently(db_session, [first], with_original=True)
    assert not (tmp_path / "mails/1.eml").exists()


def test_a_deleted_attachment_is_not_readable_through_the_mail(db_session: Session, tmp_path: Path, monkeypatch):
    """Bob owns all that is left of the mail, but it still holds what Alice deleted."""
    _, (first, second) = _mail(db_session, tmp_path, monkeypatch, "alice", "bob")
    trash.delete_permanently(db_session, [first])
    assert mail_of_document(db_session, second.id, "bob") is None


def test_the_mail_of_a_kept_stack_stays(db_session: Session, tmp_path: Path, monkeypatch):
    _, (scan,) = _mail(db_session, tmp_path, monkeypatch, "alice")
    letter = _file(db_session, tmp_path, "letter.pdf", split_parent_id=scan.id)
    trash.delete_permanently(db_session, [scan])
    assert (tmp_path / "mails/1.eml").exists()
    trash.delete_permanently(db_session, [letter])
    assert not (tmp_path / "mails/1.eml").exists() and _rows(db_session) == set()


def test_deleting_the_account_removes_the_trash_and_kept_originals(db_session: Session, tmp_path: Path, monkeypatch):
    from app.services.account_deletion import CONFIRMATION, delete_account

    monkeypatch.setattr("app.services.account_deletion._delete_external_indexes", lambda owner, ids: None)
    scan, _ = _stack(db_session, tmp_path)
    trash.delete_permanently(db_session, [scan])
    _file(db_session, tmp_path, "trashed.pdf", deleted_at=OLD)
    other = _file(db_session, tmp_path, "bob.pdf", owner="bob", deleted_at=OLD)
    delete_account(db_session, "alice", confirmation=CONFIRMATION, workdir=tmp_path)
    assert _rows(db_session) == {other.id}
    assert {path.name for path in tmp_path.rglob("*.pdf")} == {"bob.pdf"}


def test_an_original_nobody_needs_goes_with_the_next_purge(db_session: Session, tmp_path: Path):
    """Letters can also disappear with the account of the person who held them."""
    scan, letters = _stack(db_session, tmp_path)
    trash.delete_permanently(db_session, [scan])
    for letter in letters:
        db_session.delete(letter)
    db_session.commit()
    assert trash.purge_expired(db_session) == 1
    assert _rows(db_session) == set() and not (tmp_path / "original/scan.pdf").exists()


@pytest.mark.parametrize(("choice", "kept"), [("Delete, keep the original", 1), ("Delete everything", 0)])
def test_the_trash_page_asks_and_lists(client, db_session: Session, monkeypatch, tmp_path, choice, kept):
    monkeypatch.setattr(settings, "auth_enabled", True)
    make_tribe(db_session, "sonntag", {"alice": "Alice Sonntag"}, admin="alice")
    _stack(db_session, tmp_path)
    with (
        launch_browser() as browser,
        signed_in(client, "alice", interface="classic"),
        live_app(client) as address,
    ):
        page = browser.new_page()
        problems: list[str] = []
        page.on("pageerror", lambda error: problems.append(str(error)))
        page.goto(address + "/trash")
        page.get_by_role("button", name="Delete now").click()
        page.get_by_role("button", name=choice).click()
        page.get_by_text("Deleted. The original stays" if kept else "was deleted for good").wait_for()
        assert page.get_by_role("link", name="Download original").count() == kept
        if kept:
            page.on("dialog", lambda dialog: dialog.accept())
            page.get_by_role("button", name="Remove original").click()
            page.get_by_text("The original was removed").wait_for()
        assert problems == []
    assert not (tmp_path / "original/scan.pdf").exists()
