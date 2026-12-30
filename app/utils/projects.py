"""Projects (#1564): recognise which documents belong to a house, a renovation or another matter of a person.

A project belongs to one person; documents keep their owner and may belong to several projects. Documents are
recognised by marks: an address, a name, a co-owner, a sender or a contract, customer or meter number. No AI is
involved here.

* A match is a **suggestion** that the person confirms or rejects.
* A mark that led to three confirmed documents (a rejection weighs three confirmations) assigns new documents by
  itself. A sender alone never does that, because the same company may also write about something else.
* :func:`suggest_projects` finds addresses that several senders write about and suggests them as new projects.
  Only the person's yes makes one of them a project.

An address counts only where a letter is *about* it: the recipient's own address block and the sender's
letterhead are skipped.
"""

from __future__ import annotations

import datetime as dt
import json
import logging
import re
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass, field
from functools import lru_cache
from typing import Any

from sqlalchemy.orm import Query, Session

from app.models import Contract, FileRecord, Project, ProjectDocument, ProjectIdentifier, TaxItem
from app.utils import default_tree
from app.utils.contracts import HIDDEN_STATUSES, provider_key, reference_key
from app.utils.protection import metadata_of
from app.utils.recipient_classifier import _fold, _name_pattern

logger = logging.getLogger(__name__)

KINDS = ("rental", "own_use", "association", "other")
#: Projects of these kinds are the properties of the context profile (#1579).
PROPERTY_KINDS = ("rental", "own_use", "association")
STATUSES = ("suggested", "active", "archived", "dismissed")
MARK_KINDS = ("address", "name", "person", "sender", "number")
#: Marks that are enough for a suggestion on their own. Two of the others together are enough, too.
_STRONG = ("address", "name", "number", "filing")
#: Confirmed documents after which a mark assigns by itself, and what one rejection costs.
CONFIRMATIONS = 3
MAX_PROJECTS = 200
MAX_MARKS = 50
#: Open suggestions at a time. The next ones come after the person decided.
MAX_SUGGESTIONS = 5
MAX_SUGGESTED_DOCUMENTS = 500
#: Number of documents from which the stricter limits of :func:`suggest_projects` apply.
LARGE_ARCHIVE = 500
#: Newest documents read by one search over the archive.
MAX_SCAN = 40_000
MAX_TEXT = 200_000

_STREET_WORDS = (
    r"stra(?:ß|ss)e|str\.?|weg|platz|allee|gasse|ring|damm|ufer|chaussee|stieg|twiete|steig|promenade|markt|kai|berg"
)
_UPPER = "A-ZÄÖÜ"
#: "Gartenweg 5", "Karl-Muster-Allee 12a", "Neue Straße 3" and "12 Main Street".
_STREET_RE = re.compile(
    rf"\b(?P<street>[{_UPPER}][\w\-]*?(?:{_STREET_WORDS})|[{_UPPER}][\w\-]+ (?i:{_STREET_WORDS}))"
    r"[ \t]+(?P<number>\d{1,4}(?:[ \t]?[a-zA-Z](?!\w))?)(?![\w.]*\d)"
    rf"|\b(?P<number_en>\d{{1,5}})[ \t]+(?P<street_en>[A-Z][\w\-]+(?: [A-Z][\w\-]+)?"
    r" (?:Street|St\.|Road|Rd\.|Avenue|Ave\.|Lane|Drive))"
)
#: An address that is only a place name and a number, as in villages without street names: "Oberdorf 95a".
_PLACE_RE = re.compile(rf"(?P<place>[{_UPPER}][\w\-]{{2,}}(?: [\w\-]{{2,}}){{0,3}} \d{{1,4}} ?[a-zA-Z]?)(?:,.*)?")
_GREETING_RE = re.compile(r"sehr geehrte|guten (?:tag|morgen|abend)|hallo|liebe|moin|dear|hello|hi\b")
_UNKNOWN = {"", "unknown", "unbekannt", "none", "null", "n/a"}


class ProjectError(ValueError):
    """A project or mark cannot be stored; the message is safe to show."""


# --------------------------------------------------------------------------- marks


def _normal_lines(text: str) -> list[str]:
    """Lower-case lines with one spelling for "Straße", "Strasse" and "Str."."""
    lines = []
    for line in text[:MAX_TEXT].splitlines():
        folded = _fold(line).strip()
        if folded:
            folded = re.sub(r"str(?:asse\b|\.)", "str ", folded)
            lines.append(re.sub(r"(?<=[a-z])[ \-]+str(?![a-z])", "str", folded))
    return lines


def street_of(text: str | None) -> str | None:
    """Return the first street with house number in *text*, as written, or None."""
    found = _STREET_RE.search(" ".join(str(text or "").split()))
    return found.group(0) if found else None


def _address_part(address: str | None) -> str | None:
    """Return street and number of something that was entered as an address, also without a word like "street"."""
    found = _PLACE_RE.fullmatch(" ".join(str(address or "").split()))
    return street_of(address) or (found.group("place") if found else None)


def address_key(address: str | None) -> str:
    """Normalise street and house number for comparing; empty when there is no house number."""
    street = _address_part(address)
    if street is None:
        return ""
    return re.sub(r"[^0-9a-z]", "", "".join(_normal_lines(street)))[:200]


@lru_cache(maxsize=2048)
def _address_pattern(address: str) -> re.Pattern[str] | None:
    street = _address_part(address)
    words = re.findall(r"[0-9]+|[a-z]+", " ".join(_normal_lines(street or "")))
    if not words:
        return None
    # "12" must not find "12a", which is another house.
    body = r"[\W_]*".join(re.escape(w) for w in words)
    return re.compile(rf"(?<![0-9a-z]){body}(?![0-9]| ?[a-z](?![a-z]))(?![a-z])")


def mark_key(kind: str, value: str) -> str:
    """Return the normalised value of a mark, used to recognise the same mark again."""
    if kind == "address":
        return address_key(value)
    if kind == "number":
        return reference_key(value)[:200]
    if kind == "sender":
        return provider_key(value)[:200]
    return re.sub(r"[^0-9a-z]", "", _fold(value))[:200]


def clean_mark(kind: str, value: str) -> tuple[str, str]:
    """Return the value and key to store, or raise :class:`ProjectError` when the mark would match too much."""
    text = " ".join(str(value or "").split())[:200]
    if kind not in MARK_KINDS:
        raise ProjectError("Unknown kind of mark")
    key = mark_key(kind, text)
    if kind == "address" and not key:
        raise ProjectError("An address needs a street and a house number")
    if kind == "number" and (len(key) < 5 or sum(c.isdigit() for c in key) < 3):
        raise ProjectError("A number needs at least 5 characters, 3 of them digits")
    if len(key) < 4:
        raise ProjectError("The mark is too short")
    return text, key


@lru_cache(maxsize=2048)
def _number_pattern(key: str) -> re.Pattern[str]:
    return re.compile(rf"(?<![0-9a-z]){'[ ./_-]?'.join(map(re.escape, key))}(?![0-9a-z])")


# --------------------------------------------------------------------------- one document


@dataclass
class DocumentText:
    """What the marks are compared with."""

    lines: list[str]
    raw: str
    sender: str
    recipient: str
    reference: str
    filing: str
    text: str = field(init=False)

    def __post_init__(self) -> None:
        self.text = "\n".join(self.lines)

    @property
    def sender_key(self) -> str:
        """The normalised sender."""
        return provider_key(self.sender)


def _known(value: Any) -> str:
    text = " ".join(str(value or "").split())
    return "" if text.lower() in _UNKNOWN else text


def document_text(record: Any, metadata: dict[str, Any] | None = None, text: str | None = None) -> DocumentText:
    """Collect the text, sender, recipient and number of a document."""
    data = metadata if metadata is not None else metadata_of(record)
    body = text if text is not None else (getattr(record, "ocr_text", None) or "")
    # The title comes first and on its own line, so that it is never taken for part of a letterhead.
    raw = "\n".join([str(getattr(record, "document_title", None) or data.get("title") or ""), "", str(body)])[:MAX_TEXT]
    placement = data.get(default_tree.METADATA_KEY)
    filing = ""
    if isinstance(placement, dict) and placement.get("sphere") == "property":
        filing = _known(placement.get("property"))
    return DocumentText(
        lines=_normal_lines(raw),
        raw=raw,
        sender=_known(data.get("correspondent")) or _known(data.get("absender")),
        recipient=_known(data.get("empfaenger")),
        reference=_known(data.get("reference_number")),
        filing=filing,
    )


def _name_words(name: str) -> set[str]:
    words = re.findall(r"[a-z]{4,}", _fold(name))
    return {w for w in words if w not in ("herr", "herrn", "frau", "gmbh", "mbh", "familie", "eheleute")}


def _is_about(doc: DocumentText, start: int, pattern: re.Pattern[str]) -> bool:
    """Return whether a mention is about the address, not the address block of the recipient or the sender.

    In an address block the street follows the name on the same line, or starts a line of its own at most three
    lines below the name. A greeting such as "Dear Mr Example" is not the start of an address block.
    """
    *above, line = doc.text[:start].split("\n")
    if re.search(r"[0-9a-z]", line):
        block = line
    else:
        block = " ".join(text for text in above[-3:] if not _GREETING_RE.match(text))
    names = _name_words(doc.sender)
    # Letters to "WEG Gartenweg 5" are about that address, although it is the recipient's name.
    if pattern.search("\n".join(_normal_lines(doc.recipient))) is None:
        names |= _name_words(doc.recipient)
    return not any(re.search(rf"\b{re.escape(w)}\b", block) for w in names)


def mark_matches(mark: Any, doc: DocumentText) -> bool:
    kind, value, key = str(mark.kind), str(mark.value), str(mark.value_key)
    if kind == "address":
        pattern = _address_pattern(value)
        return pattern is not None and any(_is_about(doc, m.start(), pattern) for m in pattern.finditer(doc.text))
    if kind == "number":
        return reference_key(doc.reference) == key or _number_pattern(key).search(doc.text) is not None
    if kind == "sender":
        return bool(key) and doc.sender_key == key
    pattern = _name_pattern(value)
    return pattern is not None and pattern.search(doc.text) is not None


@dataclass
class Match:
    """Why a document may belong to a project."""

    reasons: list[dict[str, str]]
    automatic: bool


def names_address(mark: Any, *texts: str) -> bool:
    """Does an address mark occur anywhere in *texts*, also as the address of the recipient?"""
    pattern = _address_pattern(str(mark.value)) if mark.kind == "address" else None
    return pattern is not None and any(pattern.search("\n".join(_normal_lines(text))) for text in texts)


def is_trusted(mark: Any) -> bool:
    """Return whether the person's decisions allow this mark to assign documents by itself."""
    if mark.kind == "sender":
        return False
    return int(mark.confirmed or 0) - CONFIRMATIONS * int(mark.rejected or 0) >= CONFIRMATIONS


def match(project: Project, marks: Iterable[Any], doc: DocumentText) -> Match | None:
    """Compare a document with the marks of one project; None when it does not belong there."""
    hits = [m for m in marks if mark_matches(m, doc)]
    reasons = [{"kind": str(m.kind), "value": str(m.value)} for m in hits]
    if doc.filing and doc.filing.casefold() == " ".join(str(project.name).split()).casefold():
        reasons.append({"kind": "filing", "value": doc.filing})
    # A sender that the person confirmed often is worth a suggestion by itself, but never an assignment.
    known_sender = any(
        m.kind == "sender" and int(m.confirmed or 0) - CONFIRMATIONS * int(m.rejected or 0) >= CONFIRMATIONS
        for m in hits
    )
    if len(reasons) < 2 and not known_sender and not any(r["kind"] in _STRONG for r in reasons):
        return None
    return Match(reasons, any(is_trusted(m) for m in hits))


# --------------------------------------------------------------------------- projects of a person


def projects_of(db: Session, owner_id: str, *statuses: str) -> list[Project]:
    """The person's projects with one of *statuses* (default: active), by name."""
    return (
        db.query(Project)
        .filter(Project.owner_id == owner_id, Project.status.in_(statuses or ("active",)))
        .order_by(Project.name, Project.id)
        .all()
    )


def marks_of(db: Session, project_ids: list[int]) -> dict[int, list[ProjectIdentifier]]:
    """The marks of several projects."""
    result: dict[int, list[ProjectIdentifier]] = {pid: [] for pid in project_ids}
    if project_ids:
        rows = db.query(ProjectIdentifier).filter(ProjectIdentifier.project_id.in_(project_ids))
        for mark in rows.order_by(ProjectIdentifier.id).all():
            result[int(mark.project_id)].append(mark)
    return result


def add_mark(db: Session, project: Project, kind: str, value: str, source: str = "user") -> ProjectIdentifier:
    """Add a mark, or return the one that is already there. The caller commits."""
    text, key = clean_mark(kind, value)
    db.flush()
    marks = db.query(ProjectIdentifier).filter(ProjectIdentifier.project_id == project.id)
    found = marks.filter(ProjectIdentifier.kind == kind, ProjectIdentifier.value_key == key).first()
    if found is not None:
        return found
    if marks.count() >= MAX_MARKS:
        raise ProjectError(f"At most {MAX_MARKS} marks per project")
    mark = ProjectIdentifier(project_id=project.id, kind=kind, value=text, value_key=key, source=source)
    db.add(mark)
    db.flush()
    return mark


def set_address(db: Session, project: Project, address: str | None) -> None:
    """Store the address and keep the address mark in step. An address without a house number is only noted."""
    old = address_key(project.address)
    project.address = " ".join(str(address or "").split())[:300] or None
    db.flush()
    new = address_key(project.address) or address_key(street_of(project.name))
    if old and old != new:
        db.query(ProjectIdentifier).filter(
            ProjectIdentifier.project_id == project.id,
            ProjectIdentifier.kind == "address",
            ProjectIdentifier.value_key == old,
        ).delete()
    if new:
        add_mark(db, project, "address", _address_part(project.address) or street_of(project.name) or "")


def create_project(
    db: Session, owner_id: str, name: str, *, kind: str = "other", address: str | None = None, description: str = ""
) -> Project:
    """Create an active project by hand. The caller commits."""
    clean = " ".join(str(name or "").split())[:120]
    if not clean:
        raise ProjectError("A project needs a name")
    if kind not in KINDS:
        raise ProjectError("Unknown kind of project")
    if db.query(Project).filter(Project.owner_id == owner_id, Project.status != "dismissed").count() >= MAX_PROJECTS:
        raise ProjectError(f"At most {MAX_PROJECTS} projects")
    project = Project(
        owner_id=owner_id, name=clean, kind=kind, description=description.strip()[:2000] or None, status="active"
    )
    db.add(project)
    set_address(db, project, address)
    return project


def property_objects(db: Session, owner_id: str) -> list[dict[str, Any]]:
    """The person's properties as the context profile shows them: id, name, address, kind and whose return."""
    rows = (
        db.query(Project)
        .filter(Project.owner_id == owner_id, Project.status == "active", Project.kind.in_(PROPERTY_KINDS))
        .order_by(Project.id)
        .all()
    )
    return [
        {
            "id": int(p.id),
            "name": str(p.name),
            "address": str(p.address or ""),
            "kind": str(p.kind),
            "tax_person_id": p.tax_person_id,
        }
        for p in rows
    ]


def rename_project(db: Session, project: Project, name: str) -> None:
    """Rename a project; tax entries name their property, so they follow. The caller commits."""
    old = str(project.name)
    project.name = name
    if old != name and project.kind in PROPERTY_KINDS:
        db.query(TaxItem).filter(TaxItem.owner_id == project.owner_id, TaxItem.project_label == old).update(
            {TaxItem.project_label: name}, synchronize_session=False
        )


def replace_property_objects(db: Session, owner_id: str, items: list[dict[str, Any]]) -> None:
    """Take over the list of properties from the context profile. What is no longer listed is archived.

    A property is recognised by its id, so it can be renamed, or else by its name.
    """
    rows = db.query(Project).filter(Project.owner_id == owner_id, Project.status.in_(("active", "archived"))).all()
    # An active project wins over an archived one of the same name.
    by_name = {str(p.name).casefold(): p for p in sorted(rows, key=lambda p: p.status == "active")}
    by_id = {int(p.id): p for p in rows if p.kind in PROPERTY_KINDS}
    kept: set[int] = set()
    for item in items:
        project = by_id.get(item.get("id") or 0) or by_name.get(item["name"].casefold())
        if project is None:
            project = create_project(db, owner_id, item["name"], kind=item["kind"], address=item["address"])
        else:
            rename_project(db, project, item["name"])
            project.kind, project.status = item["kind"], "active"
            set_address(db, project, item["address"])
        if "tax_person_id" in item:
            project.tax_person_id = item["tax_person_id"]
        db.flush()
        kept.add(int(project.id))
    for project in rows:
        if project.status == "active" and project.kind in PROPERTY_KINDS and int(project.id) not in kept:
            project.status = "archived"


# --------------------------------------------------------------------------- documents of a project


def own_documents(db: Session, owner_id: str) -> Query:
    """The person's own documents that may belong to a project."""
    return db.query(FileRecord).filter(
        FileRecord.owner_id == owner_id, FileRecord.is_duplicate.is_(False), FileRecord.deleted_at.is_(None)
    )


def assign_document(
    db: Session, record: FileRecord, metadata: dict[str, Any] | None = None, text: str | None = None
) -> list[ProjectDocument]:
    """Suggest or assign the owner's projects for one document. Existing decisions stay. The caller commits."""
    if not record.owner_id or record.is_duplicate:
        return []
    projects = projects_of(db, str(record.owner_id))
    if not projects:
        return []
    marks = marks_of(db, [int(p.id) for p in projects])
    known = {pid for (pid,) in db.query(ProjectDocument.project_id).filter(ProjectDocument.file_id == record.id)}
    doc = document_text(record, metadata, text)
    added = []
    for project in projects:
        if int(project.id) in known:
            continue
        found = match(project, marks[int(project.id)], doc)
        if found is not None:
            added.append(_link(db, project, int(record.id), found))
    return added


def _link(db: Session, project: Project, file_id: int, found: Match) -> ProjectDocument:
    row = ProjectDocument(
        project_id=project.id,
        file_id=file_id,
        status="confirmed" if found.automatic else "suggested",
        source="rule",
        reason=json.dumps(found.reasons, ensure_ascii=False),
    )
    db.add(row)
    return row


def match_project(db: Session, project: Project, confirmed: list[int] | None = None) -> dict[str, int]:
    """Look through the person's documents for one project, newest first. The caller commits.

    The ids of documents a trusted mark assigned are added to *confirmed*.
    """
    marks = marks_of(db, [int(project.id)])[int(project.id)]
    known = {fid for (fid,) in db.query(ProjectDocument.file_id).filter(ProjectDocument.project_id == project.id)}
    counts = {"suggested": 0, "confirmed": 0}
    query = own_documents(db, str(project.owner_id)).order_by(FileRecord.id.desc()).limit(MAX_SCAN)
    rows = query.with_entities(*_SCAN_COLUMNS).yield_per(200)
    links = []
    for row in rows:
        if int(row.id) in known:
            continue
        found = match(project, marks, document_text(row))
        if found is not None:
            links.append((int(row.id), found))
            if len(links) >= MAX_SUGGESTED_DOCUMENTS:
                break
    for file_id, found in links:
        counts[str(_link(db, project, file_id, found).status)] += 1
        if found.automatic and confirmed is not None:
            confirmed.append(file_id)
    return counts


def reasons_of(row: ProjectDocument) -> list[dict[str, str]]:
    """The marks that led to this document."""
    try:
        data = json.loads(str(row.reason or "[]"))
    except ValueError:
        return []
    return [r for r in data if isinstance(r, dict)] if isinstance(data, list) else []


def _count(marks: list[ProjectIdentifier], reasons: list[dict[str, str]], status: str, step: int) -> None:
    led = {(str(r.get("kind")), mark_key(str(r.get("kind")), str(r.get("value")))) for r in reasons if r.get("kind")}
    for mark in marks:
        if (str(mark.kind), str(mark.value_key)) in led:
            if status == "confirmed":
                mark.confirmed = max(0, int(mark.confirmed or 0) + step)
            elif status == "rejected":
                mark.rejected = max(0, int(mark.rejected or 0) + step)


def decide(db: Session, project: Project, records: list[FileRecord], *, confirm: bool) -> list[int]:
    """Store the person's yes or no for documents of a project and learn from it; return the changed file ids.

    A yes also adds the sender and, when it is the number of a contract or appears on two documents of the
    project, the reference number as marks. The caller commits.
    """
    status = "confirmed" if confirm else "rejected"
    marks = marks_of(db, [int(project.id)])[int(project.id)]
    ids = [int(r.id) for r in records]
    query = db.query(ProjectDocument).filter(ProjectDocument.project_id == project.id)
    rows = {int(row.file_id): row for row in query.filter(ProjectDocument.file_id.in_(ids)).all()} if ids else {}
    changed = []
    for record in records:
        row = rows.get(int(record.id))
        if row is not None and row.source == "user":
            if row.status == status:
                continue
            _count(marks, reasons_of(row), str(row.status), -1)
        if row is None:
            if not confirm:
                continue  # nothing was suggested, so there is nothing to refuse
            found = match(project, marks, document_text(record))
            row = ProjectDocument(
                project_id=project.id,
                file_id=record.id,
                reason=json.dumps(found.reasons if found else [], ensure_ascii=False),
            )
            db.add(row)
        row.status, row.source = status, "user"
        row.decided_at = dt.datetime.now(dt.timezone.utc)
        _count(marks, reasons_of(row), status, 1)
        changed.append(int(record.id))
    db.flush()
    if confirm and changed:
        _learn(db, project, [r for r in records if int(r.id) in set(changed)], marks)
    return changed


def _learn(db: Session, project: Project, records: list[FileRecord], marks: list[ProjectIdentifier]) -> None:
    """Take sender and number of confirmed documents as marks of the project."""
    have = {(str(m.kind), str(m.value_key)) for m in marks}
    confirmed = (
        db.query(FileRecord.ai_metadata)
        .join(ProjectDocument, ProjectDocument.file_id == FileRecord.id)
        .filter(ProjectDocument.project_id == project.id, ProjectDocument.status == "confirmed")
        .limit(MAX_SUGGESTED_DOCUMENTS)
    )
    numbers: Counter[str] = Counter()
    senders: Counter[str] = Counter()
    for row in confirmed.all():
        data = metadata_of(row)
        numbers[reference_key(_known(data.get("reference_number")))] += 1
        senders[provider_key(_known(data.get("correspondent")) or _known(data.get("absender")))] += 1
    for record in records:
        doc = document_text(record, text="")
        for kind, value, total in (
            ("sender", doc.sender, senders),
            ("number", doc.reference, numbers),
        ):
            key = mark_key(kind, value)
            if not key or (kind, key) in have:
                continue
            have.add((kind, key))
            if kind == "number" and total[key] < 2 and not _is_contract_number(db, str(project.owner_id), key):
                continue  # most likely the number of one invoice
            try:
                mark = add_mark(db, project, kind, value, source="learned")
            except ProjectError:
                continue  # too short to be useful, or the project has enough marks
            mark.confirmed = total[key]


def _is_contract_number(db: Session, owner_id: str, key: str) -> bool:
    return (
        db.query(Contract.id)
        .filter(Contract.owner_id == owner_id, Contract.reference_key == key, Contract.status.notin_(HIDDEN_STATUSES))
        .first()
        is not None
    )


def names_for_file(db: Session, record: Any) -> list[str]:
    """Names of the owner's active projects this document belongs to for sure, for companion files."""
    rows = (
        db.query(Project.name)
        .join(ProjectDocument, ProjectDocument.project_id == Project.id)
        .filter(
            ProjectDocument.file_id == record.id,
            ProjectDocument.status == "confirmed",
            Project.status == "active",
            Project.owner_id == record.owner_id,
        )
        .order_by(Project.name)
        .all()
    )
    return [str(name) for (name,) in rows]


# --------------------------------------------------------------------------- new projects from the archive

_SCAN_COLUMNS = (
    FileRecord.id,
    FileRecord.ai_metadata,
    FileRecord.document_title,
    FileRecord.ocr_text,
)


@dataclass
class _Address:
    spellings: Counter[str] = field(default_factory=Counter)
    files: list[int] = field(default_factory=list)
    senders: Counter[str] = field(default_factory=Counter)
    numbers: Counter[str] = field(default_factory=Counter)


def addresses_about(doc: DocumentText) -> dict[str, str]:
    """``{key: as written}`` of the addresses a document is about."""
    result: dict[str, str] = {}
    for found in _STREET_RE.finditer(doc.raw):
        written = " ".join(found.group(0).split())
        key = address_key(written)
        if not key or key in result:
            continue
        pattern = _address_pattern(written)
        if pattern is not None and any(_is_about(doc, m.start(), pattern) for m in pattern.finditer(doc.text)):
            result[key] = written
    return result


def suggest_projects(db: Session, owner_id: str) -> int:
    """Suggest addresses that several senders write about in three documents or more; return how many are new.

    The number of different senders says more than the number of documents: a company's own address appears on
    many letters, but nearly all of them are its own. In a large archive more senders are needed than in a small
    one. An address on a large part of all documents is the person's home rather than a matter of its own.
    A suggestion the person turned down does not come back. The caller commits.
    """
    addresses: dict[str, _Address] = {}
    totals: Counter[str] = Counter()
    number_totals: Counter[str] = Counter()
    names: dict[str, str] = {}
    documents = 0
    query = own_documents(db, owner_id).order_by(FileRecord.id.desc()).limit(MAX_SCAN)
    for row in query.with_entities(*_SCAN_COLUMNS).yield_per(200):
        documents += 1
        doc = document_text(row)
        number = reference_key(doc.reference)
        totals[doc.sender_key] += 1
        number_totals[number] += 1
        names.setdefault(doc.sender_key, doc.sender)
        names.setdefault("#" + number, doc.reference)
        for key, written in addresses_about(doc).items():
            entry = addresses.setdefault(key, _Address())
            entry.spellings[written] += 1
            entry.files.append(int(row.id))
            entry.senders[doc.sender_key] += 1
            entry.numbers[number] += 1

    existing = projects_of(db, owner_id, *STATUSES)
    taken = {str(p.suggestion_key) for p in existing if p.suggestion_key}
    for marks in marks_of(db, [int(p.id) for p in existing]).values():
        taken.update(str(m.value_key) for m in marks if m.kind == "address")
    room = MAX_SUGGESTIONS - sum(p.status == "suggested" for p in existing)
    created = 0
    large = documents >= LARGE_ARCHIVE
    most = documents * (0.15 if large else 0.5)
    for key, entry in sorted(addresses.items(), key=lambda item: (-len(item[1].senders), -len(item[1].files), item[0])):
        if created >= room:
            break
        senders = [s for s in entry.senders if s]
        if key in taken or len(entry.files) < 3 or len(senders) < (5 if large else 2):
            continue
        if documents >= 40 and len(entry.files) > most:
            continue
        _suggest(db, owner_id, key, entry, totals, number_totals, names)
        created += 1
    return created


def _suggest(
    db: Session,
    owner_id: str,
    key: str,
    entry: _Address,
    totals: Counter[str],
    number_totals: Counter[str],
    names: dict[str, str],
) -> None:
    written = entry.spellings.most_common(1)[0][0]
    project = Project(
        owner_id=owner_id, name=written[:120], address=written, status="suggested", source="ai", suggestion_key=key
    )
    db.add(project)
    add_mark(db, project, "address", written, source="found")
    # Senders that mostly write about this address, and numbers that appear nowhere else.
    found = [("sender", names[s]) for s, n in entry.senders.most_common(20) if s and n >= 2 and n * 5 >= totals[s] * 3]
    found += [
        ("number", names["#" + n])
        for n, hits in entry.numbers.most_common(20)
        if hits >= 2 and hits == number_totals[n]
    ]
    for kind, value in found:
        try:
            add_mark(db, project, kind, value, source="found")
        except ProjectError:
            continue
    reason = Match([{"kind": "address", "value": written}], automatic=False)
    for file_id in entry.files[:MAX_SUGGESTED_DOCUMENTS]:
        _link(db, project, file_id, reason)
