"""Text and paper of an own letter (#1943): fixed German templates, visible gaps, and the PDF after DIN 5008.

``content`` is the JSON of a :class:`app.models.LetterDraft`. The letters are in German whatever language the app
speaks, because their readers are German companies and authorities. No AI is used in this module.
"""

from __future__ import annotations

import datetime as dt
import re
from datetime import datetime, timezone
from typing import Any

from app.services.letter_pdf import WINDOW_MM, Address, LetterError, address_field
from app.utils.einvoice_pdf import FONT, FONT_BOLD

CANCELLATION = "cancellation"
OBJECTION = "objection"
#: A free reply. The person writes its text, or the AI does after a click, see ``app/utils/reply_ai.py``.
REPLY = "reply"
KINDS = (CANCELLATION, OBJECTION, REPLY)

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


def _phrases(kind: str, content: dict[str, Any]) -> dict[str, str]:
    """Return the parts of the text that come from a detail."""
    phrases = {"number": _number(content)}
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
    part = _phrases(kind, content)
    number = f", {part['number']}" if part["number"] else ""
    if kind == CANCELLATION:
        subject = f"Kündigung meines Vertrags{number}"
        paragraphs = [
            f"hiermit kündige ich den oben genannten Vertrag {part['end']}.",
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
            f"gegen {notice}{',' if number else ''} lege ich {part['word']} ein. Eine Begründung reiche ich nach."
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
    if not content["body"].strip():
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
        content["subject"],
        content["body"],
        CLOSING,
        content["sender"]["name"],
    ]
    return "\n\n".join(lines)


def render_pdf(content: dict[str, Any], day: dt.date) -> bytes:
    """Return the letter as a PDF whose address stands in the window of an envelope.

    Raises:
        LetterError: The fonts are missing, or an address line is too long for the window.
    """
    from fpdf import FPDF

    if not FONT.is_file() or not FONT_BOLD.is_file():
        raise LetterError("font")
    sender = Address(**content["sender"])
    pdf = FPDF(unit="mm", format="A4")
    pdf.set_creation_date(datetime(day.year, day.month, day.day, tzinfo=timezone.utc))
    pdf.set_title(content["subject"])
    pdf.set_author(sender.name)
    pdf.set_lang("de")
    pdf.set_margins(25, 25, 20)
    pdf.set_auto_page_break(True, 25)
    pdf.add_font("Letter", fname=str(FONT))
    pdf.add_font("Letter", style="B", fname=str(FONT_BOLD))
    pdf.add_page()
    pdf.c_margin = 0
    address_field(pdf, sender, Address(**content["recipient"]))

    def write(text: str, style: str = "") -> None:
        pdf.set_font("Letter", style=style, size=10)
        pdf.multi_cell(0, 5.2, text, align="L", new_x="LMARGIN", new_y="NEXT")

    pdf.set_font("Letter", size=10)
    pdf.set_xy(25, WINDOW_MM[1] + WINDOW_MM[3] + 6)
    pdf.cell(0, 5.2, f"{sender.city}, {day:%d.%m.%Y}", align="R", new_x="LMARGIN", new_y="NEXT")
    pdf.ln(8)
    write(content["subject"], "B")
    pdf.ln(6)
    for paragraph in re.split(r"\n{2,}", content["body"].strip()):
        write(paragraph)
        pdf.ln(3.5)
    if pdf.get_y() > pdf.h - 25 - 32:
        pdf.add_page()  # the signature stays with the closing
    write(CLOSING)
    pdf.ln(17)
    write(sender.name)
    return bytes(pdf.output())
