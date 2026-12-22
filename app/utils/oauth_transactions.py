"""Short-lived, encrypted server-side storage for OAuth sign-ins that are under way.

The browser only carries the random ``state``. Client secrets wait here until the
provider redirects back, and each transaction can be read exactly once.
"""

import json
import logging
from typing import Any

import redis

from app.config import settings
from app.utils.encryption import decrypt_value, encrypt_value

logger = logging.getLogger(__name__)

_TTL_SECONDS = 600
_CONSUME_SCRIPT = """
local value = redis.call('GET', KEYS[1])
if value then redis.call('DEL', KEYS[1]) end
return value
"""


class OAuthTransactionUnavailable(RuntimeError):
    """Raised when a transaction cannot be safely stored or consumed."""


def _client(provider: str) -> redis.Redis:
    try:
        client = redis.Redis.from_url(
            settings.redis_url,
            decode_responses=True,
            socket_connect_timeout=2,
            socket_timeout=2,
        )
        client.ping()
        return client
    except Exception as exc:  # noqa: BLE001
        raise OAuthTransactionUnavailable(f"{provider} OAuth transaction storage is unavailable") from exc


def _key(provider: str, state: str) -> str:
    return f"docuelevate:{provider.lower()}-oauth:{state}"


def store_pending_oauth(provider: str, state: str, transaction: dict[str, Any]) -> None:
    """Encrypt and store a single OAuth transaction outside the browser and the session."""
    encrypted = encrypt_value(json.dumps(transaction))
    if not encrypted or not encrypted.startswith("enc:"):
        raise OAuthTransactionUnavailable(f"{provider} OAuth transaction encryption is unavailable")
    try:
        stored = _client(provider).set(_key(provider, state), encrypted, ex=_TTL_SECONDS, nx=True)
    except OAuthTransactionUnavailable:
        raise
    except Exception as exc:  # noqa: BLE001
        raise OAuthTransactionUnavailable(f"{provider} OAuth transaction storage is unavailable") from exc
    if not stored:
        raise OAuthTransactionUnavailable(f"Could not create {provider} OAuth transaction")


def consume_pending_oauth(provider: str, state: str) -> dict[str, Any] | None:
    """Atomically return and remove a transaction, so a state works only once."""
    try:
        encrypted = _client(provider).eval(_CONSUME_SCRIPT, 1, _key(provider, state))
    except OAuthTransactionUnavailable:
        raise
    except Exception as exc:  # noqa: BLE001
        raise OAuthTransactionUnavailable(f"{provider} OAuth transaction storage is unavailable") from exc
    if not encrypted:
        return None
    try:
        transaction = json.loads(decrypt_value(encrypted) or "")
    except (TypeError, ValueError) as exc:
        logger.warning("Discarding invalid %s OAuth transaction", provider)
        raise OAuthTransactionUnavailable(f"{provider} OAuth transaction is invalid") from exc
    return transaction if isinstance(transaction, dict) else None
