"""What a page says about a stuck document: the reason in plain words, and only the ways out that can help.

Used by ``/admin/queue``. Every way is a link (``href``) or one request (``send``) that existing endpoints answer, so
the permission checks are theirs.
"""

from __future__ import annotations

from typing import Any
from urllib.parse import quote

from fastapi import HTTPException, Request
from sqlalchemy.orm import Session

from app.config import settings
from app.models import FileProcessingStep, FileRecord
from app.utils.attention import CAUSE_GONE, CAUSE_MISSING_FILE, CAUSE_OTHER, CAUSE_WRONG_TYPE
from app.utils.decision_cards import CAUSE_UNCERTAIN, delivery_problem
from app.utils.failure_reasons import (
    AI_SERVICES,
    AREA_AI,
    AREA_OCR,
    CHARACTERS,
    LOST_COPY,
    TIMEOUT,
    UNKNOWN,
    Reason,
    ServiceReason,
    explain_failures,
)
from app.utils.file_kind import PDF, converts_on_request, kind_label
from app.utils.i18n import translate
from app.utils.trash import retention_days

_NEEDS_READING_AGAIN = frozenset({"retry", "retry_after", "step_up", "convert"})
#: The AI itself is not to blame here, so naming it would mislead.
_NOT_THE_AI = frozenset({CAUSE_OTHER, CAUSE_MISSING_FILE, CHARACTERS, LOST_COPY, TIMEOUT})
_SETTINGS = {
    AREA_OCR: "/admin/settings/ai#category-ocr-engines",
    AREA_AI: "/admin/settings/ai#category-ai-services",
}


def _say(key: str, locale: str, **values: Any) -> str:
    return translate(f"failure_reason.{key}", locale, **values)


def _text(reason: Reason, locale: str) -> str:
    """Return the reason in one or two sentences. A text for the area wins over the general one."""
    key = f"{reason.area}_{reason.kind}"
    if _say(key, locale) == f"failure_reason.{key}":
        key = reason.kind
    parts = [_say(key, locale, minutes=reason.minutes)]
    if reason.exhausted:
        parts.append(_say("tried", locale, count=reason.attempts))
    return " ".join(parts)


def _service_line(service: ServiceReason, locale: str) -> dict[str, str]:
    name = _say("local", locale, name=service.name) if service.local else service.name
    return {"name": name, "why": _say(f"service_{service.kind}", locale), "message": service.message}


def _way(key: str, record: FileRecord, reason: Reason, quality: dict[str, Any], locale: str) -> dict[str, Any] | None:
    """Return one way out, or ``None`` when it is not possible for this document."""
    base = f"/api/files/{record.id}"
    values: dict[str, Any] = {}
    target: dict[str, Any]
    if key == "password":
        target = {"href": f"/files/{record.id}"}
    elif key == "upload":
        target = {"href": "/upload"}
    elif key == "settings":
        target = {"href": _SETTINGS.get(reason.area, "/admin/settings")}
    elif key == "trash":
        if not settings.allow_file_delete or record.legal_hold:
            return None
        values["days"] = retention_days()
        target = {"send": {"method": "DELETE", "path": base}, "done": _say("done_trash", locale)}
    elif key == "step_up":
        if not quality.get("next_quality_level"):
            return None
        level = quality["next_quality_level"]
        values["level"] = translate(f"ai_quality.level_{level}", locale)
        send = {"method": "POST", "path": f"{base}/reprocess", "body": {"quality_level": level}}
        target = {"send": send, "done": translate("progress.restarted", locale)}
    elif key == "convert":
        send = {"method": "POST", "path": f"{base}/reprocess", "body": {"convert_content": True}}
        target = {"send": send, "done": translate("progress.restarted", locale)}
    else:
        target = {
            "send": {"method": "POST", "path": f"{base}/reprocess"},
            "done": translate("progress.restarted", locale),
        }
    return {
        "key": key,
        "label": _say(f"way_{key}", locale, **values),
        "consequence": _say(f"way_{key}_text", locale, **values),
        **target,
    }


def processing_problem(
    record: FileRecord, reason: Reason | None, quality: dict[str, Any] | None, locale: str
) -> dict[str, Any]:
    """Say why *record* could not be processed and what helps.

    Args:
        record: The document, already limited to the person who sees the page.
        reason: What :func:`app.utils.failure_reasons.explain_failures` found out.
        quality: The entry of :func:`app.utils.ai_quality.quality_info` for the document.
        locale: The language of the page.
    """
    from app.tasks.batch_tasks import _reprocess_source_path

    reason = reason or Reason(UNKNOWN)
    quality = quality or {}
    readable = _reprocess_source_path(record) is not None
    if reason.kind == CAUSE_MISSING_FILE and readable:
        reason = Reason(LOST_COPY, reason.area)
    elif not readable and _NEEDS_READING_AGAIN & set(reason.ways):
        reason = Reason(CAUSE_MISSING_FILE, reason.area)
    keys = reason.ways
    notes = []
    if reason.kind == CAUSE_WRONG_TYPE and record.mime_type not in (None, PDF):
        notes.append(_say("content_is", locale, type=kind_label(record.mime_type, locale)))
        if readable and converts_on_request(record.mime_type):
            keys = ("upload", "convert", "trash")
    if _NEEDS_READING_AGAIN & set(keys) and not quality.get("ai_allowed", True):
        # The server refuses to read a document again while AI is switched off for it.
        keys = tuple(key for key in keys if key not in _NEEDS_READING_AGAIN)
        notes.append(translate("ai_quality.disabled", locale))
    services = [_service_line(service, locale) for service in reason.services]
    if reason.area == AREA_AI and not services and reason.kind not in _NOT_THE_AI:
        name = AI_SERVICES.get((settings.ai_provider or "openai").lower())
        if name and not quality.get("uses_own_key"):
            notes.append(_say("service_now", locale, name=name))
    ways = [way for key in keys if (way := _way(key, record, reason, quality, locale))]
    return {
        "place": "",
        "kind": reason.kind,
        "text": _text(reason, locale),
        "services": services,
        "notes": notes,
        "message": reason.message,
        "ways": ways,
        "recommended": next((way["key"] for way in ways if way["key"] != "trash"), None),
    }


def reason_texts(db: Session, failures: dict[int, dict[str, str]], locale: str) -> dict[int, dict[str, Any]]:
    """Return ``text``, ``services`` and ``message`` for failures whose cause the short message does not tell.

    The caller has already limited *failures* to documents the person may see.
    """
    unclear = {file_id: failure for file_id, failure in failures.items() if failure["cause"] == CAUSE_OTHER}
    return {
        file_id: {
            "text": _text(reason, locale),
            "services": [_service_line(service, locale) for service in reason.services],
            "message": reason.message,
        }
        for file_id, reason in explain_failures(db, unclear).items()
    }


def delivery_problems(
    db: Session, request: Request, file_id: int, places: dict[str, str], paused: set[str], locale: str
) -> list[dict[str, Any]]:
    """Say for each storage a document did not reach why, and what helps.

    Args:
        db: The database session.
        request: The current request; the endpoint's own check decides what can still be sent.
        file_id: A document the person may see.
        places: The failed upload steps with the person's own name of the storage, or "" when there is none.
        paused: The steps of the storages that wait for a new sign-in.
        locale: The language of the page.
    """
    from app.api.files import _delivery_target
    from app.views.decision_delivery import ways_for_step

    steps = (
        db.query(FileProcessingStep)
        .filter(
            FileProcessingStep.file_id == file_id,
            FileProcessingStep.step_name.in_(places),
            FileProcessingStep.status == "failure",
        )
        .order_by(FileProcessingStep.step_name)
        .all()
    )
    found = []
    for step in steps:
        name = str(step.step_name)
        place = places[name]
        if place:
            try:
                _delivery_target(request, file_id, name, db)
            except HTTPException:
                place = ""  # the storage was removed or switched off, so nothing can be sent there any more
        problem = delivery_problem(str(step.error_message or ""), place, name in paused, locale)
        answers = ways_for_step(db, request, step, problem, locale)
        for way in answers["options"]:
            done = "progress.delivering"
            if way["key"] == "skip":
                done = "decision_cards.delivery.sent"
            elif way["key"] == "retry":
                checked = "&confirmed_missing=true" if problem["cause"] == CAUSE_UNCERTAIN else ""
                way["send"] = {"path": f"/api/files/{file_id}/retry-subtask?subtask_name={quote(name)}{checked}"}
            if "send" in way:
                way["send"]["method"] = "POST"
                way["done"] = translate(done, locale)
        found.append(
            {
                "place": places[name],
                "kind": problem["cause"],
                "text": " ".join(filter(None, (problem["text"], answers["tried"]))),
                "services": [],
                "notes": [],
                "message": problem["message"] if problem["cause"] not in ("too_large", CAUSE_GONE) else "",
                "ways": answers["options"],
                "recommended": answers["recommended"] or ("retry" if problem["cause"] == CAUSE_OTHER else None),
            }
        )
    return found
