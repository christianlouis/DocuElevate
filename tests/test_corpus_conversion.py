"""Conversion pass for Office, text, HTML and Markdown files of an index-first Dropbox corpus (#1090)."""

import io
import json
import os
from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from pypdf import PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

from app.models import (
    DocumentIntake,
    DropboxImportJob,
    DropboxImportObject,
    FileRecord,
    IntegrationDirection,
    IntegrationType,
    ProcessingLog,
    UserIntegration,
)
from app.tasks import dropbox_corpus_import as corpus
from app.tasks.corpus_conversion import convert_corpus_document

_OWNER = "owner@example.com"
_CONFIG = {
    "source_type": "dropbox",
    "folder_path": "/Archive",
    "true_up_existing": True,
    "backfill_index_first_enabled": True,
    "backfill_deferred_conversion_enabled": True,
}


def _pdf(text: str = "") -> bytes:
    """Return a one-page PDF with *text*, as Gotenberg would."""
    writer = PdfWriter()
    page = writer.add_blank_page(width=595, height=842)
    font = DictionaryObject(
        {
            NameObject("/Type"): NameObject("/Font"),
            NameObject("/Subtype"): NameObject("/Type1"),
            NameObject("/BaseFont"): NameObject("/Helvetica"),
        }
    )
    page[NameObject("/Resources")] = DictionaryObject(
        {NameObject("/Font"): DictionaryObject({NameObject("/F1"): writer._add_object(font)})}
    )
    content = DecodedStreamObject()
    content.set_data(f"BT /F1 12 Tf 72 720 Td ({text}) Tj ET".encode())
    page[NameObject("/Contents")] = writer._add_object(content)
    buffer = io.BytesIO()
    writer.write(buffer)
    return buffer.getvalue()


@pytest.fixture(autouse=True)
def redis_client():
    """Stand in for the coordinator's Redis; no other coordinator is scheduled."""
    client = MagicMock()
    client.exists.return_value = 0
    with patch.object(corpus, "_get_import_coordinator_redis_client", return_value=client):
        yield client


@pytest.fixture(autouse=True)
def environment(db_session, tmp_path):
    with (
        patch("app.config.settings.workdir", str(tmp_path)),
        patch("app.config.settings.vector_index_enabled", True),
        patch("app.config.settings.gotenberg_url", "http://gotenberg:3000"),
        patch.object(corpus, "SessionLocal", return_value=nullcontext(db_session)),
        patch("app.tasks.corpus_conversion.SessionLocal", return_value=nullcontext(db_session)),
        patch("app.tasks.process_with_ocr.SessionLocal", return_value=nullcontext(db_session)),
        patch("app.tasks.vector_index.SessionLocal", return_value=nullcontext(db_session)),
        patch.object(corpus, "_pending_queue_depth", return_value=0),
    ):
        yield


@pytest.fixture()
def source(db_session) -> UserIntegration:
    integration = UserIntegration(
        owner_id=_OWNER,
        direction=IntegrationDirection.SOURCE,
        integration_type=IntegrationType.WATCH_FOLDER,
        name="Dropbox archive",
        config=json.dumps(_CONFIG),
        is_active=True,
    )
    db_session.add(integration)
    db_session.commit()
    return integration


@pytest.fixture()
def job(db_session, source) -> DropboxImportJob:
    item = DropboxImportJob(
        id="backfill",
        integration_id=source.id,
        owner_id=_OWNER,
        root_path="/Archive",
        state="completed",
        is_backfill=True,
    )
    db_session.add(item)
    db_session.commit()
    return item


@pytest.fixture()
def add_document(db_session, source, tmp_path):
    """Create one imported document with its original, intake and ledger row."""

    def add(name: str, state: str = "needs_conversion", content: bytes = b"original"):
        original = tmp_path / f"original_{name}"
        original.write_bytes(content)
        record = FileRecord(
            owner_id=_OWNER,
            filehash=f"hash-{name}",
            original_filename=name,
            local_filename=str(original),
            original_file_path=str(original),
            file_size=len(content),
            mime_type="application/octet-stream",
        )
        intake = DocumentIntake(
            principal_id=_OWNER,
            idempotency_key=f"dropbox:{name}",
            source="dropbox-corpus",
            original_filename=name,
            task_id=f"task-{name}",
            state=state,
        )
        db_session.add_all([record, intake])
        db_session.flush()
        db_session.add(
            ProcessingLog(file_id=record.id, task_id=intake.task_id, step_name="process_document", status="skipped")
        )
        imported = DropboxImportObject(
            integration_id=source.id,
            dropbox_file_id=f"id:{name}",
            revision="1",
            remote_path=f"/Archive/{name}",
            intake_id=intake.id,
            task_id=f"task-{name}",
            state=state,
        )
        db_session.add(imported)
        db_session.commit()
        return SimpleNamespace(record=record, intake=intake, imported=imported, path=original)

    return add


def _gotenberg(content: bytes = b"", status: int = 200):
    return patch(
        "app.tasks.convert_to_pdf.requests.post",
        return_value=SimpleNamespace(status_code=status, content=content, text="gotenberg says no"),
    )


def _run_backlog(job):
    with patch.object(corpus, "schedule_dropbox_corpus_ocr_backlog") as schedule:
        return corpus._run_dropbox_corpus_ocr_backlog(job.id), schedule


# ---------------------------------------------------------------------------
# The whole way per file type
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("name", "route"),
    [
        ("report.docx", "/forms/libreoffice/convert"),
        ("table.xlsx", "/forms/libreoffice/convert"),
        ("note.txt", "/forms/libreoffice/convert"),
        ("page.html", "/forms/chromium/convert/html"),
        ("readme.md", "/forms/chromium/convert/markdown"),
    ],
)
def test_document_is_converted_indexed_and_found_with_its_source(
    client, db_session, job, add_document, tmp_path, name, route
):
    document = add_document(name)
    text = f"The boiler was serviced in May, says {name}"
    points = []

    def qdrant(_self, method, path, body=None, *, expected=(200,)):
        if method == "PUT" and "/points" in path:
            points.extend(body["points"])
        result = {}
        if path.endswith("/points/query"):
            result = {"points": [{"score": 0.9, "payload": point["payload"]} for point in points]}
        return SimpleNamespace(status_code=200, json=lambda: {"result": result})

    with (
        patch.object(convert_corpus_document, "apply_async") as queue,
        patch("app.tasks.process_document.process_document.delay") as pipeline,
        patch("app.tasks.extract_metadata_with_gpt.extract_metadata_with_gpt.delay") as metadata,
    ):
        result, schedule = _run_backlog(job)
        assert result["queued"] == 1
        schedule.assert_called_once()
        queue.assert_called_once_with(args=[document.record.id, document.imported.id], priority=9)

        with (
            _gotenberg(_pdf(text)) as post,
            patch("app.tasks.vector_index.index_document_vectors.apply_async") as index,
        ):
            converted = convert_corpus_document.run(*queue.call_args.kwargs["args"])
    assert converted["status"] == "queued_for_vector_index"
    assert post.call_args.args[0].endswith(route)
    index.assert_called_once_with(
        args=[document.record.id], kwargs={"source_task_id": document.imported.task_id}, priority=9
    )
    pipeline.assert_not_called()
    metadata.assert_not_called()

    # The original and the record around it stay as they were; no working copy is left behind.
    db_session.refresh(document.record)
    assert document.path.read_bytes() == b"original"
    assert document.record.original_file_path == str(document.path)
    assert document.record.owner_id == _OWNER
    assert not list((tmp_path / "tmp").iterdir())

    from app.tasks.vector_index import index_document_vectors

    with (
        patch("app.utils.vector_index.QdrantVectorIndex._request", qdrant),
        patch("app.utils.vector_index.generate_embeddings", side_effect=lambda texts, **_: [[1.0, 0.0]] * len(texts)),
    ):
        index_document_vectors.run(document.record.id, source_task_id=document.imported.task_id)
        response = client.post("/api/knowledge/search", json={"query": "When was the boiler serviced?"})

    db_session.refresh(document.imported)
    db_session.refresh(document.intake)
    assert (document.imported.state, document.intake.state) == ("indexed", "indexed")
    hit = response.json()["results"][0]
    assert hit["document_id"] == document.record.id
    assert text in hit["text"]
    assert hit["source_url"] == f"/files/{document.record.id}"

    result, schedule = _run_backlog(job)
    assert result["status"] == "completed"
    extension = os.path.splitext(name)[1]
    assert result["documents"] == {"by_state": {"indexed": 1}, "by_extension": {extension: {"indexed": 1}}}
    schedule.assert_not_called()


# ---------------------------------------------------------------------------
# One conversion
# ---------------------------------------------------------------------------


def test_refused_document_ends_with_a_reason(db_session, add_document):
    document = add_document("locked.docx", "conversion_queued")
    with _gotenberg(status=400):
        assert convert_corpus_document.run(document.record.id, document.imported.id)["status"] == "failed"

    db_session.refresh(document.imported)
    db_session.refresh(document.intake)
    assert document.imported.state == "conversion_failed"
    assert document.intake.error.startswith("Conversion to PDF was refused")


def test_temporary_error_is_retried_and_ends_after_the_last_attempt(db_session, add_document):
    from app.tasks.convert_to_pdf import TransientConversionError

    document = add_document("busy.docx", "conversion_queued")
    with _gotenberg(status=503), pytest.raises(TransientConversionError):
        convert_corpus_document.run(document.record.id, document.imported.id)
    db_session.refresh(document.imported)
    assert document.imported.state == "conversion_retrying"

    convert_corpus_document.push_request(retries=convert_corpus_document.max_retries)
    try:
        with _gotenberg(status=503), pytest.raises(TransientConversionError):
            convert_corpus_document.run(document.record.id, document.imported.id)
    finally:
        convert_corpus_document.pop_request()
    db_session.refresh(document.imported)
    assert document.imported.state == "conversion_failed"


def test_second_delivery_does_not_convert_again(add_document):
    document = add_document("done.docx", "indexed")
    with _gotenberg() as post:
        assert convert_corpus_document.run(document.record.id, document.imported.id)["status"] == "skipped"
        assert convert_corpus_document.run(document.record.id, 999)["status"] == "skipped"
    post.assert_not_called()


def test_original_removed_while_waiting_is_reported(db_session, add_document):
    document = add_document("gone.docx", "conversion_queued")
    document.path.unlink()
    result = convert_corpus_document.run(document.record.id, document.imported.id)
    assert result["detail"] == "Original corpus file is unavailable"
    db_session.refresh(document.imported)
    assert document.imported.state == "conversion_failed"


def test_document_of_pictures_only_goes_to_ocr_when_that_is_on(db_session, source, add_document, tmp_path):
    source.config = json.dumps({**_CONFIG, "backfill_deferred_ocr_enabled": True})
    db_session.commit()
    document = add_document("photos.docx", "conversion_queued")
    with _gotenberg(_pdf()), patch("app.tasks.process_with_ocr.process_with_ocr.apply_async") as ocr:
        result = convert_corpus_document.run(document.record.id, document.imported.id)

    assert result["status"] == "queued_for_ocr"
    db_session.refresh(document.imported)
    assert document.imported.state == "ocr_queued"
    staged_name, file_id = ocr.call_args.kwargs["args"]
    assert file_id == document.record.id
    assert ocr.call_args.kwargs["kwargs"] == {"index_only": True, "source_task_id": document.imported.task_id}
    assert [item.name for item in (tmp_path / "tmp").iterdir()] == [staged_name]


def test_document_of_pictures_only_is_a_visible_gap_without_ocr(db_session, source, add_document):
    source.config = json.dumps({**_CONFIG, "backfill_deferred_ocr_enabled": False})
    db_session.commit()
    document = add_document("photos.docx", "conversion_queued")
    with _gotenberg(_pdf()):
        result = convert_corpus_document.run(document.record.id, document.imported.id)
    assert result["detail"] == "The converted document has no text and OCR is off"


# ---------------------------------------------------------------------------
# The coordinator
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("switch", ["setting", "gotenberg"])
def test_nothing_is_converted_while_the_pass_is_off(db_session, source, job, add_document, switch):
    document = add_document("report.docx")
    if switch == "setting":
        source.config = json.dumps({**_CONFIG, "backfill_deferred_conversion_enabled": False})
        db_session.commit()
    with (
        patch("app.config.settings.gotenberg_url", "http://gotenberg:3000" if switch == "setting" else ""),
        patch.object(convert_corpus_document, "apply_async") as queue,
    ):
        result, _ = _run_backlog(job)
    queue.assert_not_called()
    db_session.refresh(document.imported)
    assert document.imported.state == "needs_conversion"
    assert (result["status"], result["gaps"]) == ("completed_with_gaps", 1)


def test_setting_is_off_by_default():
    from app.config import Settings

    assert Settings.model_fields["corpus_backfill_deferred_conversion_enabled"].default is False


def test_coordinator_queues_a_bounded_batch(db_session, source, job, add_document):
    source.config = json.dumps({**_CONFIG, "backfill_ocr_batch_size": 2})
    db_session.commit()
    for number in range(4):
        add_document(f"{number}.docx")
    with patch.object(convert_corpus_document, "apply_async") as queue:
        result, _ = _run_backlog(job)
    assert queue.call_count == 2
    assert result["status"] == "running"
    states = corpus.corpus_reconciliation(db_session, source.id)
    assert states["by_extension"] == {".docx": {"conversion_queued": 2, "needs_conversion": 2}}


def test_coordinator_waits_while_the_queue_is_full(job, add_document):
    add_document("report.docx")
    with (
        patch.object(corpus, "_pending_queue_depth", return_value=10_000),
        patch.object(convert_corpus_document, "apply_async") as queue,
    ):
        result, schedule = _run_backlog(job)
    queue.assert_not_called()
    assert result["status"] == "paused"
    schedule.assert_called_once()


def test_publication_error_puts_the_document_back_in_line(db_session, job, add_document):
    document = add_document("report.docx")
    with patch.object(convert_corpus_document, "apply_async", side_effect=OSError("broker down")):
        _run_backlog(job)
    db_session.refresh(document.imported)
    assert document.imported.state == "needs_conversion"


def test_only_the_first_of_two_coordinators_claims_a_document(db_session, add_document):
    document = add_document("report.docx")
    assert corpus._claim_deferred_state(db_session, document.imported, "needs_conversion", "conversion_claimed")
    assert not corpus._claim_deferred_state(db_session, document.imported, "needs_conversion", "conversion_claimed")


@pytest.mark.parametrize("state", ["conversion_claimed", "conversion_queued", "converting", "conversion_retrying"])
def test_abandoned_conversion_is_picked_up_again(db_session, job, add_document, state):
    abandoned = add_document("old.docx", state)
    fresh = add_document("new.docx", state)
    long_ago = datetime.now(timezone.utc) - timedelta(hours=2)
    db_session.query(DocumentIntake).filter(DocumentIntake.id == abandoned.intake.id).update(
        {DocumentIntake.updated_at: long_ago}
    )
    db_session.commit()
    with patch.object(convert_corpus_document, "apply_async") as queue:
        _run_backlog(job)
    queue.assert_called_once_with(args=[abandoned.record.id, abandoned.imported.id], priority=9)
    db_session.refresh(fresh.imported)
    assert fresh.imported.state == state


def test_missing_original_is_a_terminal_gap(db_session, job, add_document):
    document = add_document("gone.docx")
    document.path.unlink()
    result, _ = _run_backlog(job)
    db_session.refresh(document.imported)
    assert document.imported.state == "conversion_failed"
    assert result["status"] == "completed_with_gaps"


def test_office_files_do_not_wait_for_ocr(db_session, job, add_document):
    document = add_document("Report.DOCX", "needs_ocr")
    with patch.object(convert_corpus_document, "apply_async") as queue:
        _run_backlog(job)
    queue.assert_called_once()
    db_session.refresh(document.imported)
    assert document.imported.state == "conversion_queued"


def test_watch_cycle_starts_the_pass_once_for_a_finished_true_up(db_session, source, job, add_document, redis_client):
    add_document("report.docx")
    with patch.object(corpus, "schedule_dropbox_corpus_ocr_backlog") as schedule:
        corpus._ensure_deferred_backlog(db_session, job, source.id, _CONFIG)
        schedule.assert_called_once_with(job.id)
        redis_client.exists.return_value = 1
        corpus._ensure_deferred_backlog(db_session, job, source.id, _CONFIG)
        redis_client.exists.side_effect = OSError("redis down")
        corpus._ensure_deferred_backlog(db_session, job, source.id, _CONFIG)
        schedule.assert_called_once()


def test_watch_cycle_leaves_a_finished_corpus_alone(db_session, source, job, add_document):
    add_document("report.docx", "indexed")
    with patch.object(corpus, "schedule_dropbox_corpus_ocr_backlog") as schedule:
        corpus._ensure_deferred_backlog(db_session, job, source.id, _CONFIG)
    schedule.assert_not_called()


def test_log_cleanup_keeps_the_link_of_unfinished_documents(db_session, add_document):
    from app.tasks.batch_tasks import prune_processing_logs

    add_document("waiting.docx")
    add_document("done.docx", "indexed")
    db_session.add(ProcessingLog(task_id=None, step_name="x", status="success"))
    db_session.commit()
    db_session.query(ProcessingLog).update({ProcessingLog.timestamp: datetime(2020, 1, 1)})
    db_session.commit()
    with patch("app.tasks.batch_tasks.SessionLocal", return_value=nullcontext(db_session)):
        prune_processing_logs.run()
    assert [row.task_id for row in db_session.query(ProcessingLog).all()] == ["task-waiting.docx"]


def test_document_is_found_after_its_log_was_pruned(db_session, add_document):
    document = add_document("Report.docx")
    db_session.query(ProcessingLog).delete()
    db_session.commit()
    assert corpus._deferred_ocr_file_id(db_session, document.imported) == document.record.id

    # Two documents with that name: guessing would link the wrong one.
    db_session.add(
        FileRecord(
            owner_id=_OWNER,
            filehash="other",
            original_filename="Report.docx",
            local_filename="",
            file_size=1,
            is_duplicate=False,
        )
    )
    db_session.commit()
    assert corpus._deferred_ocr_file_id(db_session, document.imported) is None


# ---------------------------------------------------------------------------
# API
# ---------------------------------------------------------------------------


def test_status_counts_documents_by_state_and_extension(client, job, add_document):
    add_document("a.docx", "conversion_failed")
    add_document("b.docx", "indexed")
    add_document("c.txt", "indexed")
    body = client.get(f"/api/dropbox-imports/{job.id}").json()
    assert body["documents"] == {
        "by_state": {"conversion_failed": 1, "indexed": 2},
        "by_extension": {".docx": {"conversion_failed": 1, "indexed": 1}, ".txt": {"indexed": 1}},
    }


def test_failed_conversions_can_be_tried_again(client, db_session, job, add_document):
    document = add_document("a.docx", "conversion_failed")
    with patch.object(corpus, "schedule_dropbox_corpus_ocr_backlog") as schedule:
        response = client.post(f"/api/dropbox-imports/{job.id}/retry-conversions")
    assert (response.status_code, response.json()["queued_for_retry"]) == (202, 1)
    schedule.assert_called_once_with(job.id)
    db_session.refresh(document.imported)
    assert document.imported.state == "needs_conversion"


def test_retry_is_refused_while_the_pass_is_off(client, db_session, source, job, add_document):
    document = add_document("a.docx", "conversion_failed")
    source.config = json.dumps({**_CONFIG, "backfill_deferred_conversion_enabled": False})
    db_session.commit()
    assert client.post(f"/api/dropbox-imports/{job.id}/retry-conversions").status_code == 409
    db_session.refresh(document.imported)
    assert document.imported.state == "conversion_failed"


@pytest.mark.parametrize(("caller", "status"), [(_OWNER, 200), ("other@example.com", 404)])
def test_import_belongs_to_its_owner(client, db_session, job, add_document, caller, status):
    document = add_document("a.docx", "conversion_failed")
    with (
        patch("app.api.dropbox_imports.get_current_owner_id", return_value=caller),
        patch.object(corpus, "schedule_dropbox_corpus_ocr_backlog"),
    ):
        assert client.get(f"/api/dropbox-imports/{job.id}").status_code == status
        retry = client.post(f"/api/dropbox-imports/{job.id}/retry-conversions")
    assert retry.status_code == (202 if status == 200 else 404)
    db_session.refresh(document.imported)
    assert document.imported.state == ("needs_conversion" if status == 200 else "conversion_failed")
