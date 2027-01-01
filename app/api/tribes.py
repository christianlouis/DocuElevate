"""Tenant-safe Tribe membership and invitation management."""

from __future__ import annotations

import logging
import secrets
from datetime import datetime, timedelta, timezone
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.database import get_db
from app.models import Tribe, TribeInvitation, TribeMembership, TribeSettings, UserProfile
from app.services import app_welcome, member_app_login, tribe_invitations
from app.services.outgoing_webhook import tribe_webhook_notes
from app.utils import tribe_history
from app.utils.destination_rules import members_taking_tribe_mail
from app.utils.i18n import detect_language, translate
from app.utils.tribe_colors import TRIBE_COLORS
from app.utils.tribe_departure import DepartureError, count_visible_to_others, end_membership, refresh_search
from app.utils.tribe_scope import personal_tribe_id, tribe_display_name
from app.utils.tribe_subscriptions import free_seat_missing
from app.utils.user_scope import get_current_owner_id

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/tribes", tags=["tribes"])
DbSession = Annotated[Session, Depends(get_db)]
#: Roles that may distribute the post of a Tribe.
ROUTING_ROLES = ("admin", "routing_manager")


class InvitationCreate(BaseModel):
    invitee_id: str = Field(min_length=1, max_length=320)
    role: Literal["member", "routing_manager", "admin"] = "member"
    expires_hours: int = Field(default=168, ge=1, le=24 * 30)
    send_email: bool = Field(default=True, description="Mail the link when the invitee is an email address.")


class InvitationAccept(BaseModel):
    token: str = Field(min_length=32, max_length=512)


class TribeAISettingsUpdate(BaseModel):
    """AI settings a Tribe admin sets for the Tribe (#1431). Fields left out stay unchanged."""

    ai_default_enabled: bool | None = Field(
        default=None, description="Default for members without their own choice; null = instance default (on)."
    )
    tribe_source_ai_policy: Literal["default_on", "all_consent"] | None = Field(
        default=None, description="AI for files from the Tribe's shared sources."
    )


class TribeAIKeyUpdate(BaseModel):
    """Body for PUT /api/tribes/{tribe_id}/ai-key (#1431)."""

    provider: Literal["openai", "anthropic", "instance"]
    model: str | None = Field(
        default=None,
        max_length=200,
        pattern=r"^[A-Za-z0-9._:/@-]+$",
        description="openai/anthropic: one of the offered models. instance: optional model or alias override.",
    )
    api_key: str | None = Field(
        default=None,
        min_length=8,
        max_length=512,
        description="The API key. May be omitted to change only the model of an already stored key.",
    )


class MembershipRoleUpdate(BaseModel):
    role: Literal["member", "routing_manager", "admin"]


class MemberColorUpdate(BaseModel):
    """Body for PUT /api/tribes/{tribe_id}/members/{membership_id}/color."""

    color: str = Field(max_length=16, description="A colour name from the fixed list, e.g. sky or mint.")


def _identity_values(request: Request) -> set[str]:
    user = request.session.get("user")
    if not isinstance(user, dict):
        user = getattr(request.state, "api_token_user", None)
    values = tribe_invitations.identity_values(user)
    if owner_id := get_current_owner_id(request):
        values.add(owner_id.strip().casefold())
    return values


def _current_user_id(request: Request) -> str:
    user_id = get_current_owner_id(request)
    if not user_id:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Authentication required")
    return user_id


def require_free_seat(request: Request, db: Session, tribe_id: str, user_id: str) -> None:
    """Raise 409 when the plan of the Tribe has no seat left for *user_id* (#1503)."""
    seats = free_seat_missing(db, tribe_id, user_id)
    if seats is not None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=translate("tribe_plan.no_free_seat", detect_language(request), seats=seats),
        )


def _membership(db: Session, tribe_id: str, user_id: str) -> TribeMembership | None:
    return (
        db.query(TribeMembership)
        .filter(TribeMembership.tribe_id == tribe_id, TribeMembership.user_id == user_id)
        .first()
    )


def _require_membership(db: Session, tribe_id: str, user_id: str) -> TribeMembership:
    membership = _membership(db, tribe_id, user_id)
    if membership is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Tribe not found")
    return membership


def _require_admin(db: Session, tribe_id: str, user_id: str) -> TribeMembership:
    membership = _require_membership(db, tribe_id, user_id)
    if membership.role != "admin":
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Tribe administrator access is required")
    return membership


def _require_routing(db: Session, tribe_id: str, user_id: str) -> TribeMembership:
    """Return the membership of someone who may distribute the Tribe's post: an admin or a routing manager (#1146).

    That covers the inbox, the identity profiles and their history. Members, AI settings, keys and sources stay
    with the admins, and the role opens no document.
    """
    membership = _require_membership(db, tribe_id, user_id)
    if membership.role not in ROUTING_ROLES:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="You cannot distribute post in this Tribe")
    return membership


def _as_utc(value: datetime) -> datetime:
    """Normalize database timestamps before comparing them with aware UTC values."""
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _invitation_payload(
    invitation: TribeInvitation,
    *,
    token: str | None = None,
    tribe_name: str | None = None,
) -> dict[str, Any]:
    now = datetime.now(timezone.utc)
    payload: dict[str, Any] = {
        "id": invitation.id,
        "tenant_id": invitation.tenant_id,
        "tribe_id": invitation.tribe_id,
        "invitee_id": invitation.invitee_id,
        "role": invitation.role,
        "invited_by": invitation.invited_by,
        "accepted_by": invitation.accepted_by,
        "expires_at": invitation.expires_at.isoformat(),
        "accepted_at": invitation.accepted_at.isoformat() if invitation.accepted_at else None,
        "revoked_at": invitation.revoked_at.isoformat() if invitation.revoked_at else None,
        "expired": _as_utc(invitation.expires_at) <= now,
    }
    if tribe_name is not None:
        payload["tribe_name"] = tribe_name
    if token is not None:
        payload["token"] = token
    return payload


@router.get("")
def list_tribes(request: Request, db: DbSession) -> list[dict[str, Any]]:
    """List only Tribes the current user belongs to."""
    user_id = _current_user_id(request)
    locale = detect_language(request)
    rows = (
        db.query(TribeMembership, Tribe)
        .join(Tribe, Tribe.id == TribeMembership.tribe_id)
        .filter(TribeMembership.user_id == user_id)
        .order_by(Tribe.name.asc())
        .all()
    )
    webhooks = tribe_webhook_notes(db, [str(tribe.id) for _membership_row, tribe in rows])
    return [
        {
            "tenant_id": tribe.tenant_id,
            "tribe_id": tribe.id,
            "name": tribe_display_name(tribe, user_id, locale),
            "role": membership.role,
            "webhooks": webhooks[str(tribe.id)],
            "personal": tribe.id == personal_tribe_id(user_id, tribe.tenant_id),
        }
        for membership, tribe in rows
    ]


@router.get("/{tribe_id}/members")
def list_members(request: Request, tribe_id: str, db: DbSession) -> list[dict[str, Any]]:
    user_id = _current_user_id(request)
    is_admin = _require_membership(db, tribe_id, user_id).role == "admin"
    rows = (
        db.query(TribeMembership)
        .filter(TribeMembership.tribe_id == tribe_id)
        .order_by(TribeMembership.created_at.asc(), TribeMembership.user_id.asc())
        .all()
    )
    ids = [str(row.user_id) for row in rows]
    names = {
        uid: name
        for uid, name in db.query(UserProfile.user_id, UserProfile.display_name).filter(UserProfile.user_id.in_(ids))
    }
    without_login = tribe_invitations.profiles_without_login(db, ids) if is_admin else set()
    takes_mail = members_taking_tribe_mail(db, ids) if is_admin else set()
    return [
        {
            "membership_id": row.id,
            "display_name": names.get(row.user_id) or None,
            # Only admins learn it, because only they can invite such a member.
            **({"without_login": row.user_id in without_login} if is_admin else {}),
            # Whether anything sent to them arrives (#1146). Which destination it is stays their business.
            **({"takes_tribe_mail": row.user_id in takes_mail} if is_admin else {}),
            "user_id": row.user_id,
            "role": row.role,
            "color": row.color,
            "created_at": row.created_at.isoformat(),
        }
        for row in rows
    ]


@router.post("/{tribe_id}/invitations", status_code=status.HTTP_201_CREATED)
def create_invitation(
    request: Request,
    tribe_id: str,
    body: InvitationCreate,
    db: DbSession,
) -> dict[str, Any]:
    actor_id = _current_user_id(request)
    actor = _require_admin(db, tribe_id, actor_id)
    invitee_id = body.invitee_id.strip()
    # A member who exists only as a profile can be invited: the invitation gives them their first login (#1593).
    if _membership(db, tribe_id, invitee_id) is not None and not tribe_invitations.has_no_login(db, invitee_id):
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="This user is already a Tribe member")
    require_free_seat(request, db, tribe_id, invitee_id)

    now = datetime.now(timezone.utc)
    active = (
        db.query(TribeInvitation)
        .filter(
            TribeInvitation.tribe_id == tribe_id,
            TribeInvitation.invitee_id == invitee_id,
            TribeInvitation.accepted_at.is_(None),
            TribeInvitation.revoked_at.is_(None),
            TribeInvitation.expires_at > now,
        )
        .all()
    )
    for invitation in active:
        invitation.revoked_at = now

    token = secrets.token_urlsafe(32)
    invitation = TribeInvitation(
        tenant_id=actor.tenant_id,
        tribe_id=actor.tribe_id,
        invitee_id=invitee_id,
        role=body.role,
        token_hash=tribe_invitations.hash_token(token),
        invited_by=actor_id,
        expires_at=now + timedelta(hours=body.expires_hours),
    )
    db.add(invitation)
    db.commit()
    db.refresh(invitation)
    payload = _invitation_payload(invitation, token=token)
    payload["email_sent"] = False
    if body.send_email and _looks_like_email(invitee_id):
        payload["email_sent"] = _send_invitation_mail(request, db, invitation, token, actor_id)
    return payload


def _mail_address(db: Session, user_id: str) -> str | None:
    """Return the address from a profile, or the user id when it is one."""
    contact = db.query(UserProfile.contact_email).filter(UserProfile.user_id == user_id).scalar()
    return next((str(value) for value in (contact, user_id) if value and _looks_like_email(str(value))), None)


def _looks_like_email(value: str) -> bool:
    local, _, domain = value.partition("@")
    return bool(local) and "." in domain and " " not in value and len(value) <= 320


def invitation_url(request: Request, token: str) -> str:
    """Return the absolute one-time link to the invitation page (without the proof only the mail carries)."""
    from urllib.parse import quote

    from app.config import settings

    base = (settings.public_base_url or str(request.base_url)).rstrip("/")
    return f"{base}{tribe_invitations.INVITE_PATH}/{quote(token, safe='')}"


def _display_name(request: Request, fallback: str) -> str:
    """Name shown to the invitee (display only, never used for access decisions)."""
    user = request.session.get("user") if hasattr(request, "session") else None
    if isinstance(user, dict):
        for key in ("name", "preferred_username", "email"):
            if value := user.get(key):
                return str(value)
    return fallback


def _send_invitation_mail(
    request: Request, db: Session, invitation: TribeInvitation, token: str, actor_id: str
) -> bool:
    """Mail the invitation link; returns whether it was sent. Never raises: the link is shown anyway."""
    from app.config import settings

    if not settings.email_host:
        return False
    try:
        from app.utils.local_auth import send_tribe_invitation_email

        tribe_name = tribe_invitations.tribe_name(db, invitation.tribe_id)
        locale = app_welcome.preferred_locale(db, str(invitation.invitee_id), detect_language(request))
        app_token = app_welcome.start(db, invitation, locale)
        base = invitation_url(request, "").removesuffix(f"{tribe_invitations.INVITE_PATH}/")
        send_tribe_invitation_email(
            invitation.invitee_id,
            tribe_name,
            _display_name(request, actor_id),
            f"{invitation_url(request, token)}?m={tribe_invitations.mail_proof(token) or ''}",
            locale,
            member=app_welcome.mail_details(db, invitation),
            app_url=f"{base}/go/app/{app_token}" if app_token else None,
            reply_to=_mail_address(db, actor_id),
        )
        return True
    except Exception:  # noqa: BLE001 - the admin still gets the link to send by hand
        logger.warning("Could not send Tribe invitation mail for invitation %s", invitation.id)
        return False


@router.get("/{tribe_id}/invitations")
def list_invitations(request: Request, tribe_id: str, db: DbSession) -> list[dict[str, Any]]:
    actor_id = _current_user_id(request)
    _require_admin(db, tribe_id, actor_id)
    rows = (
        db.query(TribeInvitation)
        .filter(TribeInvitation.tribe_id == tribe_id)
        .order_by(TribeInvitation.created_at.desc())
        .all()
    )
    return [_invitation_payload(row) for row in rows]


@router.get("/invitations/pending")
def pending_invitations(request: Request, db: DbSession) -> list[dict[str, Any]]:
    identities = _identity_values(request)
    if not identities:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Authentication required")
    now = datetime.now(timezone.utc)
    rows = (
        db.query(TribeInvitation, Tribe)
        .join(Tribe, Tribe.id == TribeInvitation.tribe_id)
        .filter(
            TribeInvitation.accepted_at.is_(None),
            TribeInvitation.revoked_at.is_(None),
            TribeInvitation.expires_at > now,
        )
        .order_by(TribeInvitation.created_at.desc())
        .all()
    )
    return [
        _invitation_payload(invitation, tribe_name=tribe.name)
        for invitation, tribe in rows
        if invitation.invitee_id.strip().casefold() in identities
    ]


@router.post("/invitations/accept")
def accept_invitation(request: Request, body: InvitationAccept, db: DbSession) -> dict[str, Any]:
    user_id = _current_user_id(request)
    identities = _identity_values(request)
    invitation = tribe_invitations.find_open_invitation(db, body.token)
    if invitation is None or not tribe_invitations.is_addressed_to(invitation, identities):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Invitation not found or no longer valid")

    membership = tribe_invitations.accept(db, invitation, user_id)
    return {
        "accepted": True,
        "tenant_id": invitation.tenant_id,
        "tribe_id": invitation.tribe_id,
        "role": membership.role,
        "tribe_name": tribe_invitations.tribe_name(db, invitation.tribe_id),
    }


@router.post("/{tribe_id}/invitations/{invitation_id}/revoke")
def revoke_invitation(request: Request, tribe_id: str, invitation_id: int, db: DbSession) -> dict[str, bool]:
    actor_id = _current_user_id(request)
    _require_admin(db, tribe_id, actor_id)
    invitation = (
        db.query(TribeInvitation)
        .filter(TribeInvitation.id == invitation_id, TribeInvitation.tribe_id == tribe_id)
        .first()
    )
    if invitation is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Invitation not found")
    if invitation.accepted_at is not None:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Accepted invitations cannot be revoked")
    if invitation.revoked_at is None:
        invitation.revoked_at = datetime.now(timezone.utc)
        db.commit()
    return {"revoked": True}


def _connectable_member(db: Session, tribe_id: str, membership_id: int, actor_id: str) -> str:
    """Return the user id of a member of a Tribe that *actor_id* administers, or raise."""
    _require_admin(db, tribe_id, actor_id)
    member = (
        db.query(TribeMembership)
        .filter(TribeMembership.id == membership_id, TribeMembership.tribe_id == tribe_id)
        .first()
    )
    if member is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Tribe member not found")
    return str(member.user_id)


@router.post("/{tribe_id}/members/{membership_id}/app-login", status_code=status.HTTP_201_CREATED)
def create_member_app_login(request: Request, tribe_id: str, membership_id: int, db: DbSession) -> dict[str, Any]:
    """Create a one-time QR code that signs the app in as a member who has no login of their own (#1626).

    The page polls ``GET /api/qr-auth/challenge/{id}/status`` like for one's own phone.
    """
    from app.api.qr_auth import challenge_payload, https_base_url
    from app.middleware.audit_log import get_client_ip
    from app.utils.audit_service import record_event
    from app.utils.session_manager import create_qr_challenge

    actor_id = _current_user_id(request)
    member_id = _connectable_member(db, tribe_id, membership_id, actor_id)
    if not member_app_login.may_connect(db, actor_id, tribe_id, member_id):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="This person can sign in on their own and connects the app under Devices",
        )
    base_url = https_base_url(request)
    ip = get_client_ip(request)
    challenge = create_qr_challenge(db, member_id, ip_address=ip, created_by=actor_id, tribe_id=tribe_id)
    record_event(
        db,
        action="member_app_login_created",
        user=actor_id,
        resource_type="user",
        resource_id=member_id,
        ip_address=ip,
        details={"tribe_id": tribe_id, "challenge_id": challenge.id},
        severity="warning",
    )
    return challenge_payload(base_url, challenge)


@router.get("/{tribe_id}/members/{membership_id}/devices")
def list_member_devices(request: Request, tribe_id: str, membership_id: int, db: DbSession) -> list[dict[str, Any]]:
    """List the phones that admins of this Tribe connected for a member. Phones the member connected are not shown."""
    member_id = _connectable_member(db, tribe_id, membership_id, _current_user_id(request))
    return member_app_login.connected_devices(db, tribe_id, member_id)


@router.delete("/{tribe_id}/members/{membership_id}/devices/{token_id}")
def disconnect_member_device(
    request: Request, tribe_id: str, membership_id: int, token_id: int, db: DbSession
) -> dict[str, bool]:
    """Sign out a phone that an admin of this Tribe connected for a member."""
    from app.middleware.audit_log import get_client_ip
    from app.utils.audit_service import record_event

    actor_id = _current_user_id(request)
    member_id = _connectable_member(db, tribe_id, membership_id, actor_id)
    if not member_app_login.disconnect(db, tribe_id, member_id, token_id):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Device not found")
    record_event(
        db,
        action="member_app_login_revoked",
        user=actor_id,
        resource_type="user",
        resource_id=member_id,
        ip_address=get_client_ip(request),
        details={"tribe_id": tribe_id, "token_id": token_id},
    )
    return {"disconnected": True}


@router.patch("/{tribe_id}/members/{membership_id}")
def update_member_role(
    request: Request,
    tribe_id: str,
    membership_id: int,
    body: MembershipRoleUpdate,
    db: DbSession,
) -> dict[str, str]:
    actor_id = _current_user_id(request)
    _require_admin(db, tribe_id, actor_id)
    membership = (
        db.query(TribeMembership)
        .filter(TribeMembership.id == membership_id, TribeMembership.tribe_id == tribe_id)
        .first()
    )
    if membership is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Tribe member not found")
    if membership.role == "admin" and body.role != "admin":
        admin_count = (
            db.query(TribeMembership)
            .filter(TribeMembership.tribe_id == tribe_id, TribeMembership.role == "admin")
            .count()
        )
        if admin_count <= 1:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="A Tribe must retain an administrator")
    if membership.role != body.role:
        tribe_history.record_change(
            db,
            tribe_id,
            tribe_history.ROLE,
            actor=actor_id,
            target=membership.id,
            person=str(membership.user_id),
            before={"user_id": membership.user_id, "role": membership.role},
            after={"user_id": membership.user_id, "role": body.role},
        )
    membership.role = body.role
    db.commit()
    return {"user_id": membership.user_id, "role": membership.role}


@router.put("/{tribe_id}/members/{membership_id}/color")
def update_member_color(
    request: Request, tribe_id: str, membership_id: int, body: MemberColorUpdate, db: DbSession
) -> dict[str, str]:
    """Change a member's compartment colour (a Tribe admin for everyone, members for themselves).

    A colour belongs to one person: a taken one is refused as long as the Tribe has a free colour.
    """
    actor_id = _current_user_id(request)
    actor = _require_membership(db, tribe_id, actor_id)
    if actor.role != "admin" and actor.id != membership_id:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Tribe administrator access is required")
    if body.color not in TRIBE_COLORS:
        raise HTTPException(status_code=422, detail="Unknown colour")
    members = db.query(TribeMembership).filter(TribeMembership.tribe_id == tribe_id).all()
    membership = next((row for row in members if row.id == membership_id), None)
    if membership is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Tribe member not found")
    others = {row.color for row in members if row.id != membership_id}
    if body.color in others and len(others) < len(TRIBE_COLORS):
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Another member already has this colour")
    membership.color = body.color
    db.commit()
    return {"user_id": membership.user_id, "color": membership.color}


@router.get("/{tribe_id}/members/{membership_id}/departure")
def preview_departure(request: Request, tribe_id: str, membership_id: int, db: DbSession) -> dict[str, int]:
    """Say how many documents the others no longer see when this member is removed (Tribe admins only)."""
    _require_admin(db, tribe_id, _current_user_id(request))
    membership = (
        db.query(TribeMembership)
        .filter(TribeMembership.id == membership_id, TribeMembership.tribe_id == tribe_id)
        .first()
    )
    if membership is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Tribe member not found")
    return {"documents": count_visible_to_others(db, tribe_id, str(membership.user_id))}


@router.delete("/{tribe_id}/members/{membership_id}", status_code=status.HTTP_204_NO_CONTENT)
def remove_member(request: Request, tribe_id: str, membership_id: int, db: DbSession) -> None:
    actor_id = _current_user_id(request)
    _require_admin(db, tribe_id, actor_id)
    membership = (
        db.query(TribeMembership)
        .filter(TribeMembership.id == membership_id, TribeMembership.tribe_id == tribe_id)
        .first()
    )
    if membership is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Tribe member not found")
    if membership.role == "admin":
        admin_count = (
            db.query(TribeMembership)
            .filter(TribeMembership.tribe_id == tribe_id, TribeMembership.role == "admin")
            .count()
        )
        if admin_count <= 1:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="A Tribe must retain an administrator")
    try:
        departure = end_membership(db, membership, removed_by=actor_id)
    except DepartureError:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Nobody can leave their personal space")
    db.commit()
    refresh_search(db, departure)


def _tribe_ai_settings_payload(db: Session, tribe_id: str) -> dict[str, Any]:
    from app.utils.ai_consent import default_ai_enabled

    row = db.query(TribeSettings).filter(TribeSettings.tribe_id == tribe_id).first()
    choice = row.ai_default_enabled if row is not None else None
    return {
        "tribe_id": tribe_id,
        "ai_default_enabled": choice,
        "ai_default_effective": default_ai_enabled() if choice is None else bool(choice),
        "tribe_source_ai_policy": (row.tribe_source_ai_policy if row is not None else None) or "default_on",
    }


@router.get("/{tribe_id}/ai-settings")
def get_tribe_ai_settings(request: Request, tribe_id: str, db: DbSession) -> dict[str, Any]:
    """Return the Tribe's AI settings. Members can read them; other Tribes cannot see them."""
    user_id = _current_user_id(request)
    _require_membership(db, tribe_id, user_id)
    return _tribe_ai_settings_payload(db, tribe_id)


@router.put("/{tribe_id}/ai-settings")
def update_tribe_ai_settings(
    request: Request, tribe_id: str, body: TribeAISettingsUpdate, db: DbSession
) -> dict[str, Any]:
    """Set the Tribe's AI default and the AI policy for its shared sources (Tribe admins only)."""
    actor_id = _current_user_id(request)
    _require_admin(db, tribe_id, actor_id)
    row = db.query(TribeSettings).filter(TribeSettings.tribe_id == tribe_id).first()
    if row is None:
        row = TribeSettings(tribe_id=tribe_id)
        db.add(row)
    if "ai_default_enabled" in body.model_fields_set:
        row.ai_default_enabled = body.ai_default_enabled
    old_policy = row.tribe_source_ai_policy or tribe_history.DEFAULT_POLICY
    if body.tribe_source_ai_policy is not None and body.tribe_source_ai_policy != old_policy:
        tribe_history.record_change(
            db,
            tribe_id,
            tribe_history.AI_POLICY,
            actor=actor_id,
            before={"policy": old_policy},
            after={"policy": body.tribe_source_ai_policy},
        )
    if body.tribe_source_ai_policy is not None:
        row.tribe_source_ai_policy = body.tribe_source_ai_policy
    row.updated_by = actor_id
    db.commit()
    return _tribe_ai_settings_payload(db, tribe_id)


class TribeDeliverySettings(BaseModel):
    """Where letters for other members are filed."""

    file_owner_copies: bool = Field(
        description="Also file a letter that is only for other members in the storage of the person who scanned it."
    )


@router.get("/{tribe_id}/delivery-settings")
def get_tribe_delivery_settings(request: Request, tribe_id: str, db: DbSession) -> dict[str, Any]:
    """Return where the Tribe files letters for other members. Members can read it; other Tribes cannot see it."""
    _require_membership(db, tribe_id, _current_user_id(request))
    stored = db.query(TribeSettings.file_owner_copies).filter(TribeSettings.tribe_id == tribe_id).scalar()
    return {"tribe_id": tribe_id, "file_owner_copies": stored is not False}


@router.put("/{tribe_id}/delivery-settings")
def update_tribe_delivery_settings(
    request: Request, tribe_id: str, body: TribeDeliverySettings, db: DbSession
) -> dict[str, Any]:
    """Set where letters for other members are filed (Tribe admins only). Files that are already filed stay."""
    actor_id = _current_user_id(request)
    _require_admin(db, tribe_id, actor_id)
    row = db.query(TribeSettings).filter(TribeSettings.tribe_id == tribe_id).first()
    if row is None:
        row = TribeSettings(tribe_id=tribe_id)
        db.add(row)
    row.file_owner_copies = body.file_owner_copies
    row.updated_by = actor_id
    db.commit()
    return {"tribe_id": tribe_id, "file_owner_copies": body.file_owner_copies}


class TribeTopicList(BaseModel):
    """Default topic folders for members without their own list (#1609), and the default filing structure (#1617)."""

    topics: list[str] = Field(default_factory=list, max_length=60)
    filing_structure: str | None = Field(default=None, max_length=20)


@router.get("/{tribe_id}/topic-folders")
def get_tribe_topic_folders(request: Request, tribe_id: str, db: DbSession) -> dict[str, Any]:
    """Return the Tribe's default topic list. Members can read it; other Tribes cannot see it."""
    from app.utils.default_tree import tribe_structure
    from app.utils.topic_folders import tribe_topics

    _require_membership(db, tribe_id, _current_user_id(request))
    return {
        "tribe_id": tribe_id,
        "topics": tribe_topics(db, tribe_id),
        "filing_structure": tribe_structure(db, tribe_id),
    }


@router.put("/{tribe_id}/topic-folders")
def update_tribe_topic_folders(request: Request, tribe_id: str, body: TribeTopicList, db: DbSession) -> dict[str, Any]:
    """Set the Tribe's default topic list (Tribe admins only). Members with their own list keep theirs."""
    from app.utils.default_tree import clean_structure
    from app.utils.topic_folders import TopicListError, clean_topics, dump

    actor_id = _current_user_id(request)
    _require_admin(db, tribe_id, actor_id)
    try:
        topics = clean_topics(body.topics)
        structure = clean_structure(body.filing_structure)
    except (TopicListError, ValueError) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None
    row = db.query(TribeSettings).filter(TribeSettings.tribe_id == tribe_id).first()
    if row is None:
        row = TribeSettings(tribe_id=tribe_id)
        db.add(row)
    row.topic_folders = dump(topics)
    if body.filing_structure is not None:
        row.filing_structure = structure
    row.updated_by = actor_id
    db.commit()
    return {"tribe_id": tribe_id, "topics": topics, "filing_structure": row.filing_structure}


# ---------------------------------------------------------------------------
# AI key per Tribe (#1431)
# ---------------------------------------------------------------------------


def _is_instance_admin(request: Request) -> bool:
    from app.auth import get_admin_user

    return get_admin_user(request) is not None


def _tribe_ai_key_payload(db: Session, tribe_id: str, *, can_edit_own: bool, can_edit_instance: bool) -> dict[str, Any]:
    from app.utils.user_ai import BYOK_PROVIDERS, TRIBE_KEY_PROVIDERS, byok_enabled, key_hint, model_choices

    row = db.query(TribeSettings).filter(TribeSettings.tribe_id == tribe_id).first()
    provider = row.ai_key_provider if row is not None else None
    hint = None
    if row is not None and row.ai_key_encrypted:
        from app.utils.encryption import decrypt_value

        plain = decrypt_value(row.ai_key_encrypted)
        hint = key_hint(plain) if plain and not plain.startswith("enc:") else "…"
    return {
        "tribe_id": tribe_id,
        "configured": bool(provider and row is not None and row.ai_key_encrypted),
        "provider": provider,
        "provider_label": TRIBE_KEY_PROVIDERS.get(provider or "", None),
        "model": row.ai_key_model if row is not None else None,
        "key_hint": hint,
        "can_edit": can_edit_own or can_edit_instance,
        "can_set_instance_key": can_edit_instance,
        "choices": [
            {"provider": p, "label": BYOK_PROVIDERS[p], "models": models}
            for p, models in (model_choices().items() if byok_enabled() else [])
        ],
    }


def _key_access(request: Request, db: Session, tribe_id: str) -> tuple[str, bool, bool]:
    """Return ``(actor, is_tribe_admin, is_instance_admin)``; 404 when the actor may not see the Tribe."""
    actor_id = _current_user_id(request)
    if db.get(Tribe, tribe_id) is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Tribe not found")
    membership = _membership(db, tribe_id, actor_id)
    instance_admin = _is_instance_admin(request)
    if membership is None and not instance_admin:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Tribe not found")
    return actor_id, membership is not None and membership.role == "admin", instance_admin


def _own_key_allowed(db: Session, tribe_id: str, actor_id: str, tribe_admin: bool) -> bool:
    tribe = db.get(Tribe, tribe_id)
    personal = tribe is not None and tribe_id == personal_tribe_id(actor_id, tribe.tenant_id)
    return tribe_admin and not personal


@router.get("/{tribe_id}/ai-key")
def get_tribe_ai_key(request: Request, tribe_id: str, db: DbSession) -> dict[str, Any]:
    """Show which AI key the Tribe uses (never the key itself, only a short hint)."""
    actor_id, tribe_admin, instance_admin = _key_access(request, db, tribe_id)
    return _tribe_ai_key_payload(
        db,
        tribe_id,
        can_edit_own=_own_key_allowed(db, tribe_id, actor_id, tribe_admin),
        can_edit_instance=instance_admin,
    )


@router.put("/{tribe_id}/ai-key")
def update_tribe_ai_key(request: Request, tribe_id: str, body: TribeAIKeyUpdate, db: DbSession) -> dict[str, Any]:
    """Store the Tribe's AI key.

    ``openai``/``anthropic``: a Tribe admin stores the Tribe's own provider key and
    picks an offered model (not for personal Tribes: accounts use their profile).
    ``instance``: an instance admin stores a separate key for the instance's AI
    endpoint (e.g. a LiteLLM key routing to another provider account) and may set
    a model or alias for the Tribe.
    """
    from app.utils.encryption import encrypt_value
    from app.utils.user_ai import byok_enabled, validate_choice

    actor_id, tribe_admin, instance_admin = _key_access(request, db, tribe_id)
    own_allowed = _own_key_allowed(db, tribe_id, actor_id, tribe_admin)
    row = db.query(TribeSettings).filter(TribeSettings.tribe_id == tribe_id).first()

    if body.provider == "instance":
        if not instance_admin:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Only instance admins can set this key")
    else:
        if not own_allowed:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Tribe administrator access is required")
        if row is not None and row.ai_key_provider == "instance" and not instance_admin:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN, detail="This Tribe's AI key is managed by the instance admin"
            )
        if not byok_enabled():
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Own AI keys are not enabled here.")
        try:
            validate_choice(body.provider, body.model or "")
        except ValueError as exc:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc

    has_key = row is not None and bool(row.ai_key_encrypted) and row.ai_key_provider == body.provider
    if body.api_key is None and not has_key:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="An API key is required")
    if row is None:
        row = TribeSettings(tribe_id=tribe_id)
        db.add(row)
    if body.api_key is not None:
        row.ai_key_encrypted = encrypt_value(body.api_key.strip())
    row.ai_key_provider = body.provider
    row.ai_key_model = body.model or None
    row.ai_key_set_by = actor_id
    row.updated_by = actor_id
    db.commit()
    return _tribe_ai_key_payload(db, tribe_id, can_edit_own=own_allowed, can_edit_instance=instance_admin)


@router.delete("/{tribe_id}/ai-key")
def delete_tribe_ai_key(request: Request, tribe_id: str, db: DbSession) -> dict[str, Any]:
    """Remove the Tribe's AI key; members use the instance key again (or their own)."""
    actor_id, tribe_admin, instance_admin = _key_access(request, db, tribe_id)
    own_allowed = _own_key_allowed(db, tribe_id, actor_id, tribe_admin)
    row = db.query(TribeSettings).filter(TribeSettings.tribe_id == tribe_id).first()
    if row is not None and row.ai_key_provider:
        allowed = instance_admin if row.ai_key_provider == "instance" else (own_allowed or instance_admin)
        if not allowed:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Not allowed to remove this key")
        row.ai_key_provider = None
        row.ai_key_model = None
        row.ai_key_encrypted = None
        row.ai_key_set_by = actor_id
        row.updated_by = actor_id
        db.commit()
    elif not (own_allowed or instance_admin):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Tribe administrator access is required")
    return _tribe_ai_key_payload(db, tribe_id, can_edit_own=own_allowed, can_edit_instance=instance_admin)
