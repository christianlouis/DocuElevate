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
