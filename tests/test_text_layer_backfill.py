"""Adding the text layer to older scans and replacing the delivered copies."""

import hashlib
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from botocore.exceptions import ClientError
from click.testing import CliRunner
from fpdf import FPDF
from pypdf import PdfReader
from pypdf.errors import PdfReadError
from sqlalchemy.orm import Session, sessionmaker

from app import database
from app.cli import cli
from app.config import settings
from app.models import (
    FileProcessingStep,
    FileRecord,
    IntegrationDirection,
    IntegrationType,
    TribeMembership,
    UserIntegration,
)
from app.tasks import text_layer_backfill as tasks
from app.tasks import upload_to_user_integration as delivery
from app.utils import delivered_copies as copies
from app.utils import text_layer_backfill as backfill

_has_text_layer = backfill.has_text_layer
TEXT = "Mietvertrag ueber die Wohnung im Erdgeschoss"


def _pdf(path: Path, text: str = "") -> Path:
    pdf = FPDF()
    pdf.add_page()
    if text:
        pdf.set_font("Helvetica", size=12)
        pdf.cell(text=text)
    path.parent.mkdir(parents=True, exist_ok=True)
    pdf.output(str(path))
    return path


def _read(path: str | Path) -> bool | None:
    """Stand in for pdftotext, which the test runner does not have."""
    try:
        text = "".join(page.extract_text() for page in PdfReader(path).pages)
    except PdfReadError:
        return None
    return len("".join(text.split())) >= backfill.MIN_TEXT


def _embed(source: str, target: str, **_kwargs: object) -> bool:
    _pdf(Path(target), TEXT)
    return True


@pytest.fixture(autouse=True)
def _workdir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, db_session: Session) -> None:
    monkeypatch.setattr(database, "SessionLocal", sessionmaker(bind=db_session.get_bind()))
    monkeypatch.setattr(settings, "workdir", str(tmp_path))
    monkeypatch.setattr(settings, "multi_user_enabled", True)
    monkeypatch.setattr(settings, "text_layer_backfill_enabled", True)
    monkeypatch.setattr(backfill, "embed_text_layer", MagicMock(side_effect=_embed))
    monkeypatch.setattr(backfill, "has_text_layer", _read)
    db_session.add(TribeMembership(user_id="alice", tenant_id="t", tribe_id="alices", role="admin"))
    db_session.commit()


def _record(db: Session, tmp_path: Path, file_id: int = 1, *, text: str = "", owner: str = "alice", **values) -> Path:
    path = _pdf(tmp_path / "processed" / f"scan-{file_id}.pdf", text)
    fields = {
        "ocr_text": TEXT,
        "tenant_id": "t",
        "tribe_id": "alices",
        "processed_file_path": str(path),
        "original_file_path": str(tmp_path / "original.pdf"),
    }
    db.add(
        FileRecord(
            id=file_id,
            owner_id=owner,
            filehash=f"hash-{file_id}",
            local_filename=str(path),
            file_size=1,
            mime_type="application/pdf",
            **{**fields, **values},
        )
    )
    db.commit()
    return path


def _destination(db: Session, number: int, itype: str, *, owner: str = "alice", **values: object) -> None:
    db.add(
        UserIntegration(
            id=number,
            owner_id=owner,
            name=f"d{number}",
            integration_type=itype,
            direction=IntegrationDirection.DESTINATION,
            config=json.dumps({"folder": "/Post"}),
            **{"is_active": True, **values},
        )
    )
    db.commit()


def _step(db: Session, name: str, file_id: int = 1, status: str = "success") -> None:
    db.add(FileProcessingStep(file_id=file_id, step_name=name, status=status))
    db.commit()


def test_text_is_found_with_pdftotext(tmp_path: Path) -> None:
    result = MagicMock(returncode=0, stdout=TEXT.encode())
    with patch.object(backfill.subprocess, "run", return_value=result) as run:
        assert _has_text_layer(tmp_path / "a.pdf") is True
        result.stdout = b" \f\n 12 "
        assert _has_text_layer(tmp_path / "a.pdf") is False
        result.returncode = 1
        assert _has_text_layer(tmp_path / "a.pdf") is None
        run.side_effect = FileNotFoundError
        assert _has_text_layer(tmp_path / "a.pdf") is None


def test_candidates_are_own_documents_with_text_only_in_the_database(db_session: Session, tmp_path: Path) -> None:
    _record(db_session, tmp_path, 1)
    _record(db_session, tmp_path, 2, text=TEXT)
    _record(db_session, tmp_path, 3, ocr_text="short")
    _record(db_session, tmp_path, 4, owner="bob")
    _record(db_session, tmp_path, 5, is_duplicate=True)
    _record(db_session, tmp_path, 6, legal_hold=True)
    _record(db_session, tmp_path, 7)
    _record(db_session, tmp_path, 8)
    backfill.store_outcome(8, "no_text")
    assert list(backfill.candidates("alice")) == [7, 1]


def test_layer_is_added_once_and_the_old_pdf_is_kept(db_session: Session, tmp_path: Path) -> None:
    path = _record(db_session, tmp_path)
    before = path.read_bytes()
    path.chmod(0o640)
    assert backfill.add_layer(1, "alice") == "added"
    assert backfill.has_text_layer(path) is True
    assert path.stat().st_mode & 0o777 == 0o640
    assert backfill.kept_pdf(1).read_bytes() == before
    assert backfill.add_layer(1, "alice") == "present"
    assert backfill.kept_pdf(1).read_bytes() == before
    assert backfill.take_back_layer(1, "alice") == "taken_back"
    assert path.read_bytes() == before
    assert not [item for item in path.parent.iterdir() if item != path]


def test_another_account_cannot_change_the_document(db_session: Session, tmp_path: Path) -> None:
    path = _record(db_session, tmp_path)
    before = path.read_bytes()
    assert backfill.add_layer(1, "bob") == "skipped"
    assert backfill.take_back_layer(1, "bob") == "skipped"
    assert path.read_bytes() == before


def test_the_original_is_never_changed(db_session: Session, tmp_path: Path) -> None:
    path = _record(db_session, tmp_path)
    db_session.query(FileRecord).update({"original_file_path": str(path)})
    db_session.commit()
    assert backfill.add_layer(1, "alice") == "skipped"


def test_failed_recognition_and_empty_result_leave_the_pdf_alone(
    db_session: Session, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = _record(db_session, tmp_path)
    before = path.read_bytes()
    monkeypatch.setattr(backfill, "embed_text_layer", lambda *_a, **_k: False)
    assert backfill.add_layer(1, "alice") == "failed"
    monkeypatch.setattr(backfill, "embed_text_layer", lambda _s, target, **_k: bool(_pdf(Path(target))))
    assert backfill.add_layer(1, "alice") == "no_text"
    assert path.read_bytes() == before
    assert not backfill.kept_pdf(1).exists()


def test_a_pdf_processed_again_meanwhile_wins(
    db_session: Session, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = _record(db_session, tmp_path)

    def _slow(source: str, target: str, **_kwargs: object) -> bool:
        path.write_bytes(b"processed again")
        monkeypatch.setattr(backfill, "count_pages", lambda _path: 1)
        return _embed(source, target)

    monkeypatch.setattr(backfill, "embed_text_layer", _slow)
    assert backfill.add_layer(1, "alice") == "failed"
    assert path.read_bytes() == b"processed again"


def test_deliveries_include_older_ones_recorded_by_type(db_session: Session, tmp_path: Path) -> None:
    _record(db_session, tmp_path)
    _destination(db_session, 1, IntegrationType.DROPBOX)
    _destination(db_session, 2, IntegrationType.S3)
    _destination(db_session, 3, IntegrationType.SFTP)
    _destination(db_session, 4, IntegrationType.DROPBOX, owner="bob")
    _destination(db_session, 5, IntegrationType.NOTION, is_active=False)
    _step(db_session, "upload_to_dropbox")
    _step(db_session, "upload_to_user_integration_2")
    _step(db_session, "upload_to_user_integration_3", status="failure")
    _step(db_session, "upload_to_user_integration_5")
    assert backfill.delivered_to(db_session, 1) == [1, 2]


def test_replacement_is_stored_and_not_repeated(db_session: Session, tmp_path: Path) -> None:
    path = _record(db_session, tmp_path)
    _destination(db_session, 1, IntegrationType.DROPBOX)
    _step(db_session, "upload_to_user_integration_1")
    backfill.store_outcome(1, backfill.add_layer(1, "alice"))
    assert backfill.open_destinations(1) == [1]
    with patch.object(backfill, "replace_copy", return_value="replaced") as replace:
        assert backfill.replace_at_destination(1, 1) == "replaced"
        assert backfill.replace_at_destination(1, 1) == "replaced"
    replace.assert_called_once()
    assert replace.call_args.kwargs["new"] == path
    assert replace.call_args.kwargs["old"] == backfill.kept_pdf(1)
    assert backfill.open_destinations(1) == []
    assert backfill.report() == {
        "documents": {"added": 1},
        "without_layer": [],
        "destinations": {"1": {"replaced": 1}},
        "not_replaced": {},
    }


def test_rules_strangers_and_pauses_block_the_replacement(db_session: Session, tmp_path: Path) -> None:
    _record(db_session, tmp_path)
    _destination(db_session, 1, IntegrationType.DROPBOX)
    _destination(db_session, 2, IntegrationType.DROPBOX, owner="bob")
    _destination(db_session, 3, IntegrationType.DROPBOX, is_active=False)
    backfill.add_layer(1, "alice")
    with patch.object(backfill, "replace_copy") as replace:
        with patch.object(backfill, "blocking_rule", return_value="type"):
            assert backfill.replace_at_destination(1, 1) == "blocked"
        with patch.object(backfill, "find_blocked_integration_host", return_value="10.0.0.1"):
            assert backfill.replace_at_destination(1, 1) == "blocked"
        assert backfill.replace_at_destination(1, 2) == "blocked"
        assert backfill.replace_at_destination(1, 3) == "paused"
    replace.assert_not_called()


# --- the destinations -------------------------------------------------------------------------------------------


@pytest.fixture
def versions(tmp_path: Path) -> tuple[Path, Path]:
    old, new = tmp_path / "before.pdf", tmp_path / "Mietvertrag.pdf"
    old.write_bytes(b"old scan")
    new.write_bytes(b"new scan with text")
    return old, new


@pytest.mark.parametrize("itype", list(copies._BY_PATH))
@pytest.mark.parametrize("state", ["old", "new", "gone", "edited"])
def test_only_the_untouched_copy_is_replaced(
    itype: str, state: str, versions: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    old, new = versions
    local = copies._BY_PATH[itype][1]
    remote = {"value": {"old": local(old), "new": local(new), "gone": None, "edited": "other"}[state]}
    upload = MagicMock(side_effect=lambda *_a: remote.update(value=local(new)))
    monkeypatch.setitem(copies._BY_PATH, itype, (lambda _cfg, _creds, name: remote["value"], local))
    monkeypatch.setitem(delivery._UPLOAD_HANDLERS, itype, upload)
    result = copies.replace_copy(itype, {}, {}, old=old, new=new)
    assert result == {"old": "replaced", "new": "replaced", "gone": "missing", "edited": "changed"}[state]
    assert upload.called is (state == "old")


def test_an_upload_that_does_not_arrive_is_an_error(
    versions: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    old, new = versions
    size = old.stat().st_size
    monkeypatch.setitem(copies._BY_PATH, "S3", (lambda *_a: size, lambda path: path.stat().st_size))
    monkeypatch.setitem(delivery._UPLOAD_HANDLERS, "S3", MagicMock())
    with pytest.raises(RuntimeError):
        copies.replace_copy("S3", {}, {}, old=old, new=new)


def _drive(monkeypatch: pytest.MonkeyPatch, found: list[dict], new: Path) -> MagicMock:
    files = MagicMock()
    files.get.return_value.execute.side_effect = lambda: found[0]
    files.list.return_value.execute.return_value = {"files": found}
    files.update.return_value.execute.return_value = {"md5Checksum": copies._md5(new)}
    service = SimpleNamespace(files=lambda: files)
    monkeypatch.setattr(copies.cleanup.GoogleDriveHandler, "_service", lambda _self: service)
    return files


@pytest.mark.parametrize("link", ["https://drive.google.com/file/d/abc_1/view?usp=drivesdk", None])
def test_google_drive_keeps_the_file_and_changes_its_content(
    link: str | None, versions: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    old, new = versions
    files = _drive(monkeypatch, [{"id": "abc_1", "md5Checksum": copies._md5(old)}], new)
    assert copies.replace_copy("GOOGLE_DRIVE", {"folder_id": "f"}, {}, old=old, new=new, link=link) == "replaced"
    assert files.update.call_args.kwargs["fileId"] == "abc_1"
    assert "body" not in files.update.call_args.kwargs
    files.create.assert_not_called()
    assert files.list.called is (link is None)


@pytest.mark.parametrize(
    ("found", "expected"),
    [([], "missing"), ([{"id": "a", "md5Checksum": "edited"}], "changed"), ([{"id": "a", "trashed": True}], "missing")],
)
def test_google_drive_leaves_other_files_alone(
    found: list[dict], expected: str, versions: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    old, new = versions
    files = _drive(monkeypatch, found, new)
    assert copies.replace_copy("GOOGLE_DRIVE", {}, {}, old=old, new=new) == expected
    files.update.assert_not_called()
    files.create.assert_not_called()


@pytest.mark.parametrize(
    ("name", "size", "limit", "expected"),
    [
        ("Mietvertrag.pdf", 8, 100, "replaced"),
        ("Mietvertrag.pdf", 5, 100, "changed"),
        ("Mietvertrag.pdf", 8, 10, "too_large"),
        ("Mietvertrag.pdf", 5, 6, "too_large"),
        ("Mietvertrag (1 of 2).pdf", 8, 100, "too_large"),
        ("Anderes.pdf", 8, 100, "missing"),
    ],
)
def test_notion_changes_the_file_on_the_existing_page(
    name: str, size: int, limit: int, expected: str, versions: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    old, new = versions
    block = {"id": "b1", "type": "file", "file": {"name": name, "file": {"url": "https://files.example/x"}}}
    calls: list[tuple] = []

    def _request(_self: object, method: str, path: str, **kwargs: object) -> MagicMock:
        calls.append((method, path, kwargs))
        return MagicMock(status_code=200, json=lambda: {"results": [block]})

    monkeypatch.setattr(copies.cleanup.NotionHandler, "_request", _request)
    monkeypatch.setattr(copies, "_notion_size", lambda _block: size)
    page = "https://www.notion.so/Mietvertrag-" + "a" * 32
    with (
        patch("app.tasks.upload_to_notion._upload_pdf", return_value="u1"),
        patch("app.tasks.upload_to_notion._workspace_upload_limit", return_value=limit),
    ):
        result = copies.replace_copy("NOTION", {}, {"api_token": "t"}, old=old, new=new, link=page)
    assert result == expected
    changes = [call for call in calls if call[0] != "GET"]
    if expected == "replaced":
        assert changes == [("PATCH", "/v1/blocks/b1", {"json": {"file": {"file_upload": {"id": "u1"}}}})]
    else:
        assert changes == []


def test_paperless_is_only_asked_and_mail_is_never_sent_again(versions: tuple[Path, Path]) -> None:
    old, new = versions
    with (
        patch("app.tasks.upload_to_paperless.find_existing_document", return_value=7),
        patch.object(copies, "requests") as web,
    ):
        web.get.return_value.json.return_value = {"archived_file_name": "x.pdf"}
        assert copies.replace_copy("PAPERLESS", {"host": "https://p"}, {}, old=old, new=new) == "own_text"
        web.post.assert_not_called()
    with patch("smtplib.SMTP") as smtp:
        assert copies.replace_copy("EMAIL", {}, {}, old=old, new=new) == "not_possible"
    smtp.assert_not_called()


# --- the run ----------------------------------------------------------------------------------------------------


def test_command_needs_the_switch_and_lists_by_default(
    db_session: Session, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = _record(db_session, tmp_path)
    before = path.read_bytes()
    monkeypatch.setattr(settings, "text_layer_backfill_enabled", False)
    result = CliRunner().invoke(cli, ["text-layer", "--owner", "alice"])
    assert json.loads(result.output) == {"dry_run": True, "count": 1, "file_ids": [1], "queued": 0}
    with patch.object(tasks.add_text_layer, "apply_async") as queue:
        assert CliRunner().invoke(cli, ["text-layer", "--owner", "alice", "--apply"]).exit_code != 0
    queue.assert_not_called()
    assert path.read_bytes() == before


def test_run_hands_on_from_document_to_document_and_can_be_stopped(db_session: Session, tmp_path: Path) -> None:
    _record(db_session, tmp_path, 1)
    _record(db_session, tmp_path, 2)
    _destination(db_session, 1, IntegrationType.DROPBOX)
    _step(db_session, "upload_to_user_integration_1", 2)
    with (
        patch.object(tasks.add_text_layer, "apply_async") as queue,
        patch.object(tasks.replace_delivered_copy, "apply_async") as replace,
    ):
        result = CliRunner().invoke(cli, ["text-layer", "--owner", "alice", "--apply"])
        assert json.loads(result.output)["queued"] == 2
        queue.assert_called_once_with(args=[2, "alice", [1], False])
        assert tasks.add_text_layer.run(2, "alice", [1]) == "added"
        replace.assert_called_once_with(args=[2, 1])
        assert queue.call_args.kwargs == {"args": [1, "alice", [], False]}
        CliRunner().invoke(cli, ["text-layer", "--owner", "alice", "--stop"])
        queue.reset_mock()
        assert tasks.add_text_layer.run(1, "alice", [5]) == "stopped"
        queue.assert_not_called()


def test_a_broken_document_does_not_end_the_run(db_session: Session, tmp_path: Path) -> None:
    with (
        patch.object(backfill, "add_layer", side_effect=OSError("disk")),
        patch.object(tasks.add_text_layer, "apply_async") as queue,
    ):
        assert tasks.add_text_layer.run(1, "alice", [2]) == "failed"
    queue.assert_called_once()
    assert backfill.report()["without_layer"] == [1]


# --- what the destinations are asked ----------------------------------------------------------------------------


def test_dropbox_is_asked_for_the_hash_at_the_delivery_path(
    versions: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    dropbox = pytest.importorskip("dropbox")
    client = MagicMock()
    monkeypatch.setattr(copies.cleanup.DropboxHandler, "_client", lambda _self: client)
    client.files_get_metadata.return_value = dropbox.files.FileMetadata(content_hash="a" * 64)
    assert copies._seen_dropbox({"folder": "Post/"}, {}, "a.pdf") == "a" * 64
    client.files_get_metadata.assert_called_once_with("/Post/a.pdf")
    gone = dropbox.files.GetMetadataError.path(dropbox.files.LookupError.not_found)
    client.files_get_metadata.side_effect = dropbox.exceptions.ApiError("r", gone, "", "")
    assert copies._seen_dropbox({}, {}, "a.pdf") is None
    denied = dropbox.files.GetMetadataError.path(dropbox.files.LookupError.restricted_content)
    client.files_get_metadata.side_effect = dropbox.exceptions.ApiError("r", denied, "", "")
    with pytest.raises(dropbox.exceptions.ApiError):
        copies._seen_dropbox({}, {}, "a.pdf")
    # Dropbox hashes the hashes of 4 MiB blocks.
    single = hashlib.sha256(hashlib.sha256(b"old scan").digest()).hexdigest()
    assert copies._dropbox_hash(versions[0]) == single


def test_s3_is_asked_for_the_size_of_the_delivered_key(monkeypatch: pytest.MonkeyPatch) -> None:
    client = MagicMock()
    client.head_object.return_value = {"ContentLength": 8}
    monkeypatch.setattr(copies.cleanup.S3Handler, "_client", lambda _self: client)
    cfg = {"bucket": "b", "folder_prefix": "Post/2026"}
    assert copies._seen_s3(cfg, {}, "a.pdf") == 8
    client.head_object.assert_called_once_with(Bucket="b", Key="Post/2026/a.pdf")
    client.head_object.side_effect = ClientError({"Error": {"Code": "404"}}, "HeadObject")
    assert copies._seen_s3(cfg, {}, "a.pdf") is None
    client.head_object.side_effect = ClientError({"Error": {"Code": "403"}}, "HeadObject")
    with pytest.raises(ClientError):
        copies._seen_s3(cfg, {}, "a.pdf")


def test_onedrive_and_webdav_are_asked_at_the_delivery_path(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(copies.cleanup.OneDriveHandler, "_headers", lambda _self: {})
    with patch.object(copies, "requests") as web:
        web.get.return_value = MagicMock(status_code=200, json=lambda: {"size": 8})
        assert copies._seen_onedrive({"folder_path": "Post/Ä b/"}, {}, "a b.pdf") == 8
        assert "/root:/Post/%C3%84%20b/a%20b.pdf?" in web.get.call_args.args[0]
        web.get.return_value = MagicMock(status_code=404)
        assert copies._seen_onedrive({}, {}, "a.pdf") is None

        body = b'<d:multistatus xmlns:d="DAV:"><d:getcontentlength>8</d:getcontentlength></d:multistatus>'
        web.request.return_value = MagicMock(status_code=207, content=body)
        cfg = {"url": "https://cloud.example/dav", "folder": "/Post"}
        assert copies._seen_webdav(cfg, {}, "a.pdf") == 8
        assert web.request.call_args.args == ("PROPFIND", "https://cloud.example/dav/Post/a.pdf")
        web.request.return_value = MagicMock(status_code=404)
        assert copies._seen_webdav(cfg, {}, "a.pdf") is None


def test_sftp_is_asked_and_the_connection_closed() -> None:
    ssh = MagicMock()
    ssh.open_sftp.return_value.stat.return_value.st_size = 8
    with patch("app.utils.sftp_client.connect_sftp", return_value=ssh):
        assert copies._seen_sftp({"folder": "/Post/"}, {}, "a.pdf") == 8
        ssh.open_sftp.return_value.stat.assert_called_once_with("/Post/a.pdf")
        ssh.open_sftp.return_value.stat.side_effect = FileNotFoundError
        assert copies._seen_sftp({}, {}, "a.pdf") is None
    assert ssh.close.call_count == 2


def test_notion_page_is_found_by_title_when_there_is_no_link(
    versions: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    old, new = versions
    queries: list[dict] = []

    def _request(_self: object, method: str, path: str, **kwargs: object) -> MagicMock:
        if method == "POST":
            queries.append(kwargs["json"]["filter"])
            return MagicMock(status_code=200, json=lambda: {"results": [{"id": "p1"}, {"id": "p2", "in_trash": True}]})
        if path.startswith("/v1/blocks/"):
            assert "p1" in path
            return MagicMock(status_code=404)
        return MagicMock(status_code=200, json=lambda: {"properties": {"Name": {"type": "title"}}})

    monkeypatch.setattr(copies.cleanup.NotionHandler, "_request", _request)
    with patch("app.tasks.upload_to_notion._resolve_data_source", return_value="s"):
        result = copies.replace_copy("NOTION", {}, {}, old=old, new=new, ai_metadata='{"title": "Mietvertrag"}')
    assert result == "missing"
    assert [item["title"]["equals"] for item in queries] == ["Mietvertrag", "Mietvertrag.pdf"]
    assert queries[0]["property"] == "Name"


def test_notion_file_size_comes_from_the_download_header() -> None:
    with patch.object(copies, "requests") as web:
        web.get.return_value.__enter__.return_value.headers = {"Content-Length": "8"}
        assert copies._notion_size({"file": {"file": {"url": "https://files.example/x"}}}) == 8
    assert copies._notion_size({"file": {}}) is None


def test_delivered_copy_task_obeys_the_switch(monkeypatch: pytest.MonkeyPatch) -> None:
    with patch.object(backfill, "replace_at_destination", return_value="replaced") as replace:
        assert tasks.replace_delivered_copy.run(1, 2) == "replaced"
        monkeypatch.setattr(settings, "text_layer_backfill_enabled", False)
        assert tasks.replace_delivered_copy.run(1, 2) == "disabled"
    replace.assert_called_once_with(1, 2)
