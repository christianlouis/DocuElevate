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
    return {"provider": provider, "model": model, "api_key": _decrypt_key(stored_key, "an account")}


#: Key kinds a Tribe can hold: an own provider account, or a separate key for the instance's AI endpoint.
TRIBE_KEY_PROVIDERS: dict[str, str] = {**BYOK_PROVIDERS, "instance": "Instance AI endpoint"}


def _decrypt_key(stored_key: str, what: str) -> str:
    from app.utils.encryption import decrypt_value

    api_key = decrypt_value(stored_key)
    if not api_key or api_key.startswith("enc:"):
        logger.warning("Stored AI key of %s could not be decrypted; using no AI for it", what)
        raise RuntimeError(f"The AI key of {what} could not be decrypted")
    return api_key


def _tribe_key_usable(provider: str | None, model: str | None) -> bool:
    if provider == "instance":
        return True
    return bool(provider in model_choices() and model and byok_enabled())


def tribe_ai_config(owner_id: str | None, db: Any = None, tribe_id: str | None = None) -> dict[str, str] | None:
    """Return the AI key of a Tribe the account belongs to, else ``None``.

    With *tribe_id* (the file's Tribe), that Tribe's key is used when it has one
    and the account is a member. Otherwise the account's Tribes are tried, its
    personal Tribe first, then the others in the order the account joined them.
    """
    if not owner_id:
        return None
    from app.models import TribeMembership, TribeSettings
    from app.utils.tribe_scope import personal_tribe_id

    def _load(session: Any) -> list[Any]:
        rows = (
            session.query(
                TribeMembership.tribe_id,
                TribeMembership.tenant_id,
                TribeSettings.ai_key_provider,
                TribeSettings.ai_key_model,
                TribeSettings.ai_key_encrypted,
            )
            .join(TribeSettings, TribeSettings.tribe_id == TribeMembership.tribe_id)
            .filter(TribeMembership.user_id == owner_id, TribeSettings.ai_key_provider.isnot(None))
            .order_by(TribeMembership.id)
            .all()
        )
        return list(rows)

    if db is not None:
        rows = _load(db)
    else:
        from app.database import SessionLocal

        with SessionLocal() as own_db:
            rows = _load(own_db)
    rows = [r for r in rows if r[4] and _tribe_key_usable(r[2], r[3])]
    if not rows:
        return None

    def _rank(row: Any) -> int:
        if tribe_id and row[0] == tribe_id:
            return 0
        if row[0] == personal_tribe_id(owner_id, row[1]):
            return 1
        return 2

    chosen = sorted(rows, key=_rank)[0]  # sorted() is stable, so join order breaks ties
    return {
        "provider": chosen[2],
        "model": chosen[3] or "",
        "api_key": _decrypt_key(chosen[4], "a Tribe"),
        "tribe_id": chosen[0],
        "source": "tribe",
    }


def effective_ai_config(owner_id: str | None, db: Any = None, tribe_id: str | None = None) -> dict[str, str] | None:
    """Return the AI key to use for an account: its own key, else its Tribe's key, else ``None`` (instance)."""
    own = user_ai_config(owner_id, db=db)
    if own is not None:
        return own
    return tribe_ai_config(owner_id, db=db, tribe_id=tribe_id)


def build_user_provider(config: dict[str, str]) -> Any:
    """Create the AI provider for an own or Tribe key; every call uses the chosen model."""
    from app.utils.ai_provider import AnthropicProvider, OpenAIProvider, instance_provider

    provider_name = config["provider"]
    provider: Any
    if provider_name == "instance":
        provider = instance_provider(api_key=config["api_key"])
        if config.get("model"):
            provider._forced_model = config["model"]
        provider._byok = True
        return provider
    if provider_name == "openai":
        provider = OpenAIProvider(api_key=config["api_key"], base_url="https://api.openai.com/v1")
    elif provider_name == "anthropic":
        provider = AnthropicProvider(api_key=config["api_key"])
    else:  # pragma: no cover - guarded by model_choices()
        raise ValueError(f"Unsupported provider: {provider_name}")
    provider._forced_model = config["model"]
    provider._byok = True
    # The "instance" key above is a second key of the operator; only these are paid by somebody else.
    provider._own_account = True
    return provider


# ---------------------------------------------------------------------------
# Own cloud OCR credentials
# ---------------------------------------------------------------------------

#: Fields per OCR provider. ``secret`` fields are never returned to the browser.
OCR_BYOK_FIELDS: dict[str, dict[str, Any]] = {
    "azure": {
        "label": "Microsoft Azure Document Intelligence",
        "fields": {"azure_endpoint": {"secret": False}, "azure_ai_key": {"secret": True}},
    },
    "mistral": {
        "label": "Mistral OCR",
        "fields": {"mistral_api_key": {"secret": True}},
    },
    "google_docai": {
        "label": "Google Cloud Document AI",
        "fields": {
            "google_docai_project_id": {"secret": False},
            "google_docai_processor_id": {"secret": False},
            "google_docai_location": {"secret": False},
            "google_docai_credentials_json": {"secret": True},
        },
    },
    "aws_textract": {
        "label": "Amazon Textract",
        "fields": {
            "aws_region": {"secret": False},
            "aws_access_key_id": {"secret": False},
            "aws_secret_access_key": {"secret": True},
        },
    },
}

_AZURE_HOST_SUFFIXES = (".cognitiveservices.azure.com", ".api.cognitive.microsoft.com")
_AWS_REGION_RE = r"^[a-z]{2}(-gov)?-[a-z]+-\d$"
_ID_RE = r"^[A-Za-z0-9_-]{1,100}$"


def ocr_byok_enabled() -> bool:
    """Return whether accounts may bring their own cloud OCR credentials."""
    return bool(getattr(settings, "ai_byok_enabled", True))


def validate_ocr_config(provider: str, values: dict[str, Any]) -> dict[str, str]:
    """Check and normalise own OCR credentials. Raises ``ValueError`` with a user-facing message.

    Endpoints and regions are restricted to the provider's own public hosts, so a
    stored value can never make the worker call another host.
    """
    import re
    from urllib.parse import urlparse

    spec = OCR_BYOK_FIELDS.get(provider)
    if spec is None:
        raise ValueError(f"Unsupported OCR provider: {provider}")
    clean: dict[str, str] = {}
    for name in spec["fields"]:
        value = str(values.get(name) or "").strip()
        if not value:
            raise ValueError(f"Missing value: {name}")
        if len(value) > 20000:
            raise ValueError(f"Value too long: {name}")
        clean[name] = value
    if provider == "azure":
        parsed = urlparse(clean["azure_endpoint"])
        host = (parsed.hostname or "").lower()
        if parsed.scheme != "https" or not host.endswith(_AZURE_HOST_SUFFIXES) or parsed.port not in (None, 443):
            raise ValueError("The Azure endpoint must be https://<name>.cognitiveservices.azure.com/")
        clean["azure_endpoint"] = f"https://{host}/"
    if provider == "aws_textract" and not re.match(_AWS_REGION_RE, clean["aws_region"]):
        raise ValueError("Unknown AWS region")
    if provider == "google_docai":
        if clean["google_docai_location"] not in ("us", "eu"):
            raise ValueError("Google Document AI location must be 'us' or 'eu'")
        for name in ("google_docai_project_id", "google_docai_processor_id"):
            if not re.match(_ID_RE, clean[name]):
                raise ValueError(f"Invalid value: {name}")
        try:
            json.loads(clean["google_docai_credentials_json"])
        except ValueError as exc:
            raise ValueError("The service account key must be the JSON file from Google Cloud") from exc
    return clean


def public_ocr_values(provider: str, config: dict[str, str]) -> dict[str, str]:
    """Return the non-secret fields, plus hints for the secret ones, for display."""
    spec = OCR_BYOK_FIELDS.get(provider, {"fields": {}})
    shown: dict[str, str] = {}
    for name, meta in spec["fields"].items():
        value = config.get(name, "")
        shown[name] = key_hint(value) if meta["secret"] else value
    return shown


def user_ocr_config(owner_id: str | None, db: Any = None) -> tuple[str, dict[str, str]] | None:
    """Return ``(provider, credentials)`` for an account with its own OCR credentials, else ``None``."""
    if not owner_id or not ocr_byok_enabled():
        return None
    from app.models import UserProfile
    from app.utils.encryption import decrypt_value

    def _load(session: Any) -> Any:
        return (
            session.query(UserProfile.ocr_byok_provider, UserProfile.ocr_byok_config)
            .filter(UserProfile.user_id == owner_id)
            .first()
        )

    if db is not None:
        row = _load(db)
    else:
        from app.database import SessionLocal

        with SessionLocal() as own_db:
            row = _load(own_db)
    if row is None or not row[0] or not row[1] or row[0] not in OCR_BYOK_FIELDS:
        return None
    plain = decrypt_value(row[1])
    if not plain or plain.startswith("enc:"):
        raise RuntimeError("The account's own OCR credentials could not be decrypted")
    return row[0], json.loads(plain)
