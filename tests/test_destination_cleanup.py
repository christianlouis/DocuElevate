"""Tests for removing junk copies from storage destinations."""

import json
from unittest.mock import MagicMock, patch

import pytest

from app.models import FileRecord, UserIntegration
from app.utils import destination_cleanup as dc

pytestmark = pytest.mark.unit


def _file(db, name, processed, title=None, owner="owner-1", source=12):
    record = FileRecord(
        filehash=f"h-{processed}",
        original_filename=name,
        local_filename=f"/nonexistent/{name}",
        processed_file_path=f"/workdir/processed/{processed}",
        file_size=1,
        owner_id=owner,
        source_integration_id=source,
        ai_metadata=json.dumps({"title": title}) if title else None,
    )
    db.add(record)
    db.commit()
    return record.id


def test_expected_names_protect_real_documents(db_session):
    junk = _file(db_session, "u2d-desc-1.txt", "Up2Date-1.pdf", title="Up2Date 1 Package Description")
    _file(db_session, "u2d-desc-2.txt", "Shared.pdf", title="Rechnung")
    _file(db_session, "Rechnung.pdf", "Shared.pdf", title="Rechnung", source=3)
    _file(db_session, "Other.pdf", "Up2Date-9.pdf", owner="someone-else")

    ids = [r.id for r in db_session.query(FileRecord).filter(FileRecord.original_filename.like("u2d-desc-%"))]
    owner, exp = dc.expected_names(db_session, [i for i in ids if i is not None])

    assert owner == "owner-1"
    assert junk in ids
    assert exp.name_ok("Up2Date-1.pdf")
    assert not exp.name_ok("Shared.pdf")  # a real document of the same owner has this name
    assert not exp.name_ok("Up2Date-9.pdf")
    assert exp.title_ok("Up2Date 1 Package Description")
    assert not exp.title_ok("Rechnung")


def test_s3_handler_moves_into_quarantine_without_versioning():
    exp = dc.Expected(names={"Up2Date-1.pdf"})
    s3 = MagicMock()
    s3.get_paginator.return_value.paginate.return_value = [
        {"Contents": [{"Key": "in/Up2Date-1.pdf"}, {"Key": "in/Rechnung.pdf"}, {"Key": "in/sub/Up2Date-1.pdf"}]}
    ]
    s3.get_bucket_versioning.return_value = {}
    handler = dc.S3Handler({"bucket": "b", "folder_prefix": "in/"}, {})
    with patch.object(dc.S3Handler, "_client", return_value=s3):
        found = handler.find(exp)
        assert found == [{"key": "in/Up2Date-1.pdf", "name": "Up2Date-1.pdf"}]
        removed = handler.remove(found)
        assert removed[0]["moved_to"] == f"in/{dc.QUARANTINE}/Up2Date-1.pdf"
        s3.delete_object.assert_called_once_with(Bucket="b", Key="in/Up2Date-1.pdf")
        assert handler.restore(removed) == 1


def test_s3_handler_uses_delete_markers_when_versioned():
    s3 = MagicMock()
    s3.get_bucket_versioning.return_value = {"Status": "Enabled"}
    s3.delete_objects.return_value = {"Deleted": [{"Key": "in/a.pdf", "DeleteMarkerVersionId": "v1"}]}
    handler = dc.S3Handler({"bucket": "b", "folder_prefix": "in"}, {})
    with patch.object(dc.S3Handler, "_client", return_value=s3):
        removed = handler.remove([{"key": "in/a.pdf", "name": "a.pdf"}])
        assert removed == [{"key": "in/a.pdf", "name": "a.pdf", "delete_marker": "v1"}]
        handler.restore(removed)
    s3.delete_object.assert_called_once_with(Bucket="b", Key="in/a.pdf", VersionId="v1")


def test_webdav_find_parses_propfind():
    xml = (
        b'<?xml version="1.0"?><d:multistatus xmlns:d="DAV:">'
        b"<d:response><d:href>/dav/Posteingang/</d:href></d:response>"
        b"<d:response><d:href>/dav/Posteingang/Up2Date%20Note-1.pdf</d:href></d:response>"
        b"<d:response><d:href>/dav/Posteingang/Rechnung.pdf</d:href></d:response>"
        b"</d:multistatus>"
    )
    handler = dc.WebDavHandler({"url": "https://cloud.example.com/dav/", "folder": "Posteingang"}, {})
    with patch.object(dc.requests, "request", return_value=MagicMock(content=xml, status_code=207)):
        found = handler.find(dc.Expected(names={"Up2Date Note-1.pdf"}))
    assert found == [
        {"url": "https://cloud.example.com/dav/Posteingang/Up2Date%20Note-1.pdf", "name": "Up2Date Note-1.pdf"}
    ]


def test_paperless_refuses_permanent_delete():
    handler = dc.PaperlessHandler({"host": "https://paperless.example.com"}, {"api_token": "t"})
    with patch.object(dc.PaperlessHandler, "has_trash", return_value=False):
        with pytest.raises(RuntimeError):
            handler.remove([{"id": 1, "name": "x"}])


def test_run_dry_run_reports_each_destination(db_session):
    _file(db_session, "u2d-desc-1.txt", "Up2Date-1.pdf")
    for idx, itype in enumerate(("S3", "EMAIL"), start=1):
        db_session.add(
            UserIntegration(
                id=idx,
                owner_id="owner-1",
                direction="DESTINATION",
                integration_type=itype,
                name=itype,
                config=json.dumps({"bucket": "b"}),
                is_active=True,
            )
        )
    db_session.commit()
    fake = MagicMock(undo="undo")
    fake.find.return_value = [{"key": "Up2Date-1.pdf", "name": "Up2Date-1.pdf"}]
    with (
        patch.dict(dc.HANDLERS, {"S3": lambda cfg, creds: fake}),
        patch("app.utils.network.find_blocked_integration_host", return_value=None),
    ):
        report = dc.run(db_session, groups=["sophos-up2date"])
    assert report["mode"] == "dry-run"
    assert report["documents"] == 1
    by_type = {d["type"]: d for d in report["destinations"]}
    assert by_type["S3"]["found"] == 1
    assert "not reachable" in by_type["EMAIL"]["status"]
    fake.remove.assert_not_called()


def _resp(status=200, body=None, headers=None):
    resp = MagicMock(status_code=status, headers=headers or {})
    resp.json.return_value = body or {}
    return resp


def test_dropbox_handler_find_remove_restore():
    import dropbox

    exp = dc.Expected(names={"junk.pdf"})
    dbx = MagicMock()
    entry = dropbox.files.FileMetadata(name="junk.pdf", path_display="/In/junk.pdf", rev="0123456789")
    other = dropbox.files.FileMetadata(name="real.pdf", path_display="/In/real.pdf", rev="0123456789")
    dbx.files_list_folder.return_value = MagicMock(entries=[entry], has_more=True, cursor="c")
    dbx.files_list_folder_continue.return_value = MagicMock(entries=[other], has_more=False)
    launch = MagicMock()
    launch.is_async_job_id.return_value = False
    launch.is_complete.return_value = True
    launch.get_complete.return_value.entries = [MagicMock(is_success=MagicMock(return_value=True))]
    dbx.files_delete_batch_v2.return_value = launch
    handler = dc.DropboxHandler({"folder": "In"}, {})
    with patch.object(dc.DropboxHandler, "_client", return_value=dbx):
        found = handler.find(exp)
        assert found == [{"path": "/In/junk.pdf", "rev": "0123456789", "name": "junk.pdf"}]
        assert handler.remove(found) == found
        assert handler.restore(found) == 1
    dbx.files_restore.assert_called_once_with("/In/junk.pdf", "0123456789")
    assert handler._folder() == "/In"


def test_google_drive_handler_trash_and_untrash():
    service = MagicMock()
    service.files.return_value.list.return_value.execute.return_value = {
        "files": [{"id": "1", "name": "junk.pdf"}, {"id": "2", "name": "real.pdf"}]
    }
    handler = dc.GoogleDriveHandler({"folder_id": "f"}, {})
    with patch.object(dc.GoogleDriveHandler, "_service", return_value=service):
        found = handler.find(dc.Expected(names={"junk.pdf"}))
        assert found == [{"id": "1", "name": "junk.pdf"}]
        assert handler.remove(found) == found
        assert handler.restore(found) == 1
    calls = service.files.return_value.update.call_args_list
    assert calls[0].kwargs["body"] == {"trashed": True}
    assert calls[1].kwargs["body"] == {"trashed": False}


def test_onedrive_handler():
    handler = dc.OneDriveHandler({"folder_path": "In/Box"}, {})
    pages = [
        _resp(body={"value": [{"id": "a", "name": "junk.pdf", "file": {}}], "@odata.nextLink": "next"}),
        _resp(body={"value": [{"id": "b", "name": "junk.pdf"}, {"id": "c", "name": "x.pdf", "file": {}}]}),
    ]
    with (
        patch.object(dc.OneDriveHandler, "_headers", return_value={}),
        patch.object(dc.requests, "get", side_effect=pages) as get,
        patch.object(dc.requests, "delete", side_effect=[_resp(204), _resp(500)]),
        patch.object(dc.requests, "post", return_value=_resp(200)),
    ):
        found = handler.find(dc.Expected(names={"junk.pdf"}))
        assert found == [{"id": "a", "name": "junk.pdf"}]
        assert "root:/In/Box:/children" in get.call_args_list[0].args[0]
        assert handler.remove(found + [{"id": "z", "name": "junk.pdf"}]) == found
        assert handler.restore(found) == 1


def test_webdav_remove_and_restore():
    handler = dc.WebDavHandler({"url": "https://c.example.com/dav", "folder": "In"}, {"username": "u", "password": "p"})
    item = {"url": "https://c.example.com/dav/In/junk.pdf", "name": "junk.pdf"}
    with patch.object(dc.requests, "request", return_value=_resp(201)) as request:
        removed = handler.remove([item])
        assert removed[0]["moved_to"] == f"https://c.example.com/dav/In/{dc.QUARANTINE}/junk.pdf"
        assert handler.restore(removed) == 1
    assert request.call_args_list[0].args[0] == "MKCOL"


def test_sftp_handler():
    sftp = MagicMock()
    sftp.listdir.return_value = ["junk.pdf", "real.pdf"]
    sftp.mkdir.side_effect = OSError("exists")
    ssh = MagicMock()
    handler = dc.SftpHandler({"folder": "/home/In/"}, {})
    with patch.object(dc.SftpHandler, "_connect", return_value=(ssh, sftp)):
        found = handler.find(dc.Expected(names={"junk.pdf"}))
        assert found == [{"path": "/home/In/junk.pdf", "name": "junk.pdf"}]
        removed = handler.remove(found)
        assert removed[0]["moved_to"] == f"/home/In/{dc.QUARANTINE}/junk.pdf"
        assert handler.restore(removed) == 1
    sftp.posix_rename.assert_any_call("/home/In/junk.pdf", f"/home/In/{dc.QUARANTINE}/junk.pdf")


def test_paperless_handler():
    handler = dc.PaperlessHandler({"host": "https://p.example.com/"}, {"api_token": "t"})
    page = _resp(body={"results": [{"id": 1, "title": "junk"}, {"id": 2, "title": "real"}], "next": None})
    with (
        patch.object(dc.requests, "get", side_effect=[page, _resp(200)]),
        patch.object(dc.requests, "delete", return_value=_resp(204)),
        patch.object(dc.requests, "post", return_value=_resp(200)) as post,
    ):
        found = handler.find(dc.Expected(names={"junk.pdf"}))
        assert found == [{"id": 1, "name": "junk"}]
        assert handler.remove(found) == found
        assert handler.restore(found) == 1
    assert post.call_args.kwargs["json"] == {"action": "restore", "documents": [1]}


def test_notion_handler():
    handler = dc.NotionHandler({"data_source_id": "ds"}, {"api_token": "t"})
    title = {"type": "title", "title": [{"plain_text": "Up2Date Package Description"}]}
    page = _resp(body={"results": [{"id": "p1", "properties": {"Name": title}}], "has_more": False})
    with (
        patch("app.tasks.upload_to_notion._resolve_data_source", return_value="ds"),
        patch.object(dc.requests, "request", side_effect=[_resp(429, headers={"Retry-After": "0"}), page]),
        patch.object(dc.time, "sleep"),
    ):
        found = handler.find(dc.Expected(titles={"Up2Date Package Description"}))
    assert found == [{"id": "p1", "name": "Up2Date Package Description"}]
    with patch.object(dc.requests, "request", return_value=_resp(200)), patch.object(dc.time, "sleep"):
        assert handler.remove(found) == found
        assert handler.restore(found) == 1


def test_run_apply_writes_manifest_and_restore(db_session, tmp_path):
    _file(db_session, "u2d-desc-1.txt", "Up2Date-1.pdf")
    db_session.add(
        UserIntegration(
            id=1,
            owner_id="owner-1",
            direction="DESTINATION",
            integration_type="S3",
            name="S3",
            config=json.dumps({"bucket": "b"}),
            is_active=True,
        )
    )
    db_session.commit()
    fake = MagicMock(undo="undo")
    fake.find.return_value = [{"key": "Up2Date-1.pdf", "name": "Up2Date-1.pdf"}]
    fake.remove.return_value = fake.find.return_value
    fake.restore.return_value = 1
    with (
        patch.dict(dc.HANDLERS, {"S3": lambda cfg, creds: fake}),
        patch("app.utils.network.find_blocked_integration_host", return_value=None),
    ):
        report = dc.run(db_session, groups=["sophos-up2date"], apply_changes=True, manifest_dir=str(tmp_path))
        assert report["destinations"][0]["removed"] == 1
        manifest = json.loads(open(report["manifest"]).read())
        assert manifest["destinations"][0]["items"][0]["name"] == "Up2Date-1.pdf"
        assert dc.restore(db_session, report["manifest"]) == {"mode": "restore", "restored": {"1": 1}}


def test_run_records_handler_errors(db_session):
    _file(db_session, "u2d-desc-1.txt", "Up2Date-1.pdf")
    db_session.add(
        UserIntegration(
            id=1, owner_id="owner-1", direction="DESTINATION", integration_type="S3", name="S3", is_active=True
        )
    )
    db_session.commit()
    broken = MagicMock(undo="undo")
    broken.find.side_effect = RuntimeError("boom")
    with (
        patch.dict(dc.HANDLERS, {"S3": lambda cfg, creds: broken}),
        patch("app.utils.network.find_blocked_integration_host", return_value="10.0.0.1"),
    ):
        assert "private" in dc.run(db_session, groups=["sophos-up2date"])["destinations"][0]["status"]
    with (
        patch.dict(dc.HANDLERS, {"S3": lambda cfg, creds: broken}),
        patch("app.utils.network.find_blocked_integration_host", return_value=None),
    ):
        assert "boom" in dc.run(db_session, groups=["sophos-up2date"])["destinations"][0]["error"]


def test_main_dry_run_prints_report(db_session, capsys):
    with patch("app.utils.config_loader.reload_settings_from_db"):
        assert dc.main(["--group", "sophos-up2date"]) == 0
    assert json.loads(capsys.readouterr().out)["mode"] == "dry-run"


def test_title_of_handles_bad_metadata():
    assert dc._title_of("not json") is None
    assert dc._title_of(json.dumps(["x"])) is None
    assert dc._title_of(json.dumps({"filename": "A"})) == "A"
