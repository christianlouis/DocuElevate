"""Short-lived server-side transactions for the OneDrive OAuth wizard."""

from typing import Any

from app.utils.oauth_transactions import (
    OAuthTransactionUnavailable as OneDriveOAuthTransactionUnavailable,
)
from app.utils.oauth_transactions import consume_pending_oauth, store_pending_oauth

__all__ = [
    "OneDriveOAuthTransactionUnavailable",
    "consume_pending_onedrive_oauth",
    "store_pending_onedrive_oauth",
]


def store_pending_onedrive_oauth(state: str, transaction: dict[str, Any]) -> None:
    """Encrypt and store a single OAuth transaction outside the browser/session."""
    store_pending_oauth("OneDrive", state, transaction)


def consume_pending_onedrive_oauth(state: str) -> dict[str, Any] | None:
    """Atomically return and remove a transaction so OAuth state is single-use."""
    return consume_pending_oauth("OneDrive", state)
