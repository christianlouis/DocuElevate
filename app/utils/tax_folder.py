"""The tax folder (#1529 items, #1530 folder): what a person sees per year, hints, and the export ZIP.

Visibility: a person sees the items on their own documents and on documents shared with them.  Tax items never
widen access to a document, and a Tribe admin gets no extra view.  The ZIP is built from the confirmed items
(or all with ``include_unchecked``), kept for 24 hours and then deleted together with its download link.
No amounts or file names are written to a log line.
"""

from __future__ import annotations

import csv
import datetime as dt
import hashlib
import io
import json
import logging
import os
import secrets
import zipfile
from pathlib import Path
from typing import Any

from fastapi import Request
from sqlalchemy import func
from sqlalchemy.orm import Session

from app.config import settings
from app.models import FileRecord, FileShare, TaxExport, TaxItem
from app.utils.filename_utils import sanitize_filename
from app.utils.paperless_fields import document_date
from app.utils.protection import LEVEL_E
from app.utils.start_page import own_files
from app.utils.tax_categories import FOLDER_NAMES_DE, PURPOSE_NAMES_DE, categories, share_of
from app.utils.tax_learning import similar_key
from app.utils.tax_places import names_by_key, section_of
from app.utils.upcoming import _correspondent

logger = logging.getLogger(__name__)

EXPORT_LIFETIME = dt.timedelta(hours=24)
MAX_ROWS = 5000
HOUSEHOLD = "household"
OVERVIEW_PDF = "Uebersicht.pdf"
OVERVIEW_CSV = "Uebersicht.csv"


def _as_utc(value: dt.datetime) -> dt.datetime:
    return value if value.tzinfo else value.replace(tzinfo=dt.timezone.utc)


def person_key(person_owner_id: str | None) -> str:
    """Return the key of a person tab; ``household`` stands for items without a person."""
    return person_owner_id or HOUSEHOLD


def visible_rows(
    db: Session, owner_id: str | None, request: Request | None = None, years: tuple[int, ...] | None = None
) -> list[tuple[TaxItem, FileRecord]]:
    """Items on documents the user owns or that are shared with them and not private, newest year first."""
    base = db.query(TaxItem, FileRecord).join(FileRecord, TaxItem.file_id == FileRecord.id)
    if years:
        base = base.filter(TaxItem.tax_year.in_(years))
    if request is not None:
        own = own_files(base, request, owner_id)
    else:
        own = base.filter(FileRecord.owner_id == owner_id) if settings.multi_user_enabled else base
    rows = {item.id: (item, rec) for item, rec in own.limit(MAX_ROWS).all()}
    if owner_id:
        shared = base.join(FileShare, FileShare.file_id == FileRecord.id).filter(
            FileShare.shared_with_user_id == owner_id,
            # The owner's privacy wins over an older share, as everywhere else. Level E is always private.
            FileRecord.is_private.is_(False),
            func.coalesce(FileRecord.protection_level, "") != LEVEL_E,
        )
        rows.update({item.id: (item, rec) for item, rec in shared.limit(MAX_ROWS).all()})
    return sorted(rows.values(), key=lambda r: (-r[0].tax_year, r[0].category, r[0].id))


def _metadata(record: FileRecord) -> dict[str, Any]:
    try:
        data = json.loads(record.ai_metadata or "{}")
    except (TypeError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def item_row(item: TaxItem, record: FileRecord) -> dict[str, Any]:
    """One row of the page: the item with the document's date, correspondent and title."""
    return {
        "id": item.id,
        "file_id": record.id,
        "category": item.category,
        "status": item.status,
        "amount_cents": item.amount_cents,
        "share_percent": 100 if item.share_percent is None else int(item.share_percent),
        "counted_cents": share_of(item.amount_cents, item.share_percent),
        "purpose": item.purpose,
        "project_label": item.project_label,
        "reason": item.reason,
        "travel_kind": item.travel_kind,
        "source": item.source,
        "advice": item.advice,
        "advice_out": bool(item.advice_out),
        "advice_reason": item.advice_reason,
        "similar": similar_key(_metadata(record), item.project_label),
        "person": person_key(item.person_owner_id),
        "date": document_date(_metadata(record)),
        "correspondent": _correspondent(record),
        "title": record.document_title or record.original_filename or f"#{record.id}",
    }


def years_of(rows: list[tuple[TaxItem, FileRecord]]) -> list[int]:
    """Every year with at least one item, newest first."""
    return sorted({int(item.tax_year) for item, _ in rows}, reverse=True)


def persons_of(rows: list[tuple[TaxItem, FileRecord]], me: str | None) -> list[dict[str, Any]]:
    """Person tabs: me first, then the others, the household last."""
    keys = {person_key(item.person_owner_id) for item, _ in rows}
    mine = person_key(me)
    ordered = ([mine] if mine in keys else []) + sorted(k for k in keys if k not in (mine, HOUSEHOLD))
    ordered += [HOUSEHOLD] if HOUSEHOLD in keys and mine != HOUSEHOLD else []
    return [{"key": k, "me": k == mine, "household": k == HOUSEHOLD} for k in ordered]


def folder_for(
    rows: list[tuple[TaxItem, FileRecord]], year: int, person: str, me: str | None = None, purpose: str | None = None
) -> dict[str, Any]:
    """Build the page data for one year and person: a to-check list and the categories with sums.

    Sums count the share of each amount (#1581).  *purpose* keeps only items with that purpose.
    """
    wanted = [(i, r) for i, r in rows if i.tax_year == year and person_key(i.person_owner_id) == person]
    if purpose:
        wanted = [(i, r) for i, r in wanted if i.purpose == purpose]
    to_check = [item_row(i, r) for i, r in wanted if i.status == "suggested"]
    sections = []
    for category in categories():
        items = [item_row(i, r) for i, r in wanted if i.category == category and i.status != "rejected"]
        if not items:
            continue
        sections.append(
            {
                "category": category,
                "count": len(items),
                "confirmed_cents": sum(x["counted_cents"] or 0 for x in items if x["status"] == "confirmed"),
                "suggested_cents": sum(x["counted_cents"] or 0 for x in items if x["status"] == "suggested"),
                "items": items,
            }
        )
    return {"year": year, "person": person, "purpose": purpose, "to_check": to_check, "categories": sections}


def hints_for(rows: list[tuple[TaxItem, FileRecord]], year: int, person: str) -> list[dict[str, Any]]:
    """Modest, rule-based hints: something existed last year but not this year.  Hints only, never claims."""
    live = [(i, r) for i, r in rows if i.status != "rejected" and person_key(i.person_owner_id) == person]
    this = [(i, r) for i, r in live if i.tax_year == year]
    last = [(i, r) for i, r in live if i.tax_year == year - 1]
    hints: list[dict[str, Any]] = []
    if any(i.category == "wage_statement" for i, _ in last) and not any(
        i.category == "wage_statement" for i, _ in this
    ):
        hints.append({"kind": "wage_statement", "names": []})
    seen = {(_correspondent(r) or "").lower() for i, r in this if i.category == "donations"}
    missing = sorted(
        {c for i, r in last if i.category == "donations" for c in [_correspondent(r)] if c and c.lower() not in seen}
    )
    if missing:
        hints.append({"kind": "donations", "names": missing[:10]})
    return hints


# --- export --------------------------------------------------------------------------------------------------


def csv_cell(value: Any) -> str:
    """Guard a CSV cell against spreadsheet formulas."""
    text = "" if value is None else str(value)
    return "'" + text if text[:1] in ("=", "+", "-", "@", "\t", "\r") else text


def money_text(cents: int | None) -> str:
    return "" if cents is None else f"{cents / 100:.2f}".replace(".", ",")


def simple_pdf(lines: list[str]) -> bytes:
    """Write a plain text PDF (Helvetica, WinAnsi) without a PDF library; lines are cut at 105 characters."""
    per_page = 54
    pages = [lines[i : i + per_page] for i in range(0, len(lines), per_page)] or [[]]
    count = len(pages)
    objects: dict[int, bytes] = {
        1: b"<< /Type /Catalog /Pages 2 0 R >>",
        2: (
            "<< /Type /Pages /Kids [" + " ".join(f"{4 + 2 * i} 0 R" for i in range(count)) + f"] /Count {count} >>"
        ).encode(),
        3: b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /Encoding /WinAnsiEncoding >>",
    }
    for index, page in enumerate(pages):
        content = b"BT /F1 9 Tf 40 800 Td 14 TL\n"
        for line in page:
            text = line[:105].encode("cp1252", "replace")
            text = text.replace(b"\\", b"\\\\").replace(b"(", b"\\(").replace(b")", b"\\)")
            content += b"(" + text + b") Tj T*\n"
        content += b"ET"
        objects[4 + 2 * index] = (
            f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 595 842] /Resources << /Font << /F1 3 0 R >> >> "
            f"/Contents {5 + 2 * index} 0 R >>"
        ).encode()
        objects[5 + 2 * index] = (
            b"<< /Length " + str(len(content)).encode() + b" >>\nstream\n" + content + b"\nendstream"
        )
    out = bytearray(b"%PDF-1.4\n")
    offsets = {}
    for number in sorted(objects):
        offsets[number] = len(out)
        out += f"{number} 0 obj\n".encode() + objects[number] + b"\nendobj\n"
    xref = len(out)
    size = max(objects) + 1
    out += f"xref\n0 {size}\n0000000000 65535 f \n".encode()
    for number in range(1, size):
        out += f"{offsets[number]:010d} 00000 n \n".encode()
    out += f"trailer\n<< /Size {size} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode()
    return bytes(out)


def _inside_workdir(path: str | None) -> Path | None:
    if not path:
        return None
    root = Path(settings.workdir).resolve()
    candidate = Path(path).resolve()
    if root != candidate and root not in candidate.parents:
        return None
    return candidate if candidate.is_file() else None


def unique_name(used: set[str], folder: str, name: str) -> str:
    stem, dot, ext = name.rpartition(".")
    stem, ext = (stem, dot + ext) if dot else (name, "")
    candidate, n = f"{folder}/{name}", 1
    while candidate.lower() in used:
        n += 1
        candidate = f"{folder}/{stem}_{n}{ext}"
    used.add(candidate.lower())
    return candidate


def build_zip(db: Session, export: TaxExport) -> int:
    """Write the ZIP for ``export`` and return the number of items in it.

    Only confirmed items are included unless ``include_unchecked``.  Every name inside the ZIP is sanitised; files
    outside the work directory are never read.  A ``datev`` export holds the business receipts in the DATEV layout,
    a ``package`` the business payments with their receipts (#1618).
    """
    person = person_key(export.person_owner_id)
    if export.export_format == "datev":
        return _build_datev(db, export, person)
    if export.export_format == "package":
        from app.services.adviser_package import build

        return build(db, export)
    rows = [
        (i, r)
        for i, r in visible_rows(db, export.owner_id, years=(export.tax_year,))
        if person_key(i.person_owner_id) == person
        and (i.status == "confirmed" or (export.include_unchecked and i.status == "suggested"))
    ]
    target_dir = Path(settings.workdir) / "tax_exports"
    target_dir.mkdir(parents=True, exist_ok=True)
    target = target_dir / f"export-{export.id}-{secrets.token_hex(8)}.zip"
    used: set[str] = set()
    table: list[list[str]] = []
    totals: dict[tuple[str, str], int] = {}
    with zipfile.ZipFile(target, "w", zipfile.ZIP_DEFLATED) as archive:
        for item, record in rows:
            folder = sanitize_filename(FOLDER_NAMES_DE.get(item.category, item.category))
            section = section_of(str(item.category), item.project_label)
            if section:  # one folder per property, as the tax return asks for each one
                folder = f"{folder}/{sanitize_filename(section)}"
            source = _inside_workdir(record.processed_file_path) or _inside_workdir(record.original_file_path)
            arcname = ""
            if source is not None:
                arcname = unique_name(used, folder, sanitize_filename(source.name))
                archive.write(source, arcname)
            data = item_row(item, record)
            group = (str(item.category), section)
            totals[group] = totals.get(group, 0) + (data["counted_cents"] or 0)
            table.append(
                [str(item.category), data["date"] or "", data["correspondent"] or "", data["title"],
                 money_text(item.amount_cents), arcname, PURPOSE_NAMES_DE.get(item.purpose or "", ""),
                 data["project_label"] or "", str(data["share_percent"]), money_text(data["counted_cents"]),
                 data["reason"] or ""]
            )  # fmt: skip
        out = io.StringIO()
        writer = csv.writer(out, delimiter=";")
        writer.writerow(
            ["Kategorie", "Datum", "Absender", "Titel", "Betrag EUR", "Datei", "Zweck", "Objekt", "Anteil %",
             "Anteilig EUR", "Begründung"]
        )  # fmt: skip
        for row in table:
            writer.writerow([csv_cell(FOLDER_NAMES_DE.get(row[0], row[0]))] + [csv_cell(c) for c in row[1:]])
        archive.writestr(OVERVIEW_CSV, "\ufeff" + out.getvalue())
        whose = names_by_key(db, [str(export.person_owner_id)]).get(str(export.person_owner_id), {}).get("name")
        lines = [f"Steuermappe {export.tax_year}{f' {whose}' if whose else ''}"]
        lines += [f"Erstellt am {dt.date.today():%d.%m.%Y}", ""]
        order = {category: index for index, category in enumerate(categories())}
        for group in sorted(totals, key=lambda g: (order.get(g[0], len(order)), g[1])):
            part = [r for r in table if (r[0], section_of(r[0], r[7])) == group]
            title = " - ".join(filter(None, (FOLDER_NAMES_DE.get(group[0], group[0]), group[1])))
            lines.append(f"{title}: {len(part)} Belege, Summe {money_text(totals[group])} EUR")
            lines += [
                f"   {r[1]}  {r[2]}  {r[3]}  {r[4]}{f' ({r[8]} % = {r[9]})' if r[8] != '100' else ''}".rstrip()
                for r in part
            ]
            lines.append("")
        if not table:
            lines.append("Keine bestätigten Belege.")
        archive.writestr(OVERVIEW_PDF, simple_pdf(lines))
    export.file_path = str(target)
    return len(rows)


def source_of(record: FileRecord) -> Path | None:
    """Return the document's file inside the work directory: the processed copy, else the original."""
    return _inside_workdir(record.processed_file_path) or _inside_workdir(record.original_file_path)


def datev_receipts(
    db: Session, owner_id: str | None, year: int, person: str, month: int | None, request: Request | None = None
) -> list[Any]:
    """The business receipts of a person for the DATEV export (#1622), with what keeps one out."""
    from app.utils.datev_export import receipts_for

    rows = visible_rows(db, owner_id, request, years=(year,))
    return receipts_for(rows, year, person, month, source_of, lambda item: person_key(item.person_owner_id))


def _build_datev(db: Session, export: TaxExport, person: str) -> int:
    from app.utils.datev_export import write_zip

    receipts = datev_receipts(db, export.owner_id, int(export.tax_year), person, export.month)
    target_dir = Path(settings.workdir) / "tax_exports"
    target_dir.mkdir(parents=True, exist_ok=True)
    target = target_dir / f"datev-{export.id}-{secrets.token_hex(8)}.zip"
    export.file_path = str(target)
    return write_zip(receipts, target)


def create_export(
    db: Session,
    owner_id: str,
    year: int,
    person: str,
    include_unchecked: bool,
    now: dt.datetime | None = None,
    export_format: str = "folder",
    month: int | None = None,
) -> TaxExport:
    """Register an export to be built by the worker.  ``datev`` exports confirmed business receipts only."""
    now = now or dt.datetime.now(dt.timezone.utc)
    export = TaxExport(
        owner_id=owner_id,
        tax_year=year,
        person_owner_id=None if person == HOUSEHOLD else person,
        include_unchecked=include_unchecked and export_format == "folder",
        export_format=export_format,
        month=month if export_format == "datev" else None,
        status="pending",
        expires_at=now + EXPORT_LIFETIME,
    )
    db.add(export)
    db.commit()
    return export


def run_export(db: Session, export_id: int) -> str:
    """Build the ZIP of an export row; returns its final status.  Never leaves a half written file behind."""
    export = db.get(TaxExport, export_id)
    if export is None or export.status != "pending":
        return "skipped"
    try:
        export.item_count = build_zip(db, export)
        export.status = "ready"
    except Exception as exc:  # noqa: BLE001 - report as failed, keep the worker alive
        logger.warning("Tax export %s failed (%s)", export_id, type(exc).__name__)
        if export.file_path:
            Path(export.file_path).unlink(missing_ok=True)
        export.file_path = None
        export.status = "failed"
    db.commit()
    return str(export.status)


def download_name(export: TaxExport) -> str:
    """File name of the downloaded ZIP."""
    if export.export_format == "package":
        return f"Belege-und-Zahlungen-{export.tax_year}.zip"
    if export.export_format == "datev":
        period = f"{export.tax_year}-{export.month:02d}" if export.month else str(export.tax_year)
        return f"DATEV-Belege-{period}.zip"
    return f"Steuermappe-{export.tax_year}.zip"


def hash_token(token: str) -> str:
    """SHA-256 hex digest under which a download token is stored."""
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def share_export(db: Session, export: TaxExport, hours: int, now: dt.datetime | None = None) -> str:
    """Create a download token for the tax adviser; it never outlives the file.  Replaces an earlier token."""
    now = now or dt.datetime.now(dt.timezone.utc)
    token = secrets.token_urlsafe(32)
    export.share_token_hash = hash_token(token)
    export.share_expires_at = min(now + dt.timedelta(hours=hours), _as_utc(export.expires_at))
    db.commit()
    return token


def export_for_token(db: Session, token: str, now: dt.datetime | None = None) -> TaxExport | None:
    """Return the ready export a valid, unexpired download token belongs to."""
    if not token or len(token) > 128:
        return None
    now = now or dt.datetime.now(dt.timezone.utc)
    export = db.query(TaxExport).filter(TaxExport.share_token_hash == hash_token(token)).first()
    if export is None or export.status != "ready" or not export.file_path:
        return None
    if export.share_expires_at is None or _as_utc(export.share_expires_at) <= now:
        return None
    if _as_utc(export.expires_at) <= now or not os.path.isfile(export.file_path):
        return None
    return export


def delete_expired(db: Session, now: dt.datetime | None = None) -> int:
    """Delete ZIP files and rows past their 24 hours; return how many exports were removed."""
    now = now or dt.datetime.now(dt.timezone.utc)
    expired = [e for e in db.query(TaxExport).all() if _as_utc(e.expires_at) <= now]
    for export in expired:
        if export.file_path:
            Path(export.file_path).unlink(missing_ok=True)
        db.delete(export)
    db.commit()
    return len(expired)
