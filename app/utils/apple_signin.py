"""Client secret for Sign in with Apple: a short-lived token signed with the operator's Apple key."""

from __future__ import annotations

import time

from authlib.jose import jwt

from app.config import settings

APPLE_ISSUER = "https://appleid.apple.com"


def apple_sign_in_configured() -> bool:
    """Return whether everything Apple needs is set, including the key that signs the client secret."""
    return bool(
        settings.social_auth_apple_client_id
        and settings.social_auth_apple_team_id
        and settings.social_auth_apple_key_id
        and settings.social_auth_apple_private_key
    )


def apple_client_secret(lifetime: int = 300) -> str:
    """Return a client secret that is valid for *lifetime* seconds."""
    now = int(time.time())
    # The key may be stored on one line with "\n" written out (docs/SocialLoginSetup.md).
    key = (settings.social_auth_apple_private_key or "").replace("\\n", "\n")
    return jwt.encode(
        {"alg": "ES256", "kid": settings.social_auth_apple_key_id},
        {
            "iss": settings.social_auth_apple_team_id,
            "iat": now,
            "exp": now + lifetime,
            "aud": APPLE_ISSUER,
            "sub": settings.social_auth_apple_client_id,
        },
        key,
    ).decode()
