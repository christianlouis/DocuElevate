"""Text and paper of an own letter (#1943): fixed German templates, visible gaps, and what the layout gets.

``content`` is the JSON of a :class:`app.models.LetterDraft`. The letters are in German whatever language the app
speaks, because their readers are German companies and authorities. No AI is used in this module.
"""

from __future__ import annotations

import datetime as dt
import re
from typing import Any

from app.services.letter_fonts import OwnFont
from app.services.letter_layout import Look, look_of, typeset
from app.services.letter_pdf import Address
from app.services.letter_proxy import line_of
from app.services.signature import PICTURE, SPACE, Signature

CANCELLATION = "cancellation"
OBJECTION = "objection"
#: A free reply. The person writes its text, or the AI does after a click, see ``app/utils/reply_ai.py``.
REPLY = "reply"
#: A letter without any occasion in DocuElevate: every word is the person's own (#2057).
LETTER = "letter"
KINDS = (CANCELLATION, OBJECTION, REPLY, LETTER)

GREETING = "Sehr geehrte Damen und Herren,"
CLOSING = "Mit freundlichen Grüßen"
#: What stands in the text where a detail is missing. Every such mark keeps the letter from being filed.
GAP = re.compile(r"\[[^\[\]\n]{1,40} fehlt\]")
NEXT_POSSIBLE = "zum nächstmöglichen Zeitpunkt"


def day_text(value: str | None) -> str:
    """Return an ISO date as it stands in a German letter."""
    return dt.date.fromisoformat(value).strftime("%d.%m.%Y") if value else ""


def _number(content: dict[str, Any]) -> str:
    """Return the number with its name, a gap, or nothing when the person writes without one."""
    if content.get("no_number"):
        return ""
    label = content.get("number_label") or "Nummer"
    return f"{label} {content['number']}" if content.get("number") else f"[{label} fehlt]"


def closing_of(content: dict[str, Any]) -> str:
    """Return the words above the signature."""
    return str(content.get("closing") or CLOSING)


def _phrases(kind: str, content: dict[str, Any]) -> dict[str, str]:
    """Return the parts of the text that come from a detail."""
    phrases = {"number": _number(content)}
    if kind == LETTER:
        return {}
    if kind == CANCELLATION:
        end = day_text(content.get("end"))
        phrases["end"] = f"fristgerecht zum {end}, hilfsweise {NEXT_POSSIBLE}" if end else NEXT_POSSIBLE
    else:
        if kind == OBJECTION:
            phrases["word"] = content["word"]
        phrases["notice_day"] = day_text(content.get("notice_day")) or "[Datum fehlt]"
    return phrases


def compose(kind: str, content: dict[str, Any]) -> tuple[str, str]:
    """Return subject and text of the template with the details filled in."""
    if kind == LETTER:
        return "", GREETING
    part = _phrases(kind, content)
    number = f", {part['number']}" if part["number"] else ""
    # In somebody else's name the letter must say so where it matters.
    other = (content.get("behalf") or {}).get("name")
    named = f" im Namen von {other}" if other else ""
    if kind == CANCELLATION:
        subject = f"Kündigung {f'des Vertrags von {other}' if other else 'meines Vertrags'}{number}"
        paragraphs = [
            f"hiermit kündige ich{named} den oben genannten Vertrag {part['end']}.",
            "Bitte bestätigen Sie mir die Kündigung und das Datum, zu dem der Vertrag endet, schriftlich.",
        ]
        if content.get("debit"):
            paragraphs.append("Eine erteilte Einzugsermächtigung widerrufe ich zum Ende des Vertrags.")
    elif kind == REPLY:
        subject, paragraphs = f"Ihr Schreiben vom {part['notice_day']}{number}", ["[Text fehlt]"]
    else:
        notice = f"Ihren Bescheid vom {part['notice_day']}{number}"
        subject = f"{part['word']} gegen {notice}"
        paragraphs = [
            f"gegen {notice}{',' if number else ''} lege ich{named} {part['word']} ein. Eine Begründung reiche ich nach."
        ]
    return subject, "\n\n".join([GREETING, *paragraphs])


def rewrite(kind: str, before: dict[str, Any], after: dict[str, Any]) -> None:
    """Bring the text of *after* in line with its details.

    An untouched template is written again. In a text that the person changed only the old detail is replaced.
    """
    if not after.get("edited"):
        after["subject"], after["body"] = compose(kind, after)
        return
    old, new = _phrases(kind, before), _phrases(kind, after)
    for key, value in old.items():
        if not value or value == new[key]:
            continue
        for field in ("subject", "body"):
            text = after[field]
            if not new[key]:
                text = text.replace(f", {value},", "").replace(f", {value}", "")
            after[field] = text.replace(value, new[key])


def missing(content: dict[str, Any]) -> list[str]:
    """Return what keeps the letter from being filed, as names of the texts ``reply.gap_<name>``."""
    gaps = []
    for side in ("recipient", "sender"):
        address = content[side]
        gaps += [f"{side}_{key}" for key in ("name", "street", "city") if not address.get(key)]
        if not address.get("country") and not re.fullmatch(r"\d{5}", address.get("zip") or ""):
            gaps.append(f"{side}_zip")
    if not content["subject"].strip():
        gaps.append("subject")
    if not content["body"].strip() or (typed(content) and content["body"].strip() == GREETING):
        gaps.append("body")
    elif GAP.search(content["subject"] + content["body"]):
        gaps.append("text")
    return gaps


def pieces(text: str) -> list[tuple[str, bool]]:
    """Split *text* into its words and its gaps, for a page that marks the gaps."""
    parts, at = [], 0
    for gap in GAP.finditer(text):
        parts += [(text[at : gap.start()], False), (gap.group(0)[1:-1], True)]
        at = gap.end()
    return [part for part in [*parts, (text[at:], False)] if part[0]]


def as_text(content: dict[str, Any], day: dt.date) -> str:
    """Return the whole letter as plain text, for the search."""
    lines = [
        ", ".join(Address(**content["sender"]).lines()),
        "\n".join(Address(**content["recipient"]).lines()),
        f"{content['sender']['city']}, {day:%d.%m.%Y}",
        *([f"{content['number_label']}: {content['number']}"] if typed(content) and content.get("number") else []),
        "\n".join(line for line in (content["subject"], capacity(content)) if line),
        content["body"],
        closing_of(content),
        "\n".join(line for line in (content["sender"]["name"], content.get("under_name"), line_of(content)) if line),
        *(
            ["\n".join(["Anlagen:" if len(enclosed(content)) > 1 else "Anlage:", *enclosed(content)])]
            * bool(enclosed(content))
        ),
    ]
    return "\n\n".join(lines)


def capacity(content: dict[str, Any]) -> str:
    """Return the line below the subject of a letter in somebody else's name."""
    line = line_of(content)
    return line[:1].upper() + line[1:]


def enclosed(content: dict[str, Any]) -> list[str]:
    """Return the names of the documents behind the letter."""
    return [one["title"] for one in content.get("enclosures") or []]


def typed(content: dict[str, Any]) -> bool:
    """Return whether the letter has no template: its number stands beside the address, not in the text."""
    return bool(content.get("free"))


def look_in(content: dict[str, Any]) -> Look:
    """Return how the letter looks. Drafts from before the gallery only know ``modern`` or ``classic``."""
    return look_of(content.get("look") or {"template": content.get("design")})


def render_pdf(
    content: dict[str, Any], day: dt.date, signature: Signature | None = None, own_font: OwnFont | None = None
) -> bytes:
    """Return the letter as a PDF whose address stands in the window of an envelope. Gaps are marked.

    *signature* is only printed when the person chose it for this letter.

    Raises:
        LetterError: The fonts are missing, or an address line is too long for the window.
    """
    text = [part for part in re.split(r"\n{2,}", content["body"].strip()) if part.strip()]
    if typed(content) and text == [GREETING]:
        text.append("[Text fehlt]")
    facts = [(content["number_label"], content["number"])] if typed(content) and content.get("number") else []
    contact = content.get("contact") or {}
    facts += [(label, contact[key]) for key, label in (("phone", "Telefon"), ("email", "E-Mail")) if contact.get(key)]
    return typeset(
        sender=Address(**content["sender"]),
        recipient=Address(**content["recipient"]),
        day=day,
        subject=pieces(content["subject"]),
        paragraphs=[[pieces(line) for line in part.split("\n")] for part in text],
        closing=closing_of(content),
        under_name=content.get("under_name") or "",
        behalf=line_of(content),
        facts=facts,
        look=look_in(content),
        signature=signature if content.get("signature") == PICTURE else None,
        space=content.get("signature") == SPACE,
        own_font=own_font,
        enclosures=enclosed(content),
    )
