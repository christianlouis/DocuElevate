"""Settings of the new interface: what applies right now, how post comes in and where it goes (#1859, #1860).

The pages say what is set and lead to the classic page that changes it.
"""

from datetime import datetime, timezone
from typing import Any

from fastapi import Request
from fastapi.responses import Response
from sqlalchemy import or_
from sqlalchemy.orm import Session

from app.api.separator_sheets import recipient_choices
from app.config import settings
from app.models import FileRecord, PrivacyRuleModel, SharedLink, UserProfile
from app.services import inbound_addresses, own_dates, tips
from app.utils.ai_consent import ai_enabled_for_owner
from app.utils.features import feature_enabled
from app.utils.file_queries import STATUS_DELIVERY_INCOMPLETE, apply_status_filter
from app.utils.notification_plan import mail_address, plan_of, round_hour
from app.utils.post_routes import SCAN_APPS_PATH, destinations, last_file_name, sources, stops
from app.utils.start_page import own_files
from app.utils.topic_folders import user_topics
from app.utils.tribe_people import tribe_people
from app.utils.user_scope import get_current_owner_id
from app.views.account_nav import build_account_area_nav
from app.views.base import render_next_page
from app.views.scanner_setup import SCANNER_GUIDE_PATH

POST_IN_PATH = "/account/post-in"
POST_OUT_PATH = "/account/post-out"

#: Sections of the account area that have a line of their own on the settings page or on the pages below it.
SHOWN = {
    "profile",
    "privacy",
    "separator_sheets",
    "notifications",
    "shared_links",
    "mail_address",
    "tribes",
    "topic_folders",
}


def _active_links(db: Session, owner_id: str) -> int:
    """Return how many shared links of *owner_id* open right now."""
    return (
        db.query(SharedLink.id)
        .filter(
            SharedLink.owner_id == owner_id,
            SharedLink.is_active.is_(True),
            or_(SharedLink.expires_at.is_(None), SharedLink.expires_at > datetime.now(timezone.utc)),
            or_(SharedLink.max_views.is_(None), SharedLink.view_count < SharedLink.max_views),
        )
        .count()
    )


def _settings_context(db: Session, request: Request) -> dict[str, Any]:
    owner_id = get_current_owner_id(request)
    people = tribe_people(db, owner_id)
    context: dict[str, Any] = {
        "me": people[0],
        "tips_off": not tips.are_on(db, own_dates.account(owner_id)),
        "stops": stops(db, people),
        "sources": sources(db, owner_id),
        "destinations": destinations(db, owner_id),
        "ai_allowed": ai_enabled_for_owner(owner_id, db),
        "account": None,
        "rest": [item for group in build_account_area_nav() for item in group["items"] if item["key"] not in SHOWN],
        "in_path": POST_IN_PATH,
        "out_path": POST_OUT_PATH,
    }
    if owner_id:
        plan = plan_of(db, owner_id)
        profile = db.query(UserProfile).filter(UserProfile.user_id == owner_id).first()
        context["account"] = {
            "address": mail_address(db, owner_id),
            "mail_hour": round_hour(plan) if plan.digest_enabled and settings.email_host else None,
            "push": bool(plan.push_enabled),
            "scheme": getattr(profile, "preferred_theme", None) or settings.ui_default_color_scheme,
            "privacy_rules": db.query(PrivacyRuleModel.id).filter_by(owner_id=owner_id, enabled=True).count(),
            "links": _active_links(db, owner_id) if feature_enabled("sharing") else None,
            "sheets_for": sum(1 for one in recipient_choices(db, owner_id) if one["user_id"] != "*"),
        }
    return context


def _in_context(db: Session, request: Request) -> dict[str, Any]:
    owner_id = get_current_owner_id(request)
    people = tribe_people(db, owner_id)
    found = sources(db, owner_id)
    return {
        "me": people[0],
        "sources": found,
        "address_offered": inbound_addresses.available() and not any(one.kind == "address" for one in found),
        "scanner_path": SCANNER_GUIDE_PATH,
        "scan_apps_path": SCAN_APPS_PATH if settings.scan_app_intake_enabled else None,
    }


def _out_context(db: Session, request: Request) -> dict[str, Any]:
    owner_id = get_current_owner_id(request)
    people = tribe_people(db, owner_id)
    return {
        "me": people[0],
        "stops": stops(db, people),
        "destinations": destinations(db, owner_id),
        "undelivered": apply_status_filter(
            own_files(db.query(FileRecord.id), request, owner_id), db, STATUS_DELIVERY_INCOMPLETE
        ).count(),
        "topics": user_topics(db, owner_id),
        "file_name": last_file_name(db, owner_id),
    }


def settings_page(request: Request, db: Session) -> Response | None:
    """Return the settings, or ``None`` when this request gets the classic account area."""
    return render_next_page(request, "settings_home.html", lambda: _settings_context(db, request), db)


def post_in_page(request: Request, db: Session) -> Response | None:
    """Return how post comes in, or ``None`` when this request gets the classic page."""
    return render_next_page(request, "post_in.html", lambda: _in_context(db, request), db)


def post_out_page(request: Request, db: Session) -> Response | None:
    """Return where post goes, or ``None`` when this request gets the classic page."""
    return render_next_page(request, "post_out.html", lambda: _out_context(db, request), db)
