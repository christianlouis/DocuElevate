"""Metadata backfill, tag filtering and finalization around private OCR state."""

import json
from pathlib import Path
from unittest.mock import Mock, patch

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.dialects import mysql, postgresql
from sqlalchemy.orm import Session, sessionmaker

from app.config import settings
from app.models import FileRecord, FileShare, TribeMembership
from app.tasks.batch_tasks import backfill_missing_metadata
from app.tasks.embed_metadata_into_pdf import embed_metadata_into_pdf
from app.tasks.extract_metadata_with_gpt import extract_metadata_with_gpt
from app.utils.ai_consent import ai_owner_scope
from app.utils.file_queries import apply_tag_filter
from app.utils.text_repair import _source_version

pytestmark = pytest.mark.integration


def _file(name: str, raw: str | None) -> FileRecord:
    return FileRecord(
        filehash=name,
        original_filename=name,
        local_filename=f"/workdir/original/{name}",
        mime_type="application/pdf",
        file_size=20,
        ocr_text="zxqy " * 60,
        ai_metadata=raw,
    )


def test_scheduled_backfill_gets_only_missing_metadata_without_running_repair(
    db_session: Session, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Scan markers alone must neither hide a candidate nor trigger backlog OCR."""
    monkeypatch.setattr(settings, "multi_user_enabled", False)
    monkeypatch.setattr(settings, "workdir", str(tmp_path))
    repaired = _file("repair.pdf", '{"text_repair":{"ran":true},"text_before_repair":"old"}')
    processed = tmp_path / "processed" / "updated.pdf"
    processed.parent.mkdir()
    processed.write_bytes(b"synthetic")
    repaired.processed_file_path = str(processed)
    db_session.add_all(
        [
            _file("classified.pdf", '{"text_repair": {}, "title": "Letter"}'),
            _file("invalid.pdf", '{"text_repair":'),
            _file("legacy.pdf", "{}"),
            _file("scan.pdf", '{"scan_cleanup_copy":"input.pdf","processing_budget":{"spent_seconds":10}}'),
            repaired,
            _file("stock.pdf", None),
            _file("past-limit.pdf", ""),
        ]
    )
    db_session.commit()
    factory = sessionmaker(bind=db_session.get_bind())
    with (
        patch("app.tasks.batch_tasks.SessionLocal", factory),
        patch("app.tasks.batch_tasks._update_job_status"),
        patch.object(extract_metadata_with_gpt, "delay") as queue,
    ):
        assert backfill_missing_metadata.run(batch_size=3) == {"queued": 3}
    assert [Path(call.args[0]).name for call in queue.call_args_list] == ["scan.pdf", "updated.pdf", "stock.pdf"]
    with (
        patch("app.database.SessionLocal", factory),
        patch("app.tasks.extract_metadata_with_gpt.log_task_progress"),
        patch("app.tasks.extract_metadata_with_gpt.ai_enabled_for_file", return_value=False),
        patch("app.tasks.extract_metadata_with_gpt.repair_text") as repair,
        patch.object(embed_metadata_into_pdf, "delay") as embed,
    ):
        for call in queue.call_args_list:
            extract_metadata_with_gpt.__wrapped__(*call.args, **call.kwargs)
        repair.assert_not_called()
        assert embed.call_count == 3
        assert all(call.args[2] == {} for call in embed.call_args_list)


def test_shared_tag_filters_do_not_search_repair_history(
    client: TestClient, db_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A viewer can find a real tag, but cannot probe old text or other private fields."""
    monkeypatch.setattr(settings, "multi_user_enabled", True)
    monkeypatch.setattr("app.auth.get_current_user", lambda request: {"sub": "viewer"})
    db_session.add(TribeMembership(tenant_id="test", tribe_id="other", user_id="viewer"))
    for name, metadata in (
        ("public.pdf", '{"tags":["Invoice","sale_20%"], "text_before_repair":"archivedword"}'),
        ("legacy.pdf", '{"tags":"Invoice,saleX20", "text_repair":{"reason":"archivedword"}}'),
        ("malformed.pdf", '{"tags":"Invoice"'),
        ("unshared.pdf", '{"tags":["Invoice"]}'),
    ):
        record = _file(name, metadata)
        record.owner_id, record.tenant_id, record.tribe_id = "owner", "test", "private"
        db_session.add(record)
        db_session.flush()
        if name != "unshared.pdf":
            db_session.add(FileShare(file_id=record.id, owner_id="owner", shared_with_user_id="viewer", role="viewer"))
    db_session.commit()
    for tags, names in (
        ("archivedword", set()),
        ("invoice", {"public.pdf", "legacy.pdf"}),
        ("INVOICE,sale_20%", {"public.pdf"}),
    ):
        api = client.get("/api/files", params={"tags": tags})
        assert api.status_code == 200 and api.json()["pagination"]["total"] == len(names)
        assert {file["original_filename"] for file in api.json()["files"]} == names
        page = client.get("/files", params={"tags": tags})
        assert page.status_code == 200
        assert {file.original_filename for file in page.context["files"]} == names


def test_tag_filter_legacy_postgres_and_native_sql(db_session: Session) -> None:
    """Keep tag matching usable across databases with malformed legacy rows."""
    db_session.add_all(
        [
            _file("tagged.pdf", '{"tags":["sale_20%"]}'),
            _file("private.pdf", '{"tags":["other"], "text_before_repair":"sale_20%"}'),
            _file("broken.pdf", '{"tags":["sale_20%"]'),
        ]
    )
    db_session.commit()
    db = Mock()
    pg = postgresql.dialect()
    pg.server_version_info = (15,)
    db.get_bind.return_value.dialect = pg
    query = db_session.query(FileRecord)
    assert apply_tag_filter(query, db, "SALE_20%").one().original_filename == "tagged.pdf"
    pg.server_version_info = (16,)
    for dialect, guard in ((pg, "pg_input_is_valid"), (mysql.dialect(), "json_valid")):
        db.get_bind.return_value.dialect = dialect
        statement = apply_tag_filter(query, db, "sale").statement.compile(dialect=dialect)
        assert guard in str(statement) and "sale" not in str(statement)


@pytest.mark.parametrize("changed", [False, True])
def test_repaired_delivery_keeps_input_name_and_removes_only_the_matching_intake(
    db_session: Session, tmp_path: Path, sample_pdf_path: str, monkeypatch: pytest.MonkeyPatch, changed: bool
) -> None:
    """Finalize a repair with no AI filename and preserve the original and any newer working copy."""
    monkeypatch.setattr(settings, "workdir", str(tmp_path))
    monkeypatch.setattr(settings, "multi_user_enabled", False)
    work = tmp_path / "tmp"
    work.mkdir()
    source, repaired = work / "intake.pdf", work / "repair-1-temp.pdf"
    original = tmp_path / "archive.pdf"
    content = Path(sample_pdf_path).read_bytes()
    for path in (source, repaired, original):
        path.write_bytes(content)
    state = {"source": _source_version(source), "working_copy": _source_version(repaired), "result": "replaced"}
    record = _file("scan.pdf", json.dumps({"text_repair": state, "text_before_repair": "old text"}))
    record.local_filename = str(source)
    record.original_file_path = str(original)
    db_session.add(record)
    db_session.commit()
    factory = sessionmaker(bind=db_session.get_bind())
    with (
        ai_owner_scope(None),
        patch("app.database.SessionLocal", factory),
        patch("app.tasks.extract_metadata_with_gpt.log_task_progress"),
        patch("app.tasks.extract_metadata_with_gpt.ai_enabled_for_file", return_value=False),
        patch("app.tasks.extract_metadata_with_gpt.repair_text", return_value=(str(repaired), "repaired")),
        patch.object(embed_metadata_into_pdf, "delay") as embed,
        patch("app.tasks.embed_metadata_into_pdf.SessionLocal", factory),
        patch("app.tasks.embed_metadata_into_pdf.log_task_progress"),
        patch("app.tasks.embed_metadata_into_pdf._dispatch_metadata_updated_webhook"),
        patch("app.utils.meilisearch_client.index_document"),
        patch("app.tasks.embed_metadata_into_pdf.finalize_document_storage.delay") as finalize,
    ):
        extract_metadata_with_gpt.__wrapped__(source.name, record.ocr_text, record.id)
        if changed:
            source.write_bytes(b"new intake version")
        outcome = embed_metadata_into_pdf.__wrapped__(*embed.call_args.args, **embed.call_args.kwargs)
    assert Path(outcome["file"]).name == "intake.pdf"
    assert "repair-" not in Path(outcome["metadata_file"]).read_text()
    assert finalize.call_args.args[2] == {}
    assert not repaired.exists() and source.exists() == changed
    assert original.read_bytes() == content
    db_session.refresh(record)
    assert json.loads(record.ai_metadata)["text_before_repair"] == "old text"
