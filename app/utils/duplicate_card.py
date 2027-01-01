"""The words about two versions of one document: what matches, what differs, and which version is the better one."""

from __future__ import annotations

import datetime as dt
from typing import Any

from fastapi import Request
from sqlalchemy.orm import Session

from app.models import AttentionItem, FileRecord
from app.services.duplicate_check import check_of, details_of, quality_of, verdict_of
from app.utils.duplicate_look import BETTER_NEW, EQUAL
from app.utils.duplicate_rules import DIFFERENT, KIND_SAME, SAME, SIMILAR, UNKNOWN
from app.utils.i18n import format_date, format_number, translate
from app.utils.user_scope import apply_owner_filter

#: With so much in common, or so little, a share counts as the same or as different.
_SAME_SHARE = 90
_SOME_SHARE = 60


def _say(key: str, locale: str | None, **values: Any) -> str:
    return translate(f"decision_cards.duplicate.{key}", locale, **values)


def _shown(key: str, value: str, locale: str | None) -> str:
    if not value:
        return ""
    if key == "date":
        return format_date(dt.date.fromisoformat(value), locale or "en")
    if key == "amount":
        return format_number(int(value) / 100, locale or "en")
    return value[:120]


def fact_rows(details: dict[str, Any], locale: str | None) -> list[dict[str, str]]:
    """Return the compared details in the order of their weight. ``state`` is same, similar or different."""
    rows = []
    for fact in details.get("facts") or []:
        if fact["verdict"] == UNKNOWN:
            continue
        rows.append(
            {
                "label": _say(f"fact_{fact['key']}", locale),
                "new": _shown(fact["key"], fact["new"], locale),
                "old": _shown(fact["key"], fact["old"], locale),
                "state": fact["verdict"],
                "said": _say(f"state_{fact['verdict']}", locale),
            }
        )
    return rows


def share_rows(details: dict[str, Any], locale: str | None) -> list[dict[str, Any]]:
    """Return how much of the words, the numbers and the look both have in common, in percent."""
    rows = []
    for key in ("words", "numbers", "look"):
        share = details.get(key)
        # A photo looks different from a scan of the same letter; that is no reason against a duplicate.
        if share is None or (key == "look" and share < _SOME_SHARE):
            continue
        state = SAME if share >= _SAME_SHARE else SIMILAR if share >= _SOME_SHARE else DIFFERENT
        rows.append({"label": _say(f"share_{key}", locale), "percent": int(share), "state": state})
    return rows


def fact_lines(details: dict[str, Any], locale: str | None) -> list[str]:
    """Return the same as plain sentences, for the app and for messages."""
    lines = [_say(f"kind_{details['kind']}", locale)] if details.get("kind", KIND_SAME) != KIND_SAME else []
    for row in fact_rows(details, locale):
        if row["state"] == SAME:
            lines.append(_say("line_same", locale, label=row["label"], value=row["new"]))
        else:
            lines.append(_say("line_other", locale, label=row["label"], new=row["new"], old=row["old"]))
    return lines + [f"{row['label']}: {row['percent']} %" for row in share_rows(details, locale)]


def marks(details: dict[str, Any], side: str, locale: str | None) -> dict[str, Any] | None:
    """Return how good the ``new`` or the ``old`` version is: marks out of 100 and what they are made of."""
    found = quality_of(details, side)
    if found is None:
        return None
    made_of = _say("digital", locale) if found.digital else _say("dpi", locale, dpi=found.dpi)
    pages = _say("page_one" if found.pages == 1 else "pages", locale, count=found.pages) if found.pages else ""
    return {
        "score": found.score,
        "text": " · ".join(part for part in (made_of, pages) if part),
        "better": verdict_of(details).better == side,
        "pages": found.pages,
    }


def reason(details: dict[str, Any], locale: str | None) -> str:
    """Say which version is the better one and why."""
    verdict = verdict_of(details)
    if verdict.better == EQUAL:
        return _say("equal", locale)
    better, worse = ("new", "old") if verdict.better == BETTER_NEW else ("old", "new")
    marks_of = {side: quality_of(details, side) for side in ("new", "old")}
    first, second = marks_of[better], marks_of[worse]
    because = []
    for key in verdict.reasons[:2]:
        if key == "resolution" and first and second:
            because.append(_say("because_resolution", locale, more=first.dpi, less=second.dpi))
        else:
            because.append(_say(f"because_{key}", locale))
    text = _say(f"better_{better}", locale)
    return f"{text} {', '.join(because)}." if because else f"{text.rstrip(':')}."


def both_versions(db: Session, request: Request, item: AttentionItem, locale: str | None) -> dict[str, Any] | None:
    """Return the new document and the one in the archive side by side, or ``None`` if one may not be seen."""
    from app.utils.attention_items import document_name

    check = check_of(db, item.file_id)
    ids = {"new": int(item.file_id or 0), "old": int(check.other_id or 0) if check else 0}
    query = apply_owner_filter(db.query(FileRecord).filter(FileRecord.id.in_(ids.values())), request)
    records = {int(record.id): record for record in query}
    if check is None or len(records) != 2:
        return None
    details = details_of(check)
    sides = [
        {
            "key": side,
            "id": file_id,
            "title": document_name(records[file_id]),
            "arrived": format_date(records[file_id].created_at.date(), locale or "en")
            if records[file_id].created_at
            else "",
            "marks": marks(details, side, locale),
        }
        for side, file_id in ids.items()
    ]
    kind = str(details.get("kind") or KIND_SAME)
    return {
        "sides": sides,
        "facts": fact_rows(details, locale),
        "shares": share_rows(details, locale),
        "note": _say(f"kind_{kind}", locale) if kind != KIND_SAME else "",
    }
