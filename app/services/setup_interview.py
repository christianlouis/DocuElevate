"""The guided setup (#1607): four questions, and what follows from the answers.

The answers live in ``UserProfile.onboarding_journey_state``. They are written by the page ``/setup/guided``, the
REST API and the MCP tools (#1611), always through :class:`InterviewAnswers` and :func:`save_answers`, so every way
in has the same checks and leads to the same next steps.

Saving answers changes no other setting. Where documents are filed changes only in :func:`apply_filing`, after the
person has seen the old and the new folder of each destination and confirmed them.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy.orm import Session
from starlette.requests import Request

from app.config import settings
from app.models import (
    FileRecord,
    IntegrationDirection,
    IntegrationType,
    MobileDevice,
    UserImapAccount,
    UserIntegration,
    UserProfile,
)
from app.services.folder_structure import folder_of, set_folder, with_year_template, year_in_folder
from app.utils import default_tree
from app.utils.folder_template import FOLDER_KEYS, PLACEHOLDERS, has_placeholders, resolve_folder_template
from app.utils.i18n import translate
from app.utils.start_page import CHECKLIST_STATE_KEY, load_checklist_state, own_files

GUIDED_SETUP_PATH = "/setup/guided"
#: Key inside ``UserProfile.onboarding_journey_state``.
STATE_KEY = "interview"
#: Key inside that entry: the filing answers the person confirmed last.
APPLIED_KEY = "filing_applied"

PLACES = ("paper", "mail", "cloud", "photos")
INTAKES = ("scanner_mail", "scanner_folder", "phone")

YEAR_FOLDER = "{Eingangsjahr}"
TREE_FOLDER = "{Standardablage}"


class InterviewAnswers(BaseModel):
    """The answers to the four questions."""

    model_config = ConfigDict(extra="forbid")

    places: list[Literal["paper", "mail", "cloud", "photos"]] = Field(
        max_length=len(PLACES), description="Where the documents are today; empty when none of these fits"
    )
    intake: Literal["scanner_mail", "scanner_folder", "phone"] = Field(description="How new paper comes in")
    self_employed: bool = Field(description="Self-employed, also as a sideline")
    filing: Literal["simple", "recommended"] = Field(
        description="simple: one folder per year. recommended: contracts stay together, the rest goes by year"
    )

    @field_validator("places")
    @classmethod
    def _each_place_once(cls, value: list[str]) -> list[str]:
        return [place for place in PLACES if place in value]


# ---------------------------------------------------------------------------
# What follows from the answers
# ---------------------------------------------------------------------------


def step_keys(answers: InterviewAnswers) -> list[str]:
    """Return the next steps for *answers*, in the order in which they make sense."""
    steps = {"scanner_mail": ["scanner_mail"], "scanner_folder": ["scanner_folder"], "phone": []}[answers.intake]
    if answers.intake == "phone" or "photos" in answers.places:
        steps.append("app")
    if "paper" in answers.places:
        steps.append("small_stack")
    if "mail" in answers.places:
        steps.append("forward_mails")
    if "cloud" in answers.places:
        steps.append("old_files")
    return steps


def _step_path(key: str) -> str:
    if key == "app":
        return settings.mobile_app_url or "/account/devices"
    return {
        "scanner_mail": "/setup/scanner",
        "scanner_folder": "/setup/scanner?way=folder",
        "small_stack": "/account/separator-sheets",
        "forward_mails": "/imap-accounts",
        "old_files": "/integrations?onboarding=source&type=WATCH_FOLDER&storage=cloud",
    }[key]


def next_steps(
    db: Session, owner_id: str, answers: InterviewAnswers, integrations: Iterable[Any], has_documents: bool
) -> list[dict[str, Any]]:
    """Return the next steps as ``{"key", "href", "done"}``.

    Args:
        db: Database session.
        owner_id: The person.
        answers: Their answers.
        integrations: Their sources and destinations (rows with ``direction`` and ``integration_type``).
        has_documents: Whether they have a document already.
    """
    keys = step_keys(answers)
    sources = {str(row.integration_type) for row in integrations if row.direction == IntegrationDirection.SOURCE}
    mailbox = IntegrationType.IMAP in sources
    if not mailbox and {"scanner_mail", "forward_mails"} & set(keys):
        mailbox = db.query(UserImapAccount.id).filter(UserImapAccount.owner_id == owner_id).first() is not None
    phone = "app" in keys and db.query(MobileDevice.id).filter(MobileDevice.owner_id == owner_id).first() is not None
    done = {
        "scanner_mail": mailbox,
        "scanner_folder": IntegrationType.WATCH_FOLDER in sources,
        "app": phone,
        "small_stack": has_documents,
        "forward_mails": mailbox,
        "old_files": IntegrationType.WATCH_FOLDER in sources,
    }
    return [{"key": key, "href": _step_path(key), "done": done[key]} for key in keys]


# ---------------------------------------------------------------------------
# Folders
# ---------------------------------------------------------------------------

_BRACES_RE = re.compile(r"\{([^{}]*)\}")


def filing_folder(folder: str, filing: str) -> str | None:
    """Return the folder a destination gets for *filing*, or ``None`` when it stays as it is.

    A template the person built themselves (topics, months, several placeholders) is never replaced.
    """
    wanted = TREE_FOLDER if filing == default_tree.RECOMMENDED else YEAR_FOLDER
    if has_placeholders(folder):
        found = {PLACEHOLDERS.get(name, "") for name in _BRACES_RE.findall(folder)}
        replaceable = "intake_year" if filing == default_tree.RECOMMENDED else "default_tree"
        if found != {replaceable}:
            return None
        kept = [part for part in folder.split("/") if not has_placeholders(part)]
    elif year := year_in_folder(folder):
        if filing == default_tree.SIMPLE:
            return with_year_template(folder)
        parts = folder.split("/")
        last = max(index for index, part in enumerate(parts) if part.strip().startswith(str(year)))
        kept = parts[:last] + parts[last + 1 :]
    else:
        kept = [folder.rstrip("/")]
    return "/".join([*kept, wanted])


@dataclass(frozen=True)
class FilingChange:
    """One destination whose folder would change."""

    row: UserIntegration
    current: str
    folder: str


def filing_changes(db: Session, owner_id: str, filing: str) -> list[FilingChange]:
    """Return the person's own destinations with a folder that does not fit *filing* yet."""
    from app.services.document_places import DEFAULT_FOLDERS, everyday_destinations

    rows = (
        db.query(UserIntegration)
        .filter(
            UserIntegration.owner_id == owner_id,
            UserIntegration.direction == IntegrationDirection.DESTINATION,
            UserIntegration.is_active.is_(True),
            UserIntegration.integration_type.in_(FOLDER_KEYS),
            everyday_destinations(),
        )
        .order_by(UserIntegration.id)
        .all()
    )
    changes = []
    for row in rows:
        current = folder_of(row, DEFAULT_FOLDERS.get(str(row.integration_type), ""))
        folder = filing_folder(current, filing)
        if folder is None:
            continue
        if row.integration_type == IntegrationType.S3 and not current.startswith("/"):
            folder = folder.lstrip("/")  # a leading slash would create a folder without a name
        changes.append(FilingChange(row, current, folder))
    return changes


class FilingOutdated(Exception):
    """The confirmed folders are not the ones that would be written now."""


def apply_filing(db: Session, owner_id: str, confirmed: dict[int, str]) -> None:
    """Set the structure and the confirmed folders. Only new documents are filed there; nothing is moved.

    Args:
        db: Database session.
        owner_id: The person.
        confirmed: Destination id to the new folder, exactly as shown. Destinations left out keep their folder.

    Raises:
        FilingOutdated: There are no answers, or a folder differs from what would be written now.
    """
    from app.api.account_context import ContextProfileBody, save_context
    from app.utils.context_profile import get_profile

    profile = _profile(db, owner_id)
    answers = load_answers(profile)
    if profile is None or answers is None:
        raise FilingOutdated
    changes = {int(change.row.id): change for change in filing_changes(db, owner_id, answers.filing)}
    if any(key not in changes or changes[key].folder != folder for key, folder in confirmed.items()):
        raise FilingOutdated
    context = get_profile(db, owner_id)
    if bool(context and context.has_business) != answers.self_employed:
        save_context(db, owner_id, ContextProfileBody(has_business=answers.self_employed))
    for key in confirmed:
        set_folder(db, changes[key].row, changes[key].folder)
    profile.filing_structure = answers.filing
    journey = _journey(profile)
    journey[STATE_KEY][APPLIED_KEY] = _filing_answers(answers)
    _store(profile, journey)
    db.commit()


def _filing_answers(answers: InterviewAnswers) -> list[Any]:
    return [answers.filing, answers.self_employed]


def filing_confirmed(profile: UserProfile | None, answers: InterviewAnswers) -> bool:
    """Return whether the current filing answers were confirmed."""
    entry = _journey(profile).get(STATE_KEY)
    return isinstance(entry, dict) and entry.get(APPLIED_KEY) == _filing_answers(answers)


# ---------------------------------------------------------------------------
# Stored answers
# ---------------------------------------------------------------------------


def _profile(db: Session, owner_id: str) -> UserProfile | None:
    return db.query(UserProfile).filter(UserProfile.user_id == owner_id).first()


def _journey(profile: UserProfile | None) -> dict[str, Any]:
    try:
        journey = json.loads(str(profile.onboarding_journey_state or "{}")) if profile else {}
    except ValueError:
        return {}
    return journey if isinstance(journey, dict) else {}


def _store(profile: UserProfile, journey: dict[str, Any]) -> None:
    profile.onboarding_journey_state = json.dumps(journey, separators=(",", ":"))


def load_answers(profile: UserProfile | None) -> InterviewAnswers | None:
    """Return the stored answers, or ``None`` when there are none (or an older version stored something else)."""
    entry = _journey(profile).get(STATE_KEY)
    if not isinstance(entry, dict):
        return None
    try:
        return InterviewAnswers(**{key: value for key, value in entry.items() if key != APPLIED_KEY})
    except ValueError:
        return None


def save_answers(db: Session, owner_id: str, answers: InterviewAnswers) -> None:
    """Store the answers and show the next steps on the start page again."""
    profile = _profile(db, owner_id)
    if profile is None:
        profile = UserProfile(user_id=owner_id)
        db.add(profile)
    journey = _journey(profile)
    before = journey.get(STATE_KEY)
    entry = answers.model_dump()
    if isinstance(before, dict) and APPLIED_KEY in before:
        entry[APPLIED_KEY] = before[APPLIED_KEY]
    journey[STATE_KEY] = entry
    journey[CHECKLIST_STATE_KEY] = {**load_checklist_state(profile), "dismissed": False}
    _store(profile, journey)
    db.commit()


# ---------------------------------------------------------------------------
# Texts for the page, the API and assistants
# ---------------------------------------------------------------------------


def questions(locale: str | None) -> list[dict[str, Any]]:
    """Return the four questions with their options in the person's language."""

    def option(question: str, value: Any, key: str) -> dict[str, Any]:
        base = f"guided_setup.{question}.{key}"
        return {"value": value, "title": translate(base, locale), "text": translate(f"{base}_text", locale)}

    def question(key: str, options: list[tuple[Any, str]], multiple: bool = False) -> dict[str, Any]:
        return {
            "key": key,
            "title": translate(f"guided_setup.{key}.title", locale),
            "hint": translate(f"guided_setup.{key}.hint", locale),
            "multiple": multiple,
            "options": [option(key, value, name) for value, name in options],
        }

    return [
        question("places", [(place, place) for place in PLACES], multiple=True),
        question("intake", [(intake, intake) for intake in INTAKES]),
        question("self_employed", [(True, "yes"), (False, "no")]),
        question("filing", [(structure, structure) for structure in default_tree.STRUCTURES]),
    ]


#: Invented documents for the preview: text key, private or business, permanent or year, area.
_SAMPLES = (
    ("rental_contract", "private", "permanent", "contracts"),
    ("tax_notice", "private", "year", "tax"),
    ("client_invoice", "business", "year", "invoices_out"),
)


def _example(folder: str, name: str) -> str:
    return " › ".join([*(part for part in folder.split("/") if part), name])


def _own_examples(db: Session, request: Request, owner_id: str, locale: str | None) -> dict[str, list[str]]:
    """Return places of the person's own newest documents: by year for all, in the structure where it is known."""
    query = own_files(db.query(FileRecord), request, owner_id).filter(
        FileRecord.document_title.isnot(None),
        FileRecord.is_duplicate.is_(False),
        FileRecord.superseded_at.is_(None),
        FileRecord.deleted_at.is_(None),
    )
    records = query.order_by(FileRecord.created_at.desc(), FileRecord.id.desc()).limit(3).all()
    found: dict[str, list[str]] = {default_tree.SIMPLE: [], default_tree.RECOMMENDED: []}
    for record in records:
        title = str(record.document_title)
        found[default_tree.SIMPLE].append(_example(resolve_folder_template(YEAR_FOLDER, record), title))
        try:
            metadata = json.loads(str(record.ai_metadata or "{}"))
        except ValueError:
            metadata = {}
        if isinstance(metadata, dict) and (path := default_tree.path_for(metadata, locale)):
            found[default_tree.RECOMMENDED].append(_example(path, title))
    return found


def examples(db: Session, request: Request, owner_id: str, locale: str | None) -> dict[str, dict[str, list[str]]]:
    """Return what the folders look like: ``{filing: {"private": [...], "business": [...]}}``.

    ``business`` is for self-employed people. The person's own documents are used where they exist.
    """
    year = date.today().year
    result: dict[str, dict[str, list[str]]] = {}
    own = _own_examples(db, request, owner_id, locale)
    for filing in default_tree.STRUCTURES:
        lines: dict[str, list[str]] = {"private": [], "business": []}
        for key, sphere, kind, area in _SAMPLES:
            name = translate(f"guided_setup.sample.{key}", locale)
            placement = {"sphere": sphere, "file_kind": kind, "area": area}
            path = default_tree.path_for(
                {"filename": f"{year}-03-01_x.pdf", default_tree.METADATA_KEY: placement}, locale
            )
            line = _example(str(year) if filing == default_tree.SIMPLE else str(path), name)
            lines["business"].append(line)
            if sphere == "private":
                lines["private"].append(line)
        if own[filing]:
            lines = {"private": own[filing], "business": own[filing]}
        result[filing] = lines
    return result


def overview(db: Session, request: Request, owner_id: str, locale: str | None) -> dict[str, Any]:
    """Return questions, stored answers, next steps and the folders that wait for a confirmation."""
    profile = _profile(db, owner_id)
    answers = load_answers(profile)
    result: dict[str, Any] = {
        "questions": questions(locale),
        "answers": answers.model_dump() if answers else None,
        "steps": [],
        "filing": None,
    }
    if answers is None:
        return result
    integrations = (
        db.query(UserIntegration.direction, UserIntegration.integration_type)
        .filter(UserIntegration.owner_id == owner_id)
        .all()
    )
    has_documents = own_files(db.query(FileRecord.id), request, owner_id).first() is not None
    result["steps"] = [
        {
            **step,
            "title": translate(f"guided_setup.step.{step['key']}", locale),
            "text": translate(f"guided_setup.step.{step['key']}_text", locale),
            "action": translate(f"guided_setup.step.{step['key']}_action", locale),
        }
        for step in next_steps(db, owner_id, answers, integrations, has_documents)
    ]
    result["filing"] = {
        "confirmed": filing_confirmed(profile, answers),
        "destinations": [
            {"id": change.row.id, "name": change.row.name, "current": change.current or "/", "folder": change.folder}
            for change in filing_changes(db, owner_id, answers.filing)
        ],
    }
    return result
