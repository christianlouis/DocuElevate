"""Tests for the one-shot repair of unreadable PDFs (#1349)."""

import base64
from pathlib import Path
from unittest.mock import MagicMock, patch

import pikepdf
import pytest

from app.tasks.process_document import process_document
from app.utils import pdf_repair
from app.utils.pdf_repair import PdfRepair, decode_base64_pdf, is_readable_pdf, repair_pdf


def _write_valid_pdf(path) -> None:
    pdf = pikepdf.new()
    pdf.add_blank_page()
    pdf.save(str(path))


@pytest.mark.unit
class TestDecodeBase64Pdf:
    def test_decodes_wrapped_text_across_chunks(self, tmp_path: Path) -> None:
        path = tmp_path / "working.pdf"
        _write_valid_pdf(path)
        pdf = path.read_bytes()
        path.write_bytes(b" \t" + base64.encodebytes(pdf).replace(b"\n", b"\r\n") + b"\v\f")
        with patch.object(pdf_repair, "_BASE64_CHUNK_SIZE", 7):
            assert decode_base64_pdf(str(path))
        assert path.read_bytes() == pdf
        assert list(tmp_path.iterdir()) == [path]

    @pytest.mark.parametrize(
        "payload",
        [
            b"",
            b"%PDF-1.4",
            base64.b64encode(b"prefix%PDF-1.4"),
            b"JVBERi0xLjQ=" + b"AAAA",  # padding at a chunk boundary followed by more data
            b"JVBERi0xLjQ=\n \tAAAA",
            b"JVBERi0xLjQ",
            b"JVBERi0xLjQ=\xff",
            b"JVBERi0x!!!!",
            b"JVBERi0x====",
        ],
    )
    def test_invalid_input_is_untouched(self, tmp_path: Path, payload: bytes) -> None:
        path = tmp_path / "working.pdf"
        path.write_bytes(payload)
        with patch.object(pdf_repair, "_BASE64_CHUNK_SIZE", 12):
            assert not decode_base64_pdf(str(path))
        assert path.read_bytes() == payload
        assert list(tmp_path.iterdir()) == [path]

    @pytest.mark.parametrize("ending", [b"====", b"\r\n====", b"\n\n--=_boundary.1--\n", b"====\n--b--"])
    @pytest.mark.parametrize("extra", [0, 1, 2])
    @pytest.mark.parametrize("chunk_size", [7, 4096])
    def test_accepts_a_harmless_ending_of_a_complete_pdf(
        self, tmp_path: Path, ending: bytes, extra: int, chunk_size: int
    ) -> None:
        """Mail programs left extra padding or the closing MIME boundary behind (#1703)."""
        path = tmp_path / "working.pdf"
        _write_valid_pdf(path)
        pdf = path.read_bytes() + b"\n" * extra
        path.write_bytes(base64.encodebytes(pdf) + ending)
        with patch.object(pdf_repair, "_BASE64_CHUNK_SIZE", chunk_size):
            assert decode_base64_pdf(str(path))
        assert path.read_bytes() == pdf

    @pytest.mark.parametrize(
        "ending", [b"====", b"\n--b--", b"====AAAA", b"\n--b--\nJVBERi0xLjQ=", b"\n--" + b"b" * 200]
    )
    def test_rejects_a_cut_off_pdf_or_more_data(self, tmp_path: Path, ending: bytes) -> None:
        path = tmp_path / "working.pdf"
        _write_valid_pdf(path)
        pdf = path.read_bytes()
        whole = b"AAAA" in ending or b"JVBE" in ending or len(ending) > 100
        payload = base64.encodebytes(pdf if whole else pdf[:-10]) + ending
        path.write_bytes(payload)
        assert not decode_base64_pdf(str(path))
        assert path.read_bytes() == payload

    def test_replace_failure_cleans_up_temporary_file(self, tmp_path: Path) -> None:
        path = tmp_path / "working.pdf"
        payload = base64.b64encode(b"%PDF-1.4")
        path.write_bytes(payload)
        with patch.object(pdf_repair.os, "replace", side_effect=OSError) as replace:
            assert not decode_base64_pdf(str(path))
        assert Path(replace.call_args.args[0]).parent == path.parent
        assert path.read_bytes() == payload
        assert list(tmp_path.iterdir()) == [path]


@pytest.mark.unit
class TestIsReadablePdf:
    def test_valid_pdf(self, tmp_path):
        path = tmp_path / "ok.pdf"
        _write_valid_pdf(path)
        assert is_readable_pdf(str(path)) is True

    def test_garbage_and_empty(self, tmp_path):
        garbage = tmp_path / "garbage.pdf"
        garbage.write_bytes(b"not a pdf at all")
        empty = tmp_path / "empty.pdf"
        empty.write_bytes(b"")
        assert is_readable_pdf(str(garbage)) is False
        assert is_readable_pdf(str(empty)) is False
        assert is_readable_pdf(str(tmp_path / "missing.pdf")) is False


@pytest.mark.unit
class TestRepairPdf:
    def test_failed_reader_does_not_get_a_fresh_timeout_or_publish_an_empty_page(self, tmp_path):
        path = tmp_path / "broken.pdf"
        path.write_bytes(b"%PDF-1.4\n")
        with (
            patch.object(pdf_repair, "time") as clock,
            patch.object(pdf_repair, "run_pdf_tool", return_value=MagicMock(returncode=1)) as run,
            patch.object(pdf_repair.settings, "pdf_rasterize_fallback_enabled", True),
        ):
            clock.monotonic.side_effect = [0, 0, 11, 20, 20]
            assert repair_pdf(str(path), timeout=20) is None
        assert run.call_count == 2
        assert run.call_args_list[0].args[1] == 20
        assert "-dPDFSTOPONERROR" in run.call_args.args[0]
        assert run.call_args.args[1] == 9
        assert path.read_bytes() == b"%PDF-1.4\n"

    def test_pikepdf_recovers_damaged_xref(self, tmp_path):
        """A PDF whose cross-reference table points to the wrong offsets is rebuilt by qpdf."""
        source = tmp_path / "src.pdf"
        _write_valid_pdf(source)
        data = source.read_bytes()
        start = data.rindex(b"startxref")
        damaged = data[:start] + b"startxref\n999999\n%%EOF\n"
        path = tmp_path / "damaged.pdf"
        path.write_bytes(damaged)

        assert repair_pdf(str(path)) == PdfRepair("pikepdf")
        assert is_readable_pdf(str(path))
        assert path.read_bytes() != damaged

    @patch.object(pdf_repair, "_repair_with_ghostscript", return_value=False)
    def test_unrepairable_file_is_left_untouched(self, _gs, tmp_path):
        path = tmp_path / "broken.pdf"
        path.write_bytes(b"%PDF-1.4\n garbage without objects")
        assert repair_pdf(str(path)) is None
        assert path.read_bytes() == b"%PDF-1.4\n garbage without objects"
        # No temporary files are left next to the document.
        assert [p.name for p in tmp_path.iterdir()] == ["broken.pdf"]

    @patch.object(pdf_repair, "settings")
    def test_disabled_does_nothing(self, mock_settings, tmp_path):
        mock_settings.pdf_repair_enabled = False
        path = tmp_path / "broken.pdf"
        path.write_bytes(b"%PDF-1.4\n garbage")
        with patch.object(pdf_repair, "_repair_with_pikepdf") as pike:
            assert repair_pdf(str(path)) is None
        pike.assert_not_called()

    @patch.object(pdf_repair, "_repair_with_ghostscript", return_value=False)
    @patch.object(pdf_repair, "_repair_with_pikepdf", return_value=False)
    @patch.object(pdf_repair, "settings")
    def test_rasterize_fallback_only_when_enabled(self, mock_settings, _pike, _gs, tmp_path):
        mock_settings.pdf_repair_enabled = True
        path = tmp_path / "broken.pdf"
        path.write_bytes(b"%PDF-1.4\n garbage")

        def fake_rasterize(src, dst, timeout, work_dir):
            _write_valid_pdf(dst)
            return True

        with patch.object(pdf_repair, "_rasterize", side_effect=fake_rasterize) as rasterize:
            mock_settings.pdf_rasterize_fallback_enabled = False
            assert repair_pdf(str(path)) is None
            rasterize.assert_not_called()

            mock_settings.pdf_rasterize_fallback_enabled = True
            assert repair_pdf(str(path)) == PdfRepair("rasterize")
            assert is_readable_pdf(str(path))

    def test_rasterize_without_rendered_pages_fails(self, tmp_path):
        work_dir = tmp_path / "pages"
        work_dir.mkdir()
        with patch.object(pdf_repair, "_run", return_value=False):
            assert pdf_repair._rasterize("in.pdf", str(tmp_path / "out.pdf"), 5, str(work_dir)) is False


@pytest.mark.unit
@pytest.mark.requires_db
def test_process_document_continues_after_successful_repair(db_session, tmp_path):
    """An unparseable PDF that the repair fixes is processed instead of marked invalid."""
    test_pdf = tmp_path / "test.pdf"
    test_pdf.write_bytes(b"%PDF-1.4\n1 0 obj\n<< /Type /Catalog >>\nendobj\n")

    def fake_repair(path):
        _write_valid_pdf(path)
        return PdfRepair("ghostscript")

    with (
        patch("app.tasks.process_document.SessionLocal") as mock_session_local,
        patch("app.tasks.process_document.settings") as mock_settings,
        patch("app.tasks.process_document.log_task_progress") as mock_log,
        patch("app.tasks.process_document.repair_pdf", side_effect=fake_repair) as mock_repair,
        patch.object(process_document, "retry"),
        patch("app.tasks.process_document.mark_bulk_terminal_failure") as mark_terminal,
    ):
        mock_settings.workdir = str(tmp_path)
        mock_session_local.return_value.__enter__.return_value = db_session
        mock_session_local.return_value.__exit__.return_value = None

        result = process_document._orig_run(
            str(test_pdf),
            original_filename="provided.pdf",
            owner_id="owner@example.test",
            index_only=True,
        )

    assert result.get("status") != "Invalid PDF"
    mock_repair.assert_called_once()
    mark_terminal.assert_not_called()
    repair_calls = [c for c in mock_log.call_args_list if c.args[1] == "repair_pdf"]
    assert [c.args[2] for c in repair_calls] == ["in_progress", "success"]


@pytest.mark.unit
@pytest.mark.requires_db
def test_process_document_marks_invalid_after_failed_repair(db_session, tmp_path):
    """A PDF that stays unreadable after one repair attempt ends as invalid, without a retry."""
    test_pdf = tmp_path / "test.pdf"
    test_pdf.write_bytes(b"%PDF-1.4\n1 0 obj\n<< /Type /Catalog >>\nendobj\n")

    with (
        patch("app.tasks.process_document.SessionLocal") as mock_session_local,
        patch("app.tasks.process_document.settings") as mock_settings,
        patch("app.tasks.process_document.log_task_progress"),
        patch("app.tasks.process_document.repair_pdf", return_value=None) as mock_repair,
        patch.object(process_document, "retry") as mock_retry,
        patch("app.tasks.process_document.mark_bulk_terminal_failure"),
    ):
        mock_settings.workdir = str(tmp_path)
        mock_session_local.return_value.__enter__.return_value = db_session
        mock_session_local.return_value.__exit__.return_value = None

        result = process_document._orig_run(
            str(test_pdf),
            original_filename="provided.pdf",
            owner_id="owner@example.test",
            index_only=True,
        )

    assert result["status"] == "Invalid PDF"
    mock_repair.assert_called_once()
    mock_retry.assert_not_called()
