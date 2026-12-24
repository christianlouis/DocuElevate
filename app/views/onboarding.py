"""View route for the user onboarding wizard."""

import json
import logging
import re
import unicodedata
from typing import Any

from fastapi import Depends, Request
from sqlalchemy.orm import Session

from app.api.local_auth import CURRENT_PRIVACY_VERSION, CURRENT_TERMS_VERSION
from app.api.onboarding import consent_recorded, get_onboarding_status
from app.config import Settings
from app.config import settings as _settings
from app.models import IntegrationType, Tribe, UserImapAccount, UserIntegration, UserProfile
from app.services import inbound_addresses, trial_journey
from app.services.bootstrap_admin import needs_own_admin_account
from app.services.document_places import places_for
from app.services.tribe_invitations import tribe_joined_as_guest
from app.utils.ai_provider import is_ai_provider_configured
from app.utils.branding import brand_for_request
from app.utils.config_validator.providers import get_provider_status
from app.utils.features import feature_availability, home_mode, legal_pages_enabled
from app.utils.i18n import translate
from app.utils.subscription import TIER_DEFAULTS, get_all_tiers
from app.utils.user_ai import BYOK_PROVIDERS, model_choices
from app.utils.user_scope import get_current_owner_id
from app.views.base import APIRouter, get_db, render_next_page, require_login, templates

logger = logging.getLogger(__name__)
router = APIRouter()

# ---------------------------------------------------------------------------
# Destination helper
# ---------------------------------------------------------------------------

_DESTINATION_META: list[dict] = [
    {"id": "dropbox", "name": "Dropbox", "icon": "fab fa-dropbox"},
    {"id": "gdrive", "name": "Google Drive", "icon": "fab fa-google-drive"},
    {"id": "onedrive", "name": "OneDrive", "icon": "fab fa-microsoft"},
    {"id": "s3", "name": "Amazon S3", "icon": "fab fa-aws"},
    {"id": "nextcloud", "name": "Nextcloud", "icon": "fas fa-cloud"},
    {"id": "webdav", "name": "WebDAV", "icon": "fas fa-server"},
    {"id": "sftp", "name": "SFTP", "icon": "fas fa-terminal"},
    {"id": "ftp", "name": "FTP", "icon": "fas fa-server"},
    {"id": "icloud", "name": "iCloud Drive", "icon": "fab fa-apple"},
]


def _prepare_onboarding_tiers(tiers: list[dict]) -> list[dict]:
    """Mark stock plan copy as localizable without hiding DB customizations."""
    prepared: list[dict] = []
    for tier in tiers:
        item = dict(tier)
        default = TIER_DEFAULTS.get(str(item.get("id")), {})
        for field in ("name", "tagline"):
            key = f"onboarding.tier_{item.get('id')}_{field}"
            # Without a translation the page would show the key itself.
            item[f"localize_{field}"] = item.get(field, "") == default.get(field, "") and translate(key, "en") != key
        prepared.append(item)
    return prepared


def _get_configured_destinations(cfg: Settings) -> list[dict]:
    """Return which storage providers are fully configured in the current settings.

    Each entry is a dict with ``id``, ``name``, and ``icon`` keys.

    Args:
        cfg: The application settings object (``app.config.settings``).

    Returns:
        A list of destination dicts for providers that have the required
        credentials set.
    """
    checks: dict[str, bool] = {
        "dropbox": bool(cfg.dropbox_refresh_token and cfg.dropbox_app_key),
        "gdrive": bool(cfg.google_drive_credentials_json or cfg.google_drive_refresh_token),
        "onedrive": bool(cfg.onedrive_refresh_token and cfg.onedrive_client_id),
        "s3": bool(cfg.aws_access_key_id and cfg.s3_bucket_name),
        "nextcloud": bool(cfg.nextcloud_upload_url and cfg.nextcloud_username),
        "webdav": bool(cfg.webdav_url and cfg.webdav_username),
        "sftp": bool(cfg.sftp_host and cfg.sftp_username),
        "ftp": bool(cfg.ftp_host and cfg.ftp_username),
        "icloud": bool(cfg.icloud_username and cfg.icloud_password),
    }
    return [meta for meta in _DESTINATION_META if checks.get(meta["id"], False)]


def _completed_topics(profile: UserProfile | None) -> set[str]:
    """Return the wizard topics the account has completed."""
    return _journey_topics(profile, "completed")


def _journey_topics(profile: UserProfile | None, state: str) -> set[str]:
    """Return the wizard topics saved as ``completed`` or ``skipped``."""
    try:
        journey = json.loads(str(profile.onboarding_journey_state or "{}")) if profile else {}
    except ValueError:
        return set()
    topics = journey.get(state) if isinstance(journey, dict) else None
    return {str(topic) for topic in topics} if isinstance(topics, list) else set()


def _home_context(request: Request, user: dict, profile: UserProfile | None, needs_account: bool) -> dict[str, Any]:
    """Build the short wizard at home: own admin account, AI, scanner or folder, first document (#1723).

    Only an administrator sets up AI for everyone. The account step stays visible as done after the
    start password was replaced, so the count does not change on the way.
    """
    steps = ["intake", "document"]
    if user.get("is_admin"):
        steps.insert(0, "ai")
    account_done = "account" in _completed_topics(profile)
    if needs_account or account_done:
        steps.insert(0, "account")
    if needs_account:
        start = 1
    else:
        saved = int(profile.onboarding_current_step or 1) if profile else 1
        start = max(2 if account_done else 1, min(len(steps), saved))
    choices = model_choices()
    return {
        "request": request,
        "user": user,
        "steps": steps,
        "start_step": start,
        "skipped_steps": sorted(_journey_topics(profile, "skipped") & set(steps)),
        "first_step": 2 if account_done and not needs_account else 1,
        "ai_configured": is_ai_provider_configured(),
        "ai_providers": [
            {"id": provider, "label": BYOK_PROVIDERS[provider], "models": models}
            for provider, models in choices.items()
        ],
        "office_conversion": feature_availability().office_conversion,
    }


def _own_mail_addresses(db: Session, owner_id: str) -> list[str]:
    """Return the mailboxes DocuElevate reads for this person (only names that are mail addresses)."""
    names = [
        row[0]
        for row in db.query(UserImapAccount.username)
        .filter(UserImapAccount.owner_id == owner_id, UserImapAccount.is_active.is_(True))
        .all()
    ]
    for (config,) in db.query(UserIntegration.config).filter(
        UserIntegration.owner_id == owner_id,
        UserIntegration.integration_type == IntegrationType.IMAP,
        UserIntegration.is_active.is_(True),
    ):
        try:
            parsed = json.loads(str(config or "{}"))
        except ValueError:
            continue
        if isinstance(parsed, dict):
            names.append(parsed.get("username"))
    return sorted({str(name) for name in names if name and "@" in str(name)})


def _member_context(request: Request, db: Session, owner_id: str, profile: UserProfile | None, tribe: Tribe) -> dict:
    """Build the welcome page of someone who was invited into *tribe* (#1597)."""
    name = str(profile.display_name or "") if profile else ""
    return {
        "request": request,
        "greeting_name": "" if "@" in name else name,
        "tribe_name": tribe.name,
        "mail_addresses": _own_mail_addresses(db, owner_id),
        "places": places_for(db, owner_id),
        "terms_version": CURRENT_TERMS_VERSION,
        "privacy_version": CURRENT_PRIVACY_VERSION,
    }


def _trial_offers(db: Session, owner_id: str | None, name: str, connected: set[str]) -> dict[str, Any]:
    """Return the storages with a one-click sign-in and what the page needs for an own mail address."""
    addresses = []
    if owner_id and inbound_addresses.available():
        addresses = [
            inbound_addresses.full_address(str(one.local_part))
            for one in inbound_addresses.manageable(db, owner_id)
            if one.tribe_id is None
        ]
    return {
        "offered_storages": [one for one in trial_journey.offered_storages() if one["type"] not in connected],
        "mail_available": inbound_addresses.available(),
        "mail_address": addresses[0] if addresses else "",
        "mail_name": _mail_name(name),
    }


def _mail_name(name: str) -> str:
    """Return *name* in the form that ``inbound_addresses.clean_name`` accepts."""
    plain = unicodedata.normalize("NFKD", name.split("@", maxsplit=1)[0]).encode("ascii", "ignore").decode().lower()
    words = re.sub(r"[^a-z0-9]+", "-", plain).strip("-")[: inbound_addresses.MAX_NAME].strip("-")
    return words if len(words) >= inbound_addresses.MIN_NAME else "post"


def _first_steps(request: Request, db: Session, user: dict, profile: UserProfile | None) -> dict[str, Any]:
    """Build the short first setup of the new interface (#1863).

    The steps keep the numbers of the classic wizard, so a person can change the interface half way. Left out are its
    welcome (1), how documents are processed (4) and automation (7): nothing is decided there.

    An account that starts with a trial (#1507) gets four steps: its Tribe, the plan, one storage, the first document.
    """
    owner_id = get_current_owner_id(request)
    status = get_onboarding_status(request, db)
    saved = status["profile"] or {}
    journey = saved.get("onboarding_journey") or {}
    tribe = next(
        (
            space["name"]
            for space in status["spaces"]
            if space["tribe_id"] == journey.get("selected_tribe_id") and not space["is_personal"]
        ),
        "",
    )
    complimentary = bool(profile and profile.is_complimentary)
    trial = None if complimentary else trial_journey.trial_of(db, owner_id)
    steps = [2, 3, 6, 8] if trial else [2, 5, 6, 8] if complimentary else [2, 3, 5, 6, 8]
    tiers = [] if complimentary else _prepare_onboarding_tiers(get_all_tiers(db))
    if trial and tribe:
        # A Tribe that is about to invite people needs more than one place.
        tiers = [one for one in tiers if one.get("max_seats") != 1 or one["id"] == trial.plan_id]
    active = (
        db.query(UserIntegration)
        .filter(UserIntegration.owner_id == owner_id, UserIntegration.is_active.is_(True))
        .order_by(UserIntegration.name)
        .all()
    )
    connected = {str(row.integration_type) for row in active if row.direction == "DESTINATION"}
    return {
        "steps": steps,
        "start_step": next((step for step in steps if step >= status["step"]), steps[-1]),
        "name": saved.get("display_name") or user.get("name") or "",
        "contact_email": saved.get("contact_email") or user.get("email") or "",
        "tribe": tribe,
        "tiers": tiers,
        "tier": trial.plan_id if trial else saved.get("subscription_tier") or "free",
        "trial_ends_at": trial.trial_ends_at if trial else None,
        "in_trial": trial is not None,
        "ask_consent": legal_pages_enabled() and not consent_recorded(profile),
        "yearly": saved.get("subscription_billing_cycle") == "yearly",
        "sources": [row.name for row in active if row.direction == "SOURCE"],
        "storages": [row.name for row in active if row.direction == "DESTINATION"],
        **(_trial_offers(db, owner_id, str(saved.get("display_name") or ""), connected) if trial else {}),
        "terms_version": CURRENT_TERMS_VERSION,
        "privacy_version": CURRENT_PRIVACY_VERSION,
    }


# ---------------------------------------------------------------------------
# Route
# ---------------------------------------------------------------------------


@router.get("/onboarding", include_in_schema=False)
@require_login
async def onboarding_page(request: Request, db: Session = Depends(get_db)):
    """Render the multi-step onboarding wizard, or a short welcome for someone who was invited into a Tribe.

    Redirects to ``/upload`` when the user has already completed onboarding.
    """
    user = request.session.get("user") or {}
    needs_account = needs_own_admin_account(db, user)
    user_id = user.get("sub") or user.get("preferred_username") or user.get("email") or user.get("id")
    profile = None

    if user_id:
        profile = db.query(UserProfile).filter(UserProfile.user_id == user_id).first()
        if profile and profile.onboarding_completed and not needs_account:
            from starlette.responses import RedirectResponse

            return RedirectResponse(url="/upload", status_code=302)

    invited_to = tribe_joined_as_guest(db, user_id) if not needs_account else None
    if invited_to is not None:
        return templates.TemplateResponse(
            "onboarding_member.html", _member_context(request, db, user_id, profile, invited_to)
        )

    if home_mode():
        return templates.TemplateResponse("onboarding_home.html", _home_context(request, user, profile, needs_account))

    page = render_next_page(request, "first_steps.html", lambda: _first_steps(request, db, user, profile), db)
    if page is not None:
        return page

    user_integrations: list[UserIntegration] = []
    if user_id:
        user_integrations = (
            db.query(UserIntegration)
            .filter(UserIntegration.owner_id == user_id, UserIntegration.is_active.is_(True))
            .order_by(UserIntegration.direction, UserIntegration.name)
            .all()
        )
    # Per-user integrations are the normal multi-user path.  Global settings
    # remain visible only as legacy instance capabilities during migration.
    configured_destinations = [
        {
            "id": integration.integration_type.lower(),
            "name": integration.name,
            "icon": "fas fa-cloud",
        }
        for integration in user_integrations
        if integration.direction == "DESTINATION"
    ]
    legacy_destinations = _get_configured_destinations(_settings)
    tiers = _prepare_onboarding_tiers(get_all_tiers(db))
    ai_configured = bool(get_provider_status()["AI Provider"]["configured"])
    deployment_label = _settings.deployment_label.strip()
    instance_label = brand_for_request(request).name
    if deployment_label:
        instance_label = f"{instance_label} {deployment_label}"

    return templates.TemplateResponse(
        "onboarding.html",
        {
            "request": request,
            "user": user,
            "configured_destinations": configured_destinations,
            "configured_destination_ids": [destination["id"] for destination in configured_destinations],
            "configured_destination_labels": {
                destination["id"]: destination["name"] for destination in configured_destinations
            },
            "legacy_destinations": legacy_destinations,
            "integration_sources": [i for i in user_integrations if i.direction == "SOURCE"],
            "integration_destinations": [i for i in user_integrations if i.direction == "DESTINATION"],
            "instance_label": instance_label,
            "suggested_storage_path": _settings.default_storage_path,
            "tiers": tiers,
            "is_complimentary": bool(profile and profile.is_complimentary),
            "is_admin": bool(user.get("is_admin")),
            "ai_configured": ai_configured,
        },
    )
