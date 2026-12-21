"""Local, read-only inventory and owner-scoped reprocessing of mislabelled PDFs (#1703)."""

import base64
import json
from pathlib import Path
from typing import Any, BinaryIO
from unittest.mock import call, patch

import pytest
from click.testing import CliRunner
from sqlalchemy import event
from sqlalchemy.orm import Session

from app.cli import cli
from app.config import settings
from app.models import FileProcessingStep, FileRecord
from app.utils import mislabelled_files
from app.utils.tribe_scope import ensure_personal_scope, ensure_tribe_membership

_PDF = b"%PDF-1.4\n%%EOF\n"
_BASE64 = base64.encodebytes(_PDF)
_INVOICE = (Path(__file__).parent / "fixtures" / "einvoice" / "xrechnung_ubl_debit.xml").read_bytes()
_QUEUE = "app.tasks.process_document.process_document.delay"


def _file(
    db: Session,
    root: Path,
    file_id: int,
    data: bytes | None,
    *,
    owner: str | None = "alice",
    suffix: str = ".pdf",
    mime: str = "application/pdf",
) -> FileRecord:
    path = root / f"{file_id}{suffix}"
    if data is not None:
        path.write_bytes(data)
    record = FileRecord(
        id=file_id,
        owner_id=owner,
        filehash=f"synthetic-{file_id}",
        original_filename=path.name,
        original_file_path=str(path),
        local_filename=str(root / f"work-{file_id}.bin"),
        file_size=len(data or b""),
        mime_type=mime,
    )
    db.add(record)
    return record


def test_dry_run_reads_only_small_columns_and_never_queues(
    db_session: Session, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "multi_user_enabled", False)
    monkeypatch.setattr(mislabelled_files, "_PAGE_SIZE", 3)
    _file(db_session, tmp_path, 1, _BASE64, suffix=".bin")
    _file(db_session, tmp_path, 2, _INVOICE, suffix=".PDF", mime="application/octet-stream")
    _file(db_session, tmp_path, 3, b'\xef\xbb\xbf  <?xml version="1.0"?><feed/>')
    _file(db_session, tmp_path, 4, b"<html>Unrelated</html>", owner="bob")
    _file(db_session, tmp_path, 5, b"Content-Type: application/pdf\r\n\r\n" + _BASE64)
    _file(db_session, tmp_path, 6, b"PK\x03\x04" + _PDF)
    _file(db_session, tmp_path, 7, None)
    _file(db_session, tmp_path, 8, _PDF)
    _file(db_session, tmp_path, 9, _BASE64).is_duplicate = True
    converted = _file(db_session, tmp_path, 10, b"PK\x03\x04", suffix=".docx", mime="application/octet-stream")
    converted.local_filename = str(tmp_path / "converted.pdf")
    local = _file(db_session, tmp_path, 11, _BASE64, suffix=".PDF", mime="text/plain")
    local.local_filename, local.original_file_path, local.original_filename = local.original_file_path, None, None
    db_session.commit()
    before = {p.name: p.read_bytes() for p in tmp_path.iterdir()}
    statements: list[str] = []

    def record_sql(conn: Any, cursor: Any, statement: str, *args: Any) -> None:
        statements.append(statement.strip().lower())

    engine = db_session.get_bind()
    with patch(_QUEUE) as queue:
        event.listen(engine, "before_cursor_execute", record_sql)
        try:
            result = CliRunner().invoke(cli, ["mislabelled-files", "--json-output"])
        finally:
            event.remove(engine, "before_cursor_execute", record_sql)
        queue.assert_not_called()
    assert result.exit_code == 0, result.output
    report = json.loads(result.output)
    assert report["dry_run"] and report["queued"] == []
    assert report["file_ids"] == {
        "base64_pdf": [1, 11],
        "einvoice_xml": [2],
        "other_xml": [3],
        "html": [4],
        "mime_wrapped": [5],
        "zip": [6],
        "missing_file": [7],
    }
    assert report["counts"] == {kind: len(ids) for kind, ids in report["file_ids"].items()}
    assert statements and all(sql.startswith("select") for sql in statements)
    for column in ("ocr_text", "ai_metadata", "owner_id", "tenant_id", "tribe_id", "is_private"):
        assert all(column not in sql for sql in statements)
    assert before == {p.name: p.read_bytes() for p in tmp_path.iterdir()}


def test_report_includes_unclaimed_and_unresolvable_owners_without_authorizing_reprocessing(
    db_session: Session, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "multi_user_enabled", True)
    _file(db_session, tmp_path, 1, _BASE64, owner=None)
    _file(db_session, tmp_path, 2, _INVOICE, owner="alice")  # No matching Tribe membership.
    db_session.commit()
    runner = CliRunner()
    args = ["mislabelled-files", "--json-output"]
    with patch(_QUEUE) as queue:
        dry = runner.invoke(cli, args)
        assert dry.exit_code == 0, dry.output
        report = json.loads(dry.output)
        assert report["file_ids"]["base64_pdf"] == [1]
        assert report["file_ids"]["einvoice_xml"] == [2]
        applied = runner.invoke(cli, [*args, "--owner", "alice", "--apply"])
        assert applied.exit_code == 0, applied.output
        scoped = json.loads(applied.output)
        assert scoped["file_ids"]["base64_pdf"] == []
        assert scoped["file_ids"]["einvoice_xml"] == [2]
        assert scoped["queued"] == []
        queue.assert_not_called()


def test_apply_only_queues_repairable_idle_files_of_the_owner(
    db_session: Session, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "multi_user_enabled", True)
    tenant, tribe = ensure_personal_scope(db_session, "alice")
    ensure_tribe_membership(db_session, tenant_id=tenant, tribe_id=tribe, user_id="bob")
    for file_id, data in enumerate(
        (_BASE64, _BASE64, b'<?xml version="1.0"?><feed/>', b"PK\x03\x04", _BASE64, _INVOICE, _BASE64), start=1
    ):
        record = _file(db_session, tmp_path, file_id, data, owner="bob" if file_id == 1 else "alice")
        record.tenant_id, record.tribe_id = tenant, tribe
    db_session.flush()
    db_session.add(FileProcessingStep(file_id=2, step_name="check_text", status="in_progress"))
    db_session.commit()
    before = {p.name: p.read_bytes() for p in tmp_path.iterdir()}
    args = ["--format", "json", "mislabelled-files", "--owner", "alice", "--apply", "--limit", "2"]
    with patch(_QUEUE) as queue:
        result = CliRunner().invoke(cli, args)
        assert result.exit_code == 0, result.output
        report = json.loads(result.output)
        assert report["queued"] == [5, 6] and "AI" in report["warning"]
        assert report["file_ids"]["base64_pdf"] == [2, 5, 7]
        assert queue.call_args_list == [
            call(str(tmp_path / f"{i}.pdf"), original_filename=f"{i}.pdf", file_id=i, owner_id="alice") for i in (5, 6)
        ]
    assert before == {p.name: p.read_bytes() for p in tmp_path.iterdir()}


def test_apply_requires_owner_and_caps_queue_by_default(
    db_session: Session, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "multi_user_enabled", False)
    for file_id in range(1, 52):
        _file(db_session, tmp_path, file_id, _BASE64)
    db_session.commit()
    with patch(_QUEUE) as queue:
        runner = CliRunner()
        missing = runner.invoke(cli, ["mislabelled-files", "--apply"])
        assert missing.exit_code != 0 and "--owner" in missing.output
        queue.assert_not_called()
        result = runner.invoke(cli, ["mislabelled-files", "--apply", "--owner", "alice"])
        assert result.exit_code == 0 and "AI" in result.output
        assert ", ".join(map(str, range(1, 52))) in result.output
        assert [c.kwargs["file_id"] for c in queue.call_args_list] == list(range(1, 51))


def test_apply_rechecks_ownership_after_file_probe(
    db_session: Session, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "multi_user_enabled", False)
    record = _file(db_session, tmp_path, 1, _BASE64)
    db_session.commit()

    def transfer(stream: BinaryIO) -> str:
        record.owner_id = "bob"
        db_session.commit()
        return "base64_pdf"

    monkeypatch.setattr(mislabelled_files, "mislabelled_pdf_kind", transfer)
    with patch(_QUEUE) as queue:
        result = CliRunner().invoke(cli, ["mislabelled-files", "--apply", "--owner", "alice"])
        assert result.exit_code == 0, result.output
        queue.assert_not_called()
