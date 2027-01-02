#!/usr/bin/env python3
import json as _json_mod
import logging
import os
import pathlib
from contextlib import asynccontextmanager
from datetime import datetime as _dt
from datetime import timezone as _tz

from fastapi import Depends, FastAPI, HTTPException, Request, status
from fastapi.exception_handlers import http_exception_handler as _default_http_exception_handler
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from slowapi.errors import RateLimitExceeded
from starlette.config import Config
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.middleware.sessions import SessionMiddleware
from starlette.middleware.trustedhost import TrustedHostMiddleware
from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware

from app.api import router as api_router
from app.api.graphql_api import graphql_router
from app.api.local_auth import router as local_auth_router
from app.api.paperless_compat import router as paperless_compat_router
from app.api.webdav_intake import router as webdav_router
from app.auth import router as auth_router
from app.config import settings
from app.database import init_db
from app.mcp_remote import remote_mcp_routes
from app.middleware.account_lifecycle import AccountLifecycleMiddleware
from app.middleware.audit_log import AuditLogMiddleware
from app.middleware.csrf import CSRFMiddleware
from app.middleware.demo_guard import DemoGuardMiddleware
from app.middleware.rate_limit import create_limiter, get_rate_limit_exceeded_handler
from app.middleware.request_origin import RequestOriginMiddleware
from app.middleware.request_size_limit import RequestSizeLimitMiddleware
from app.middleware.scan_app_auth import ScanAppAuthMiddleware, is_scan_app_path
from app.middleware.security_headers import SecurityHeadersMiddleware
from app.utils.config_validator import check_all_configs
from app.utils.features import require_feature
from app.utils.log_safety import restrict_sensitive_provider_logging
from app.utils.network import hostname_without_port
from app.utils.notification import init_apprise, notify_shutdown, notify_startup
from app.utils.sentry import init_sentry

# Import the routers - now using views directly instead of frontend
from app.views import router as frontend_router

# Explicitly include the files router
from app.views.files import router as files_router

# ---------------------------------------------------------------------------
# Configure Python root logging level early so that *all* loggers (including
# those already created via ``logging.getLogger(__name__)`` in other modules)
# respect the configured level.
#
# Standard behaviour (matches Django, Flask, 12-factor conventions):
#   • ``LOG_LEVEL`` env var takes precedence when explicitly set.
#   • When ``DEBUG=True`` and ``LOG_LEVEL`` is **not** set, the effective
#     level is automatically lowered to ``DEBUG``.
#   • Default (neither flag set): ``INFO``.
#
# ``LOG_FORMAT=json`` enables structured JSON lines on stdout, suitable for
# Promtail, Fluentd, Filebeat, Datadog, Splunk UF, or any log collector.
#
# ``LOG_SYSLOG_ENABLED=true`` adds a Python SysLogHandler so that every log
# message is also forwarded to the configured syslog receiver — useful for
# traditional (non-container) deployments and centralised SIEM ingestion.
#
# Noisy third-party loggers (httpx, httpcore, authlib, etc.) are pinned to
# WARNING when the app-level is DEBUG to keep output useful. Provider SDKs
# that can include prompts or document text are always pinned to WARNING.
# ---------------------------------------------------------------------------
_explicit_log_level = os.environ.get("LOG_LEVEL")
if settings.debug and _explicit_log_level is None:
    _effective_level = "DEBUG"
else:
    _effective_level = settings.log_level.upper()

_effective_level_int = getattr(logging, _effective_level, logging.INFO)


class _JsonFormatter(logging.Formatter):
    """Emit one JSON object per log line for machine consumption.

    Fields emitted: ``timestamp``, ``level``, ``logger``, ``message``,
    ``module``, ``funcName``, ``lineno``, and — when present — ``exc_info``.
    Compatible with Grafana Loki, Splunk, ELK, Datadog, and most SIEM tools.
    """

    def format(self, record: logging.LogRecord) -> str:
        log_entry: dict = {
            "timestamp": _dt.fromtimestamp(record.created, tz=_tz.utc).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
            "module": record.module,
            "funcName": record.funcName,
            "lineno": record.lineno,
        }
        if record.exc_info and record.exc_info[1] is not None:
            log_entry["exc_info"] = self.formatException(record.exc_info)
        return _json_mod.dumps(log_entry, default=str)


# Choose formatter based on LOG_FORMAT setting
if settings.log_format.lower() == "json":
    _handler = logging.StreamHandler()
    _handler.setFormatter(_JsonFormatter())
    logging.root.handlers = [_handler]
    logging.root.setLevel(_effective_level_int)
else:
    logging.basicConfig(
        level=_effective_level_int,
        format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
        force=True,
    )

# Optional: forward application logs to a syslog receiver
if settings.log_syslog_enabled:
    import logging.handlers as _lh
    import socket as _socket

    _proto = settings.log_syslog_protocol.lower()
    _socktype = _socket.SOCK_STREAM if _proto == "tcp" else _socket.SOCK_DGRAM
    _syslog_handler = _lh.SysLogHandler(
        address=(settings.log_syslog_host, settings.log_syslog_port),
        socktype=_socktype,
    )
    _syslog_handler.setLevel(_effective_level_int)
    # Use the same formatter as stdout (text or JSON)
    if settings.log_format.lower() == "json":
        _syslog_handler.setFormatter(_JsonFormatter())
    else:
        _syslog_handler.setFormatter(logging.Formatter("%(name)s - %(levelname)s - %(message)s"))
    logging.root.addHandler(_syslog_handler)

# Keep noisy third-party loggers quiet at DEBUG level
if _effective_level_int <= logging.DEBUG:
    for _noisy in (
        "httpx",
        "httpcore",
        "authlib",
        "urllib3",
        "hpack",
        "multipart",
        "watchfiles",
    ):
        logging.getLogger(_noisy).setLevel(logging.WARNING)

restrict_sensitive_provider_logging()

_startup_logger = logging.getLogger(__name__)
_startup_logger.info(
    "Root logging level set to %s (debug=%s, format=%s, syslog=%s)",
    _effective_level,
    settings.debug,
    settings.log_format,
    settings.log_syslog_enabled,
)

# Load configuration from .env for the session key
config = Config(".env")
# Use settings.session_secret which has proper validation
# Fallback to raising an error if not set when auth is enabled
if settings.auth_enabled and not settings.session_secret:
    raise ValueError(
        "SESSION_SECRET must be set when AUTH_ENABLED=True. "
        "Generate one with: python -c 'import secrets; print(secrets.token_hex(32))'"
    )
SESSION_SECRET = (
    settings.session_secret or "INSECURE_DEFAULT_FOR_DEVELOPMENT_ONLY_DO_NOT_USE_IN_PRODUCTION_MINIMUM_32_CHARS"
)


@asynccontextmanager
async def lifespan(app: FastAPI):
    """
    Manage application lifespan events (startup and shutdown).
    This replaces the deprecated @app.on_event decorators.
    """
    # Startup: Initialize database
    init_db()  # Create tables if they don't exist

    # Factory reset on startup — wipe all user data before anything else
    if settings.factory_reset_on_startup:
        from app.utils.system_reset import perform_startup_reset

        perform_startup_reset()

    # Load settings from database after DB initialization
    from app.database import SessionLocal
    from app.utils.config_loader import load_settings_from_db
    from app.utils.owner_mode import owner_mode_warning

    db = SessionLocal()
    try:
        load_settings_from_db(settings, db)
        logging.info("Database settings loaded successfully")
    except Exception as e:
        logging.error(f"Failed to load database settings: {e}")
    finally:
        db.close()

    warning = owner_mode_warning()
    if warning == "multiple_identities":
        _startup_logger.warning(
            "MULTI_USER_ENABLED is false and multiple identities have signed in or a Tribe has multiple members. "
            "Anyone who signs in can see all documents. Check document ownership before enabling multi-user mode."
        )
    elif warning == "unavailable":
        _startup_logger.warning("MULTI_USER_ENABLED is false. Could not check sign-ins and Tribe membership.")

    # Re-register OAuth / social-login providers now that DB settings are
    # loaded.  auth.py runs its initial registration at import time (before
    # the lifespan runs), so providers that are only configured in the
    # database would not be registered yet.  Calling refresh here ensures
    # they are active immediately on startup without any manual restart.
    try:
        from app.auth import refresh_social_providers

        refresh_social_providers()
    except Exception as e:
        logging.warning(f"Could not refresh social login providers on startup: {e}")

    # Initialize Sentry after DB settings are loaded so that values configured
    # via the database UI (e.g. SENTRY_DSN) are respected in addition to env vars.
    init_sentry()

    # Ensure OCR language data is available (background download, non-blocking)
    from app.utils.ocr_language_manager import ensure_ocr_languages_async

    ensure_ocr_languages_async()

    # Validate only features the operator has started configuring.  A fresh
    # installation is intentionally useful without SMTP, notifications, or an
    # external storage destination; strict checks remain available in Settings.
    config_issues = check_all_configs(configured_only=True)

    # Log overall status
    has_issues = any(config_issues.get("auth", [])) or any(config_issues.get("email", []))
    has_issues = has_issues or any(len(issues) > 0 for issues in config_issues.get("storage", {}).values())
    has_issues = has_issues or any(config_issues.get("notification", []))
    if has_issues:
        logging.warning("Application started with configuration issues - some features may be unavailable")
    else:
        logging.info("Application started with valid configuration")

    logging.info("Router organization: Using refactored API routers from app/api/ directory")

    # Initialize notification system
    init_apprise()

    # Send startup notification
    notify_startup()

    # Seed default subscription plans if none exist
    try:
        from app.database import SessionLocal as _SessionLocal
        from app.utils.subscription import seed_default_plans as _seed_plans

        _db_seed = _SessionLocal()
        try:
            _seed_plans(_db_seed)
        finally:
            _db_seed.close()
    except Exception:
        logging.debug("Subscription plan seeding skipped — DB may not be ready yet")  # noqa: S110

    # Seed the default system pipeline (mirrors the current hardcoded processing
    # workflow) so it is immediately visible in the Pipelines management UI.
    try:
        from app.api.pipelines import seed_default_pipeline as _seed_pipeline
        from app.database import SessionLocal as _SessionLocal  # noqa: F811 (re-import for clarity)

        _db_pipeline = _SessionLocal()
        try:
            _seed_pipeline(_db_pipeline)
        finally:
            _db_pipeline.close()
    except Exception:
        logging.debug("Default pipeline seeding skipped — DB may not be ready yet")  # noqa: S110

    # Seed the default scheduled batch processing jobs so they appear in the
    # admin UI (/admin/scheduled-jobs) on first startup.
    try:
        from app.api.scheduled_jobs import seed_default_scheduled_jobs as _seed_jobs
        from app.database import SessionLocal as _SessionLocal  # noqa: F811

        _db_jobs = _SessionLocal()
        try:
            _seed_jobs(_db_jobs)
        finally:
            _db_jobs.close()
    except Exception:
        logging.debug("Scheduled jobs seeding skipped — DB may not be ready yet")  # noqa: S110

    # Keep this API process's settings in step with changes saved through
    # another replica (the save only reloads the process that handled it).
    import asyncio as _asyncio

    from app.utils.settings_sync import api_settings_reload_loop

    _settings_reload_task = _asyncio.create_task(api_settings_reload_loop())

    # Application is now running
    yield

    _settings_reload_task.cancel()

    # Shutdown: Cleanup tasks
    try:
        logging.info("Application shutting down")
    except Exception:
        _startup_logger.exception("Error during shutdown logging")

    # Send shutdown notification
    try:
        notify_shutdown()
    except Exception:
        _startup_logger.exception("Error sending shutdown notification")


app = FastAPI(
    title="DocuElevate",
    lifespan=lifespan,
    docs_url="/admin/api-docs",
    redoc_url="/admin/api-redoc",
)

# Initialize rate limiter and attach to app state
limiter = create_limiter(redis_url=settings.redis_url, enabled=settings.rate_limiting_enabled)
app.state.limiter = limiter
app.add_exception_handler(RateLimitExceeded, get_rate_limit_exceeded_handler())

# Middleware stack (order matters - applied in reverse order)
# Last added middleware is executed first

# 1) Security Headers Middleware (outermost - adds headers to final response)
#    Configure via SECURITY_HEADERS_ENABLED environment variable
#    Set to False if reverse proxy (Traefik, Nginx) handles security headers
app.add_middleware(SecurityHeadersMiddleware, config=settings)

# 2) Request Size Limit Middleware - enforces body size limits before reading
#    MAX_REQUEST_BODY_SIZE: limit for non-file requests (default 1 MB)
#    MAX_UPLOAD_SIZE: limit for multipart/form-data uploads (default 1 GB)
#    See SECURITY_AUDIT.md – Code Security section
app.add_middleware(RequestSizeLimitMiddleware, config=settings)

# 3) CSRF Protection Middleware - validates CSRF tokens for state-changing operations
#    Only active when AUTH_ENABLED=True. Exempts OAuth callback endpoints.
#    Tokens are stored in the session and validated via X-CSRF-Token header or form field.
app.add_middleware(CSRFMiddleware, config=settings)

# 2) Audit Logging Middleware - logs all requests with sensitive data masking
#    Configure via AUDIT_LOGGING_ENABLED environment variable
#    See SECURITY_AUDIT.md – Infrastructure Security section
app.add_middleware(AuditLogMiddleware, config=settings)


# 3) Session Middleware (for request.session to work)
def _get_session_max_age() -> int:
    """Compute session max-age at startup time."""
    try:
        from app.utils.session_manager import get_session_max_age_seconds

        return get_session_max_age_seconds()
    except Exception:
        return 30 * 86400  # 30 days default fallback


app.add_middleware(AccountLifecycleMiddleware)
if settings.demo_mode:
    # Refuses every change by a demo visitor; inside the session middleware so it can see who it is (#1534)
    app.add_middleware(DemoGuardMiddleware)
app.add_middleware(SessionMiddleware, secret_key=SESSION_SECRET, max_age=_get_session_max_age())
# Directly outside the session: scan apps sign in with a password or a "Token", never with a session (#1737)
app.add_middleware(ScanAppAuthMiddleware)

# 3a) CORS Middleware - handles cross-origin requests and preflight (OPTIONS) responses.
#     Disabled by default: set CORS_ENABLED=True only when NOT using a reverse proxy
#     (Traefik, Nginx) that already injects CORS headers. When enabled, this middleware
#     runs after the session layer so preflight requests bypass CSRF/auth checks.
#     Allowed origins, methods, headers, and credentials are all configurable via env vars.
#     See SECURITY_AUDIT.md – Infrastructure Security section and docs/DeploymentGuide.md.
if settings.cors_enabled:
    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_allowed_origins,
        allow_credentials=settings.cors_allow_credentials,
        allow_methods=settings.cors_allowed_methods,
        allow_headers=settings.cors_allowed_headers,
    )

# 3b) Keeps the current request at hand for security events and hands out the cookie that marks a known browser.
app.add_middleware(RequestOriginMiddleware)

# 4) Respect the X-Forwarded-* headers from reverse proxy (Traefik, Nginx)
app.add_middleware(ProxyHeadersMiddleware, trusted_hosts="*")

# 5) Restrict valid hosts to prevent Host header attacks.
#    The middleware compares names without the port, so EXTERNAL_HOSTNAME=nas.local:8000 must lose it here.
app.add_middleware(
    TrustedHostMiddleware,
    allowed_hosts=[hostname_without_port(settings.external_hostname) or "localhost", "localhost", "127.0.0.1"],
)

# Mount the static files directory
static_dir = pathlib.Path(__file__).parents[1] / "frontend" / "static"
if os.path.exists(static_dir):
    app.mount("/static", StaticFiles(directory=str(static_dir)), name="static")
else:
    print(f"WARNING: Static directory not found at {static_dir}. Static files will not be served.")


@app.get("/upload-queue-sw.js", include_in_schema=False)
async def upload_queue_service_worker():
    """Serve the queue coordinator at root scope, without caching application pages."""
    return FileResponse(
        static_dir / "js" / "upload-queue-sw.js",
        media_type="application/javascript",
        headers={"Cache-Control": "no-cache", "Service-Worker-Allowed": "/"},
    )


# Mount the built MkDocs developer documentation at /developer-docs/
# These docs target administrators and developers, not end-users.
# The user-facing Help Center is served by the /help view instead.
# The docs are pre-built into docs_build/ during the Docker image build.
# When running locally, run `mkdocs build` from the repo root first.
docs_build_dir = pathlib.Path(__file__).parents[1] / "docs_build"
if os.path.exists(docs_build_dir):
    app.mount("/developer-docs", StaticFiles(directory=str(docs_build_dir), html=True), name="developer_docs")
else:
    print(f"INFO: Developer docs not found at {docs_build_dir}. Run 'mkdocs build' to generate them.")


# Custom exception handlers that return JSON for API routes and HTML for frontend routes
# These use their own separate templates instance so that patches in tests on individual
# view modules do not affect the error handler rendering.
from app.utils.branding import register_brand as _register_brand  # noqa: E402
from app.utils.branding import use_last_known as _use_last_known_brand  # noqa: E402

_error_templates_dir = pathlib.Path(__file__).parents[1] / "frontend" / "templates"
_error_templates = Jinja2Templates(directory=str(_error_templates_dir))
_register_brand(_error_templates)
# Register the i18n translate helper as a global so error templates can use {{ _("key") }}.
# English is the fallback; _error_page_context() replaces it with the language of the request.
from app.utils.i18n import SUPPORTED_LANGUAGES as _SUPPORTED_LANGUAGES  # noqa: E402
from app.utils.i18n import detect_language as _detect_language  # noqa: E402
from app.utils.i18n import get_suggested_languages as _get_suggested_languages  # noqa: E402
from app.utils.i18n import translate as _translate_fn  # noqa: E402

_error_templates.env.globals["_"] = lambda key, **kwargs: _translate_fn(key, "en", **kwargs)
_error_templates.env.globals["min"] = min
_error_templates.env.globals["max"] = max
_error_templates.env.globals["supported_languages"] = _SUPPORTED_LANGUAGES
_error_templates.env.globals["suggested_languages"] = _get_suggested_languages("en", "")
# The header of base.html renders its menus from app/views/main_nav.py.
from app.utils.ui_interface import resolve_interface as _resolve_interface  # noqa: E402
from app.views.base import resolve_ui_theme as _resolve_ui_theme  # noqa: E402
from app.views.main_nav import build_nav_user as _build_nav_user  # noqa: E402
from app.views.main_nav import register_nav_globals as _register_nav_globals  # noqa: E402

_register_nav_globals(_error_templates.env)


def _error_page_context(request: Request) -> dict:
    """Return what an error page needs: language, design and the account menu or sign-in link of its header."""
    # The handler for status 500 can run outside the session middleware, so the session may be missing.
    scope = getattr(request, "scope", None)
    session = scope.get("session") if isinstance(scope, dict) else None
    session = session if isinstance(session, dict) else {}
    try:
        locale = _detect_language(request)
    except Exception:  # noqa: BLE001 - the error page must render whatever is wrong with the request
        locale = "en"
    return {
        "_": lambda key, **kwargs: _translate_fn(key, locale, **kwargs),
        "current_locale": locale,
        "nav_user": _build_nav_user(session.get("user")),
        "auth_enabled": settings.auth_enabled,
        "is_logged_in": not settings.auth_enabled or bool(session.get("user")),
        "ui_theme": _resolve_ui_theme(session.get("ui_design") or settings.ui_theme),
        "ui_default_color_scheme": session.get("ui_color_scheme") or settings.ui_default_color_scheme,
        # A person in the new interface gets a direct way back to the classic one (#1749).
        "offer_classic": _resolve_interface(request) == "next",
    }


def _error_page(request: Request, name: str, status_code: int, **context: object) -> Response:
    """Render an error page, in the frame of the new interface when this request gets that one.

    An error page must appear whatever is broken, so a failing frame leaves the plain classic page.
    """
    context = {**_error_page_context(request), **context}
    if context["offer_classic"]:
        try:
            return _error_templates.TemplateResponse(
                request,
                name,
                context={**context, "ui_frame": True, "version": settings.version},
                status_code=status_code,
            )
        except Exception:  # noqa: BLE001 - see above
            logging.getLogger(__name__).exception("The new frame failed on an error page; showing the classic one")
    return _error_templates.TemplateResponse(request, name, context=context, status_code=status_code)


def _answers_json(path: str) -> bool:
    """Return whether errors at *path* go to a program and not to a browser."""
    return path.startswith("/api/") or is_scan_app_path(path)


@app.exception_handler(HTTPException)
async def http_exception_handler(request: Request, exc: HTTPException):
    """
    Handle all HTTPException instances.
    Returns JSON for API routes, HTML templates for frontend routes.
    """
    # For API routes, always return JSON
    if _answers_json(request.url.path):
        # Keep headers such as Retry-After (429) and WWW-Authenticate (401).
        return JSONResponse(status_code=exc.status_code, content={"detail": exc.detail}, headers=exc.headers)

    # For frontend routes, return appropriate HTML templates
    # Handle 404 errors with a custom template
    if exc.status_code == 404:
        return _error_page(request, "404.html", status.HTTP_404_NOT_FOUND)

    # For other HTTP errors, we could create specific templates or use a generic one
    # For now, return a simple error page
    # Reuse 404 template for other errors, or create a generic error template
    return _error_page(request, "404.html", exc.status_code)


@app.exception_handler(StarletteHTTPException)
async def unknown_route_handler(request: Request, exc: StarletteHTTPException) -> Response:
    """Show the 404 page when a browser opens an address that does not exist.

    The router raises Starlette's exception for unknown paths, which the handler above does not see.
    API paths and clients that do not ask for HTML keep the plain JSON answer.
    """
    wants_html = "text/html" in request.headers.get("accept", "")
    if exc.status_code == 404 and wants_html and not request.url.path.startswith(("/api/", "/static/")):
        return _error_page(request, "404.html", status.HTTP_404_NOT_FOUND)
    return await _default_http_exception_handler(request, exc)


@app.exception_handler(500)
async def custom_500_handler(request: Request, exc: Exception):
    """
    Handle internal server errors (500).
    Returns JSON for API routes, HTML templates for frontend routes.
    """
    # For API routes, return JSON instead of HTML
    if _answers_json(request.url.path):
        return JSONResponse(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            content={"detail": "Internal server error"},
        )

    # Serve the 500 template for non-API routes
    _use_last_known_brand(request)
    # The exception text can hold paths, addresses or SQL, so only a debug installation shows it.
    return _error_page(request, "500.html", status.HTTP_500_INTERNAL_SERVER_ERROR, exc=exc if settings.debug else None)


@app.get("/test-500")
def test_500():
    raise RuntimeError("Testing forced 500 error!")


# Include the routers
app.include_router(frontend_router)
app.include_router(files_router)  # Explicitly include the files router
app.include_router(auth_router)
app.include_router(local_auth_router)
app.include_router(api_router, prefix="/api")
app.include_router(webdav_router)  # /dav and /paperless/api: inboxes for scan apps and scanners (#1737)
app.include_router(paperless_compat_router)
app.router.routes.extend(remote_mcp_routes())  # /mcp and its OAuth endpoints; 404 while switched off (#1560)
app.include_router(graphql_router, prefix="/graphql", dependencies=[Depends(require_feature("graphql"))])
