"""Tests for recovering a source file when an intermediate tmp file has been removed."""

from unittest.mock import MagicMock, patch

import pytest

from app.tasks.embed_metadata_into_pdf import _recover_missing_source


def _mock_session(record):
    """Return a SessionLocal mock whose query(...).filter(...).first() yields *record*."""
    db = MagicMock()
    db.__enter__ = MagicMock(return_value=db)
    db.__exit__ = MagicMock(return_value=False)
    db.query.return_value.filter.return_value.first.return_value = record
    return MagicMock(return_value=db)


@pytest.mark.unit
class TestRecoverMissingSource:
    """Tests for _recover_missing_source."""

    def test_returns_none_without_file_id(self, tmp_path):
        """Nothing can be recovered when the file id is unknown."""
        assert _recover_missing_source(str(tmp_path / "tmp" / "gone.pdf"), None, "t") is None

    def test_uses_working_copy_in_tmp(self, tmp_path):
        """The FileRecord's working copy in workdir/tmp is preferred."""
        tmp_dir = tmp_path / "tmp"
        tmp_dir.mkdir()
        working = tmp_dir / "working.pdf"
        working.write_bytes(b"%PDF-1.4")
        record = MagicMock(local_filename=str(working), original_file_path=None)

        with (
            patch("app.tasks.embed_metadata_into_pdf.SessionLocal", _mock_session(record)),
            patch("app.tasks.embed_metadata_into_pdf.settings") as mock_settings,
        ):
            mock_settings.workdir = str(tmp_path)
            result = _recover_missing_source(str(tmp_dir / "ocr_output.pdf"), 1, "t")

        assert result == str(working.resolve())

    def test_ignores_working_copy_outside_tmp(self, tmp_path):
        """A working copy outside workdir/tmp is never used, since it would be deleted afterwards."""
        (tmp_path / "tmp").mkdir()
        outside = tmp_path / "elsewhere.pdf"
        outside.write_bytes(b"%PDF-1.4")
        record = MagicMock(local_filename=str(outside), original_file_path=None)

        with (
            patch("app.tasks.embed_metadata_into_pdf.SessionLocal", _mock_session(record)),
            patch("app.tasks.embed_metadata_into_pdf.settings") as mock_settings,
        ):
            mock_settings.workdir = str(tmp_path)
            result = _recover_missing_source(str(tmp_path / "tmp" / "gone.pdf"), 1, "t")

        assert result is None

    def test_restores_copy_of_original(self, tmp_path):
        """Without a working copy, a tmp copy of the saved original is created; the original is kept."""
        (tmp_path / "tmp").mkdir()
        original_dir = tmp_path / "original"
        original_dir.mkdir()
        original = original_dir / "scan.pdf"
        original.write_bytes(b"%PDF-1.4 original")
        record = MagicMock(local_filename=str(tmp_path / "tmp" / "also-gone.pdf"), original_file_path=str(original))

        with (
            patch("app.tasks.embed_metadata_into_pdf.SessionLocal", _mock_session(record)),
            patch("app.tasks.embed_metadata_into_pdf.settings") as mock_settings,
        ):
            mock_settings.workdir = str(tmp_path)
            result = _recover_missing_source(str(tmp_path / "tmp" / "ocr_output.pdf"), 1, "t")

        assert result == str(tmp_path / "tmp" / "ocr_output.pdf")
        assert (tmp_path / "tmp" / "ocr_output.pdf").read_bytes() == b"%PDF-1.4 original"
        assert original.exists()

    def test_returns_none_when_nothing_exists(self, tmp_path):
        """If neither the working copy nor the original exists, the caller reports the failure."""
        record = MagicMock(local_filename=str(tmp_path / "tmp" / "x.pdf"), original_file_path=str(tmp_path / "o.pdf"))

        with (
            patch("app.tasks.embed_metadata_into_pdf.SessionLocal", _mock_session(record)),
            patch("app.tasks.embed_metadata_into_pdf.settings") as mock_settings,
        ):
            mock_settings.workdir = str(tmp_path)
            result = _recover_missing_source(str(tmp_path / "tmp" / "gone.pdf"), 1, "t")

        assert result is None

    def test_returns_none_on_database_error(self, tmp_path):
        """A database error during recovery is logged and treated as 'nothing found'."""
        from sqlalchemy.exc import OperationalError

        failing = MagicMock(side_effect=OperationalError("select", {}, Exception("down")))
        with patch("app.tasks.embed_metadata_into_pdf.SessionLocal", failing):
            assert _recover_missing_source(str(tmp_path / "gone.pdf"), 1, "t") is None
