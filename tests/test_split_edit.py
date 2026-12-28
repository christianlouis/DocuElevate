"""Tests for changing, recalculating and applying a split proposal by hand (#1355)."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest
from pypdf import PdfReader
from sqlalchemy.orm import sessionmaker

from app.config import settings
from app.models import DocumentSplitProposal, FileRecord, TribeMembership
from app.utils.split_edit import (
    InvalidParts,
    check_ranges,
    is_protected,
    load_data,
    ranges_of,
    recalc_pending,
    set_person_parts,
)
from app.utils.tribe_scope import ensure_document_scope


def _json(ranges, **extra) -> str:
    return json.dumps({"parts": [{"start_page": a, "end_page": b} for a, b in ranges], **extra})


def _as(user_id: str):
    return patch(
        "starlette.requests.Request.session",
        new_callable=lambda: property(lambda self: {"user": {"preferred_username": user_id}}),
    )


def _body(*parts) -> dict:
    return {"parts": [{"start": a, "end": b} for a, b in parts]}


@pytest.fixture
def multi_user():
    with patch.object(settings, "multi_user_enabled", True):
        yield


@pytest.fixture
def scan(db_session, tmp_path):
    """Alice's six-page scan: pages 1-2, 4 and 5-6 are parts, page 3 is a separator sheet."""
    from fpdf import FPDF

    tenant_id, tribe_id = ensure_document_scope(db_session, "alice")
    for user_id, role in (("bob", "member"), ("carol", "admin")):
        db_session.add(TribeMembership(tenant_id=tenant_id, tribe_id=tribe_id, user_id=user_id, role=role))
    path = tmp_path / "stack.pdf"
    pdf = FPDF()
    pdf.set_font("Helvetica", size=12)
    for number in range(1, 7):
        pdf.add_page()
        pdf.cell(0, 10, f"Page number {number}")
    pdf.output(str(path))
    record = FileRecord(
        filehash="stack",
        original_filename="stack.pdf",
        local_filename=str(path),
        original_file_path=str(path),
        file_size=1,
        mime_type="application/pdf",
        owner_id="alice",
        tenant_id=tenant_id,
        tribe_id=tribe_id,
    )
    db_session.add(record)
    db_session.commit()
    db_session.add(
        DocumentSplitProposal(
            file_id=record.id,
            status="needs_review",
            page_count=6,
            part_count=3,
            confidence=0.5,
            detector_version=2,
            parts=_json([(0, 1), (3, 3), (4, 5)], decided_by="ai"),
        )
    )
    db_session.commit()
    return record


@pytest.fixture
def worker(db_session, tmp_path):
    """Let the tasks use the test database and a temporary workdir; collect the queued documents."""
    session = sessionmaker(bind=db_session.get_bind())
    with (
        patch("app.tasks.split_on_ingest.SessionLocal", session),
        patch("app.tasks.document_split.SessionLocal", session),
        patch("app.tasks.split_on_ingest.log_task_progress"),
        patch.object(settings, "workdir", str(tmp_path)),
        patch("app.tasks.process_document.process_document.delay") as process,
    ):
        yield process


def _row(db_session, record) -> DocumentSplitProposal:
    db_session.expire_all()
    return db_session.query(DocumentSplitProposal).filter_by(file_id=record.id).one()


@pytest.mark.unit
class TestDivision:
    @pytest.mark.parametrize(
        ("ranges", "reason"),
        [
            ([], "no_parts"),
            ([(0, 2), (2, 5)], "bad_range"),
            ([(3, 5), (0, 2)], "bad_range"),
            ([(0, 6)], "bad_range"),
            ([(0, 1), (4, 5)], "page_missing"),
        ],
    )
    def test_bad_divisions_are_refused(self, ranges, reason):
        with pytest.raises(InvalidParts, match=reason):
            check_ranges(ranges, 6, {2})

    @pytest.mark.parametrize(
        ("ranges", "dropped", "reason"),
        [
            ([(0, 2), (3, 5)], {3, 4, 5}, "empty_part"),
            ([(0, 2), (3, 5)], {6}, "bad_page"),
            ([(0, 1), (4, 5)], {2}, "page_missing"),
        ],
    )
    def test_bad_dropped_pages_are_refused(self, ranges, dropped, reason):
        with pytest.raises(InvalidParts, match=reason):
            check_ranges(ranges, 6, set(), dropped)

    def test_dropped_pages_may_lie_inside_or_outside_a_part(self):
        check_ranges([(0, 2), (4, 5)], 6, set(), {1, 3})

    def test_left_out_page_stays_droppable_after_it_was_joined(self):
        row = DocumentSplitProposal(status="needs_review", page_count=4, parts=_json([(0, 1), (3, 3)]))
        set_person_parts(row, [(0, 3)])
        assert row.part_count == 1
        set_person_parts(row, [(0, 1), (3, 3)])
        assert ranges_of(load_data(row)) == [(0, 1), (3, 3)]
        assert row.status == "proposed"
        assert is_protected(row)

    def test_a_lost_recalculation_can_be_repeated(self):
        now = datetime.now(timezone.utc)
        assert recalc_pending({"recalc": {"requested_at": now.isoformat()}})
        assert not recalc_pending({"recalc": {"requested_at": (now - timedelta(hours=1)).isoformat()}})
        assert not recalc_pending({"recalc": {"requested_at": now.isoformat(), "outcome": "same"}})


@pytest.mark.integration
class TestEditApi:
    def test_cut_and_join_are_stored(self, client, db_session, scan, multi_user):
        with _as("alice"):
            response = client.put(f"/api/document-splits/{scan.id}/parts", json=_body((1, 1), (2, 2), (4, 6)))
        assert response.status_code == 200, response.text
        item = response.json()
        assert item["parts"] == _body((1, 1), (2, 2), (4, 6))["parts"]
        assert item["edited"] is True and item["droppable"] == [3] and item["part_count"] == 3
        assert db_session.query(FileRecord).count() == 1

    def test_a_page_can_be_thrown_away_and_taken_back(self, client, db_session, scan, multi_user):
        url, parts = f"/api/document-splits/{scan.id}/parts", _body((1, 2), (4, 4), (5, 6))
        with _as("alice"):
            assert client.get(url.removesuffix("/parts")).json()["dropped"] == []
            item = client.put(url, json={**parts, "dropped": [6]}).json()
            assert item["dropped"] == [6] and item["parts"] == parts["parts"]
            for bad in ([4], [7], [0]):
                assert client.put(url, json={**parts, "dropped": bad}).status_code == 422
            assert load_data(_row(db_session, scan))["dropped"] == [5]
            assert client.put(url, json=parts).json()["dropped"] == []

    def test_no_page_can_get_lost(self, client, db_session, scan, multi_user):
        with _as("alice"):
            response = client.put(f"/api/document-splits/{scan.id}/parts", json=_body((1, 2), (5, 6)))
        assert response.status_code == 422
        assert ranges_of(load_data(_row(db_session, scan))) == [(0, 1), (3, 3), (4, 5)]

    @pytest.mark.parametrize(("user", "edit", "apply"), [("bob", 403, 403), ("mallory", 404, 404), ("carol", 200, 403)])
    def test_other_people(self, client, scan, multi_user, user, edit, apply):
        with _as(user), patch("app.tasks.split_on_ingest.split_incoming_document.delay") as split:
            assert client.put(f"/api/document-splits/{scan.id}/parts", json=_body((1, 6))).status_code == edit
            assert client.get(f"/api/document-splits/{scan.id}").status_code == edit
            assert client.post(f"/api/document-splits/{scan.id}/apply", json=_body((1, 3), (4, 6))).status_code == apply
        split.assert_not_called()

    def test_stranger_and_member_cannot_recalculate(self, client, scan, multi_user):
        with patch("app.api.document_splits.recalculate_split_proposal.delay") as queue:
            for user, code in (("bob", 403), ("mallory", 404)):
                with _as(user):
                    assert client.post(f"/api/document-splits/{scan.id}/recalculate", json={}).status_code == code
        queue.assert_not_called()

    def test_private_scan_is_hidden_from_the_tribe_admin(self, client, db_session, scan, multi_user):
        scan.is_private = True
        db_session.commit()
        with _as("carol"):
            assert client.put(f"/api/document-splits/{scan.id}/parts", json=_body((1, 6))).status_code == 404


@pytest.mark.integration
class TestApply:
    def test_split_creates_one_document_per_part(self, client, db_session, scan, multi_user, worker):
        from app.tasks.split_on_ingest import split_incoming_document

        with _as("alice"), patch("app.tasks.split_on_ingest.split_incoming_document.delay") as queue:
            url = f"/api/document-splits/{scan.id}/apply"
            assert client.post(url, json=_body((1, 6))).status_code == 422
            response = client.post(url, json=_body((1, 2), (4, 6)))
            assert response.status_code == 202, response.text
            assert response.json()["status"] == "applying"
            assert client.post(url, json=_body((1, 2), (4, 6))).status_code == 409
            assert client.put(f"/api/document-splits/{scan.id}/parts", json=_body((1, 6))).status_code == 409
            assert client.post(f"/api/document-splits/{scan.id}/review", json={"review": "wrong"}).status_code == 409
        queue.assert_called_once_with(scan.id)

        split_incoming_document.run(scan.id)
        split_incoming_document.run(scan.id)

        assert worker.call_count == 2
        first, second = worker.call_args_list
        assert [p.extract_text().strip() for p in PdfReader(second.args[0]).pages] == [
            f"Page number {n}" for n in (4, 5, 6)
        ]
        assert len(PdfReader(first.args[0]).pages) == 2
        assert first.kwargs["split_parent_id"] == scan.id and first.kwargs["owner_id"] == "alice"
        row = _row(db_session, scan)
        assert row.status == "applied" and row.review == "correct" and row.reviewed_by == "alice"

    def test_dropped_pages_go_into_no_letter(self, client, db_session, scan, multi_user, worker):
        from app.tasks.split_on_ingest import split_incoming_document

        with _as("alice"), patch("app.tasks.split_on_ingest.split_incoming_document.delay"):
            body = {**_body((1, 2), (4, 6)), "dropped": [2, 5]}
            assert client.post(f"/api/document-splits/{scan.id}/apply", json=body).status_code == 202
        split_incoming_document.run(scan.id)

        letters = [PdfReader(call.args[0]).pages for call in worker.call_args_list]
        assert [[page.extract_text().strip()[-1] for page in pages] for pages in letters] == [["1"], ["4", "6"]]
        assert len(PdfReader(scan.original_file_path).pages) == 6

    def test_split_scans_are_listed_with_their_visible_documents(self, client, db_session, scan, multi_user):
        _row(db_session, scan).status = "applied"
        common = {"file_size": 1, "local_filename": "", "tenant_id": scan.tenant_id, "tribe_id": scan.tribe_id}
        for name, private in (("a.pdf", False), ("secret.pdf", True)):
            db_session.add(
                FileRecord(
                    filehash=name,
                    original_filename=name,
                    owner_id="alice",
                    split_parent_id=scan.id,
                    is_private=private,
                    **common,
                )
            )
        db_session.commit()
        names = {}
        for user in ("alice", "bob"):
            with _as(user):
                data = client.get("/api/document-splits", params={"review": "split"}).json()
            assert data["counts"]["split"] == 1 and data["counts"]["open"] == 0
            names[user] = [child["filename"] for child in data["items"][0]["children"]]
        assert names == {"alice": ["a.pdf", "secret.pdf"], "bob": ["a.pdf"]}

    def test_unreadable_pdf_returns_to_the_list(self, client, db_session, scan, multi_user, worker, tmp_path):
        from app.tasks.split_on_ingest import split_incoming_document

        with _as("alice"), patch("app.tasks.split_on_ingest.split_incoming_document.delay"):
            client.post(f"/api/document-splits/{scan.id}/apply", json=_body((1, 2), (4, 6)))
        (tmp_path / "stack.pdf").write_bytes(b"%PDF-broken")

        assert split_incoming_document.run(scan.id)["status"] == "failed"
        worker.assert_not_called()
        with _as("alice"):
            item = client.get(f"/api/document-splits/{scan.id}").json()
        assert item["status"] == "proposed" and item["apply_failed"] is True and item["review"] is None
        assert item["parts"] == _body((1, 2), (4, 6))["parts"]

    def test_parts_inherit_privacy_and_ai_lock(self, db_session, scan):
        from app.tasks.process_document import _with_parent_privacy

        assert _with_parent_privacy(db_session, {"tribe_id": "t"}, scan.id) == {"tribe_id": "t"}
        scan.is_private = scan.ai_source_locked = True
        db_session.commit()
        assert _with_parent_privacy(db_session, {"tribe_id": "t"}, scan.id) == {
            "tribe_id": "t",
            "is_private": True,
            "ai_source_locked": True,
        }
        assert _with_parent_privacy(db_session, {}, None) == {}


@pytest.mark.integration
class TestRecalculate:
    def _request(self, client, scan, hint="fewer") -> str:
        with _as("alice"), patch("app.api.document_splits.recalculate_split_proposal.delay") as queue:
            response = client.post(f"/api/document-splits/{scan.id}/recalculate", json={"hint": hint})
            assert response.status_code == 202, response.text
            assert response.json()["recalculating"] is True
            # Asking twice or editing meanwhile is refused.
            assert client.post(f"/api/document-splits/{scan.id}/recalculate", json={}).status_code == 409
            assert client.put(f"/api/document-splits/{scan.id}/parts", json=_body((1, 6))).status_code == 409
        return queue.call_args.args[1]

    def _run(self, scan, token, ranges, *, status="proposed", **extra):
        from app.tasks.document_split import recalculate_split_proposal

        values = {"status": status, "page_count": 6, "part_count": len(ranges), "confidence": 0.9, "detail": "ai"}
        values |= {"parts": _json(ranges, decided_by="ai")} | extra
        with patch("app.tasks.document_split.analyse_file", return_value=values) as analyse:
            result = recalculate_split_proposal.run(scan.id, token)
        return result, analyse

    def test_new_division_replaces_the_old_one_and_can_be_undone(self, client, db_session, scan, multi_user, worker):
        token = self._request(client, scan)
        result, analyse = self._run(scan, token, [(0, 5)], status="single")
        assert result["status"] == "changed"
        feedback = analyse.call_args.kwargs["feedback"]
        assert "1-2, 4-4, 5-6" in feedback and "belong together" in feedback
        with _as("alice"):
            item = client.get(f"/api/document-splits/{scan.id}").json()
            assert item["parts"] == _body((1, 6))["parts"]
            assert item["recalculating"] is False and item["recalc_outcome"] == "changed"
            undo = client.put(f"/api/document-splits/{scan.id}/parts", json=_body((1, 2), (4, 4), (5, 6)))
        assert undo.status_code == 200 and undo.json()["status"] == "proposed"

    @pytest.mark.parametrize(
        ("ranges", "extra", "outcome"),
        [
            ([(0, 1), (3, 3), (4, 5)], {}, "same"),
            ([(0, 5)], {"detail": "ai_failed:ValueError"}, "failed"),
            ([], {"status": "skipped", "parts": None, "detail": "pdf_not_found"}, "failed"),
            ([(0, 5)], {"detail": "ai_disabled_for_account", "parts": _json([(0, 5)])}, "no_ai"),
        ],
    )
    def test_outcomes(self, client, db_session, scan, multi_user, worker, ranges, extra, outcome):
        token = self._request(client, scan)
        result, _ = self._run(scan, token, ranges, **extra)
        assert result["status"] == outcome
        data = load_data(_row(db_session, scan))
        assert data["recalc"]["outcome"] == outcome
        expected = [(0, 5)] if outcome == "no_ai" else [(0, 1), (3, 3), (4, 5)]
        assert ranges_of(data) == expected

    def test_outdated_answer_is_dropped(self, client, db_session, scan, multi_user, worker):
        self._request(client, scan)
        result, analyse = self._run(scan, "another-token", [(0, 5)])
        assert result["status"] == "outdated"
        analyse.assert_not_called()

    def test_broker_failure_leaves_the_proposal_usable(self, client, db_session, scan, multi_user):
        before = _row(db_session, scan).parts
        with (
            _as("alice"),
            patch("app.api.document_splits.recalculate_split_proposal.delay", side_effect=ConnectionError),
        ):
            assert client.post(f"/api/document-splits/{scan.id}/recalculate", json={}).status_code == 503
        assert _row(db_session, scan).parts == before

    def test_feedback_asks_the_model_even_when_the_rules_see_one_document(self, scan):
        from app.tasks.document_split import analyse_pdf
        from app.utils.split_ai import AISplitResult

        answer = AISplitResult(parts=[(0, 2), (3, 5)], confidences=[0.9, 0.9])
        with (
            patch("app.tasks.document_split.find_separator_codes", return_value={}),
            patch(
                "app.tasks.document_split.extract_page_texts", return_value=[f"Seite {n} von 6" for n in range(1, 7)]
            ),
            patch("app.tasks.document_split.ai_split", return_value=answer) as ask,
        ):
            assert analyse_pdf("x.pdf", use_ai=True, owner_allows_ai=True)["status"] == "single"
            ask.assert_not_called()
            values = analyse_pdf("x.pdf", use_ai=True, owner_allows_ai=True, feedback="Look again")
            assert values["part_count"] == 2 and ask.call_args.kwargs["feedback"] == "Look again"
            ask.reset_mock()
            analyse_pdf("x.pdf", use_ai=True, owner_allows_ai=False, feedback="Look again")
            ask.assert_not_called()


@pytest.mark.integration
def test_automatic_checks_keep_what_a_person_decided(client, db_session, scan, multi_user, worker):
    from app.tasks.document_split import scan_split_candidates

    with _as("alice"), patch("app.api.document_splits.analyse_file") as analyse:
        client.put(f"/api/document-splits/{scan.id}/parts", json=_body((1, 6)))
        assert client.post(f"/api/files/{scan.id}/split-proposal").status_code == 409
        analyse.assert_not_called()
    with patch("app.tasks.document_split.analyse_file") as analyse:
        scan_split_candidates.run(force=True, chain=False)
        analyse.assert_not_called()
