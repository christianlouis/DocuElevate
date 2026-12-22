"""Tax folder (#1530): visibility, sums, hints, export ZIP, download link, expiry and cleanup."""

import csv
import datetime as dt
import io
import json
import zipfile
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from pypdf import PdfReader
from sqlalchemy.orm import Session

from app.config import settings
from app.models import FileRecord, FileShare, TaxExport, TaxItem
from app.utils import tax_folder as tf
from app.utils.tribe_scope import ensure_document_scope
from app.views import calendar_feed as feed_view

NOW = dt.datetime(2027, 3, 1, 10, 0, tzinfo=dt.timezone.utc)


@pytest.fixture(autouse=True)
def _env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(settings, "multi_user_enabled", True)
    monkeypatch.setattr(settings, "workdir", str(tmp_path))
    feed_view._hits.clear()


def _doc(
    db: Session, tmp_path: Path, owner: str = "alice", name: str = "Spende.pdf", title: str = "Spende"
) -> FileRecord:
    tenant, tribe = ensure_document_scope(db, owner)
    path = tmp_path / "processed" / f"{owner}-{name}"
    path.parent.mkdir(exist_ok=True)
    path.write_bytes(b"%PDF-1.4 fake " + name.encode())
    record = FileRecord(
        filehash=f"h-{owner}-{db.query(FileRecord).count()}",
        original_filename=name,
        local_filename=name,
        processed_file_path=str(path),
        document_title=title,
        owner_id=owner,
        tenant_id=tenant,
        tribe_id=tribe,
        file_size=1,
        ai_metadata=json.dumps({"correspondent": "Tierhilfe", "filename": "2026-05-12_Spende"}),
    )
    db.add(record)
    db.commit()
    return record


def _item(db, record, category="donations", year=2026, status="confirmed", cents=12000, person="alice"):
    item = TaxItem(
        file_id=record.id, owner_id=record.owner_id, person_owner_id=person, tax_year=year,
        category=category, amount_cents=cents, status=status, source="user",
    )  # fmt: skip
    db.add(item)
    db.commit()
    return item


def test_visibility_own_and_shared_but_not_others(db_session: Session, tmp_path: Path) -> None:
    mine = _doc(db_session, tmp_path, "alice")
    theirs = _doc(db_session, tmp_path, "bob")
    shared = _doc(db_session, tmp_path, "carol")
    _item(db_session, mine)
    _item(db_session, theirs, person="bob")
    _item(db_session, shared, person="carol")
    db_session.add(FileShare(file_id=shared.id, owner_id="carol", shared_with_user_id="alice", role="viewer"))
    db_session.commit()
    ids = {rec.owner_id for _, rec in tf.visible_rows(db_session, "alice")}
    assert ids == {"alice", "carol"}
    assert {p["key"] for p in tf.persons_of(tf.visible_rows(db_session, "alice"), "alice")} == {"alice", "carol"}


def test_folder_sums_to_check_and_rejected(db_session: Session, tmp_path: Path) -> None:
    doc = _doc(db_session, tmp_path)
    _item(db_session, doc, cents=10000)
    _item(db_session, doc, cents=2500, status="suggested")
    _item(db_session, doc, category="health", cents=999, status="rejected")
    rows = tf.visible_rows(db_session, "alice")
    data = tf.folder_for(rows, 2026, "alice")
    assert [s["category"] for s in data["categories"]] == ["donations"]
    section = data["categories"][0]
    assert section["confirmed_cents"] == 10000 and section["suggested_cents"] == 2500
    assert len(data["to_check"]) == 1 and data["to_check"][0]["correspondent"] == "Tierhilfe"
    assert data["to_check"][0]["date"] == "2026-05-12"


def test_hints_are_modest_and_rule_based(db_session: Session, tmp_path: Path) -> None:
    doc = _doc(db_session, tmp_path)
    _item(db_session, doc, "wage_statement", 2025)
    _item(db_session, doc, "donations", 2025)
    rows = tf.visible_rows(db_session, "alice")
    kinds = {h["kind"]: h for h in tf.hints_for(rows, 2026, "alice")}
    assert set(kinds) == {"wage_statement", "donations"} and kinds["donations"]["names"] == ["Tierhilfe"]
    _item(db_session, doc, "wage_statement", 2026)
    rows = tf.visible_rows(db_session, "alice")
    assert {h["kind"] for h in tf.hints_for(rows, 2026, "alice")} == {"donations"}


def test_page_data_for_500_items_never_reads_files(db_session: Session, tmp_path: Path, monkeypatch) -> None:
    doc = _doc(db_session, tmp_path)
    db_session.add_all(
        TaxItem(file_id=doc.id, owner_id="alice", person_owner_id="alice", tax_year=2026, category="other",
                amount_cents=1, status="suggested", source="ai")
        for _ in range(500)
    )  # fmt: skip
    db_session.commit()
    monkeypatch.setattr(Path, "read_bytes", lambda self: pytest.fail("file read"))
    data = tf.folder_for(tf.visible_rows(db_session, "alice"), 2026, "alice")
    assert len(data["to_check"]) == 500


def _zip(export: TaxExport) -> zipfile.ZipFile:
    return zipfile.ZipFile(export.file_path)


def test_export_contains_exactly_the_confirmed_items_with_correct_sums(db_session: Session, tmp_path: Path) -> None:
    a = _doc(db_session, tmp_path, name="a.pdf", title="Spende A")
    b = _doc(db_session, tmp_path, name="b.pdf", title="Spende B")
    c = _doc(db_session, tmp_path, name="c.pdf", title="Noch offen")
    d = _doc(db_session, tmp_path, name="d.pdf", title="Anderes Jahr")
    e = _doc(db_session, tmp_path, "bob", name="e.pdf", title="Bobs")
    _item(db_session, a, cents=10000)
    _item(db_session, b, cents=2550)
    _item(db_session, c, status="suggested")
    _item(db_session, d, year=2025)
    _item(db_session, e, person="bob")
    export = tf.create_export(db_session, "alice", 2026, "alice", False, NOW)
    assert tf.run_export(db_session, export.id) == "ready"
    db_session.refresh(export)
    assert export.item_count == 2
    with _zip(export) as archive:
        names = archive.namelist()
        assert sorted(n for n in names if "/" in n) == ["Spenden/alice-a.pdf", "Spenden/alice-b.pdf"]
        rows = list(csv.reader(io.StringIO(archive.read("Uebersicht.csv").decode("utf-8-sig")), delimiter=";"))
        assert rows[0][0] == "Kategorie" and len(rows) == 3
        assert {r[4] for r in rows[1:]} == {"100,00", "25,50"}
        text = "\n".join(p.extract_text() for p in PdfReader(io.BytesIO(archive.read("Uebersicht.pdf"))).pages)
        assert "Spenden: 2 Belege, Summe 125,50 EUR" in text
    unchecked = tf.create_export(db_session, "alice", 2026, "alice", True, NOW)
    tf.run_export(db_session, unchecked.id)
    db_session.refresh(unchecked)
    assert unchecked.item_count == 3


def test_zip_names_are_sanitised_and_outside_files_are_never_read(db_session: Session, tmp_path: Path) -> None:
    doc = _doc(db_session, tmp_path, name="x.pdf")
    outside = tmp_path.parent / "outside-secret.pdf"
    outside.write_bytes(b"secret")
    doc.processed_file_path = str(outside)
    doc.original_file_path = None
    nasty = _doc(db_session, tmp_path, name="..%2f..%2fevil.pdf")
    _item(db_session, doc)
    _item(db_session, nasty)
    export = tf.create_export(db_session, "alice", 2026, "alice", False, NOW)
    tf.run_export(db_session, export.id)
    db_session.refresh(export)
    with _zip(export) as archive:
        for name in archive.namelist():
            assert ".." not in name.split("/") and not name.startswith("/") and "\\" not in name
        assert not any(b"secret" in archive.read(n) for n in archive.namelist())


def test_csv_cells_cannot_start_a_formula() -> None:
    assert tf.csv_cell("=1+1") == "'=1+1" and tf.csv_cell("Normal") == "Normal" and tf.csv_cell(None) == ""


def test_pdf_writer_handles_umlauts_brackets_and_many_pages() -> None:
    lines = [f"Zeile {i} (Müller) \\ ß" for i in range(130)]
    reader = PdfReader(io.BytesIO(tf.simple_pdf(lines)))
    assert len(reader.pages) == 3 and "Müller" in reader.pages[0].extract_text()


def test_download_link_expiry_and_cleanup_with_frozen_clock(db_session: Session, tmp_path: Path) -> None:
    _item(db_session, _doc(db_session, tmp_path))
    export = tf.create_export(db_session, "alice", 2026, "alice", False, NOW)
    tf.run_export(db_session, export.id)
    db_session.refresh(export)
    token = tf.share_export(db_session, export, 48, NOW)  # cannot outlive the file
    assert tf.export_for_token(db_session, token, NOW + dt.timedelta(hours=23)) is not None
    assert tf.export_for_token(db_session, token, NOW + dt.timedelta(hours=25)) is None
    assert tf.export_for_token(db_session, "wrong", NOW) is None
    path = Path(export.file_path)
    assert path.exists()
    assert tf.delete_expired(db_session, NOW + dt.timedelta(hours=23)) == 0 and path.exists()
    assert tf.delete_expired(db_session, NOW + dt.timedelta(hours=24, minutes=1)) == 1
    assert not path.exists() and db_session.query(TaxExport).count() == 0


def test_token_is_stored_hashed(db_session: Session, tmp_path: Path) -> None:
    _item(db_session, _doc(db_session, tmp_path))
    export = tf.create_export(db_session, "alice", 2026, "alice", False)
    tf.run_export(db_session, export.id)
    token = tf.share_export(db_session, export, 1)
    assert token not in str(export.share_token_hash) and export.share_token_hash == tf.hash_token(token)


@pytest.fixture
def signed_in(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("app.auth.get_current_user", lambda request: {"sub": "alice"})
    monkeypatch.setattr("app.api.tax_folder.build_tax_export.delay", lambda export_id: None)


def test_api_flow_and_public_download(client: TestClient, db_session: Session, tmp_path: Path, signed_in) -> None:
    doc = _doc(db_session, tmp_path)
    _item(db_session, doc, status="suggested")
    body = client.get("/api/tax-folder", params={"year": 2026}).json()
    assert body["years"] == [2026] and len(body["to_check"]) == 1 and body["persons"][0]["me"] is True
    assert client.post("/api/tax-folder/bulk-confirm", json={"year": 2026, "person": "alice"}).json() == {
        "confirmed": 1
    }
    started = client.post("/api/tax-folder/exports", json={"year": 2026, "person": "alice"})
    assert started.status_code == 202
    export_id = started.json()["id"]
    assert client.get(f"/api/tax-folder/exports/{export_id}/download").status_code == 409
    tf.run_export(db_session, export_id)
    assert client.get(f"/api/tax-folder/exports/{export_id}/download").headers["content-type"] == "application/zip"
    link = client.post(f"/api/tax-folder/exports/{export_id}/share", json={"hours": 24}).json()["url"]
    token = link.rsplit("/", 1)[1]
    assert client.get(f"/tax-export/{token}").status_code == 200
    assert client.get("/tax-export/nope").status_code == 404


def test_other_members_cannot_open_or_export_my_folder(
    client: TestClient, db_session: Session, tmp_path, signed_in
) -> None:
    bob_doc = _doc(db_session, tmp_path, "bob")
    _item(db_session, bob_doc, person="bob")
    assert client.get("/api/tax-folder", params={"year": 2026, "person": "bob"}).json()["categories"] == []
    assert client.post("/api/tax-folder/exports", json={"year": 2026, "person": "bob"}).status_code == 404
    export = tf.create_export(db_session, "bob", 2026, "bob", False)
    tf.run_export(db_session, export.id)
    assert client.get(f"/api/tax-folder/exports/{export.id}").status_code == 404
    assert client.get(f"/api/tax-folder/exports/{export.id}/download").status_code == 404
    assert client.post(f"/api/tax-folder/exports/{export.id}/share", json={}).status_code == 404


def test_pages_render(client: TestClient, signed_in) -> None:
    assert client.get("/tax/2026").status_code == 200
    assert client.get("/tax", follow_redirects=False).status_code == 302


def test_download_path_is_masked_in_logs() -> None:
    from app.utils.log_masking import mask_feed_path

    assert "sekret" not in mask_feed_path("GET /tax-export/sekret HTTP/1.1")


def test_translations_match() -> None:
    base = Path(__file__).resolve().parent.parent / "frontend" / "translations"

    def keys(lang: str) -> set[str]:
        data = json.loads((base / f"{lang}.json").read_text(encoding="utf-8"))
        return {k for k in data if k.startswith("tax_folder.") or k == "index.tax_link"}

    # New English texts reach the other languages through the sync job, so a language may lag but never has extras.
    assert len(keys("en")) >= 20 and keys("de") <= keys("en")
