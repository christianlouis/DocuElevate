"""The list of PDFs that still wait for a password, and the retry of the saved passwords on it."""

from pathlib import Path
from unittest.mock import Mock, patch

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.config import settings
from app.models import FileProcessingStep, FileRecord
from tests.test_pdf_passwords import vault  # noqa: F401
from tests.test_pdf_unlock import BATCH, SECRET, _record

pytestmark = pytest.mark.integration
LOCKED = "/api/pdf-passwords/locked"


def _ids(client: TestClient) -> list[int]:
    response = client.get(LOCKED)
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    return [row["id"] for row in response.json()]


def test_only_the_callers_locked_pdfs_are_listed(client: TestClient, db_session: Session) -> None:
    first = _record(db_session, "one.pdf")
    second = _record(db_session, "two.pdf")
    foreign = _record(db_session, "foreign.pdf", owner="bob")
    other = _record(db_session, "other.pdf")
    db_session.query(FileProcessingStep).filter_by(file_id=other.id).update({"error_message": "Timed out"})
    db_session.commit()
    first_id, second_id, foreign_id = first.id, second.id, foreign.id
    assert set(_ids(client)) == {first_id, second_id}
    assert set(client.get(LOCKED).json()[0]) == {"id", "name", "file_size", "created_at"}
    with patch("app.auth.get_current_user", lambda request: {"sub": "bob"}):
        assert _ids(client) == [foreign_id]


def test_other_failures_do_not_push_a_locked_pdf_off_the_list(
    client: TestClient, db_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    locked = _record(db_session, "old.pdf")
    for number in range(3):
        newer = _record(db_session, f"newer-{number}.pdf")
        db_session.query(FileProcessingStep).filter_by(file_id=newer.id).update({"error_message": "Timed out"})
    db_session.commit()
    monkeypatch.setattr("app.utils.attention.FAILED_LIST_LIMIT", 1)
    assert _ids(client) == [locked.id]


def test_a_password_added_later_opens_the_waiting_pdfs(client: TestClient, db_session: Session) -> None:
    fits = _record(db_session, "fits.pdf")
    stays = _record(db_session, "stays.pdf", password="different")  # noqa: S106
    fits_id, stays_id = fits.id, stays.id
    assert client.post("/api/pdf-passwords", json={"label": "Bank", "password": SECRET}).status_code == 201
    with patch("app.tasks.process_document.process_document.apply_async", return_value=Mock(id="task")) as queued:
        result = client.post(BATCH, json={"try_saved": True, "file_ids": _ids(client)})
    assert result.json() == {"unlocked": [fits_id], "wrong_password": [stays_id], "errors": []}
    queued.assert_called_once()
    # The step still says "failed" until the worker starts, but the PDF no longer waits for a password.
    assert _ids(client) == [stays_id]
    db_session.expire_all()
    assert Path(db_session.get(FileRecord, fits_id).original_file_path).name.endswith(".unlocked.pdf")


def test_single_user_mode_lists_locked_pdfs(
    client: TestClient, db_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    record = _record(db_session, "single.pdf")
    monkeypatch.setattr(settings, "multi_user_enabled", False)
    monkeypatch.setattr("app.auth.get_current_user", lambda request: None)
    assert _ids(client) == [record.id]


@pytest.mark.parametrize(
    "language,title,action",
    [
        ("en", "Locked PDFs", "Try saved passwords again ({count})"),
        ("de", "Gesperrte PDFs", "Gespeicherte Passwörter erneut versuchen ({count})"),
    ],
)
def test_page_offers_the_retry(client: TestClient, language: str, title: str, action: str) -> None:
    html = client.get("/account/pdf-passwords", headers={"Accept-Language": language}).text
    assert title in html and action in html
    assert 'x-data="pdfLocked()"' in html and '@click="retryLocked()"' in html
