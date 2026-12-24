"""
Worker settings synchronisation helper.

When an admin saves a configuration change through the UI, any running Celery
workers still hold the *old* values in their in-process ``settings`` singleton.
This module provides two complementary mechanisms to propagate the change:

1. **Publish** (API side): :func:`notify_settings_updated` writes a monotonically
   increasing timestamp to a Redis key.  This is called immediately after every
   successful ``save_setting_to_db`` / ``delete_setting_from_db`` operation.

2. **Subscribe** (worker side): :func:`register_settings_reload_signal` installs
   a Celery ``task_prerun`` signal handler.  Before each task begins the handler
   reads the Redis version key; if it has changed since the last reload it calls
   :func:`~app.utils.config_loader.reload_settings_from_db` so the worker picks
   up the new values *before* executing the task body.  If Redis is unavailable,
   the worker reloads from the database defensively; Redis is an optimisation,
   never the source of truth.

The Redis key used is ``docuelevate:settings_version``.  Workers cache the last
seen version in a module-level variable to avoid redundant DB round-trips when
nothing has changed.
"""

import logging
import time
from typing import Any

import redis
from celery.signals import task_prerun

logger = logging.getLogger(__name__)

#: Redis key that stores the current settings "version" (epoch timestamp string).
SETTINGS_VERSION_KEY = "docuelevate:settings_version"

#: Module-level cache: the settings version seen by *this* process on its last reload.
_last_seen_version: str = ""


def notify_settings_updated() -> None:
    """
    Publish a settings-updated signal by updating the Redis version key, and
    immediately reload the in-process ``settings`` singleton so the API
    process serves fresh values without a restart.

    Call this after every successful settings write so that all worker
    processes know they need to reload their in-memory configuration.

    Errors are caught and logged rather than raised so that a Redis
    connectivity issue does not prevent the primary save from succeeding.
    """
    global _last_seen_version
    try:
        from app.config import settings

        r = redis.from_url(settings.redis_url, socket_connect_timeout=2, socket_timeout=2)
        version = str(time.time())
        r.set(SETTINGS_VERSION_KEY, version)
        # This process reloads right below, so it need not reload again
        # when its own API poll sees the new version.
        _last_seen_version = version
        logger.debug(f"Settings version bumped to {version}")
    except Exception as exc:
        logger.warning(f"Could not publish settings update to Redis: {exc}")

    # Reload the in-process settings singleton immediately so the API node
    # returns updated values (e.g. oauth_provider_name on the login page)
    # without needing a restart.  Workers use the task_prerun signal handler
    # instead, so this only affects the API/web process.
    try:
        from app.config import settings
        from app.utils.config_loader import reload_settings_from_db

        reload_settings_from_db(settings)
        logger.debug("In-process settings reloaded after settings update")
    except Exception as exc:
        logger.warning(f"Could not reload in-process settings: {exc}")

    # Re-register OAuth / social-login providers so that any provider whose
    # credentials were just saved (or updated) in the database is active
    # immediately on the login page — no restart required.
    try:
        from app.auth import refresh_social_providers

        refresh_social_providers()
    except Exception as exc:
        logger.warning(f"Could not refresh social login providers after settings update: {exc}")

    # Re-check OCR language availability in the background whenever settings
    # are updated.  This ensures that if a user changes tesseract_language or
    # easyocr_languages via the UI, the new language data is downloaded without
    # requiring a container restart.
    try:
        from app.utils.ocr_language_manager import ensure_ocr_languages_async

        ensure_ocr_languages_async()
    except Exception as exc:
        logger.warning(f"Could not schedule OCR language check: {exc}")


def load_startup_settings() -> bool:
    """
    Load the saved settings from the database when a worker or beat process starts.

    The API does this in its start-up code. Without it, a worker kept its environment values until the first
    settings change it noticed, and beat built its schedule from the environment only. The Redis version is
    read before the database, so a save in between leads to one more reload and is never missed.

    Returns:
        True if the settings were loaded, False when the database was not reachable (environment values stay).
    """
    global _last_seen_version
    from app.config import settings
    from app.utils.config_loader import reload_settings_from_db

    try:
        r = redis.from_url(settings.redis_url, socket_connect_timeout=2, socket_timeout=2)
        version = (r.get(SETTINGS_VERSION_KEY) or b"").decode()
    except Exception as exc:
        logger.warning("Could not read the settings version at start-up: %s", type(exc).__name__)
        version = ""
    if not reload_settings_from_db(settings):
        return False
    if version:
        _last_seen_version = version
    return True


def register_settings_reload_signal() -> None:
    """
    Install a Celery ``task_prerun`` signal handler for worker processes.

    This should be called once during Celery worker initialisation (e.g. from
    ``celery_worker.py``).  After registration, every task will check the
    settings version key in Redis before it starts and reload configuration
    from the database if a newer version is detected.
    """

    @task_prerun.connect(weak=False)
    def _reload_if_stale(sender: Any, **kwargs: Any) -> None:
        """Reload settings from DB if the Redis version key has changed."""
        global _last_seen_version
        try:
            from app.config import settings
            from app.utils.config_loader import reload_settings_from_db

            r = redis.from_url(settings.redis_url, socket_connect_timeout=2, socket_timeout=2)
            current_version = (r.get(SETTINGS_VERSION_KEY) or b"").decode()
            if current_version and current_version != _last_seen_version:
                reload_settings_from_db(settings)
                _last_seen_version = current_version
                logger.info(f"Worker settings reloaded (version={current_version})")
                # Ensure OCR language data is up to date after a settings reload.
                try:
                    from app.utils.ocr_language_manager import ensure_ocr_languages_async

                    ensure_ocr_languages_async()
                except Exception as lang_exc:
                    logger.warning(f"Could not schedule OCR language check on worker: {lang_exc}")
        except Exception as exc:
            # The database remains authoritative.  A Redis outage must not pin
            # a long-running worker to stale configuration until it restarts.
            # Reloading once per task is deliberately more expensive, but only
            # happens while the invalidation channel is unavailable.
            try:
                from app.config import settings
                from app.utils.config_loader import reload_settings_from_db

                reload_settings_from_db(settings)
                logger.warning("Settings version check failed; reloaded worker settings from the database: %s", exc)
            except Exception as reload_exc:
                logger.warning(
                    "Settings version check and database fallback reload failed: %s; %s",
                    exc,
                    reload_exc,
                )

    logger.info("Settings reload signal handler registered on task_prerun")


#: Seconds between settings version checks in an API process.
API_SETTINGS_POLL_SECONDS: float = 5.0


def reload_api_settings_if_stale() -> bool:
    """
    Reload this API process's settings when another process saved a change.

    ``notify_settings_updated`` only reloads the process that handled the save.
    With several API replicas, the others would keep serving old values (for
    example empty OAuth app credentials) until they restart.  This compares the
    shared Redis version key with the version this process last saw and
    reloads from the database when it changed.

    Returns:
        True if settings were reloaded, False otherwise.
    """
    global _last_seen_version
    from app.config import settings

    try:
        r = redis.from_url(settings.redis_url, socket_connect_timeout=2, socket_timeout=2)
        current_version = (r.get(SETTINGS_VERSION_KEY) or b"").decode()
    except Exception as exc:
        logger.debug("API settings version check skipped: %s", type(exc).__name__)
        return False

    if not current_version or current_version == _last_seen_version:
        return False
    if not _last_seen_version:
        # First check after start-up: settings were just loaded from the
        # database, so only remember the version.
        _last_seen_version = current_version
        return False

    from app.utils.config_loader import reload_settings_from_db

    if not reload_settings_from_db(settings):
        return False
    _last_seen_version = current_version
    logger.info("API settings reloaded after a change in another process (version=%s)", current_version)
    try:
        from app.auth import refresh_social_providers

        refresh_social_providers()
    except Exception as exc:
        logger.warning("Could not refresh social login providers after settings reload: %s", exc)
    return True


async def api_settings_reload_loop(interval: float = API_SETTINGS_POLL_SECONDS) -> None:
    """Poll the settings version key and reload stale API settings until cancelled."""
    import asyncio

    while True:
        try:
            await asyncio.to_thread(reload_api_settings_if_stale)
        except Exception as exc:  # noqa: BLE001
            logger.warning("API settings reload check failed: %s", exc)
        await asyncio.sleep(interval)
