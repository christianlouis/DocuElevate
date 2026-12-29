"""Looks of own letters (#2072): pictures for the gallery, and templates a person saved under an own name."""

from __future__ import annotations

import datetime as dt
import functools
import json
from typing import Any
from urllib.parse import urlencode

from sqlalchemy.orm import Session

from app.models import LetterLook
from app.services import letter_fonts
from app.services.letter_layout import Look, look_of, typeset
from app.services.letter_pdf import Address

MAX_OWN = 50
_PICTURE_DPI = 60
#: An invented letter. It is German like every letter, whatever the language of the page.
_SAMPLE: dict[str, Any] = {
    "sender": Address("Marie Sonntag", "Ahornweg 12", "50667", "Köln"),
    "recipient": Address("Kursbüro Beispiel", "Musterstraße 5", "50670", "Köln", extra="Frau Lindner"),
    "day": dt.date(2027, 1, 4),
    "subject": [("Anmeldung zum Kurs im Frühjahr", False)],
    "blocks": [
        {"kind": "text", "lines": [[(text, False, "")]]}
        for text in (
            "Sehr geehrte Frau Lindner,",
            "vielen Dank für das freundliche Gespräch am vergangenen Dienstag. Wie besprochen möchte ich den Kurs im "
            "Frühjahr noch einmal besuchen und bitte Sie, mir einen Platz zu reservieren.",
            "Falls die Gruppe am Mittwoch schon voll ist, passt mir auch der Donnerstag. Über eine kurze Bestätigung "
            "mit dem genauen Beginn und den Kosten würde ich mich freuen.",
            "Die Unterlagen vom letzten Jahr habe ich noch.",
        )
    ],
    "closing": "Mit freundlichen Grüßen",
    "facts": [("Ihr Zeichen", "K-2027/14")],
}


@functools.lru_cache(maxsize=128)
def _picture(choices: str) -> bytes:
    return typeset(**_SAMPLE, look=json.loads(choices), picture_dpi=_PICTURE_DPI)


def picture(db: Session, owner_id: str, look: Look) -> bytes:
    """Return an invented letter in this look as a PNG. An own font is only used for its owner.

    Raises:
        LetterError: The page cannot be drawn.
    """
    choices = {key: value for key, value in look_of(look).items() if key not in ("template", "name")}
    if font := letter_fonts.load(db, owner_id, choices["font"]):
        return typeset(**_SAMPLE, look=choices, own_font=font, picture_dpi=_PICTURE_DPI)
    return _picture(json.dumps(choices, sort_keys=True))


def picture_url(look: Look) -> str:
    """Return the address of the picture. Another look has another address, so the browser may keep it."""
    choices = {key: value for key, value in look_of(look).items() if key not in ("template", "name")}
    return "/api/letters/looks/picture?" + urlencode(choices | {"justify": str(choices["justify"]).lower()})


def own_looks(db: Session, owner_id: str) -> list[dict[str, Any]]:
    """Return the templates the person saved, by name."""
    rows = db.query(LetterLook).filter(LetterLook.owner_id == owner_id).order_by(LetterLook.name, LetterLook.id)
    return [{"id": row.id, "name": row.name, "look": look_of(json.loads(row.choices))} for row in rows]


def save_look(db: Session, owner_id: str, name: str, look: Look) -> int | None:
    """Keep a look under a name; the same name is replaced. Returns ``None`` when there are too many. Caller commits."""
    row = db.query(LetterLook).filter_by(owner_id=owner_id, name=name).first()
    if row is None:
        if db.query(LetterLook).filter_by(owner_id=owner_id).count() >= MAX_OWN:
            return None
        row = LetterLook(owner_id=owner_id, name=name)
        db.add(row)
    row.choices = json.dumps(look_of({**look, "name": name}), ensure_ascii=False)
    db.flush()
    return int(row.id)


def remove_look(db: Session, owner_id: str, look_id: int) -> bool:
    """Forget one of the person's templates. Letters that use it keep their look. The caller commits."""
    return db.query(LetterLook).filter_by(owner_id=owner_id, id=look_id).delete() > 0
