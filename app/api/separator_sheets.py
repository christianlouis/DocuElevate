"""Printable separator sheets with a QR code (#1484), optionally for people or a whole Tribe (#1487)."""

from __future__ import annotations

import json
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from pydantic import Field
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from app.auth import require_login
from app.database import get_db
from app.models import SeparatorSheet, Tribe, TribeMembership, UserProfile
from app.utils.i18n import DEFAULT_LANGUAGE, detect_language, get_language_info, translate
from app.utils.separator_codes import DEFAULT_SHEETS, MAX_SHEETS, MIN_SHEETS, new_sheet_id, separator_sheets_pdf
from app.utils.tribe_scope import personal_tribe_id
from app.utils.user_scope import get_current_owner_id

router = APIRouter(tags=["Separator sheets"])
DbSession = Annotated[Session, Depends(get_db)]


def _locale(request: Request) -> str:
    language = get_language_info(detect_language(request))
    return language["code"] if language else DEFAULT_LANGUAGE


def _label(db: Session, user_id: str) -> str:
    profile = db.query(UserProfile).filter(UserProfile.user_id == user_id).first()
    name = (profile.display_name or "").strip() if profile is not None else ""
    return name or user_id


ALL_MEMBERS = "*"
MAX_RECIPIENTS = 20


def recipient_choices(db: Session, user_id: str | None) -> list[dict[str, Any]]:
    """Return the people *user_id* may print separator sheets for.

    Everyone may print for themselves and for the whole Tribe (``user_id`` ``"*"``)
    in each shared Tribe they belong to; a Tribe admin may also print for every
    single member. Personal Tribes have only one member and are left out.
    """
    if not user_id or user_id == "anonymous":
        return []
    own = (
        db.query(TribeMembership, Tribe)
        .join(Tribe, Tribe.id == TribeMembership.tribe_id)
        .filter(TribeMembership.user_id == user_id)
        .order_by(Tribe.name.asc())
        .all()
    )
    choices: list[dict[str, Any]] = []
    for membership, tribe in own:
        if tribe.id == personal_tribe_id(user_id, tribe.tenant_id):
            continue
        members = (
            db.query(TribeMembership.user_id, TribeMembership.color)
            .filter(TribeMembership.tribe_id == tribe.id)
            .order_by(TribeMembership.created_at.asc(), TribeMembership.user_id.asc())
            .all()
        )
        scope = {"tribe_id": tribe.id, "tribe_name": tribe.name}
        choices.append({**scope, "user_id": ALL_MEMBERS, "label": "", "colors": [row.color for row in members]})
        for row in members:
            if membership.role == "admin" or row.user_id == user_id:
                choices.append(
                    {**scope, "user_id": row.user_id, "label": _label(db, row.user_id), "colors": [row.color]}
                )
    return choices


@router.get(
    "/separator-sheets.pdf",
    response_class=Response,
    responses={200: {"content": {"application/pdf": {}}, "description": "Printable separator sheets"}},
)
@require_login
async def separator_sheets(
    request: Request,
    db: DbSession,
    count: Annotated[int, Query(ge=MIN_SHEETS, le=MAX_SHEETS)] = DEFAULT_SHEETS,
    recipient: Annotated[
        list[Annotated[str, Field(max_length=255)]] | None,
        Query(description="Values from the recipient list, all of one Tribe"),
    ] = None,
) -> Response:
    """Return a PDF with *count* separator sheets, one per page, each with its own QR code.

    Without *recipient* the sheets only separate documents. With one or more
    *recipient* values (``<tribe_id>:<user_id>``, or ``<tribe_id>:*`` for everyone
    in the Tribe) the sheet ids are stored, so each document behind a sheet also
    goes to those people's own destinations. The codes never carry personal data.
    """
    locale = _locale(request)
    footer = translate("separator_sheets.sheet_footer", locale)
    sheet_ids: list[str] | None = None
    recipient_line: str | None = None
    colors: list[str] = []
    wanted = [value for value in dict.fromkeys(recipient or []) if value]
    if len(wanted) > MAX_RECIPIENTS:
        raise HTTPException(400, translate("separator_sheets.recipient_too_many", locale, max=MAX_RECIPIENTS))
    if wanted:
        caller = get_current_owner_id(request)
        allowed = {f"{c['tribe_id']}:{c['user_id']}": c for c in await run_in_threadpool(recipient_choices, db, caller)}
        chosen = [allowed.get(value) for value in wanted]
        tribes = {c["tribe_id"] for c in chosen if c is not None}
        if caller is None or any(c is None for c in chosen) or len(tribes) != 1:
            raise HTTPException(403, translate("separator_sheets.recipient_forbidden", locale))
        tribe_id = tribes.pop()
        tribe = db.get(Tribe, tribe_id)
        everyone = any(c["user_id"] == ALL_MEMBERS for c in chosen if c is not None)
        people = [c["user_id"] for c in chosen if c is not None and c["user_id"] != ALL_MEMBERS]
        if everyone:
            audience, people = "tribe", []
            colors = next(c["colors"] for c in chosen if c is not None and c["user_id"] == ALL_MEMBERS)
            recipient_line = translate(
                "separator_sheets.sheet_for_tribe", locale, name=tribe.name if tribe is not None else ""
            )
        else:
            audience = "person"
            colors = [color for c in chosen if c is not None for color in c["colors"]]
            names = ", ".join(c["label"] for c in chosen if c is not None)
            recipient_line = translate("separator_sheets.sheet_for", locale, name=names)
        sheet_ids = [new_sheet_id() for _ in range(count)]
        for sheet_id in sheet_ids:
            db.add(
                SeparatorSheet(
                    id=sheet_id,
                    tenant_id=tribe.tenant_id if tribe is not None else "",
                    tribe_id=tribe_id,
                    recipient_id=people[0] if people else caller,
                    audience=audience,
                    recipient_ids=json.dumps(people) if people else None,
                    created_by=caller,
                )
            )
        db.commit()
    pdf = await run_in_threadpool(
        separator_sheets_pdf,
        count,
        footer=footer,
        recipient_line=recipient_line,
        sheet_ids=sheet_ids,
        colors=colors,
    )
    return Response(
        content=pdf,
        media_type="application/pdf",
        headers={
            "Content-Disposition": 'attachment; filename="trennblaetter.pdf"',
            "Cache-Control": "no-store",
        },
    )
