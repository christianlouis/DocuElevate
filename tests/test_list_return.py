"""Verify the document pages expose working return links even without JavaScript."""

from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.models import FileRecord


def test_list_return_links(client: TestClient, db_session: Session) -> None:
    """Load the script on the list and all four file pages, with a plain /files fallback."""
    file = FileRecord(filehash="sample", original_filename="sample.pdf", local_filename="sample.pdf", file_size=100)
    db_session.add(file)
    db_session.commit()
    script = '<script src="/static/js/list-return.js" defer></script>'
    assert script in client.get("/files?status=failed&page=3").text

    for suffix in ("", "/detail", "/process", "/annotations"):
        response = client.get(f"/files/{file.id}{suffix}")
        assert response.status_code == 200
        assert script in response.text
        assert '<a href="/files" data-list-return="Back to the list"' in response.text
        assert "<span>Back to documents</span>" in response.text
