"""Operator-controlled switches shared by navigation, templates and routes."""

from collections.abc import Callable

from fastapi import HTTPException

from app.config import settings


def feature_enabled(name: str) -> bool:
    """Read the current boolean setting, treating undeclared features as disabled."""
    return getattr(settings, f"feature_{name}", False) is True


def require_feature(name: str) -> Callable[[], None]:
    """Build a FastAPI dependency that hides a disabled page or API with a 404."""

    def check() -> None:
        if not feature_enabled(name):
            raise HTTPException(status_code=404)

    return check
