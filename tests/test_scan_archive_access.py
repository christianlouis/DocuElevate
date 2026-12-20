"""Assigned scan archives remain owner-only even on single-user installations."""

from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.config import settings
from app.models import FileRecord
from app.utils.scan_archive import _prefix


@pytest.mark.parametrize(
    ("owner", "requester", "allowed"),
    [("owner", "owner", True), ("owner", "other", False), ("owner", None, False), (None, None, True)],
)
def test_single_user_archive_assignment(
    client: TestClient,
    db_session: Session,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    owner: str | None,
    requester: str | None,
    allowed: bool,
) -> None:
    """A second login cannot download an assigned scan even if it is an administrator."""
    monkeypatch.setattr(settings, "workdir", str(tmp_path))
    monkeypatch.setattr(settings, "multi_user_enabled", False)
    user = {"sub": requester, "is_admin": True} if requester else None
    monkeypatch.setattr("app.auth.get_current_user", lambda request: user)
    document = FileRecord(
        filehash="synthetic", owner_id=owner, original_filename="test.pdf", local_filename="test.pdf", file_size=20
    )
    db_session.add(document)
    db_session.flush()
    path = tmp_path / "pdfa" / "scan-2u" / f"{_prefix(document)}{'0' * 32}.pdf"
    path.parent.mkdir(parents=True)
    path.write_bytes(b"%PDF-1.7 synthetic")
    document.scan_archive_path = str(path)
    db_session.commit()
    url = f"/api/files/{document.id}/download?version=scan-archive"
    page = client.get(f"/files/{document.id}")
    assert page.status_code == 200 and ((url in page.text) == allowed)
    response = client.get(url)
    assert response.status_code == (200 if allowed else 404)
    assert (response.content == path.read_bytes()) == allowed
