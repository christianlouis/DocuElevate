"""Whose tax return a receipt belongs to, and which property it is about. No AI.

The same invoice counts differently depending on the building: work on a rented flat is a cost of renting it out, work
at home is a household service, and an invoice to the owners' association (WEG) belongs to nobody's return, because
each owner gets their share from the yearly statement.  Whoever does the return of a parent as well keeps both apart.

People and properties are settings of the user: :class:`~app.models.TaxPerson` and the projects of the kinds
``rental``, ``own_use`` and ``association`` with their marks.  Compared are the recipient and the addresses a letter
is about.  The result only shapes suggestions; what a person confirmed, rejected or entered is never changed.

Keys in ``TaxItem.person_owner_id``: an account, ``taxperson:<id>`` or ``property:<id>`` (an association).
No names or addresses are written to a log line.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy.orm import Session

from app.models import FileRecord, Project, ProjectIdentifier, TaxItem, TaxPerson
from app.utils.own_invoices import is_person, names_of
from app.utils.projects import (
    PROPERTY_KINDS,
    DocumentText,
    ProjectError,
    document_text,
    mark_matches,
    marks_of,
    names_address,
    projects_of,
)
from app.utils.tax_categories import default_purpose
from app.utils.tax_learning import details_of, look_again

PERSON_PREFIX = "taxperson:"
PROPERTY_PREFIX = "property:"
MAX_PEOPLE = 10
MAX_NAMES = 10

#: Marks that say what a letter is about. A sender or a tenant alone does not.
_MARKS = ("address", "number", "name")
_ASSOCIATION = re.compile(r"\bWEG\b|(?i:eigent(?:ü|ue)mergemeinschaft|owners.? association)")
#: Costs of a building that the model puts elsewhere because it does not know that the building is rented out.
_COSTS = ("household_services", "rental", "other", "insurance_pension", "business_expense", "work_expenses")
#: Letters that tell by the property whose return they are, without being a cost of it.
_BY_PROPERTY = (*_COSTS, "tax_office")


@dataclass(frozen=True)
class Place:
    """A property with its marks. ``person`` is the key of the return it belongs to, ``None`` for the owner's own."""

    id: int
    name: str
    kind: str
    person: str | None
    marks: tuple[ProjectIdentifier, ...]


@dataclass
class Places:
    """What the user entered: properties, and the names of the other people by key."""

    own_names: list[str] = field(default_factory=list)
    places: list[Place] = field(default_factory=list)
    people: dict[str, list[str]] = field(default_factory=dict)

    def __bool__(self) -> bool:
        return bool(self.places or self.people)


@dataclass(frozen=True)
class Found:
    """Where a letter belongs. ``person`` is ``None`` for the owner's own return, ``place`` when no property fits."""

    person: str | None = None
    place: Place | None = None


# --------------------------------------------------------------------------- the settings


def person_key_of(person_id: int) -> str:
    """The key of somebody without an account."""
    return f"{PERSON_PREFIX}{int(person_id)}"


def property_key(project_id: int) -> str:
    """The key of an owners' association."""
    return f"{PROPERTY_PREFIX}{int(project_id)}"


def _id_in(key: str | None, prefix: str) -> int | None:
    rest = str(key or "").removeprefix(prefix)
    return int(rest) if str(key or "").startswith(prefix) and rest.isascii() and rest.isdigit() else None


def is_ours(key: str | None) -> bool:
    """Is this the key of somebody without an account or of an association?"""
    return _id_in(key, PERSON_PREFIX) is not None or _id_in(key, PROPERTY_PREFIX) is not None


def _names(person: TaxPerson) -> list[str]:
    try:
        values = json.loads(str(person.names or "[]"))
    except ValueError:
        values = []
    return [str(value) for value in values] if isinstance(values, list) else []


def people_of(db: Session, owner_id: str) -> list[dict[str, Any]]:
    """The people whose tax return the user also does."""
    rows = db.query(TaxPerson).filter(TaxPerson.owner_id == owner_id).order_by(TaxPerson.id).all()
    return [{"id": int(p.id), "name": str(p.name), "names": _names(p)} for p in rows]


def replace_people(db: Session, owner_id: str, items: list[dict[str, Any]]) -> None:
    """Take over the list of people. The caller commits.

    Raises:
        ProjectError: Too many, two of the same name, or somebody is removed whose receipts were answered already.
    """
    rows = {int(p.id): p for p in db.query(TaxPerson).filter(TaxPerson.owner_id == owner_id).all()}
    wanted = [(item, " ".join(str(item.get("name") or "").split())[:120]) for item in items]
    wanted = [(item, name) for item, name in wanted if name]
    if len(wanted) > MAX_PEOPLE:
        raise ProjectError(f"At most {MAX_PEOPLE} people")
    if len({name.casefold() for _item, name in wanted}) < len(wanted):
        raise ProjectError("Two people have the same name")
    kept: set[int] = set()
    for item, name in wanted:
        person = rows.get(item.get("id") or 0)
        if person is None:
            person = TaxPerson(owner_id=owner_id)
            db.add(person)
        names = [" ".join(str(one).split())[:200] for one in item.get("names") or []]
        person.name = name
        person.names = json.dumps(list(dict.fromkeys(n for n in names if n))[:MAX_NAMES], ensure_ascii=False)
        db.flush()
        kept.add(int(person.id))
    for person_id, person in rows.items():
        if person_id in kept:
            continue
        items_of = db.query(TaxItem).filter(TaxItem.person_owner_id == person_key_of(person_id))
        if items_of.filter((TaxItem.source != "ai") | (TaxItem.status != "suggested")).first():
            raise ProjectError(f"{person.name} still has receipts in a tax return")
        items_of.update({TaxItem.person_owner_id: TaxItem.owner_id}, synchronize_session=False)
        db.query(Project).filter(Project.tax_person_id == person_id).update(
            {Project.tax_person_id: None}, synchronize_session=False
        )
        db.delete(person)
    db.flush()


def check_people(db: Session, owner_id: str, objects: Iterable[dict[str, Any]]) -> None:
    """Refuse a property that names somebody else's person."""
    known = {one["id"] for one in people_of(db, owner_id)}
    if any(one.get("tax_person_id") is not None and one["tax_person_id"] not in known for one in objects):
        raise ProjectError("Unknown person")


def section_of(category: str, label: str | None) -> str:
    """The property an entry is listed under within its group, or ``""``; a trip's label makes no section."""
    return str(label or "") if category in ("rental", "household_services") else ""


def names_by_key(db: Session, keys: Iterable[str | None]) -> dict[str, dict[str, Any]]:
    """``{key: {name, association}}`` for the keys that are no accounts. Pass only keys of visible entries."""
    people = {i for key in keys if (i := _id_in(key, PERSON_PREFIX)) is not None}
    buildings = {i for key in keys if (i := _id_in(key, PROPERTY_PREFIX)) is not None}
    found: dict[str, dict[str, Any]] = {}
    if people:
        for person_id, name in db.query(TaxPerson.id, TaxPerson.name).filter(TaxPerson.id.in_(people)):
            found[person_key_of(person_id)] = {"name": str(name), "association": False}
    if buildings:
        for project_id, name in db.query(Project.id, Project.name).filter(Project.id.in_(buildings)):
            found[property_key(project_id)] = {"name": str(name), "association": True}
    return found


def places_of(db: Session, owner_id: str | None) -> Places:
    """Load what the user entered."""
    if not owner_id:
        return Places()
    projects = [p for p in projects_of(db, owner_id) if p.kind in PROPERTY_KINDS]
    marks = marks_of(db, [int(p.id) for p in projects])
    result = Places(people={person_key_of(one["id"]): [one["name"], *one["names"]] for one in people_of(db, owner_id)})
    for project in projects:
        person = person_key_of(project.tax_person_id) if project.tax_person_id else None
        if project.kind == "association":
            person = property_key(int(project.id))
        own = tuple(m for m in marks[int(project.id)] if m.kind in _MARKS)
        result.places.append(Place(int(project.id), str(project.name), str(project.kind), person, own))
    if result:
        result.own_names = names_of(db, owner_id)
    return result


# --------------------------------------------------------------------------- one letter


def _recipient(places: Places, text: str) -> str | None:
    """The other person a letter is addressed to; ``None`` when it is (also) addressed to the user."""
    if is_person(text, places.own_names):
        return None
    found = [key for key, names in places.people.items() if is_person(text, names)]
    return found[0] if len(found) == 1 else None


def find(places: Places, doc: DocumentText, category: str) -> Found:
    """Say whose return a letter belongs to and which property it is about."""
    person = _recipient(places, doc.recipient)
    about = [p for p in places.places if any(mark_matches(m, doc) for m in p.marks)]
    if _ASSOCIATION.search(doc.recipient):
        buildings = [p for p in places.places if p.kind == "association"]
        named = [p for p in buildings if any(names_address(m, doc.recipient) for m in p.marks)]
        named = named or [p for p in about if p.kind == "association"]
        # A letter to an association nobody entered is left where it is, not given to a flat in that building.
        return Found(named[0].person, named[0]) if len(named) == 1 else Found(person)
    # Flat and association share the address; a letter to a person is about the flat.
    about = [p for p in about if p.kind != "association"] or about
    # The home is often only where the invoice for a rented flat was sent to.
    about = [p for p in about if p.kind != "own_use"] or about
    if category in _BY_PROPERTY and about:
        returns = {p.person for p in about}
        if len(returns) == 1:
            person = returns.pop()
        if len(about) == 1 and _counts_for(about[0], category):
            return Found(person, about[0])
    if category == "household_services" and not about:
        # Work at home: the home's address is only in the address field.
        homes = [
            p
            for p in places.places
            if p.kind == "own_use" and p.person == person and any(names_address(m, doc.raw) for m in p.marks)
        ]
        if len(homes) == 1:
            return Found(person, homes[0])
    return Found(person)


def by_rules(places: Places, found: Found, keys: list[str], category: str) -> Found:
    """Let the person's own rules and answers about a letter (*keys*) speak before the marks of the properties."""
    from app.utils.assignment_rules import ME, tax_target

    person, property_id = tax_target(keys)
    place = next((p for p in places.places if p.id == property_id), None)
    if place is not None:
        found = Found(place.person, place if _counts_for(place, category) else None)
    if person == ME or person in places.people:
        whose = None if person == ME else person
        found = Found(whose, found.place if found.place and found.place.person == whose else None)
    return found


def _counts_for(place: Place, category: str) -> bool:
    if place.kind == "own_use":
        return category == "household_services"
    return category in _COSTS


def _put(item: TaxItem, found: Found) -> None:
    """Write the result to an entry nobody decided about."""
    before = item.project_label
    item.person_owner_id = found.person or item.owner_id
    place = found.place
    item.project_label = place.name if place else None
    if place and place.kind == "rental":
        category = "rental"
    elif item.category == "rental" and before and (place is None or place.kind != "rental"):
        category = "household_services"  # the property is no longer rented out: back to what is usual
    else:
        return
    if item.category != category:
        item.category, item.first_category, item.travel_kind = category, None, None
        item.advice = item.advice_reason = None
        item.advice_out = False
    item.purpose = default_purpose(category)


def place_new(
    db: Session, record: FileRecord, items: list[TaxItem], metadata: dict[str, Any], text: str | None = None
) -> None:
    """Sort the suggestions for a letter that was just read. Entries of other accounts stay with them."""
    mine = [i for i in items if i.person_owner_id == record.owner_id]
    places = places_of(db, record.owner_id) if mine else Places()
    if not places:
        return
    from app.utils.assignment_rules import targets_now

    doc = document_text(record, metadata, text)
    keys = targets_now(db, str(record.owner_id), [int(record.id)]).get(int(record.id), [])
    for item in mine:
        _put(item, by_rules(places, find(places, doc, str(item.category)), keys, str(item.category)))


def sort_again(db: Session, owner_id: str) -> list[int]:
    """Sort the open suggestions again after the settings changed; return the changed document ids. Commits.

    Entries that were confirmed because the kind of document leaves no doubt only change to another person.
    """
    from app.tasks.agent_sidecar import queue_sidecar_refresh
    from app.utils.assignment_rules import targets_now

    places = places_of(db, owner_id)
    ruled = targets_now(db, owner_id)
    rows = (
        db.query(TaxItem, FileRecord)
        .join(FileRecord, TaxItem.file_id == FileRecord.id)
        .filter(
            TaxItem.owner_id == owner_id,
            FileRecord.owner_id == owner_id,
            FileRecord.deleted_at.is_(None),
            TaxItem.source == "ai",
            TaxItem.status != "rejected",
        )
        .order_by(TaxItem.id)
    )
    changed: set[int] = set()
    people: set[str | None] = set()
    for item, record in rows.yield_per(100):
        if item.person_owner_id != owner_id and not is_ours(item.person_owner_id):
            continue  # another account, named when the letter was given to its recipients
        before = (item.person_owner_id, item.project_label, item.category)
        # "rental" with a property may come from us; ask again as for any work on a building.
        ours = item.category == "rental" and item.project_label
        category = "household_services" if ours else str(item.category)
        found = find(places, document_text(record, details_of(record.ai_metadata)), category)
        found = by_rules(places, found, ruled.get(int(record.id), []), category)
        if item.status == "suggested":
            _put(item, found)
        else:
            item.person_owner_id = found.person or owner_id
        if before != (item.person_owner_id, item.project_label, item.category):
            changed.add(int(record.id))
            people.add(item.person_owner_id)
    db.flush()
    for person in people:
        look_again(db, owner_id, person)
    db.commit()
    for file_id in sorted(changed):
        queue_sidecar_refresh(file_id, db)
    return sorted(changed)


# --------------------------------------------------------------------------- by hand


def choices(db: Session, owner_id: str | None) -> list[dict[str, Any]]:
    """What a person can choose for an entry: each return, then each property. Empty when there is only one return."""
    places = places_of(db, owner_id)
    if not places:
        return []
    people = {person_key_of(one["id"]): one["name"] for one in people_of(db, str(owner_id))}
    result: list[dict[str, Any]] = [{"key": "me", "name": "", "kind": "me", "person": ""}]
    result += [{"key": key, "name": name, "kind": "person", "person": name} for key, name in people.items()]
    result += [
        {"key": property_key(p.id), "name": p.name, "kind": p.kind, "person": people.get(p.person or "", "")}
        for p in places.places
    ]
    return result


def choice_of(item: TaxItem, options: list[dict[str, Any]]) -> str:
    """The key of the option an entry has now."""
    if item.project_label:
        for option in options:
            if option["key"].startswith(PROPERTY_PREFIX) and option["name"] == item.project_label:
                return str(option["key"])
    return str(item.person_owner_id) if is_ours(item.person_owner_id) else "me"


def place_by_hand(db: Session, item: TaxItem, key: str) -> None:
    """Put an entry where the person says; *key* is one of :func:`choices`.

    Raises:
        ProjectError: The key names nothing of this owner.
    """
    places = places_of(db, item.owner_id)
    if key == "me":
        found = Found()
    elif key in places.people:
        found = Found(key)
    else:
        place = next((p for p in places.places if property_key(p.id) == key), None)
        if place is None:
            raise ProjectError("Unknown person or property")
        found = Found(place.person, place)
    item.person_owner_id = found.person or item.owner_id
    item.project_label = found.place.name if found.place else None
