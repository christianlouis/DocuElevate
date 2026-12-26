"""Tests for split proposals of multi-letter scans (#1355)."""

import json
from unittest.mock import Mock, patch

import pytest
from sqlalchemy.orm import sessionmaker

from app.auth import require_admin
from app.main import app as fastapi_app
from app.models import DocumentSplitProposal, FileRecord, FileShare
from app.utils.document_boundaries import extract_page_texts, page_signals, propose_split

BODY = "Lorem ipsum dolor sit amet, consectetur adipiscing elit, sed do eiusmod tempor incididunt. " * 5


def _letter(sender: str, city: str, pages: int, subject: str, numbered: bool = True) -> list[str]:
    out = []
    for i in range(1, pages + 1):
        if i == 1:
            text = (
                f"{sender}\nHauptstraße 1\n{city}\n\nHerrn Max Mustermann\nBeispielweg 5\n12345 Berlin\n\n"
                f"Hamburg, 03.11.2026\n\nBetreff: {subject}\n\nSehr geehrter Herr Mustermann,\n{BODY}\n"
            )
        else:
            text = f"{sender}\n{BODY}\n"
        if i == pages:
            text += "\nMit freundlichen Grüßen\nIhr Kundenservice\n"
        if numbered:
            text += f"\nSeite {i} von {pages}\n"
        out.append(text)
    return out


def _three_letters(numbered: bool = True) -> list[str]:
    return (
        _letter("Stadtwerke Hamburg GmbH", "20095 Hamburg", 2, "Jahresabrechnung", numbered)
        + _letter("Techniker Krankenkasse", "22305 Hamburg", 1, "Beitragsbescheid", numbered)
        + _letter("Finanzamt Berlin Mitte", "10179 Berlin", 3, "Steuerbescheid 2025", numbered)
    )


def _ranges(proposal) -> list[tuple[int, int]]:
    return [(p.start_page, p.end_page) for p in proposal.parts]


@pytest.mark.unit
class TestBoundaryDetection:
    def test_three_letters_with_page_numbers(self):
        proposal = propose_split(_three_letters())
        assert _ranges(proposal) == [(0, 1), (2, 2), (3, 5)]
        assert not proposal.needs_review
        assert "page_numbering_restarts" in proposal.parts[1].reason

    def test_three_letters_without_page_numbers(self):
        proposal = propose_split(_three_letters(numbered=False))
        assert _ranges(proposal) == [(0, 1), (2, 2), (3, 5)]

    def test_single_multi_page_letter_is_not_split(self):
        proposal = propose_split(_letter("Allianz Versicherungs-AG", "80802 München", 4, "Ihre Police"))
        assert proposal.part_count == 1
        assert not proposal.is_split
        assert not proposal.needs_review

    def test_repeated_letterhead_with_postcode_is_not_a_new_letter(self):
        head = "Sparkasse Musterstadt\nMarktplatz 1\n12345 Musterstadt\nKundennummer 4711\n"
        pages = [head + "Sehr geehrte Frau Muster,\n" + BODY, head + BODY, head + BODY + "\nMit freundlichen Grüßen"]
        proposal = propose_split(pages)
        assert proposal.part_count == 1

    def test_blank_duplex_backsides_are_skipped_but_not_boundaries(self):
        letter = _letter("Allianz Versicherungs-AG", "80802 München", 2, "Police", numbered=False)
        proposal = propose_split([letter[0], "", letter[1], " \n "])
        assert proposal.part_count == 1
        assert proposal.skipped_pages == [1, 3]
        assert proposal.parts[0].pages == [0, 2]

    def test_separator_sheet_forces_boundary(self):
        a = f"Notiz zum Vorgang\n{BODY}"
        b = f"Weitere Notiz\n{BODY}"
        proposal = propose_split([a, "TRENNBLATT", b])
        assert _ranges(proposal) == [(0, 0), (2, 2)]
        assert proposal.parts[1].reason == "separator_sheet"
        assert proposal.skipped_pages == [1]

    def test_weak_signals_are_ambiguous_and_need_review(self):
        # Only an address block and a date: not enough to split, too much to ignore.
        a = f"Vermerk\n{BODY}"
        b = "10115 Berlin\n03.11.2026\nKundennummer 12\n" + "Anlage zur Abrechnung mit Verbrauchswerten. " * 8
        proposal = propose_split([a, b])
        assert proposal.part_count == 1
        assert proposal.ambiguous_pages == [1]
        assert proposal.needs_review

    def test_page_signals_reads_page_numbers(self):
        assert page_signals(0, f"{BODY}\nPage 2 of 5").page_no == 2
        assert page_signals(0, f"{BODY}\nSeite 3/4").page_total == 4

    def test_to_dict_is_json_serialisable(self):
        data = propose_split(_three_letters()).to_dict()
        assert json.loads(json.dumps(data))["part_count"] == 3


def _make_pdf(path, pages: list[str]) -> None:
    from fpdf import FPDF

    pdf = FPDF()
    pdf.set_font("Helvetica", size=10)
    for text in pages:
        pdf.add_page()
        if text:
            pdf.multi_cell(0, 5, text)
    pdf.output(str(path))


@pytest.mark.unit
def test_extract_page_texts_from_real_pdf(tmp_path):
    path = tmp_path / "scan.pdf"
    _make_pdf(path, _three_letters())
    texts = extract_page_texts(str(path))
    assert len(texts) == 6
    proposal = propose_split(texts)
    assert _ranges(proposal) == [(0, 1), (2, 2), (3, 5)]


@pytest.mark.unit
def test_extract_page_texts_rejects_huge_pdfs(tmp_path):
    path = tmp_path / "big.pdf"
    _make_pdf(path, ["a", "b", "c"])
    with pytest.raises(ValueError, match="too_many_pages"):
        extract_page_texts(str(path), max_pages=2)


def _record(db, tmp_path, name: str, pages: list[str] | None, **kwargs) -> FileRecord:
    path = tmp_path / f"{name}.pdf"
    if pages is not None:
        _make_pdf(path, pages)
    record = FileRecord(
        filehash=f"hash-{name}",
        original_filename=f"{name}.pdf",
        local_filename=str(path),
        file_size=100,
        mime_type="application/pdf",
        **kwargs,
    )
    db.add(record)
    db.commit()
    db.refresh(record)
    return record


@pytest.fixture
def task_session(db_session):
    factory = sessionmaker(autocommit=False, autoflush=False, bind=db_session.get_bind())
    with patch("app.tasks.document_split.SessionLocal", factory):
        yield


@pytest.mark.unit
class TestDryRunTask:
    def test_dry_run_stores_proposals_and_changes_no_file(self, db_session, tmp_path, task_session):
        from app.tasks.document_split import scan_split_candidates

        multi = _record(db_session, tmp_path, "multi", _three_letters(), owner_id="alice")
        single = _record(db_session, tmp_path, "single", _letter("Allianz AG", "80802 München", 3, "Police"))
        missing = _record(db_session, tmp_path, "missing", None)
        before = {
            r.id: (r.local_filename, r.processed_file_path, r.ocr_text, r.owner_id)
            for r in db_session.query(FileRecord)
        }

        result = scan_split_candidates.apply(kwargs={"batch_size": 10, "chain": False}).get()

        assert result["counts"] == {"proposed": 1, "single": 1, "skipped": 1}
        db_session.expire_all()
        rows = {r.file_id: r for r in db_session.query(DocumentSplitProposal)}
        assert rows[multi.id].status == "proposed"
        assert rows[multi.id].part_count == 3
        assert json.loads(rows[multi.id].parts)["parts"][1]["start_page"] == 2
        assert rows[single.id].status == "single"
        assert rows[missing.id].detail == "pdf_not_found"
        after = {
            r.id: (r.local_filename, r.processed_file_path, r.ocr_text, r.owner_id)
            for r in db_session.query(FileRecord)
        }
        assert after == before
        assert db_session.query(FileShare).count() == 0

    def test_dry_run_resumes_and_skips_done_files(self, db_session, tmp_path, task_session):
        from app.tasks.document_split import scan_split_candidates

        first = _record(db_session, tmp_path, "one", _three_letters())
        second = _record(db_session, tmp_path, "two", _three_letters())

        with patch("app.tasks.document_split.scan_split_candidates.apply_async") as delay:
            result = scan_split_candidates.apply(kwargs={"batch_size": 1}).get()
        assert result["last_id"] == first.id
        delay.assert_called_once()
        assert delay.call_args.kwargs["kwargs"]["after_id"] == first.id

        with patch("app.tasks.document_split.analyse_file", return_value={"status": "single"}) as analyse:
            again = scan_split_candidates.apply(kwargs={"batch_size": 10, "chain": False}).get()
        # Only the second file is new; the first is already stored for this detector version.
        assert analyse.call_count == 1
        assert analyse.call_args.args[0].id == second.id
        assert again["last_id"] == second.id

    def test_non_pdf_files_are_ignored(self, db_session, tmp_path, task_session):
        from app.tasks.document_split import scan_split_candidates

        _record(db_session, tmp_path, "photo", None, **{}).mime_type = "image/jpeg"
        db_session.commit()
        result = scan_split_candidates.apply(kwargs={"chain": False}).get()
        assert result["counts"] == {}
        assert db_session.query(DocumentSplitProposal).count() == 0


@pytest.fixture
def as_admin():
    fastapi_app.dependency_overrides[require_admin] = lambda: {"id": "admin", "is_admin": True}
    yield
    fastapi_app.dependency_overrides.pop(require_admin, None)


@pytest.mark.unit
class TestSplitApi:
    def test_dry_run_endpoint_queues_task(self, client, as_admin):
        with patch("app.api.document_splits.queue_split_batch", return_value=Mock(id="t-1")) as delay:
            response = client.post("/api/admin/document-splits/dry-run", json={"batch_size": 50})
        assert response.status_code == 202, response.text
        assert response.json()["task_id"] == "t-1"
        assert delay.call_args.kwargs["batch_size"] == 50

    def test_dry_run_requires_admin(self, client):
        response = client.post("/api/admin/document-splits/dry-run", json={})
        assert response.status_code in (401, 403)

    def test_report_counts_and_lists(self, client, db_session, tmp_path, as_admin):
        a = _record(db_session, tmp_path, "a", None)
        b = _record(db_session, tmp_path, "b", None)
        db_session.add_all(
            [
                DocumentSplitProposal(file_id=a.id, status="proposed", part_count=3, detector_version=1),
                DocumentSplitProposal(file_id=b.id, status="single", part_count=1, detector_version=1),
            ]
        )
        db_session.commit()

        data = client.get("/api/admin/document-splits/report").json()

        assert data["counts"] == {"proposed": 1, "single": 1}
        assert data["files_to_split"] == 1
        assert data["parts_total"] == 3
        assert [item["file_id"] for item in data["items"]] == [a.id]
        assert data["items"][0]["filename"] == "a.pdf"

    def test_analyse_single_file(self, client, db_session, tmp_path):
        record = _record(db_session, tmp_path, "scan", _three_letters())

        response = client.post(f"/api/files/{record.id}/split-proposal")

        assert response.status_code == 200, response.text
        data = response.json()
        assert data["status"] == "proposed"
        assert data["proposal"]["part_count"] == 3
        assert client.get(f"/api/files/{record.id}/split-proposal").json()["part_count"] == 3

    def test_unknown_file_is_404(self, client):
        assert client.get("/api/files/999999/split-proposal").status_code == 404
        assert client.post("/api/files/999999/split-proposal").status_code == 404


@pytest.mark.unit
class TestEdgeCases:
    def test_short_separator_page_with_text(self):
        signals = page_signals(0, "Trennblatt\nBitte hier trennen. Barcode 12345 für den Scanner.")
        assert signals.separator and not signals.blank

    def test_page_only_number_and_invalid_page_of(self):
        assert page_signals(0, f"{BODY}\n- Seite 4 -\n").page_no == 4
        signals = page_signals(0, f"{BODY}\nSeite 5 von 3")
        assert signals.page_no is None

    def test_page_number_that_shares_its_line(self):
        """Three documents in one scan stayed together because the number stood behind the date."""
        pages = [f"{BODY}\nohne Seitenzahl"] * 2
        for date, count in (("16.01.2025", 8), ("04.03.2025", 11), ("01.05.2025", 16)):
            pages += [f"Stand: {date}  Seite {n}  \nBeispielverband\n{BODY}" for n in range(1, count + 1)]
        proposal = propose_split(pages)
        assert [first for first, _ in _ranges(proposal)][-2:] == [10, 21]
        assert 2 in [boundary.page for boundary in proposal.boundaries if boundary.decision != "continuation"]

    @pytest.mark.parametrize(
        ("line", "number"),
        [
            ("Stand: 16.01.2025 Seite 3", 3),
            ("Beispielverband | Seite 12", 12),
            ("Musterbank AG\tPage 2", 2),
            ("Einzelheiten dazu siehe Seite 4", None),
            ("Mehr auf Seite 4 dieser Broschüre", None),
        ],
    )
    def test_page_number_at_the_end_of_a_margin_line(self, line, number):
        body = "\n".join([BODY[:90]] * 12)
        assert page_signals(0, f"{line}\n{body}").page_no == number
        assert page_signals(0, f"{body}\n{line}").page_no == number
        assert page_signals(0, f"{body}\n{line}\n{body}").page_no is None

    def test_page_number_without_predecessor_is_continuation(self):
        a = f"Vermerk\n{BODY}"
        b = "Anlage mit Verbrauchswerten. " * 10 + "\nSeite 3 von 4"
        proposal = propose_split([a, b])
        assert proposal.part_count == 1
        assert "page_number_not_first" in proposal.boundaries[0].reasons

    def test_letterhead_change_reason(self):
        a = f"Stadtwerke Hamburg Energie\nKundenservice Abteilung\n{BODY}"
        b = (
            "Techniker Krankenkasse Versicherung\nGeschäftsstelle Nord\n22305 Hamburg\n\n"
            "Sehr geehrter Herr Mustermann,\n" + "Ihr Beitragsbescheid für das Jahr. " * 10
        )
        proposal = propose_split([a, b])
        assert proposal.part_count == 2
        assert "letterhead_changes" in proposal.boundaries[0].reasons

    def test_only_blank_pages(self):
        proposal = propose_split(["", " "])
        assert proposal.parts == []
        assert proposal.confidence == 1.0

    def test_extract_page_texts_missing_file(self, tmp_path):
        with pytest.raises(FileNotFoundError):
            extract_page_texts(str(tmp_path / "missing.pdf"))

    def test_extract_page_texts_survives_unreadable_page(self, tmp_path):
        path = tmp_path / "two.pdf"
        _make_pdf(path, ["eins", "zwei"])
        with patch("pypdf._page.PageObject.extract_text", side_effect=[RuntimeError("bad"), "zwei"]):
            assert extract_page_texts(str(path)) == ["", "zwei"]


@pytest.mark.unit
class TestAnalyseFile:
    def _rec(self, tmp_path, **kwargs):
        return FileRecord(id=1, filehash="h", local_filename=str(tmp_path / "x.pdf"), file_size=1, **kwargs)

    def test_too_many_pages_is_skipped(self, tmp_path):
        from app.tasks.document_split import analyse_file

        record = self._rec(tmp_path)
        (tmp_path / "x.pdf").write_bytes(b"%PDF")
        with patch("app.tasks.document_split.extract_page_texts", side_effect=ValueError("too_many_pages:400")):
            assert analyse_file(record) == {"status": "skipped", "detail": "too_many_pages:400"}

    def test_broken_pdf_is_error(self, tmp_path):
        from app.tasks.document_split import analyse_file

        record = self._rec(tmp_path)
        (tmp_path / "x.pdf").write_bytes(b"not a pdf")
        result = analyse_file(record)
        assert result["status"] == "error"

    def test_single_page_and_no_text_layer(self, tmp_path):
        from app.tasks.document_split import analyse_file

        record = self._rec(tmp_path)
        (tmp_path / "x.pdf").write_bytes(b"%PDF")
        with patch("app.tasks.document_split.extract_page_texts", return_value=["one page"]):
            assert analyse_file(record)["status"] == "single"
        with (
            patch("app.tasks.document_split.extract_page_texts", return_value=["", " "]),
            patch("app.tasks.document_split.settings") as mock_settings,
        ):
            mock_settings.split_page_ocr_enabled = False
            assert analyse_file(record)["detail"] == "no_text_layer"

    def test_ambiguous_scan_needs_review(self, tmp_path):
        from app.tasks.document_split import analyse_file

        record = self._rec(tmp_path)
        (tmp_path / "x.pdf").write_bytes(b"%PDF")
        pages = [f"Vermerk\n{BODY}", "10115 Berlin\n03.11.2026\nKundennummer 12\n" + "Anlage mit Werten. " * 8]
        with patch("app.tasks.document_split.extract_page_texts", return_value=pages):
            assert analyse_file(record)["status"] == "needs_review"

    def test_is_pdf_by_name_and_source_path(self, tmp_path):
        from app.tasks.document_split import _is_pdf, source_pdf_path

        record = FileRecord(filehash="h", local_filename="scan.PDF", file_size=1)
        assert _is_pdf(record)
        record.original_filename = "photo.jpg"
        assert not _is_pdf(record)
        processed = tmp_path / "p.pdf"
        processed.write_bytes(b"%PDF")
        record.processed_file_path = str(processed)
        assert source_pdf_path(record) == str(processed)


@pytest.mark.unit
class TestDryRunTaskEdges:
    def test_owner_filter_force_and_timeout(self, db_session, tmp_path, task_session):
        from celery.exceptions import SoftTimeLimitExceeded

        from app.tasks.document_split import scan_split_candidates

        mine = _record(db_session, tmp_path, "mine", _three_letters(), owner_id="alice")
        _record(db_session, tmp_path, "theirs", _three_letters(), owner_id="bob")
        db_session.add(DocumentSplitProposal(file_id=mine.id, status="single", detector_version=1))
        db_session.commit()

        with patch("app.tasks.document_split.analyse_file", return_value={"status": "proposed"}) as analyse:
            result = scan_split_candidates.apply(kwargs={"owner_id": "alice", "force": True, "chain": False}).get()
        assert analyse.call_count == 1 and analyse.call_args.args[0].id == mine.id
        assert result["counts"] == {"proposed": 1}

        with (
            patch("app.tasks.document_split.analyse_file", side_effect=SoftTimeLimitExceeded()),
            patch("app.tasks.document_split.scan_split_candidates.apply_async") as delay,
        ):
            result = scan_split_candidates.apply(kwargs={"force": True}).get()
        # The very first file used the whole time budget: it is recorded as skipped and the chain moves on.
        assert result["more"] is True
        assert result["counts"] == {"skipped": 1}
        assert delay.call_args.kwargs["kwargs"]["after_id"] == mine.id
        db_session.expire_all()
        row = db_session.query(DocumentSplitProposal).filter_by(file_id=mine.id).one()
        assert (row.status, row.detail) == ("skipped", "time_limit")

    def test_timeout_after_progress_resumes_at_slow_file(self, db_session, tmp_path, task_session):
        from celery.exceptions import SoftTimeLimitExceeded

        from app.tasks.document_split import scan_split_candidates

        fast = _record(db_session, tmp_path, "fast", _three_letters())
        slow = _record(db_session, tmp_path, "slow", _three_letters())

        with (
            patch(
                "app.tasks.document_split.analyse_file",
                side_effect=[{"status": "single"}, SoftTimeLimitExceeded()],
            ),
            patch("app.tasks.document_split.scan_split_candidates.apply_async") as delay,
        ):
            result = scan_split_candidates.apply(kwargs={"batch_size": 10}).get()

        # The slow file gets a fresh batch with the full time budget, nothing is recorded for it yet.
        assert result["counts"] == {"single": 1}
        assert delay.call_args.kwargs["kwargs"]["after_id"] == fast.id
        db_session.expire_all()
        assert db_session.query(DocumentSplitProposal).filter_by(file_id=slow.id).first() is None

    def test_timeout_survives_dead_connection(self, db_session, tmp_path, task_session):
        from celery.exceptions import SoftTimeLimitExceeded
        from sqlalchemy.orm import Session

        from app.tasks.document_split import scan_split_candidates

        only = _record(db_session, tmp_path, "only", _three_letters())

        with (
            patch("app.tasks.document_split.analyse_file", side_effect=SoftTimeLimitExceeded()),
            patch.object(Session, "rollback", side_effect=RuntimeError("connection closed")),
            patch("app.tasks.document_split._store_time_limit_skip") as skip,
            patch("app.tasks.document_split.scan_split_candidates.apply_async") as delay,
        ):
            result = scan_split_candidates.apply(kwargs={"batch_size": 10}).get()

        skip.assert_called_once_with(only.id)
        assert result["last_id"] == only.id
        assert delay.call_args.kwargs["kwargs"]["after_id"] == only.id

    def test_chain_uses_backlog_priority(self, db_session, tmp_path, task_session):
        from app.tasks.document_split import scan_split_candidates

        _record(db_session, tmp_path, "one", _three_letters())

        with (
            patch("app.tasks.document_split.analyse_file", return_value={"status": "single"}),
            patch("app.tasks.document_split.settings.corpus_backfill_task_priority", 9),
            patch("app.tasks.document_split.scan_split_candidates.apply_async") as queued,
        ):
            scan_split_candidates.apply(kwargs={"batch_size": 1}).get()

        assert queued.call_args.kwargs["priority"] == 9
        assert queued.call_args.kwargs["countdown"] is None

    def test_failed_skip_write_keeps_resume_point(self, db_session, tmp_path, task_session):
        from celery.exceptions import SoftTimeLimitExceeded

        from app.tasks.document_split import SKIP_RETRY_SECONDS, scan_split_candidates

        slow = _record(db_session, tmp_path, "slow", _three_letters())

        with (
            patch("app.tasks.document_split.analyse_file", side_effect=SoftTimeLimitExceeded()),
            patch("app.tasks.document_split._store_time_limit_skip", return_value=False),
            patch("app.tasks.document_split.scan_split_candidates.apply_async") as queued,
        ):
            result = scan_split_candidates.apply(kwargs={"batch_size": 10}).get()

        assert result["last_id"] == 0
        sent = queued.call_args.kwargs
        assert sent["kwargs"]["after_id"] == 0
        assert sent["kwargs"]["skip_ids"] == [slow.id]
        assert sent["countdown"] == SKIP_RETRY_SECONDS

    def test_pending_skip_is_recorded_before_moving_on(self, db_session, tmp_path, task_session):
        from app.tasks.document_split import scan_split_candidates

        slow = _record(db_session, tmp_path, "slow", _three_letters())
        nxt = _record(db_session, tmp_path, "next", _three_letters())

        with (
            patch("app.tasks.document_split.analyse_file", return_value={"status": "single"}) as analyse,
            patch("app.tasks.document_split.scan_split_candidates.apply_async"),
        ):
            result = scan_split_candidates.apply(kwargs={"batch_size": 10, "skip_ids": [slow.id]}).get()

        assert [c.args[0].id for c in analyse.call_args_list] == [nxt.id]
        assert result["last_id"] == nxt.id
        db_session.expire_all()
        row = db_session.query(DocumentSplitProposal).filter_by(file_id=slow.id).one()
        assert (row.status, row.detail) == ("skipped", "time_limit")

    def test_pending_skip_still_failing_defers_batch(self, db_session, tmp_path, task_session):
        from app.tasks.document_split import scan_split_candidates

        slow = _record(db_session, tmp_path, "slow", _three_letters())

        with (
            patch("app.tasks.document_split._store_time_limit_skip", return_value=False),
            patch("app.tasks.document_split.analyse_file") as analyse,
            patch("app.tasks.document_split.scan_split_candidates.apply_async") as queued,
        ):
            result = scan_split_candidates.apply(kwargs={"after_id": 0, "skip_ids": [slow.id]}).get()

        assert result["deferred"] is True
        analyse.assert_not_called()
        assert queued.call_args.kwargs["kwargs"]["skip_ids"] == [slow.id]


@pytest.mark.unit
class TestSplitApiEdges:
    def test_report_filter_and_bad_json(self, client, db_session, tmp_path, as_admin):
        a = _record(db_session, tmp_path, "a", None)
        db_session.add(DocumentSplitProposal(file_id=a.id, status="error", parts="{bad", detector_version=1))
        db_session.commit()

        data = client.get("/api/admin/document-splits/report?status=error").json()

        assert data["total"] == 1
        assert data["items"][0]["proposal"] is None

    def test_get_without_proposal_is_404(self, client, db_session, tmp_path):
        record = _record(db_session, tmp_path, "fresh", None)
        response = client.get(f"/api/files/{record.id}/split-proposal")
        assert response.status_code == 404
        assert response.json()["detail"] == "No split proposal yet"


@pytest.mark.unit
def test_source_pdf_path_accepts_pdf_without_pdf_name(tmp_path):
    from app.tasks.document_split import source_pdf_path

    staged = tmp_path / "imap-staging-abc123"
    staged.write_bytes(b"%PDF-1.4 ...")
    other = tmp_path / "note"
    other.write_bytes(b"hello")
    assert source_pdf_path(FileRecord(original_file_path=str(staged))) == str(staged)
    assert source_pdf_path(FileRecord(original_file_path=str(other))) is None
