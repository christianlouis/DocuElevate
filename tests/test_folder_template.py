"""Folder templates for destinations (#1599): resolver, save-time validation and use at upload time."""

import json
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from app.utils.folder_template import (
    FolderTemplateError,
    resolve_destination_config,
    resolve_folder_template,
    validate_folder_template,
)


def _record(created_at: datetime, filename: str | None = None) -> SimpleNamespace:
    metadata = json.dumps({"filename": filename}) if filename else None
    return SimpleNamespace(created_at=created_at, ai_metadata=metadata)


@pytest.mark.unit
class TestResolveFolderTemplate:
    """The resolver fills placeholders in the instance time zone (Europe/Berlin by default)."""

    def test_year_switches_at_midnight_berlin_time(self) -> None:
        """23:59 on 31 December Berlin time is still 2026; 00:01 on 1 January is 2027."""
        # 2026-12-31 23:59 Berlin = 22:59 UTC; 2027-01-01 00:01 Berlin = 2026-12-31 23:01 UTC.
        before = _record(datetime(2026, 12, 31, 22, 59, tzinfo=timezone.utc))
        after = _record(datetime(2026, 12, 31, 23, 1, tzinfo=timezone.utc))
        assert resolve_folder_template("/Posteingang/{Eingangsjahr}ff", before) == "/Posteingang/2026ff"
        assert resolve_folder_template("/Posteingang/{Eingangsjahr}ff", after) == "/Posteingang/2027ff"

    def test_naive_timestamps_are_read_as_utc(self) -> None:
        """Database timestamps without a zone are UTC: 23:01 UTC on 31 December is already 2027 in Berlin."""
        record = _record(datetime(2026, 12, 31, 23, 1))
        assert resolve_folder_template("/{Eingangsjahr}ff", record) == "/2027ff"

    def test_english_aliases_and_month(self) -> None:
        """English aliases and the two-digit intake month work too."""
        record = _record(datetime(2027, 3, 5, 10, 0, tzinfo=timezone.utc))
        assert resolve_folder_template("/In/{intake_year}/{month}", record) == "/In/2027/03"
        assert resolve_folder_template("/In/{Eingangsjahr}-{Monat}", record) == "/In/2027-03"

    def test_document_year_comes_from_the_document_date(self) -> None:
        """{Dokumentjahr} uses the date of the AI file name and falls back to the intake year."""
        arrived = datetime(2027, 1, 4, 9, 0, tzinfo=timezone.utc)
        dated = _record(arrived, "2019-05-17_Stadtwerke_Rechnung")
        undated = _record(arrived, "0000-00-00_Unknown")
        assert resolve_folder_template("/Archiv/{Dokumentjahr}", dated) == "/Archiv/2019"
        assert resolve_folder_template("/Archiv/{Dokumentjahr}", undated) == "/Archiv/2027"

    def test_without_a_record_the_current_time_is_used(self) -> None:
        """A test upload without a file record falls back to now."""
        now = datetime(2027, 6, 1, 12, 0, tzinfo=timezone.utc)
        assert resolve_folder_template("/{Eingangsjahr}ff", None, now) == "/2027ff"

    def test_folders_without_placeholders_stay_exactly_as_they_were(self) -> None:
        """No placeholder, no change, not even sanitising."""
        record = _record(datetime(2027, 1, 1, tzinfo=timezone.utc))
        for folder in ("/Posteingang/2026ff", "Belege & Rechnungen", "", "/a/../b"):
            assert resolve_folder_template(folder, record) == folder

    @pytest.mark.parametrize(
        "template", ["{Eingangsjahr}", "/{Eingangsjahr}/../x", "../{Monat}", "/{Eingangsjahr}/..{Monat}"]
    )
    def test_placeholders_cannot_produce_traversal_or_absolute_paths(self, template: str) -> None:
        """Filled segments are sanitised, so a template never adds '..' or turns a relative path absolute."""
        record = _record(datetime(2027, 1, 1, 12, tzinfo=timezone.utc))
        resolved = resolve_folder_template(template, record)
        filled = [seg for seg, tpl in zip(resolved.split("/"), template.split("/"), strict=True) if "{" in tpl]
        assert all(".." not in seg and "/" not in seg for seg in filled)
        assert resolved.startswith("/") == template.startswith("/")

    def test_unknown_placeholder_is_refused(self) -> None:
        """Unknown names and stray braces raise."""
        with pytest.raises(FolderTemplateError) as excinfo:
            validate_folder_template("/Post/{Person}/{Eingangsjahr}")
        assert excinfo.value.unknown == ["Person"]
        with pytest.raises(FolderTemplateError):
            validate_folder_template("/Post/{Eingangsjahr")

    def test_destination_config_uses_the_key_of_each_type(self) -> None:
        """S3 uses folder_prefix, OneDrive folder_path, the others folder; Google Drive is left alone."""
        record = _record(datetime(2027, 2, 2, tzinfo=timezone.utc))
        assert resolve_destination_config("S3", {"folder_prefix": "in/{Eingangsjahr}"}, record)["folder_prefix"] == (
            "in/2027"
        )
        assert resolve_destination_config("ONEDRIVE", {"folder_path": "/{Eingangsjahr}ff"}, record)["folder_path"] == (
            "/2027ff"
        )
        assert resolve_destination_config("DROPBOX", {"folder": "/{Eingangsjahr}ff"}, record)["folder"] == "/2027ff"
        drive = {"folder_id": "{Eingangsjahr}"}
        assert resolve_destination_config("GOOGLE_DRIVE", drive, record) is drive


@pytest.mark.unit
@patch("app.tasks.upload_to_user_integration.log_task_progress")
@patch("app.tasks.upload_to_user_integration.SessionLocal")
def test_upload_task_hands_the_resolved_folder_to_the_handler(mock_session_local, _log, tmp_path) -> None:
    """The handler receives the filled folder, never the template."""
    from app.models import IntegrationDirection, IntegrationType
    from app.tasks.upload_to_user_integration import _UPLOAD_HANDLERS, upload_to_user_integration

    test_file = tmp_path / "doc.pdf"
    test_file.write_bytes(b"%PDF-1.4")
    integration = MagicMock(
        id=7,
        integration_type=IntegrationType.WEBDAV,
        owner_id="user@example.com",
        config=json.dumps({"url": "https://dav.example.com", "folder": "/Posteingang/{Eingangsjahr}ff"}),
        credentials=json.dumps({"username": "u", "password": "p"}),
        is_active=True,
        direction=IntegrationDirection.DESTINATION,
        last_used_at=None,
        last_error=None,
        paused_at=None,
    )
    mock_db = MagicMock()
    mock_session_local.return_value.__enter__.return_value = mock_db
    mock_db.query.return_value.filter.return_value.first.return_value = integration
    handler = MagicMock(return_value={"status": "Completed"})

    upload_to_user_integration.request.id = "test-task-id"
    with (
        patch.dict(_UPLOAD_HANDLERS, {IntegrationType.WEBDAV: handler}),
        patch("app.tasks.upload_to_user_integration.decrypt_value", side_effect=lambda value: value),
        patch("app.tasks.upload_to_user_integration.find_blocked_integration_host", return_value=None),
    ):
        upload_to_user_integration.__wrapped__(file_path=str(test_file), integration_id=7, file_id=None)

    folder = handler.call_args[0][1]["folder"]
    assert folder.startswith("/Posteingang/") and folder.endswith("ff")
    assert "{" not in folder and folder[len("/Posteingang/") : -2].isdigit()
