"""Incomplete scans and complete rescans that replace them (#1399)."""

import json
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.config import settings
from app.models import FileProcessingStep, FileRecord, Tenant
from app.utils.file_queries import apply_status_filter
from app.utils.page_completeness import (
    COMPLETE,
    INCOMPLETE,
    UNKNOWN,
    check_completeness,
    find_superseded,
    mark_superseded,
    rescan_match,
    rescan_report,
    restore_superseded,
    store_completeness,
)
from app.utils.tribe_scope import ensure_personal_scope, personal_tribe_id

BODY = (
    "Sehr geehrter Herr Krakau, wir bestätigen den Eingang Ihrer Unterlagen zur Kfz-Versicherung "
    "Vertragsnummer 4711. Der Beitrag für das kommende Jahr beträgt 412 Euro und wird zum Monatsersten "
    "eingezogen. Bitte prüfen Sie die beigefügte Übersicht der versicherten Fahrzeuge und Fahrer. "
)


def page(n: int, total: int, extra: str = "") -> str:
    return f"{BODY} {extra} Abschnitt {n} Inhalt der Seite\nSeite {n} von {total}"


class TestCheckCompleteness:
    def test_no_numbering_is_unknown(self):
        assert check_completeness([BODY, BODY]).status == UNKNOWN

    def test_all_pages_present(self):
        result = check_completeness([page(1, 3), page(2, 3), page(3, 3)])
        assert (result.status, result.missing_pages) == (COMPLETE, 0)

    def test_ends_early(self):
        result = check_completeness([page(1, 3), page(2, 3)])
        assert result.status == INCOMPLETE
        assert result.missing_pages == 1
        assert result.reasons == ["ends_at_page_2_of_3"]

    def test_page_number_jumps(self):
        result = check_completeness([page(1, 3), page(3, 3)])
        assert result.status == INCOMPLETE
        assert result.reasons == ["has_2_of_3_pages"]

    def test_first_page_missing(self):
        result = check_completeness([page(2, 2)])
        assert result.status == INCOMPLETE
        assert result.reasons[0] == "starts_at_page_2_of_2"

    def test_unread_number_does_not_make_it_incomplete(self):
        # Page 2 has no readable number, but the page is there.
        assert check_completeness([page(1, 3), BODY, page(3, 3)]).status == COMPLETE

    def test_first_page_without_number(self):
        assert check_completeness([BODY, page(2, 2)]).status == COMPLETE

    def test_blank_back_sides_are_not_pages(self):
        result = check_completeness([page(1, 3), "", page(2, 3), " "])
        assert result.status == INCOMPLETE

    def test_stack_of_letters_judged_one_by_one(self):
        complete = [page(1, 2, "A"), page(2, 2, "A"), page(1, 3, "B"), page(2, 3, "B"), page(3, 3, "B")]
        assert check_completeness(complete).status == COMPLETE
        missing = [page(1, 2, "A"), page(2, 2, "A"), page(1, 3, "B"), page(3, 3, "B")]
        result = check_completeness(missing)
        assert (result.status, result.missing_pages, len(result.runs)) == (INCOMPLETE, 1, 2)

    def test_english_numbering(self):
        texts = [f"{BODY}\nPage 1 of 2"]
        assert check_completeness(texts).status == INCOMPLETE

    def test_implausible_totals_are_ignored(self):
        assert check_completeness([f"{BODY}\nSeite 1 von 400"]).status == UNKNOWN


def _record(db: Session, owner: str = "christian", pages: list[str] | None = None, **meta) -> FileRecord:
    metadata = {"absender": "HUK-Coburg", "filename": "2026-12-01_Beitrag.pdf", **meta}
    if db.get(Tenant, "default") is None:
        db.add(Tenant(id="default", name="Default tenant"))
        db.flush()
    ensure_personal_scope(db, owner)
    record = FileRecord(
        tenant_id="default",
        tribe_id=personal_tribe_id(owner),
        is_private=False,
        filehash=f"h{datetime.now().timestamp()}",
        original_filename="scan.pdf",
        local_filename="scan.pdf",
        file_size=10,
        owner_id=owner,
        ai_metadata=json.dumps(metadata),
        ocr_text="\n".join(pages or []),
    )
    if pages is not None:
        store_completeness(record, check_completeness(pages))
    db.add(record)
    db.commit()
    return record


@pytest.fixture
def pair(db_session: Session) -> tuple[FileRecord, FileRecord]:
    old = _record(db_session, pages=[page(1, 3), page(2, 3)])
    new = _record(db_session, pages=[page(1, 3), page(2, 3), page(3, 3)])
    return old, new


class TestRescanMatch:
    def test_complete_rescan_supersedes_incomplete_scan(self, db_session, pair):
        old, new = pair
        reason = rescan_match(old, new)
        assert reason is not None
        assert reason["same_sender"] and reason["same_date"]
        assert [m[0].id for m in find_superseded(db_session, new)] == [old.id]

    def test_other_owner_never_matches(self, db_session, pair):
        old, _ = pair
        foreign = _record(db_session, owner="julia", pages=[page(1, 3), page(2, 3), page(3, 3)])
        assert rescan_match(old, foreign) is None
        assert find_superseded(db_session, foreign) == []

    def test_different_sender_or_date(self, db_session, pair):
        old, _ = pair
        other_sender = _record(db_session, pages=[page(1, 3), page(2, 3), page(3, 3)], absender="ADAC")
        other_date = _record(db_session, pages=[page(1, 3), page(2, 3), page(3, 3)], filename="2026-11-01_B.pdf")
        assert rescan_match(old, other_sender) is None
        assert rescan_match(old, other_date) is None

    def test_different_text(self, db_session, pair):
        old, _ = pair
        other = _record(
            db_session, pages=[f"Ganz anderer Brief über Wasser, Strom und Gas {i}\nSeite {i} von 3" for i in (1, 2, 3)]
        )
        assert rescan_match(old, other) is None

    def test_complete_file_is_never_superseded(self, db_session):
        complete = _record(db_session, pages=[page(1, 2), page(2, 2)])
        again = _record(db_session, pages=[page(1, 2), page(2, 2)])
        assert rescan_match(complete, again) is None

    def test_old_files_outside_the_window(self, db_session, pair):
        old, new = pair
        old.created_at = datetime.now(timezone.utc) - timedelta(days=200)
        db_session.commit()
        assert find_superseded(db_session, new) == []


class TestSupersedeAndRestore:
    def test_mark_and_restore_touch_search_but_delete_nothing(self, db_session, pair):
        old, new = pair
        with (
            patch("app.utils.meilisearch_client.delete_document") as delete,
            patch("app.utils.meilisearch_client.index_document") as index,
        ):
            mark_superseded(db_session, old, new, {"same_sender": True})
            db_session.commit()
            delete.assert_called_once_with(old.id)
            assert old.superseded_by_id == new.id and old.superseded_at is not None
            assert db_session.get(FileRecord, old.id) is not None

            restore_superseded(db_session, old)
            db_session.commit()
            index.assert_called_once()
            assert old.superseded_by_id is None

    def test_superseded_files_leave_lists_and_have_their_own(self, db_session, pair):
        old, new = pair
        old.superseded_by_id = new.id
        db_session.commit()
        base = db_session.query(FileRecord)
        assert old.id not in {r.id for r in apply_status_filter(base, db_session, None)}
        assert [r.id for r in apply_status_filter(base, db_session, "superseded")] == [old.id]
        assert old.id not in {r.id for r in apply_status_filter(base, db_session, "incomplete")}

    def test_incomplete_filter(self, db_session, pair):
        old, new = pair
        ids = {r.id for r in apply_status_filter(db_session.query(FileRecord), db_session, "incomplete")}
        assert ids == {old.id}


class TestReport:
    def test_report_changes_nothing(self, db_session, pair):
        old, new = pair
        unchecked = _record(db_session)
        before = [(r.id, r.page_completeness, r.superseded_by_id) for r in db_session.query(FileRecord)]
        report = rescan_report(db_session, "christian", lambda record: [page(1, 2)])
        db_session.rollback()
        after = [(r.id, r.page_completeness, r.superseded_by_id) for r in db_session.query(FileRecord)]
        assert before == after
        assert report["counts"][INCOMPLETE] == 2  # the old scan and the unchecked one (read via callback)
        assert {i["file_id"] for i in report["incomplete"]} == {old.id, unchecked.id}
        assert report["superseded_pairs"][0]["old_file_id"] == old.id
        assert report["superseded_pairs"][0]["new_file_id"] == new.id

    def test_unreadable_files_are_counted(self, db_session):
        _record(db_session)
        report = rescan_report(db_session, "christian", lambda record: None)
        assert report["counts"]["not_readable"] == 1


class TestTask:
    def test_marks_and_supersedes_when_switched_on(self, db_session, pair, monkeypatch, tmp_path):
        from app import database
        from app.tasks import page_completeness as task

        monkeypatch.setattr(task, "SessionLocal", database.SessionLocal)
        old, _ = pair
        new = _record(db_session)
        monkeypatch.setattr(settings, "rescan_supersede_enabled", True)
        monkeypatch.setattr(task, "pdf_path", lambda record: "/x.pdf")
        monkeypatch.setattr(task, "extract_page_texts", lambda path: [page(1, 3), page(2, 3), page(3, 3)])
        new.ocr_text = "\n".join([page(1, 3), page(2, 3), page(3, 3)])
        db_session.commit()
        with patch("app.utils.meilisearch_client.delete_document"):
            result = task.check_page_completeness.run(new.id)
        assert result["status"] == COMPLETE
        assert result["superseded"] == [old.id]
        db_session.expire_all()
        assert db_session.get(FileRecord, old.id).superseded_by_id == new.id

    def test_switch_off_only_marks(self, db_session, pair, monkeypatch):
        from app import database
        from app.tasks import page_completeness as task

        monkeypatch.setattr(task, "SessionLocal", database.SessionLocal)
        old, _ = pair
        new = _record(db_session, pages=[page(1, 3), page(2, 3), page(3, 3)])
        monkeypatch.setattr(settings, "rescan_supersede_enabled", False)
        monkeypatch.setattr(task, "pdf_path", lambda record: "/x.pdf")
        monkeypatch.setattr(task, "extract_page_texts", lambda path: [page(1, 3), page(2, 3), page(3, 3)])
        assert task.check_page_completeness.run(new.id)["superseded"] == []
        db_session.expire_all()
        assert db_session.get(FileRecord, old.id).superseded_by_id is None

    def test_broken_pdf_is_skipped(self, db_session, monkeypatch):
        from pypdf.errors import PdfStreamError

        from app import database
        from app.tasks import page_completeness as task

        monkeypatch.setattr(task, "SessionLocal", database.SessionLocal)
        record = _record(db_session)
        monkeypatch.setattr(task, "pdf_path", lambda record: "/x.pdf")

        def broken(path):
            raise PdfStreamError("Stream has ended unexpectedly")

        monkeypatch.setattr(task, "extract_page_texts", broken)
        result = task.check_page_completeness.run(record.id)
        assert result == {"status": "skipped", "detail": "unreadable_pdf:PdfStreamError"}

    def test_disabled_check(self, monkeypatch):
        from app.tasks import page_completeness as task

        monkeypatch.setattr(settings, "page_completeness_check_enabled", False)
        assert task.check_page_completeness.run(1) == {"status": "disabled"}

    def test_pdf_path_stays_in_workdir(self, monkeypatch, tmp_path):
        from app.tasks.page_completeness import pdf_path

        inside = tmp_path / "processed" / "a.pdf"
        inside.parent.mkdir()
        inside.write_bytes(b"%PDF")
        outside = tmp_path.parent / "elsewhere.pdf"
        monkeypatch.setattr(settings, "workdir", str(tmp_path))
        assert pdf_path(FileRecord(processed_file_path=str(inside))) == str(inside.resolve())
        assert pdf_path(FileRecord(processed_file_path=str(outside))) is None
        assert pdf_path(FileRecord(processed_file_path=str(tmp_path / "a.txt"))) is None


@pytest.mark.integration
class TestApi:
    @pytest.fixture(autouse=True)
    def _multi_user(self, monkeypatch):
        monkeypatch.setattr(settings, "multi_user_enabled", True)
        monkeypatch.setattr("app.utils.start_page.cache_get", lambda key: None)

    def _as(self, monkeypatch, user: str) -> None:
        monkeypatch.setattr("app.auth.get_current_user", lambda request: {"sub": user, "preferred_username": user})

    def test_owner_restores_and_other_user_cannot(self, client: TestClient, db_session, pair, monkeypatch):
        old, new = pair
        old.superseded_by_id = new.id
        db_session.commit()
        self._as(monkeypatch, "julia")
        assert client.post(f"/api/files/{old.id}/restore-superseded").status_code == 404
        self._as(monkeypatch, "christian")
        with patch("app.utils.meilisearch_client.index_document"):
            response = client.post(f"/api/files/{old.id}/restore-superseded")
        assert response.status_code == 200
        db_session.expire_all()
        assert db_session.get(FileRecord, old.id).superseded_by_id is None
        assert client.post(f"/api/files/{old.id}/restore-superseded").status_code == 409

    def test_list_hides_superseded_and_offers_filters(self, client: TestClient, db_session, pair, monkeypatch):
        old, new = pair
        old.superseded_by_id = new.id
        db_session.commit()
        self._as(monkeypatch, "christian")
        ids = [f["id"] for f in client.get("/api/files").json()["files"]]
        assert old.id not in ids and new.id in ids
        listed = client.get("/api/files", params={"status": "superseded"}).json()["files"]
        assert [(f["id"], f["superseded_by_id"]) for f in listed] == [(old.id, new.id)]
        self._as(monkeypatch, "julia")
        assert client.get("/api/files", params={"status": "superseded"}).json()["files"] == []

    def test_superseded_file_is_not_redelivered(self, client: TestClient, db_session, pair, monkeypatch):
        old, new = pair
        old.superseded_by_id = new.id
        db_session.add(FileProcessingStep(file_id=old.id, step_name="upload_to_dropbox", status="failure"))
        db_session.commit()
        self._as(monkeypatch, "christian")
        response = client.post(
            f"/api/files/{old.id}/redeliver", json={"destination": "upload_to_dropbox", "mode": "as_is"}
        )
        assert response.status_code == 409
        bulk = client.post("/api/files/bulk-redeliver", json={"file_ids": [old.id]})
        assert bulk.status_code == 200
        assert bulk.json().get("queued") in ([], 0, None)

    def test_summary_page_shows_notices(self, client: TestClient, db_session, pair, monkeypatch):
        old, new = pair
        self._as(monkeypatch, "christian")
        text = client.get(f"/files/{old.id}").text
        assert "Pages seem to be missing" in text and "1 missing page" in text
        old.superseded_by_id = new.id
        db_session.commit()
        text = client.get(f"/files/{old.id}").text
        assert "Replaced by a rescan" in text and f'href="/files/{new.id}"' in text
