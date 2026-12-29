"""Operator switches for optional features.

Some features are rarely needed and stay off on a fresh install.  Each one has a
``feature_<name>`` field in :mod:`app.config` (default ``False``).  While a feature
is off, its menu entries and links are hidden and its pages and API routes answer
``404 Not Found``.  The code and any stored data stay untouched, so an operator can
switch a feature back on at any time.

Usage::

    from app.utils.features import feature_enabled, require_feature

    router = APIRouter(dependencies=[Depends(require_feature("graphql"))])

    if feature_enabled("sharing"):
        ...

In templates: ``{% if feature_enabled("comments_annotations") %} … {% endif %}``.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass

from fastapi import HTTPException, Request, status

from app.config import settings

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class FeatureAvailability:
    """Features backed by optional services, independent of the installation type."""

    search: bool
    similarity: bool
    office_conversion: bool


def feature_availability() -> FeatureAvailability:
    """Read the current service switches without probing any external service."""
    return FeatureAvailability(
        search=settings.enable_search,
        similarity=settings.vector_index_enabled,
        office_conversion=bool((settings.gotenberg_url or "").strip()),
    )


def archive_questions_enabled() -> bool:
    """Return whether people can ask questions about their archive: switched on, and there is an index to search."""
    available = feature_availability()
    return feature_enabled("document_chat") and (available.search or available.similarity)


def feature_enabled(name: str) -> bool:
    """Return whether the optional feature *name* is switched on.

    Reads ``settings.feature_<name>`` at call time, so changes made through the
    settings page take effect without a restart.  An unknown name counts as off.
    """
    attribute = f"feature_{name}"
    if not hasattr(settings, attribute):
        logger.warning("Unknown optional feature %r requested; treating it as off", name)
        return False
    return bool(getattr(settings, attribute))


def feature_switch(name: str) -> Callable[[], bool]:
    """Return a callable for menu registries (``NavItem(..., enabled=feature_switch("x"))``)."""

    def _enabled() -> bool:
        return feature_enabled(name)

    _enabled.__name__ = f"feature_switch_{name}"
    return _enabled


def require_feature(name: str) -> Callable[[], None]:
    """Build a FastAPI dependency that answers 404 while feature *name* is off.

    A 404 (not 403) is used on purpose: a switched-off feature should look as if
    it did not exist.
    """

    def _dependency() -> None:
        if not feature_enabled(name):
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not Found")

    _dependency.__name__ = f"require_feature_{name}"
    return _dependency


def home_mode() -> bool:
    """Return whether this is an installation at home instead of a hosted service."""
    return bool(settings.home_mode)


def legal_pages_enabled() -> bool:
    """Return whether the terms and the privacy policy are shown.

    At home there is no service provider to describe. Open registration asks people to accept both
    texts, so they stay available while it is on.
    """
    return not home_mode() or bool(settings.multi_user_enabled and settings.allow_local_signup)


def require_hosted_service() -> None:
    """FastAPI dependency for pages that only a hosted service needs: 404 in home mode."""
    if home_mode():
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not Found")


def require_legal_pages() -> None:
    """FastAPI dependency for the terms and the privacy policy: 404 while they are not shown."""
    if not legal_pages_enabled():
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not Found")


def sending_enabled() -> bool:
    """Return whether the page that sends a document by mail or as a link has anything to offer."""
    return feature_enabled("document_mail") or feature_enabled("sharing")


_SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})


def require_admin_unless_feature(name: str) -> Callable[[Request], None]:
    """Build a dependency that lets only administrators change data while feature *name* is off.

    Reading stays open to every signed-in user (the routes keep their own login and
    owner checks), because other pages rely on it; for example the search page lists
    pipelines for bulk re-routing.  Writes need an administrator until the operator
    switches the feature on for everybody.
    """

    def _dependency(request: Request) -> None:
        if feature_enabled(name) or request.method.upper() in _SAFE_METHODS:
            return
        # Imported here: app.auth pulls in the template setup, which imports this module.
        from app.auth import require_admin

        require_admin(request)

    _dependency.__name__ = f"require_admin_unless_feature_{name}"
    return _dependency
