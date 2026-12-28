"""The card about a letter that did not reach a storage: what went wrong, and the ways out that can really help.

Each way uses the same request as the list of failed deliveries (``/attention/delivery``), so the permission checks and
the rules of the storages are those of :mod:`app.api.files`. Nothing here talks to a storage.
"""

from __future__ import annotations

import json
from typing import Any

from fastapi import HTTPException, Request
from sqlalchemy.orm import Session

from app.models import AttentionItem, FileProcessingStep, FileRecord, UserIntegration
from app.utils.attention import CAUSE_GONE
from app.utils.attention_items import document_name, failed_steps
from app.utils.decision_cards import CAUSE_MAIL_UNCERTAIN, CAUSE_UNCERTAIN
from app.utils.i18n import translate
from app.utils.tribe_usage import count_pages

#: From the closest to the original to the one that leaves the file out.
MODES = ("shrink", "split", "link")
_PERSONAL = "upload_to_user_integration_"


def _config(db: Session, step_name: str, owner_id: str | None) -> dict[str, Any]:
    key = step_name.removeprefix(_PERSONAL)
    if not step_name.startswith(_PERSONAL) or not key.isdecimal():
        return {}
    row = db.query(UserIntegration.config).filter_by(id=int(key), owner_id=owner_id).first()
    try:
        config = json.loads(row.config or "{}") if row else {}
    except ValueError:
        return {}
    return config if isinstance(config, dict) else {}


def _smaller_ways(db: Session, request: Request, step: FileProcessingStep) -> tuple[list[str], str | None]:
    """Return how a document that is too large can still get there, and which of them to recommend."""
    from app.api.files import _delivery_target

    try:
        record, _, options = _delivery_target(request, int(step.file_id), str(step.step_name), db)
    except HTTPException:
        return [], None  # the storage takes nothing but the document as it is
    ways = [mode for mode in MODES if mode in options["modes"] and mode != step.delivery_override]
    if step.delivery_override == "split" and "shrink" in ways:
        ways.remove("shrink")  # a single page was too large already
    path = str(record.processed_file_path or "")
    if "split" in ways and path and count_pages(path) == 1:
        ways.remove("split")
    # What the storage is set to do with every large document was tried before anybody was asked.
    config = _config(db, str(step.step_name), record.owner_id)
    tried = {"shrink"} if config.get("shrink_pdf") else set()
    tried |= {str(config.get("size_policy"))} & set(MODES)
    return ways, next((mode for mode in ways if mode not in tried), None)


def ways_out(
    db: Session, request: Request, item: AttentionItem, problems: list[dict[str, str]], locale: str
) -> dict[str, Any] | None:
    """Return the question and answers of a card about one storage, or ``None`` when several are concerned."""
    steps = failed_steps(db, item)
    record = db.get(FileRecord, item.file_id) if item.file_id else None
    if len(steps) != 1 or len(problems) != 1 or record is None:
        return None
    step = db.query(FileProcessingStep).filter_by(file_id=item.file_id, step_name=steps[0], status="failure").first()
    if step is None:
        return None
    place, title = problems[0]["place"], document_name(record)
    key, values = ("question", {"title": title, "place": place}) if place else ("question_gone", {"title": title})
    return {
        "question": translate(f"decision_cards.delivery.{key}", locale, **values),
        "background": "",
        **ways_for_step(db, request, step, problems[0], locale),
    }


def ways_for_step(
    db: Session, request: Request, step: FileProcessingStep, problem: dict[str, str], locale: str
) -> dict[str, Any]:
    """Return what can help one failed delivery: ``options``, the ``recommended`` one and what was ``tried``.

    An option without ``send`` and ``href`` is "retry": each page sends it in its own way.
    """
    place, cause = problem["place"], problem["cause"]
    file_id, name = int(step.file_id), str(step.step_name)

    def say(key: str, **values: Any) -> str:
        return translate(f"decision_cards.delivery.{key}", locale, **values)

    def way(key: str, words: str | None = None, **more: Any) -> dict[str, Any]:
        words = words or key
        return {"key": key, "label": say(f"way_{words}"), "consequence": say(f"way_{words}_text", place=place), **more}

    recommended, reason, options = None, "", []
    if cause == "too_large":
        ways, recommended = _smaller_ways(db, request, step)
        for mode in ways:
            send = {"path": f"/api/files/{file_id}/redeliver", "body": {"destination": name, "mode": mode}}
            options.append(way(mode, send=send))
        if step.delivery_override in ("shrink", "split"):
            reason = say(f"tried_{step.delivery_override}")
    elif cause == "sign_in":
        options.append(way("connect", href="/integrations#destinations"))
        recommended = "connect"
    if cause not in ("too_large", CAUSE_GONE, CAUSE_MAIL_UNCERTAIN):
        options.append(way("retry", "missing" if cause == CAUSE_UNCERTAIN else None))
        recommended = "retry" if cause == "unreachable" else recommended
    skip = {"path": "/api/files/skip-delivery", "body": {"destination": name, "file_ids": [file_id]}}
    there = cause in (CAUSE_UNCERTAIN, CAUSE_MAIL_UNCERTAIN)
    options.append(way("skip", "there" if there else None, send=skip))
    if not recommended and len(options) == 1:
        recommended = "skip"
    return {"options": options, "recommended": recommended, "tried": reason}
