"""Print a year file as a ready-to-file binder (#1619).

From one year and a scope (everything, or one branch of the recommended structure from #1617) this builds a
single PDF: a cover, a numbered index, one tab sheet per section and the documents behind it.  Every document page
is stamped small with its receipt and section number, and blank backs are inserted so that each document, tab sheet
and the index start on a front side when printed duplex.

Sections come from the document's placement in the recommended structure (``ablage`` metadata).  Documents
without a placement form sections by their document type, so a plain list works without #1617.

Each tab sheet carries a QR code in the separator format of #1484 (``DE-SEP:1:<id>``): a scanned binder is split at
its tab sheets, and :func:`section_from_sheet_id` tells which section a sheet stands for.  The id holds the year,
the branch and the area key; a property is named only by a short hash, never by its name or address.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import io
import json
import logging
import re
import secrets
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from sqlalchemy.orm import Session

from app.config import settings
from app.models import BinderExport, FileRecord
from app.utils import default_tree
from app.utils.i18n import translate
from app.utils.signed_pdf import add_page

logger = logging.getLogger(__name__)

LIFETIME = dt.timedelta(hours=24)
MM_PER_PAGE = 0.1
MAX_DOCUMENTS = 1500
ORDERS = ("oldest", "newest")
SCOPE_ALL = "all"
TAB_PREFIX = "T"
FONT = Path("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf")
FONT_BOLD = Path("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf")
_SPHERE_CODES = {"private": "p", "business": "b"}
_TAB_RE = re.compile(r"T(\d{4})-(p|b|i[0-9a-f]{6}|x)-([a-z0-9_]{1,24})")
_COVER_PAGES = 2  # cover and its blank back


# --------------------------------------------------------------------------- sections


@dataclass
class BinderDocument:
    """One document in the binder."""

    file_id: int
    title: str
    date: str | None
    pages: int = 0
    number: str = ""
    start_page: int = 0


@dataclass
class Section:
    """One tab of the binder."""

    key: str
    title: str
    order: tuple[Any, ...]
    documents: list[BinderDocument] = field(default_factory=list)
    number: int = 0
    start_page: int = 0

    @property
    def page_count(self) -> int:
        """Pages of the documents in this section, without blank backs."""
        return sum(doc.pages for doc in self.documents)


def property_code(name: str) -> str:
    """Return the short, stable code of a property name (no name or address in the QR code)."""
    return hashlib.sha256(" ".join(name.split()).casefold().encode("utf-8")).hexdigest()[:6]


def _slug(text: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "_", text.casefold()).strip("_")
    return slug[:24] or "other"


def _metadata(record: Any) -> dict[str, Any]:
    try:
        data = json.loads(getattr(record, "ai_metadata", None) or "{}")
    except (TypeError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _record_date(record: Any, metadata: dict[str, Any]) -> dt.date | None:
    found = default_tree.document_date(metadata)
    if found is not None:
        return found
    created = getattr(record, "created_at", None)
    return created.date() if isinstance(created, dt.datetime) else None


def _tree_order() -> dict[tuple[str, str], int]:
    order: dict[tuple[str, str], int] = {}
    for sphere in default_tree.SPHERES:
        for index, leaf in enumerate(default_tree.areas(sphere, "year")):
            order[(sphere, leaf["key"])] = index
    return order


def placement_of(metadata: dict[str, Any]) -> dict[str, Any] | None:
    """Return the ``ablage`` placement of a document when it is a dated year document, else None."""
    placement = metadata.get(default_tree.METADATA_KEY)
    if not isinstance(placement, dict) or placement.get("file_kind") != "year":
        return None
    if placement.get("sphere") not in default_tree.SPHERES:
        return None
    if default_tree.leaf_name(str(placement["sphere"]), "year", str(placement.get("area")), "de") is None:
        return None
    return placement


def scope_of(placement: dict[str, Any] | None) -> str | None:
    """Return the scope key a placement belongs to: ``private``, ``business`` or ``property:<code>``."""
    if placement is None:
        return None
    sphere = str(placement["sphere"])
    if sphere == "property":
        return f"property:{property_code(str(placement.get('property') or ''))}"
    return sphere


def section_for(metadata: dict[str, Any], year: int, locale: str | None, with_branch: bool) -> tuple[str, str, tuple]:
    """Return ``(section key, title, sort key)`` for a document of *year*.

    *with_branch* puts the branch name in front of the area (``Immobilie X – Bank``) when the binder spans several
    branches.  The section key is also the tab sheet id.
    """
    placement = placement_of(metadata)
    if placement is not None:
        sphere = str(placement["sphere"])
        area = str(placement["area"])
        leaf = default_tree.leaf_name(sphere, "year", area, locale) or area
        if sphere == "property":
            name = str(placement.get("property") or "")
            code = f"i{property_code(name)}"
            branch = f"{default_tree.label('property', locale)} {name}".strip()
        else:
            code = _SPHERE_CODES[sphere]
            branch = default_tree.label(sphere, locale)
        title = f"{branch} – {leaf}" if with_branch else leaf
        position = default_tree.SPHERES.index(sphere)
        order = (0, position, branch.casefold(), _tree_order().get((sphere, area), 99))
        return f"{TAB_PREFIX}{year}-{code}-{area}", title, order
    kind = " ".join(str(metadata.get("document_type") or "").split())
    if not kind:
        return f"{TAB_PREFIX}{year}-x-other", translate("binder.other_section", locale), (2, 0, "", 0)
    return f"{TAB_PREFIX}{year}-x-{_slug(kind)}", kind[:80], (1, 0, kind.casefold(), 0)


def section_from_sheet_id(sheet_id: str | None) -> dict[str, Any] | None:
    """Return ``{"year", "branch", "area"}`` for a binder tab sheet id, else None.

    ``branch`` is ``private``, ``business``, ``property:<code>`` or ``type`` for sections by document type.
    """
    match = _TAB_RE.fullmatch(sheet_id or "")
    if match is None:
        return None
    year, code, area = match.groups()
    branch = {"p": "private", "b": "business", "x": "type"}.get(code) or f"property:{code[1:]}"
    return {"year": int(year), "branch": branch, "area": area}


def _excluded_parents(db: Session, ids: list[int]) -> set[int]:
    """Ids among *ids* that are whole stack scans cut into parts (the parts are in the binder instead)."""
    if not ids:
        return set()
    rows = db.query(FileRecord.split_parent_id).filter(FileRecord.split_parent_id.in_(ids)).distinct().all()
    return {int(row[0]) for row in rows if row[0] is not None}


def candidates(db: Session, query: Any, year: int) -> list[tuple[FileRecord, dict[str, Any], dt.date]]:
    """Documents of *query* dated in *year*, without duplicates, superseded files and split stack scans.

    Duplicates: a file marked as duplicate is left out, and of files with the same content hash only the first
    one stays.
    """
    rows = (
        query.filter(FileRecord.is_duplicate.is_(False), FileRecord.superseded_by_id.is_(None))
        .order_by(FileRecord.id)
        .limit(MAX_DOCUMENTS * 4)
        .all()
    )
    found: list[tuple[FileRecord, dict[str, Any], dt.date]] = []
    for record in rows:
        metadata = _metadata(record)
        placement = metadata.get(default_tree.METADATA_KEY)
        if isinstance(placement, dict) and placement.get("file_kind") == "permanent":
            continue  # the permanent file is not part of a year binder
        if isinstance(placement, dict) and placement_of(metadata) is not None:
            when = default_tree.document_date(metadata)
        else:
            when = _record_date(record, metadata)
        if when is None or when.year != year:
            continue
        found.append((record, metadata, when))
    parents = _excluded_parents(db, [int(r.id) for r, _m, _d in found])
    seen: set[str] = set()
    unique = []
    for record, metadata, when in found:
        if int(record.id) in parents or record.filehash in seen:
            continue
        seen.add(record.filehash)
        unique.append((record, metadata, when))
    return unique[:MAX_DOCUMENTS]


def scopes_of(rows: list[tuple[FileRecord, dict[str, Any], dt.date]], locale: str | None) -> list[dict[str, str]]:
    """Branches present in *rows*, for the scope choice; ``all`` first."""
    result = [{"key": SCOPE_ALL, "label": translate("binder.scope_all", locale)}]
    seen: set[str] = set()
    for _record, metadata, _when in rows:
        placement = placement_of(metadata)
        key = scope_of(placement)
        if key is None or key in seen or placement is None:
            continue
        seen.add(key)
        if key.startswith("property:"):
            name = f"{default_tree.label('property', locale)} {placement.get('property') or ''}".strip()
        else:
            name = default_tree.label(key, locale)
        result.append({"key": key, "label": name})
    return result


def _document_title(record: Any, metadata: dict[str, Any]) -> str:
    title = metadata.get("title") or getattr(record, "document_title", None) or getattr(record, "original_filename", "")
    return " ".join(str(title or "").split())[:120] or f"#{record.id}"


def source_path(record: Any) -> Path | None:
    """The document's PDF inside the work directory, or None."""
    root = Path(settings.workdir).resolve()
    for path in (getattr(record, "processed_file_path", None), getattr(record, "original_file_path", None)):
        if not path:
            continue
        candidate = Path(path).resolve()
        if (root == candidate or root in candidate.parents) and candidate.is_file() and candidate.suffix == ".pdf":
            return candidate
    return None


def page_count(path: Path | None) -> int:
    """Number of pages of a PDF, 0 when it cannot be read (it is then left out)."""
    if path is None:
        return 0
    try:
        from pypdf import PdfReader

        reader = PdfReader(str(path))
        if reader.is_encrypted:
            return 0
        return len(reader.pages)
    except Exception as exc:  # noqa: BLE001 - one broken file must not stop the binder
        logger.info("Binder: skipped an unreadable PDF (%s)", type(exc).__name__)
        return 0


def build_sections(
    rows: list[tuple[FileRecord, dict[str, Any], dt.date]],
    year: int,
    scope: str,
    locale: str | None,
    order: str = "oldest",
    exclude: set[str] | None = None,
    pages_of: Any = None,
) -> list[Section]:
    """Group *rows* into numbered sections for *scope*, sorted, without excluded sections and empty documents."""
    pages_of = pages_of or (lambda record: page_count(source_path(record)))
    chosen = [r for r in rows if scope == SCOPE_ALL or scope_of(placement_of(r[1])) == scope]
    with_branch = scope == SCOPE_ALL and len({scope_of(placement_of(m)) for _r, m, _d in chosen} - {None}) > 1
    sections: dict[str, Section] = {}
    for record, metadata, when in chosen:
        key, title, sort_key = section_for(metadata, year, locale, with_branch)
        section = sections.setdefault(key, Section(key=key, title=title, order=sort_key))
        section.documents.append(
            BinderDocument(file_id=int(record.id), title=_document_title(record, metadata), date=when.isoformat())
        )
    result = []
    for section in sorted(sections.values(), key=lambda s: s.order):
        if exclude and section.key in exclude:
            continue
        section.documents.sort(key=lambda d: (d.date or "", d.file_id), reverse=order == "newest")
        result.append(section)
    by_id = {int(r.id): r for r, _m, _d in chosen}
    for section in result:
        for doc in section.documents:
            doc.pages = int(pages_of(by_id[doc.file_id]) or 0)
        section.documents = [doc for doc in section.documents if doc.pages > 0]
    return [s for s in result if s.documents]


# --------------------------------------------------------------------------- layout


def _even(pages: int) -> int:
    return pages + (pages % 2)


def number_sections(sections: list[Section], index_pages: int) -> int:
    """Set section and receipt numbers and start pages; return the total page count of the binder."""
    page = _COVER_PAGES + _even(index_pages) + 1
    for section_no, section in enumerate(sections, start=1):
        section.number = section_no
        section.start_page = page
        page += 2  # tab sheet and its blank back
        for doc_no, doc in enumerate(section.documents, start=1):
            doc.number = f"{section_no}.{doc_no}"
            doc.start_page = page
            page += _even(doc.pages)
    return page - 1


def plan_of(sections: list[Section]) -> dict[str, Any]:
    """The JSON plan stored with an export and shown as preview."""
    index_pages = index_page_count(sections)
    total = number_sections(sections, index_pages)
    return {
        "sections": [
            {
                "key": s.key,
                "number": s.number,
                "title": s.title,
                "page": s.start_page,
                "pages": s.page_count,
                "documents": [
                    {"file_id": d.file_id, "title": d.title, "date": d.date, "pages": d.pages, "number": d.number}
                    for d in s.documents
                ],
            }
            for s in sections
        ],
        "document_count": sum(len(s.documents) for s in sections),
        "page_count": total if sections else 0,
        "width_mm": round((total if sections else 0) * MM_PER_PAGE, 1),
    }


def sections_from_plan(plan: dict[str, Any]) -> list[Section]:
    """Rebuild sections from a stored plan."""
    sections = []
    for item in plan.get("sections") or []:
        docs = [
            BinderDocument(
                file_id=int(d["file_id"]), title=str(d.get("title") or ""), date=d.get("date"), pages=int(d["pages"])
            )
            for d in item.get("documents") or []
        ]
        sections.append(Section(key=str(item["key"]), title=str(item.get("title") or ""), order=(), documents=docs))
    return sections


# --------------------------------------------------------------------------- rendering


class _Pdf:
    """Small fpdf2 wrapper with a Unicode font when DejaVu is installed."""

    def __init__(self, **kwargs: Any) -> None:
        from fpdf import FPDF

        self.pdf = FPDF(**kwargs)
        self.pdf.set_auto_page_break(auto=False)
        self.unicode = FONT.exists() and FONT_BOLD.exists()
        if self.unicode:
            self.pdf.add_font("Binder", fname=str(FONT))
            self.pdf.add_font("Binder", style="B", fname=str(FONT_BOLD))
        self.family = "Binder" if self.unicode else "Helvetica"

    def text(self, value: str) -> str:
        if self.unicode:
            return value
        return value.replace("–", "-").encode("latin-1", "replace").decode("latin-1")

    def font(self, style: str, size: float) -> None:
        self.pdf.set_font(self.family, style, size)

    def output(self) -> bytes:
        return bytes(self.pdf.output())


def _index_rows(sections: list[Section], locale: str | None) -> list[tuple[str, str, str, bool]]:
    rows = []
    for section in sections:
        rows.append((str(section.number), section.title, str(section.start_page), True))
        for doc in section.documents:
            date = doc.date or ""
            title = f"{date}  {doc.title}" if date else doc.title
            rows.append((doc.number, title, str(doc.start_page), False))
    return rows


_INDEX_TOP = 32.0
_INDEX_BOTTOM = 280.0
_ROW = 5.5


def _render_index(pdf: _Pdf, sections: list[Section], locale: str | None) -> int:
    """Draw the index; return the number of pages it used."""
    rows = _index_rows(sections, locale)
    pages = 0
    y = _INDEX_BOTTOM
    for number, title, page, bold in rows:
        if y + _ROW > _INDEX_BOTTOM:
            pdf.pdf.add_page()
            pages += 1
            pdf.font("B", 16)
            pdf.pdf.set_xy(20, 18)
            pdf.pdf.cell(0, 8, pdf.text(translate("binder.index", locale)))
            y = _INDEX_TOP
        pdf.font("B" if bold else "", 10 if bold else 9)
        if bold and y > _INDEX_TOP:
            y += 2
        pdf.pdf.set_xy(20 if bold else 26, y)
        pdf.pdf.cell(14, _ROW, pdf.text(number))
        pdf.pdf.set_xy(36 if bold else 42, y)
        width = 140 if bold else 134
        text = title
        while text and pdf.pdf.get_string_width(pdf.text(text)) > width:
            text = text[:-2]
        if text != title:
            text = text.rstrip() + "…" if pdf.unicode else text.rstrip() + "..."
        pdf.pdf.cell(width, _ROW, pdf.text(text))
        pdf.pdf.set_xy(176, y)
        pdf.pdf.cell(14, _ROW, page, align="R")
        y += _ROW
    if pages == 0:
        pdf.pdf.add_page()
        pages = 1
    return pages


def index_page_count(sections: list[Section]) -> int:
    """How many pages the index needs.  Page numbers do not change the layout, so a dry render counts them."""
    return _render_index(_Pdf(format="A4"), sections, None)


def _blank(pdf: _Pdf) -> None:
    pdf.pdf.add_page()


def _cover(pdf: _Pdf, title: str, year: int, owner: str, sections: list[Section], locale: str | None) -> None:
    pdf.pdf.add_page()
    pdf.font("B", 28)
    pdf.pdf.set_xy(20, 80)
    pdf.pdf.multi_cell(170, 13, pdf.text(title), align="C")
    pdf.font("B", 60)
    pdf.pdf.set_xy(20, 120)
    pdf.pdf.cell(170, 30, str(year), align="C")
    pdf.font("", 13)
    pdf.pdf.set_xy(20, 165)
    pdf.pdf.cell(170, 8, pdf.text(owner), align="C")
    count = sum(len(s.documents) for s in sections)
    pdf.font("", 10)
    pdf.pdf.set_xy(20, 255)
    line = translate(
        "binder.cover_line", locale, sections=len(sections), documents=count, date=dt.date.today().strftime("%d.%m.%Y")
    )
    pdf.pdf.cell(170, 6, pdf.text(line), align="C")
    _blank(pdf)


def _qr_png(payload: str) -> io.BytesIO:
    import segno

    buffer = io.BytesIO()
    segno.make_qr(payload, error="m", boost_error=False).save(buffer, kind="png", scale=10, border=4)
    buffer.seek(0)
    return buffer


def _tab_sheet(pdf: _Pdf, section: Section, year: int, locale: str | None) -> None:
    from app.utils.separator_codes import sheet_payload

    pdf.pdf.add_page()
    pdf.font("B", 120)
    pdf.pdf.set_xy(20, 35)
    pdf.pdf.cell(170, 50, str(section.number), align="C")
    pdf.font("B", 24)
    pdf.pdf.set_xy(20, 100)
    pdf.pdf.multi_cell(170, 11, pdf.text(section.title), align="C")
    pdf.pdf.image(_qr_png(sheet_payload(section.key)), x=75, y=150, w=60, h=60)
    pdf.font("", 10)
    pdf.pdf.set_xy(20, 220)
    pdf.pdf.cell(170, 6, pdf.text(translate("binder.tab_footer", locale, year=year)), align="C")
    pdf.font("", 7)
    pdf.pdf.set_xy(20, 228)
    pdf.pdf.cell(170, 5, section.key, align="C")
    _blank(pdf)


def _stamp_overlay(sizes: list[tuple[float, float]], text: str) -> Any:
    """One overlay page per document page, with *text* small in the top right corner."""
    from pypdf import PdfReader

    pdf = _Pdf(unit="pt", format=(sizes[0][0], sizes[0][1]))
    for width, height in sizes:
        pdf.pdf.add_page(format=(width, height))
        pdf.font("B", 7)
        label = pdf.text(text)
        box = pdf.pdf.get_string_width(label) + 8
        pdf.pdf.set_fill_color(255, 255, 255)
        pdf.pdf.set_xy(width - box - 10, 8)
        pdf.pdf.cell(box, 11, label, align="C", fill=True, border=1)
    return PdfReader(io.BytesIO(pdf.output()))


def _upright_size(page: Any) -> tuple[float, float]:
    """Width and height of a page as it is shown, after its /Rotate."""
    width, height = float(page.mediabox.width), float(page.mediabox.height)
    return (height, width) if int(page.get("/Rotate") or 0) % 180 else (width, height)


def render_binder(
    sections: list[Section],
    records: dict[int, Any],
    *,
    title: str,
    year: int,
    owner: str,
    locale: str | None,
    target: Path,
) -> int:
    """Write the binder PDF to *target*; return its page count.

    *sections* must already be numbered (:func:`number_sections`).  Documents missing from *records* are
    replaced by a blank so the index stays right.
    """
    from pypdf import PdfReader, PdfWriter

    front = _Pdf(format="A4")
    _cover(front, title, year, owner, sections, locale)
    index_pages = _render_index(front, sections, locale)
    if index_pages % 2:
        _blank(front)
    writer = PdfWriter()
    writer.append(PdfReader(io.BytesIO(front.output())))
    for section in sections:
        tab = _Pdf(format="A4")
        _tab_sheet(tab, section, year, locale)
        writer.append(PdfReader(io.BytesIO(tab.output())))
        for doc in section.documents:
            record = records.get(doc.file_id)
            path = source_path(record) if record is not None else None
            stamp = translate("binder.stamp", locale, number=doc.number, section=section.number)
            added = 0
            if path is not None:
                try:
                    reader = PdfReader(str(path))
                    pages = list(reader.pages)[: doc.pages]
                    overlay = _stamp_overlay([_upright_size(page) for page in pages], stamp)
                    for page, mark in zip(pages, overlay.pages, strict=True):
                        added_page = add_page(writer, page)
                        added_page.transfer_rotation_to_content()
                        added_page.merge_page(mark)
                        added += 1
                except Exception as exc:  # noqa: BLE001 - keep the page numbers of the index right
                    logger.warning("Binder: could not add file %s (%s)", doc.file_id, type(exc).__name__)
            for _ in range(_even(doc.pages) - added):
                writer.add_blank_page(width=595.28, height=841.89)
    writer.add_metadata({"/Title": f"{title} {year}"})
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_suffix(".part")
    with tmp.open("wb") as handle:
        writer.write(handle)
    tmp.replace(target)
    return len(writer.pages)


# --------------------------------------------------------------------------- exports


def _as_utc(value: dt.datetime) -> dt.datetime:
    return value if value.tzinfo else value.replace(tzinfo=dt.timezone.utc)


def create_export(
    db: Session,
    owner_id: str,
    year: int,
    scope: str,
    order: str,
    locale: str | None,
    plan: dict[str, Any],
    now: dt.datetime | None = None,
) -> BinderExport:
    """Register a binder to be rendered by the worker."""
    now = now or dt.datetime.now(dt.timezone.utc)
    export = BinderExport(
        owner_id=owner_id,
        year=year,
        scope=scope,
        sort_order=order,
        locale=locale,
        plan=json.dumps(plan),
        status="pending",
        document_count=plan.get("document_count"),
        page_count=plan.get("page_count"),
        expires_at=now + LIFETIME,
    )
    db.add(export)
    db.commit()
    return export


def _owner_may_read(export: BinderExport, record: FileRecord | None) -> bool:
    if record is None:
        return False
    if settings.multi_user_enabled:
        return record.owner_id == export.owner_id
    return True


def run_export(db: Session, export_id: int) -> str:
    """Render a pending binder; return its final status.  Never leaves a half written file behind."""
    export = db.get(BinderExport, export_id)
    if export is None or export.status != "pending":
        return "skipped"
    target = Path(settings.workdir) / "binders" / f"binder-{export.id}-{secrets.token_hex(8)}.pdf"
    try:
        plan = json.loads(export.plan or "{}")
        sections = sections_from_plan(plan)
        ids = [doc.file_id for section in sections for doc in section.documents]
        records = {
            int(r.id): r
            for r in db.query(FileRecord).filter(FileRecord.id.in_(ids)).all()
            if _owner_may_read(export, r)
        }
        number_sections(sections, index_page_count(sections))
        title = plan.get("title") or translate("binder.title", export.locale)
        export.page_count = render_binder(
            sections,
            records,
            title=str(title),
            year=int(export.year),
            owner=str(plan.get("owner") or ""),
            locale=export.locale,
            target=target,
        )
        export.file_path = str(target)
        export.status = "ready"
    except Exception as exc:  # noqa: BLE001 - report as failed, keep the worker alive
        logger.warning("Binder %s failed (%s)", export_id, type(exc).__name__)
        target.unlink(missing_ok=True)
        target.with_suffix(".part").unlink(missing_ok=True)
        export.file_path = None
        export.status = "failed"
    db.commit()
    return str(export.status)


def delete_expired(db: Session, now: dt.datetime | None = None) -> int:
    """Delete binder PDFs and rows past their 24 hours; return how many were removed."""
    now = now or dt.datetime.now(dt.timezone.utc)
    expired = [e for e in db.query(BinderExport).all() if _as_utc(e.expires_at) <= now]
    for export in expired:
        if export.file_path:
            Path(export.file_path).unlink(missing_ok=True)
        db.delete(export)
    db.commit()
    return len(expired)


def is_expired(export: BinderExport, now: dt.datetime | None = None) -> bool:
    """True when the download time is over."""
    now = now or dt.datetime.now(dt.timezone.utc)
    return _as_utc(export.expires_at) <= now
