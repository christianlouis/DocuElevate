"""Rules in a person's own words (which letters concern whom), and why a letter was assigned.

Everybody works on their own rules and their own letters only.
"""

from __future__ import annotations

import json
import logging
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import func
from sqlalchemy.orm import Session

from app.auth import require_login
from app.database import get_db
from app.models import AssignmentHit, AssignmentRule, FileRecord
from app.tasks.assignment_rules import queue_rules
from app.utils import assignment_rules as service
from app.utils import rule_words
from app.utils.audit_service import record_event_from_request
from app.utils.i18n import detect_language, translate
from app.utils.token_scopes import is_limited_token
from app.utils.user_scope import get_current_owner_id, get_file_role

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/assignment-rules", tags=["assignment"])
letter_router = APIRouter(prefix="/files/{file_id}/assignment", tags=["assignment"])
DbSession = Annotated[Session, Depends(get_db)]


class ConditionBody(BaseModel):
    """One thing a letter has to show."""

    model_config = ConfigDict(extra="forbid")

    kind: Literal["recipient", "sender", "address", "number", "text"]
    value: str = Field(min_length=1, max_length=200)


class ConditionsBody(BaseModel):
    """At least one group in ``any`` has to match as a whole, and nothing in ``except``."""

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    any: list[list[ConditionBody]] = Field(max_length=service.MAX_GROUPS)
    exceptions: list[ConditionBody] = Field(default_factory=list, alias="except", max_length=service.MAX_GROUPS)


class PreviewBody(BaseModel):
    """Conditions to try out."""

    model_config = ConfigDict(extra="forbid")

    conditions: ConditionsBody


class RuleBody(PreviewBody):
    """A whole rule. ``existing`` also gives the letters that are already there to the member the rule names."""

    sentence: str = Field(default="", max_length=service.MAX_SENTENCE)
    action: Literal["about", "address"] = "about"
    target: str = Field(min_length=1, max_length=300)
    enabled: bool = True
    existing: bool = False


class WordsBody(BaseModel):
    """What the person wrote; with ``rule_id`` it corrects that rule, which was wrong about the letter ``file_id``."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    text: str = Field(min_length=3, max_length=service.MAX_SENTENCE)
    rule_id: int | None = None
    file_id: int | None = None


class AnswerBody(BaseModel):
    """Whom the letter is about: a target, ``""`` for nobody in particular, ``null`` to let the rules decide."""

    model_config = ConfigDict(extra="forbid")

    target: str | None = Field(max_length=300)


class WrongBody(BaseModel):
    """Which rule was wrong about the letter. ``wrong: false`` takes that back."""

    model_config = ConfigDict(extra="forbid")

    rule_id: int
    wrong: bool = True


def _me(request: Request) -> str:
    """Return the signed-in person. Rules can give letters away, so a limited token is not enough."""
    if is_limited_token(request):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "This needs a full sign-in")
    owner_id = get_current_owner_id(request)
    if not owner_id:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Not signed in")
    return owner_id


def _refused(request: Request, reason: str) -> HTTPException:
    text = translate(f"rules.error_{reason}", detect_language(request))
    return HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, text)


def _rule(db: Session, owner_id: str, rule_id: int) -> AssignmentRule:
    rule = db.query(AssignmentRule).filter_by(id=rule_id, owner_id=owner_id).one_or_none()
    if rule is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Rule not found")
    return rule


def _letter(db: Session, owner_id: str, file_id: int) -> FileRecord:
    record = db.get(FileRecord, file_id)
    if record is None or record.owner_id != owner_id or get_file_role(record, owner_id, db) != "owner":
        raise HTTPException(status.HTTP_404_NOT_FOUND, "File not found")
    return record


def _conditions(request: Request, body: ConditionsBody) -> service.Conditions:
    try:
        return service.read_conditions(body.model_dump(by_alias=True))
    except service.RuleError as exc:
        raise _refused(request, str(exc)) from exc


def _as_dict(rule: AssignmentRule, counts: dict[tuple[int, str], int] | None = None) -> dict[str, Any]:
    counts = counts or {}
    return {
        "id": int(rule.id),
        "sentence": str(rule.sentence),
        "conditions": service.conditions_of(rule).to_dict(),
        "action": str(rule.action),
        "target": str(rule.target),
        "enabled": bool(rule.enabled),
        "letters": counts.get((int(rule.id), service.APPLIED), 0),
        "wrong": counts.get((int(rule.id), service.WRONG), 0),
    }


def overview(db: Session, owner_id: str) -> dict[str, Any]:
    """Return the person's rules, what they can be about, and whether the AI may read a sentence."""
    rows = (
        db.query(AssignmentHit.rule_id, AssignmentHit.status, func.count())
        .filter(AssignmentHit.owner_id == owner_id, AssignmentHit.rule_id.isnot(None))
        .group_by(AssignmentHit.rule_id, AssignmentHit.status)
    )
    counts = {(int(rule_id), str(state)): int(count) for rule_id, state, count in rows}
    return {
        "rules": [_as_dict(rule, counts) for rule in service.rules_of(db, owner_id)],
        "targets": [{"key": one.key, "name": one.name, "kind": one.kind} for one in service.targets_of(db, owner_id)],
        "ai": rule_words.possible(db, owner_id),
    }


def _proposal(one: service.Proposal) -> dict[str, Any]:
    return {
        "why": one.why,
        "value": one.value,
        "rule_id": one.rule_id,
        "conditions": one.conditions.to_dict(),
        "action": one.action,
        "target": one.target,
        "letters": one.letters,
        "solved": one.solved,
    }


def explanation(db: Session, owner_id: str, record: FileRecord) -> dict[str, Any]:
    """Return why the letter is where it is, and for every rule that was wrong how it can be changed."""
    result = service.explain(db, owner_id, record)
    wrong = {one["rule_id"] for one in result["rules"] if one["state"] == service.WRONG}
    rules = [rule for rule in service.rules_of(db, owner_id) if rule.id in wrong and rule.enabled]
    result["changes"] = [_proposal(one) for rule in rules for one in service.proposals_for(db, owner_id, record, rule)]
    said = result["answer"]
    result["new_rules"] = [_proposal(one) for one in service.new_rules_for(db, owner_id, record, said)] if said else []
    return result


def _store(request: Request, db: Session, owner_id: str, rule: AssignmentRule, body: RuleBody) -> None:
    try:
        service.check_target(service.targets_of(db, owner_id), body.action, body.target)
    except service.RuleError as exc:
        raise _refused(request, str(exc)) from exc
    rule.sentence = " ".join(body.sentence.split())
    rule.conditions = json.dumps(_conditions(request, body.conditions).to_dict(), ensure_ascii=False)
    rule.action, rule.target, rule.enabled = body.action, body.target, body.enabled


def _apply(db: Session, request: Request, action: str, rule: AssignmentRule, existing: bool = False) -> None:
    """Write the audit entry, without names and addresses, and go through the archive in the background."""
    details = {"action": str(rule.action), "enabled": bool(rule.enabled), "existing": existing}
    rule_id, owner_id = int(rule.id), str(rule.owner_id)
    record_event_from_request(
        db, request, action=action, resource_type="assignment_rule", resource_id=str(rule_id), details=details
    )
    queue_rules(owner_id, rule_id if existing and rule.action == service.ADDRESS else None)


@router.get("", summary="Your rules for whom letters are about")
@require_login
def list_rules(request: Request, db: DbSession) -> dict[str, Any]:
    """Return the caller's rules, the people and properties a rule can name, and whether AI is available."""
    return overview(db, _me(request))


@router.post("/understand", summary="Turn a sentence into rules, without storing them")
@require_login
def understand(request: Request, body: WordsBody, db: DbSession) -> dict[str, Any]:
    """Ask the AI once how a sentence is meant. Nothing is stored; the answer fills the form."""
    owner_id = _me(request)
    if not rule_words.possible(db, owner_id):
        raise _refused(request, "ai_off")
    revise = _rule(db, owner_id, body.rule_id) if body.rule_id is not None else None
    record = _letter(db, owner_id, body.file_id) if body.file_id is not None else None
    targets, rules = service.targets_of(db, owner_id), service.rules_of(db, owner_id)
    try:
        drafts, left = rule_words.understand(db, owner_id, body.text, targets, rules, revise, record)
    except Exception as exc:  # noqa: BLE001 - whatever the provider raises, the form can be filled in by hand
        logger.warning("A sentence for a rule was not understood (%s)", type(exc).__name__)
        raise _refused(request, "ai_failed") from exc
    if not drafts:
        raise _refused(request, "not_understood")
    return {"rules": [{**one.to_dict(), "rule_id": body.rule_id} for one in drafts], "left": left}


@router.post("/preview", summary="Count the letters a rule would catch")
@require_login
def preview(request: Request, body: PreviewBody, db: DbSession) -> dict[str, Any]:
    """Return how many of the caller's letters fulfil the conditions, with the newest ones. Nothing is stored."""
    owner_id = _me(request)
    return service.preview(db, owner_id, _conditions(request, body.conditions))


@router.post("", status_code=status.HTTP_201_CREATED, summary="Store a rule")
@require_login
def create_rule(request: Request, body: RuleBody, db: DbSession) -> dict[str, Any]:
    """Store a rule. It counts for new letters at once and for the archive a little later."""
    owner_id = _me(request)
    if db.query(AssignmentRule).filter_by(owner_id=owner_id).count() >= service.MAX_RULES:
        raise _refused(request, "many")
    rule = AssignmentRule(owner_id=owner_id)
    _store(request, db, owner_id, rule, body)
    db.add(rule)
    db.commit()
    result = _as_dict(rule)
    _apply(db, request, "assignment_rule_created", rule, body.existing)
    return result


@router.put("/{rule_id}", summary="Change a rule")
@require_login
def change_rule(request: Request, rule_id: int, body: RuleBody, db: DbSession) -> dict[str, Any]:
    """Replace a rule. Letters it no longer catches are let go; a letter that a member already got stays with them."""
    owner_id = _me(request)
    rule = _rule(db, owner_id, rule_id)
    _store(request, db, owner_id, rule, body)
    db.commit()
    result = _as_dict(rule)
    _apply(db, request, "assignment_rule_changed", rule, body.existing)
    return result


@router.delete("/{rule_id}", status_code=status.HTTP_204_NO_CONTENT, summary="Delete a rule")
@require_login
def delete_rule(request: Request, rule_id: int, db: DbSession) -> None:
    """Delete a rule and what it noted. A letter that a member already got stays with them."""
    owner_id = _me(request)
    rule = _rule(db, owner_id, rule_id)
    files = [row.file_id for row in db.query(AssignmentHit.file_id).filter_by(rule_id=rule_id, status=service.APPLIED)]
    db.query(AssignmentHit).filter_by(rule_id=rule_id).delete(synchronize_session=False)
    db.delete(rule)
    db.flush()
    service.follow_rules(db, owner_id, files)
    db.commit()
    record_event_from_request(
        db, request, action="assignment_rule_deleted", resource_type="assignment_rule", resource_id=str(rule_id)
    )
    queue_rules(owner_id)


@router.get("/{rule_id}/letters", summary="The letters of a rule")
@require_login
def letters_of_rule(request: Request, rule_id: int, db: DbSession) -> list[dict[str, Any]]:
    """Return the newest letters the rule was applied to or was wrong about."""
    owner_id = _me(request)
    _rule(db, owner_id, rule_id)
    return service.letters_of(db, owner_id, rule_id)


@letter_router.get("", summary="Why a letter was assigned")
@require_login
def why(request: Request, file_id: int, db: DbSession) -> dict[str, Any]:
    """Return which rule was applied to a letter of the caller and why, and what else decided."""
    owner_id = _me(request)
    return explanation(db, owner_id, _letter(db, owner_id, file_id))


@letter_router.put("", summary="Say whom a letter is about")
@require_login
def answer(request: Request, file_id: int, body: AnswerBody, db: DbSession) -> dict[str, Any]:
    """Store the caller's own word about one letter. It counts more than every rule, and nobody gets access by it."""
    owner_id = _me(request)
    record = _letter(db, owner_id, file_id)
    if body.target:
        try:
            service.check_target(service.targets_of(db, owner_id), service.ABOUT, body.target)
        except service.RuleError as exc:
            raise _refused(request, str(exc)) from exc
    service.answer(db, owner_id, record, body.target)
    db.commit()
    queue_rules(owner_id)
    return explanation(db, owner_id, record)


@letter_router.post("/wrong", summary="Say that a rule was wrong about a letter")
@require_login
def wrong(request: Request, file_id: int, body: WrongBody, db: DbSession) -> dict[str, Any]:
    """Undo what the rule did to this letter, and return how the rule can be changed. Changes no rule by itself."""
    owner_id = _me(request)
    record, rule = _letter(db, owner_id, file_id), _rule(db, owner_id, body.rule_id)
    if body.wrong:
        service.mark_wrong(db, owner_id, record, rule)
    else:
        service.forget_wrong(db, owner_id, record, rule)
    db.commit()
    queue_rules(owner_id)
    return explanation(db, owner_id, record)
