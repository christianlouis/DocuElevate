"""List of the external services (data processors) this instance sends user data to.

The list is built from the running configuration, so it stays true when an
operator changes the AI provider, OCR engines, error reporting or billing.
Services that cannot be detected from the configuration (the hosting
provider, an inbound mail service in front of the instance, the model vendors
behind an AI gateway) are added by the operator with
``DATA_PROCESSORS_EXTRA`` (a JSON list).

Each entry is a plain dict so the HTML page, the JSON API and the mobile app
can use the same data.
"""

from __future__ import annotations

import json
import logging
from typing import Any
from urllib.parse import urlparse

from app.config import settings

logger = logging.getLogger(__name__)

OPENAI_DEFAULT_BASE = "https://api.openai.com/v1"

# Known services: display name, website. Purpose and data texts are translation keys.
_VENDORS: dict[str, dict[str, str]] = {
    "openai": {"name": "OpenAI", "url": "https://openai.com/policies/privacy-policy/"},
    "anthropic": {"name": "Anthropic", "url": "https://www.anthropic.com/legal/privacy"},
    "google_ai": {"name": "Google (Gemini API)", "url": "https://policies.google.com/privacy"},
    "mistral": {"name": "Mistral AI", "url": "https://mistral.ai/terms/"},
    "azure_openai": {"name": "Microsoft Azure OpenAI", "url": "https://privacy.microsoft.com/"},
    "openrouter": {"name": "OpenRouter", "url": "https://openrouter.ai/privacy"},
    "portkey": {"name": "Portkey", "url": "https://portkey.ai/privacy-policy"},
    "azure_ocr": {"name": "Microsoft Azure Document Intelligence", "url": "https://privacy.microsoft.com/"},
    "mistral_ocr": {"name": "Mistral AI (OCR)", "url": "https://mistral.ai/terms/"},
    "google_docai": {
        "name": "Google Cloud Document AI",
        "url": "https://cloud.google.com/terms/data-processing-addendum",
    },
    "aws_textract": {"name": "Amazon Web Services (Textract)", "url": "https://aws.amazon.com/privacy/"},
    "sentry": {"name": "Sentry (Functional Software)", "url": "https://sentry.io/privacy/"},
    "enable_banking": {"name": "Enable Banking", "url": "https://enablebanking.com/terms"},
    "cloudflare_copies": {"name": "Cloudflare", "url": "https://www.cloudflare.com/privacypolicy/"},
    "google_addresses": {"name": "Google Maps Platform", "url": "https://policies.google.com/privacy"},
    "stripe": {"name": "Stripe", "url": "https://stripe.com/privacy"},
}

# Model name prefixes that reveal the vendor behind an OpenAI-compatible gateway.
_MODEL_VENDOR_PREFIXES: tuple[tuple[str, str], ...] = (
    ("anthropic/", "anthropic"),
    ("claude", "anthropic"),
    ("openai/", "openai"),
    ("gpt", "openai"),
    ("o1", "openai"),
    ("o3", "openai"),
    ("o4", "openai"),
    ("text-embedding", "openai"),
    ("gemini/", "google_ai"),
    ("gemini", "google_ai"),
    ("mistral/", "mistral"),
    ("mistral", "mistral"),
)


def _host(url: str | None) -> str:
    try:
        return urlparse(str(url or "")).hostname or ""
    except ValueError:
        return ""


def _model_vendor(model: str | None) -> str | None:
    name = (model or "").strip().lower()
    for prefix, vendor in _MODEL_VENDOR_PREFIXES:
        if name.startswith(prefix):
            return vendor
    return None


def _configured_models() -> list[str]:
    models = [
        getattr(settings, "ai_model", None) or getattr(settings, "openai_model", None),
        getattr(settings, "split_ai_model", None),
        getattr(settings, "rag_chat_model", None),
        getattr(settings, "embedding_model", None),
    ]
    return [m for m in models if m]


def _entry(key: str, purpose: str, data: str, *, ai: bool, name: str | None = None, note: str = "") -> dict[str, Any]:
    vendor = _VENDORS.get(key, {})
    return {
        "key": key,
        "name": name or vendor.get("name", key),
        "purpose_key": purpose,
        "data_key": data,
        "purpose": "",
        "data": "",
        "location": "",
        "url": vendor.get("url", ""),
        "ai": ai,
        "note": note,
        "source": "detected",
    }


def _ai_entries() -> list[dict[str, Any]]:
    provider = (getattr(settings, "ai_provider", None) or "openai").lower()
    purpose, data = "processors.purpose_ai", "processors.data_ai"
    if provider == "ollama":
        return []  # runs on the operator's own hardware
    if provider in ("anthropic", "azure", "gemini", "openrouter", "portkey"):
        key = {"azure": "azure_openai", "gemini": "google_ai"}.get(provider, provider)
        return [_entry(key, purpose, data, ai=True)]

    base = str(getattr(settings, "openai_base_url", "") or "").rstrip("/")
    if provider == "openai" and (not base or base == OPENAI_DEFAULT_BASE):
        return [_entry("openai", purpose, data, ai=True)]

    # An OpenAI-compatible gateway (LiteLLM or similar). The gateway itself may be
    # self-hosted; the vendors behind it are read from the model names where possible.
    entries: list[dict[str, Any]] = []
    vendors: list[str] = []
    for model in _configured_models():
        vendor = _model_vendor(model)
        if vendor and vendor not in vendors:
            vendors.append(vendor)
    for vendor in vendors:
        entries.append(_entry(vendor, purpose, data, ai=True, note="processors.note_via_gateway"))
    gateway = _entry(
        "ai_gateway",
        "processors.purpose_ai_gateway",
        data,
        ai=True,
        name=f"AI gateway ({_host(base) or provider})",
    )
    entries.insert(0, gateway)
    return entries


def _ocr_entries() -> list[dict[str, Any]]:
    raw = getattr(settings, "ocr_providers", None) or "tesseract"
    names = [n.strip().lower() for n in raw.split(",") if n.strip()]
    mapping = {"azure": "azure_ocr", "mistral": "mistral_ocr", "google_docai": "google_docai"}
    mapping["aws_textract"] = "aws_textract"
    return [_entry(mapping[n], "processors.purpose_ocr", "processors.data_ocr", ai=True) for n in names if n in mapping]


def _extra_entries() -> list[dict[str, Any]]:
    raw = getattr(settings, "data_processors_extra", None)
    if not raw:
        return []
    try:
        items = json.loads(raw) if isinstance(raw, str) else raw
    except (TypeError, ValueError):
        logger.warning("DATA_PROCESSORS_EXTRA is not valid JSON; ignoring it")
        return []
    if not isinstance(items, list):
        logger.warning("DATA_PROCESSORS_EXTRA must be a JSON list; ignoring it")
        return []
    entries = []
    for item in items:
        if not isinstance(item, dict) or not str(item.get("name") or "").strip():
            continue
        url = str(item.get("url") or "").strip()
        entries.append(
            {
                "key": "extra",
                "name": str(item["name"]).strip()[:120],
                "purpose_key": "",
                "data_key": "",
                "purpose": str(item.get("purpose") or "").strip()[:500],
                "data": str(item.get("data") or "").strip()[:500],
                "location": str(item.get("location") or "").strip()[:120],
                "url": url if url.startswith("https://") else "",
                "ai": bool(item.get("ai", False)),
                "note": str(item.get("note") or "").strip()[:500],
                "source": "operator",
            }
        )
    return entries


def list_data_processors() -> list[dict[str, Any]]:
    """Return the external services that receive user data on this instance.

    Operator entries with the same name as a detected entry replace it, so an
    operator can add location or contract details to a detected service.
    """
    detected: list[dict[str, Any]] = []
    detected.extend(_ai_entries())
    detected.extend(_ocr_entries())
    if getattr(settings, "sentry_dsn", None):
        detected.append(_entry("sentry", "processors.purpose_sentry", "processors.data_sentry", ai=False))
    from app.utils.original_copy import provider_name

    if copy_provider := provider_name():
        detected.append(
            _entry(
                "original_copy",
                "processors.purpose_original_copy",
                "processors.data_original_copy",
                ai=False,
                name=copy_provider,
            )
        )
    from app.utils.arrival_stamp import provider_name as stamp_provider

    if stamp_name := stamp_provider():
        detected.append(
            _entry(
                "arrival_stamp",
                "processors.purpose_arrival_stamp",
                "processors.data_arrival_stamp",
                ai=False,
                name=stamp_name,
            )
        )
    if getattr(settings, "enable_banking_enabled", False):
        detected.append(
            _entry(
                "enable_banking",
                "processors.purpose_bank",
                "processors.data_bank",
                ai=False,
                note="processors.note_bank",
            )
        )
    from app.services.mail_copies import available as mail_copies_available

    if mail_copies_available():
        detected.append(
            _entry(
                "cloudflare_copies",
                "processors.purpose_mail_copies",
                "processors.data_mail_copies",
                ai=False,
                note="processors.note_mail_copies",
            )
        )
    from app.services.address_check import available as address_check_available

    if address_check_available():
        detected.append(
            _entry(
                "google_addresses",
                "processors.purpose_addresses",
                "processors.data_addresses",
                ai=False,
                note="processors.note_addresses",
            )
        )
    if getattr(settings, "stripe_secret_key", None):
        detected.append(_entry("stripe", "processors.purpose_stripe", "processors.data_stripe", ai=False))

    extras = _extra_entries()
    extra_names = {e["name"].lower() for e in extras}
    merged = [e for e in detected if e["name"].lower() not in extra_names] + extras
    return merged


def own_key_entry(owner_id: str | None, db: Any = None) -> dict[str, Any] | None:
    """Return an entry for the account's own (or its Tribe's) AI provider account, when one is stored.

    A Tribe key for the instance's own AI endpoint adds no new processor, so it returns ``None``.
    """
    from app.utils.user_ai import BYOK_PROVIDERS, effective_ai_config

    try:
        config = effective_ai_config(owner_id, db=db)
    except Exception:  # noqa: BLE001 - display only
        return None
    if config is None or config["provider"] not in BYOK_PROVIDERS:
        return None
    key = config["provider"]
    tribe_key = config.get("source") == "tribe"
    entry = _entry(key, "processors.purpose_ai", "processors.data_ai", ai=True)
    entry["name"] = f"{BYOK_PROVIDERS.get(key, key)} ({config['model']})"
    entry["note"] = "processors.note_tribe_key" if tribe_key else "processors.note_own_key"
    entry["source"] = "tribe_key" if tribe_key else "own_key"
    return entry


def own_ocr_entry(owner_id: str | None, db: Any = None) -> dict[str, Any] | None:
    """Return an entry for the account's own cloud OCR account, when it stored credentials."""
    from app.utils.user_ai import OCR_BYOK_FIELDS, user_ocr_config

    try:
        own = user_ocr_config(owner_id, db=db)
    except Exception:  # noqa: BLE001 - display only
        return None
    if own is None:
        return None
    key = {"azure": "azure_ocr", "mistral": "mistral_ocr"}.get(own[0], own[0])
    entry = _entry(key, "processors.purpose_ocr", "processors.data_ocr", ai=True)
    entry["name"] = OCR_BYOK_FIELDS[own[0]]["label"]
    entry["note"] = "processors.note_own_ocr_key"
    entry["source"] = "own_key"
    return entry


def processors_for_display(
    translate: Any,
    owner_ai_enabled: bool | None,
    own_entry: dict[str, Any] | None = None,
    own_ocr: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Resolve translation keys and mark AI services that are not used for the current account."""
    rows = []
    entries = list_data_processors()
    # Mobile builds choose their own DSN. Disclose this conditional use on
    # the public page and API even if the server itself has Sentry disabled.
    mobile = _entry(
        "sentry",
        "processors.purpose_mobile_sentry",
        "processors.data_mobile_sentry",
        ai=False,
        name="Sentry (DocuElevate Mobile)",
        note="processors.note_mobile_sentry",
    )
    mobile.update(key="sentry_mobile", source="mobile")
    entries.append(mobile)
    if own_ocr is not None:
        # The account's documents go to its own OCR account instead of the instance's cloud OCR.
        cloud_ocr = {"azure_ocr", "mistral_ocr", "google_docai", "aws_textract"}
        entries = [own_ocr] + [e for e in entries if e["key"] not in cloud_ocr or e["source"] != "detected"]
    if own_entry is not None:
        entries = [own_entry] + entries
    for entry in entries:
        row = dict(entry)
        if row["purpose_key"]:
            row["purpose"] = translate(row["purpose_key"])
        if row["data_key"]:
            row["data"] = translate(row["data_key"])
        if row["note"].startswith("processors."):
            row["note"] = translate(row["note"])
        row["used_for_you"] = not (row["ai"] and owner_ai_enabled is False)
        rows.append(row)
    return rows
