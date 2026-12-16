"""Tests for the split-proposal review page and its API (#1355)."""

from __future__ import annotations

import json
import shutil
from pathlib import Path
from unittest.mock import patch

import pytest

from app.config import settings
from app.models import DocumentSplitProposal, FileRecord, TribeMembership
from app.utils.tribe_scope import ensure_document_scope

_ROOT = Path(__file__).resolve().parents[1]
_TEMPLATE = _ROOT / "frontend/templates/files/splits.html"

PARTS = json.dumps(
    {
        "parts": [
            {"start_page": 0, "end_page": 1, "pages": 2},
            {"start_page": 2, "end_page": 2, "pages": 1},
        ]
    }
)


def _as(user_id: str):
    return patch(
        "starlette.requests.Request.session",
        new_callable=lambda: property(lambda self: {"user": {"preferred_username": user_id}}),
    )


@pytest.fixture
def multi_user():
    with patch.object(settings, "multi_user_enabled", True):
        yield


@pytest.fixture
def scope(db_session):
    """Alice owns the Tribe; Bob is a plain member, Carol a Tribe admin."""
    tenant_id, tribe_id = ensure_document_scope(db_session, "alice")
    db_session.add_all(
        [
            TribeMembership(tenant_id=tenant_id, tribe_id=tribe_id, user_id="bob", role="member"),
            TribeMembership(tenant_id=tenant_id, tribe_id=tribe_id, user_id="carol", role="admin"),
        ]
    )
    db_session.commit()
    return tenant_id, tribe_id


def _file(db, scope, name: str, *, private: bool = False, status: str = "proposed", path: str | None = None):
    tenant_id, tribe_id = scope
    record = FileRecord(
        filehash=f"hash-{name}",
        original_filename=f"{name}.pdf",
        local_filename=path or f"/tmp/{name}.pdf",
        file_size=1,
        mime_type="application/pdf",
        owner_id="alice",
        tenant_id=tenant_id,
        tribe_id=tribe_id,
        is_private=private,
    )
    db.add(record)
    db.commit()
    db.add(
        DocumentSplitProposal(
            file_id=record.id, status=status, part_count=2, page_count=3, detector_version=2, parts=PARTS
        )
    )
    db.commit()
    return record


@pytest.mark.integration
class TestSplitReviewApi:
    def test_owner_sees_own_proposals_with_one_based_parts(self, client, db_session, scope, multi_user):
        record = _file(db_session, scope, "stack")
        _file(db_session, scope, "plain", status="single")

        with _as("alice"):
            data = client.get("/api/document-splits").json()

        assert data["total"] == 1
        assert data["counts"]["open"] == 1
        item = data["items"][0]
        assert item["file_id"] == record.id
        assert item["parts"] == [{"start": 1, "end": 2}, {"start": 3, "end": 3}]
        assert item["can_review"] is True

    def test_member_sees_shared_file_but_cannot_judge(self, client, db_session, scope, multi_user):
        record = _file(db_session, scope, "shared")

        with _as("bob"):
            data = client.get("/api/document-splits").json()
            response = client.post(f"/api/document-splits/{record.id}/review", json={"review": "correct"})

        assert data["items"][0]["can_review"] is False
        assert response.status_code == 403

    def test_tribe_admin_can_judge_shared_file(self, client, db_session, scope, multi_user):
        record = _file(db_session, scope, "shared")

        with _as("carol"):
            response = client.post(f"/api/document-splits/{record.id}/review", json={"review": "wrong"})
            data = client.get("/api/document-splits", params={"review": "wrong"}).json()

        assert response.status_code == 200, response.text
        row = db_session.query(DocumentSplitProposal).filter_by(file_id=record.id).one()
        assert row.review == "wrong"
        assert row.reviewed_by == "carol"
        assert row.reviewed_at is not None
        assert [item["file_id"] for item in data["items"]] == [record.id]
        assert data["counts"]["wrong"] == 1
        assert data["counts"]["open"] == 0

    def test_tribe_admin_never_sees_private_file(self, client, db_session, scope, multi_user):
        record = _file(db_session, scope, "private", private=True)

        with _as("carol"):
            data = client.get("/api/document-splits").json()
            response = client.post(f"/api/document-splits/{record.id}/review", json={"review": "correct"})

        assert data["total"] == 0
        assert response.status_code == 404

    def test_stranger_sees_nothing(self, client, db_session, scope, multi_user):
        record = _file(db_session, scope, "stack")

        with _as("mallory"):
            data = client.get("/api/document-splits").json()
            response = client.post(f"/api/document-splits/{record.id}/review", json={"review": "correct"})

        assert data["total"] == 0
        assert response.status_code == 404

    def test_review_can_be_reset(self, client, db_session, scope, multi_user):
        record = _file(db_session, scope, "stack")

        with _as("alice"):
            client.post(f"/api/document-splits/{record.id}/review", json={"review": "later"})
            response = client.post(f"/api/document-splits/{record.id}/review", json={"review": None})

        assert response.status_code == 200
        row = db_session.query(DocumentSplitProposal).filter_by(file_id=record.id).one()
        assert row.review is None and row.reviewed_by is None

    def test_invalid_verdict_is_rejected(self, client, db_session, scope, multi_user):
        record = _file(db_session, scope, "stack")
        with _as("alice"):
            response = client.post(f"/api/document-splits/{record.id}/review", json={"review": "maybe"})
        assert response.status_code == 422

    def test_status_filter(self, client, db_session, scope, multi_user):
        _file(db_session, scope, "clear")
        unsure = _file(db_session, scope, "unsure", status="needs_review")

        with _as("alice"):
            data = client.get("/api/document-splits", params={"status": "needs_review"}).json()

        assert [item["file_id"] for item in data["items"]] == [unsure.id]


@pytest.mark.integration
class TestPageThumbnail:
    def test_thumbnail_renders_png(self, client, db_session, scope, multi_user, tmp_path):
        record = _file(db_session, scope, "stack", path=str(tmp_path / "stack.pdf"))
        with (
            patch("app.api.document_splits.source_pdf_path", return_value=str(tmp_path / "stack.pdf")),
            patch("app.api.document_splits._render_thumbnail", return_value=b"\x89PNG fake") as render,
            _as("alice"),
        ):
            response = client.get(f"/api/files/{record.id}/pages/2/thumbnail?width=120")

        assert response.status_code == 200
        assert response.headers["content-type"] == "image/png"
        assert response.headers["cache-control"].startswith("private")
        assert render.call_args.args[1:] == (2, 120)

    def test_thumbnail_respects_owner_filter(self, client, db_session, scope, multi_user):
        record = _file(db_session, scope, "private", private=True)
        with patch("app.api.document_splits._render_thumbnail") as render, _as("carol"):
            response = client.get(f"/api/files/{record.id}/pages/1/thumbnail")
        assert response.status_code == 404
        render.assert_not_called()

    def test_thumbnail_rejects_page_zero_and_huge_width(self, client, db_session, scope, multi_user):
        record = _file(db_session, scope, "stack")
        with _as("alice"):
            assert client.get(f"/api/files/{record.id}/pages/0/thumbnail").status_code == 404
            assert client.get(f"/api/files/{record.id}/pages/1/thumbnail?width=5000").status_code == 422

    @pytest.mark.skipif(shutil.which("pdftoppm") is None, reason="pdftoppm not installed")
    def test_render_thumbnail_with_real_pdf(self, tmp_path):
        from fpdf import FPDF

        from app.api.document_splits import _render_thumbnail

        pdf = FPDF()
        for text in ("one", "two"):
            pdf.add_page()
            pdf.set_font("Helvetica", size=12)
            pdf.cell(0, 10, text)
        path = tmp_path / "two.pdf"
        pdf.output(str(path))

        image = _render_thumbnail(str(path), 2, 100)
        assert image is not None and image.startswith(b"\x89PNG")
        assert _render_thumbnail(str(path), 9, 100) is None


@pytest.mark.integration
class TestSplitReviewPage:
    def test_page_renders_under_documents(self, client):
        response = client.get("/files/splits")
        assert response.status_code == 200
        assert "/api/document-splits" in response.text

    def test_files_page_links_to_open_proposals(self, client, db_session, scope):
        _file(db_session, scope, "stack")
        response = client.get("/files")
        assert response.status_code == 200
        assert 'href="/files/splits"' in response.text


@pytest.mark.unit
def test_template_binds_server_values_as_text():
    template = _TEMPLATE.read_text(encoding="utf-8")
    assert "innerHTML" not in template
    assert 'x-text="item.filename' in template


@pytest.mark.unit
def test_split_copy_is_complete_in_english_and_german():
    import re

    keys = set(re.findall(r'["\'](splits\.[a-z0-9_]+)["\']', _TEMPLATE.read_text(encoding="utf-8")))
    keys.add("files.split_review_link")
    for locale in ("en", "de"):
        translations = json.loads((_ROOT / f"frontend/translations/{locale}.json").read_text(encoding="utf-8"))
        assert not sorted(keys - translations.keys()), locale


@pytest.mark.unit
class TestThumbnailCache:
    def test_second_request_comes_from_disk_cache(self, tmp_path):
        from app.api import document_splits

        pdf = tmp_path / "scan.pdf"
        pdf.write_bytes(b"%PDF-1.4 fake")
        with (
            patch.object(settings, "workdir", str(tmp_path)),
            patch.object(document_splits, "_render_thumbnail", return_value=b"\x89PNG one") as render,
        ):
            first = document_splits._cached_thumbnail(7, str(pdf), 1, 160)
            second = document_splits._cached_thumbnail(7, str(pdf), 1, 160)

        assert first == second == b"\x89PNG one"
        assert render.call_count == 1
        assert list((tmp_path / "tmp" / "split-thumbs" / "7").glob("*.png"))

    def test_failed_render_is_not_cached(self, tmp_path):
        from app.api import document_splits

        pdf = tmp_path / "scan.pdf"
        pdf.write_bytes(b"%PDF-1.4 fake")
        with (
            patch.object(settings, "workdir", str(tmp_path)),
            patch.object(document_splits, "_render_thumbnail", return_value=None) as render,
        ):
            assert document_splits._cached_thumbnail(7, str(pdf), 1, 160) is None
            assert document_splits._cached_thumbnail(7, str(pdf), 1, 160) is None
        assert render.call_count == 2


@pytest.mark.integration
def test_thumbnail_releases_db_session_before_rendering(client, db_session, scope, multi_user, tmp_path):
    record = _file(db_session, scope, "stack", path=str(tmp_path / "stack.pdf"))
    closed = []
    original_close = db_session.close

    def tracking_close():
        closed.append(True)
        original_close()

    def render(*_args):
        assert closed, "database session must be closed before rendering"
        return b"\x89PNG"

    with (
        patch.object(db_session, "close", tracking_close),
        patch("app.api.document_splits.source_pdf_path", return_value=str(tmp_path / "stack.pdf")),
        patch("app.api.document_splits._cached_thumbnail", side_effect=render),
        _as("alice"),
    ):
        response = client.get(f"/api/files/{record.id}/pages/1/thumbnail")
    assert response.status_code == 200


@pytest.mark.unit
def test_template_throttles_thumbnail_loading():
    template = _TEMPLATE.read_text(encoding="utf-8")
    assert "MAX_PARALLEL_THUMBS = 3" in template
    assert ':src="thumb(' not in template
