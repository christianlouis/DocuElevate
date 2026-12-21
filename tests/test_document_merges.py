"""Merging single-page scans (#1394): scan, proposals API, apply task and review page."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest
from pypdf import PdfReader, PdfWriter

from app.config import settings
from app.models import DocumentMergeProposal, FileRecord
from app.services import document_merge
from tests.test_page_merge import _letter_pages

_T0 = datetime(2026, 12, 1, 9, 0, 0, tzinfo=timezone.utc)


def _as(user_id: str):
    return patch(
        "starlette.requests.Request.session",
        new_callable=lambda: property(lambda self: {"user": {"preferred_username": user_id}}),
    )


@pytest.fixture
def multi_user():
    with patch.object(settings, "multi_user_enabled", True):
        yield


def _pdf(path, label: str) -> str:
    writer = PdfWriter()
    writer.add_blank_page(width=200, height=200)
    writer.add_metadata({"/Title": label})
    with open(path, "wb") as fh:
        writer.write(fh)
    return str(path)


def _file(db, tmp_path, name: str, text: str, minute: int, owner: str = "alice", private: bool = False):
    record = FileRecord(
        filehash=f"hash-{name}",
        original_filename=f"{name}.pdf",
        local_filename=_pdf(tmp_path / f"{name}.pdf", name),
        file_size=1,
        mime_type="application/pdf",
        owner_id=owner,
        is_private=private,
        ocr_text=text,
        page_completeness_detail=json.dumps({"page_count": 1}),
        created_at=_T0 + timedelta(minutes=minute),
    )
    db.add(record)
    db.commit()
    return record


def _letter(db, tmp_path, owner: str = "alice", private: bool = False) -> list[FileRecord]:
    return [
        _file(db, tmp_path, f"{owner}-p{i + 1}", text, i, owner=owner, private=private)
        for i, text in enumerate(_letter_pages())
    ]


def _snapshot(db) -> list[tuple]:
    return [
        (r.id, r.owner_id, r.is_private, r.filehash, r.local_filename, r.superseded_by_id)
        for r in db.query(FileRecord).order_by(FileRecord.id)
    ]


@pytest.mark.integration
class TestScan:
    def test_three_numbered_pages_are_proposed_in_page_order(self, db_session, tmp_path):
        pages = _letter(db_session, tmp_path)

        result = document_merge.scan(db_session, "alice", dry_run=True)

        assert result["candidates"] == 3
        assert [p["file_ids"] for p in result["proposals"]] == [[p.id for p in pages]]

    def test_dry_run_changes_no_file_and_stores_nothing(self, db_session, tmp_path):
        _letter(db_session, tmp_path)
        before = _snapshot(db_session)

        document_merge.scan(db_session, "alice", dry_run=True)

        assert _snapshot(db_session) == before
        assert db_session.query(DocumentMergeProposal).count() == 0

    def test_stored_scan_keeps_one_proposal_per_set_of_files(self, db_session, tmp_path):
        _letter(db_session, tmp_path)
        before = _snapshot(db_session)

        first = document_merge.scan(db_session, "alice", dry_run=False)
        second = document_merge.scan(db_session, "alice", dry_run=False)

        assert first["stored"] == 1
        assert second["stored"] == 0 and second["proposals"] == []
        assert _snapshot(db_session) == before

    def test_other_owners_files_and_multi_page_files_are_not_candidates(self, db_session, tmp_path):
        _letter(db_session, tmp_path, owner="bob")
        record = _file(db_session, tmp_path, "long", _letter_pages()[0], 0)
        record.page_completeness_detail = json.dumps({"page_count": 4})
        db_session.commit()

        assert document_merge.scan(db_session, "alice", dry_run=True)["candidates"] == 0

    def test_private_and_shared_pages_are_not_merged(self, db_session, tmp_path):
        texts = _letter_pages()
        _file(db_session, tmp_path, "a", texts[0], 0)
        _file(db_session, tmp_path, "b", texts[1], 1, private=True)
        _file(db_session, tmp_path, "c", texts[2], 2)

        assert document_merge.scan(db_session, "alice", dry_run=True)["proposals"] == []


@pytest.mark.integration
class TestApi:
    def test_owner_scans_lists_and_applies_once(self, client, db_session, tmp_path, multi_user):
        pages = _letter(db_session, tmp_path)
        with _as("alice"), patch("app.tasks.document_merge.apply_document_merge.delay") as delay:
            dry = client.post("/api/document-merges/scan", json={"dry_run": True}).json()
            stored = client.post("/api/document-merges/scan", json={"dry_run": False}).json()
            listing = client.get("/api/document-merges").json()
            proposal_id = listing["items"][0]["id"]
            first = client.post(f"/api/document-merges/{proposal_id}/apply")
            second = client.post(f"/api/document-merges/{proposal_id}/apply")

        assert dry["stored"] == 0 and len(dry["proposals"]) == 1
        assert stored["stored"] == 1
        assert [f["id"] for f in listing["items"][0]["files"]] == [p.id for p in pages]
        assert first.status_code == 202 and second.status_code == 202
        delay.assert_called_once_with(proposal_id)

    def test_second_user_cannot_see_apply_or_reject(self, client, db_session, tmp_path, multi_user):
        _letter(db_session, tmp_path)
        document_merge.scan(db_session, "alice", dry_run=False)
        proposal_id = db_session.query(DocumentMergeProposal.id).scalar()

        with _as("bob"), patch("app.tasks.document_merge.apply_document_merge.delay") as delay:
            listing = client.get("/api/document-merges").json()
            applied = client.post(f"/api/document-merges/{proposal_id}/apply")
            rejected = client.post(f"/api/document-merges/{proposal_id}/reject")
            scanned = client.post("/api/document-merges/scan", json={"dry_run": True}).json()

        assert listing["total"] == 0
        assert applied.status_code == 404 and rejected.status_code == 404
        assert scanned["candidates"] == 0
        delay.assert_not_called()

    def test_rejected_proposal_cannot_be_applied(self, client, db_session, tmp_path, multi_user):
        _letter(db_session, tmp_path)
        document_merge.scan(db_session, "alice", dry_run=False)
        proposal_id = db_session.query(DocumentMergeProposal.id).scalar()

        with _as("alice"), patch("app.tasks.document_merge.apply_document_merge.delay") as delay:
            rejected = client.post(f"/api/document-merges/{proposal_id}/reject")
            applied = client.post(f"/api/document-merges/{proposal_id}/apply")

        assert rejected.json()["status"] == "rejected"
        assert applied.status_code == 409
        delay.assert_not_called()

    def test_review_page_renders(self, client, multi_user):
        with _as("alice"):
            response = client.get("/files/merges")
        assert response.status_code == 200
        assert "mergeReview" in response.text


@pytest.mark.integration
class TestApply:
    def _proposal(self, db, tmp_path, private: bool = False) -> tuple[DocumentMergeProposal, list[FileRecord]]:
        pages = _letter(db, tmp_path, private=private)
        document_merge.scan(db, "alice", dry_run=False)
        row = db.query(DocumentMergeProposal).one()
        row.status = "applying"
        db.commit()
        return row, pages

    def test_writes_one_pdf_in_page_order_and_hands_it_to_the_intake(self, db_session, tmp_path):
        from app.tasks.document_merge import apply_document_merge

        row, pages = self._proposal(db_session, tmp_path)
        before = _snapshot(db_session)
        with (
            patch.object(settings, "workdir", str(tmp_path)),
            patch("app.tasks.document_merge.SessionLocal", return_value=db_session),
            patch.object(db_session, "close"),
            patch("app.tasks.process_document.process_document.delay") as intake,
        ):
            first = apply_document_merge.run(row.id)
            second = apply_document_merge.run(row.id)

        db_session.refresh(row)
        assert first["status"] == "applied" and second["status"] == "applied"
        intake.assert_called_once()
        path = intake.call_args.args[0]
        reader = PdfReader(path)
        assert len(reader.pages) == 3
        assert row.merged_filehash and row.merged_path == path
        assert intake.call_args.kwargs["owner_id"] == "alice"
        assert _snapshot(db_session) == before

    def test_merged_file_is_linked_and_keeps_privacy(self, db_session, tmp_path):
        row, _pages = self._proposal(db_session, tmp_path, private=True)
        row.status = "applied"
        row.merged_filehash = "merged-hash"
        db_session.add(
            FileRecord(
                filehash="merged-hash",
                original_filename="merged.pdf",
                local_filename="/tmp/merged.pdf",
                file_size=1,
                owner_id="alice",
                is_private=False,
            )
        )
        db_session.commit()

        record = document_merge.link_merged_file(db_session, row)

        assert record is not None and row.merged_file_id == record.id
        assert record.is_private is True
