#!/usr/bin/env python3

import logging
import os
import socket

from app.config import settings
from app.utils.log_safety import silent_apprise_setup
from app.utils.s3_config import is_valid_s3_endpoint

logger = logging.getLogger(__name__)


def validate_email_config() -> list[str]:
    """Validates email configuration settings"""
    issues = []

    # Check for required email settings
    if not getattr(settings, "email_host", None):
        issues.append("EMAIL_HOST is not configured")
    if not getattr(settings, "email_port", None):
        issues.append("EMAIL_PORT is not configured")

    # Test SMTP server connectivity if host is configured
    if getattr(settings, "email_host", None) and getattr(settings, "email_port", None):
        try:
            # Attempt to resolve the hostname
            socket.gethostbyname(settings.email_host)
        except socket.gaierror:
            issues.append(f"Cannot resolve email host: {settings.email_host}")

    # Check for authentication settings
    if not getattr(settings, "email_username", None):
        issues.append("EMAIL_USERNAME is not configured")
    if not getattr(settings, "email_password", None):
        issues.append("EMAIL_PASSWORD is not configured")

    return issues


def validate_auth_config() -> list[str]:
    """Validates authentication configuration settings"""
    issues = []

    # If auth is enabled, check for required settings
    if getattr(settings, "auth_enabled", False):
        # Check for session secret
        if not getattr(settings, "session_secret", None):
            issues.append("SESSION_SECRET is not configured but AUTH_ENABLED is True")
        elif len(getattr(settings, "session_secret", "")) < 32:
            issues.append("SESSION_SECRET must be at least 32 characters long")

        # Check if using simple authentication or OIDC
        using_simple_auth = bool(
            getattr(settings, "admin_username", None) and getattr(settings, "admin_password", None)
        )

        using_oidc = bool(
            getattr(settings, "authentik_client_id", None)
            and getattr(settings, "authentik_client_secret", None)
            and getattr(settings, "authentik_config_url", None)
        )

        # Check if any social login provider is enabled
        using_social_login = any(
            getattr(settings, f"social_auth_{p}_enabled", False) for p in ("google", "microsoft", "apple", "dropbox")
        )

        # A fresh installation deliberately starts without an external identity
        # provider.  The setup wizard/local signup flow is a valid authentication
        # path until the operator configures OAuth or OIDC.
        using_local_signup = bool(getattr(settings, "allow_local_signup", False))

        if not using_simple_auth and not using_oidc and not using_social_login and not using_local_signup:
            issues.append("Neither simple authentication, OIDC, nor social login are properly configured")

        # If using OIDC, check for provider name
        if using_oidc and not getattr(settings, "oauth_provider_name", None):
            issues.append("OAUTH_PROVIDER_NAME is not configured but OIDC is enabled")

        # Validate individual social login provider configs
        if getattr(settings, "social_auth_google_enabled", False):
            if not getattr(settings, "social_auth_google_client_id", None):
                issues.append("SOCIAL_AUTH_GOOGLE_CLIENT_ID is required when Google login is enabled")
            if not getattr(settings, "social_auth_google_client_secret", None):
                issues.append("SOCIAL_AUTH_GOOGLE_CLIENT_SECRET is required when Google login is enabled")

        if getattr(settings, "social_auth_microsoft_enabled", False):
            if not getattr(settings, "social_auth_microsoft_client_id", None):
                issues.append("SOCIAL_AUTH_MICROSOFT_CLIENT_ID is required when Microsoft login is enabled")
            if not getattr(settings, "social_auth_microsoft_client_secret", None):
                issues.append("SOCIAL_AUTH_MICROSOFT_CLIENT_SECRET is required when Microsoft login is enabled")

        if getattr(settings, "social_auth_apple_enabled", False):
            if not getattr(settings, "social_auth_apple_client_id", None):
                issues.append("SOCIAL_AUTH_APPLE_CLIENT_ID is required when Apple login is enabled")
            if not getattr(settings, "social_auth_apple_team_id", None):
                issues.append("SOCIAL_AUTH_APPLE_TEAM_ID is required when Apple login is enabled")

        if getattr(settings, "social_auth_dropbox_enabled", False):
            if not getattr(settings, "social_auth_dropbox_client_id", None):
                issues.append("SOCIAL_AUTH_DROPBOX_CLIENT_ID is required when Dropbox login is enabled")
            if not getattr(settings, "social_auth_dropbox_client_secret", None):
                issues.append("SOCIAL_AUTH_DROPBOX_CLIENT_SECRET is required when Dropbox login is enabled")

    return issues


def validate_storage_configs() -> dict[str, list[str]]:
    """Validates configuration for all storage providers"""
    issues = {}

    # Validate Dropbox config
    dropbox_issues = []
    if not (
        getattr(settings, "dropbox_app_key", None)
        and getattr(settings, "dropbox_app_secret", None)
        and getattr(settings, "dropbox_refresh_token", None)
    ):
        dropbox_issues.append("Dropbox credentials are not fully configured")
    issues["dropbox"] = dropbox_issues

    # Validate Nextcloud config
    nextcloud_issues = []
    if not (
        getattr(settings, "nextcloud_upload_url", None)
        and getattr(settings, "nextcloud_username", None)
        and getattr(settings, "nextcloud_password", None)
    ):
        nextcloud_issues.append("Nextcloud credentials are not fully configured")
    issues["nextcloud"] = nextcloud_issues

    # Validate SFTP config
    sftp_issues = []
    if not getattr(settings, "sftp_host", None):
        sftp_issues.append("SFTP_HOST is not configured")

    sftp_key_path = getattr(settings, "sftp_private_key", None)
    if sftp_key_path and not os.path.exists(sftp_key_path):
        sftp_issues.append(f"SFTP_KEY_PATH file not found: {sftp_key_path}")

    if not sftp_key_path and not getattr(settings, "sftp_password", None):
        sftp_issues.append("Neither SFTP_KEY_PATH nor SFTP_PASSWORD is configured")

    issues["sftp"] = sftp_issues

    # Validate Email sending (destination-specific settings)
    email_issues = []
    if not getattr(settings, "dest_email_host", None):
        email_issues.append("DEST_EMAIL_HOST is not configured")
    if not getattr(settings, "dest_email_default_recipient", None):
        email_issues.append("DEST_EMAIL_DEFAULT_RECIPIENT is not configured")
    issues["email"] = email_issues

    notion_issues = []
    if not (isinstance(getattr(settings, "notion_api_token", None), str) and settings.notion_api_token.strip()):
        notion_issues.append("NOTION_API_TOKEN is not configured")
    notion_parent_count = sum(
        isinstance(value, str) and bool(value.strip())
        for value in (getattr(settings, "notion_data_source_id", None), getattr(settings, "notion_database_id", None))
    )
    if notion_parent_count != 1:
        notion_issues.append("Exactly one of NOTION_DATA_SOURCE_ID or NOTION_DATABASE_ID must be configured")
    issues["notion"] = notion_issues

    # Validate S3
    s3_issues = []
    if not getattr(settings, "s3_bucket_name", None):
        s3_issues.append("S3_BUCKET_NAME is not configured")
    if not (getattr(settings, "aws_access_key_id", None) and getattr(settings, "aws_secret_access_key", None)):
        s3_issues.append("AWS credentials are not configured")
    issues["s3"] = s3_issues

    secondary_issues = []
    secondary_endpoint = getattr(settings, "s3_secondary_endpoint", None)
    if getattr(settings, "s3_secondary_enabled", False) is True:
        if not is_valid_s3_endpoint(secondary_endpoint):
            secondary_issues.append("S3_SECONDARY_ENDPOINT must be an HTTPS URL")
        for name, label in (
            ("s3_secondary_bucket", "S3_SECONDARY_BUCKET"),
            ("s3_secondary_access_key", "S3_SECONDARY_ACCESS_KEY"),
            ("s3_secondary_secret_key", "S3_SECONDARY_SECRET_KEY"),
        ):
            if not getattr(settings, name, None):
                secondary_issues.append(f"{label} is not configured")
    issues["s3_secondary"] = secondary_issues

    # Validate FTP
    ftp_issues = []
    if not getattr(settings, "ftp_host", None):
        ftp_issues.append("FTP_HOST is not configured")
    if not getattr(settings, "ftp_username", None):
        ftp_issues.append("FTP_USERNAME is not configured")
    if not getattr(settings, "ftp_password", None):
        ftp_issues.append("FTP_PASSWORD is not configured")
    issues["ftp"] = ftp_issues

    # Validate WebDAV
    webdav_issues = []
    if not getattr(settings, "webdav_url", None):
        webdav_issues.append("WEBDAV_URL is not configured")
    if not getattr(settings, "webdav_username", None):
        webdav_issues.append("WEBDAV_USERNAME is not configured")
    if not getattr(settings, "webdav_password", None):
        webdav_issues.append("WEBDAV_PASSWORD is not configured")
    issues["webdav"] = webdav_issues

    # Validate Google Drive
    gdrive_issues = []
    if not getattr(settings, "google_drive_credentials_json", None):
        gdrive_issues.append("GOOGLE_DRIVE_CREDENTIALS_JSON is not configured")
    if not getattr(settings, "google_drive_folder_id", None):
        gdrive_issues.append("GOOGLE_DRIVE_FOLDER_ID is not configured")
    issues["google_drive"] = gdrive_issues

    # Validate Paperless
    paperless_issues = []
    if not getattr(settings, "paperless_host", None):
        paperless_issues.append("PAPERLESS_HOST is not configured")
    if not getattr(settings, "paperless_ngx_api_token", None):
        paperless_issues.append("PAPERLESS_NGX_API_TOKEN is not configured")
    issues["paperless"] = paperless_issues

    # Validate OneDrive
    onedrive_issues = []
    if not (
        getattr(settings, "onedrive_client_id", None)
        and getattr(settings, "onedrive_client_secret", None)
        and getattr(settings, "onedrive_refresh_token", None)
    ):
        onedrive_issues.append("OneDrive credentials are not fully configured")
    issues["onedrive"] = onedrive_issues

    # Validate Uptime Kuma
    uptime_kuma_issues = []
    if not getattr(settings, "uptime_kuma_url", None):
        uptime_kuma_issues.append("UPTIME_KUMA_URL is not configured")
    issues["uptime_kuma"] = uptime_kuma_issues

    return issues


def validate_notification_config() -> list[str]:
    """Check notification configuration"""
    issues = []

    # Check if any notification URLs are configured
    if not getattr(settings, "notification_urls", None):
        issues.append("No notification URLs configured")
    else:
        try:
            # Try initializing Apprise to validate URLs
            import apprise

            a = apprise.Apprise()

            # The issues are logged and shown, so they name the position and never the address.
            for position, url in enumerate(settings.notification_urls, start=1):
                try:
                    with silent_apprise_setup():
                        added = a.add(url)
                    if not added:
                        issues.append(f"Invalid notification URL format: address no. {position}")
                except Exception as e:
                    issues.append(f"Error with notification URL no. {position}: {type(e).__name__}")

        except ImportError:
            issues.append("Apprise module not installed")

    if not issues:
        logger.info("Notification configuration valid")
    else:
        logger.warning(f"Notification configuration issues: {', '.join(issues)}")

    return issues


def _has_any_setting(*names: str) -> bool:
    """Return whether an optional feature has any operator-supplied config."""
    return any(getattr(settings, name, None) not in (None, "", [], ()) for name in names)


def check_all_configs(*, configured_only: bool = False) -> dict[str, list[str] | dict[str, list[str]]]:
    """Run configuration validations and log actionable results.

    ``configured_only`` is used at application startup.  Optional integrations
    that have not been started are not broken and therefore must not make a
    clean installation look unhealthy.  The strict validators remain available
    to the settings and credential-checking surfaces.
    """
    from app.utils.config_validator.settings_display import dump_all_settings

    logger.info("Validating application configuration...")

    # Check if debug is enabled and dump all settings if it is
    if hasattr(settings, "debug") and settings.debug:
        dump_all_settings()

    # Check auth config
    auth_issues = validate_auth_config()
    if auth_issues:
        logger.warning(f"Authentication configuration issues: {', '.join(auth_issues)}")
    else:
        logger.info("Authentication configuration OK")

    # Check email config
    email_issues = validate_email_config()
    email_configured = _has_any_setting("email_host", "email_username", "email_password")
    if configured_only and not email_configured:
        email_issues = []
    if configured_only and not email_configured:
        logger.info("Email is not configured; optional email intake skipped")
    elif email_issues:
        logger.warning(f"Email configuration issues: {', '.join(email_issues)}")
    else:
        logger.info("Email configuration OK")

    # Check storage configs
    storage_issues = validate_storage_configs()
    provider_configured: dict[str, bool] = {provider: True for provider in storage_issues}
    if configured_only:
        provider_settings = {
            "dropbox": ("dropbox_app_key", "dropbox_app_secret", "dropbox_refresh_token"),
            "nextcloud": ("nextcloud_upload_url", "nextcloud_username", "nextcloud_password"),
            "sftp": ("sftp_host", "sftp_private_key", "sftp_password"),
            "email": ("dest_email_host", "dest_email_default_recipient"),
            "notion": ("notion_api_token", "notion_data_source_id", "notion_database_id"),
            "s3": ("s3_bucket_name", "aws_access_key_id", "aws_secret_access_key"),
            "s3_secondary": (
                "s3_secondary_endpoint",
                "s3_secondary_bucket",
                "s3_secondary_access_key",
                "s3_secondary_secret_key",
            ),
            "ftp": ("ftp_host", "ftp_username", "ftp_password"),
            "webdav": ("webdav_url", "webdav_username", "webdav_password"),
            "google_drive": ("google_drive_credentials_json", "google_drive_folder_id"),
            "paperless": ("paperless_host", "paperless_ngx_api_token"),
            "onedrive": ("onedrive_client_id", "onedrive_client_secret", "onedrive_refresh_token"),
            "uptime_kuma": ("uptime_kuma_url",),
        }
        provider_configured = {provider: _has_any_setting(*provider_settings[provider]) for provider in storage_issues}
        provider_configured["notion"] = not getattr(settings, "multi_user_enabled", False) and getattr(
            settings, "notion_enabled", False
        )
        storage_issues = {
            provider: issues if provider_configured[provider] else [] for provider, issues in storage_issues.items()
        }
    for provider, issues in storage_issues.items():
        if configured_only and not provider_configured[provider]:
            logger.info("%s is not configured; optional integration skipped", provider.replace("_", " ").title())
        elif issues:
            logger.warning(f"{provider.capitalize()} configuration issues: {', '.join(issues)}")
        else:
            logger.info(f"{provider.capitalize()} configuration OK")

    # Check notification configuration
    notification_configured = _has_any_setting("notification_urls")
    if configured_only and not notification_configured:
        notification_issues = []
    else:
        notification_issues = validate_notification_config()
    if configured_only and not notification_configured:
        logger.info("Notifications are not configured; optional notifications skipped")
    elif notification_issues:
        logger.warning(f"Notification configuration issues: {', '.join(notification_issues)}")
    else:
        logger.info("Notification configuration OK")

    # Return all identified issues
    return {"auth": auth_issues, "email": email_issues, "storage": storage_issues, "notification": notification_issues}
