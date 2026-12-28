"""The page /admin/queue says where each document is, without showing other people's documents."""

from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest
from fastapi import Request
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.config import settings
from app.models import FileProcessingStep, FileRecord, IntegrationDirection, UserIntegration
from app.utils.document_progress import PHASES, build_progress
from app.utils.tribe_scope import ensure_document_scope

NOW = datetime(2026, 12, 27, 21, 0, tzinfo=timezone.utc)
_ADMIN = {"sub": "alice", "id": "alice", "email": "alice@example.com", "is_admin": True}


def _document(
    db: Session, name: str, steps: dict[str, str], *, owner: str = "alice", minutes: int = 5, error: str = "", **values
) -> FileRecord:
    """Store a document whose steps last moved ``minutes`` before ``NOW``."""
    tenant, tribe = ensure_document_scope(db, owner)
    moment = NOW - timedelta(minutes=minutes)
    record = FileRecord(
        filehash=name,
        original_filename=name,
        local_filename="test.pdf",
        owner_id=owner,
        tenant_id=tenant,
        tribe_id=tribe,
        file_size=1,
        **{"created_at": moment, **values},
    )
    db.add(record)
    db.flush()
    for step, status in steps.items():
        db.add(
            FileProcessingStep(
                file_id=record.id,
                step_name=step,
                status=status,
                started_at=moment if status == "in_progress" else None,
                updated_at=moment,
                error_message=error if status == "failure" else None,
            )
        )
    db.commit()
    return record


@pytest.fixture
def signed_in(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make Alice, an administrator, the signed-in user of a multi-user installation."""
    monkeypatch.setattr(settings, "multi_user_enabled", True)
    monkeypatch.setattr("app.auth.get_current_user", lambda request: _ADMIN)


def _progress(db: Session, search: str | None = None) -> dict:
    return build_progress(db, Request({"type": "http", "headers": [], "session": {}}), "alice", search, now=NOW)


def _rows(progress: dict, key: str) -> list[dict]:
    return next(section["rows"] for section in progress["sections"] if section["key"] == key)


_DONE = {"check_text": "success", "send_to_user_destinations": "success"}


@pytest.mark.usefixtures("signed_in")
class TestSections:
    def test_running_step_is_named_by_the_stage_people_know(self, db_session: Session) -> None:
        _document(
            db_session,
            "scan.pdf",
            {"check_text": "success", "process_with_ocr": "in_progress", "run_ocr_providers": "in_progress"},
        )
        (row,) = _rows(_progress(db_session), "working")
        assert (row["stage"], row["running"], row["minutes"]) == ("process_with_ocr", True, 5)
        assert PHASES[row["phase"] - 1] == "text"
        assert row["can_restart"] is False

    def test_waiting_document_names_the_next_stage_not_leftover_bookkeeping(self, db_session: Session) -> None:
        steps = {
            "create_file_record": "pending",
            "check_for_duplicates": "pending",
            "process_with_ocr": "success",
            "extract_metadata_with_gpt": "pending",
            "embed_metadata_into_pdf": "pending",
        }
        _document(db_session, "wait.pdf", steps)
        (row,) = _rows(_progress(db_session), "working")
        assert (row["stage"], row["running"]) == ("extract_metadata_with_gpt", False)

    @pytest.mark.parametrize(("minutes", "restart"), [(59, False), (61, True)])
    def test_restart_is_offered_after_an_hour_without_movement(
        self, db_session: Session, minutes: int, restart: bool
    ) -> None:
        _document(db_session, "stuck.pdf", {"check_text": "pending"}, minutes=minutes)
        (row,) = _rows(_progress(db_session), "working")
        assert row["can_restart"] is restart

    def test_locked_pdf_asks_for_the_password_and_not_for_a_retry(self, db_session: Session) -> None:
        _document(db_session, "locked.pdf", {"check_text": "failure"}, error="This PDF is password-protected.")
        (row,) = _rows(_progress(db_session), "attention")
        (problem,) = row["problems"]
        assert [(way["key"], way.get("href")) for way in problem["ways"]] == [("password", f"/files/{row['id']}")]

    def test_failed_destination_is_listed_by_its_own_name(self, db_session: Session) -> None:
        place = UserIntegration(
            owner_id="alice",
            direction=IntegrationDirection.DESTINATION,
            integration_type="PAPERLESS",
            name="Archiv",
            is_active=True,
        )
        db_session.add(place)
        db_session.commit()
        step = f"upload_to_user_integration_{place.id}"
        _document(db_session, "bill.pdf", {**_DONE, step: "failure"}, error="Upload to X 'Archiv' failed: no space")
        (row,) = _rows(_progress(db_session), "attention")
        (problem,) = row["problems"]
        assert (problem["place"], problem["kind"], problem["message"]) == ("Archiv", "other", "no space")
        assert [way["key"] for way in problem["ways"]] == ["retry", "skip"]

    def test_old_problem_stays_in_the_work_list_only(self, db_session: Session) -> None:
        _document(db_session, "old.pdf", {"check_text": "failure"}, minutes=60 * 30)
        _document(db_session, "old-done.pdf", _DONE, minutes=60 * 30)
        assert [section["total"] for section in _progress(db_session)["sections"]] == [0, 0, 0]

    def test_many_new_documents_do_not_hide_what_is_stuck(
        self, db_session: Session, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr("app.utils.document_progress.CANDIDATE_LIMIT", 3)
        old = {"created_at": NOW - timedelta(days=90)}
        _document(db_session, "stuck.pdf", {"check_text": "failure"}, error="boom", **old)
        _document(db_session, "running.pdf", {"check_text": "in_progress"}, **old)
        for number in range(4):
            _document(db_session, f"new-{number}.pdf", _DONE, minutes=1)
        attention, working, done = _progress(db_session)["sections"]
        assert [row["name"] for row in attention["rows"] + working["rows"]] == ["stuck.pdf", "running.pdf"]
        assert (done["total"], done["at_least"], attention["at_least"]) == (1, True, False)

    def test_finished_duplicate_and_split_documents(self, db_session: Session) -> None:
        first = _document(db_session, "first.pdf", _DONE, minutes=60 * 30)
        _document(db_session, "again.pdf", {}, is_duplicate=True, duplicate_of_id=first.id)
        stack = _document(db_session, "stack.pdf", {"send_to_all_destinations": "skipped"})
        _document(db_session, "part.pdf", _DONE, split_parent_id=stack.id)
        rows = {row["name"]: row for row in _rows(_progress(db_session), "done")}
        assert rows["again.pdf"]["duplicate_of"] == first.id
        assert rows["stack.pdf"]["parts"] == 1


@pytest.mark.usefixtures("signed_in")
class TestPrivacy:
    def test_admin_sees_a_number_but_no_names_of_other_accounts(self, db_session: Session) -> None:
        other = _document(db_session, "secret.pdf", {"check_text": "in_progress"}, owner="bob")
        _document(db_session, "copy.pdf", {}, is_duplicate=True, duplicate_of_id=other.id)
        progress = _progress(db_session)
        assert progress["others"] == 1
        assert _rows(progress, "working") == []
        assert _rows(progress, "done")[0]["duplicate_of"] is None
        assert _progress(db_session, "secret")["found"] == []

    def test_page_hides_other_accounts_documents(self, client: TestClient, db_session: Session) -> None:
        _document(db_session, "secret.pdf", {"check_text": "in_progress"}, owner="bob")
        with patch("app.views.queue.get_current_owner_id", return_value="alice"):
            page = client.get("/admin/queue").text
        assert "secret.pdf" not in page


@pytest.mark.usefixtures("signed_in")
def test_search_finds_old_documents_by_both_names(db_session: Session) -> None:
    _document(db_session, "Info_27.12.pdf", _DONE, minutes=60 * 24 * 90, document_title="Kreditinformationen")
    for term in ("info_27", "kredit", "info kredit"):
        (row,) = _progress(db_session, term)["found"]
        assert (row["name"], row["uploaded_as"]) == ("Kreditinformationen", "Info_27.12.pdf")
    assert _progress(db_session, "nothing")["found"] == []


class TestPage:
    @pytest.fixture(autouse=True)
    def _admin(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr("app.auth.get_current_user", lambda request: _ADMIN)

    def test_list_part_has_the_actions_and_escapes_names(
        self, client: TestClient, db_session: Session, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr("app.tasks.batch_tasks._reprocess_source_path", lambda record: "/there.pdf")
        recent = {"created_at": datetime.now(timezone.utc)}
        locked = _document(db_session, "<b>x</b>.pdf", {"check_text": "failure"}, error="password-protected", **recent)
        broken = _document(db_session, "y.pdf", {"extract_text": "failure"}, error="boom", **recent)
        response = client.get("/admin/queue", params={"part": "list"})
        assert response.status_code == 200
        assert "<html" not in response.text
        assert "&lt;b&gt;x&lt;/b&gt;.pdf" in response.text and "<b>x</b>" not in response.text
        assert f'data-path="/api/files/{broken.id}/reprocess"' in response.text
        assert f'data-path="/api/files/{locked.id}/reprocess"' not in response.text
        assert "Enter password" in response.text

    def test_empty_page_and_empty_search(self, client: TestClient) -> None:
        assert "Nothing in progress" in client.get("/admin/queue").text
        assert "No document with this name has arrived" in client.get("/admin/queue", params={"q": "abc"}).text

    def test_every_stage_and_phase_has_a_text(self) -> None:
        from app.utils.document_progress import _STAGES
        from app.utils.i18n import translate

        for key in [f"file_processing.stage_{stage}" for stage, _ in _STAGES] + [f"progress.phase_{p}" for p in PHASES]:
            assert translate(key, "de") != key
