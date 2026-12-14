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

        with patch("app.tasks.document_split.scan_split_candidates.delay") as delay:
            result = scan_split_candidates.apply(kwargs={"batch_size": 1}).get()
        assert result["last_id"] == first.id
        delay.assert_called_once()
        assert delay.call_args.kwargs["after_id"] == first.id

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
        with patch("app.api.document_splits.scan_split_candidates.delay", return_value=Mock(id="t-1")) as delay:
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
