"""Letters with a fixed text that start at a document: ask for the receipts (#2145), complain about a defect (#2153).

They are ordinary drafts of a reply: the person changes them, files them and sends them, or throws them away.
The texts are German like all templates in :mod:`app.services.reply_letter`, and no AI writes them.
"""

from __future__ import annotations

import json

from sqlalchemy.orm import Session

from app.models import FileRecord, LetterDraft
from app.services import letter_enclosures, reply_drafts, utility_statement
from app.services.letter_pdf import LetterError
from app.services.reply_letter import GREETING, REPLY, day_text

RECEIPTS, DEFECT = "receipts", "defect"
KINDS = (RECEIPTS, DEFECT)
_UNWRITTEN = "[Text fehlt]"


def _receipts(record: FileRecord, day: str) -> list[str]:
    span = utility_statement.span_of(record)
    about = f" für den Zeitraum {span[0]:%d.%m.%Y} bis {span[1]:%d.%m.%Y}" if span else ""
    return [
        f"ich möchte Ihre Nebenkostenabrechnung vom {day}{about} prüfen. Bitte gewähren Sie mir Einsicht in die "
        "Belege, auf denen sie beruht. Am einfachsten ist es für mich, wenn Sie mir Kopien oder Dateien schicken. "
        "Sonst nennen Sie mir bitte einen Termin.",
        "Einwendungen gegen die Abrechnung behalte ich mir vor, bis ich die Belege gesehen habe.",
    ]


def _defect(day: str, enclosed: bool) -> list[str]:
    bought = f"am {day} habe ich bei Ihnen [Gegenstand fehlt] gekauft."
    return [
        f"{bought} Den Beleg lege ich bei." if enclosed else bought,
        "Jetzt zeigt sich dieser Mangel: [Beschreibung fehlt]",
        "Bitte reparieren Sie die Ware oder liefern Sie mir Ersatz. Teilen Sie mir bitte innerhalb von zwei Wochen "
        "mit, wie es weitergeht.",
    ]


def start(db: Session, owner_id: str, record: FileRecord, kind: str) -> LetterDraft:
    """Return a draft about *record* with the text of *kind*. The caller commits.

    When the person already writes a reply to this document, that one is returned as it is.
    """
    draft = reply_drafts.create(db, owner_id, REPLY, record=record)
    content = reply_drafts.content_of(draft)
    if content.get("edited") or _UNWRITTEN not in str(content["body"]):
        return draft
    day = day_text(content.get("notice_day")) or "[Datum fehlt]"
    if kind == RECEIPTS:
        paragraphs = _receipts(record, day)
    else:
        number = ""
        if content.get("number"):
            if content["number_label"] == "Aktenzeichen":  # a receipt has none; the number is the one of the bill
                content["number_label"] = "Rechnungsnummer"
            number = f", {content['number_label']} {content['number']}"
        content["subject"] = f"Mangel an meinem Kauf vom {day}{number}"
        try:
            content["enclosures"] = [
                *(content.get("enclosures") or []),
                *letter_enclosures.take(db, owner_id, [(int(record.id), "Kaufbeleg")]),
            ]
        except (LetterError, reply_drafts.ReplyError):  # no PDF of it, for example
            pass
        paragraphs = _defect(day, any(one.get("file_id") == record.id for one in content.get("enclosures") or []))
    content.update(body="\n\n".join([GREETING, *paragraphs]), edited=True)
    draft.content = json.dumps(content, ensure_ascii=False)
    db.flush()
    return draft
