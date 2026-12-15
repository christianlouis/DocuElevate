"""Bring your own AI key: an account stores its own provider key and picks a model.

Routes:
  GET    /api/profile/ai-key       — current choice (provider, model, key hint) and the offered models
  PUT    /api/profile/ai-key       — store provider, model and (new) API key
  DELETE /api/profile/ai-key       — remove the own key; the instance provider is used again
  POST   /api/profile/ai-key/test  — send a tiny test prompt (no document data) with the stored key

The key is stored encrypted and never returned; responses only carry a short hint (``…a1b2``).
"""

from __future__ import annotations

import json
import logging
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.api.profile import _get_or_create_profile, _get_user_id
from app.auth import require_login
from app.database import get_db
from app.models import UserProfile
from app.utils.user_ai import (
    BYOK_PROVIDERS,
    build_user_provider,
    byok_enabled,
    key_hint,
    model_choices,
    validate_choice,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/profile/ai-key", tags=["profile"])

DbSession = Annotated[Session, Depends(get_db)]


class AIKeyUpdate(BaseModel):
    """Body for PUT /api/profile/ai-key."""

    provider: str = Field(..., max_length=20, description="openai or anthropic")
    model: str = Field(..., max_length=100, description="One of the offered models for this provider")
    api_key: str | None = Field(
        default=None,
        min_length=8,
        max_length=512,
        description="The provider API key. May be omitted to change only the model of an already stored key.",
    )


def _state(profile: UserProfile) -> dict[str, Any]:
    from app.utils.encryption import decrypt_value

    hint = None
    if profile.ai_byok_api_key:
        plain = decrypt_value(profile.ai_byok_api_key)  # type: ignore[arg-type]
        hint = key_hint(plain) if plain and not plain.startswith("enc:") else "…"
    choices = model_choices()
    return {
        "enabled": byok_enabled(),
        "configured": bool(profile.ai_byok_provider and profile.ai_byok_model and profile.ai_byok_api_key),
        "provider": profile.ai_byok_provider,
        "model": profile.ai_byok_model,
        "key_hint": hint,
        "choices": [
            {"provider": provider, "label": BYOK_PROVIDERS[provider], "models": models}
            for provider, models in choices.items()
        ],
    }


def _require_byok() -> None:
    if not byok_enabled():
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Own AI keys are not enabled here.")


@router.get("")
@require_login
async def get_ai_key(request: Request, db: DbSession) -> dict[str, Any]:
    """Return the account's own AI provider choice (never the key itself)."""
    profile = _get_or_create_profile(db, _get_user_id(request))
    return _state(profile)


@router.put("")
@require_login
async def put_ai_key(body: AIKeyUpdate, request: Request, db: DbSession) -> dict[str, Any]:
    """Store the account's provider, model and API key."""
    _require_byok()
    from app.utils.encryption import encrypt_value

    profile = _get_or_create_profile(db, _get_user_id(request))
    provider = body.provider.strip().lower()
    model = body.model.strip()
    try:
        validate_choice(provider, model)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)) from exc

    new_key = (body.api_key or "").strip()
    if not new_key and (not profile.ai_byok_api_key or profile.ai_byok_provider != provider):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Please enter the API key for this provider.",
        )
    if new_key:
        encrypted = encrypt_value(new_key)
        if not encrypted or not encrypted.startswith("enc:"):
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Keys cannot be stored safely on this instance (encryption is not configured).",
            )
        profile.ai_byok_api_key = encrypted  # type: ignore[assignment]
    profile.ai_byok_provider = provider  # type: ignore[assignment]
    profile.ai_byok_model = model  # type: ignore[assignment]
    try:
        db.commit()
        db.refresh(profile)
    except Exception:
        db.rollback()
        raise
    logger.info("An account stored its own AI key (provider=%s, model=%s)", provider, model)
    return _state(profile)


@router.delete("")
@require_login
async def delete_ai_key(request: Request, db: DbSession) -> dict[str, Any]:
    """Remove the account's own key; its AI calls use the instance provider again."""
    profile = _get_or_create_profile(db, _get_user_id(request))
    profile.ai_byok_provider = None  # type: ignore[assignment]
    profile.ai_byok_model = None  # type: ignore[assignment]
    profile.ai_byok_api_key = None  # type: ignore[assignment]
    try:
        db.commit()
        db.refresh(profile)
    except Exception:
        db.rollback()
        raise
    logger.info("An account removed its own AI key")
    return _state(profile)


@router.post("/test")
@require_login
async def test_ai_key(request: Request, db: DbSession) -> dict[str, Any]:
    """Send a short test prompt with the stored key. No document data is sent."""
    _require_byok()
    import asyncio

    from app.utils.user_ai import user_ai_config

    config = user_ai_config(_get_user_id(request), db=db)
    if config is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="No own AI key is stored.")
    provider = build_user_provider(config)
    messages = [{"role": "user", "content": "Reply with the single word OK."}]
    try:
        reply = await asyncio.to_thread(provider.chat_completion, messages, config["model"])
    except Exception as exc:  # noqa: BLE001 - report without leaking the key
        logger.info("Own AI key test failed: %s", type(exc).__name__)
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=f"The provider rejected the request ({type(exc).__name__}). Check the key and the model.",
        ) from exc
    return {"ok": True, "provider": config["provider"], "model": config["model"], "reply": reply[:40]}


# ---------------------------------------------------------------------------
# Own cloud OCR credentials
# ---------------------------------------------------------------------------

ocr_router = APIRouter(prefix="/profile/ocr-key", tags=["profile"])


class OCRKeyUpdate(BaseModel):
    """Body for PUT /api/profile/ocr-key. Empty secret fields keep the stored value."""

    provider: str = Field(..., max_length=20)
    values: dict[str, str] = Field(default_factory=dict)


def _ocr_state(profile: UserProfile) -> dict[str, Any]:
    from app.utils.encryption import decrypt_value
    from app.utils.user_ai import OCR_BYOK_FIELDS, ocr_byok_enabled, public_ocr_values

    shown: dict[str, str] = {}
    if profile.ocr_byok_provider and profile.ocr_byok_config:
        plain = decrypt_value(profile.ocr_byok_config)  # type: ignore[arg-type]
        if plain and not plain.startswith("enc:"):
            shown = public_ocr_values(str(profile.ocr_byok_provider), json.loads(plain))
    return {
        "enabled": ocr_byok_enabled(),
        "configured": bool(profile.ocr_byok_provider and profile.ocr_byok_config),
        "provider": profile.ocr_byok_provider,
        "values": shown,
        "providers": [
            {
                "provider": name,
                "label": spec["label"],
                "fields": [{"name": field, "secret": meta["secret"]} for field, meta in spec["fields"].items()],
            }
            for name, spec in OCR_BYOK_FIELDS.items()
        ],
    }


@ocr_router.get("")
@require_login
async def get_ocr_key(request: Request, db: DbSession) -> dict[str, Any]:
    """Return the account's own OCR provider choice (secret values only as hints)."""
    return _ocr_state(_get_or_create_profile(db, _get_user_id(request)))


@ocr_router.put("")
@require_login
async def put_ocr_key(body: OCRKeyUpdate, request: Request, db: DbSession) -> dict[str, Any]:
    """Store the account's own cloud OCR credentials."""
    from app.utils.encryption import decrypt_value, encrypt_value
    from app.utils.user_ai import OCR_BYOK_FIELDS, ocr_byok_enabled, validate_ocr_config

    if not ocr_byok_enabled():
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Own keys are not enabled here.")
    profile = _get_or_create_profile(db, _get_user_id(request))
    provider = body.provider.strip().lower()
    values = {k: v for k, v in body.values.items() if isinstance(v, str)}
    # Keep stored secrets the user left empty (same provider only).
    if provider == profile.ocr_byok_provider and profile.ocr_byok_config and provider in OCR_BYOK_FIELDS:
        stored_plain = decrypt_value(profile.ocr_byok_config)  # type: ignore[arg-type]
        stored = json.loads(stored_plain) if stored_plain and not stored_plain.startswith("enc:") else {}
        for field, meta in OCR_BYOK_FIELDS[provider]["fields"].items():
            if meta["secret"] and not values.get(field, "").strip() and stored.get(field):
                values[field] = stored[field]
    try:
        clean = validate_ocr_config(provider, values)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)) from exc
    encrypted = encrypt_value(json.dumps(clean))
    if not encrypted or not encrypted.startswith("enc:"):
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Keys cannot be stored safely on this instance (encryption is not configured).",
        )
    profile.ocr_byok_provider = provider  # type: ignore[assignment]
    profile.ocr_byok_config = encrypted  # type: ignore[assignment]
    try:
        db.commit()
        db.refresh(profile)
    except Exception:
        db.rollback()
        raise
    logger.info("An account stored its own OCR credentials (provider=%s)", provider)
    return _ocr_state(profile)


@ocr_router.delete("")
@require_login
async def delete_ocr_key(request: Request, db: DbSession) -> dict[str, Any]:
    """Remove the account's own OCR credentials; the instance's OCR is used again."""
    profile = _get_or_create_profile(db, _get_user_id(request))
    profile.ocr_byok_provider = None  # type: ignore[assignment]
    profile.ocr_byok_config = None  # type: ignore[assignment]
    try:
        db.commit()
        db.refresh(profile)
    except Exception:
        db.rollback()
        raise
    logger.info("An account removed its own OCR credentials")
    return _ocr_state(profile)
