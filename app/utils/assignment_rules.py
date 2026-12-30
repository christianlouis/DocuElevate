"""Rules a person writes in their own words: which letters concern whom, and why a letter was assigned.

"Whatever goes to Grandma or to Gartenweg 5 is about Grandma" becomes conditions that are compared with every letter
by fixed rules. AI only helps to understand the sentence (:mod:`app.utils.rule_words`); it never assigns a letter.

* ``about``: the letter concerns the target. That is a note, sorts open tax suggestions and puts the letter with a
  property. Nobody gets access by it.
* ``address``: the letter lies with a member of the Tribe, exactly as if it were addressed to them.

Of several rules about the same question the more precise one counts, and of two equally precise ones the newer.
What a person answered about a letter always stands: a rule marked as wrong there never catches it again.
No sentence, name or address is written to a log line.
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Iterable
from dataclasses import dataclass, field
from functools import cached_property
from typing import Any

from sqlalchemy import ColumnElement, or_, true
from sqlalchemy.orm import Query, Session

from app.models import AssignmentHit, AssignmentRule, DocumentRecipient, FileRecord, Project, ProjectDocument
from app.utils.contracts import reference_key
from app.utils.pass_on import REASON_ADDRESSEE, _keep_with_owner, address_to, addressees, refusal, take_back
from app.utils.projects import (
    PROPERTY_KINDS,
    DocumentText,
    _address_part,
    _address_pattern,
    _normal_lines,
    _number_pattern,
    document_text,
    own_documents,
    projects_of,
)
from app.utils.recipient_classifier import ADDRESS_ZONE_CHARS, _fold, _name_pattern
from app.utils.tax_places import PERSON_PREFIX, PROPERTY_PREFIX, people_of, person_key_of, property_key
from app.utils.tribe_people import tribe_people

logger = logging.getLogger(__name__)

ABOUT, ADDRESS = "about", "address"
APPLIED, WRONG, MANUAL = "applied", "wrong", "manual"
ME = "me"
MEMBER_PREFIX = "member:"
KINDS = ("recipient", "sender", "address", "number", "text")
#: How much a condition says about a letter. A word may stand anywhere, a number belongs to one contract.
_WEIGHT = {"number": 5, "address": 4, "recipient": 4, "sender": 2, "text": 1}
MAX_RULES = 100
MAX_GROUPS = 20
MAX_TOGETHER = 5
MAX_SENTENCE = 500
#: Newest letters read for a preview, so that it answers while somebody waits. The task reads all of them.
MAX_PREVIEW = 1500
#: Letters of a rule that a suggested change is compared with.
MAX_COMPARED = 400
_STREET_ENDING = re.compile(r"(?:stra(?:ß|ss)e|str\.?)$", re.IGNORECASE)
_COLUMNS = (FileRecord.id, FileRecord.ai_metadata, FileRecord.document_title, FileRecord.ocr_text)


class RuleError(ValueError):
    """A rule cannot be stored; the message is a translation key below ``rules.error_``."""


@dataclass(frozen=True)
class Condition:
    """One thing a letter has to show."""

    kind: str
    value: str

    def to_dict(self) -> dict[str, str]:
        """Return the stored form."""
        return {"kind": self.kind, "value": self.value}


Group = tuple[Condition, ...]


@dataclass(frozen=True)
class Conditions:
    """At least one group has to match as a whole, and no exception may."""

    groups: tuple[Group, ...]
    exceptions: tuple[Condition, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        """Return the stored form."""
        return {
            "any": [[one.to_dict() for one in group] for group in self.groups],
            "except": [one.to_dict() for one in self.exceptions],
        }


@dataclass(frozen=True)
class Target:
    """Somebody or something a letter can be about. ``kind`` is ``me``, ``person``, ``property`` or ``member``."""

    key: str
    name: str
    kind: str
    names: tuple[str, ...] = ()


@dataclass
class Letter:
    """A letter as the conditions see it."""

    doc: DocumentText

    @cached_property
    def text(self) -> str:
        """Everything that was read, in one spelling."""
        return _fold(self.doc.raw)

    @cached_property
    def recipient(self) -> str:
        """Whom it goes to; the top of the first page when nobody was recognised."""
        return _fold(self.doc.recipient or self.doc.raw[:ADDRESS_ZONE_CHARS])

    @cached_property
    def sender(self) -> str:
        """Who wrote it."""
        return _fold(self.doc.sender)

    @cached_property
    def lines(self) -> str:
        """Text and recipient with one spelling of streets."""
        return "\n".join([self.doc.text, *_normal_lines(self.doc.recipient)])


@dataclass(frozen=True)
class Match:
    """The conditions a letter fulfils, and how precise they are."""

    reasons: Group
    score: int


# --------------------------------------------------------------------------- reading and checking a rule


def _condition(item: Any) -> Condition:
    if not isinstance(item, dict) or item.get("kind") not in KINDS:
        raise RuleError("condition")
    kind, value = str(item["kind"]), " ".join(str(item.get("value") or "").split())[:200]
    letters = re.sub(r"[^0-9a-z]", "", _fold(value))
    if kind == "address" and _address_part(value) is None:
        raise RuleError("address")
    if kind == "number" and (len(reference_key(value)) < 5 or sum(c.isdigit() for c in value) < 3):
        raise RuleError("number")
    if len(letters) < 3:
        raise RuleError("short")
    return Condition(kind, value)


def read_conditions(data: Any) -> Conditions:
    """Check conditions that come from a form, the AI or the database.

    Raises:
        RuleError: Something is missing or would match nearly every letter.
    """
    groups = data.get("any") if isinstance(data, dict) else None
    exceptions = data.get("except") or [] if isinstance(data, dict) else []
    if not isinstance(groups, list) or not isinstance(exceptions, list):
        raise RuleError("condition")
    found = [tuple(dict.fromkeys(map(_condition, group))) for group in groups if isinstance(group, list) and group]
    if not found:
        raise RuleError("empty")
    if len(found) > MAX_GROUPS or len(exceptions) > MAX_GROUPS or any(len(group) > MAX_TOGETHER for group in found):
        raise RuleError("many")
    return Conditions(tuple(dict.fromkeys(found)), tuple(dict.fromkeys(map(_condition, exceptions))))


def conditions_of(rule: AssignmentRule) -> Conditions:
    """Return the stored conditions; a damaged entry matches nothing."""
    try:
        return read_conditions(json.loads(str(rule.conditions)))
    except (ValueError, RuleError):
        return Conditions(())


def targets_of(db: Session, owner_id: str) -> list[Target]:
    """Return whom and what this person's letters can be about, themselves first."""
    people = tribe_people(db, owner_id)
    result = [Target(ME, people[0].name, "me")]
    result += [
        Target(person_key_of(one["id"]), one["name"], "person", tuple(one["names"])) for one in people_of(db, owner_id)
    ]
    result += [Target(f"{MEMBER_PREFIX}{one.user_id}", one.name, "member") for one in people if not one.is_self]
    result += [
        Target(property_key(int(one.id)), str(one.name), "property", (str(one.address),) if one.address else ())
        for one in projects_of(db, owner_id)
        if one.kind in PROPERTY_KINDS
    ]
    return result


def check_target(targets: Iterable[Target], action: str, key: str) -> Target:
    """Return the target *key*, or raise :class:`RuleError`. Only a member of the Tribe can get letters."""
    target = next((one for one in targets if one.key == key), None)
    if target is None:
        raise RuleError("target")
    if action not in (ABOUT, ADDRESS) or (action == ADDRESS and target.kind != "member"):
        raise RuleError("action")
    return target


# --------------------------------------------------------------------------- comparing


def condition_matches(condition: Condition, letter: Letter) -> bool:
    """Compare one condition with a letter."""
    if condition.kind == "address":
        pattern = _address_pattern(condition.value)
        return pattern is not None and pattern.search(letter.lines) is not None
    if condition.kind == "number":
        key = reference_key(condition.value)
        return reference_key(letter.doc.reference) == key or _number_pattern(key).search(letter.lines) is not None
    pattern = _name_pattern(condition.value)
    where = {"recipient": letter.recipient, "sender": letter.sender}.get(condition.kind, letter.text)
    return pattern is not None and pattern.search(where) is not None


def match(conditions: Conditions, letter: Letter) -> Match | None:
    """Return the most precise group the letter fulfils, or ``None``."""
    found = [group for group in conditions.groups if all(condition_matches(one, letter) for one in group)]
    if not found or any(condition_matches(one, letter) for one in conditions.exceptions):
        return None
    best = max(found, key=lambda group: sum(_WEIGHT[one.kind] for one in group))
    return Match(best, sum(_WEIGHT[one.kind] for one in best))


def letter_of(record: Any, metadata: dict[str, Any] | None = None, text: str | None = None) -> Letter:
    """Prepare a letter, or a row with the columns of one, for comparing."""
    return Letter(document_text(record, metadata, text))


def rules_of(db: Session, owner_id: str) -> list[AssignmentRule]:
    """Return a person's rules, the newest first."""
    return db.query(AssignmentRule).filter(AssignmentRule.owner_id == owner_id).order_by(AssignmentRule.id.desc()).all()


@dataclass
class RuleSet:
    """The rules of one person that count, with what is needed to compare them."""

    about: list[tuple[AssignmentRule, Conditions]] = field(default_factory=list)
    address: list[tuple[AssignmentRule, Conditions]] = field(default_factory=list)

    def about_letter(self, letter: Letter, skip: set[int]) -> list[tuple[AssignmentRule, Match]]:
        """Return the rule that counts for the person and the one for the property, as far as there is one."""
        best: dict[bool, tuple[AssignmentRule, Match]] = {}
        for rule, conditions in self.about:  # newest first, so an equally precise older one does not replace it
            found = None if int(rule.id) in skip else match(conditions, letter)
            place = _is_property(rule.target)
            if found is not None and (place not in best or found.score > best[place][1].score):
                best[place] = (rule, found)
        return list(best.values())


def active_rules(db: Session, owner_id: str) -> RuleSet:
    """Return the rules that are switched on and whose person or property still exists."""
    rules = [rule for rule in rules_of(db, owner_id) if rule.enabled]
    known = {one.key for one in targets_of(db, owner_id)} if rules else set()
    result = RuleSet()
    for rule in rules:
        if rule.target in known:
            (result.address if rule.action == ADDRESS else result.about).append((rule, conditions_of(rule)))
    return result


def _word(value: str) -> str:
    """Return a LIKE pattern for the longest word, tolerant of umlauts and of the endings of streets."""
    words = [re.sub(r"[^0-9a-zA-Z]", "%", _STREET_ENDING.sub("", word)) for word in value.split()]
    words = [re.sub(r"(?i)ae|oe|ue|ss", "%", word).strip("%") for word in words]
    longest = max(words, key=lambda word: len(word.replace("%", "")), default="")
    return f"%{longest}%" if len(longest.replace("%", "")) >= 3 else ""


def _might_match(condition: Condition) -> ColumnElement[bool]:
    """Narrow the archive down in the database; what is left is compared exactly."""
    if condition.kind == "number":
        pattern = "%" + "%".join(reference_key(condition.value)) + "%"
    else:
        pattern = _word(condition.value)
    if not pattern:
        return true()
    return or_(*(column.ilike(pattern) for column in _COLUMNS[1:]))


def candidates(db: Session, owner_id: str, several: Iterable[Conditions]) -> Query:
    """Return the letters that may fulfil one of *several*, newest first."""
    # One condition of a group is enough to narrow it down: the most precise one.
    firsts = {max(group, key=lambda one: _WEIGHT[one.kind]) for conditions in several for group in conditions.groups}
    query = own_documents(db, owner_id).filter(or_(*(_might_match(one) for one in firsts)))
    return query.order_by(FileRecord.id.desc()).with_entities(*_COLUMNS)


# --------------------------------------------------------------------------- answers and hits


def _hits(db: Session, owner_id: str) -> Query:
    return db.query(AssignmentHit).filter(AssignmentHit.owner_id == owner_id)


def _wrong_rules(db: Session, owner_id: str, file_id: int) -> set[int]:
    rows = _hits(db, owner_id).filter(AssignmentHit.file_id == file_id, AssignmentHit.status == WRONG)
    return {int(row.rule_id) for row in rows if row.rule_id is not None}


def answer_of(db: Session, owner_id: str, file_id: int) -> AssignmentHit | None:
    """Return what the person said themselves about whom a letter concerns."""
    return _hits(db, owner_id).filter(AssignmentHit.file_id == file_id, AssignmentHit.status == MANUAL).first()


def _is_property(key: Any) -> bool:
    return str(key).startswith(PROPERTY_PREFIX)


def _settled(row: AssignmentHit | None) -> set[bool]:
    """Return which questions an answer settles: that for the person (False), that for the property (True)."""
    if row is None:
        return set()
    return {_is_property(row.target)} if row.target else {False, True}


def _put_with_property(db: Session, file_id: int, project_id: int) -> None:
    """Put a letter with a property, unless somebody already decided about that."""
    row = db.query(ProjectDocument).filter_by(project_id=project_id, file_id=file_id).first()
    if row is not None and row.status == "suggested":
        row.status, row.source = "confirmed", "words"
    elif row is None:
        db.add(ProjectDocument(project_id=project_id, file_id=file_id, status="confirmed", source="words", reason="[]"))


def _sync_property(db: Session, owner_id: str, file_id: int, keys: Iterable[str]) -> None:
    """Let the properties of a letter follow the rules. What the person or a mark decided there stays."""
    wanted = {int(key.removeprefix(PROPERTY_PREFIX)) for key in keys if _is_property(key)}
    mine = db.query(Project.id).filter(Project.owner_id == owner_id)
    rows = db.query(ProjectDocument).filter(ProjectDocument.file_id == file_id, ProjectDocument.source == "words")
    for row in rows.filter(ProjectDocument.project_id.in_(mine)).all():
        if int(row.project_id) not in wanted:
            db.delete(row)
    for project_id in wanted:
        _put_with_property(db, file_id, project_id)


def _note(
    db: Session, owner_id: str, file_id: int, letter: Letter, rules: RuleSet, wrong: set[int], settled: set[bool]
) -> bool:
    """Bring the stored ``about`` hits of one letter in step with the rules; return whether something changed."""
    chosen = {
        int(rule.id): rule
        for rule, _match in rules.about_letter(letter, wrong)
        if _is_property(rule.target) not in settled
    }
    changed = False
    stored = _hits(db, owner_id).filter(
        AssignmentHit.file_id == file_id, AssignmentHit.status == APPLIED, AssignmentHit.action == ABOUT
    )
    for row in stored.all():
        rule = chosen.pop(int(row.rule_id or 0), None)
        if rule is None:
            db.delete(row)
            changed = True
        elif row.target != rule.target:
            row.target, changed = rule.target, True
    for rule in chosen.values():
        db.add(
            AssignmentHit(
                owner_id=owner_id, file_id=file_id, rule_id=rule.id, action=ABOUT, target=rule.target, status=APPLIED
            )
        )
        changed = True
    if changed:
        db.flush()
        _sync_property(db, owner_id, file_id, targets_now(db, owner_id, [file_id]).get(file_id, []))
    return changed


def note_letter(
    db: Session, record: FileRecord, metadata: dict[str, Any] | None = None, text: str | None = None
) -> bool:
    """Say whom one letter is about, by the rules of its owner. The caller commits."""
    if not record.owner_id or record.is_duplicate:
        return False
    owner_id, file_id = str(record.owner_id), int(record.id)
    rules = active_rules(db, owner_id)
    if not rules.about:
        return False
    settled = _settled(answer_of(db, owner_id, file_id))
    letter = letter_of(record, metadata, text)
    return _note(db, owner_id, file_id, letter, rules, _wrong_rules(db, owner_id, file_id), settled)


def note_all(db: Session, owner_id: str) -> int:
    """Go through the whole archive after a rule changed; return how many letters changed. Commits in portions."""
    rules = active_rules(db, owner_id)
    letters: dict[int, None] = {}
    wrong: dict[int, set[int]] = {}
    settled: dict[int, set[bool]] = {}
    for row in _hits(db, owner_id).all():
        file_id = int(row.file_id)
        if row.status == MANUAL:
            settled[file_id] = _settled(row)
        elif row.status == WRONG and row.rule_id is not None:
            wrong.setdefault(file_id, set()).add(int(row.rule_id))
        elif row.action == ABOUT:
            letters[file_id] = None
    if rules.about:
        for file_id, *_rest in candidates(db, owner_id, [one for _rule, one in rules.about]).with_entities(
            FileRecord.id
        ):
            letters[int(file_id)] = None
    changed = 0
    ids = list(letters)
    for start in range(0, len(ids), 200):
        part = ids[start : start + 200]
        for row in db.query(*_COLUMNS).filter(FileRecord.id.in_(part), FileRecord.owner_id == owner_id).all():
            file_id = int(row.id)
            changed += _note(
                db, owner_id, file_id, letter_of(row), rules, wrong.get(file_id, set()), settled.get(file_id, set())
            )
        db.commit()
    return changed


def targets_now(db: Session, owner_id: str, file_ids: Iterable[int] | None = None) -> dict[int, list[str]]:
    """Return whom and what letters are about, by letter: the person's own answer, or else the rules."""
    query = _hits(db, owner_id).filter(
        AssignmentHit.action == ABOUT, AssignmentHit.status.in_((APPLIED, MANUAL)), AssignmentHit.target != ""
    )
    if file_ids is not None:
        query = query.filter(AssignmentHit.file_id.in_(list(file_ids)))
    result: dict[int, list[str]] = {}
    for row in query.order_by(AssignmentHit.id):
        result.setdefault(int(row.file_id), []).append(str(row.target))
    return result


def follow_rules(db: Session, owner_id: str, file_ids: Iterable[int]) -> None:
    """Take letters out of the properties that only a removed hit had put them in. The caller commits."""
    ids = list(file_ids)
    now = {}
    for start in range(0, len(ids), 500):
        now.update(targets_now(db, owner_id, ids[start : start + 500]))
    for file_id in ids:
        _sync_property(db, owner_id, file_id, now.get(file_id, []))


# --------------------------------------------------------------------------- letters that go to somebody


def _give(db: Session, record: FileRecord, found: list[tuple[AssignmentRule, Match]]) -> list[str]:
    """Address a letter to the members the rules name and note which rule it was. The caller commits."""
    people = {str(rule.target).removeprefix(MEMBER_PREFIX): rule for rule, _match in found}
    added = address_to(db, record, list(people))
    for person_id in added:
        rule = people[person_id]
        if _hits(db, str(record.owner_id)).filter_by(file_id=record.id, rule_id=rule.id).first() is None:
            db.add(
                AssignmentHit(
                    owner_id=record.owner_id,
                    file_id=record.id,
                    rule_id=rule.id,
                    action=ADDRESS,
                    target=rule.target,
                    status=APPLIED,
                )
            )
    return added


def _may_go(db: Session, record: FileRecord) -> bool:
    """Private and locked letters stay, and so does a letter that somebody already decided about."""
    if refusal(record) or record.is_duplicate or record.tribe_intake or record.superseded_by_id is not None:
        return False
    return db.query(DocumentRecipient.id).filter_by(file_id=record.id).first() is None


def address_by_rules(db: Session, file_id: int) -> list[str]:
    """Address a new letter to the members of the Tribe the owner's rules name, before it is delivered.

    Never raises, because this must not block the delivery. Returns whom the letter went to.
    """
    from app.utils.stack_people import is_new, may_hold_several

    try:
        record = db.get(FileRecord, file_id)
        if record is None or not record.owner_id or not is_new(record) or not _may_go(db, record):
            return []
        rules = active_rules(db, str(record.owner_id)).address
        if not rules or may_hold_several(db, file_id):
            return []
        wrong = _wrong_rules(db, str(record.owner_id), file_id)
        letter = letter_of(record)
        found = [
            (rule, hit) for rule, one in rules if int(rule.id) not in wrong and (hit := match(one, letter)) is not None
        ]
        added = _give(db, record, found)
        db.commit()
        if added:
            logger.info("Document %s goes to %s member(s) of the Tribe by a rule of its owner", file_id, len(added))
        return added
    except Exception as exc:  # noqa: BLE001 - the letter then stays with its owner
        db.rollback()
        logger.warning("Could not apply the owner's rules to file_id=%s: %s", file_id, type(exc).__name__)
        return []


def address_existing(db: Session, rule: AssignmentRule) -> int:
    """Address the letters that are already there, once and only after the person asked for it. Commits in portions.

    They can be read by the member from then on. No copies are sent, because those could not be taken back.
    """
    from app.utils.stack_people import may_hold_several

    owner_id = str(rule.owner_id)
    active = [(one, conditions) for one, conditions in active_rules(db, owner_id).address if one.id == rule.id]
    if not active:
        return 0
    conditions = active[0][1]
    ids = [
        int(row.id)
        for row in candidates(db, owner_id, [conditions]).yield_per(200)
        if match(conditions, letter_of(row)) is not None
    ]
    count = 0
    for at, file_id in enumerate(ids, start=1):
        record = db.get(FileRecord, file_id)
        if record is None or not _may_go(db, record) or may_hold_several(db, file_id):
            continue
        if int(rule.id) in _wrong_rules(db, owner_id, file_id):
            continue
        found = match(conditions, letter_of(record))
        count += bool(found and _give(db, record, [(rule, found)]))
        if at % 100 == 0:
            db.commit()
    db.commit()
    return count


# --------------------------------------------------------------------------- answers of the person


def mark_wrong(db: Session, owner_id: str, record: FileRecord, rule: AssignmentRule) -> None:
    """Remember that a rule is wrong about this letter and undo what it did there. The caller commits."""
    file_id = int(record.id)
    row = _hits(db, owner_id).filter_by(file_id=file_id, rule_id=rule.id).first()
    if row is None:
        row = AssignmentHit(owner_id=owner_id, file_id=file_id, rule_id=rule.id, action=rule.action, status=APPLIED)
        db.add(row)
    elif row.status == APPLIED and row.action == ADDRESS:
        take_back(db, file_id, str(row.target).removeprefix(MEMBER_PREFIX))
        if not addressees(db, file_id):
            _keep_with_owner(db, record)
    row.status, row.target = WRONG, rule.target
    db.flush()
    if rule.action == ABOUT:
        note_letter(db, record)  # a less precise rule may have been right
        _sync_property(db, owner_id, file_id, targets_now(db, owner_id, [file_id]).get(file_id, []))


def forget_wrong(db: Session, owner_id: str, record: FileRecord, rule: AssignmentRule) -> None:
    """Take "that is wrong" back. A letter that was addressed to somebody is not given to them again."""
    _hits(db, owner_id).filter_by(file_id=record.id, rule_id=rule.id, status=WRONG).delete()
    if rule.action == ABOUT:
        note_letter(db, record)


def brought_back(db: Session, owner_id: str, file_id: int, person_ids: Iterable[str]) -> None:
    """The owner took a letter back by hand: the rules that gave it away were wrong about it. The caller commits."""
    keys = [f"{MEMBER_PREFIX}{one}" for one in person_ids]
    _hits(db, owner_id).filter(
        AssignmentHit.file_id == file_id, AssignmentHit.action == ADDRESS, AssignmentHit.target.in_(keys)
    ).update({AssignmentHit.status: WRONG}, synchronize_session=False)


def answer(db: Session, owner_id: str, record: FileRecord, target: str | None) -> list[AssignmentRule]:
    """Store whom a letter is about by the person's own word; return the rules that had said something else.

    An empty *target* means nobody in particular, ``None`` lets the rules decide again. The caller commits.
    """
    file_id = int(record.id)
    old = answer_of(db, owner_id, file_id)
    if old is not None:
        db.delete(old)
        db.flush()
    refuted = []
    if target is None:
        note_letter(db, record)
    else:
        rows = _hits(db, owner_id).filter_by(file_id=file_id, action=ABOUT, status=APPLIED)
        for row in rows.all():
            if row.target == target:
                continue
            # The person of a letter and its property are two questions: naming one does not refute the other.
            if target and _is_property(row.target) != _is_property(target):
                continue
            row.status = WRONG
            refuted.append(int(row.rule_id))
        db.add(AssignmentHit(owner_id=owner_id, file_id=file_id, action=ABOUT, target=target, status=MANUAL))
        db.flush()
    _sync_property(db, owner_id, file_id, targets_now(db, owner_id, [file_id]).get(file_id, []))
    return db.query(AssignmentRule).filter(AssignmentRule.id.in_(refuted)).all() if refuted else []


# --------------------------------------------------------------------------- what a rule would do


def _line(row: Any) -> dict[str, Any]:
    letter = document_text(row, text="")
    return {"id": int(row.id), "title": str(row.document_title or ""), "sender": letter.sender}


def preview(db: Session, owner_id: str, conditions: Conditions, examples: int = 5) -> dict[str, Any]:
    """Count the letters a rule catches and name the newest ones. Nothing is written."""
    rows = candidates(db, owner_id, [conditions]).limit(MAX_PREVIEW + 1).all()
    found = [row for row in rows[:MAX_PREVIEW] if match(conditions, letter_of(row)) is not None]
    return {"count": len(found), "more": len(rows) > MAX_PREVIEW, "examples": [_line(row) for row in found[:examples]]}


def letters_of(db: Session, owner_id: str, rule_id: int, limit: int = 50) -> list[dict[str, Any]]:
    """Return the newest letters a rule was applied to or was wrong about."""
    states = dict(
        _hits(db, owner_id)
        .filter(AssignmentHit.rule_id == rule_id)
        .order_by(AssignmentHit.file_id.desc())
        .limit(limit)
        .with_entities(AssignmentHit.file_id, AssignmentHit.status)
        .all()
    )
    rows = sorted(_rows(db, owner_id, states), key=lambda row: -int(row.id))
    return [{**_line(row), "wrong": states[row.id] == WRONG} for row in rows]


@dataclass(frozen=True)
class Proposal:
    """A change that would have avoided a wrong assignment.

    ``why`` names the text to show, ``value`` fills it. ``rule_id`` is the rule to change, ``None`` for a new one.
    ``letters`` is how many other letters the change concerns, ``solved`` how many wrong answers so far it settles.
    """

    why: str
    value: str
    rule_id: int | None
    conditions: Conditions
    action: str
    target: str
    letters: int
    solved: int


def _rows(db: Session, owner_id: str, file_ids: Iterable[int]) -> list[Any]:
    return own_documents(db, owner_id).filter(FileRecord.id.in_(list(file_ids))).with_entities(*_COLUMNS).all()


def _changes(conditions: Conditions, letter: Letter) -> list[tuple[str, str, Conditions]]:
    """Return the changes to a rule that let go of *letter*, before they are compared with other letters."""
    found = match(conditions, letter)
    if found is None:
        return []
    result: list[tuple[str, str, Conditions]] = []
    for kind, value in (("sender", letter.doc.sender), ("recipient", letter.doc.recipient)):
        try:
            extra = _condition({"kind": kind, "value": value})
        except RuleError:
            continue
        result.append((f"except_{kind}", value, Conditions(conditions.groups, (*conditions.exceptions, extra))))
    matching = [group for group in conditions.groups if all(condition_matches(one, letter) for one in group)]
    rest = tuple(group for group in conditions.groups if group not in matching)
    if rest:
        value = ", ".join(one.value for group in matching for one in group)
        result.append(("drop", value, Conditions(rest, conditions.exceptions)))
    if any(one.kind == "text" for group in matching for one in group):
        # A name that is only mentioned somewhere says less than one in the address.
        stricter = tuple(
            tuple(Condition("recipient", one.value) if one.kind == "text" else one for one in group)
            for group in conditions.groups
        )
        value = ", ".join(one.value for group in matching for one in group if one.kind == "text")
        result.append(("only_recipient", value, Conditions(tuple(dict.fromkeys(stricter)), conditions.exceptions)))
    return [one for one in result if match(one[2], letter) is None]


def proposals_for(db: Session, owner_id: str, record: FileRecord, rule: AssignmentRule) -> list[Proposal]:
    """Return how *rule* can be changed so that it is no longer wrong about this letter, the best one first.

    Best is what settles the most letters the person called wrong and lets go of the fewest others.
    """
    conditions = conditions_of(rule)
    status = dict(
        _hits(db, owner_id)
        .filter(AssignmentHit.rule_id == rule.id, AssignmentHit.status.in_((APPLIED, WRONG)))
        .order_by(AssignmentHit.file_id.desc())
        .limit(MAX_COMPARED)
        .with_entities(AssignmentHit.file_id, AssignmentHit.status)
        .all()
    )
    others = [(status[row.id], letter_of(row)) for row in _rows(db, owner_id, status) if row.id != record.id]
    result = []
    for why, value, changed in _changes(conditions, letter_of(record)):
        gone = [state for state, letter in others if match(changed, letter) is None]
        result.append(
            Proposal(
                why,
                value,
                int(rule.id),
                changed,
                str(rule.action),
                str(rule.target),
                letters=gone.count(APPLIED),
                solved=1 + gone.count(WRONG),
            )
        )
    order = ("except_sender", "drop", "only_recipient", "except_recipient")
    return sorted(result, key=lambda one: (-one.solved, one.letters, order.index(one.why)))


def new_rules_for(db: Session, owner_id: str, record: FileRecord, target: str) -> list[Proposal]:
    """Return rules that would have given the person's own answer about this letter, the best one first."""
    letter = letter_of(record)
    answers = dict(
        _hits(db, owner_id)
        .filter(AssignmentHit.status == MANUAL, AssignmentHit.target == target, AssignmentHit.file_id != record.id)
        .order_by(AssignmentHit.id.desc())
        .limit(MAX_COMPARED)
        .with_entities(AssignmentHit.file_id, AssignmentHit.target)
        .all()
    )
    same = [letter_of(row) for row in _rows(db, owner_id, answers)] if answers else []
    active = active_rules(db, owner_id).about
    result = []
    values = {"sender": letter.doc.sender, "recipient": letter.doc.recipient, "number": letter.doc.reference}
    for kind, value in values.items():
        try:
            conditions = Conditions(((_condition({"kind": kind, "value": value}),),))
        except RuleError:
            continue
        if any(rule.target == target and match(one, letter) is not None for rule, one in active):
            break  # there is such a rule already
        found = preview(db, owner_id, conditions, examples=0)
        solved = 1 + sum(match(conditions, one) is not None for one in same)
        others = max(0, found["count"] - solved)
        if kind == "number" and not others:
            continue  # most likely the number of this one letter
        result.append(Proposal(f"new_{kind}", value, None, conditions, ABOUT, target, letters=others, solved=solved))
    return sorted(result, key=lambda one: -one.solved)


# --------------------------------------------------------------------------- why


def explain(db: Session, owner_id: str, record: FileRecord) -> dict[str, Any]:
    """Say why a letter is where it is: every rule that matches it or acted on it, and what else decided."""
    file_id = int(record.id)
    letter = letter_of(record)
    names = {one.key: one for one in targets_of(db, owner_id)}
    rows = {int(row.rule_id): row for row in _hits(db, owner_id).filter_by(file_id=file_id) if row.rule_id is not None}
    own = answer_of(db, owner_id, file_id)
    lines = []
    for rule in rules_of(db, owner_id):
        row = rows.get(int(rule.id))
        found = match(conditions_of(rule), letter)
        if row is None and (found is None or not rule.enabled or rule.target not in names):
            continue
        state = str(row.status) if row is not None else "outranked"
        if row is None and rule.action == ABOUT and _is_property(rule.target) in _settled(own):
            state = "answered"
        if row is None and rule.action == ADDRESS:
            state = "not_given"
        target = names.get(str(row.target if row is not None else rule.target))
        lines.append(
            {
                "rule_id": int(rule.id),
                "sentence": str(rule.sentence),
                "action": str(rule.action),
                "target": target.name if target else "",
                "state": state,
                "reasons": [one.to_dict() for one in found.reasons] if found else [],
            }
        )
    order = (APPLIED, WRONG)
    lines.sort(key=lambda one: order.index(str(one["state"])) if one["state"] in order else len(order))
    about = targets_now(db, owner_id, [file_id]).get(file_id, [])
    return {
        "about": [{"key": key, "name": names[key].name, "kind": names[key].kind} for key in about if key in names],
        "answer": str(own.target) if own is not None else None,
        "rules": lines,
        "others": _other_causes(
            db, owner_id, record, {str(one["target"]) for one in lines if one["action"] == ADDRESS}
        ),
    }


def _other_causes(db: Session, owner_id: str, record: FileRecord, by_rule: set[str]) -> list[dict[str, Any]]:
    """Return what besides the rules assigned the letter: marks of a property, a separator sheet, or its address."""
    from app.utils.projects import reasons_of
    from app.utils.stack_people import address_evidence

    causes: list[dict[str, Any]] = []
    rows = (
        db.query(ProjectDocument, Project)
        .join(Project, Project.id == ProjectDocument.project_id)
        .filter(
            ProjectDocument.file_id == record.id,
            ProjectDocument.status == "confirmed",
            ProjectDocument.source != "words",
            Project.owner_id == owner_id,
            Project.status == "active",
        )
    )
    for row, project in rows:
        cause = "project_mark" if row.source == "rule" else "project_hand"
        values = [str(one.get("value") or "") for one in reasons_of(row)] if row.source == "rule" else []
        causes.append({"cause": cause, "target": str(project.name), "values": [v for v in values if v]})
    people = {one.user_id: one.name for one in tribe_people(db, owner_id) if not one.is_self}
    given = db.query(DocumentRecipient).filter_by(file_id=record.id, reason=REASON_ADDRESSEE).all()
    given = [row for row in given if row.user_id in people and people[row.user_id] not in by_rule]
    evidence = address_evidence(db, record) if given else {}
    for row in given:
        values = [] if row.sheet_id else evidence.get(str(row.user_id), [])
        cause = "sheet" if row.sheet_id else "address" if values else "hand"
        causes.append({"cause": cause, "target": people[row.user_id], "values": values})
    return causes


def tax_target(keys: Iterable[str]) -> tuple[str | None, int | None]:
    """Return the person and the property for the tax return that *keys* name. Members of the Tribe do not count."""
    person = place = None
    for key in keys:
        if key == ME or key.startswith(PERSON_PREFIX):
            person = key
        elif _is_property(key):
            place = int(key.removeprefix(PROPERTY_PREFIX))
    return person, place
