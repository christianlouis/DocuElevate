"""DATEV export (#1622): only confirmed business receipts, DATEV XML online layout v6.0, dry run, access. Invented data."""

from __future__ import annotations

import json
import zipfile
from pathlib import Path
from xml.etree import ElementTree as ET  # noqa: F401 - tag constants only

import pytest
from defusedxml import ElementTree as SafeET
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.config import settings
from app.models import FileRecord, TaxExport, TaxItem
from app.utils import datev_export as dx
from app.utils import tax_folder as tf
from app.utils.tribe_scope import ensure_document_scope

D = f"{{{dx.DOCUMENT_NS}}}"
L = f"{{{dx.LEDGER_NS}}}"
XSI_TYPE = f"{{{dx.XSI_NS}}}type"
#: The element order of ``accountsPayableLedger`` in the DATEV schema (subset DocuElevate fills).
SCHEMA_ORDER = ["date", "amount", "accountNo", "costCategoryId", "tax", "currencyCode", "invoiceId", "bookingText",
                "partyId", "internalInvoiceId", "exchangeRate", "dueDate", "bpAccountNo", "deliveryDate",
                "supplierName", "supplierCity"]  # fmt: skip


@pytest.fixture(autouse=True)
def _env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(settings, "multi_user_enabled", True)
    monkeypatch.setattr(settings, "workdir", str(tmp_path))


def _doc(db: Session, tmp_path: Path, label: str, date: str | None = "2026-11-03", owner: str = "alice",
         file: bool = True, **meta) -> FileRecord:  # fmt: skip
    tenant, tribe = ensure_document_scope(db, owner)
    path = tmp_path / "processed" / f"{owner}-{label}.pdf"
    path.parent.mkdir(exist_ok=True)
    if file:
        path.write_bytes(b"%PDF-1.4 fake " + label.encode())
    metadata = {"correspondent": f"Lieferant {label}", "title": f"Rechnung {label}", **meta}
    if date:
        metadata["filename"] = f"{date}_{label}"
    record = FileRecord(filehash=f"h-{owner}-{label}", original_filename=f"{label}.pdf", local_filename=label,
                        processed_file_path=str(path), owner_id=owner, tenant_id=tenant, tribe_id=tribe,
                        file_size=1, ai_metadata=json.dumps(metadata))  # fmt: skip
    db.add(record)
    db.commit()
    return record


def _item(db: Session, record: FileRecord, purpose: str | None = "business", status: str = "confirmed",
          cents: int | None = 11900, person: str = "alice", year: int = 2026) -> TaxItem:  # fmt: skip
    item = TaxItem(file_id=record.id, owner_id=record.owner_id, person_owner_id=person, tax_year=year,
                   category="business_expense", amount_cents=cents, status=status, source="user", purpose=purpose)  # fmt: skip
    db.add(item)
    db.commit()
    return item


@pytest.fixture
def year(db_session: Session, tmp_path: Path) -> Session:
    """Alice 2026: three business receipts (one an e-invoice), plus what must stay out."""
    camera = _doc(db_session, tmp_path, "KAMERA", reference_number="RE-2026-4711",
                  monetary_amounts=[{"label": "net", "amount_cents": 10000}, {"label": "tax", "amount_cents": 1900},
                                    {"label": "gross", "amount_cents": 11900}])  # fmt: skip
    _item(db_session, camera)
    _item(db_session, _doc(db_session, tmp_path, "ADOBE", "2026-11-20"), cents=2379)
    _item(db_session, _doc(db_session, tmp_path, "BAHN", "2026-03-14"), cents=4990)
    # Out: private, suggested only, other year, no amount (left out with reason), another person's receipt.
    _item(db_session, _doc(db_session, tmp_path, "ZAHNARZT"), purpose="private")
    _item(db_session, _doc(db_session, tmp_path, "VORSCHLAG"), status="suggested")
    _item(db_session, _doc(db_session, tmp_path, "ALT", "2025-12-01"), year=2025)
    _item(db_session, _doc(db_session, tmp_path, "OHNEBETRAG"), cents=None)
    bob = _doc(db_session, tmp_path, "FREMD", owner="bob")
    _item(db_session, bob, person="bob")
    return db_session


def _receipts(db: Session, month: int | None = None, owner: str = "alice") -> list[dx.Receipt]:
    return tf.datev_receipts(db, owner, 2026, owner, month)


def test_only_confirmed_business_receipts_of_the_person(year: Session) -> None:
    receipts = _receipts(year)
    assert [r.supplier for r in receipts if r.exportable] == ["Lieferant BAHN", "Lieferant KAMERA", "Lieferant ADOBE"]
    assert [(r.supplier, r.problems) for r in receipts if not r.exportable] == [("Lieferant OHNEBETRAG", ["no_amount"])]
    assert [r.supplier for r in _receipts(year, month=3)] == ["Lieferant BAHN"]
    assert all("FREMD" not in r.supplier for r in _receipts(year))
    assert [r.supplier for r in _receipts(year, owner="bob")] == ["Lieferant FREMD"]


def test_own_invoices_never_go_in_as_incoming_ones(year: Session, tmp_path: Path) -> None:
    item = _item(year, _doc(year, tmp_path, "EIGENE"))
    item.category = "business_income"
    year.commit()
    own = next(r for r in _receipts(year) if r.supplier == "Lieferant EIGENE")
    assert own.problems == ["own_invoice"] and not own.exportable


def test_values_from_the_receipt(year: Session) -> None:
    camera = next(r for r in _receipts(year) if r.supplier == "Lieferant KAMERA")
    assert (camera.date, camera.amount_cents, camera.invoice_id, camera.tax_rate, camera.currency) == (
        "2026-11-03", 11900, "RE-2026-4711", 19, "EUR")  # fmt: skip
    assert (
        dx.tax_rate({"monetary_amounts": [{"label": "net", "amount_cents": 100}, {"label": "tax", "amount_cents": 13}]})
        is None
    )
    assert dx.tax_rate({}) is None


def test_zip_layout_matches_datev_xml_online(year: Session, tmp_path: Path) -> None:
    target = tmp_path / "datev.zip"
    assert dx.write_zip(_receipts(year), target) == 3
    with zipfile.ZipFile(target) as archive:
        names = set(archive.namelist())
        root = SafeET.fromstring(archive.read("document.xml"))
        assert root.tag == f"{D}archive" and root.get("version") == "6.0"
        assert root.get(f"{{{dx.XSI_NS}}}schemaLocation").endswith(dx.DOCUMENT_XSD)
        assert root.find(f"{D}header/{D}date") is not None
        documents = root.findall(f"{D}content/{D}document")
        assert len(documents) == 3
        for document in documents:
            ledger_ext, file_ext = document.findall(f"{D}extension")
            assert ledger_ext.get(XSI_TYPE) == "accountsPayableLedger" and file_ext.get(XSI_TYPE) == "File"
            assert ledger_ext.get("datafile") in names and file_ext.get("name") in names
            props = {p.get("key"): p.get("value") for p in ledger_ext.findall(f"{D}property")}
            assert props["3"] == "Eingangsrechnungen" and len(props["1"]) == 7
            ledger = SafeET.fromstring(archive.read(ledger_ext.get("datafile")))
            assert ledger.tag == f"{L}LedgerImport" and ledger.get("version") == "6.0"
            entry = ledger.find(f"{L}consolidate/{L}accountsPayableLedger")
            tags = [child.tag.removeprefix(L) for child in entry]
            assert tags == sorted(tags, key=SCHEMA_ORDER.index), tags
            assert {"date", "amount", "currencyCode"} <= set(tags)
            assert "accountNo" not in tags  # DocuElevate does not book
            consolidate = ledger.find(f"{L}consolidate")
            assert consolidate.get("consolidatedAmount") == entry.findtext(f"{L}amount")
        camera = next(n for n in names if n.endswith(".xml") and b"RE-2026-4711" in archive.read(n))
        entry = SafeET.fromstring(archive.read(camera)).find(f"{L}consolidate/{L}accountsPayableLedger")
        assert entry.findtext(f"{L}amount") == "119.00" and entry.findtext(f"{L}tax") == "19.00"
        assert entry.findtext(f"{L}invoiceId") == "RE-2026-4711"
        assert all(len(e.text or "") <= dx.LIMITS.get(e.tag.removeprefix(L), 999) for e in entry)
        assert not any("ZAHNARZT" in n or "FREMD" in n for n in names)


def test_long_values_are_cut(tmp_path: Path) -> None:
    receipt = dx.Receipt(item_id=1, file_id=1, date="2026-01-01", amount_cents=100, currency="EUR",
                         supplier="S" * 50, invoice_id="I" * 36, title="T" * 120, tax_rate=None, source=None)  # fmt: skip
    entry = SafeET.fromstring(dx.ledger_xml(receipt)).find(f"{L}consolidate/{L}accountsPayableLedger")
    assert len(entry.findtext(f"{L}bookingText")) == 60


def test_worker_builds_datev_zip(year: Session) -> None:
    export = tf.create_export(year, "alice", 2026, "alice", False, export_format="datev", month=11)
    assert tf.run_export(year, export.id) == "ready"
    export = year.get(TaxExport, export.id)
    assert export.item_count == 2 and tf.download_name(export) == "DATEV-Belege-2026-11.zip"
    with zipfile.ZipFile(export.file_path) as archive:
        assert "document.xml" in archive.namelist()


# --------------------------------------------------------------------------- API and access


def _as(monkeypatch: pytest.MonkeyPatch, user: str) -> None:
    monkeypatch.setattr("app.auth.get_current_user", lambda request: {"sub": user})


def test_api_preview_and_export(client: TestClient, year: Session, monkeypatch: pytest.MonkeyPatch) -> None:
    _as(monkeypatch, "alice")
    queued: list[int] = []
    monkeypatch.setattr("app.api.tax_folder.build_tax_export.delay", queued.append)
    preview = client.get("/api/tax-folder/datev-preview", params={"year": 2026, "person": "alice"}).json()
    assert preview["count"] == 3 and preview["total_cents"] == 11900 + 2379 + 4990
    assert [r["problems"] for r in preview["left_out"]] == [["no_amount"]]
    response = client.post("/api/tax-folder/exports", json={"year": 2026, "person": "alice", "format": "datev",
                                                            "month": 11})  # fmt: skip
    assert response.status_code == 202 and response.json()["format"] == "datev" and response.json()["month"] == 11
    assert tf.run_export(year, queued[0]) == "ready"
    download = client.get(f"/api/tax-folder/exports/{queued[0]}/download")
    assert download.status_code == 200 and "DATEV-Belege-2026-11.zip" in download.headers["content-disposition"]
    empty = client.post(
        "/api/tax-folder/exports", json={"year": 2026, "person": "alice", "format": "datev", "month": 1}
    )
    assert empty.status_code == 409
    bad = client.post("/api/tax-folder/exports", json={"year": 2026, "person": "alice", "format": "csv"})
    assert bad.status_code == 422
    assert client.get("/tax/2026").status_code == 200


def test_second_user_and_tribe_get_nothing(client: TestClient, year: Session, monkeypatch: pytest.MonkeyPatch) -> None:
    _as(monkeypatch, "carol")  # own account and Tribe, no receipts
    ensure_document_scope(year, "carol")
    preview = client.get("/api/tax-folder/datev-preview", params={"year": 2026, "person": "alice"}).json()
    assert preview["count"] == 0 and preview["receipts"] == [] and preview["left_out"] == []
    assert (
        client.post("/api/tax-folder/exports", json={"year": 2026, "person": "alice", "format": "datev"}).status_code
        == 404
    )
    _as(monkeypatch, "bob")  # another Tribe with own receipts sees only his own
    bob = client.get("/api/tax-folder/datev-preview", params={"year": 2026, "person": "bob"}).json()
    assert [r["supplier"] for r in bob["receipts"]] == ["Lieferant FREMD"]
    alice_export = tf.create_export(year, "alice", 2026, "alice", False, export_format="datev")
    assert client.get(f"/api/tax-folder/exports/{alice_export.id}").status_code == 404
