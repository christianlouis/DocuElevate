"""A complete rescan becomes a new version of the replaced Paperless document (#1736).

The answers are recorded from a live Paperless-ngx 3.6.3 (2026-12-22), shortened to the fields we read.
"""

import hashlib
from unittest.mock import patch

import pytest
import requests

from app.models import FileDestinationLink, FileRecord
from app.tasks.upload_to_user_integration import _upload_paperless
from app.utils.paperless_versions import rescan_target

HOST = "https://paperless.example.com"
CONTENT = b"%PDF-1.4 complete"
SHA = hashlib.sha256(CONTENT).hexdigest()


class Paperless:
    """A stand-in for the server that keeps documents and their versions."""

    def __init__(self, *, versions: bool = True, version_status: int = 200, slow: bool = False) -> None:
        self.document: dict | None = {"id": 7, "tags": [3], "title": "old"}
        if versions:
            self.document["versions"] = [{"id": 7, "checksum": "old", "is_root": True}]
        self.version_status, self.slow = version_status, slow
        self.new_documents = 0
        self.labels: list[str] = []

    def answer(self, status: int, body: object) -> requests.Response:
        import json

        response = requests.Response()
        response.status_code, response._content = status, json.dumps(body).encode()
        return response

    def get(self, url: str, params: dict | None = None, **_kwargs) -> requests.Response:
        if url == f"{HOST}/api/documents/7/":
            return self.answer(200, self.document) if self.document else self.answer(404, {})
        if url == f"{HOST}/api/tasks/":
            # The task of a version names the version, not the document that holds it.
            related = 8 if params["task_id"] == "version" else 9
            return self.answer(200, {"results": [{"status": "success", "related_document_ids": [related]}]})
        return self.answer(200, {"results": []})

    def post(self, url: str, data: dict | None = None, **_kwargs) -> requests.Response:
        if url.endswith("/post_document/"):
            self.new_documents += 1
            return self.answer(200, "new")
        assert url == f"{HOST}/api/documents/7/update_version/"
        if self.version_status != 200:
            return self.answer(self.version_status, {})
        self.labels.append(data["version_label"])
        self.document["versions"].insert(0, {"id": 8, "checksum": SHA, "is_root": False})
        if self.slow:
            raise requests.exceptions.ReadTimeout
        return self.answer(200, "version")

    def patch(self, url: str, json: dict | None = None, **_kwargs) -> requests.Response:
        assert url == f"{HOST}/api/documents/7/"
        self.document.update(json)
        return self.answer(200, self.document)


def _file(db, owner: str, **kwargs) -> FileRecord:
    record = FileRecord(filehash=owner, original_filename="a.pdf", local_filename="a.pdf", file_size=1, owner_id=owner)
    for key, value in kwargs.items():
        setattr(record, key, value)
    db.add(record)
    db.flush()
    return record


@pytest.fixture
def scans(db_session):
    """The complete scan of Anna, which replaced a scan delivered to her Paperless document 7."""
    new = _file(db_session, "anna")
    old = _file(db_session, "anna", superseded_by_id=new.id)
    db_session.add(
        FileDestinationLink(file_id=old.id, destination="user_integration_4", url=f"{HOST}/documents/7/details")
    )
    db_session.commit()
    with patch("app.utils.paperless_versions.SessionLocal", return_value=db_session), patch.object(db_session, "close"):
        yield new.id, old.id


def _deliver(server: Paperless, tmp_path, file_id: int, integration_id: int = 4) -> dict:
    pdf = tmp_path / "2026-12-22 Brief.pdf"
    pdf.write_bytes(CONTENT)
    with (
        patch("requests.get", server.get),
        patch("requests.post", server.post),
        patch("requests.patch", server.patch),
        patch("time.sleep"),
    ):
        return _upload_paperless(
            str(pdf), {"url": HOST}, {"api_token": "t"}, "task", file_id=file_id, integration_id=integration_id
        )


def test_rescan_becomes_a_version_and_a_retry_adds_no_second_one(scans, tmp_path):
    server = Paperless()
    for _attempt in range(2):
        result = _deliver(server, tmp_path, scans[0])
        assert result["paperless_document_id"] == 7
        assert "new version" in result["note"]
    assert (server.labels, server.new_documents) == (["Rescan"], 0)
    assert server.document["title"] != "old"
    assert server.document["tags"] == [3]


def test_a_lost_answer_does_not_send_the_version_again(scans, tmp_path):
    server = Paperless(slow=True)
    assert _deliver(server, tmp_path, scans[0])["paperless_document_id"] == 7
    assert (len(server.labels), server.new_documents) == (1, 0)


@pytest.mark.parametrize(
    "server",
    [Paperless(versions=False), Paperless(version_status=403), Paperless(version_status=404), Paperless()],
    ids=["paperless-2", "no-right", "no-route", "document-gone"],
)
def test_falls_back_to_a_new_document(scans, tmp_path, server, request):
    if "document-gone" in request.node.name:
        server.document = None
    result = _deliver(server, tmp_path, scans[0])
    assert (result["paperless_document_id"], server.new_documents, server.labels) == (9, 1, [])
    assert "new document" in result["note"]


def test_other_errors_are_retried_and_never_make_a_second_document(scans, tmp_path):
    server = Paperless(version_status=500)
    with pytest.raises(requests.exceptions.HTTPError):
        _deliver(server, tmp_path, scans[0])
    assert server.new_documents == 0


def test_only_the_same_owner_destination_and_host_count(scans, db_session):
    new_id, old_id = scans
    assert rescan_target(new_id, 4, HOST) == (7, "Rescan")
    assert rescan_target(new_id, 5, HOST) is None
    assert rescan_target(new_id, 4, "https://other.example.com") is None
    assert rescan_target(old_id, 4, HOST) is None
    assert rescan_target(None, 4, HOST) is None

    db_session.get(FileRecord, old_id).owner_id = "ben"
    db_session.commit()
    assert rescan_target(new_id, 4, HOST) is None
