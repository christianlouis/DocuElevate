"""API endpoints for managing per-user integrations (sources and destinations).

Provides CRUD operations for :class:`~app.models.UserIntegration` records.
Each record represents one ingestion source (e.g. IMAP, Watch Folder) or
storage destination (e.g. S3, Dropbox, Google Drive) configured by a user.

Sensitive credentials are encrypted at rest using Fernet symmetric encryption
(keyed from ``SESSION_SECRET``) via :mod:`app.utils.encryption`.  Credential
values are **never** returned in API responses.

Subscription quota enforcement
------------------------------
On creation, the endpoint checks the user's subscription tier limits:

* **Destinations** — ``max_storage_destinations`` from the plan.
* **Sources (IMAP)** — ``max_mailboxes`` from the plan.

Exceeding the quota returns HTTP 403 with an actionable error message.
"""

import json
import logging
from datetime import datetime as datetime_type
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.auth import get_admin_user
from app.database import get_db
from app.models import IntegrationDirection, IntegrationType, UserIntegration
from app.services import storage_copies, storage_links
from app.services.cloud_folders import CloudFolderError, open_account
from app.services.file_server_connection import FILE_SERVER_TYPES, TARGET_KEYS, check_file_server
from app.services.watch_folder_connection import check_watch_folder
from app.tasks.upload_to_notion import test_notion_connection
from app.utils.agent_sidecar import SIDECAR_CONFIG_KEY, SIDECAR_TYPES
from app.utils.azure_storage import AzureStorageError, check_connection, check_names, parse_access
from app.utils.borrowed_credentials import changed_location_keys, is_borrowed_for, lender_name
from app.utils.dropbox_credentials import resolve_dropbox_oauth_credentials
from app.utils.encryption import decrypt_value, encrypt_value
from app.utils.features import feature_enabled
from app.utils.i18n import detect_language, translate
from app.utils.outgoing_webhook import (
    PayloadError,
    WebhookConfigError,
    clean_config,
    clean_credentials,
    is_tribe_webhook,
)
from app.utils.stack_people import SOURCE_SWITCH
from app.utils.start_page import invalidate_attention_counts
from app.utils.subscription import get_tier, get_user_tier_id, has_unlimited_destinations
from app.utils.user_scope import get_current_owner_id

# Optional Dropbox SDK — imported at module level so tests can patch it cleanly.
try:
    import dropbox as dbx_lib
    from dropbox.exceptions import AuthError as _DropboxAuthError
    from dropbox.exceptions import BadInputError as _DropboxBadInputError
except ImportError:  # pragma: no cover
    dbx_lib = None  # type: ignore[assignment]

    class _DropboxAuthError(Exception):  # type: ignore[no-redef]
        """Stub — only used when the dropbox package is missing."""

    class _DropboxBadInputError(Exception):  # type: ignore[no-redef]
        """Stub — only used when the dropbox package is missing."""


logger = logging.getLogger(__name__)
router = APIRouter(prefix="/integrations", tags=["integrations"])

DbSession = Annotated[Session, Depends(get_db)]

# ---------------------------------------------------------------------------
# Auth helpers
# ---------------------------------------------------------------------------


def _get_owner_id(request: Request) -> str:
    """Return the current user's owner ID, raising 401 if unauthenticated."""
    owner_id = get_current_owner_id(request)
    if owner_id is None:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Not authenticated")
    return owner_id


CurrentOwner = Annotated[str, Depends(_get_owner_id)]

# ---------------------------------------------------------------------------
# Quota helpers
# ---------------------------------------------------------------------------

_FREE_TIER_ID = "free"

# Source types that consume the mailbox quota
_MAILBOX_SOURCE_TYPES = {IntegrationType.IMAP}


def _get_max_destinations(tier: dict[str, Any]) -> int | None:
    """Return the maximum number of storage destinations allowed by *tier*.

    Returns:
        ``None``  — unlimited (paid tiers with ``max_storage_destinations == 0``)
        positive  — the configured limit
    """
    tier_id: str = tier.get("id", _FREE_TIER_ID)
    max_dest: int = tier.get("max_storage_destinations", 0)

    # Free tier: the value itself is the limit (e.g. 1)
    if tier_id == _FREE_TIER_ID:
        return max_dest if max_dest > 0 else 1  # safe default

    # Paid tiers: 0 means unlimited
    if max_dest == 0:
        return None

    return max_dest


def _get_max_sources(tier: dict[str, Any]) -> int | None:
    """Return the maximum number of IMAP source integrations allowed by *tier*.

    Returns:
        ``None``  — unlimited (paid tiers with ``max_mailboxes == 0``)
        ``0``     — no mailboxes allowed (free tier)
        positive  — the configured limit
    """
    tier_id: str = tier.get("id", _FREE_TIER_ID)
    max_mb: int = tier.get("max_mailboxes", 0)

    # Free tier: 0 means "no access" (not "unlimited")
    if tier_id == _FREE_TIER_ID:
        return 0

    # Paid tiers: 0 means unlimited
    if max_mb == 0:
        return None

    return max_mb


def _check_quota(db: Session, owner_id: str, direction: str, integration_type: str) -> None:
    """Raise 403 if the user has reached their integration quota.

    Quota rules:
    * DESTINATION integrations are limited by ``max_storage_destinations``.
    * SOURCE integrations of type IMAP are limited by ``max_mailboxes``.
    * Other SOURCE types (WATCH_FOLDER, WEBHOOK) are not quota-limited yet.
    """
    tier_id = get_user_tier_id(db, owner_id)
    tier = get_tier(tier_id, db)

    if direction == IntegrationDirection.DESTINATION:
        max_dest = None if has_unlimited_destinations(db, owner_id) else _get_max_destinations(tier)
        if max_dest is not None:
            current_count = (
                db.query(UserIntegration)
                .filter(
                    UserIntegration.owner_id == owner_id,
                    UserIntegration.direction == IntegrationDirection.DESTINATION,
                )
                .count()
            )
            if current_count >= max_dest:
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail=(
                        f"You have reached your plan limit of {max_dest} storage destination(s). "
                        "Please remove an existing destination or upgrade your plan."
                    ),
                )

    elif direction == IntegrationDirection.SOURCE and integration_type in _MAILBOX_SOURCE_TYPES:
        max_src = _get_max_sources(tier)

        if max_src == 0:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Your current plan does not include email ingestion. Upgrade to a paid plan to add IMAP sources.",
            )

        if max_src is not None:
            current_count = (
                db.query(UserIntegration)
                .filter(
                    UserIntegration.owner_id == owner_id,
                    UserIntegration.direction == IntegrationDirection.SOURCE,
                    UserIntegration.integration_type.in_(list(_MAILBOX_SOURCE_TYPES)),
                )
                .count()
            )
            if current_count >= max_src:
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail=(
                        f"You have reached your plan limit of {max_src} IMAP source(s). "
                        "Please remove an existing source or upgrade your plan."
                    ),
                )


# ---------------------------------------------------------------------------
# Pydantic schemas
# ---------------------------------------------------------------------------

_VALID_DIRECTIONS = IntegrationDirection.ALL
_VALID_TYPES = IntegrationType.ALL


class IntegrationCreate(BaseModel):
    """Schema for creating a new integration."""

    direction: str = Field(..., description="'SOURCE' or 'DESTINATION'")
    integration_type: str = Field(..., description="Integration type (e.g. 'IMAP', 'S3', 'DROPBOX')")
    name: str = Field(..., min_length=1, max_length=255, description="Human-readable label")
    config: dict[str, Any] | None = Field(default=None, description="Non-sensitive configuration (JSON object)")
    credentials: dict[str, Any] | None = Field(
        default=None, description="Sensitive credentials (JSON object, encrypted at rest)"
    )
    is_active: bool = Field(default=True, description="Whether the integration is active")


class IntegrationUpdate(BaseModel):
    """Schema for updating an existing integration (all fields optional)."""

    name: str | None = Field(default=None, min_length=1, max_length=255)
    config: dict[str, Any] | None = None
    credentials: dict[str, Any] | None = None
    is_active: bool | None = None


class IntegrationTestRequest(BaseModel):
    """Schema for testing an integration connection without saving it."""

    integration_type: str = Field(..., description="Integration type (e.g. 'IMAP', 'S3', 'DROPBOX')")
    integration_id: int | None = Field(default=None, gt=0)
    config: dict[str, Any] | None = Field(default=None, description="Non-sensitive configuration")
    credentials: dict[str, Any] | None = Field(default=None, description="Credentials for the connection test")


# ---------------------------------------------------------------------------
# Validation helpers
# ---------------------------------------------------------------------------


def _validate_direction(direction: str) -> None:
    """Raise 400 if *direction* is not a known value."""
    if direction not in _VALID_DIRECTIONS:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Invalid direction '{direction}'. Must be one of: {sorted(_VALID_DIRECTIONS)}",
        )


def _validate_integration_type(integration_type: str) -> None:
    """Raise 400 if *integration_type* is not a known value."""
    if integration_type not in _VALID_TYPES:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Invalid integration_type '{integration_type}'. Must be one of: {sorted(_VALID_TYPES)}",
        )


def _validate_destination_size_config(
    integration_type: str,
    config: dict[str, Any] | None,
    db: Session | None = None,
    owner_id: str | None = None,
    locale: str | None = None,
) -> None:
    """Validate destination size policy fields before persisting config."""
    if integration_type not in {IntegrationType.EMAIL, IntegrationType.NOTION} or not config:
        return
    can_split = integration_type == IntegrationType.EMAIL or config.get("attach_pdf") is True

    def validate_pdf_options(policy: Any, options: dict[str, Any]) -> None:
        if not can_split and str(policy).lower() == "split":
            raise HTTPException(status_code=400, detail=translate("integrations.size_split_requires_pdf", locale))
        if "shrink_pdf" in options and not isinstance(options["shrink_pdf"], bool):
            raise HTTPException(status_code=400, detail=translate("integrations.size_shrink_boolean", locale))

    policy = config.get("size_policy") or config.get("oversize_policy")
    if policy is not None and str(policy).lower() not in {"stop", "link", "split"}:
        raise HTTPException(status_code=400, detail="size_policy must be stop, link, or split")
    validate_pdf_options(policy, config)
    cap = config.get("max_message_size_bytes")
    if cap is not None and (isinstance(cap, bool) or not isinstance(cap, int) or cap <= 0):
        raise HTTPException(status_code=400, detail="max_message_size_bytes must be a positive integer")
    overrides = config.get("size_policy_overrides")
    if overrides is not None and not isinstance(overrides, dict):
        raise HTTPException(status_code=400, detail="size_policy_overrides must be an object")
    if overrides is not None:
        for source_key, value in overrides.items():
            if not isinstance(source_key, str) or not source_key.isdigit():
                raise HTTPException(status_code=400, detail="size_policy_overrides keys must be source integration IDs")
            selected = value.get("size_policy") if isinstance(value, dict) else value
            if str(selected).lower() not in {"stop", "link", "split"}:
                raise HTTPException(status_code=400, detail="size_policy_overrides contains an invalid policy")
            validate_pdf_options(selected, value if isinstance(value, dict) else {})
            if isinstance(value, dict) and "optimize_pdf" in value and not isinstance(value["optimize_pdf"], bool):
                raise HTTPException(status_code=400, detail="size_policy_overrides.optimize_pdf must be boolean")
            if db is not None and owner_id is not None:
                source = (
                    db.query(UserIntegration)
                    .filter(
                        UserIntegration.id == int(source_key),
                        UserIntegration.owner_id == owner_id,
                        UserIntegration.direction == IntegrationDirection.SOURCE,
                    )
                    .first()
                )
                if source is None:
                    raise HTTPException(
                        status_code=400, detail="size_policy_overrides references an unknown source integration"
                    )
    if "lossless_optimize" in config and not isinstance(config["lossless_optimize"], bool):
        raise HTTPException(status_code=400, detail="lossless_optimize must be boolean")
    if "optimize_pdf" in config and not isinstance(config["optimize_pdf"], bool):
        raise HTTPException(status_code=400, detail="optimize_pdf must be boolean")


def _refuse_mail_address(integration: UserIntegration) -> None:
    """Own mail addresses (#1557) are changed and removed on their own page, which also handles the waiting mails."""
    if integration.integration_type == IntegrationType.MAIL_ADDRESS:
        raise HTTPException(status_code=409, detail="Change this mail address under /account/mail-address")


def _validate_ai_processing_config(
    config: dict[str, Any] | None, db: Session | None = None, owner_id: str | None = None
) -> None:
    """Validate the per-source AI switch and the source scope.

    ``"ai_processing": false`` = never send to AI. ``"ai_training": false`` = several people use this
    source, so its files use the AI key without training (#1555). ``"address_to_tribe": true`` = a letter that
    names one member of the owner's Tribe goes to that member (#1142). ``"scope": "tribe"`` with a
    ``tribe_id`` makes the source a shared intake of that Tribe (#1431); only an
    administrator of that Tribe may bind a source to it, so no one can attach a
    source to a Tribe they do not run.
    """
    if not config:
        return
    if "ai_processing" in config and not isinstance(config["ai_processing"], bool):
        raise HTTPException(status_code=400, detail="ai_processing must be boolean")
    if "ai_training" in config and not isinstance(config["ai_training"], bool):
        raise HTTPException(status_code=400, detail="ai_training must be boolean")
    if SOURCE_SWITCH in config and not isinstance(config[SOURCE_SWITCH], bool):
        raise HTTPException(status_code=400, detail="address_to_tribe must be boolean")
    scope = config.get("scope", "user")
    if scope not in {"user", "tribe"}:
        raise HTTPException(status_code=400, detail="scope must be user or tribe")
    if scope == "user":
        if config.get("tribe_id") is not None:
            raise HTTPException(status_code=400, detail="tribe_id is only allowed for tribe sources")
        return
    tribe_id = config.get("tribe_id")
    if not isinstance(tribe_id, str) or not tribe_id:
        raise HTTPException(status_code=400, detail="tribe sources need a tribe_id")
    if db is None or owner_id is None:
        raise HTTPException(status_code=400, detail="tribe sources cannot be validated")
    from app.models import TribeMembership

    membership = (
        db.query(TribeMembership)
        .filter(TribeMembership.tribe_id == tribe_id, TribeMembership.user_id == owner_id)
        .first()
    )
    if membership is None or membership.role != "admin":
        raise HTTPException(status_code=403, detail="Only an administrator of that Tribe can add a Tribe source")


# ---------------------------------------------------------------------------
# Serialisation helpers
# ---------------------------------------------------------------------------


def _validate_folder_template(
    direction: str, integration_type: str, config: dict[str, Any] | None, locale: str | None
) -> None:
    """Refuse a destination folder with an unknown placeholder on save, never at upload time (#1599)."""
    from app.utils.folder_template import FOLDER_KEYS, FolderTemplateError, validate_folder_template

    key = FOLDER_KEYS.get(str(integration_type).upper())
    if direction != IntegrationDirection.DESTINATION or not key or not config:
        return
    try:
        validate_folder_template(config.get(key))
    except FolderTemplateError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=translate(
                "integrations.folder_template_unknown",
                locale,
                names=", ".join(exc.unknown),
                allowed="{Eingangsjahr}, {Dokumentjahr}, {Monat}, {Bereich}",
            ),
        ) from exc


def _with_tribe_consent(
    direction: str, config: dict[str, Any] | None, locale: str | None, previous: dict[str, Any] | None = None
) -> dict[str, Any] | None:
    """Return *config* with the owner's answer whether documents from the Tribe may arrive here (#1146).

    A new destination says no until the owner says yes. An update that leaves the answer out keeps the stored
    one, so an older client cannot open a destination by accident.
    """
    from app.utils.destination_rules import TRIBE_KEY

    if direction != IntegrationDirection.DESTINATION:
        if config and TRIBE_KEY in config:
            return {key: value for key, value in config.items() if key != TRIBE_KEY}
        return config
    answer = (config or {}).get(TRIBE_KEY)
    if answer is not None and not isinstance(answer, bool):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail=translate("integrations.tribe_consent_invalid", locale)
        )
    result = {key: value for key, value in (config or {}).items() if key != TRIBE_KEY}
    if answer is None:
        answer = False if previous is None else previous.get(TRIBE_KEY)
    if answer is not None:
        result[TRIBE_KEY] = answer
    return result


def _checked_document_rule(direction: str, config: dict[str, Any] | None, locale: str | None) -> dict[str, Any] | None:
    """Return *config* with checked limits for document kinds and levels (#1605); empty ones are dropped."""
    from app.utils.destination_rules import LEVEL_KEY, LEVEL_LIMITS, RULE_KEY, DocumentRuleError, clean_rule

    if not config or not {RULE_KEY, LEVEL_KEY} & set(config):
        return config
    result = dict(config)
    raw, limit = result.pop(RULE_KEY, None), result.pop(LEVEL_KEY, None)
    if raw is None and limit in (None, ""):
        return result
    if direction != IntegrationDirection.DESTINATION:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail=translate("integrations.rule_destination_only", locale)
        )
    if limit not in (None, ""):
        if limit not in LEVEL_LIMITS:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST, detail=translate("integrations.rule_level_invalid", locale)
            )
        result[LEVEL_KEY] = limit
    if raw is None:
        return result
    try:
        rule = clean_rule(raw)
    except DocumentRuleError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail=translate("integrations.rule_invalid", locale)
        ) from exc
    if rule:
        result[RULE_KEY] = rule
    return result


def _checked_notes(
    direction: str,
    integration_type: str,
    config: dict[str, Any] | None,
    locale: str | None,
    previous: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Return *config* with checked settings for notes (#1775); switched-off notes are dropped.

    The day from which documents count is kept from *previous*, so that saving the form never widens it.
    The language is the one of the page on which notes were switched on.
    """
    from app.utils.agent_notes import NOTES_KEY, NotesConfigError, clean_notes, notes_config

    if not config or NOTES_KEY not in config:
        return config
    result = dict(config)
    raw = result.pop(NOTES_KEY)
    before = notes_config(previous)
    if isinstance(raw, dict):
        raw = {
            **raw,
            "since": before.since.isoformat() if before else None,
            "language": (before.language if before else None) or locale,
        }
    try:
        notes = clean_notes(raw)
    except NotesConfigError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail=translate("integrations.notes_invalid", locale)
        ) from exc
    if notes is None:
        return result
    if direction != IntegrationDirection.DESTINATION or integration_type not in SIDECAR_TYPES:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail=translate("integrations.notes_folder_only", locale)
        )
    result[NOTES_KEY] = notes
    return result


def _checked_projects(
    db: Session, owner_id: str, direction: str, config: dict[str, Any] | None, locale: str | None
) -> dict[str, Any] | None:
    """Return *config* with checked projects (#1564); without any the destination takes part in the normal filing."""
    from app.utils.agent_notes import NOTES_KEY
    from app.utils.project_delivery import PROJECTS_KEY, ProjectDestinationError, clean_project_ids

    if not config or PROJECTS_KEY not in config:
        return config
    result = dict(config)
    try:
        ids = clean_project_ids(db, owner_id, result.pop(PROJECTS_KEY))
    except ProjectDestinationError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail=translate("integrations.projects_invalid", locale)
        ) from exc
    if ids is None:
        return result
    if direction != IntegrationDirection.DESTINATION or NOTES_KEY in result:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail=translate("integrations.projects_no_notes", locale)
        )
    result[PROJECTS_KEY] = ids
    return result


def _validate_mail_destination(integration_type: str, config: dict[str, Any] | None) -> None:
    """Refuse an unusable recipient address and, for a receipt inbox (#1649), an unusable name pattern."""
    from app.utils.receipt_inbox import (
        PATTERN_KEY,
        PROGRAM_KEY,
        is_receipt_inbox,
        valid_program,
        valid_recipient,
        validate_pattern,
    )

    if integration_type != IntegrationType.EMAIL or not config:
        return
    recipient = config.get("recipient")
    if (recipient or is_receipt_inbox(config)) and not valid_recipient(recipient):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Enter one valid recipient address")
    if not valid_program(config.get(PROGRAM_KEY)):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Unknown receipt_program")
    if is_receipt_inbox(config) and config.get(PATTERN_KEY) is not None:
        error = validate_pattern(config.get(PATTERN_KEY))
        if error:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=error)


def _validate_integration_hosts(integration_type: str, config: dict[str, Any] | None) -> None:
    """Reject configs that point at private or internal hosts (SSRF protection at save time)."""
    from app.utils.network import find_blocked_integration_host

    blocked = find_blocked_integration_host(integration_type, config)
    if blocked:
        logger.warning("SSRF blocked: %s integration config points at private host %s", integration_type, blocked)
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=(
                "The configured host points to a private or internal network and is not allowed. "
                "An administrator can permit it with INTEGRATION_ALLOWED_PRIVATE_HOSTS."
            ),
        )


def _validate_azure_storage(
    integration_type: str, config: dict[str, Any] | None, credentials: dict[str, Any] | None, locale: str | None
) -> None:
    """Refuse names and access data that cannot belong to an Azure storage account."""
    if integration_type != IntegrationType.AZURE_STORAGE:
        return
    try:
        if config is not None:
            check_names(config)
        if credentials and credentials.get("access_key"):
            parse_access(credentials["access_key"])
    except AzureStorageError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=translate(f"azure_storage.error_{exc.code}", locale),
        ) from exc


def _test_azure_storage(
    config: dict[str, Any] | None, credentials: dict[str, Any] | None, locale: str | None
) -> dict[str, Any]:
    """Ask Azure whether the access works. Nothing is written."""
    try:
        outcome = check_connection(config, credentials)
    except AzureStorageError as exc:
        logger.info("Azure Storage test failed: %s", exc)
        return {"success": False, "message": translate(f"azure_storage.error_{exc.code}", locale)}
    return {"success": True, "message": translate(f"azure_storage.test_{outcome}", locale)}


def _test_box(db: Session, integration: UserIntegration, locale: str | None) -> dict[str, Any]:
    """Sign in to Box with the stored grant and look at the top folder."""
    try:
        open_account(db, integration, {}, _decode_credentials(integration.credentials) or {}).children("")
    except CloudFolderError as exc:
        return {"success": False, "message": translate(f"folder_picker.error_{exc.code}", locale, provider="Box")}
    return {"success": True, "message": translate("integrations.box_test_ok", locale)}


def webhook_error(exc: WebhookConfigError, locale: str | None) -> HTTPException:
    """Return the 400 answer for settings of a webhook destination that cannot be stored (#1558)."""
    return HTTPException(
        status_code=status.HTTP_400_BAD_REQUEST,
        detail=translate(f"outgoing_webhook.error_{exc.key}", locale, **exc.params),
    )


def _checked_webhook(
    direction: str,
    config: dict[str, Any] | None,
    credentials: dict[str, Any] | None,
    locale: str | None,
    stored: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Return config and secrets of a webhook destination, ready to store.

    The names of the headers go into the config, so that the form can show them; their values never come back.
    """
    if direction != IntegrationDirection.DESTINATION:
        raise webhook_error(WebhookConfigError("choice", field="direction"), locale)
    try:
        cleaned = clean_config(config)
        secrets = clean_credentials(credentials, stored)
        if is_tribe_webhook(cleaned) and cleaned.get("project_ids"):
            raise WebhookConfigError("tribe_projects")
        if cleaned["file_mode"] == "link" and not feature_enabled("sharing"):
            raise WebhookConfigError("link_off")
    except WebhookConfigError as exc:
        raise webhook_error(exc, locale) from exc
    cleaned["header_names"] = list(secrets["headers"])
    return cleaned, secrets


def _test_webhook(
    db: Session,
    config: dict[str, Any],
    credentials: dict[str, Any],
    locale: str | None,
    integration: UserIntegration | None = None,
) -> dict[str, Any]:
    """Send the sample document to a webhook and describe the answer in the reader's language."""
    from app.services.outgoing_webhook import send_test

    try:
        result = send_test(config, credentials, db, integration)
    except PayloadError as exc:
        reason = str(exc)
        return {"success": False, "message": translate("outgoing_webhook.error_template_fill", locale, reason=reason)}
    if result["success"]:
        result["message"] = translate("outgoing_webhook.test_ok", locale, status=result["status"])
    elif result["status"]:
        result["message"] = translate("outgoing_webhook.test_refused", locale, status=result["status"])
    else:
        result["message"] = translate("outgoing_webhook.test_unreachable", locale)
    return result


def _test_unsaved_webhook(request: Request, body: IntegrationTestRequest, db: Session, owner_id: str) -> dict[str, Any]:
    """Test the webhook in the form. Stored secrets are used only for the address they were saved for."""
    locale = detect_language(request)
    stored: dict[str, Any] = {}
    if body.integration_id is not None:
        saved = (
            db.query(UserIntegration)
            .filter(
                UserIntegration.id == body.integration_id,
                UserIntegration.owner_id == owner_id,
                UserIntegration.integration_type == IntegrationType.OUTGOING_WEBHOOK,
            )
            .first()
        )
        if not saved:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Integration not found")
        if is_borrowed_for(db, saved, owner_id):
            raise HTTPException(status_code=403, detail=translate("integrations.borrowed_locked", locale))
        if json.loads(str(saved.config or "{}")).get("url") != (body.config or {}).get("url"):
            message = translate("integrations.watch_test_save_first", locale)
            return {"success": False, "code": "save_first", "message": message}
        stored = _decode_credentials(saved.credentials) or {}
    config, secrets = _checked_webhook(IntegrationDirection.DESTINATION, body.config, body.credentials, locale, stored)
    return _test_webhook(db, config, secrets, locale)


def _to_response(
    integration: UserIntegration, db: Session | None = None, caller_id: str | None = None
) -> dict[str, Any]:
    """Serialise a :class:`UserIntegration` row to a response dict.

    Credentials are **never** included; only a boolean flag indicating
    whether credentials have been configured is returned. With *db* and *caller_id*, ``credentials_borrowed``
    says whether the caller uses someone else's account here and may not redirect it (#1596).
    """
    borrowed = bool(db is not None and is_borrowed_for(db, integration, caller_id))
    config_data: dict[str, Any] | None = None
    if integration.config:
        try:
            config_data = json.loads(integration.config)
        except (json.JSONDecodeError, TypeError):
            config_data = None

    return {
        "id": integration.id,
        "owner_id": integration.owner_id,
        "direction": integration.direction,
        "integration_type": integration.integration_type,
        "name": integration.name,
        "config": config_data,
        "has_credentials": bool(integration.credentials),
        "credentials_borrowed": borrowed,
        "credentials_owner_name": lender_name(db, integration) if borrowed and db is not None else None,
        "is_active": integration.is_active,
        "last_used_at": integration.last_used_at.isoformat() if integration.last_used_at else None,
        "last_error": integration.last_error,
        "paused_at": integration.paused_at.isoformat() if getattr(integration, "paused_at", None) else None,
        "paused_reason": getattr(integration, "paused_reason", None),
        "created_at": integration.created_at.isoformat() if integration.created_at else None,
        "updated_at": integration.updated_at.isoformat() if integration.updated_at else None,
    }


def _encode_credentials(credentials: dict[str, Any] | None) -> str | None:
    """Serialise *credentials* dict to an encrypted JSON string for storage."""
    if not credentials:
        return None
    plaintext = json.dumps(credentials)
    return encrypt_value(plaintext)


def _decode_credentials(stored: str | None) -> dict[str, Any] | None:
    """Decrypt and deserialise stored credentials back to a dict.

    Returns ``None`` when *stored* is empty or cannot be decoded.
    """
    if not stored:
        return None
    plaintext = decrypt_value(stored)
    if not plaintext:
        return None
    try:
        return json.loads(plaintext)
    except (json.JSONDecodeError, TypeError):
        logger.error("Failed to decode credentials JSON after decryption")
        return None


# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------


@router.get("/", summary="List integrations for the current user")
def list_integrations(
    request: Request,
    db: DbSession,
    owner_id: CurrentOwner,
    direction: str | None = None,
    integration_type: str | None = None,
) -> list[dict[str, Any]]:
    """Return all integrations belonging to the authenticated user.

    Optional query-string filters:

    - ``direction`` — ``SOURCE`` or ``DESTINATION``
    - ``integration_type`` — e.g. ``IMAP``, ``S3``, ``DROPBOX``
    """
    query = db.query(UserIntegration).filter(UserIntegration.owner_id == owner_id)

    if direction is not None:
        _validate_direction(direction)
        query = query.filter(UserIntegration.direction == direction)

    if integration_type is not None:
        _validate_integration_type(integration_type)
        query = query.filter(UserIntegration.integration_type == integration_type)

    integrations = query.order_by(UserIntegration.id).all()
    return [_to_response(i, db, owner_id) for i in integrations]


@router.post("/", status_code=status.HTTP_201_CREATED, summary="Create a new integration")
def create_integration(
    request: Request,
    body: IntegrationCreate,
    db: DbSession,
    owner_id: CurrentOwner,
) -> dict[str, Any]:
    """Create a new source or destination integration for the current user.

    ``credentials`` are encrypted at rest using Fernet symmetric encryption
    before being persisted and are **never** returned in API responses.

    Quota is enforced against the user's subscription plan before the
    integration is persisted.
    """
    _validate_direction(body.direction)
    _validate_integration_type(body.integration_type)
    if body.integration_type == IntegrationType.OUTGOING_WEBHOOK:
        body.config, body.credentials = _checked_webhook(
            body.direction, body.config, body.credentials, detect_language(request)
        )
    _validate_destination_size_config(body.integration_type, body.config, db, owner_id, detect_language(request))
    _validate_ai_processing_config(body.config, db, owner_id)
    _validate_integration_hosts(body.integration_type, body.config)
    _validate_azure_storage(body.integration_type, body.config or {}, body.credentials, detect_language(request))
    _validate_mail_destination(body.integration_type, body.config)
    _validate_folder_template(body.direction, body.integration_type, body.config, detect_language(request))

    _check_quota(db, owner_id, body.direction, body.integration_type)

    config = _checked_document_rule(body.direction, body.config, detect_language(request))
    config = _checked_notes(body.direction, body.integration_type, config, detect_language(request))
    config = _checked_projects(db, owner_id, body.direction, config, detect_language(request))
    if body.direction == IntegrationDirection.DESTINATION and body.integration_type in SIDECAR_TYPES:
        # New destinations write agent-readable companion files unless the caller says otherwise (#1578).
        config = dict(config or {})
        config.setdefault(SIDECAR_CONFIG_KEY, True)
    config = _with_tribe_consent(body.direction, config, detect_language(request))

    integration = UserIntegration(
        owner_id=owner_id,
        direction=body.direction,
        integration_type=body.integration_type,
        name=body.name,
        config=json.dumps(config) if config is not None else None,
        credentials=_encode_credentials(body.credentials),
        is_active=body.is_active,
    )

    try:
        db.add(integration)
        db.flush()
        storage_copies.offer_for_new(db, integration)
        db.commit()
        db.refresh(integration)
    except Exception:
        db.rollback()
        raise

    logger.info(
        "User %s created %s integration %d (%s)",
        owner_id,
        body.direction,
        integration.id,
        body.integration_type,
    )
    response = _to_response(integration)
    if body.integration_type == IntegrationType.OUTGOING_WEBHOOK and body.credentials:
        # Shown this once; the receiver needs it to check the signature.
        response["signing_key"] = body.credentials["signing_key"]
    return response


@router.get("/document-kinds", summary="Kinds of documents a destination rule can name")
def list_document_kinds(request: Request, db: DbSession, owner_id: CurrentOwner) -> dict[str, list[str]]:
    """Return the fixed groups and the most frequent document types among the caller's own latest documents."""
    from app.utils.destination_rules import GROUPS, frequent_types

    return {"groups": list(GROUPS), "types": frequent_types(db, owner_id)}


@router.get("/{integration_id}", summary="Get a single integration")
def get_integration(
    integration_id: int,
    request: Request,
    db: DbSession,
    owner_id: CurrentOwner,
) -> dict[str, Any]:
    """Return a single integration by ID (must belong to the current user)."""
    integration = (
        db.query(UserIntegration)
        .filter(UserIntegration.id == integration_id, UserIntegration.owner_id == owner_id)
        .first()
    )
    if not integration:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Integration not found")
    return _to_response(integration, db, owner_id)


@router.put("/{integration_id}", summary="Update an integration")
def update_integration(
    integration_id: int,
    request: Request,
    body: IntegrationUpdate,
    db: DbSession,
    owner_id: CurrentOwner,
) -> dict[str, Any]:
    """Update an existing integration.  Only provided fields are changed.

    When ``credentials`` is supplied the stored value is replaced in full
    with the freshly encrypted version of the new credentials dict.
    """
    integration = (
        db.query(UserIntegration)
        .filter(UserIntegration.id == integration_id, UserIntegration.owner_id == owner_id)
        .first()
    )
    if not integration:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Integration not found")
    _refuse_mail_address(integration)

    try:
        previous_config = json.loads(integration.config or "{}")
    except (json.JSONDecodeError, TypeError):
        previous_config = {}
    if not isinstance(previous_config, dict):
        previous_config = {}
    previous_folder_path = str(previous_config.get("folder_path") or "").strip()
    credentials_changed = body.credentials is not None

    if is_borrowed_for(db, integration, owner_id):
        # Someone else's account (#1596): the member may not change where it writes or whose sign-in it uses.
        redirects = body.credentials is not None or (
            body.config is not None
            and (
                integration.integration_type == IntegrationType.OUTGOING_WEBHOOK
                or changed_location_keys(previous_config, body.config)
            )
        )
        if redirects:
            logger.warning("User %s tried to redirect borrowed integration %d", owner_id, integration_id)
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=translate("integrations.borrowed_locked", detect_language(request)),
            )

    if integration.integration_type == IntegrationType.OUTGOING_WEBHOOK and (
        body.config is not None or body.credentials is not None
    ):
        # Header values and the signing key are never shown, so the form cannot send them back: they are kept.
        body.config, body.credentials = _checked_webhook(
            str(integration.direction),
            body.config if body.config is not None else previous_config,
            body.credentials,
            detect_language(request),
            _decode_credentials(integration.credentials),
        )
    _validate_azure_storage(str(integration.integration_type), body.config, body.credentials, detect_language(request))
    if body.name is not None:
        integration.name = body.name
    if body.config is not None:
        _validate_destination_size_config(
            integration.integration_type, body.config, db, owner_id, detect_language(request)
        )
        _validate_ai_processing_config(body.config, db, owner_id)
        _validate_integration_hosts(integration.integration_type, body.config)
        _validate_mail_destination(integration.integration_type, body.config)
        _validate_folder_template(
            integration.direction, integration.integration_type, body.config, detect_language(request)
        )
        locale = detect_language(request)
        checked = _checked_document_rule(str(integration.direction), body.config, locale)
        checked = _checked_notes(
            str(integration.direction), str(integration.integration_type), checked, locale, previous_config
        )
        checked = _checked_projects(db, owner_id, str(integration.direction), checked, locale)
        checked = _with_tribe_consent(str(integration.direction), checked, locale, previous_config)
        integration.config = json.dumps(checked)
    if body.credentials is not None:
        integration.credentials = _encode_credentials(body.credentials)
    if body.is_active is not None:
        if body.is_active and integration.integration_type not in _VALID_TYPES:
            # A retired type (#1566) stays switched off; its row is kept only so nothing is lost.
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="This destination type is retired")
        integration.is_active = body.is_active

    # Reset last_error so the next operation gives a fresh result
    integration.last_error = None

    try:
        db.commit()
        db.refresh(integration)
    except Exception:
        db.rollback()
        raise

    logger.info("User %s updated integration %d", owner_id, integration_id)
    response = _to_response(integration, db, owner_id)

    current_config = response.get("config") or {}
    current_folder_path = str(current_config.get("folder_path") or "").strip()
    is_dropbox_true_up = (
        integration.direction == IntegrationDirection.SOURCE
        and integration.integration_type == IntegrationType.WATCH_FOLDER
        and current_config.get("source_type") == "dropbox"
        and bool(current_config.get("true_up_existing"))
    )
    folder_changed = current_folder_path != previous_folder_path
    if is_dropbox_true_up and (folder_changed or credentials_changed):
        from app.tasks.dropbox_corpus_import import queue_dropbox_watch_sync

        # The sign-in can start a sync of the folder typed before; the folder chosen afterwards replaces it.
        queue_result = queue_dropbox_watch_sync(
            integration.id,
            db,
            retry_failed=True,
            replaced_root=previous_folder_path if folder_changed else None,
        )
        logger.info("Dropbox true-up scheduling result for integration %d: %s", integration.id, queue_result)

    return response


@router.delete("/{integration_id}", status_code=status.HTTP_204_NO_CONTENT, summary="Delete an integration")
def delete_integration(
    integration_id: int,
    request: Request,
    db: DbSession,
    owner_id: CurrentOwner,
) -> None:
    """Delete an integration permanently."""
    integration = (
        db.query(UserIntegration)
        .filter(UserIntegration.id == integration_id, UserIntegration.owner_id == owner_id)
        .first()
    )
    if not integration:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Integration not found")
    _refuse_mail_address(integration)
    # Afterwards nobody could end the public links made there.
    storage_links.end_all_at(db, integration.id)

    try:
        # Keep a source's AI block on its files: the delete nulls their source reference.
        from app.utils.ai_consent import lock_files_of_source
        from app.utils.attention import settle_deliveries_to

        lock_files_of_source(integration.id, db)
        # Nothing can be sent there any more, so its failed deliveries need no answer.
        settle_deliveries_to(db, integration.id, owner_id)
        storage_copies.forget(db, integration.id)
        db.delete(integration)
        db.commit()
    except Exception:
        db.rollback()
        raise

    invalidate_attention_counts(owner_id)
    logger.info("User %s deleted integration %d", owner_id, integration_id)


# ---------------------------------------------------------------------------
# Connection test helpers
# ---------------------------------------------------------------------------


def _test_imap_connection(config: dict[str, Any] | None, credentials: dict[str, Any] | None) -> dict[str, Any]:
    """Test an IMAP connection using the provided config and credentials."""
    from app.utils.imap import test_imap_connection

    cfg = config or {}
    creds = credentials or {}
    host = cfg.get("host", "")
    port = int(cfg.get("port", 993))
    username = cfg.get("username", "")
    password = creds.get("password", "")
    use_ssl = cfg.get("use_ssl", True)

    if not host or not username or not password:
        return {"success": False, "message": "Missing required fields: host, username, and password"}

    result = test_imap_connection(host, port, username, password, use_ssl)

    # Map the generic messages to the specific ones expected by integrations tests/UI if needed,
    # though the generic ones from test_imap_connection are usually fine. The integrations
    # test might expect specific strings, let's keep it close if tests fail or just return the result.
    if result["success"]:
        return {"success": True, "message": "IMAP connection successful"}

    # We will just return the result from test_imap_connection,
    # but the generic one in integrations had slightly different error messages.
    # We'll just return the standard test_imap_connection result for consistency.
    return result


def _test_s3_connection(config: dict[str, Any] | None, credentials: dict[str, Any] | None) -> dict[str, Any]:
    """Test an S3 connection by calling HeadBucket."""
    try:
        import boto3
        from botocore.exceptions import BotoCoreError, ClientError
    except ImportError:
        return {"success": False, "message": "boto3 is not installed"}

    cfg = config or {}
    creds = credentials or {}
    bucket = cfg.get("bucket", "")
    region = cfg.get("region", "us-east-1")
    endpoint_url = cfg.get("endpoint_url")

    if not bucket:
        return {"success": False, "message": "Missing required field: bucket"}

    if endpoint_url:
        from urllib.parse import urlparse

        from app.utils.network import is_blocked_integration_host

        parsed_url = urlparse(endpoint_url)
        if parsed_url.hostname and is_blocked_integration_host(parsed_url.hostname):
            logger.warning("SSRF blocked: Attempt to connect to private IP via S3 endpoint %s", endpoint_url)
            return {"success": False, "message": "Connection error: Invalid endpoint URL or private IP"}

    try:
        client = boto3.client(
            "s3",
            region_name=region,
            aws_access_key_id=creds.get("access_key_id", ""),
            aws_secret_access_key=creds.get("secret_access_key", ""),
            endpoint_url=endpoint_url,
        )
        client.head_bucket(Bucket=bucket)
        return {"success": True, "message": f"S3 bucket '{bucket}' is accessible"}
    except (BotoCoreError, ClientError) as exc:
        logger.warning("S3 connection error for bucket '%s': %s", bucket, exc)
        return {"success": False, "message": "S3 connection failed — check bucket name, region, and credentials"}
    except Exception as exc:  # noqa: BLE001
        logger.warning("S3 unexpected error for bucket '%s': %s", bucket, exc)
        return {"success": False, "message": "S3 connection failed"}


def _test_dropbox_connection(config: dict[str, Any] | None, credentials: dict[str, Any] | None) -> dict[str, Any]:
    """Test a Dropbox connection by verifying OAuth credentials via the Dropbox API."""
    if dbx_lib is None:
        return {"success": False, "message": "dropbox package is not installed"}  # pragma: no cover

    creds = credentials or {}
    try:
        app_key, app_secret, refresh_token = resolve_dropbox_oauth_credentials(creds)
    except ValueError as exc:
        return {"success": False, "message": str(exc)}

    try:
        dbx = dbx_lib.Dropbox(
            app_key=app_key,
            app_secret=app_secret,
            oauth2_refresh_token=refresh_token,
        )
        account = dbx.users_get_current_account()
        display_name = getattr(account, "name", None)
        name_str = ""
        if display_name:
            name_str = f" ({getattr(display_name, 'display_name', '') or ''})"
        return {"success": True, "message": f"Dropbox connection successful{name_str}"}
    except _DropboxAuthError as exc:
        logger.warning("Dropbox auth error: %s", exc)
        return {
            "success": False,
            "message": "Dropbox authentication failed — check app_key, app_secret, and refresh_token",
        }
    except _DropboxBadInputError as exc:
        logger.warning("Dropbox bad input error: %s", exc)
        return {"success": False, "message": "Dropbox connection failed — invalid credentials format"}
    except Exception as exc:  # noqa: BLE001
        logger.warning("Dropbox connection error: %s", exc)
        return {"success": False, "message": "Dropbox connection failed — check credentials and network connectivity"}


def _test_webdav_connection(config: dict[str, Any] | None, credentials: dict[str, Any] | None) -> dict[str, Any]:
    """Test a WebDAV/Nextcloud connection by issuing an HTTP PROPFIND."""
    import httpx

    cfg = config or {}
    creds = credentials or {}
    url = cfg.get("url", "")
    username = creds.get("username", "")
    password = creds.get("password", "")

    if not url:
        return {"success": False, "message": "Missing required field: url"}

    # Only allow http/https to prevent file:// or other custom scheme attacks
    from urllib.parse import urlparse

    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https"):
        return {"success": False, "message": "URL must use http or https scheme"}

    # Block requests to private/internal IPs to prevent SSRF
    hostname = parsed.hostname or ""
    if hostname:
        from app.utils.network import is_blocked_integration_host

        if is_blocked_integration_host(hostname):
            return {"success": False, "message": "URLs pointing to internal or private networks are not allowed"}

    try:
        auth = (username, password) if username and password else None
        headers = {"Depth": "0"}

        # Use httpx for secure connection testing, avoiding urllib vulnerabilities
        resp = httpx.request("PROPFIND", url, auth=auth, headers=headers, timeout=10.0, follow_redirects=False)
        if resp.status_code < 400:
            return {"success": True, "message": "WebDAV connection successful"}
        return {"success": False, "message": f"WebDAV returned HTTP {resp.status_code}"}
    except Exception as exc:  # noqa: BLE001
        logger.warning("WebDAV connection error for %s: %s", hostname, exc)
        return {"success": False, "message": "WebDAV connection failed — check URL and credentials"}


def _test_paperless_connection(config: dict[str, Any] | None, credentials: dict[str, Any] | None) -> dict[str, Any]:
    """Ask Paperless-ngx for one document with the stored token. Nothing is written."""
    from urllib.parse import urlsplit

    import httpx

    from app.utils.network import find_blocked_integration_host

    cfg = config or {}
    url = str(cfg.get("host") or cfg.get("url") or "").strip().rstrip("/")
    token = str((credentials or {}).get("api_token") or "")
    if not url or not token:
        return {"success": False, "message": "Enter the Paperless address and an API token"}
    if urlsplit(url).scheme not in ("http", "https"):
        return {"success": False, "message": "The address must start with http:// or https://"}
    if find_blocked_integration_host(IntegrationType.PAPERLESS, cfg):
        return {
            "success": False,
            "message": (
                "This address is in a private network or cannot be found. "
                "An administrator can permit it with INTEGRATION_ALLOWED_PRIVATE_HOSTS."
            ),
        }
    try:
        response = httpx.get(
            f"{url}/api/documents/",
            params={"page_size": 1},
            headers={"Authorization": f"Token {token}"},
            timeout=10.0,
            follow_redirects=False,
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("Paperless connection test failed: %s", type(exc).__name__)
        return {"success": False, "message": "Paperless did not answer. Check the address and the port"}
    if response.status_code in (401, 403):
        return {"success": False, "message": "Paperless refused the token or its user may not see documents"}
    if response.is_redirect:
        return {
            "success": False,
            "message": "Paperless redirects to another address. Enter that address, with https://",
        }
    version = response.headers.get("x-version", "")
    if response.status_code != 200 or not version:
        return {"success": False, "message": "There is no Paperless-ngx at this address"}
    return {"success": True, "message": f"Connected to Paperless-ngx {version[:20]}"}


def _test_google_drive_connection(config: dict[str, Any] | None, credentials: dict[str, Any] | None) -> dict[str, Any]:
    """Refresh a per-user Google token and make a minimal Drive API call."""
    try:
        from google.auth.transport.requests import Request as GoogleRequest
        from google.oauth2.credentials import Credentials as GoogleCredentials
        from googleapiclient.discovery import build

        from app.config import settings
    except ImportError:
        return {"success": False, "message": "Google Drive SDK is not installed"}

    creds = credentials or {}
    refresh_token = creds.get("refresh_token") or ""
    client_id = settings.google_drive_client_id or ""
    client_secret = settings.google_drive_client_secret or ""
    scope = creds.get("scope") or "https://www.googleapis.com/auth/drive.file"
    credentials_json = creds.get("credentials_json") or ""
    if not (refresh_token and client_id and client_secret) and not credentials_json:
        return {"success": False, "message": "Google Drive authorization is incomplete"}

    try:
        if refresh_token and client_id and client_secret:
            google_credentials = GoogleCredentials(
                None,
                refresh_token=refresh_token,
                token_uri="https://oauth2.googleapis.com/token",
                client_id=client_id,
                client_secret=client_secret,
                scopes=[scope],
            )
            google_credentials.refresh(GoogleRequest())
        else:
            from google.oauth2.service_account import Credentials as ServiceAccountCredentials

            service_account_info = (
                json.loads(credentials_json) if isinstance(credentials_json, str) else credentials_json
            )
            google_credentials = ServiceAccountCredentials.from_service_account_info(
                service_account_info,
                scopes=["https://www.googleapis.com/auth/drive.readonly"],
            )
        service = build("drive", "v3", credentials=google_credentials, cache_discovery=False)
        account = service.about().get(fields="user(emailAddress)").execute().get("user", {}).get("emailAddress")
        return {
            "success": True,
            "message": f"Google Drive connection successful{f' for {account}' if account else ''}",
        }
    except Exception as exc:  # noqa: BLE001
        logger.warning("Google Drive integration test failed: %s", exc)
        return {"success": False, "message": "Google Drive connection failed — re-authorize the integration"}


def _test_vector_database_connection(
    config: dict[str, Any] | None, credentials: dict[str, Any] | None
) -> dict[str, Any]:
    """Test the complete Qdrant destination, including embedding generation."""
    from app.config import settings

    provider = str((config or {}).get("provider") or "qdrant").lower()
    if provider != "qdrant":
        return {"success": False, "message": f"Unsupported vector database provider: {provider}"}
    if not settings.vector_index_enabled:
        return {"success": False, "message": "Vector indexing is disabled by the operator"}
    embedding_base_url = str(settings.openai_base_url or "").rstrip("/")
    uses_keyless_compatible_endpoint = bool(embedding_base_url and embedding_base_url != "https://api.openai.com/v1")
    if not settings.openai_api_key and not uses_keyless_compatible_endpoint:
        return {
            "success": False,
            "code": "embedding_provider_not_configured",
            "message": "Document search needs an embedding provider. Complete AI setup first.",
        }
    try:
        from app.utils.vector_index import QdrantVectorIndex

        index = QdrantVectorIndex()
        status_result = index.status()
        collection = status_result.get("collection") or settings.vector_index_collection
    except Exception as exc:  # noqa: BLE001
        logger.warning("Qdrant destination test failed: %s", exc)
        return {"success": False, "message": "Qdrant connection failed — check operator configuration"}

    try:
        from app.utils.similarity import generate_embedding

        probe = generate_embedding("DocuElevate document search readiness probe")
        if not probe:
            raise ValueError("Embedding provider returned an empty vector")
        index.ensure_collection(len(probe))
    except Exception as exc:  # noqa: BLE001
        logger.warning("Vector destination embedding test failed: %s", exc)
        return {
            "success": False,
            "code": "embedding_provider_check_failed",
            "message": "Embedding provider check failed — verify AI settings",
        }

    return {"success": True, "message": f"Qdrant collection '{collection}' and embeddings are ready"}


_CONNECTION_TESTERS: dict[str, Any] = {
    IntegrationType.DROPBOX: _test_dropbox_connection,
    IntegrationType.IMAP: _test_imap_connection,
    IntegrationType.S3: _test_s3_connection,
    IntegrationType.GOOGLE_DRIVE: _test_google_drive_connection,
    IntegrationType.WEBDAV: _test_webdav_connection,
    IntegrationType.NEXTCLOUD: _test_webdav_connection,
    IntegrationType.VECTOR_DATABASE: _test_vector_database_connection,
    IntegrationType.NOTION: test_notion_connection,
    IntegrationType.PAPERLESS: _test_paperless_connection,
}


class SidecarBackfill(BaseModel):
    """Write companion files for documents a destination already received (#1578)."""

    days: int = Field(default=90, ge=1, le=3650, description="Documents received in the last N days")
    apply: bool = Field(default=False, description="False only counts; True queues the uploads")


#: Most documents queued by one backfill call; call again for the next slice.
SIDECAR_BACKFILL_SLICE = 500


@router.post("/{integration_id}/sidecar-backfill", summary="Write companion files for existing documents")
def sidecar_backfill(
    integration_id: int,
    body: SidecarBackfill,
    db: DbSession,
    owner_id: CurrentOwner,
) -> dict[str, Any]:
    """Count (dry run) or queue companion files for documents this destination received in the last *days* days.

    Starts with a slice: at most ``SIDECAR_BACKFILL_SLICE`` documents per call, newest first.
    """
    from app.tasks.agent_sidecar import backfill_agent_sidecars, backfill_candidates

    integration = (
        db.query(UserIntegration)
        .filter(UserIntegration.id == integration_id, UserIntegration.owner_id == owner_id)
        .first()
    )
    if not integration:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Integration not found")
    try:
        config = json.loads(integration.config) if integration.config else {}
    except (json.JSONDecodeError, TypeError):
        config = {}
    if not integration.is_active or not isinstance(config, dict) or config.get(SIDECAR_CONFIG_KEY) is not True:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Companion files are switched off here")
    candidates = backfill_candidates(db, integration_id, body.days)
    selected = candidates[:SIDECAR_BACKFILL_SLICE]
    if body.apply and selected:
        backfill_agent_sidecars.delay(integration_id, selected)
    return {
        "documents": len(candidates),
        "queued": len(selected) if body.apply else 0,
        "slice": SIDECAR_BACKFILL_SLICE,
        "days": body.days,
        "dry_run": not body.apply,
    }


class NotesRun(BaseModel):
    """Count or write the notes of a destination (#1775), older documents included."""

    days: int = Field(default=90, ge=1, le=3650, description="Documents received in the last N days")
    apply: bool = Field(default=False, description="False only counts; True widens the period and queues a run")


@router.post("/{integration_id}/notes", summary="Write notes for existing documents")
def write_destination_notes(
    integration_id: int, body: NotesRun, db: DbSession, owner_id: CurrentOwner
) -> dict[str, Any]:
    """Count (dry run) the notes this destination would get for the last *days* days, or start writing them.

    Each run writes at most 100 notes; the hourly run goes on until all are there.
    """
    import datetime as dt

    from app.tasks.agent_notes import SLICE, plan, queue_notes
    from app.utils.agent_notes import NOTES_KEY

    integration = (
        db.query(UserIntegration)
        .filter(UserIntegration.id == integration_id, UserIntegration.owner_id == owner_id)
        .first()
    )
    if not integration:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Integration not found")
    counts = plan(db, integration_id, since_days=body.days)
    if counts is None:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Notes are switched off here")
    queued = False
    if body.apply:
        config = json.loads(str(integration.config))
        start = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=body.days)).date().isoformat()
        config[NOTES_KEY]["since"] = min(start, str(config[NOTES_KEY].get("since") or start))
        integration.config = json.dumps(config)
        db.commit()
        queued = queue_notes(integration_id)
    return {**counts, "slice": SLICE, "days": body.days, "dry_run": not body.apply, "queued": queued}


class ReceiptYear(BaseModel):
    """Send the confirmed receipts of one tax year to a receipt inbox (#1649)."""

    year: int = Field(..., ge=1990, le=2100)
    apply: bool = Field(default=False, description="False lists what would be sent; True queues the mails")


@router.post("/{integration_id}/receipt-inbox/send-year", summary="Send the confirmed receipts of a year")
def send_receipt_year(
    integration_id: int,
    body: ReceiptYear,
    db: DbSession,
    owner_id: CurrentOwner,
) -> dict[str, Any]:
    """Dry run (default) or queue the mails for the caller's own confirmed receipts of *year* not sent yet.

    Only the caller's own documents are considered, at most 500 per call.
    """
    from app.tasks.upload_to_user_integration import upload_to_user_integration
    from app.utils.receipt_inbox import PATTERN_KEY, bulk_plan, delivery_path_of, is_receipt_inbox

    integration = (
        db.query(UserIntegration)
        .filter(UserIntegration.id == integration_id, UserIntegration.owner_id == owner_id)
        .first()
    )
    if not integration:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Integration not found")
    try:
        config = json.loads(integration.config) if integration.config else {}
    except (json.JSONDecodeError, TypeError):
        config = {}
    if integration.integration_type != IntegrationType.EMAIL or not is_receipt_inbox(config):
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="This destination is not a receipt inbox")
    if not integration.is_active:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="This destination is switched off")
    plan = bulk_plan(db, owner_id, integration_id, body.year, config.get(PATTERN_KEY))
    queued = 0
    if body.apply:
        from app.models import FileRecord

        for entry in plan:
            record = db.get(FileRecord, entry["file_id"])
            path = delivery_path_of(record)
            if path:
                upload_to_user_integration.delay(path, integration_id, entry["file_id"])
                queued += 1
    return {"year": body.year, "documents": plan, "queued": queued, "dry_run": not body.apply}


@router.post("/{integration_id}/test", summary="Test a saved integration server-side")
def test_saved_integration(
    integration_id: int,
    request: Request,
    db: DbSession,
    owner_id: CurrentOwner,
) -> dict[str, Any]:
    """Test stored credentials without ever returning them to the browser."""
    integration = (
        db.query(UserIntegration)
        .filter(UserIntegration.id == integration_id, UserIntegration.owner_id == owner_id)
        .first()
    )
    if not integration:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Integration not found")

    config = json.loads(integration.config) if integration.config else None
    if integration.integration_type == IntegrationType.WATCH_FOLDER:
        result = check_watch_folder(
            config,
            _decode_credentials(integration.credentials),
            detect_language(request),
            is_admin=get_admin_user(request) is not None,
        )
    elif integration.integration_type in FILE_SERVER_TYPES:
        result = check_file_server(
            str(integration.integration_type),
            config,
            _decode_credentials(integration.credentials),
            detect_language(request),
        )
    elif integration.integration_type == IntegrationType.OUTGOING_WEBHOOK:
        credentials = _decode_credentials(integration.credentials) or {}
        result = _test_webhook(db, config or {}, credentials, detect_language(request), integration)
    elif integration.integration_type == IntegrationType.BOX:
        result = _test_box(db, integration, detect_language(request))
    elif integration.integration_type == IntegrationType.AZURE_STORAGE:
        result = _test_azure_storage(config, _decode_credentials(integration.credentials), detect_language(request))
    else:
        tester = _CONNECTION_TESTERS.get(integration.integration_type)
        if tester is None:
            return {
                "success": False,
                "message": f"Connection testing is not yet supported for '{integration.integration_type}'.",
            }
        result = tester(config, _decode_credentials(integration.credentials))

    integration.last_error = None if result.get("success") else result.get("message")
    was_paused = isinstance(getattr(integration, "paused_at", None), datetime_type)
    if result.get("success"):
        from datetime import datetime, timezone

        integration.last_used_at = datetime.now(timezone.utc)
    db.commit()
    if result.get("success") and was_paused and integration.integration_type != IntegrationType.WATCH_FOLDER:
        # A passing connection test is proof enough: resume and send what waited (#1346).
        from app.tasks.upload_to_user_integration import _resume_after_probe

        _resume_after_probe(integration.id, integration.integration_type, integration.name)
    return result


def _own_folder_destination(db: Session, integration_id: int, owner_id: str) -> UserIntegration:
    """Return an own destination that has a folder, or raise 404/400."""
    from app.utils.folder_template import FOLDER_KEYS

    row = (
        db.query(UserIntegration)
        .filter(UserIntegration.id == integration_id, UserIntegration.owner_id == owner_id)
        .first()
    )
    if row is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Integration not found")
    if row.direction != IntegrationDirection.DESTINATION or row.integration_type not in FOLDER_KEYS:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="This integration has no folder")
    return row


@router.post("/{integration_id}/folder-structure", summary="Look at the folders and suggest a template")
def suggest_folder_template(
    integration_id: int, request: Request, db: DbSession, owner_id: CurrentOwner
) -> dict[str, Any]:
    """Read folder names (never file names) of an own destination and suggest a template (#1600)."""
    from app.services.folder_structure import StructureUnavailable, check

    row = _own_folder_destination(db, integration_id, owner_id)
    locale = detect_language(request)
    try:
        found = check(db, row)
    except StructureUnavailable as exc:
        return {"kind": "unavailable", "template": None, "message": translate(f"folder_check.{exc.key}", locale)}
    key = found.kind
    if key == "year" and found.since:
        key = "year_since"
    elif key == "topic" and not found.template:
        key = "topic_setup"
    return {
        "kind": found.kind,
        "template": found.template,
        "message": translate(f"folder_check.{key}", locale, example=found.example, since=str(found.since or "")),
    }


class FolderTemplateBody(BaseModel):
    """A new folder for a destination, or the wish to keep the fixed year."""

    folder: str | None = Field(default=None, min_length=1, max_length=500)
    keep: bool = False


@router.put("/{integration_id}/folder-template", summary="Set the folder of a destination")
def set_folder_template(
    integration_id: int, body: FolderTemplateBody, request: Request, db: DbSession, owner_id: CurrentOwner
) -> dict[str, Any]:
    """Change only the folder of an own destination (#1600), or keep its fixed year without further notice (#1601)."""
    from app.services import folder_structure
    from app.utils.folder_template import FOLDER_KEYS

    row = _own_folder_destination(db, integration_id, owner_id)
    if body.keep:
        folder_structure.keep_year(db, row)
    elif body.folder:
        config = {FOLDER_KEYS[str(row.integration_type)]: body.folder}
        _validate_folder_template(str(row.direction), str(row.integration_type), config, detect_language(request))
        folder_structure.set_folder(db, row, body.folder)
    else:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Give a folder or keep")
    db.refresh(row)
    return _to_response(row)


# ---------------------------------------------------------------------------
# Test & quota endpoints
# ---------------------------------------------------------------------------


def _test_unsaved_azure_storage(
    request: Request, body: IntegrationTestRequest, db: Session, owner_id: str
) -> dict[str, Any]:
    """Test the Azure settings in the form, with the stored access data when the form holds none."""
    locale = detect_language(request)
    config, credentials = body.config or {}, body.credentials
    if body.integration_id is not None and not credentials:
        saved = (
            db.query(UserIntegration)
            .filter(
                UserIntegration.id == body.integration_id,
                UserIntegration.owner_id == owner_id,
                UserIntegration.integration_type == IntegrationType.AZURE_STORAGE,
            )
            .first()
        )
        if not saved:
            raise HTTPException(status_code=404, detail="Integration not found")
        if is_borrowed_for(db, saved, owner_id):
            raise HTTPException(status_code=403, detail=translate("integrations.borrowed_locked", locale))
        # Never send a stored access signature to an account it was not saved for.
        if config.get("account_name") != json.loads(saved.config or "{}").get("account_name"):
            return {
                "success": False,
                "code": "save_first",
                "message": translate("integrations.watch_test_save_first", locale),
            }
        credentials = _decode_credentials(saved.credentials)
    return _test_azure_storage(config, credentials, locale)


def _test_file_server(request: Request, body: IntegrationTestRequest, db: Session, owner_id: str) -> dict[str, Any]:
    """Test the FTP or SFTP settings in the form, with the stored credentials when the form holds none."""
    locale = detect_language(request)
    config, credentials = body.config or {}, body.credentials
    if body.integration_id is not None and not credentials:
        saved = (
            db.query(UserIntegration)
            .filter(
                UserIntegration.id == body.integration_id,
                UserIntegration.owner_id == owner_id,
                UserIntegration.direction == IntegrationDirection.DESTINATION,
                UserIntegration.integration_type == body.integration_type,
            )
            .first()
        )
        if not saved:
            raise HTTPException(status_code=404, detail="Integration not found")
        if is_borrowed_for(db, saved, owner_id):
            raise HTTPException(status_code=403, detail=translate("integrations.borrowed_locked", locale))
        stored = json.loads(saved.config or "{}")
        # Never send a stored password to a server it was not saved for.
        if any(config.get(key) != stored.get(key) for key in TARGET_KEYS):
            return {
                "success": False,
                "code": "save_first",
                "message": translate("integrations.watch_test_save_first", locale),
            }
        credentials = _decode_credentials(saved.credentials)
    return check_file_server(body.integration_type, config, credentials, locale)


#: Settings that decide where a credential is sent. Stored credentials are never tested against changed values.
_CREDENTIAL_TARGET_KEYS: dict[str, tuple[str, ...]] = {
    IntegrationType.IMAP: ("host", "port", "username", "use_ssl"),
    IntegrationType.S3: ("bucket", "region", "endpoint_url"),
    IntegrationType.WEBDAV: ("url",),
    IntegrationType.NEXTCLOUD: ("url",),
    IntegrationType.PAPERLESS: ("host", "url"),
}


def _test_with_stored_credentials(
    request: Request, body: IntegrationTestRequest, db: Session, owner_id: str
) -> dict[str, Any]:
    """Test the settings in the edit form with the saved credentials, because the form never receives them."""
    locale = detect_language(request)
    saved = (
        db.query(UserIntegration)
        .filter(
            UserIntegration.id == body.integration_id,
            UserIntegration.owner_id == owner_id,
            UserIntegration.integration_type == body.integration_type,
        )
        .first()
    )
    if not saved:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Integration not found")
    if is_borrowed_for(db, saved, owner_id):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN, detail=translate("integrations.borrowed_locked", locale)
        )
    config, stored = body.config or {}, json.loads(str(saved.config or "{}"))
    target = _CREDENTIAL_TARGET_KEYS.get(body.integration_type, ())
    if any((config.get(key) or None) != (stored.get(key) or None) for key in target if key != "use_ssl") or (
        "use_ssl" in target and bool(config.get("use_ssl", True)) != bool(stored.get("use_ssl", True))
    ):
        return {
            "success": False,
            "code": "save_first",
            "message": translate("integrations.watch_test_save_first", locale),
        }
    return _CONNECTION_TESTERS[body.integration_type](body.config, _decode_credentials(saved.credentials))


@router.post("/test", summary="Test an integration connection without saving")
def test_integration_connection(
    request: Request,
    body: IntegrationTestRequest,
    db: DbSession,
    owner_id: CurrentOwner,
) -> dict[str, Any]:
    """Test integration credentials without persisting anything.

    Useful for the "Test connection" button in the UI before the user saves
    a new integration.  Returns ``{"success": bool, "message": str}``.
    """
    _validate_integration_type(body.integration_type)

    if body.integration_type == IntegrationType.WATCH_FOLDER:
        locale = detect_language(request)
        config, credentials = body.config or {}, body.credentials
        if body.integration_id is not None and not credentials:
            saved = (
                db.query(UserIntegration)
                .filter(
                    UserIntegration.id == body.integration_id,
                    UserIntegration.owner_id == owner_id,
                    UserIntegration.direction == IntegrationDirection.SOURCE,
                    UserIntegration.integration_type == IntegrationType.WATCH_FOLDER,
                )
                .first()
            )
            if not saved:
                raise HTTPException(status_code=404, detail=translate("integrations.watch_test_not_found", locale))
            if is_borrowed_for(db, saved, owner_id):
                raise HTTPException(status_code=403, detail=translate("integrations.borrowed_locked", locale))
            stored = json.loads(saved.config or "{}")
            # Only the folder selector can change. Never forward a stored grant to a different target.
            target = ("source_type", "url", "endpoint_url", "bucket", "region", "host", "port", "username", "use_tls")
            if any(config.get(key) != stored.get(key) for key in target):
                return {
                    "success": False,
                    "code": "save_first",
                    "message": translate("integrations.watch_test_save_first", locale),
                }
            for key in ("folder_path", "folder_id", "prefix", "folder"):
                if key in config:
                    stored[key] = config[key]
            config = stored
            credentials = _decode_credentials(saved.credentials)
        return check_watch_folder(config, credentials, locale, is_admin=get_admin_user(request) is not None)

    if body.integration_type in FILE_SERVER_TYPES:
        return _test_file_server(request, body, db, owner_id)
    if body.integration_type == IntegrationType.OUTGOING_WEBHOOK:
        return _test_unsaved_webhook(request, body, db, owner_id)
    if body.integration_type == IntegrationType.AZURE_STORAGE:
        return _test_unsaved_azure_storage(request, body, db, owner_id)

    tester = _CONNECTION_TESTERS.get(body.integration_type)
    if tester is None:
        return {
            "success": False,
            "message": f"Connection testing is not yet supported for '{body.integration_type}'. "
            "The integration can still be saved and will be validated on first use.",
        }
    if body.integration_id is not None and not body.credentials:
        return _test_with_stored_credentials(request, body, db, owner_id)

    return tester(body.config, body.credentials)


@router.get("/quota/", summary="Get integration quota information for the current user")
def get_integration_quota(
    request: Request,
    db: DbSession,
    owner_id: CurrentOwner,
) -> dict[str, Any]:
    """Return the user's current integration usage vs. their plan quota.

    Includes separate counts for destinations and IMAP sources.
    """
    tier_id = get_user_tier_id(db, owner_id)
    tier = get_tier(tier_id, db)

    max_dest = _get_max_destinations(tier)
    max_src = _get_max_sources(tier)

    dest_count = (
        db.query(UserIntegration)
        .filter(
            UserIntegration.owner_id == owner_id,
            UserIntegration.direction == IntegrationDirection.DESTINATION,
        )
        .count()
    )

    src_count = (
        db.query(UserIntegration)
        .filter(
            UserIntegration.owner_id == owner_id,
            UserIntegration.direction == IntegrationDirection.SOURCE,
            UserIntegration.integration_type.in_(list(_MAILBOX_SOURCE_TYPES)),
        )
        .count()
    )

    return {
        "tier_id": tier_id,
        "tier_name": tier.get("name", tier_id),
        "destinations": {
            "current_count": dest_count,
            "max_allowed": max_dest,
            "can_add": max_dest is None or dest_count < max_dest,
        },
        "sources": {
            "current_count": src_count,
            "max_allowed": max_src,
            "can_add": max_src is None or (max_src > 0 and src_count < max_src),
        },
    }
