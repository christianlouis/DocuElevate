"""Whose contract it is, for the contracts page and its monthly costs. No AI, nothing is stored.

The person comes from the holder a letter names, compared with the names of the owner, the members of their Tribes
and the people whose tax return they do (:class:`~app.models.TaxPerson`). A contract of an owners' association belongs
to the association. What the person chose themselves (``Contract.person_key``) comes first.

Rent that the owner receives is no cost: there the owner is the provider and a stranger the holder.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy.orm import Session

from app.models import Contract, Project
from app.services.contract_reviews import properties_of
from app.utils.contracts import monthly_total
from app.utils.own_invoices import is_person, names_of
from app.utils.tax_places import people_of, person_key_of, property_key
from app.utils.tribe_people import tribe_people

SELF = "self"
#: Nobody we know, or the letters do not say.
NOBODY = ""
#: Money that comes in.
INCOME = "income"

_ASSOCIATION = re.compile(r"\bWEG\b|(?i:eigent(?:ü|ue)mergemeinschaft|owners.? association)")
#: What an owner pays to the association is the owner's own cost.
_OWNERS_SHARE = re.compile(r"hausgeld|wohngeld|service charge|maintenance fee", re.IGNORECASE)
_WORD = re.compile(r"[^\W\d_]+")


@dataclass(frozen=True)
class Somebody:
    """One person or association with the ways letters write the name."""

    key: str
    name: str
    names: tuple[str, ...] = ()


@dataclass
class People:
    """Everybody a contract can belong to, in the order they are shown."""

    persons: list[Somebody] = field(default_factory=list)
    associations: dict[int, Somebody] = field(default_factory=dict)
    #: Property to the person whose tax return it belongs to.
    owners: dict[int, str] = field(default_factory=dict)

    @property
    def everybody(self) -> list[Somebody]:
        """The persons, then the associations."""
        return [*self.persons, *self.associations.values()]


def _named(text: str, somebody: Somebody) -> bool:
    if is_person(text, somebody.names):
        return True
    joined = "".join(_WORD.findall(text.casefold()))
    return any(joined == "".join(_WORD.findall(name.casefold())) for name in somebody.names)


def _by_initial(text: str, persons: list[Somebody]) -> list[Somebody]:
    """Find "T. Muster" when only one person fits."""
    words = _WORD.findall(text.casefold())
    if len(words) < 2 or len(words[0]) != 1:
        return []
    fits = []
    for one in persons:
        full = [parts for name in one.names if len(parts := _WORD.findall(name.casefold())) > 1]
        if any(parts[0][0] == words[0] and set(words[1:]) <= set(parts[1:]) for parts in full):
            fits.append(one)
    return fits if len(fits) == 1 else []


def _find(text: str | None, persons: list[Somebody]) -> list[Somebody]:
    """The persons a name stands for, several for a contract they have together."""
    if not text:
        return []
    return [one for one in persons if _named(text, one)] or _by_initial(text, persons)


def people_for(db: Session, owner_id: str | None) -> People:
    """Load everybody a contract of *owner_id* can belong to."""
    result = People()
    for one in tribe_people(db, owner_id):
        names = tuple(dict.fromkeys([one.name, *names_of(db, one.user_id)]))
        result.persons.append(Somebody(SELF if one.is_self else str(one.user_id), one.name, names))
    if owner_id is None:
        return result
    for person in people_of(db, owner_id):
        names = tuple(dict.fromkeys([person["name"], *person["names"]]))
        result.persons.append(Somebody(person_key_of(person["id"]), person["name"], names))
    properties: list[Project] = properties_of(db, owner_id)
    for project in properties:
        project_id = int(project.id)
        if project.kind == "association":
            result.associations[project_id] = Somebody(property_key(project_id), str(project.name))
        else:
            result.owners[project_id] = person_key_of(int(project.tax_person_id)) if project.tax_person_id else SELF
    return result


def person_of(contract: Contract, people: People) -> tuple[str, ...]:
    """The keys of those a contract belongs to: one, several who have it together, or ``("",)`` for nobody known."""
    if contract.person_key and any(one.key == contract.person_key for one in people.everybody):
        return (str(contract.person_key),)
    project_id = int(contract.project_id or 0)
    association = people.associations.get(project_id)
    if association and not _OWNERS_SHARE.search(str(contract.name or "")) and contract.category != "home":
        return (association.key,)
    holder = str(contract.holder or "").strip()
    found = _find(holder, people.persons)
    if found:
        return tuple(one.key for one in found)
    if holder:
        if association and _ASSOCIATION.search(holder):
            return (association.key,)
        return (INCOME,) if _find(str(contract.provider or ""), people.persons) else (NOBODY,)
    return (people.owners.get(project_id, NOBODY),)


def without_income(contracts: Iterable[Contract], people: People) -> list[Contract]:
    """Leave out the contracts that bring money in."""
    return [one for one in contracts if person_of(one, people) != (INCOME,)]


def monthly_costs(contracts: Iterable[Contract], people: People) -> int:
    """What the active contracts cost per month, in cents."""
    return monthly_total(without_income(contracts, people))


def groups_of(contracts: Iterable[Contract], people: People) -> list[dict[str, Any]]:
    """Everybody who has one of *contracts*: ``key``, ``name`` and what their active contracts cost per month.

    People who have a contract together are a group of their own, so that no cost is counted twice. ``name`` is empty
    for contracts of nobody known and for income; the page has words for these.
    """
    order = [one.key for one in people.everybody]
    names = {one.key: one.name for one in people.everybody}
    found: dict[tuple[str, ...], list[Contract]] = {}
    for contract in contracts:
        found.setdefault(person_of(contract, people), []).append(contract)

    def place(keys: tuple[str, ...]) -> tuple[bool, bool, list[int]]:
        known = [order.index(key) for key in keys if key in names]
        return not known, keys == (INCOME,), [len(keys), *known]

    return [
        {
            "key": group_key(keys),
            "name": " + ".join(names[key] for key in keys if key in names),
            "income": keys == (INCOME,),
            "monthly_cents": monthly_total(found[keys]),
        }
        for keys in sorted(found, key=place)
    ]


def group_key(keys: tuple[str, ...]) -> str:
    """The key of a group in the answer of the API."""
    return "+".join(keys)
