"""Property year file (#1621): everything of one property and year in one checkable list.

An external tool or assistant can be started on a property year (for example the service charge statement or the
rental part of the tax return) and rely on two things: every document of that property and year is listed once,
and what is expected but missing is named.  DocuElevate does not calculate anything; it guarantees the input.

A document belongs to a property when its placement in the recommended structure (#1617) names the property, or
when a tax entry says ``purpose: rental`` with the property as object (#1581).  It belongs to the year it is
about: the year of its tax entry when there is one, otherwise the year of its document date.  A statement that
arrives in the following year is therefore listed in the year it is about, with a note.

The index file is written as ``_index/<property folder>/<year>.md`` into every destination of the owner that has
companion files switched on (#1578), with a YAML header that carries a format version.
"""

from __future__ import annotations

import datetime as dt
import json
import re
from dataclasses import dataclass, field
from typing import Any, Callable

from sqlalchemy.orm import Session

from app.models import FileRecord, PropertyYearSetting, TaxItem
from app.utils import default_tree
from app.utils.binder import property_code
from app.utils.filename_utils import sanitize_filename
from app.utils.i18n import translate

FORMAT_NAME = "docuelevate-property-year"
FORMAT_VERSION = 1
MAX_DOCUMENTS = 2000
MAX_EXPECTED = 30
_KEY_RE = re.compile(r"[a-z][a-z0-9_]{0,39}")

#: The default list of expected documents per year.  ``area`` and ``kind`` are leaves of the property branch of
#: the recommended structure; ``count`` is how many documents are needed, ``monthly`` asks for one per month,
#: ``in_force`` also counts documents of earlier years (a tenancy agreement signed years ago).
DEFAULT_EXPECTED: list[dict[str, Any]] = [
    {"key": "property_tax", "area": "property_tax", "kind": "year", "count": 1},
    {"key": "building_insurance", "area": "insurance", "kind": "permanent", "count": 1},
    {"key": "service_charge_statement", "area": "service_charges", "kind": "year", "count": 1},
    {"key": "bank_statements", "area": "bank", "kind": "year", "monthly": True},
    {"key": "tenancy_agreement", "area": "tenants", "kind": "year", "count": 1, "in_force": True},
]


# --------------------------------------------------------------------------- properties


def properties_of(db: Session, owner_id: str) -> list[dict[str, str]]:
    """The owner's properties from the context profile (#1579): name, code and kind."""
    from app.utils.context_profile import get_profile, public_view

    result = []
    for item in public_view(get_profile(db, owner_id)).get("objects") or []:
        if not isinstance(item, dict):
            continue
        name = " ".join(str(item.get("name") or "").split())
        if name:
            result.append({"name": name, "code": property_code(name), "kind": str(item.get("kind") or "")})
    return result


def property_by_code(db: Session, owner_id: str, code: str) -> dict[str, str] | None:
    """Return the owner's property with this code, or None (also for another person's property)."""
    return next((p for p in properties_of(db, owner_id) if p["code"] == code), None)


def folder_name(name: str, locale: str | None) -> str:
    """The property's folder name in the recommended structure, e.g. ``Immobilie Gartenweg``."""
    return sanitize_filename(f"{default_tree.label('property', locale)} {name}".strip())


# --------------------------------------------------------------------------- expected documents


def clean_expected(items: Any) -> list[dict[str, Any]]:
    """Validate a person's list of expected documents.

    Raises:
        ValueError: On an unknown area, a bad key or count, or too many entries.
    """
    if not isinstance(items, list) or len(items) > MAX_EXPECTED:
        raise ValueError("A list of at most 30 expected documents")
    result: list[dict[str, Any]] = []
    seen: set[str] = set()
    for raw in items:
        if not isinstance(raw, dict):
            raise ValueError("Each expected document is an object")
        key = str(raw.get("key") or "").strip().lower()
        kind = str(raw.get("kind") or "year")
        area = str(raw.get("area") or "")
        if not _KEY_RE.fullmatch(key) or key in seen:
            raise ValueError("Each expected document needs its own key (a-z, 0-9, _)")
        if kind not in default_tree.KINDS or default_tree.leaf_name("property", kind, area, "en") is None:
            raise ValueError("Unknown area")
        entry: dict[str, Any] = {"key": key, "area": area, "kind": kind}
        if raw.get("monthly"):
            entry["monthly"] = True
        else:
            count = raw.get("count", 1)
            if not isinstance(count, int) or isinstance(count, bool) or not 1 <= count <= 52:
                raise ValueError("count is a number from 1 to 52")
            entry["count"] = count
        if raw.get("in_force"):
            entry["in_force"] = True
        label = " ".join(str(raw.get("label") or "").split())[:80]
        if label:
            entry["label"] = label
        seen.add(key)
        result.append(entry)
    return result


def _setting(db: Session, owner_id: str, code: str, year: int | None) -> PropertyYearSetting | None:
    query = db.query(PropertyYearSetting).filter(
        PropertyYearSetting.owner_id == owner_id, PropertyYearSetting.property_code == code
    )
    query = query.filter(PropertyYearSetting.year.is_(None) if year is None else PropertyYearSetting.year == year)
    return query.first()


def _json_list(raw: str | None) -> list[Any]:
    try:
        value = json.loads(raw or "[]")
    except (TypeError, ValueError):
        return []
    return value if isinstance(value, list) else []


def expected_for(db: Session, owner_id: str, code: str) -> list[dict[str, Any]]:
    """The person's expected documents for a property, or the default list."""
    row = _setting(db, owner_id, code, None)
    if row is not None and row.expected:
        try:
            return clean_expected(_json_list(row.expected))
        except ValueError:
            pass
    return [dict(item) for item in DEFAULT_EXPECTED]


def save_expected(db: Session, owner_id: str, code: str, items: Any) -> list[dict[str, Any]]:
    """Store the person's list (empty list = back to the default) and return what applies now."""
    cleaned = clean_expected(items)
    row = _setting(db, owner_id, code, None) or PropertyYearSetting(owner_id=owner_id, property_code=code, year=None)
    row.expected = json.dumps(cleaned) if cleaned else None
    db.add(row)
    db.commit()
    return expected_for(db, owner_id, code)


def not_applicable_for(db: Session, owner_id: str, code: str, year: int) -> list[str]:
    """Keys of expected documents marked "not applicable" for this year."""
    row = _setting(db, owner_id, code, year)
    return [str(k) for k in _json_list(row.not_applicable if row else None)]


def save_not_applicable(db: Session, owner_id: str, code: str, year: int, keys: list[str]) -> list[str]:
    """Store the "not applicable" marks of a year; unknown keys are refused."""
    known = {item["key"] for item in expected_for(db, owner_id, code)}
    wanted = list(dict.fromkeys(k for k in keys if k))
    if any(k not in known for k in wanted):
        raise ValueError("Unknown expected document")
    row = _setting(db, owner_id, code, year) or PropertyYearSetting(owner_id=owner_id, property_code=code, year=year)
    row.not_applicable = json.dumps(wanted)
    db.add(row)
    db.commit()
    return wanted


# --------------------------------------------------------------------------- membership


def _metadata(record: Any) -> dict[str, Any]:
    try:
        data = json.loads(getattr(record, "ai_metadata", None) or "{}")
    except (TypeError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _rental_items(db: Session, file_ids: list[int]) -> dict[int, list[TaxItem]]:
    items: dict[int, list[TaxItem]] = {}
    if not file_ids:
        return items
    for item in db.query(TaxItem).filter(TaxItem.file_id.in_(file_ids), TaxItem.status != "rejected").all():
        items.setdefault(int(item.file_id), []).append(item)
    return items


def memberships(record: Any, tax_items: list[TaxItem] | None = None) -> set[tuple[str, int]]:
    """``{(property name, year)}`` a document belongs to.  Usually one; empty for documents of no property."""
    metadata = _metadata(record)
    placement = metadata.get(default_tree.METADATA_KEY)
    names: set[str] = set()
    if isinstance(placement, dict) and placement.get("sphere") == "property" and placement.get("property"):
        names.add(" ".join(str(placement["property"]).split()))
    for item in tax_items or []:
        if item.purpose == "rental" and item.project_label:
            names.add(" ".join(str(item.project_label).split()))
    if not names:
        return set()
    year = _year_about(record, metadata, tax_items or [])
    return {(name, year) for name in names} if year is not None else set()


def _year_about(record: Any, metadata: dict[str, Any], tax_items: list[TaxItem]) -> int | None:
    years = sorted({int(i.tax_year) for i in tax_items if i.tax_year})
    if years:
        return years[0]
    found = default_tree.document_date(metadata)
    return found.year if found else None


def record_memberships(db: Session, record: Any) -> set[tuple[str, int]]:
    """Memberships of one stored document, with its tax entries."""
    return memberships(record, _rental_items(db, [int(record.id)]).get(int(record.id), []))


# --------------------------------------------------------------------------- the report


@dataclass
class Entry:
    """One document in the year file."""

    file_id: int
    date: str | None
    sender: str
    title: str
    amount: str
    group: str
    note: str = ""
    record: Any = None


@dataclass
class Report:
    """The year file of one property."""

    name: str
    code: str
    year: int
    groups: dict[str, list[Entry]] = field(default_factory=dict)
    expected: list[dict[str, Any]] = field(default_factory=list)
    missing: list[dict[str, Any]] = field(default_factory=list)

    @property
    def complete(self) -> bool:
        """True when nothing expected is missing."""
        return not self.missing

    @property
    def documents(self) -> int:
        """Number of listed documents."""
        return sum(len(entries) for entries in self.groups.values())


def _group_of(metadata: dict[str, Any], name: str) -> tuple[str, str]:
    """``(kind, area)`` of a document inside the property; ``other`` for documents placed elsewhere."""
    placement = metadata.get(default_tree.METADATA_KEY)
    if (
        isinstance(placement, dict)
        and placement.get("sphere") == "property"
        and " ".join(str(placement.get("property") or "").split()) == name
        and default_tree.leaf_name("property", str(placement.get("file_kind")), str(placement.get("area")), "en")
    ):
        return str(placement["file_kind"]), str(placement["area"])
    return "year", default_tree.FALLBACK_AREA


def group_label(kind: str, area: str, locale: str | None) -> str:
    """Heading of a group, e.g. ``Bank`` or ``Dauerakte – Versicherungen``."""
    leaf = default_tree.leaf_name("property", kind, area, locale) or area
    return f"{default_tree.label('permanent', locale)} – {leaf}" if kind == "permanent" else leaf


def _amount(metadata: dict[str, Any], items: list[TaxItem]) -> str:
    cents = next((i.amount_cents for i in items if i.amount_cents is not None), None)
    if cents is not None:
        return f"{cents / 100:.2f}"
    value = metadata.get("amount") or metadata.get("total_amount")
    return " ".join(str(value).split())[:30] if value not in (None, "") else ""


def expected_label(item: dict[str, Any], locale: str | None) -> str:
    """Display name of an expected document."""
    if item.get("label"):
        return str(item["label"])
    text = translate(f"property_year.expected.{item['key']}", locale)
    return text if text != f"property_year.expected.{item['key']}" else item["key"]


def build_report(
    db: Session, owner_query: Any, owner_id: str, prop: dict[str, str], year: int, locale: str | None
) -> Report:
    """Collect the year file of *prop* for *year* from *owner_query* (a scoped ``FileRecord`` query)."""
    name, code = prop["name"], prop["code"]
    records = (
        owner_query.filter(FileRecord.is_duplicate.is_(False), FileRecord.superseded_by_id.is_(None))
        .order_by(FileRecord.id)
        .limit(MAX_DOCUMENTS * 5)
        .all()
    )
    tax = _rental_items(db, [int(r.id) for r in records])
    report = Report(name=name, code=code, year=year)
    counts: dict[tuple[str, str], list[Entry]] = {}
    in_force: dict[tuple[str, str], int] = {}
    for record in records:
        metadata = _metadata(record)
        items = tax.get(int(record.id), [])
        member = memberships(record, items)
        mine = {y for n, y in member if n == name}
        if not mine:
            continue
        kind, area = _group_of(metadata, name)
        if max(mine) < year:
            in_force[(kind, area)] = in_force.get((kind, area), 0) + 1
        if year not in mine:
            continue
        found = default_tree.document_date(metadata)
        note = ""
        if found is not None and found.year != year:
            note = translate("property_year.note_other_year", locale, date=found.isoformat(), year=year)
        entry = Entry(
            file_id=int(record.id),
            date=found.isoformat() if found else None,
            sender=" ".join(str(metadata.get("absender") or metadata.get("correspondent") or "").split())[:80],
            title=" ".join(
                str(metadata.get("title") or record.document_title or record.original_filename or "").split()
            )[:120],
            amount=_amount(metadata, items),
            group=group_label(kind, area, locale),
            note=note,
            record=record,
        )
        counts.setdefault((kind, area), []).append(entry)
    order = {("year", leaf["key"]): i for i, leaf in enumerate(default_tree.areas("property", "year"))}
    order.update(
        {("permanent", leaf["key"]): 50 + i for i, leaf in enumerate(default_tree.areas("property", "permanent"))}
    )
    for key in sorted(counts, key=lambda k: order.get(k, 99)):
        entries = sorted(counts[key], key=lambda e: (e.date or "", e.file_id))
        report.groups[group_label(key[0], key[1], locale)] = entries
    skipped = set(not_applicable_for(db, owner_id, code, year))
    report.expected = []
    for item in expected_for(db, owner_id, code):
        entries = counts.get((item["kind"], item["area"]), [])
        state: dict[str, Any] = {"key": item["key"], "label": expected_label(item, locale), "not_applicable": False}
        if item["key"] in skipped:
            state["not_applicable"] = True
            report.expected.append(state)
            continue
        if item.get("monthly"):
            months = {int(e.date[5:7]) for e in entries if e.date and e.date[:4] == str(year)}
            gaps = [m for m in range(1, 13) if m not in months]
            state["missing_months"] = gaps
            state["found"] = 12 - len(gaps)
            state["needed"] = 12
        else:
            have = len(entries) + (in_force.get((item["kind"], item["area"]), 0) if item.get("in_force") else 0)
            state["found"] = have
            state["needed"] = int(item.get("count", 1))
        report.expected.append(state)
        if state["found"] < state["needed"]:
            report.missing.append(state)
    return report


def report_json(report: Report) -> dict[str, Any]:
    """The JSON shape of the API."""
    return {
        "format": FORMAT_NAME,
        "version": FORMAT_VERSION,
        "property": report.name,
        "code": report.code,
        "year": report.year,
        "complete": report.complete,
        "documents": report.documents,
        "groups": [
            {
                "title": title,
                "documents": [
                    {
                        "file_id": e.file_id,
                        "date": e.date,
                        "sender": e.sender,
                        "title": e.title,
                        "amount": e.amount,
                        "note": e.note,
                    }
                    for e in entries
                ],
            }
            for title, entries in report.groups.items()
        ],  # fmt: skip
        "expected": report.expected,
        "missing": [m["key"] for m in report.missing],
    }


def _cell(value: Any) -> str:
    return " ".join(str(value or "").split()).replace("|", "\\|")


def _yaml(value: str) -> str:
    return json.dumps(value, ensure_ascii=False)


def render_index(
    report: Report,
    locale: str | None,
    path_of: Callable[[Entry], str] | None = None,
    now: dt.datetime | None = None,
) -> str:
    """Render the Markdown index with a YAML header.  *path_of* gives a document's path in the destination."""
    now = now or dt.datetime.now(dt.timezone.utc)
    path_of = path_of or (lambda entry: "")
    head = [
        "---",
        f"format: {FORMAT_NAME}",
        f"version: {FORMAT_VERSION}",
        f"property: {_yaml(report.name)}",
        f"year: {report.year}",
        f"generated_at: {now.replace(microsecond=0).isoformat()}",
        f"complete: {'true' if report.complete else 'false'}",
        f"documents: {report.documents}",
        "---",
        "",
        f"# {_cell(report.name)} {report.year}",
        "",
    ]
    t = lambda key: translate(f"property_year.{key}", locale)  # noqa: E731
    lines = head
    for title, entries in report.groups.items():
        lines += [f"## {_cell(title)}", "", f"| {t('col_date')} | {t('col_sender')} | {t('col_title')} | "
                  f"{t('col_amount')} | {t('col_file')} | {t('col_note')} |", "|---|---|---|---|---|---|"]  # fmt: skip
        for e in entries:
            lines.append(
                f"| {_cell(e.date)} | {_cell(e.sender)} | {_cell(e.title)} | {_cell(e.amount)} | "
                f"{_cell(path_of(e))} | {_cell(e.note)} |"
            )
        lines.append("")
    lines += [f"## {t('missing')}", ""]
    if not report.missing:
        lines.append(f"- {t('nothing_missing')}")
    for item in report.missing:
        if item.get("missing_months"):
            months = ", ".join(f"{m:02d}" for m in item["missing_months"])
            lines.append(f"- {_cell(item['label'])}: {t('months')} {months}")
        else:
            lines.append(f"- {_cell(item['label'])} ({item['found']}/{item['needed']})")
    skipped = [i for i in report.expected if i.get("not_applicable")]
    if skipped:
        lines += ["", f"## {t('not_applicable')}", ""]
        lines += [f"- {_cell(i['label'])}" for i in skipped]
    return "\n".join(lines) + "\n"
