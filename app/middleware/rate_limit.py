#!/usr/bin/env python3

"""
Rate Limiting Middleware for DocuElevate.

This middleware provides rate limiting capabilities to protect API endpoints from abuse
and DoS attacks. It uses SlowAPI with Redis backend for distributed rate limiting.

Key features:
- Per-IP rate limiting by default
- Per-user rate limiting for authenticated endpoints
- Configurable global and per-endpoint limits
- Redis-backed for distributed deployments
- Fallback to in-memory for development

See docs/ConfigurationGuide.md and docs/API.md for configuration and usage.
"""

import logging
import time
from typing import Any, Callable

from fastapi import HTTPException, Request, status
from limits import RateLimitItem, parse
from limits.storage import storage_from_string
from limits.strategies import FixedWindowRateLimiter
from slowapi import Limiter, _rate_limit_exceeded_handler
from slowapi.util import get_remote_address

from app.config import settings
from app.utils.celery_redis_backend import is_redis_backend

logger = logging.getLogger(__name__)


def get_identifier(request: Request) -> str:
    """
    Get unique identifier for rate limiting.

    Uses authenticated user ID if available, otherwise falls back to IP address.
    This provides better rate limiting for authenticated users and prevents
    IP-based bypassing for authenticated endpoints.

    Args:
        request: FastAPI request object

    Returns:
        Unique identifier string for rate limiting
    """
    # Check if user is authenticated (from session)
    if hasattr(request, "session") and request.session.get("user"):
        user = request.session.get("user")
        # Use username or user_id as identifier
        if isinstance(user, dict):
            identifier = user.get("username") or user.get("user_id") or user.get("id")
            if identifier:
                logger.debug(f"Rate limiting by user: {identifier}")
                return f"user:{identifier}"

    # Fall back to IP address for unauthenticated requests
    ip = get_remote_address(request)
    logger.debug(f"Rate limiting by IP: {ip}")
    return ip


def _storage_options(redis_url: str | None) -> dict[str, Any]:
    """Keep a Redis server that vanished from holding up requests."""
    if not is_redis_backend(redis_url):
        return {}
    return {"socket_connect_timeout": 2, "socket_timeout": 2}


def create_limiter(redis_url: str = None, enabled: bool = True) -> Limiter:
    """
    Create and configure the rate limiter.

    Args:
        redis_url: Redis connection URL for distributed rate limiting
        enabled: Whether rate limiting is enabled (default: True)

    Returns:
        Configured Limiter instance
    """
    if not enabled:
        logger.info("Rate limiting is disabled")
        # Return a limiter with very high limits when disabled
        return Limiter(
            key_func=get_identifier,
            default_limits=["10000/minute"],  # Effectively unlimited
            enabled=False,
        )

    # Use Redis if available, otherwise fall back to in-memory
    storage_uri = redis_url if redis_url else "memory://"

    if redis_url:
        logger.info(f"Rate limiting enabled with Redis backend: {redis_url}")
    else:
        logger.warning(
            "Rate limiting using in-memory storage (not suitable for production with multiple workers). "
            "Configure REDIS_URL for distributed rate limiting."
        )

    # Create limiter with default limits
    # Default: 100 requests per minute per IP/user
    limiter = Limiter(
        key_func=get_identifier,
        default_limits=["100/minute"],
        storage_uri=storage_uri,
        storage_options=_storage_options(redis_url),
        # During a Redis failover each process counts for itself, instead of answering every
        # rate-limited request with an error (#902).
        in_memory_fallback_enabled=True,
        strategy="fixed-window",  # Can be: fixed-window, moving-window, or fixed-window-elastic-expiry
        enabled=True,
    )

    logger.info("Rate limiter initialized successfully")
    return limiter


def get_rate_limit_exceeded_handler() -> Callable:
    """
    Get the rate limit exceeded exception handler.

    Returns a handler that provides user-friendly 429 responses with
    Retry-After header when rate limit is exceeded.

    Returns:
        Exception handler function
    """
    return _rate_limit_exceeded_handler


# ---------------------------------------------------------------------------
# Authentication endpoint throttling (brute force protection)
# ---------------------------------------------------------------------------

_DEFAULT_AUTH_LIMIT = "10/minute"
_auth_limiter: FixedWindowRateLimiter | None = None


def _get_auth_limiter() -> FixedWindowRateLimiter:
    """Return the shared limiter for auth endpoints (Redis when configured, else in-memory)."""
    global _auth_limiter
    if _auth_limiter is None:
        _auth_limiter = FixedWindowRateLimiter(
            storage_from_string(settings.redis_url or "memory://", **_storage_options(settings.redis_url))
        )
    return _auth_limiter


def _auth_limit_item() -> RateLimitItem:
    """Parse ``RATE_LIMIT_AUTH``, falling back to the default when the value is invalid."""
    try:
        return parse(settings.rate_limit_auth or _DEFAULT_AUTH_LIMIT)
    except ValueError:
        logger.warning("Invalid RATE_LIMIT_AUTH value %r, using %s", settings.rate_limit_auth, _DEFAULT_AUTH_LIMIT)
        return parse(_DEFAULT_AUTH_LIMIT)


def check_auth_rate_limit(request: Request) -> int | None:
    """Count one attempt against ``RATE_LIMIT_AUTH`` for this client IP and endpoint.

    Every authentication endpoint (login, signup, password reset, ...) has its own budget per
    client IP. Fails open when the limiter backend is unavailable, so an outage of Redis never
    locks users out.

    Returns:
        ``None`` when the attempt is allowed, otherwise the number of seconds until the next
        attempt is allowed.
    """
    if not settings.rate_limiting_enabled:
        return None
    item = _auth_limit_item()
    client_ip = get_remote_address(request) or "unknown"
    path = request.url.path
    try:
        limiter = _get_auth_limiter()
        if limiter.hit(item, "auth", path, client_ip):
            return None
        reset_time = limiter.get_window_stats(item, "auth", path, client_ip).reset_time
    except Exception as exc:  # noqa: BLE001
        logger.warning("Auth rate-limit check failed (allowing request): %s", exc)
        return None
    retry_after = max(1, int(reset_time - time.time()))
    logger.warning("[SECURITY] Auth rate limit exceeded: path=%s ip=%s retry_after=%ds", path, client_ip, retry_after)
    return retry_after


async def require_auth_rate_limit(request: Request) -> None:
    """FastAPI dependency that rejects requests over ``RATE_LIMIT_AUTH`` with 429 and ``Retry-After``."""
    retry_after = check_auth_rate_limit(request)
    if retry_after is not None:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Too many attempts. Please wait and try again.",
            headers={"Retry-After": str(retry_after)},
        )


#: Budget per client IP for the pages that answer a question from a link (#1586), pictures included.
_ANSWER_LINK_LIMIT = parse("120/minute")


async def require_answer_link_rate_limit(request: Request) -> None:
    """FastAPI dependency: one budget per client IP over all answer links. Fails open without the limiter backend."""
    if not settings.rate_limiting_enabled:
        return
    client_ip = get_remote_address(request) or "unknown"
    try:
        allowed = _get_auth_limiter().hit(_ANSWER_LINK_LIMIT, "answer-link", client_ip)
    except Exception as exc:  # noqa: BLE001
        logger.warning("Answer link rate-limit check failed (allowing request): %s", type(exc).__name__)
        return
    if not allowed:
        logger.warning("[SECURITY] Answer link rate limit exceeded: ip=%s", client_ip)
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Too many attempts. Please wait and try again.",
            headers={"Retry-After": "60"},
        )
