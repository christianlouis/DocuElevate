"""Tests for app/utils/destination_links.py and the migration that stores links."""

import importlib.util
from pathlib import Path
from unittest.mock import patch

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations

from app.models import FileDestinationLink, FileRecord, IntegrationType
from app.utils.destination_links import build_destination_link, record_destination_link, safe_link


@pytest.mark.unit
class TestSafeLink:
    @pytest.mark.parametrize(
        "url",
        [
            "javascript:alert(1)",
            "file:///etc/passwd",
            "ftp://host/x",
            "//host/x",
            "",
            None,
            42,
            "https://" + "a" * 3000,
        ],
    )
    def test_rejects_unsafe(self, url):
        assert safe_link(url) is None

    def test_accepts_https(self):
        assert safe_link(" https://example.com/a ") == "https://example.com/a"


@pytest.mark.unit
class TestBuildDestinationLink:
    def test_only_completed_results(self):
        assert (
            build_destination_link(IntegrationType.GOOGLE_DRIVE, {}, {"status": "Skipped", "web_link": "https://x"})
            is None
        )
        assert build_destination_link(IntegrationType.GOOGLE_DRIVE, {}, None) is None

    def test_google_drive(self):
        result = {"status": "Completed", "web_link": "https://drive.google.com/file/d/abc/view"}
        assert build_destination_link(IntegrationType.GOOGLE_DRIVE, {}, result) == result["web_link"]

    def test_onedrive_and_sharepoint(self):
        result = {"status": "Completed", "web_url": "https://onedrive.live.com/?id=1"}
        assert build_destination_link(IntegrationType.ONEDRIVE, {}, result) == result["web_url"]
        assert build_destination_link(IntegrationType.SHAREPOINT, {}, result) == result["web_url"]
        assert build_destination_link(IntegrationType.ONEDRIVE, {}, {"status": "Completed", "web_url": None}) is None

    def test_dropbox(self):
        result = {"status": "Completed", "dropbox_path": "/Dokumente/Rechnung 1.pdf"}
        assert (
            build_destination_link(IntegrationType.DROPBOX, {}, result)
            == "https://www.dropbox.com/home/Dokumente?preview=Rechnung%201.pdf"
        )

    def test_s3_aws_only(self):
        result = {"status": "Completed", "s3_bucket": "b", "s3_key": "docs/a.pdf"}
        link = build_destination_link(IntegrationType.S3, {"region": "eu-central-1"}, result)
        assert link == "https://s3.console.aws.amazon.com/s3/object/b?region=eu-central-1&prefix=docs/a.pdf"
        assert build_destination_link(IntegrationType.S3, {"endpoint_url": "https://minio.local"}, result) is None

    def test_paperless(self):
        result = {"status": "Completed", "paperless_host": "https://paperless.example/", "paperless_document_id": 7}
        assert (
            build_destination_link(IntegrationType.PAPERLESS, {}, result)
            == "https://paperless.example/documents/7/details"
        )

    def test_webdav_strips_credentials(self):
        result = {"status": "Completed", "webdav_url": "https://user:secret@dav.example/docs/a.pdf"}
        assert build_destination_link(IntegrationType.WEBDAV, {}, result) == "https://dav.example/docs/a.pdf"

    def test_nextcloud_opens_folder(self):
        result = {
            "status": "Completed",
            "webdav_url": "https://cloud.example/remote.php/dav/files/chris/Docs/2026/a.pdf",
        }
        assert (
            build_destination_link(IntegrationType.NEXTCLOUD, {}, result)
            == "https://cloud.example/apps/files/?dir=/Docs/2026"
        )

    def test_notion_and_unsupported(self):
        assert (
            build_destination_link(
                IntegrationType.NOTION, {}, {"status": "Completed", "notion_url": "https://notion.so/p"}
            )
            == "https://notion.so/p"
        )
        assert build_destination_link(IntegrationType.FTP, {}, {"status": "Completed", "ftp_host": "h"}) is None


@pytest.mark.unit
class TestRecordDestinationLink:
    def _file(self, db_session) -> FileRecord:
        record = FileRecord(filehash="h", original_filename="a.pdf", local_filename="/tmp/a.pdf", file_size=1)
        db_session.add(record)
        db_session.commit()
        return record

    def test_inserts_and_replaces(self, db_session):
        file_id = self._file(db_session).id
        with patch("app.utils.destination_links.SessionLocal", return_value=db_session):
            record_destination_link(file_id, "user_integration_1", "https://a.example/1")
            record_destination_link(file_id, "user_integration_1", "https://a.example/2")
        rows = db_session.query(FileDestinationLink).filter_by(file_id=file_id).all()
        assert [r.url for r in rows] == ["https://a.example/2"]

    def test_ignores_unsafe_and_missing_file(self, db_session):
        with patch("app.utils.destination_links.SessionLocal") as session_local:
            record_destination_link(None, "x", "https://a.example")
            record_destination_link(1, "x", "javascript:alert(1)")
        session_local.assert_not_called()

    def test_database_errors_are_swallowed(self):
        with patch("app.utils.destination_links.SessionLocal", side_effect=RuntimeError("db down")):
            record_destination_link(1, "x", "https://a.example")


@pytest.mark.unit
def test_migration_upgrade_and_downgrade():
    path = Path(__file__).parents[1] / "migrations/versions/075_file_destination_links.py"
    spec = importlib.util.spec_from_file_location("links_migration", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    engine = sa.create_engine("sqlite://")
    with engine.begin() as connection:
        connection.execute(sa.text("CREATE TABLE files (id INTEGER PRIMARY KEY)"))
        module.op = Operations(MigrationContext.configure(connection))
        module.upgrade()
        assert "file_destination_links" in sa.inspect(connection).get_table_names()
        module.downgrade()
        assert "file_destination_links" not in sa.inspect(connection).get_table_names()
