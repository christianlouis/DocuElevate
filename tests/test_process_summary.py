"""Finished documents must not stay on pending on the processing page."""


def _summary(main_queued: int = 3, uploads_queued: int = 0, failure: int = 0) -> dict:
    return {
        "main": {"queued": main_queued, "in_progress": 0, "success": 7, "failure": failure, "skipped": 1},
        "uploads": {"queued": uploads_queued, "in_progress": 0, "success": 9, "failure": 0, "skipped": 0},
        "total_main_steps": 11,
        "total_upload_tasks": 9,
    }


def test_finished_document_does_not_stay_pending() -> None:
    from app.views.files import _settle_finished_summary

    summary = _summary()
    _settle_finished_summary(summary, True)
    assert summary["main"]["queued"] == 0
    assert summary["main"]["success"] == 10


def test_unfinished_or_failed_summary_is_left_alone() -> None:
    from app.views.files import _settle_finished_summary

    for summary, exists in ((_summary(uploads_queued=2), True), (_summary(failure=1), True), (_summary(), False)):
        before = summary["main"]["queued"]
        _settle_finished_summary(summary, exists)
        assert summary["main"]["queued"] == before
    _settle_finished_summary(None, True)


def test_document_without_destinations_is_finished_once_dispatched() -> None:
    from app.views.files import _settle_finished_summary

    summary = _summary()
    summary["uploads"]["success"] = 0
    _settle_finished_summary(summary, True)
    assert summary["main"]["queued"] == 3
    _settle_finished_summary(summary, True, dispatched=True)
    assert summary["main"]["queued"] == 0


def test_first_document_page_reports_ready_without_destinations(client, db_session, tmp_path) -> None:
    """A plain PDF never records the early steps; the wizard's last page must still come to an end."""
    from app.models import FileProcessingStep, FileRecord

    done = tmp_path / "done.pdf"
    done.write_bytes(b"%PDF-1.4")
    record = FileRecord(
        filehash="first",
        original_filename="brief.pdf",
        local_filename=str(done),
        processed_file_path=str(done),
        file_size=8,
        mime_type="application/pdf",
    )
    db_session.add(record)
    db_session.commit()
    for name in ("create_file_record", "check_for_duplicates"):
        db_session.add(FileProcessingStep(file_id=record.id, step_name=name, status="pending"))
    last = FileProcessingStep(file_id=record.id, step_name="send_to_all_destinations", status="in_progress")
    db_session.add(last)
    db_session.commit()

    url = f"/files/{record.id}/process?onboarding=first-document"
    assert 'data-onboarding-state="processing"' in client.get(url).text
    last.status = "success"
    db_session.commit()
    assert 'data-onboarding-state="finished"' in client.get(url).text
