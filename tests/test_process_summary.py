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
