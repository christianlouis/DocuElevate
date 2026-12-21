"""Import of a Paperless-ngx archive (#1708), with a mocked Paperless API."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.config import settings
from app.models import FileRecord, PaperlessImportJob, PaperlessImportObject, UserIntegration
from app.services import paperless_import
from app.utils.encryption import encrypt_value

pytestmark = pytest.mark.integration

HOST = "https://paperless.example.com"
PDF = b"%PDF-1.4 original"
ARCHIVE = b"%PDF-1.4 archive with text layer"


def _docs(n: int) -> list[dict[str, Any]]:
    return [
        {
            "id": i,
            "title": f"Invoice {i}",
            "content": f"Text of invoice {i}",
            "correspondent": 7,
            "document_type": 3,
            "tags": [1, 2],
            "created": f"2024-01-{i:02d}T00:00:00+01:00",
            "original_file_name": f"invoice-{i}.pdf",
            "archived_file_name": f"invoice-{i}.pdf",
        }
        for i in range(1, n + 1)
    ]


class FakePaperless:
    """Answers the endpoints the importer uses; counts downloads."""

    def __init__(self, docs: list[dict[str, Any]], page_size: int = 2, fail_page: int | None = None) -> None:
        self.docs = docs
        self.page_size = page_size
        self.fail_page = fail_page
        self.downloads: list[tuple[int, bool]] = []

    def get(self, url: str, headers=None, params=None, timeout=None, allow_redirects=True, stream=False):
        assert allow_redirects is False
        assert headers["Authorization"] == "Token secret-token"
        params = params or {}
        resp = MagicMock()
        resp.status_code = 200
        resp.__enter__ = lambda s: s
        resp.__exit__ = lambda s, *a: None
        path = url[len(HOST) :]
        if path == "/api/documents/":
            page = int(params["page"])
            if page == self.fail_page:
                resp.status_code = 502
                return resp
            start = (page - 1) * self.page_size
            chunk = self.docs[start : start + self.page_size]
            more = start + self.page_size < len(self.docs)
            resp.json.return_value = {"count": len(self.docs), "next": "x" if more else None, "results": chunk}
        elif path.startswith("/api/correspondents/"):
            resp.json.return_value = {"results": [{"id": 7, "name": "Stadtwerke"}], "next": None}
        elif path.startswith("/api/document_types/"):
            resp.json.return_value = {"results": [{"id": 3, "name": "Invoice"}], "next": None}
        elif path.startswith("/api/tags/"):
            resp.json.return_value = {"results": [{"id": 1, "name": "Energy"}, {"id": 2, "name": "2024"}], "next": None}
        elif path.endswith("/download/"):
            doc_id = int(path.split("/")[3])
            original = bool(params and params.get("original"))
            self.downloads.append((doc_id, original))
            body = (PDF if original else ARCHIVE) + str(doc_id).encode()
            resp.iter_content.return_value = [body]
        else:  # pragma: no cover - unexpected call
            raise AssertionError(url)
        return resp


@pytest.fixture
def setup(db_session: Session, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> dict[str, int]:
    monkeypatch.setattr(settings, "workdir", str(tmp_path))
    monkeypatch.setattr(settings, "multi_user_enabled", True)
    monkeypatch.setattr("app.utils.meilisearch_client.index_document", lambda *a, **k: True)
    ids = {}
    for owner in ("alice", "bob"):
        integration = UserIntegration(
            owner_id=owner,
            name=f"{owner} paperless",
            direction="DESTINATION",
            integration_type="PAPERLESS",
            config=json.dumps({"host": HOST}),
            credentials=encrypt_value(json.dumps({"api_token": "secret-token"})),
        )
        db_session.add(integration)
        db_session.flush()
        ids[owner] = integration.id
    db_session.commit()
    return ids


@pytest.fixture
def public_host(monkeypatch):
    monkeypatch.setattr("app.services.paperless_import.find_blocked_integration_host", lambda t, c: None)


def _job(db: Session, integration_id: int, owner: str = "alice", **kw) -> PaperlessImportJob:
    job = PaperlessImportJob(
        id=f"job-{owner}-{kw.get('dry_run', False)}", owner_id=owner, integration_id=integration_id, **kw
    )
    db.add(job)
    db.commit()
    return job


def test_dry_run_counts_without_writing(db_session: Session, setup, public_host):
    fake = FakePaperless(_docs(5))
    job = _job(db_session, setup["alice"], dry_run=True)
    with patch("app.services.paperless_import.requests.get", side_effect=fake.get):
        assert paperless_import.run_job(db_session, job) is True
    assert job.state == "done"
    assert job.total == 5
    sample = json.loads(job.sample)
    assert sample[0] == {
        "paperless_id": 1,
        "title": "Invoice 1",
        "correspondent": "Stadtwerke",
        "document_type": "Invoice",
        "tags": ["Energy", "2024"],
        "date": "2024-01-01",
    }
    assert fake.downloads == []
    assert db_session.query(FileRecord).count() == 0


def test_keep_mode_imports_metadata_without_ai_and_is_resumable(db_session: Session, setup, public_host):
    fake = FakePaperless(_docs(5), fail_page=2)
    job = _job(db_session, setup["alice"])
    with (
        patch("app.services.paperless_import.requests.get", side_effect=fake.get),
        patch("app.tasks.extract_metadata_with_gpt.extract_metadata_with_gpt.delay") as ai,
        patch("app.tasks.process_document.process_document.delay") as pipeline,
    ):
        paperless_import.run_job(db_session, job)
        assert job.state == "failed"
        assert job.imported == 2
        assert job.next_page == 2

        fake.fail_page = None
        job.state = "queued"
        db_session.commit()
        assert paperless_import.run_job(db_session, job) is True
    ai.assert_not_called()
    pipeline.assert_not_called()
    assert job.state == "done"
    assert (job.imported, job.skipped, job.failed) == (5, 0, 0)

    records = db_session.query(FileRecord).filter_by(owner_id="alice").order_by(FileRecord.id).all()
    assert len(records) == 5
    first = records[0]
    meta = json.loads(first.ai_metadata)
    assert meta["title"] == "Invoice 1"
    assert meta["correspondent"] == "Stadtwerke"
    assert meta["document_type"] == "Invoice"
    assert meta["tags"] == ["Energy", "2024"]
    assert meta["date"] == "2024-01-01"
    assert first.ocr_text == "Text of invoice 1"
    assert Path(first.original_file_path).read_bytes() == PDF + b"1"
    assert Path(first.processed_file_path).read_bytes() == ARCHIVE + b"1"

    # A second run with a fresh job downloads nothing again.
    fake.downloads.clear()
    again = PaperlessImportJob(id="job-again", owner_id="alice", integration_id=setup["alice"])
    db_session.add(again)
    db_session.commit()
    with patch("app.services.paperless_import.requests.get", side_effect=fake.get):
        paperless_import.run_job(db_session, again)
    assert (again.imported, again.skipped) == (0, 5)
    assert fake.downloads == []
    assert db_session.query(FileRecord).count() == 5


def test_pipeline_mode_hands_originals_to_processing(db_session: Session, setup, public_host):
    fake = FakePaperless(_docs(2))
    job = _job(db_session, setup["alice"], mode="pipeline")
    with (
        patch("app.services.paperless_import.requests.get", side_effect=fake.get),
        patch("app.tasks.process_document.process_document.delay") as pipeline,
    ):
        paperless_import.run_job(db_session, job)
    assert pipeline.call_count == 2
    assert pipeline.call_args.kwargs["owner_id"] == "alice"
    assert db_session.query(PaperlessImportObject).count() == 2


def test_blocked_host_is_refused_in_the_worker(db_session: Session, setup, monkeypatch):
    monkeypatch.setattr(
        "app.services.paperless_import.find_blocked_integration_host", lambda t, c: "paperless.example.com"
    )
    job = _job(db_session, setup["alice"])
    with patch("app.services.paperless_import.requests.get") as get:
        paperless_import.run_job(db_session, job)
    get.assert_not_called()
    assert job.state == "failed"
    assert "may not reach" in job.error


def _as(monkeypatch, user: str) -> None:
    monkeypatch.setattr("app.auth.get_current_user", lambda request: {"sub": user})


def test_api_only_uses_own_connections_and_jobs(client: TestClient, db_session: Session, setup, monkeypatch):
    _as(monkeypatch, "alice")
    with patch("app.api.paperless_imports._queue") as queue:
        assert client.get("/api/paperless-imports/sources").json() == [
            {"id": setup["alice"], "name": "alice paperless"}
        ]
        created = client.post("/api/paperless-imports", json={"integration_id": setup["alice"]})
        assert created.status_code == 202
        assert created.json()["dry_run"] is True
        assert client.post("/api/paperless-imports", json={"integration_id": setup["bob"]}).status_code == 404
    queue.assert_called_once()
    job_id = created.json()["id"]

    _as(monkeypatch, "bob")
    assert client.get(f"/api/paperless-imports/{job_id}").status_code == 404
    assert client.post(f"/api/paperless-imports/{job_id}/cancel").status_code == 404
    assert client.get("/api/paperless-imports").json() == []


def test_imported_documents_belong_only_to_the_importer(db_session: Session, setup, public_host):
    fake = FakePaperless(_docs(1))
    job = _job(db_session, setup["bob"], owner="bob")
    with patch("app.services.paperless_import.requests.get", side_effect=fake.get):
        paperless_import.run_job(db_session, job)
    assert [r.owner_id for r in db_session.query(FileRecord).all()] == ["bob"]


def test_page_renders(client: TestClient, monkeypatch):
    _as(monkeypatch, "alice")
    page = client.get("/setup/paperless-import")
    assert page.status_code == 200
    assert "Import from Paperless-ngx" in page.text


def test_import_stops_when_the_plan_limit_is_reached(db_session: Session, setup, public_host, monkeypatch):
    from app.utils import subscription

    def refuse(*args, **kwargs):
        raise subscription.QuotaExceeded("limit", "monthly", 1, 1)

    monkeypatch.setattr(subscription, "check_upload_allowed", refuse)
    fake = FakePaperless(_docs(3))
    job = _job(db_session, setup["alice"])
    with patch("app.services.paperless_import.requests.get", side_effect=fake.get):
        paperless_import.run_job(db_session, job)
    assert job.state == "failed"
    assert "limit" in job.error
    assert fake.downloads == []
    assert db_session.query(FileRecord).count() == 0
