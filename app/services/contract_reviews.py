"""Find a person's contracts in all their letters (:mod:`app.utils.contract_review`) and keep them up to date.

A run is stored as :class:`~app.models.ContractReview`. It starts on a click for all letters and every night for the
senders of letters that are new since then, when ``CONTRACT_REVIEW_AI_ENABLED`` is on. The model sees title, sender,
kind, date, number, amounts and description of the letters, never their text. Letters of protection level E and
letters where AI is off are left out.

What a person decided stays: a contract they edited, dismissed or ended is not changed, unless a letter that came in
later says that it ended. Suggestions of the earlier rule that the run did not confirm get the status ``replaced``.
"""

from __future__ import annotations

import datetime as dt
import json
import logging
import re
import time
from collections import Counter
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field, replace
from types import SimpleNamespace
from typing import Any

from sqlalchemy import func
from sqlalchemy.orm import Session

from app.config import settings
from app.models import (
    Contract,
    ContractDocument,
    ContractPrice,
    ContractReview,
    FileRecord,
    LetterDraft,
    Project,
    ProjectIdentifier,
    UserProfile,
)
from app.utils.ai_consent import ai_enabled_for_file, ai_enabled_for_owner
from app.utils.ai_quality import default_level
from app.utils.contract_review import (
    ENDED,
    RUNNING,
    Found,
    Letter,
    build_messages,
    condense,
    group_letters,
    is_telling,
    pack,
    parse_answer,
    usual_currency,
    without_twins,
)
from app.utils.contracts import MERGED, known_numbers, provider_key, reference_key, root_of
from app.utils.paperless_fields import document_date
from app.utils.projects import document_text, mark_matches, marks_of, names_address, projects_of
from app.utils.protection import LEVEL_E
from app.utils.summary_ai import LANGUAGE_NAMES, ask_model, document_language

logger = logging.getLogger(__name__)

RUNNING_NOW, DONE, FAILED = "running", "done", "failed"
#: Letters of the last months are all looked at, older ones only when their title says that they tell about a contract.
MONTHS = 42
#: A run without progress for this long was lost.
LOST_AFTER = dt.timedelta(minutes=45)
#: Failed calls in a row after which the run gives up: the AI cannot be reached.
MAX_FAILED = 3
#: So many of the newest letters say which language the person reads.
_LANGUAGE_SAMPLE = 200
_ADVERTISING = ("werbung", "newsletter")
_PARTIAL_DATE = re.compile(r"((?:19|20)\d\d)(-(?:0[1-9]|1[0-2]))?(?!\d)")
_STATUS_OF = {RUNNING: "active", ENDED: "ended"}


def _same(column: Any, value: Any) -> Any:
    return column.is_(None) if value is None else column == value


# --------------------------------------------------------------------------- reading


def _text(value: Any) -> str:
    text = " ".join(str(value or "").split())
    return "" if text.lower() in ("unknown", "none", "null") else text


def _amounts(metadata: dict[str, Any]) -> tuple[str, ...]:
    """The amounts of a letter as text. They are stored as cents, as numbers or as written, such as "₹649.00"."""
    amounts = metadata.get("monetary_amounts")
    found = []
    for one in amounts if isinstance(amounts, list) else []:
        if isinstance(one, dict):
            cents, amount = one.get("amount_cents"), one.get("amount")
            if isinstance(cents, (int, float)):
                amount = cents / 100
            if isinstance(amount, (int, float)):
                amount = f"{amount:.2f}"
            if text := _text(amount):
                found.append(f"{_text(one.get('label'))} {text} {_text(one.get('currency'))}".strip())
        elif isinstance(one, (int, float)) and not isinstance(one, bool):
            found.append(f"{one:.2f}")
        elif isinstance(one, str) and any(char.isdigit() for char in one):
            found.append(_text(one)[:60])
    return tuple(found[:8])


def letter_of(file_id: int, title: str | None, raw: str | None) -> Letter | None:
    """Read one letter from its stored metadata; None for advertising and letters without a sender."""
    try:
        metadata = json.loads(raw or "{}")
    except ValueError:
        return None
    if not isinstance(metadata, dict) or _text(metadata.get("kommunikationsart")).lower() in _ADVERTISING:
        return None
    sender = _text(metadata.get("correspondent")) or _text(metadata.get("absender"))
    if not provider_key(sender):
        return None
    date = document_date(metadata) or ""
    if not date and (partial := _PARTIAL_DATE.match(str(metadata.get("filename") or ""))):
        date = partial.group(0)
    return Letter(
        id=file_id,
        date=date,
        sender=sender[:200],
        kind=_text(metadata.get("document_type"))[:80],
        title=_text(title or metadata.get("title"))[:200],
        reference=_text(metadata.get("reference_number"))[:200],
        recipient=_text(metadata.get("empfaenger"))[:120],
        summary=_text(metadata.get("summary")),
        amounts=_amounts(metadata),
    )


def _records(db: Session, owner_id: str | None) -> Any:
    """The person's own letters that the AI may see, as far as the letters themselves say so."""
    return db.query(FileRecord).filter(
        _same(FileRecord.owner_id, owner_id),
        FileRecord.is_duplicate.is_(False),
        FileRecord.superseded_by_id.is_(None),
        FileRecord.deleted_at.is_(None),
        FileRecord.ai_metadata.isnot(None),
        FileRecord.ai_source_locked.is_(False),
        func.coalesce(FileRecord.protection_level, "") != LEVEL_E,
    )


def load_letters(db: Session, owner_id: str | None, today: dt.date) -> list[Letter]:
    """Load what is known about the letters that can say something about a contract today."""
    since = (today - dt.timedelta(days=MONTHS * 30)).isoformat()
    rows = _records(db, owner_id).with_entities(FileRecord.id, FileRecord.document_title, FileRecord.ai_metadata)
    letters = []
    for file_id, title, raw in rows.order_by(FileRecord.id).yield_per(500):
        letter = letter_of(int(file_id), title, raw)
        if letter is not None and (letter.date >= since or is_telling(letter)):
            letters.append(letter)
    return letters


@dataclass
class Properties:
    """The person's projects that have an address."""

    names: dict[int, str] = field(default_factory=dict)
    homes: set[int] = field(default_factory=set)
    marks: dict[int, list[ProjectIdentifier]] = field(default_factory=dict)


def properties_of(db: Session, owner_id: str | None) -> list[Project]:
    """The person's active projects that have an address."""
    if not owner_id:
        return []
    projects = projects_of(db, owner_id)
    marks = marks_of(db, [int(one.id) for one in projects])
    return [one for one in projects if any(mark.kind == "address" for mark in marks[int(one.id)])]


def _properties(db: Session, owner_id: str | None) -> Properties:
    projects = properties_of(db, owner_id)
    marks = marks_of(db, [int(one.id) for one in projects])
    return Properties(
        names={int(one.id): str(one.name) for one in projects},
        homes={int(one.id) for one in projects if one.kind == "own_use"},
        marks={key: [mark for mark in value if mark.kind == "address"] for key, value in marks.items()},
    )


def _with_places(db: Session, letters: list[Letter], properties: Properties) -> list[Letter]:
    """Say of each letter which property's address it names. Reads the text here; it is not sent to the AI."""
    if not properties.names or not letters:
        return letters
    result: list[Letter] = []
    texts: dict[int, str] = {}
    for index, letter in enumerate(letters):
        if index % 50 == 0:  # some senders wrote hundreds of letters: never hold all the texts at once
            ids = [one.id for one in letters[index : index + 50]]
            rows = db.query(FileRecord.id, FileRecord.ocr_text).filter(FileRecord.id.in_(ids))
            texts = {int(file_id): text for file_id, text in rows}
        known = {"correspondent": letter.sender, "empfaenger": letter.recipient, "reference_number": letter.reference}
        doc = document_text(SimpleNamespace(document_title=letter.title), known, text=texts.get(letter.id) or "")
        named = [key for key, marks in properties.marks.items() if any(mark_matches(mark, doc) for mark in marks)]
        # The home is often only where the invoice for a rented flat was sent to.
        places = tuple(key for key in named if key not in properties.homes)
        result.append(replace(letter, places=places, homes=() if places else tuple(named)))
    return result


def _with_holders(found: list[Found], properties: Properties) -> list[Found]:
    """Put a contract without a property where its holder's name says, as with "WEG Gartenweg 5"."""
    result = []
    for one in found:
        if one.property_id is None and one.holder:
            named = [key for key, marks in properties.marks.items() if any(names_address(m, one.holder) for m in marks)]
            if len(named) == 1:
                result.append(replace(one, property_id=named[0]))
                continue
        result.append(one)
    return result


def _language(db: Session, owner_id: str | None) -> str:
    chosen = db.query(UserProfile.preferred_language).filter(UserProfile.user_id == owner_id).scalar()
    if not chosen:
        # One English letter must not turn the names of all contracts into English.
        newest = _records(db, owner_id).order_by(FileRecord.id.desc()).limit(_LANGUAGE_SAMPLE)
        codes = Counter(code for one in newest if (code := document_language(one)) in LANGUAGE_NAMES)
        chosen = codes.most_common(1)[0][0] if codes else None
    language = LANGUAGE_NAMES.get((chosen or "en").split("-")[0].lower(), "English")
    return language + ' (address the reader with "du", never "Sie")' if language == "German" else language


# --------------------------------------------------------------------------- storing


def _documents(db: Session, contract_ids: list[int]) -> dict[int, set[int]]:
    result: dict[int, set[int]] = {one: set() for one in contract_ids}
    if contract_ids:
        links = db.query(ContractDocument.contract_id, ContractDocument.file_id)
        for contract_id, file_id in links.filter(ContractDocument.contract_id.in_(contract_ids)):
            result[int(contract_id)].add(int(file_id))
    return result


def _likeness(found: Found, contract: Contract, documents: set[int]) -> float:
    """How surely a stored contract is the one that was found; 0 for two different ones."""
    numbers = {reference_key(one) for one in found.numbers}
    same_number = bool(numbers & known_numbers(contract))
    shared = len(documents & set(found.letters)) / max(1, min(len(documents), len(found.letters)))
    if contract.category is None:  # from the earlier rule, which knows a number and nothing else
        if contract.status == "dismissed" and not same_number:
            return 0.0
        return 2.0 * same_number + shared if same_number or shared else 0.0
    # The same letters with the same price are the same contract, also when the AI names another property this time.
    same_price = (
        found.price_cents is not None and contract.price_cents == found.price_cents and contract.period == found.period
    )
    same_letters = same_price and set(found.letters) <= documents
    if contract.project_id and found.property_id and contract.project_id != found.property_id and not same_letters:
        return 0.0
    if contract.category != found.category and not (same_number and shared):
        return 0.0
    same_name = provider_key(contract.name) == provider_key(found.name)
    if not shared and not (same_number and same_name):
        return 0.0
    if shared < 0.5 and not same_number and not same_name:
        return 0.0
    return 2.0 * same_number + 2.0 * shared + same_name


def _match(found: list[Found], contracts: list[Contract], documents: dict[int, set[int]]) -> dict[int, Contract]:
    """Give each found contract at most one stored one, the likeliest pairs first."""
    pairs = []
    for index, one in enumerate(found):
        for contract in contracts:
            if likeness := _likeness(one, contract, documents[int(contract.id)]):
                pairs.append((likeness, -int(contract.id), index, contract))
    result: dict[int, Contract] = {}
    used: set[int] = set()
    for _, _, index, contract in sorted(pairs, key=lambda pair: pair[:3], reverse=True):
        if index not in result and int(contract.id) not in used:
            result[index] = contract
            used.add(int(contract.id))
    return result


def _aware(value: dt.datetime) -> dt.datetime:
    return value if value.tzinfo else value.replace(tzinfo=dt.timezone.utc)


def _came_later(db: Session, found: Found, contract: Contract) -> bool:
    """Did one of the letters come in after the person decided about the contract?"""
    decided = contract.decided_at or contract.updated_at
    newest = db.query(func.max(FileRecord.created_at)).filter(FileRecord.id.in_(found.letters)).scalar()
    return newest is not None and decided is not None and _aware(newest) > _aware(decided)


def _set_price(db: Session, contract: Contract, found: Found, today: dt.date) -> None:
    if found.price_cents is None:
        return
    changed = contract.price_cents != found.price_cents or contract.period != found.period
    if changed and contract.price_cents is not None and contract.reviewed_at is not None:
        db.add(
            ContractPrice(
                contract_id=contract.id,
                price_cents=contract.price_cents,
                currency=contract.currency,
                period=contract.period,
                valid_until=today - dt.timedelta(days=1),
                file_id=max(found.letters),
            )
        )
    contract.price_cents, contract.currency, contract.period = found.price_cents, found.currency, found.period


def _fill(db: Session, contract: Contract, found: Found, today: dt.date) -> None:
    """Write what was found. The caller has checked that no person edited the contract."""
    _set_price(db, contract, found, today)
    contract.provider, contract.provider_key = found.sender, provider_key(found.sender)
    contract.name, contract.category, contract.kind = found.name, found.category, found.name[:40]
    contract.holder, contract.reason = found.holder, found.reason or None
    if found.numbers:
        contract.reference, contract.reference_key = found.numbers[0], reference_key(found.numbers[0])[:200]
        contract.numbers = json.dumps(found.numbers[1:], ensure_ascii=False)
    elif contract.reviewed_at is None:
        # The number of a single invoice, which the earlier rule took for the number of a contract.
        contract.reference = contract.reference_key = None
    contract.project_id = contract.project_id or found.property_id
    contract.start_date = found.start_date or contract.start_date
    contract.renews_on = found.renews_on or contract.renews_on
    contract.cancel_by = found.cancel_by or contract.cancel_by
    contract.cancelled_on = contract.cancelled_on or found.cancelled_on
    contract.ended_on = found.ended_on or contract.ended_on


def _set_state(db: Session, contract: Contract, found: Found) -> None:
    status = _STATUS_OF.get(found.state, "suggested")
    if contract.decided_at is not None:
        # The person's word counts until a newer letter says that it is over.
        if status != "ended" or contract.status != "active" or not _came_later(db, found, contract):
            return
        contract.ended_on = found.ended_on or contract.ended_on
    contract.status = status


def _replace_guesses(db: Session, contracts: list[Contract], seen: set[int], documents: dict[int, set[int]]) -> int:
    """Take the undecided suggestions of the earlier rule off the list whose letters were all looked at."""
    written = {
        int(one)
        for (one,) in db.query(LetterDraft.contract_id).filter(
            LetterDraft.contract_id.in_([int(contract.id) for contract in contracts])
        )
    }
    replaced = 0
    for contract in contracts:
        mine = documents[int(contract.id)]
        guess = contract.status == "suggested" and contract.source == "ai" and contract.category is None
        if guess and contract.decided_at is None and int(contract.id) not in written and mine & seen:
            contract.status = "replaced"
            replaced += 1
    return replaced


def _replace_other_guesses(db: Session, owner_id: str | None) -> None:
    """After a look at all letters: take off what the earlier rule guessed from older letters. Commits."""
    guesses = (
        db.query(Contract)
        .filter(_same(Contract.owner_id, owner_id), Contract.status == "suggested", Contract.category.is_(None))
        .all()
    )
    documents = _documents(db, [int(one.id) for one in guesses])
    ids = set().union(*documents.values()) if documents else set()
    # What the AI may not see was not looked at, so the guess stays.
    seen = {int(i) for (i,) in _records(db, owner_id).filter(FileRecord.id.in_(ids)).with_entities(FileRecord.id)}
    _replace_guesses(db, [one for one in guesses if documents[int(one.id)] <= seen], seen, documents)
    db.commit()


def _add_documents(db: Session, contract: Contract, letters: list[int]) -> None:
    db.flush()
    have = _documents(db, [int(contract.id)])[int(contract.id)]
    db.add_all(ContractDocument(contract_id=contract.id, file_id=file_id) for file_id in sorted(set(letters) - have))


def store(db: Session, owner_id: str | None, found: list[Found], letters: list[Letter], today: dt.date) -> int:
    """Write the contracts found in *letters*, all letters of some senders. Safe to repeat. Commits."""
    contracts = (
        db.query(Contract).filter(_same(Contract.owner_id, owner_id)).order_by(Contract.id).with_for_update().all()
    )
    documents = _documents(db, [int(one.id) for one in contracts])
    # A file may have been deleted while the AI was reading.
    ids = {file_id for one in found for file_id in one.letters}
    there = {int(file_id) for (file_id,) in db.query(FileRecord.id).filter(FileRecord.id.in_(ids))}
    found = [replace(one, letters=[i for i in one.letters if i in there]) for one in found]
    found = [one for one in found if one.letters]
    matched = _match(found, [one for one in contracts if one.status != MERGED], documents)
    # What a person merged is found apart again: its letters go to the contract they chose, and no new one starts.
    left = [index for index in range(len(found)) if index not in matched]
    merged = _match([found[i] for i in left], [one for one in contracts if one.status == MERGED], documents)
    into = {left[position]: root_of(db, contract) for position, contract in merged.items()}
    now = dt.datetime.now(dt.timezone.utc)
    for index, one in enumerate(found):
        contract = matched.get(index)
        if contract is None and index in into:
            _add_documents(db, into[index], one.letters)
            continue
        if contract is None:
            contract = Contract(
                owner_id=owner_id,
                provider=one.sender,
                provider_key=provider_key(one.sender),
                status="suggested",
                source="ai",
                currency=one.currency,
            )
            db.add(contract)
            db.flush()
        if contract.status == "dismissed" and contract.decided_at is not None:
            continue
        if contract.source != "user":
            _fill(db, contract, one, today)
        _set_state(db, contract, one)
        contract.reviewed_at = now
        _add_documents(db, contract, one.letters)
    kept = {int(contract.id) for contract in matched.values()}
    rest = [one for one in contracts if int(one.id) not in kept]
    _replace_guesses(db, rest, {one.id for one in letters}, documents)
    db.commit()
    return len(found)


def end_due(db: Session, today: dt.date) -> int:
    """Mark the contracts as ended whose last day has passed. Commits."""
    due = db.query(Contract).filter(Contract.status == "active", Contract.ended_on < today)
    count = due.update({Contract.status: "ended"}, synchronize_session=False)
    db.commit()
    return int(count)


# --------------------------------------------------------------------------- runs


def available(db: Session, owner_id: str | None) -> bool:
    """May the AI look for the contracts of this person?"""
    return bool(settings.contract_review_ai_enabled) and ai_enabled_for_owner(owner_id, db=db)


def latest(db: Session, owner_id: str | None) -> ContractReview | None:
    """Return the newest run of a person."""
    runs = db.query(ContractReview).filter(_same(ContractReview.owner_id, owner_id))
    return runs.order_by(ContractReview.id.desc()).first()


def is_running(review: ContractReview | None) -> bool:
    """Is this run still going on? One without progress for a long time was lost."""
    if review is None or review.state != RUNNING_NOW:
        return False
    return dt.datetime.now(dt.timezone.utc) - _aware(review.updated_at) < LOST_AFTER


def looked_at_all(db: Session, owner_id: str | None) -> int | None:
    """The newest letter a finished run has seen, or None when there was no run over all letters yet."""
    return (
        db.query(func.max(ContractReview.max_file_id))
        .filter(_same(ContractReview.owner_id, owner_id), ContractReview.state == DONE, ContractReview.max_file_id > 0)
        .scalar()
    )


def plan(
    db: Session,
    owner_id: str | None,
    today: dt.date,
    *,
    senders: Iterable[str] = (),
    newer_than: int | None = None,
) -> dict[str, Any]:
    """Sort the letters into calls. No AI. ``todo`` holds one letter for each group of senders."""
    letters = load_letters(db, owner_id, today)
    wanted = {provider_key(one) for one in senders}
    groups = [
        group
        for group in group_letters(letters)
        if (not wanted or any(provider_key(one.sender) in wanted for one in group))
        and (newer_than is None or any(one.id > newer_than for one in group))
    ]
    calls = pack([condense(group) for group in groups])
    return {
        "letters": sum(len(group) for group in groups),
        "groups": len(groups),
        "todo": [[group[0].id for group in call] for call in calls],
        # A run over some senders only does not count as a look at all letters.
        "max_file_id": 0 if wanted else max((one.id for one in letters), default=0),
    }


def start(
    db: Session,
    owner_id: str | None,
    *,
    senders: Iterable[str] = (),
    newer_than: int | None = None,
    today: dt.date | None = None,
) -> ContractReview | None:
    """Store a run; None when one is going on. The letters are read when it begins, not here. Commits."""
    if is_running(latest(db, owner_id)):
        return None
    review = ContractReview(owner_id=owner_id, state=RUNNING_NOW, calls=0)
    wanted = list(senders)
    if wanted or newer_than is not None:
        planned = plan(db, owner_id, today or dt.date.today(), senders=wanted, newer_than=newer_than)
        if not planned["todo"]:
            return None
        _planned(review, planned)
    db.add(review)
    db.commit()
    return review


def _planned(review: ContractReview, planned: dict[str, Any]) -> None:
    review.todo = json.dumps(planned["todo"])
    review.calls = len(planned["todo"])
    review.max_file_id = planned["max_file_id"]


def _ask(
    db: Session,
    owner_id: str | None,
    groups: list[list[Letter]],
    properties: Properties,
    language: str,
    today: dt.date,
    home: str,
) -> list[Found] | None:
    """Do one call; None when the answer is unusable."""
    shown = []
    for group in groups:
        # The places come first: the same yearly bill for two properties must not look like one series.
        allowed = [one for one in condense(_with_places(db, group, properties)) if ai_enabled_for_file(one.id, db)]
        if allowed:
            shown.append(allowed)
    if not shown:
        return []
    first = db.get(FileRecord, shown[0][0].id)
    if first is None:
        return []
    about = SimpleNamespace(id=first.id, owner_id=first.owner_id, tribe_id=first.tribe_id)
    db.rollback()  # no open transaction while the AI answers
    messages = build_messages(shown, properties.names, language, today, home)
    for _ in range(2):
        answer, _model = ask_model(about, messages, default_level(), several=True)
        found = parse_answer(answer, shown, set(properties.names), today, home)
        if found is not None:
            return without_twins(found)
    return None


def run(db: Session, review_id: int, *, seconds: float = 420, today: dt.date | None = None) -> str:
    """Do the calls of a run until the time is up and return its state. Each call is stored at once."""
    review = db.get(ContractReview, review_id)
    if review is None or review.state != RUNNING_NOW:
        return "skipped"
    owner_id, day, until = review.owner_id, today or dt.date.today(), time.monotonic() + seconds
    if not available(db, owner_id):
        review.state = FAILED
        db.commit()
        return FAILED
    if review.todo is None:
        _planned(review, plan(db, owner_id, day))
        db.commit()
    todo: list[list[int]] = json.loads(review.todo or "[]")
    group_of: dict[int, list[Letter]] = {}
    letters = load_letters(db, owner_id, day)
    home = usual_currency(letters)
    for group in group_letters(letters):
        group_of.update(dict.fromkeys((one.id for one in group), group))
    properties, language = _properties(db, owner_id), _language(db, owner_id)
    failed_in_a_row = 0
    while todo and time.monotonic() < until and failed_in_a_row < MAX_FAILED:
        groups = list({id(group_of[one]): group_of[one] for one in todo[0] if one in group_of}.values())
        found: list[Found] | None = None
        try:
            found = _ask(db, owner_id, groups, properties, language, day, home)
            if found is not None:
                found = _with_holders(found, properties)
                review.found += store(db, owner_id, found, [one for group in groups for one in group], day)
        except Exception as exc:  # noqa: BLE001 - the contracts stay as they were, the next call may work
            db.rollback()
            found = None
            logger.warning("Contract review %s: a call failed (%s)", review_id, type(exc).__name__)
        failed_in_a_row = failed_in_a_row + 1 if found is None else 0
        todo.pop(0)
        review.todo = json.dumps(todo)
        review.calls_done += 1
        review.calls_failed += found is None
        db.commit()
    if failed_in_a_row >= MAX_FAILED:
        review.state = FAILED
    elif not todo:
        if review.max_file_id and not review.calls_failed:
            _replace_other_guesses(db, owner_id)
        review.state = DONE
    db.commit()
    logger.info(
        "Contract review %s: %s, %s of %s calls, %s failed, %s contracts",
        *(review_id, review.state, review.calls_done, review.calls, review.calls_failed, review.found),
    )
    return str(review.state)


def look_for_changes(db: Session, queue: Callable[[int], Any], today: dt.date) -> int:
    """Start a run for everybody who has new letters since the last one. Returns how many were started."""
    owners = [row[0] for row in db.query(ContractReview.owner_id).filter(ContractReview.max_file_id > 0).distinct()]
    started = 0
    for owner_id in owners:
        seen = looked_at_all(db, owner_id)
        if seen is None or not available(db, owner_id):
            continue
        if not _records(db, owner_id).filter(FileRecord.id > seen).with_entities(FileRecord.id).first():
            continue
        review = start(db, owner_id, newer_than=seen, today=today)
        if review is not None:
            queue(int(review.id))
            started += 1
    return started
