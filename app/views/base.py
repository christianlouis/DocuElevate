"""
Base setup for views, containing shared functionality and imports.
"""

import hashlib
import logging
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Request  # noqa: F401
from fastapi.responses import RedirectResponse, Response
from fastapi.templating import Jinja2Templates
from jinja2 import TemplateNotFound
from markupsafe import Markup
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session  # noqa: F401

from app.auth import require_login  # noqa: F401
from app.config import settings
from app.database import SessionLocal, get_db  # noqa: F401
from app.models import UserProfile
from app.utils.allowed_types import ALLOWED_EXTENSIONS, ALLOWED_MIME_TYPES, CONVERSION_EXTENSIONS, CONVERSION_MIME_TYPES
from app.utils.branding import brand_context, brand_for_request, register_brand, show_look_of
from app.utils.features import feature_availability
from app.utils.file_kind import converts_on_request, kind_key
from app.utils.i18n import (
    SUPPORTED_LANGUAGES,
    detect_language,
    format_date,
    format_datetime,
    format_number,
    get_suggested_languages,
    translate,
    translation_group,
)
from app.utils.tour import waiting_for
from app.utils.tribe_people import tribe_people
from app.utils.ui_fallbacks import RENDER, count_fallback
from app.utils.ui_interface import (
    MODE_OFF,
    NEXT,
    SESSION_KEY,
    follow_link_choice,
    interface_mode,
    resolve_interface,
    way_to_new,
)
from app.views.account_nav import build_account_area_nav
from app.views.admin_nav import build_admin_nav
from app.views.main_nav import build_nav_user, register_nav_globals


def redirect_to_moved_page(request: Request, new_path: str) -> RedirectResponse:
    """Redirect a request for a page that has moved to *new_path*.

    Answers ``308 Permanent Redirect`` so bookmarks and old links keep working,
    and carries the query string of the request over to the new address.
    *new_path* must be a fixed path of this application, never user input.
    """
    query = request.url.query
    return RedirectResponse(url=f"{new_path}?{query}" if query else new_path, status_code=308)


# Set up Jinja2 templates
templates_dir = Path(__file__).parent.parent.parent / "frontend" / "templates"
templates = Jinja2Templates(directory=str(templates_dir))
register_brand(templates)


def local_time(value: datetime | None, seconds: bool = False) -> Markup | str:
    """Render a stored UTC time as ``<time>``; ``common.js`` shows it in the reader's time zone.

    Without JavaScript the text says that it is UTC. Returns ``""`` for a missing value.
    """
    if value is None:
        return ""
    # SQLite returns naive values, PostgreSQL aware ones; both are stored in UTC.
    utc = value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)
    return Markup('<time datetime="{}" data-local-time="{}">{} UTC</time>').format(
        utc.isoformat(timespec="seconds"),
        "seconds" if seconds else "minutes",
        utc.strftime("%Y-%m-%d %H:%M:%S" if seconds else "%Y-%m-%d %H:%M"),
    )


# Add Python built-in functions to Jinja2 template globals
_CURRENCY_SYMBOLS = {"EUR": "€", "USD": "$"}
templates.env.globals["currency_symbol"] = lambda code: _CURRENCY_SYMBOLS.get(
    (code or "EUR").upper(), (code or "EUR") + " "
)
templates.env.globals["demo_instance"] = lambda: bool(getattr(settings, "demo_mode", False))
templates.env.globals["pdf_guess_enabled"] = lambda: bool(getattr(settings, "pdf_password_guess_enabled", False))
templates.env.globals["local_time"] = local_time
templates.env.globals["file_kind_key"] = kind_key
templates.env.globals["converts_on_request"] = converts_on_request
templates.env.globals["min"] = min
templates.env.globals["max"] = max

# ---------------------------------------------------------------------------
# i18n Jinja2 integration
# ---------------------------------------------------------------------------
# The _() function is available in every template to translate UI strings.
# Usage: {{ _("nav.dashboard") }} or {{ _("upload.max_size", size="10 MB") }}
# The locale is automatically resolved from the request context.
# A default English implementation is registered as a global so error handlers
# that don't go through _inject_global_context still have the function available.
# ---------------------------------------------------------------------------

templates.env.globals["supported_languages"] = SUPPORTED_LANGUAGES
templates.env.globals["admin_nav"] = build_admin_nav
templates.env.globals["account_area_nav"] = build_account_area_nav
register_nav_globals(templates.env)
templates.env.globals["translation_group"] = translation_group  # English; requests override it below
templates.env.globals["_"] = lambda key, **kwargs: translate(key, "en", **kwargs)

# Customize Jinja2Templates to include app_version in all templates
original_template_response = templates.TemplateResponse
_RESPONSE_PARAMS = ("request", "name", "context", "status_code", "headers", "media_type", "background")


def _hydrate_language_from_db(request: Request, session_user: object) -> None:
    """Load the user's preferred language from the DB into the session.

    Called once per session when ``preferred_language`` is not yet in the
    session.  A lightweight DB query fetches the stored preference so that
    :func:`detect_language` picks it up from the session on all subsequent
    requests without further DB access.
    """
    from app.utils.i18n import SUPPORTED_LANGUAGE_CODES

    user_id: str | None = None
    if isinstance(session_user, dict):
        user_id = (
            session_user.get("sub")
            or session_user.get("preferred_username")
            or session_user.get("email")
            or session_user.get("id")
        )
    elif isinstance(session_user, str):
        user_id = session_user

    if not user_id:
        return

    db = SessionLocal()
    try:
        profile = db.query(UserProfile).filter(UserProfile.user_id == user_id).first()
        if profile and profile.preferred_language and profile.preferred_language in SUPPORTED_LANGUAGE_CODES:
            request.session["preferred_language"] = profile.preferred_language
    except Exception:  # noqa: BLE001 — intentionally broad; DB may be temporarily unavailable
        logger.debug("Could not hydrate language preference for user_id=%s", user_id)
    finally:
        db.close()


def _remember_language(request: Request, session_user: object) -> None:
    """Note once per session and language what the person reads, so that mails come in the same one (#1587)."""
    from app.utils.notification_plan import remember_language
    from app.utils.user_scope import get_current_owner_id

    locale = detect_language(request)
    if request.session.get("language_noted") == locale:
        return
    request.session["language_noted"] = locale
    owner_id = get_current_owner_id(request)
    if not owner_id:
        return
    try:
        with SessionLocal() as db:
            remember_language(db, owner_id, locale)
    except Exception as exc:  # noqa: BLE001 - the page must not fail because of it
        logger.debug("Could not note the language: %s", type(exc).__name__)


def _hydrate_ui_prefs_from_db(request: Request, session_user: object) -> None:
    """Load the account's design, colours, interface and diagnostics switch into the session (once per session).

    Empty strings mean "follow the instance default", so the lookup is not repeated.
    """
    user_id: str | None = None
    if isinstance(session_user, dict):
        user_id = (
            session_user.get("sub")
            or session_user.get("preferred_username")
            or session_user.get("email")
            or session_user.get("id")
        )
    elif isinstance(session_user, str):
        user_id = session_user
    if not user_id:
        return

    db = SessionLocal()
    try:
        profile = db.query(UserProfile).filter(UserProfile.user_id == user_id).first()
        request.session["ui_design"] = (profile.preferred_design if profile else None) or ""
        request.session["ui_color_scheme"] = (profile.preferred_theme if profile else None) or ""
        request.session[SESSION_KEY] = (profile.preferred_interface if profile else None) or ""
        request.session["ui_upload_diagnostics"] = bool(profile and profile.show_upload_diagnostics)
    except Exception:  # noqa: BLE001 — DB may be temporarily unavailable; defaults still apply
        logger.debug("Could not hydrate UI preferences for user_id=%s", user_id)
    finally:
        db.close()


UI_THEMES: tuple[str, ...] = ("docuelevate", "calm", "paper", "precision", "classic")
"""Theme names the stylesheet knows (frontend/themes.css). Keep in sync with settings_service options."""

DEFAULT_UI_THEME = "docuelevate"


def resolve_ui_theme(value: object) -> str:
    """Return a known theme name for *value*, falling back to the default theme.

    The value ends up in an HTML attribute, so anything outside the allow-list is dropped.
    """
    name = str(value or "").strip().lower()
    return name if name in UI_THEMES else DEFAULT_UI_THEME


def _working_tribes(request: Request, owner_id: str | None) -> list[dict]:
    """Return the Tribes for the switch in the header; empty for people who only have their personal space (#1844)."""
    from app.utils.active_tribe import working_tribes
    from app.utils.i18n import detect_language

    if not owner_id or not settings.multi_user_enabled:
        return []
    try:
        with SessionLocal() as db:
            return working_tribes(db, owner_id, detect_language(request), request)
    except Exception:  # noqa: BLE001 — a page must render without the switch when the DB is busy
        logger.debug("Could not load the Tribes to work in")
        return []


def _package_notice(owner_id: str | None) -> dict | None:
    """Return the banner about the plan of the Tribe (#1504), or ``None``."""
    from app.utils.tribe_subscriptions import tribe_billing_enabled
    from app.utils.tribe_trial import page_notice

    if not owner_id or not tribe_billing_enabled():
        return None
    try:
        with SessionLocal() as db:
            return page_notice(db, owner_id)
    except Exception:  # noqa: BLE001 — a page must render without the banner when the DB is busy
        logger.debug("Could not load the notice about the plan")
        return None


def _inject_global_context(ctx: dict) -> None:
    """Inject shared global variables into every template context dict."""
    ctx.setdefault("version", settings.version)
    ctx.setdefault("release_name", getattr(settings, "release_name", None))
    ctx.setdefault("ui_default_color_scheme", getattr(settings, "ui_default_color_scheme", "system"))
    ctx.setdefault("ui_theme", resolve_ui_theme(getattr(settings, "ui_theme", DEFAULT_UI_THEME)))
    ctx.setdefault("ui_themes", UI_THEMES)
    ctx.setdefault("ui_interface_mode", interface_mode())
    ctx.setdefault("multi_user_enabled", getattr(settings, "multi_user_enabled", False))
    ctx.setdefault("auth_enabled", getattr(settings, "auth_enabled", True))
    ctx.setdefault(
        "allow_signup",
        getattr(settings, "multi_user_enabled", False) and getattr(settings, "allow_local_signup", False),
    )
    ctx.setdefault("enable_factory_reset", getattr(settings, "enable_factory_reset", False))

    # Sentry Browser SDK config (injected into every page so the JS SDK can initialise)
    # Normalize empty-string DSN to None so the {% if sentry_dsn %} template guard works correctly.
    _raw_dsn = getattr(settings, "sentry_dsn", None)
    ctx.setdefault("sentry_dsn", _raw_dsn if _raw_dsn else None)
    ctx.setdefault("sentry_environment", getattr(settings, "sentry_environment", "production"))
    ctx.setdefault("sentry_js_traces_sample_rate", getattr(settings, "sentry_js_traces_sample_rate", 0.0))
    ctx.setdefault(
        "sentry_js_replay_session_sample_rate",
        getattr(settings, "sentry_js_replay_session_sample_rate", 0.0),
    )
    ctx.setdefault(
        "sentry_js_replay_on_error_sample_rate",
        getattr(settings, "sentry_js_replay_on_error_sample_rate", 0.1),
    )

    req = ctx.get("request")
    if req is not None and brand_for_request(req).themed:
        ctx["ui_theme"] = DEFAULT_UI_THEME  # an own look lies on top of this one (#1442)
    if req is not None:
        # CSRF token
        if hasattr(req, "state") and hasattr(req.state, "csrf_token"):
            ctx.setdefault("csrf_token", req.state.csrf_token)
        # Determine whether the current visitor is authenticated
        session_user = None
        if hasattr(req, "session"):
            session_user = req.session.get("user")
        # When auth is disabled every visitor is effectively "logged in"
        ctx.setdefault("is_logged_in", not getattr(settings, "auth_enabled", True) or session_user is not None)
        ctx.setdefault("nav_user", build_nav_user(session_user))
        # Scope durable upload metadata to the authenticated owner on every page.
        if ctx["is_logged_in"]:
            from app.utils.user_scope import get_current_owner_id

            owner_id = get_current_owner_id(req)
            ctx.setdefault("working_tribes", _working_tribes(req, owner_id))
            ctx.setdefault("package_notice", _package_notice(owner_id))
            if owner_id or not getattr(settings, "multi_user_enabled", False):
                ctx.setdefault(
                    "upload_queue_owner",
                    hashlib.sha256(str(owner_id or "single-user").encode(), usedforsecurity=False).hexdigest(),
                )
                ctx.setdefault("upload_concurrency", settings.upload_concurrency)
                ctx.setdefault("upload_queue_delay_ms", settings.upload_queue_delay_ms)
                ctx.setdefault("upload_max_file_size", settings.max_upload_size)
                ctx.setdefault("upload_enable_deduplication", settings.enable_deduplication)

                conversion = feature_availability().office_conversion
                blocked_extensions = frozenset() if conversion else CONVERSION_EXTENSIONS
                blocked_mimes = frozenset() if conversion else CONVERSION_MIME_TYPES
                ctx.setdefault("upload_allowed_extensions", sorted(ALLOWED_EXTENSIONS - blocked_extensions))
                ctx.setdefault("upload_allowed_mime_types", sorted(ALLOWED_MIME_TYPES - blocked_mimes))
                ctx.setdefault("upload_conversion_extensions", sorted(blocked_extensions))
                ctx.setdefault("upload_conversion_mime_types", sorted(blocked_mimes))

        # --- Hydrate session language from DB (once per session) ---
        # If the session doesn't have a preferred_language yet but the user
        # is logged in, load the stored preference from the database so that
        # detect_language() picks it up from the session on this and all
        # subsequent requests.
        if hasattr(req, "session") and "preferred_language" not in req.session and session_user is not None:
            _hydrate_language_from_db(req, session_user)

        # --- Account design and colour scheme (once per session) ---
        if hasattr(req, "session") and session_user is not None:
            if any(key not in req.session for key in ("ui_design", "ui_upload_diagnostics", SESSION_KEY)):
                _hydrate_ui_prefs_from_db(req, session_user)
            account_design = str(req.session.get("ui_design") or "")
            account_scheme = str(req.session.get("ui_color_scheme") or "")
            if account_design in UI_THEMES and not brand_for_request(req).themed:
                ctx["ui_theme"] = account_design
                ctx["ui_account_design"] = account_design
            if account_scheme in ("light", "dark", "system"):
                ctx["ui_account_color_scheme"] = account_scheme
            _remember_language(req, session_user)
            ctx.setdefault("show_upload_diagnostics", req.session.get("ui_upload_diagnostics") is True)
            ctx.setdefault("ui_signed_in", True)
        ctx["ui_interface"] = resolve_interface(req)
        ctx.setdefault("tour_waiting", lambda: waiting_for(req))
        ctx["ui_to_new"] = way_to_new(req)

        # --- i18n: detect language and register template helpers ---
        current_locale = detect_language(req)
        ctx.setdefault("current_locale", current_locale)

        # Smart language suggestions for the compact nav-bar dropdown (5-7 languages)
        accept_header = req.headers.get("accept-language", "") if hasattr(req, "headers") else ""
        ctx.setdefault("suggested_languages", get_suggested_languages(current_locale, accept_header))

        def _translate(key: str, **kwargs: object) -> str:
            return translate(key, current_locale, **kwargs)

        def _format_date(value: object, short: bool = False) -> str:
            return format_date(value, current_locale, short=short)  # type: ignore[arg-type]

        def _format_datetime(value: object) -> str:
            return format_datetime(value, current_locale)  # type: ignore[arg-type]

        def _format_number(value: object) -> str:
            return format_number(value, current_locale)  # type: ignore[arg-type]

        ctx.setdefault("_", _translate)
        ctx.setdefault("translation_group", lambda prefix: translation_group(prefix, current_locale))
        ctx.setdefault("format_date_l10n", _format_date)
        ctx.setdefault("format_datetime_l10n", _format_datetime)
        ctx.setdefault("format_number_l10n", _format_number)
    else:
        ctx.setdefault("is_logged_in", not getattr(settings, "auth_enabled", True))
        ctx.setdefault("nav_user", None)
        ctx.setdefault("current_locale", "en")
        ctx.setdefault("_", lambda key, **kw: translate(key, "en", **kw))


def _render_next(request: Request, name: str, context: dict, **kwargs) -> Response | None:
    """Render the new interface's version of a page, or return ``None`` so that the classic page is used.

    ``None`` means that the page has no new version, or that rendering it failed. A failure is logged as one
    error, which the logging integration also sends to Sentry; the visitor just sees the classic page.
    """
    next_name = f"next/{name}"
    try:
        templates.env.get_template(next_name)
    except TemplateNotFound as exc:
        if exc.name == next_name:
            return None
    except Exception:  # noqa: BLE001, S110 - a template that does not compile is reported below
        pass
    try:
        # A copy, so that nothing the new page adds reaches the classic template after a failure.
        return original_template_response(request, next_name, context={**context, "ui_interface": NEXT}, **kwargs)
    except Exception:  # noqa: BLE001 - whatever breaks a new page, the classic one must appear
        logger.exception("New interface failed to render %s; showing the classic page", next_name)
        count_fallback(RENDER, name)
        return None


def render_next_page(
    request: Request, name: str, build: Callable[[], dict], db: Session | None = None
) -> Response | None:
    """Render a new page that needs other data than its classic counterpart.

    Args:
        request: The current request.
        name: Template below ``next/``. It must differ from the classic page's name, because a page of the same
            name is picked by :func:`_render` with the classic page's context.
        build: Returns the context; only called when this request gets the new interface.
        db: Session to roll back when *build* fails, so that the classic page can use it.

    Returns:
        The page, or ``None`` when this request gets the classic interface or the new page failed. The caller then
        goes on with the classic page.
    """
    # The first page after signing in: what the account chose is not in the session yet, and would count as classic.
    session = getattr(request, "scope", {}).get("session")
    if isinstance(session, dict) and session.get("user") is not None and SESSION_KEY not in session:
        _hydrate_ui_prefs_from_db(request, session["user"])
    if resolve_interface(request) != NEXT:
        return None
    brand_context(request)  # *build* translates texts, and they carry the name of the look
    try:
        context = build()
        _inject_global_context(context := {**context, "request": request})
    except Exception:  # noqa: BLE001 - whatever breaks a new page, the classic one must appear
        logger.exception("New interface failed to load the data for next/%s; showing the classic page", name)
        count_fallback(RENDER, name)
        if db is not None:
            db.rollback()
        return None
    return _render_next(request, name, context)


def follow_account(request: Request, db: Session, user_id: str | None) -> None:
    """Show the page behind a link in the interface that *user_id*, whose link it is, chose in the profile (#1863).

    Call it only for links that work: a page that hides why a link is closed must look the same for every link.
    """
    show_look_of(request, user_id)
    if not user_id or interface_mode() == MODE_OFF:
        return
    try:
        choice = db.query(UserProfile.preferred_interface).filter(UserProfile.user_id == user_id).scalar()
    except SQLAlchemyError:
        logger.warning("Could not read the interface of the account behind a link; using the default")
        db.rollback()
        return
    follow_link_choice(request, choice)


def _own_color(request: Request) -> str | None:
    """Return the colour of the signed-in person for the header of a classic page in the new frame."""
    from app.utils.user_scope import get_current_owner_id

    try:
        with SessionLocal() as db:
            return tribe_people(db, get_current_owner_id(request))[0].color
    except Exception:  # noqa: BLE001 - a page must render without the colour when the DB is busy
        logger.debug("Could not load the colour for the header")
        return None


def _render_framed(request: Request, name: str, context: dict, **kwargs) -> Response | None:
    """Render a classic page with the header, menu and colours of the new interface (#1858).

    Visitors get the frame with the public menu. ``None`` means that rendering failed.
    """
    framed = {**context, "ui_frame": True, "own_color": lambda: _own_color(request)}
    try:
        return original_template_response(request, name, context=framed, **kwargs)
    except Exception:  # noqa: BLE001 - whatever breaks the frame, the plain classic page must appear
        # The trace names the template. Its name stays out of the message: code scanning takes it for a password.
        logger.exception("New frame failed; showing the plain classic page")
        count_fallback(RENDER, name)
        return None


def _render(request: Request, name: str, context: dict, **kwargs) -> Response:
    """Render *name* in the interface this request gets.

    New interface: ``next/<name>``, else the classic page in the new frame. Whatever fails: the plain classic page.
    """
    if resolve_interface(request) == NEXT:
        response = _render_next(request, name, context, **kwargs) or _render_framed(request, name, context, **kwargs)
        if response is not None:
            return response
    return original_template_response(request, name, context=context, **kwargs)


def template_response_with_version(*args, **kwargs):
    """Wrapper for TemplateResponse to include version and CSRF token in all templates.

    Handles both old-style and new-style Starlette TemplateResponse calls:
      - Old-style (Starlette <1.0): TemplateResponse(name, {"request": req, ...}, ...)
      - New-style (Starlette 1.0+): TemplateResponse(request, name, context={...}, ...)
    """
    if len(args) >= 1 and isinstance(args[0], str):
        # Old-style call: first positional arg is the template name (string).
        # Convert to new-style: (request, name, context=..., ...)
        name = args[0]
        if len(args) >= 2 and isinstance(args[1], dict):
            context = args[1]
            # Old-style may have status_code as 3rd positional arg
            if len(args) >= 3 and "status_code" not in kwargs:
                kwargs["status_code"] = args[2]
        else:
            context = kwargs.pop("context", {})
        request_obj = context.pop("request", None)
        if request_obj is not None:
            context["request"] = request_obj
        _inject_global_context(context)
        if request_obj is not None:
            return _render(request_obj, name, context, **kwargs)
        return original_template_response(name, context=context, **kwargs)

    # New-style call: (request, name, context=..., ...)
    params = {**dict(zip(_RESPONSE_PARAMS, args, strict=False)), **kwargs}
    if isinstance(params.get("context"), dict):
        _inject_global_context(params["context"])
        if "request" in params and "name" in params:
            return _render(params.pop("request"), params.pop("name"), params.pop("context"), **params)
    return original_template_response(*args, **kwargs)


templates.TemplateResponse = template_response_with_version

# Set up logging
logger = logging.getLogger(__name__)
