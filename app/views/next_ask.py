"""Question page of the new interface: one letter, one question, big answers (#1753).

It asks who a letter of a shared intake is for, and what to do about a missing page. The browser sends an answer only
when the time to take it back is over, because giving a letter to somebody also puts a copy into their storage.
"""

from typing import Any

from fastapi import Request
from fastapi.responses import Response
from sqlalchemy.orm import Session

from app.config import settings
from app.models import FileRecord
from app.utils.letter_questions import gap, incomplete_letters, letters_without_person, likely_people
from app.utils.question_levels import ROUND_SIZE
from app.utils.tribe_people import Person, tribe_people
from app.utils.user_scope import get_current_owner_id
from app.views.base import render_next_page

ASK_PATH = "/attention/ask"
QUESTIONS_PER_PAGE = ROUND_SIZE


def _shown(person: Person) -> dict[str, Any]:
    return {"id": person.user_id, "name": person.name, "color": person.color}


def _title(record: FileRecord) -> str:
    return str(record.document_title or record.original_filename or "")


def _who_question(db: Session, record: FileRecord, people: list[Person]) -> dict[str, Any]:
    members = [person for person in people if record.tribe_id in person.tribe_ids]
    likely = likely_people(db, record, members)
    return {
        "kind": "who",
        "file_id": record.id,
        "tribe_id": record.tribe_id,
        "title": _title(record),
        "likely": [_shown(person) for person in likely.people],
        "reasons": likely.reasons,
        "members": [_shown(person) for person in members],
    }


def ask_context(db: Session, request: Request) -> dict[str, Any]:
    """Return the open questions. The iPhone app gets the same through ``/api/mobile/questions``."""
    owner_id = get_current_owner_id(request)
    people = tribe_people(db, owner_id)
    waiting, incomplete = letters_without_person(db, owner_id), incomplete_letters(db, request, owner_id)
    wanted = request.query_params.get("kind")
    letters = [("who", record) for record in waiting] + [("page", record) for record in incomplete]
    if wanted == "page":
        letters.sort(key=lambda letter: letter[0] != "page")
    questions = [
        _who_question(db, record, people)
        if kind == "who"
        else {"kind": "page", "file_id": record.id, "title": _title(record), **gap(record)}
        for kind, record in letters[:QUESTIONS_PER_PAGE]
    ]
    return {
        "me": people[0],
        "questions": questions,
        "total": len(letters),
        "rescan_replaces": settings.rescan_supersede_enabled,
    }


def next_ask_page(request: Request, db: Session) -> Response | None:
    """Return the question page, or ``None`` when this request gets the classic interface."""
    return render_next_page(request, "ask.html", lambda: ask_context(db, request), db)
