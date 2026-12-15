"""Bring your own AI key: an account can use its own provider account and model.

When an account stores its own API key, every AI chat call made for that
account (metadata, refinement, translation, quality checks, the boundary check
for multi-document scans, document chat) goes to that provider with that key
and the chosen model, instead of the instance's AI provider. The account pays
its provider directly and its document text never passes the instance's AI
account.

Only providers with a fixed public endpoint are offered, so a user cannot point
the worker at an arbitrary host. The models offered per provider come from
``AI_BYOK_MODEL_CHOICES``.

Embeddings (semantic search) keep using the instance's embedding model so all
vectors share one space. Accounts that do not want that can turn AI off.
"""

from __future__ import annotations

import json
import logging
from typing import Any

from app.config import settings

logger = logging.getLogger(__name__)

BYOK_PROVIDERS: dict[str, str] = {
    "openai": "OpenAI",
    "anthropic": "Anthropic",
}

DEFAULT_MODEL_CHOICES: dict[str, list[str]] = {
    "openai": ["gpt-6-luna", "gpt-5.6-luna"],
    "anthropic": ["claude-haiku-5-5", "claude-sonnet-5-5"],
}


def model_choices() -> dict[str, list[str]]:
    """Return the models an account may pick, per provider."""
    raw = getattr(settings, "ai_byok_model_choices", None)
    if not raw:
        return {k: list(v) for k, v in DEFAULT_MODEL_CHOICES.items()}
    try:
        data = json.loads(raw) if isinstance(raw, str) else raw
    except (TypeError, ValueError):
        logger.warning("AI_BYOK_MODEL_CHOICES is not valid JSON; using the defaults")
        return {k: list(v) for k, v in DEFAULT_MODEL_CHOICES.items()}
    if not isinstance(data, dict):
        return {k: list(v) for k, v in DEFAULT_MODEL_CHOICES.items()}
    choices: dict[str, list[str]] = {}
    for provider, models in data.items():
        if provider in BYOK_PROVIDERS and isinstance(models, list):
            clean = [str(m).strip() for m in models if str(m).strip()]
            if clean:
                choices[provider] = clean
    return choices


def byok_enabled() -> bool:
    """Return whether accounts may bring their own AI key on this instance."""
    return bool(getattr(settings, "ai_byok_enabled", True)) and bool(model_choices())


def validate_choice(provider: str, model: str) -> None:
    """Raise ``ValueError`` when *provider*/*model* is not on the offered list."""
    choices = model_choices()
    if provider not in choices:
        raise ValueError(f"Unsupported provider: {provider}")
    if model not in choices[provider]:
        raise ValueError(f"Model {model!r} is not offered for {BYOK_PROVIDERS[provider]}")


def key_hint(api_key: str) -> str:
    """Return a short, non-secret hint such as ``…a1b2`` for display."""
    tail = api_key.strip()[-4:]
    return f"…{tail}" if len(api_key.strip()) > 8 else "…"


def user_ai_config(owner_id: str | None, db: Any = None) -> dict[str, str] | None:
    """Return ``{"provider", "model", "api_key"}`` for an account with its own key, else ``None``."""
    if not owner_id or not byok_enabled():
        return None
    from app.models import UserProfile
    from app.utils.encryption import decrypt_value

    def _load(session: Any) -> Any:
        return (
            session.query(UserProfile.ai_byok_provider, UserProfile.ai_byok_model, UserProfile.ai_byok_api_key)
            .filter(UserProfile.user_id == owner_id)
            .first()
        )

    if db is not None:
        row = _load(db)
    else:
        from app.database import SessionLocal

        with SessionLocal() as own_db:
            row = _load(own_db)
    if row is None or not row[0] or not row[1] or not row[2]:
        return None
    provider, model, stored_key = row
    if provider not in model_choices():
        return None
    api_key = decrypt_value(stored_key)
    if not api_key or api_key.startswith("enc:"):
        logger.warning("Stored AI key of an account could not be decrypted; using no AI for it")
        raise RuntimeError("The account's own AI key could not be decrypted")
    return {"provider": provider, "model": model, "api_key": api_key}


def build_user_provider(config: dict[str, str]) -> Any:
    """Create the AI provider for an account's own key; every call uses the account's model."""
    from app.utils.ai_provider import AnthropicProvider, OpenAIProvider

    provider_name = config["provider"]
    provider: Any
    if provider_name == "openai":
        provider = OpenAIProvider(api_key=config["api_key"], base_url="https://api.openai.com/v1")
    elif provider_name == "anthropic":
        provider = AnthropicProvider(api_key=config["api_key"])
    else:  # pragma: no cover - guarded by model_choices()
        raise ValueError(f"Unsupported provider: {provider_name}")
    provider._forced_model = config["model"]
    provider._byok = True
    return provider
