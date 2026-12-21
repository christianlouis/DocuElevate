"""Year binder to print (#1619): page order, index, stamps, tab sheets, duplicates and access. Invented data only."""

from __future__ import annotations

import datetime as dt
import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from fpdf import FPDF
from pypdf import PdfReader
from sqlalchemy.orm import Session

from app.config import settings
from app.models import BinderExport, FileRecord
from app.utils import binder
from app.utils.separator_codes import find_separator_codes
from app.utils.tribe_scope import ensure_document_scope

YEAR = 2026


@pytest.fixture(autouse=True)
def _env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(settings, "multi_user_enabled", True)
    monkeypatch.setattr(settings, "workdir", str(tmp_path))


def _pdf(path: Path, label: str, pages: int) -> None:
    pdf = FPDF(format="A4")
    pdf.set_font("Helvetica", size=14)
    for page in range(1, pages + 1):
        pdf.add_page()
        pdf.cell(0, 10, f"{label}-P{page}")
    path.parent.mkdir(parents=True, exist_ok=True)
    pdf.output(str(path))


def _doc(
    db: Session,
    tmp_path: Path,
    label: str,
    *,
    owner: str = "alice",
    pages: int = 1,
    date: str | None = "2026-03-01",
    ablage: dict | None = None,
    doc_type: str | None = None,
    filehash: str | None = None,
    **fields,
) -> FileRecord:
    tenant, tribe = ensure_document_scope(db, owner)
    path = tmp_path / "processed" / f"{owner}-{label}.pdf"
    _pdf(path, label, pages)
    metadata: dict = {"title": label, "filename": f"{date}_{label}" if date else label}
    if ablage is not None:
        metadata["ablage"] = ablage
    if doc_type:
        metadata["document_type"] = doc_type
    record = FileRecord(
        filehash=filehash or f"h-{owner}-{label}",
        original_filename=f"{label}.pdf",
        local_filename=f"{label}.pdf",
        processed_file_path=str(path),
        owner_id=owner,
        tenant_id=tenant,
        tribe_id=tribe,
        file_size=1,
        ai_metadata=json.dumps(metadata),
        **fields,
    )
    db.add(record)
    db.commit()
    return record


def _year(area: str, sphere: str = "private", **extra) -> dict:
    return {"sphere": sphere, "file_kind": "year", "area": area, **extra}


@pytest.fixture
def fixture_year(db_session: Session, tmp_path: Path) -> Session:
    """Three sections: Steuer (2 docs), Belege (1 doc, 3 pages), Bank (1 doc, 2 pages)."""
    _doc(db_session, tmp_path, "BESCHEID", date="2026-06-10", ablage=_year("tax"))
    _doc(db_session, tmp_path, "ERKLAERUNG", date="2026-02-01", ablage=_year("tax"))
    _doc(db_session, tmp_path, "BELEG", pages=3, date="2026-04-04", ablage=_year("receipts"))
    _doc(db_session, tmp_path, "AUSZUG", pages=2, date="2026-01-31", ablage=_year("bank"))
    # Not in the 2026 binder: other year, permanent file, other owner.
    _doc(db_session, tmp_path, "ALT", date="2025-12-31", ablage=_year("tax"))
    _doc(db_session, tmp_path, "POLICE", date="2026-05-05", ablage={"sphere": "private", "file_kind": "permanent",
                                                                     "area": "insurance"})  # fmt: skip
    _doc(db_session, tmp_path, "FREMD", owner="bob", date="2026-05-05", ablage=_year("tax"))
    return db_session


def _sections(db: Session, owner: str = "alice", **kwargs) -> list[binder.Section]:
    query = db.query(FileRecord).filter(FileRecord.owner_id == owner)
    rows = binder.candidates(db, query, YEAR)
    return binder.build_sections(rows, YEAR, kwargs.pop("scope", binder.SCOPE_ALL), "de", **kwargs)


def _render(db: Session, sections: list[binder.Section], tmp_path: Path) -> PdfReader:
    binder.number_sections(sections, binder.index_page_count(sections))
    records = {int(r.id): r for r in db.query(FileRecord).all()}
    target = tmp_path / "out" / "binder.pdf"
    binder.render_binder(sections, records, title="Jahresordner", year=YEAR, owner="Alice", locale="de", target=target)
    return PdfReader(str(target))


def _texts(reader: PdfReader) -> list[str]:
    return [(page.extract_text() or "").strip() for page in reader.pages]


def test_fixture_year_page_order_index_and_stamps(fixture_year: Session, tmp_path: Path) -> None:
    sections = _sections(fixture_year)
    assert [s.title for s in sections] == ["Steuer", "Rechnungen und Belege", "Bank"]
    reader = _render(fixture_year, sections, tmp_path)
    texts = _texts(reader)
    # cover + blank, index + blank, then per section: tab + blank, documents padded to even pages
    assert "Jahresordner" in texts[0] and "2026" in texts[0] and texts[1] == ""
    assert texts[2].startswith("Inhalt") and texts[3] == ""
    expected = [
        ("tab", "1"), ("blank", ""),
        ("doc", "ERKLAERUNG-P1"), ("blank", ""), ("doc", "BESCHEID-P1"), ("blank", ""),
        ("tab", "2"), ("blank", ""),
        ("doc", "BELEG-P1"), ("doc", "BELEG-P2"), ("doc", "BELEG-P3"), ("blank", ""),
        ("tab", "3"), ("blank", ""),
        ("doc", "AUSZUG-P1"), ("doc", "AUSZUG-P2"),
    ]  # fmt: skip
    assert len(texts) == 4 + len(expected)
    for text, (kind, marker) in zip(texts[4:], expected, strict=True):
        if kind == "blank":
            assert text == ""
        elif kind == "tab":
            assert text.startswith(marker) and "Trennblatt" in text
        else:
            assert marker in text
    # Stamps carry receipt and section number.
    assert "Nr. 1.1 · Abschnitt 1" in texts[6]
    assert "Nr. 1.2 · Abschnitt 1" in texts[8]
    assert all("Nr. 2.1 · Abschnitt 2" in t for t in texts[12:15])
    assert "Nr. 3.1 · Abschnitt 3" in texts[18]
    # The index names sections and receipts with the page they start on.
    index = texts[2]
    for line in ("1 Steuer 5", "1.1 2026-02-01 ERKLAERUNG 7", "1.2 2026-06-10 BESCHEID 9",
                 "2 Rechnungen und Belege 11", "2.1 2026-04-04 BELEG 13", "3 Bank 17", "3.1 2026-01-31 AUSZUG 19"):  # fmt: skip
        assert line in " ".join(index.split()), line
    assert sections[0].start_page == 5 and sections[0].documents[0].start_page == 7


def test_newest_first_and_deselected_section(fixture_year: Session) -> None:
    sections = _sections(fixture_year, order="newest", exclude={f"T{YEAR}-p-receipts"})
    assert [s.title for s in sections] == ["Steuer", "Bank"]
    assert [d.title for d in sections[0].documents] == ["BESCHEID", "ERKLAERUNG"]


def test_preview_counts_pages_and_width(fixture_year: Session) -> None:
    plan = binder.plan_of(_sections(fixture_year))
    assert plan["document_count"] == 4
    assert plan["page_count"] == 20
    assert plan["width_mm"] == 2.0


def test_tab_sheet_is_recognised_as_its_section(fixture_year: Session, tmp_path: Path) -> None:
    sections = _sections(fixture_year)
    _render(fixture_year, sections, tmp_path)
    codes = find_separator_codes(str(tmp_path / "out" / "binder.pdf"), max_pages=40, timeout=60)
    assert sorted(codes) == [4, 10, 16]
    found = [binder.section_from_sheet_id(codes[page]) for page in sorted(codes)]
    assert found == [
        {"year": 2026, "branch": "private", "area": "tax"},
        {"year": 2026, "branch": "private", "area": "receipts"},
        {"year": 2026, "branch": "private", "area": "bank"},
    ]


def test_tab_sheet_ids_hold_no_property_name() -> None:
    key, title, _order = binder.section_for(
        {"filename": "2026-01-01_x", "ablage": _year("bank", "property", property="Gartenweg")}, YEAR, "de", True
    )
    assert "Gartenweg" not in key and "Gartenweg" in title
    parsed = binder.section_from_sheet_id(key)
    assert parsed == {"year": 2026, "branch": f"property:{binder.property_code('Gartenweg')}", "area": "bank"}
    assert binder.section_from_sheet_id("random") is None


def test_duplicates_appear_once(db_session: Session, tmp_path: Path) -> None:
    first = _doc(db_session, tmp_path, "RECHNUNG", ablage=_year("receipts"), filehash="same")
    _doc(db_session, tmp_path, "RECHNUNG2", ablage=_year("receipts"), filehash="same")
    _doc(db_session, tmp_path, "KOPIE", ablage=_year("receipts"), is_duplicate=True, duplicate_of_id=first.id)
    sections = _sections(db_session)
    assert [d.title for s in sections for d in s.documents] == ["RECHNUNG"]


def test_superseded_and_split_stack_scans_are_left_out(db_session: Session, tmp_path: Path) -> None:
    complete = _doc(db_session, tmp_path, "NEU", ablage=_year("tax"))
    _doc(db_session, tmp_path, "UNVOLLSTAENDIG", ablage=_year("tax"), superseded_by_id=complete.id)
    stack = _doc(db_session, tmp_path, "STAPEL", pages=2, ablage=_year("other"))
    _doc(db_session, tmp_path, "TEIL", ablage=_year("other"), split_parent_id=stack.id)
    titles = [d.title for s in _sections(db_session) for d in s.documents]
    assert sorted(titles) == ["NEU", "TEIL"]


def test_plain_list_without_structure_groups_by_document_type(db_session: Session, tmp_path: Path) -> None:
    _doc(db_session, tmp_path, "STROM", doc_type="Rechnung")
    _doc(db_session, tmp_path, "WASSER", doc_type="Rechnung")
    _doc(db_session, tmp_path, "BRIEF")
    sections = _sections(db_session)
    assert [(s.title, len(s.documents)) for s in sections] == [("Rechnung", 2), ("Sonstiges", 1)]


def test_scope_limits_to_one_branch(db_session: Session, tmp_path: Path) -> None:
    _doc(db_session, tmp_path, "PRIVAT", ablage=_year("tax"))
    _doc(db_session, tmp_path, "HAUS", ablage=_year("service_charges", "property", property="Gartenweg"))
    rows = binder.candidates(db_session, db_session.query(FileRecord), YEAR)
    scopes = binder.scopes_of(rows, "de")
    assert [s["label"] for s in scopes] == ["Alles", "Privat", "Immobilie Gartenweg"]
    sections = binder.build_sections(rows, YEAR, scopes[2]["key"], "de")
    assert [s.title for s in sections] == ["Hausgeld und Nebenkosten"]
    both = binder.build_sections(rows, YEAR, binder.SCOPE_ALL, "de")
    assert [s.title for s in both] == ["Privat – Steuer", "Immobilie Gartenweg – Hausgeld und Nebenkosten"]


def test_missing_file_keeps_the_index_right(fixture_year: Session, tmp_path: Path) -> None:
    sections = _sections(fixture_year)
    record = fixture_year.query(FileRecord).filter(FileRecord.original_filename == "BELEG.pdf").one()
    Path(record.processed_file_path).unlink()
    reader = _render(fixture_year, sections, tmp_path)
    assert len(reader.pages) == 20


# --------------------------------------------------------------------------- API and access


@pytest.fixture
def signed_in(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("app.auth.get_current_user", lambda request: {"sub": "alice"})
    monkeypatch.setattr("app.tasks.binder_export.build_binder.delay", lambda export_id: None)


def test_api_flow(client: TestClient, fixture_year: Session, signed_in) -> None:
    preview = client.get("/api/binders/preview", params={"year": YEAR}, headers={"Accept-Language": "de"}).json()
    assert preview["page_count"] == 20 and preview["document_count"] == 4
    assert [s["title"] for s in preview["all_sections"]] == ["Steuer", "Rechnungen und Belege", "Bank"]
    # Bob's document is never counted.
    assert all("FREMD" not in d["title"] for s in preview["sections"] for d in s["documents"])
    less = client.get("/api/binders/preview", params={"year": YEAR, "exclude": f"T{YEAR}-p-bank"}).json()
    assert less["document_count"] == 3 and len(less["all_sections"]) == 3
    assert [s["selected"] for s in less["all_sections"]] == [True, True, False]

    started = client.post("/api/binders", json={"year": YEAR, "order": "newest"})
    assert started.status_code == 202
    export_id = started.json()["id"]
    assert client.get(f"/api/binders/{export_id}/download").status_code == 409
    assert binder.run_export(fixture_year, export_id) == "ready"
    response = client.get(f"/api/binders/{export_id}/download")
    assert response.status_code == 200 and response.headers["content-type"] == "application/pdf"
    assert client.get(f"/api/binders/{export_id}").json()["page_count"] == 20


def test_empty_year_and_unknown_scope(client: TestClient, db_session: Session, signed_in) -> None:
    preview = client.get("/api/binders/preview", params={"year": 2001}).json()
    assert preview["page_count"] == 0 and preview["scopes"][0]["key"] == "all"
    assert client.post("/api/binders", json={"year": 2001}).status_code == 409
    assert client.post("/api/binders", json={"year": YEAR, "scope": "property:abcdef"}).status_code == 404


def test_other_users_binder_is_not_reachable(client: TestClient, fixture_year: Session, signed_in) -> None:
    rows = binder.candidates(fixture_year, fixture_year.query(FileRecord).filter(FileRecord.owner_id == "bob"), YEAR)
    plan = binder.plan_of(binder.build_sections(rows, YEAR, binder.SCOPE_ALL, "de"))
    export = binder.create_export(fixture_year, "bob", YEAR, "all", "oldest", "de", plan)
    binder.run_export(fixture_year, export.id)
    assert client.get(f"/api/binders/{export.id}").status_code == 404
    assert client.get(f"/api/binders/{export.id}/download").status_code == 404


def test_worker_skips_documents_of_another_owner(fixture_year: Session, tmp_path: Path) -> None:
    """A plan that names a file the owner does not own renders a blank instead of its pages."""
    bob = fixture_year.query(FileRecord).filter(FileRecord.owner_id == "bob").one()
    plan = {"sections": [{"key": f"T{YEAR}-p-tax", "title": "Steuer",
                          "documents": [{"file_id": bob.id, "title": "x", "date": None, "pages": 1}]}]}  # fmt: skip
    export = binder.create_export(fixture_year, "alice", YEAR, "all", "oldest", "de", plan)
    assert binder.run_export(fixture_year, export.id) == "ready"
    texts = _texts(PdfReader(fixture_year.get(BinderExport, export.id).file_path))
    assert not any("FREMD" in t for t in texts)


def test_expired_binders_are_deleted(fixture_year: Session) -> None:
    plan = binder.plan_of(_sections(fixture_year))
    export = binder.create_export(fixture_year, "alice", YEAR, "all", "oldest", "de", plan)
    binder.run_export(fixture_year, export.id)
    path = Path(fixture_year.get(BinderExport, export.id).file_path)
    assert path.is_file()
    later = dt.datetime.now(dt.timezone.utc) + dt.timedelta(hours=25)
    assert binder.delete_expired(fixture_year, now=later) == 1
    assert not path.exists() and fixture_year.get(BinderExport, export.id) is None


def test_page_renders(client: TestClient, signed_in) -> None:
    response = client.get("/binder?year=2026")
    assert response.status_code == 200 and "yearBinder(2026)" in response.text


def test_rotated_page_is_stamped_upright(db_session: Session, tmp_path: Path) -> None:
    record = _doc(db_session, tmp_path, "QUER", ablage=_year("tax"))
    reader = PdfReader(record.processed_file_path)
    from pypdf import PdfWriter

    writer = PdfWriter(clone_from=reader)
    writer.pages[0].rotate(90)
    writer.write(record.processed_file_path)
    out = _render(db_session, _sections(db_session), tmp_path)
    page = out.pages[6]
    assert int(page.get("/Rotate") or 0) % 360 == 0
    assert float(page.mediabox.width) > float(page.mediabox.height)
    assert "Nr. 1.1" in (page.extract_text() or "")
