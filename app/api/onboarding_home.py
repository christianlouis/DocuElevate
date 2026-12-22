"""First-run steps that exist only on an installation at home (#1723).

Routes:
  POST /api/onboarding/admin-account  replace the start password with an own admin account
  POST /api/onboarding/ai             check an AI provider and use it when it answers

Errors carry a code such as ``email_taken`` in ``detail``; the page holds the translated text.
"""

from __future__ import annotations

import importlib.util
import logging
from typing import Annotated, Any, Literal
from urllib.parse import urlsplit

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.auth import get_current_user, require_admin
from app.database import get_db
from app.middleware.audit_log import get_client_ip
from app.services.bootstrap_admin import BootstrapAdminError, needs_own_admin_account, replace_bootstrap_admin
from app.utils.features import home_mode
from app.utils.local_auth import build_session_user
from app.utils.user_ai import build_user_provider, validate_choice
from app.utils.user_scope import get_current_owner_id

logger = logging.getLogger(__name__)


def _require_home_mode() -> None:
    if not home_mode():
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not Found")


router = APIRouter(prefix="/onboarding", tags=["onboarding"], dependencies=[Depends(_require_home_mode)])

DbSession = Annotated[Session, Depends(get_db)]
AdminUser = Annotated[dict, Depends(require_admin)]

_OPENAI_BASE_URL = "https://api.openai.com/v1"
_LOCAL_TIMEOUT_SECONDS = 10


class AdminAccountBody(BaseModel):
    """The own admin account that replaces the start password."""

    display_name: str = Field(default="", max_length=255)
    email: str = Field(max_length=255, pattern=r"^\s*[^@\s]+@[^@\s]+\s*$")
    password: str = Field(min_length=8, max_length=128)
    password_confirm: str = Field(max_length=128)


class AISetupBody(BaseModel):
    """An AI provider with a key, or a local Ollama server."""

    kind: Literal["key", "local"]
    provider: str = Field(default="", max_length=20)
    model: str = Field(min_length=1, max_length=100)
    api_key: str = Field(default="", max_length=512)
    base_url: str = Field(default="", max_length=500)


@router.post("/admin-account", summary="Replace the start password with an own admin account")
def create_admin_account(request: Request, body: AdminAccountBody, db: DbSession, _admin: AdminUser) -> dict[str, Any]:
    """Create the account, move everything of the bootstrap admin to it and sign the person in with it."""
    user = get_current_user(request)
    old_owner = get_current_owner_id(request)
    if not old_owner or not needs_own_admin_account(db, user):
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="not_needed")
    if body.password != body.password_confirm:
        raise HTTPException(status_code=422, detail="password_mismatch")
    try:
        account = replace_bootstrap_admin(
            db, old_owner=old_owner, email=body.email, display_name=body.display_name, password=body.password
        )
    except BootstrapAdminError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=exc.code) from exc

    # The old session is revoked by now. Without a new one the person signs in with the new account.
    request.session.pop("user", None)
    request.session.pop("_session_token", None)
    try:
        from app.utils.audit_service import record_event
        from app.utils.session_manager import create_session

        client_ip = get_client_ip(request)
        record_event(db, action="bootstrap_admin_replaced", user=str(account.email), ip_address=client_ip)
        session = create_session(
            db, user_id=str(account.email), ip_address=client_ip, user_agent=request.headers.get("user-agent")
        )
        request.session["user"] = build_session_user(account)
        request.session["_session_token"] = session.session_token
    except Exception:
        db.rollback()
        logger.warning("The new admin account exists, but its first session could not be created", exc_info=True)
        return {"success": True, "redirect_url": "/login"}
    return {"success": True, "redirect_url": "/onboarding"}


def _check_local(base_url: str, model: str) -> dict[str, str]:
    """Ask an Ollama server for its models. It runs on the home network, so private addresses are expected."""
    url = base_url.strip().rstrip("/").removesuffix("/v1")
    parts = urlsplit(url)
    if parts.scheme not in {"http", "https"} or not parts.hostname or parts.username or parts.query:
        raise HTTPException(status_code=422, detail="local_address")
    try:
        response = httpx.get(f"{url}/api/tags", timeout=_LOCAL_TIMEOUT_SECONDS)
        response.raise_for_status()
        names = {str(entry["name"]) for entry in response.json()["models"]}
    except Exception as exc:
        logger.info("Local AI check failed: %s", type(exc).__name__)
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail="local_unreachable") from exc
    if model not in names and f"{model}:latest" not in names:
        raise HTTPException(status_code=422, detail="local_model_missing")
    values = {"ollama_base_url": url, "ai_model": model}
    if importlib.util.find_spec("onnxruntime") is not None:
        values["embedding_provider"] = "local"  # Otherwise search by meaning would need a cloud service.
    return {**values, "ai_provider": "ollama"}


def _check_key(provider: str, model: str, api_key: str) -> dict[str, str]:
    """Send one short test prompt with the key. No document data leaves the installation."""
    try:
        validate_choice(provider, model)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail="provider") from exc
    if len(api_key) < 8:
        raise HTTPException(status_code=422, detail="key_missing")
    try:
        build_user_provider({"provider": provider, "model": model, "api_key": api_key}).chat_completion(
            [{"role": "user", "content": "Reply with the single word OK."}], model
        )
    except Exception as exc:
        logger.info("AI key check failed: %s", type(exc).__name__)
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail="key_rejected") from exc
    values = {f"{provider}_api_key": api_key}
    if provider == "openai":
        values["openai_base_url"] = _OPENAI_BASE_URL
    return {**values, "ai_model": model, "ai_provider": provider}


@router.post("/ai", summary="Check an AI provider and use it when it answers")
def set_up_ai(request: Request, body: AISetupBody, db: DbSession, admin: AdminUser) -> dict[str, Any]:
    """Store the provider for the whole installation. Nothing is stored when the check fails."""
    from app.utils.settings_service import save_setting_to_db
    from app.utils.settings_sync import notify_settings_updated

    model = body.model.strip()
    if body.kind == "local":
        values = _check_local(body.base_url, model)
    else:
        values = _check_key(body.provider, model, body.api_key.strip())
    changed_by = str(admin.get("preferred_username") or admin.get("email") or "admin")
    # The provider comes last, so a failed write never activates a provider without its key.
    for key, value in values.items():
        if not save_setting_to_db(db, key, value, changed_by=changed_by):
            raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="not_saved")
    notify_settings_updated()
    return {"success": True, "provider": values["ai_provider"], "model": model}
