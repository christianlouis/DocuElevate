"""
Status and configuration views for the application.
"""

import logging
import os
from datetime import datetime

from fastapi import Request, status
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import RedirectResponse

from app.utils.config_validator import get_provider_status
from app.utils.owner_mode import owner_mode_warning
from app.utils.ui_fallbacks import recent_fallbacks
from app.utils.ui_interface import MODE_OFF, interface_mode
from app.utils.workdir_capacity import workdir_capacity
from app.views.base import APIRouter, redirect_to_moved_page, require_login, settings, templates

logger = logging.getLogger(__name__)
router = APIRouter()


def _require_admin(request: Request) -> dict | None:
    """Return the current user if they are an admin, else return None."""
    from app.auth import get_admin_user

    user = get_admin_user(request)
    if user is None:
        logger.warning("Non-admin user attempted to access /admin/status")
    return user


@router.get("/status", include_in_schema=False)
async def status_dashboard_moved(request: Request) -> RedirectResponse:
    """Redirect the former address of the status dashboard to ``/admin/status``."""
    return redirect_to_moved_page(request, "/admin/status")


@router.get("/admin/status")
@require_login
async def status_dashboard(request: Request):
    """
    Status dashboard showing all configured integration targets (admin only).
    """
    user = _require_admin(request)
    if user is None:
        return RedirectResponse(url="/", status_code=status.HTTP_302_FOUND)
    # Get provider status
    providers = get_provider_status()

    # Get build date from settings
    build_date = getattr(settings, "build_date", "Unknown")

    # Try to get container information
    container_info = {}
    try:
        # Check for Docker environment
        if os.path.exists("/.dockerenv"):
            # We're inside a Docker container
            container_info["is_docker"] = True

            # Try to get container ID
            try:
                with open("/proc/self/cgroup", "r") as f:
                    for line in f:
                        if "docker" in line:
                            container_id = line.split("/")[-1].strip()
                            container_info["id"] = container_id[:12]  # Short ID format
                            break
            except Exception:
                container_info["id"] = "Unknown"

            # Get Git commit SHA from settings
            try:
                git_sha = settings.git_sha
                container_info["git_sha"] = git_sha[:7] if git_sha and git_sha != "unknown" else "Unknown"
            except Exception:
                container_info["git_sha"] = "Unknown"

            # Try to get runtime information
            try:
                container_info["runtime_info"] = settings.runtime_info
            except Exception:  # noqa: S110
                pass  # Ignore if runtime_info not available
        else:
            container_info["is_docker"] = False

            # If not in Docker, get Git info from settings
            try:
                git_sha = settings.git_sha
                container_info["git_sha"] = git_sha[:7] if git_sha and git_sha != "unknown" else "Unknown"
            except Exception:
                container_info["git_sha"] = "Unknown"
    except Exception:
        container_info = {"is_docker": False, "id": "Unknown", "git_sha": "Unknown"}

    # Get notification URLs for the notification box
    notification_urls = getattr(settings, "notification_urls", [])

    # Get release codename if available
    release_name = getattr(settings, "release_name", None)

    interface_on = interface_mode() != MODE_OFF

    return templates.TemplateResponse(
        "status_dashboard.html",
        {
            "request": request,
            "providers": providers,
            "owner_mode_warning": await run_in_threadpool(owner_mode_warning),
            "app_version": settings.version,
            "release_name": release_name,
            "build_date": build_date,
            "debug_enabled": getattr(settings, "debug", False),
            "last_check": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "container_info": container_info,
            "interface_on": interface_on,
            "interface_fallbacks": await run_in_threadpool(recent_fallbacks) if interface_on else None,
            "workdir_capacity": workdir_capacity().as_dict(),
            "settings": {"notification_urls": notification_urls},
        },
    )
