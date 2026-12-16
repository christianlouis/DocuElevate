"""Level choices across the document summary, confidence review and failed work list."""

import json

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.config import settings
from app.models import DocumentReviewItem, FileProcessingStep, FileRecord, TribeMembership, UserProfile
from app.utils.encryption import encrypt_value

pytestmark = pytest.mark.integration


@pytest.fixture
def document(db_session: Session, monkeypatch: pytest.MonkeyPatch) -> FileRecord:
    """Make one synthetic document visible on all three pages."""
    monkeypatch.setattr(settings, "multi_user_enabled", True)
    monkeypatch.setattr("app.auth.get_current_user", lambda request: {"sub": "owner"})
    levels = [{"key": key, "model": f"private-alias-{key}"} for key in ("standard", "gruendlich", "maximal")]
    monkeypatch.setattr(settings, "ai_quality_levels", json.dumps(levels))
    file = FileRecord(
        filehash="quality",
        original_filename="scan.pdf",
        local_filename="test.pdf",
        file_size=20,
        owner_id="owner",
        tenant_id="test",
        tribe_id="documents",
        ai_quality_level="gruendlich",
    )
    db_session.add(TribeMembership(user_id="owner", tenant_id="test", tribe_id="documents"))
    db_session.add(file)
    db_session.flush()
    db_session.add(DocumentReviewItem(file_id=file.id, reason="Low confidence", confidence_score=12))
    db_session.add(
        FileProcessingStep(file_id=file.id, step_name="check_text", status="failure", error_message="Transient")
    )
    db_session.commit()
    return file


def _pages(client: TestClient, file: FileRecord) -> list[str]:
    pages = []
    for path in (f"/files/{file.id}", "/attention/review", "/attention/failed"):
        response = client.get(path)
        assert response.status_code == 200 and "scan.pdf" in response.text
        assert "private-alias" not in response.text and "synthetic-key" not in response.text
        pages.append(response.text)
    return pages


def test_current_and_next_levels(client: TestClient, document: FileRecord) -> None:
    """The three actions use level keys and localized labels only."""
    pages = _pages(client, document)
    assert "Recognised with: Thorough" in pages[0]
    for page in pages:
        assert "Process again (Thorough)" in page and 'data-quality-level="gruendlich"' in page
        assert "Process more thoroughly (Maximum)" in page and 'data-quality-level="maximal"' in page
        assert "difficult scans" in page and 'data-quality-level="standard"' not in page


def test_top_level_has_no_step_up(client: TestClient, db_session: Session, document: FileRecord) -> None:
    """A group consisting only of top-level documents cannot step up either."""
    document.ai_quality_level = "maximal"
    db_session.commit()
    for page in _pages(client, document):
        assert "Process again (Maximum)" in page
        assert "Process more thoroughly" not in page and "retryAll(true)" not in page


@pytest.mark.parametrize("own_key", [False, True])
def test_own_key_and_ai_opt_out(client: TestClient, db_session: Session, document: FileRecord, own_key: bool) -> None:
    """Own keys retain a plain retry. Opted-out documents have neither retry action."""
    profile = UserProfile(user_id="owner", ai_processing_enabled=own_key)
    if own_key:
        profile.ai_byok_provider = "openai"
        profile.ai_byok_model = "private-alias-user"
        profile.ai_byok_api_key = encrypt_value("synthetic-key")
    db_session.add(profile)
    db_session.commit()
    for page in _pages(client, document):
        assert "data-quality-level" not in page and "retryAll(true)" not in page
        assert ("Your own AI key is used." in page) is own_key
        assert ("Process again" in page) is own_key
