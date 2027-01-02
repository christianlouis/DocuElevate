"""
Service for managing application settings with database persistence.

This module provides functionality to:
- Load settings from database with precedence over environment variables
- Save settings to database
- Get setting metadata (descriptions, types, categories)
"""

import logging
import math
from typing import Any, Dict, List, Optional, Tuple

from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.models import ApplicationSettings, SettingsAuditLog
from app.services.security_events import note_setting_change
from app.utils.ocr_provider import KNOWN_OCR_PROVIDERS

logger = logging.getLogger(__name__)

# Define setting metadata for UI display
SETTING_METADATA = {
    # Core Settings
    "database_url": {
        "category": "Core",
        "description": "Database connection URL (e.g., sqlite:///path/to/db.sqlite). Use the Database Wizard for guided setup.",
        "type": "string",
        "sensitive": True,
        "required": True,
        "restart_required": True,
        "help_link": "/database-wizard",
        "help_link_label": "Open Database Wizard",
    },
    "redis_url": {
        "category": "Core",
        "description": "Default Redis connection URL for Celery broker and result storage",
        "type": "string",
        "sensitive": True,
        "required": True,
        "restart_required": True,
    },
    "celery_broker_url": {
        "category": "Core",
        "description": "Optional dedicated Redis URL for the Celery task broker; defaults to Redis URL",
        "type": "string",
        "sensitive": True,
        "required": False,
        "restart_required": True,
    },
    "celery_result_backend": {
        "category": "Core",
        "description": "Optional dedicated Redis URL for Celery task results; defaults to Redis URL",
        "type": "string",
        "sensitive": True,
        "required": False,
        "restart_required": True,
    },
    "celery_backup_queue": {
        "category": "Core",
        "description": "Celery queue consumed by database backup and backup-cleanup workers",
        "type": "string",
        "sensitive": False,
        "required": False,
        "restart_required": True,
    },
    "celery_upload_queue": {
        "category": "Core",
        "description": "Celery queue consumed by external document-upload workers",
        "type": "string",
        "sensitive": False,
        "required": False,
        "restart_required": True,
    },
    "upload_destination_concurrency": {
        "category": "Core",
        "description": "Maximum concurrent uploads per concrete destination; zero disables distributed admission",
        "type": "integer",
        "sensitive": False,
        "required": False,
        "restart_required": True,
        "min": 0,
        "max": 128,
    },
    "upload_destination_lease_seconds": {
        "category": "Core",
        "description": "Crash-recovery lease TTL for one upload destination slot; must exceed the upload hard deadline",
        "type": "integer",
        "sensitive": False,
        "required": False,
        "restart_required": True,
        "min": 1200,
        "max": 7200,
    },
    "db_pool_size": {
        "category": "Core",
        "description": (
            "Number of persistent database connections kept in the pool per worker process. "
            "Ignored for SQLite (which uses NullPool). Default: 10."
        ),
        "type": "integer",
        "sensitive": False,
        "required": False,
        "restart_required": True,
    },
    "db_max_overflow": {
        "category": "Core",
        "description": (
            "Additional database connections allowed beyond db_pool_size under burst load. "
            "Ignored for SQLite. Default: 20."
        ),
        "type": "integer",
        "sensitive": False,
        "required": False,
        "restart_required": True,
    },
    "db_pool_timeout": {
        "category": "Core",
        "description": (
            "Seconds to wait for a database connection from the pool before raising a TimeoutError. "
            "Ignored for SQLite. Default: 30."
        ),
        "type": "integer",
        "sensitive": False,
        "required": False,
        "restart_required": True,
    },
    "db_pool_recycle": {
        "category": "Core",
        "description": (
            "Recycle (close and reopen) database connections after this many seconds "
            "to avoid stale connections. Ignored for SQLite. Default: 1800."
        ),
        "type": "integer",
        "sensitive": False,
        "required": False,
        "restart_required": True,
    },
    "workdir": {
        "category": "Core",
        "description": "Working directory for file storage and processing",
        "type": "string",
        "sensitive": False,
        "required": True,
        "restart_required": True,
    },
    "workdir_min_free_mb": {
        "category": "Core",
        "description": (
            "Minimum free space (MB) on the work directory. Below it, new uploads, watch folders and IMAP "
            "intake pause until space is available. Default: 5120."
        ),
        "type": "integer",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "external_hostname": {
        "category": "Core",
        "description": "External hostname for the application (e.g., docuelevate.example.com)",
        "type": "string",
        "sensitive": False,
        "required": True,  # Required for OAuth redirects and external URLs
        "restart_required": True,
    },
    "public_base_url": {
        "category": "Core",
        "description": (
            "Full public base URL including scheme (e.g., https://docuelevate.example.com). "
            "When set, overrides auto-detected URLs for OAuth redirect URIs. "
            "Required when behind a reverse proxy that does not forward X-Forwarded-Proto."
        ),
        "type": "string",
        "sensitive": False,
        "required": False,
        "restart_required": True,
    },
    "mobile_app_url": {
        "category": "Core",
        "description": (
            "Public link to the mobile app (App Store or public TestFlight link). When set, invitation mails to "
            "members without a login offer the app and bring them in with a one-time code."
        ),
        "type": "string",
        "sensitive": False,
        "required": False,
        "restart_required": True,
    },
    "deployment_label": {
        "category": "Core",
        "description": "Optional deployment suffix shown during onboarding, such as Preprod or Canary",
        "type": "string",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "default_storage_path": {
        "category": "Core",
        "description": "Default folder suggested for new source and destination integrations",
        "type": "string",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "debug": {
        "category": "Core",
        "description": "Enable debug mode for verbose logging",
        "type": "boolean",
        "sensitive": False,
        "required": False,
        "restart_required": True,
    },
    "gotenberg_url": {
        "category": "Core",
        "description": "Gotenberg service URL for document conversion",
        "type": "string",
        "sensitive": False,
        "required": True,
        "restart_required": True,
    },
    # Authentication Settings
    "auth_enabled": {
        "category": "Authentication",
        "description": "Enable authentication for the application",
        "type": "boolean",
        "sensitive": False,
        "required": False,
        "restart_required": True,
    },
    "multi_user_enabled": {
        "category": "Authentication",
        "description": (
            "Enable multi-user mode with individual document spaces per user. "
            "Each user sees only their own documents, uploads, and search results. "
            "Requires auth_enabled=True."
        ),
        "type": "boolean",
        "sensitive": False,
        "required": False,
        "restart_required": True,
    },
    "strict_user_destination_routing": {
        "category": "Authentication",
        "description": "Route owned documents only to the owner's destinations and retry instead of using global destinations on lookup failure.",
        "type": "boolean",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "default_daily_upload_limit": {
        "category": "Authentication",
        "description": (
            "Default maximum document uploads allowed per user per day in multi-user mode. Set to 0 for unlimited."
        ),
        "type": "integer",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "unowned_docs_visible_to_all": {
        "category": "Authentication",
        "description": (
            "Include unclaimed documents in discovery within the user's Tribes. "
            "This setting never grants access across Tribes. Members can already view "
            "non-private documents in their own Tribes."
        ),
        "type": "boolean",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "default_owner_id": {
        "category": "Authentication",
        "description": (
            "Automatically assigns this owner ID to newly ingested documents that would otherwise "
            "have no owner. Start typing to search existing users, or leave empty to keep documents "
            "unowned until claimed."
        ),
        "type": "user_autocomplete",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "session_secret": {
        "category": "Authentication",
        "description": "Secret key for session encryption (min 32 characters)",
        "type": "string",
        "sensitive": True,
        "required": True,  # Required when auth_enabled=True (validated in config.py)
        "restart_required": True,
    },
    "session_secret_previous": {
        "category": "Authentication",
        "description": (
            "Temporary previous session-encryption key used only while running the documented "
            "database key-rotation command. Remove immediately after verification."
        ),
        "type": "string",
        "sensitive": True,
        "required": False,
        "restart_required": True,
        "environment_only": True,
    },
    "session_lifetime_days": {
        "category": "Authentication",
        "description": "Session lifetime in days (default 30). Determines how long a user stays logged in.",
        "type": "integer",
        "sensitive": False,
        "required": False,
        "restart_required": True,
    },
    "session_lifetime_custom_days": {
        "category": "Authentication",
        "description": "Override session_lifetime_days with a custom value. Takes precedence when set.",
        "type": "integer",
        "sensitive": False,
        "required": False,
        "restart_required": True,
    },
    "qr_login_enabled": {
        "category": "Authentication",
        "description": "Enable QR code-based login for mobile device authentication.",
        "type": "boolean",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "qr_login_challenge_ttl_seconds": {
        "category": "Authentication",
        "description": "Time-to-live in seconds for QR login challenges (default 120).",
        "type": "integer",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "admin_username": {
        "category": "Authentication",
        "description": "Admin username for local authentication",
        "type": "string",
        "sensitive": False,
        "required": False,
        "restart_required": True,
    },
    "admin_password": {
        "category": "Authentication",
        "description": "Admin password for local authentication",
        "type": "string",
        "sensitive": True,
        "required": False,
        "restart_required": True,
    },
    "authentik_client_id": {
        "category": "Authentication",
        "description": "Authentik OAuth2 client ID",
        "type": "string",
        "sensitive": False,
        "required": False,
        "restart_required": True,
    },
    "authentik_client_secret": {
        "category": "Authentication",
        "description": "Authentik OAuth2 client secret",
        "type": "string",
        "sensitive": True,
        "required": False,
        "restart_required": True,
    },
    "authentik_config_url": {
        "category": "Authentication",
        "description": "Authentik OpenID Connect configuration URL",
        "type": "string",
        "sensitive": False,
        "required": False,
        "restart_required": True,
    },
    "oauth_provider_name": {
        "category": "Authentication",
        "description": "Display name for OAuth provider (e.g., 'Authentik', 'Keycloak')",
        "type": "string",
        "sensitive": False,
        "required": False,
        "restart_required": True,
    },
    "sso_auto_login": {
        "category": "Authentication",
        "description": (
            "Automatically redirect to SSO login when authentication is required. "
            "Skips the login page and sends users directly to the configured SSO provider."
        ),
        "type": "boolean",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    # Social Login Providers
    "social_auth_google_enabled": {
        "category": "Social Login",
        "description": (
            "Enable Google Sign-In. Requires SOCIAL_AUTH_GOOGLE_CLIENT_ID and "
            "SOCIAL_AUTH_GOOGLE_CLIENT_SECRET from the Google Cloud Console."
        ),
        "type": "boolean",
        "sensitive": False,
        "required": False,
        "restart_required": True,
        "help_link": "https://console.cloud.google.com/apis/credentials",
        "help_link_label": "Google Cloud Console",
    },
    "social_auth_google_client_id": {
        "category": "Social Login",
        "description": "Google OAuth2 client ID from the Google Cloud Console.",
        "type": "string",
        "sensitive": False,
        "required": False,
        "restart_required": True,
    },
    "social_auth_google_client_secret": {
        "category": "Social Login",
        "description": "Google OAuth2 client secret from the Google Cloud Console.",
        "type": "string",
        "sensitive": True,
        "required": False,
        "restart_required": True,
    },
    "social_auth_google_use_global_credentials": {
        "category": "Social Login",
        "description": (
            "When True, Google social login uses the global GOOGLE_DRIVE_CLIENT_ID / "
            "GOOGLE_DRIVE_CLIENT_SECRET credentials (the Google Drive OAuth integration) "
            "instead of requiring separate SOCIAL_AUTH_GOOGLE_CLIENT_ID / "
            "SOCIAL_AUTH_GOOGLE_CLIENT_SECRET values. "
            "Requires SOCIAL_AUTH_GOOGLE_ENABLED=True and global Google Drive OAuth credentials to be set."
        ),
        "type": "boolean",
        "sensitive": False,
        "required": False,
        "restart_required": True,
    },
    "social_auth_microsoft_enabled": {
        "category": "Social Login",
        "description": (
            "Enable Microsoft Sign-In (Azure AD / Microsoft Entra ID). Requires "
            "SOCIAL_AUTH_MICROSOFT_CLIENT_ID and SOCIAL_AUTH_MICROSOFT_CLIENT_SECRET "
            "from Azure App Registrations."
        ),
        "type": "boolean",
        "sensitive": False,
        "required": False,
        "restart_required": True,
        "help_link": "https://portal.azure.com/#blade/Microsoft_AAD_RegisteredApps/ApplicationsListBlade",
        "help_link_label": "Azure Portal",
    },
    "social_auth_microsoft_client_id": {
        "category": "Social Login",
        "description": "Microsoft OAuth2 application (client) ID from Azure App Registrations.",
        "type": "string",
        "sensitive": False,
        "required": False,
        "restart_required": True,
    },
    "social_auth_microsoft_client_secret": {
        "category": "Social Login",
        "description": "Microsoft OAuth2 client secret from Azure App Registrations.",
        "type": "string",
        "sensitive": True,
        "required": False,
        "restart_required": True,
    },
    "social_auth_microsoft_tenant": {
        "category": "Social Login",
        "description": (
            "Azure AD tenant ID or one of 'common', 'organizations', 'consumers'. "
            "Use 'common' to allow any Microsoft account. Use a specific GUID to "
            "restrict to a single organization."
        ),
        "type": "string",
        "sensitive": False,
        "required": False,
        "restart_required": True,
    },
    "social_auth_microsoft_use_global_credentials": {
        "category": "Social Login",
        "description": (
            "When True, Microsoft social login uses the global ONEDRIVE_CLIENT_ID / "
            "ONEDRIVE_CLIENT_SECRET credentials (the OneDrive integration credentials) "
            "instead of requiring separate SOCIAL_AUTH_MICROSOFT_CLIENT_ID / "
            "SOCIAL_AUTH_MICROSOFT_CLIENT_SECRET values. "
            "Requires SOCIAL_AUTH_MICROSOFT_ENABLED=True and global OneDrive credentials to be set."
        ),
        "type": "boolean",
        "sensitive": False,
        "required": False,
        "restart_required": True,
    },
    "social_auth_apple_enabled": {
        "category": "Social Login",
        "description": (
            "Enable Sign in with Apple. Requires an Apple Developer account with "
            "a Services ID configured for Sign in with Apple."
        ),
        "type": "boolean",
        "sensitive": False,
        "required": False,
        "restart_required": True,
        "help_link": "https://developer.apple.com/account/resources/identifiers/list/serviceId",
        "help_link_label": "Apple Developer Portal",
    },
    "social_auth_apple_client_id": {
        "category": "Social Login",
        "description": "Apple Services ID (e.g. com.example.docuelevate).",
        "type": "string",
        "sensitive": False,
        "required": False,
        "restart_required": True,
    },
    "social_auth_apple_team_id": {
        "category": "Social Login",
        "description": "Apple Developer Team ID (10-character alphanumeric string).",
        "type": "string",
        "sensitive": False,
        "required": False,
        "restart_required": True,
    },
    "social_auth_apple_key_id": {
        "category": "Social Login",
        "description": "Apple Sign-In private key ID from the Apple Developer Portal.",
        "type": "string",
        "sensitive": False,
        "required": False,
        "restart_required": True,
    },
    "social_auth_apple_private_key": {
        "category": "Social Login",
        "description": (
            "Apple Sign-In private key (PEM format). Generate this in the Apple Developer Portal. "
            "Paste the entire key content including BEGIN/END headers."
        ),
        "type": "string",
        "sensitive": True,
        "required": False,
        "restart_required": True,
    },
    "social_auth_dropbox_use_global_credentials": {
        "category": "Social Login",
        "description": (
            "When True, Dropbox social login uses the global DROPBOX_APP_KEY / DROPBOX_APP_SECRET "
            "credentials instead of requiring separate SOCIAL_AUTH_DROPBOX_CLIENT_ID / "
            "SOCIAL_AUTH_DROPBOX_CLIENT_SECRET values. "
            "Requires SOCIAL_AUTH_DROPBOX_ENABLED=True and global Dropbox credentials to be set."
        ),
        "type": "boolean",
        "sensitive": False,
        "required": False,
        "restart_required": True,
    },
    "social_auth_dropbox_enabled": {
        "category": "Social Login",
        "description": (
            "Enable Dropbox Sign-In. Uses the same Dropbox App you may already have "
            "configured for storage, or a separate one."
        ),
        "type": "boolean",
        "sensitive": False,
        "required": False,
        "restart_required": True,
    },
    "social_auth_dropbox_client_id": {
        "category": "Social Login",
        "description": "Dropbox OAuth2 App Key from the Dropbox App Console.",
        "type": "string",
        "sensitive": False,
        "required": False,
        "restart_required": True,
    },
    "social_auth_dropbox_client_secret": {
        "category": "Social Login",
        "description": "Dropbox OAuth2 App Secret from the Dropbox App Console.",
        "type": "string",
        "sensitive": True,
        "required": False,
        "restart_required": True,
    },
    "social_auth_github_enabled": {
        "category": "Social Login",
        "description": (
            "Enable GitHub Sign-In. Requires SOCIAL_AUTH_GITHUB_CLIENT_ID and "
            "SOCIAL_AUTH_GITHUB_CLIENT_SECRET from GitHub Developer Settings."
        ),
        "type": "boolean",
        "sensitive": False,
        "required": False,
        "restart_required": True,
        "help_link": "https://github.com/settings/developers",
        "help_link_label": "GitHub Developer Settings",
    },
    "social_auth_github_client_id": {
        "category": "Social Login",
        "description": "GitHub OAuth2 client ID from GitHub Developer Settings.",
        "type": "string",
        "sensitive": False,
        "required": False,
        "restart_required": True,
    },
    "social_auth_github_client_secret": {
        "category": "Social Login",
        "description": "GitHub OAuth2 client secret from GitHub Developer Settings.",
        "type": "string",
        "sensitive": True,
        "required": False,
        "restart_required": True,
    },
    # Keycloak SSO
    "social_auth_keycloak_enabled": {
        "category": "Social Login",
        "description": "Enable Keycloak SSO. Requires server URL, realm, client ID, and client secret.",
        "type": "boolean",
        "sensitive": False,
        "required": False,
        "restart_required": True,
    },
    "social_auth_keycloak_client_id": {
        "category": "Social Login",
        "description": "Keycloak OAuth2 client ID.",
        "type": "string",
        "sensitive": False,
        "required": False,
        "restart_required": True,
    },
    "social_auth_keycloak_client_secret": {
        "category": "Social Login",
        "description": "Keycloak OAuth2 client secret.",
        "type": "string",
        "sensitive": True,
        "required": False,
        "restart_required": True,
    },
    "social_auth_keycloak_server_url": {
        "category": "Social Login",
        "description": "Keycloak server base URL (e.g. https://keycloak.example.com).",
        "type": "string",
        "sensitive": False,
        "required": False,
        "restart_required": True,
    },
    "social_auth_keycloak_realm": {
        "category": "Social Login",
        "description": "Keycloak realm name.",
        "type": "string",
        "sensitive": False,
        "required": False,
        "restart_required": True,
    },
    # Generic OAuth2 SSO
    "social_auth_generic_oauth2_enabled": {
        "category": "Social Login",
        "description": "Enable a generic OAuth2 SSO provider.",
        "type": "boolean",
        "sensitive": False,
        "required": False,
        "restart_required": True,
    },
    "social_auth_generic_oauth2_client_id": {
        "category": "Social Login",
        "description": "Generic OAuth2 client ID.",
        "type": "string",
        "sensitive": False,
        "required": False,
        "restart_required": True,
    },
    "social_auth_generic_oauth2_client_secret": {
        "category": "Social Login",
        "description": "Generic OAuth2 client secret.",
        "type": "string",
        "sensitive": True,
        "required": False,
        "restart_required": True,
    },
    "social_auth_generic_oauth2_authorize_url": {
        "category": "Social Login",
        "description": "Generic OAuth2 authorization URL.",
        "type": "string",
        "sensitive": False,
        "required": False,
        "restart_required": True,
    },
    "social_auth_generic_oauth2_token_url": {
        "category": "Social Login",
        "description": "Generic OAuth2 token endpoint URL.",
        "type": "string",
        "sensitive": False,
        "required": False,
        "restart_required": True,
    },
    "social_auth_generic_oauth2_userinfo_url": {
        "category": "Social Login",
        "description": "Generic OAuth2 userinfo endpoint URL.",
        "type": "string",
        "sensitive": False,
        "required": False,
        "restart_required": True,
    },
    "social_auth_generic_oauth2_scope": {
        "category": "Social Login",
        "description": "Space-separated list of OAuth2 scopes to request (default: openid profile email).",
        "type": "string",
        "sensitive": False,
        "required": False,
        "restart_required": True,
    },
    "social_auth_generic_oauth2_name": {
        "category": "Social Login",
        "description": "Display name for the generic OAuth2 provider button on the login page.",
        "type": "string",
        "sensitive": False,
        "required": False,
        "restart_required": True,
    },
    # SAML2 SSO
    "social_auth_saml2_enabled": {
        "category": "Social Login",
        "description": "Enable SAML2 SSO authentication.",
        "type": "boolean",
        "sensitive": False,
        "required": False,
        "restart_required": True,
    },
    "social_auth_saml2_entity_id": {
        "category": "Social Login",
        "description": "SAML2 Identity Provider Entity ID.",
        "type": "string",
        "sensitive": False,
        "required": False,
        "restart_required": True,
    },
    "social_auth_saml2_sso_url": {
        "category": "Social Login",
        "description": "SAML2 Identity Provider SSO URL.",
        "type": "string",
        "sensitive": False,
        "required": False,
        "restart_required": True,
    },
    "social_auth_saml2_certificate": {
        "category": "Social Login",
        "description": "SAML2 Identity Provider X.509 certificate (PEM format).",
        "type": "string",
        "sensitive": True,
        "required": False,
        "restart_required": True,
    },
    "social_auth_saml2_name": {
        "category": "Social Login",
        "description": "Display name for the SAML2 provider.",
        "type": "string",
        "sensitive": False,
        "required": False,
        "restart_required": True,
    },
    # AI Services
    "openai_api_key": {
        "category": "AI Services",
        "description": "API key for the AI provider (required for OpenAI, Azure, LiteLLM; unused for Ollama)",
        "type": "string",
        "sensitive": True,
        "required": False,
        "restart_required": False,
    },
    "openai_no_training_api_key": {
        "category": "AI Services",
        "description": (
            "Second key for the same endpoint as OPENAI_API_KEY, from a project without data sharing for training. "
            "When set, every AI call and embedding uses it, except for documents that belong only to an account that "
            "allowed training. Empty = OPENAI_API_KEY is used for everything."
        ),
        "type": "string",
        "sensitive": True,
        "required": False,
        "restart_required": False,
    },
    "openai_base_url": {
        "category": "AI Services",
        "description": "API base URL – override for Azure endpoints, local proxies, or LiteLLM (default: https://api.openai.com/v1)",
        "type": "string",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "openai_model": {
        "category": "AI Services",
        "description": "Fallback model name used when AI_MODEL is not set (e.g. gpt-5-mini)",
        "type": "model_picker",
        "sensitive": False,
        "required": False,
        "restart_required": False,
        "suggested_models": [
            "gpt-4o",
            "gpt-4-turbo",
            "gpt-4",
            "gpt-3.5-turbo",
            "o1",
            "o1-mini",
            "o3",
            "o3-mini",
            "gpt-5",
            "gpt-5-nano",
            "claude-3-5-sonnet-20241022",
            "claude-3-5-haiku-20241022",
            "claude-3-opus-20240229",
            "gemini-1.5-pro",
            "gemini-1.5-flash",
            "gemini-2.0-flash-exp",
            "llama3.2",
            "qwen2.5:7b",
            "phi3",
            "mistral",
        ],
    },
    "ai_provider": {
        "category": "AI Services",
        "description": "Active AI provider for metadata extraction and OCR refinement",
        "type": "string",
        "sensitive": False,
        "required": False,
        "restart_required": False,
        "options": ["openai", "azure", "anthropic", "gemini", "ollama", "openrouter", "portkey", "litellm"],
    },
    "ai_quality_levels": {
        "category": "AI Services",
        "description_key": "ai_quality.setting_levels",
        "description": "JSON list of metadata quality levels in increasing order. Configure on the server.",
        "type": "string",
        "sensitive": True,
        "environment_only": True,
        "required": False,
        "restart_required": True,
    },
    "ai_quality_default_level": {
        "category": "AI Services",
        "description_key": "ai_quality.setting_default",
        "description": "Quality key for new documents, automatic processing and retries.",
        "type": "string",
        "sensitive": False,
        "required": False,
        "restart_required": True,
        "options": ["standard", "gruendlich", "maximal"],
    },
    "ai_model": {
        "category": "AI Services",
        "description": "Model name for the selected provider (overrides OPENAI_MODEL). E.g. gpt-4o, claude-3-5-sonnet-20241022, gemini-1.5-pro, llama3.2",
        "type": "model_picker",
        "sensitive": False,
        "required": False,
        "restart_required": False,
        "suggested_models": [
            "gpt-4o",
            "gpt-4-turbo",
            "gpt-4",
            "gpt-3.5-turbo",
            "o1",
            "o1-mini",
            "o3",
            "o3-mini",
            "gpt-5",
            "gpt-5-nano",
            "claude-3-5-sonnet-20241022",
            "claude-3-5-haiku-20241022",
            "claude-3-opus-20240229",
            "gemini-1.5-pro",
            "gemini-1.5-flash",
            "gemini-2.0-flash-exp",
            "llama3.2",
            "qwen2.5:7b",
            "phi3",
            "mistral",
        ],
    },
    "provider_limits_enabled": {
        "category": "AI Services",
        "description": "Enable shared Redis admission limits for upstream provider calls",
        "type": "boolean",
        "sensitive": False,
        "required": False,
        "restart_required": True,
    },
    "provider_limits_rpm": {
        "category": "AI Services",
        "description": "Requests per rolling minute per provider/model/credential; zero disables this dimension",
        "type": "integer",
        "sensitive": False,
        "required": False,
        "restart_required": True,
        "min": 0,
    },
    "provider_limits_tpm": {
        "category": "AI Services",
        "description": "Estimated input tokens per rolling minute per provider/model/credential",
        "type": "integer",
        "sensitive": False,
        "required": False,
        "restart_required": True,
        "min": 0,
    },
    "provider_limits_pages_per_minute": {
        "category": "AI Services",
        "description": "OCR pages per rolling minute per provider/model/credential",
        "type": "integer",
        "sensitive": False,
        "required": False,
        "restart_required": True,
        "min": 0,
    },
    "provider_limits_concurrency": {
        "category": "AI Services",
        "description": "Maximum concurrent upstream calls per provider/model/credential",
        "type": "integer",
        "sensitive": False,
        "required": False,
        "restart_required": True,
        "min": 0,
    },
    "provider_limits_lease_seconds": {
        "category": "AI Services",
        "description": "Crash-recovery lease in seconds for provider admission slots",
        "type": "integer",
        "sensitive": False,
        "required": False,
        "restart_required": True,
        "min": 10,
        "max": 3600,
    },
    "provider_limits_overrides": {
        "category": "AI Services",
        "description": "JSON budgets overriding the global provider admission limits",
        "type": "string",
        "sensitive": False,
        "required": False,
        "restart_required": True,
    },
    "provider_limits_max_retries": {
        "category": "AI Services",
        "description": "Maximum bounded retries while waiting for provider admission",
        "type": "integer",
        "sensitive": False,
        "required": False,
        "restart_required": True,
        "min": 3,
        "max": 1000,
    },
    "rag_chat_model": {
        "category": "AI Services",
        "description": "Model used only for source-grounded document chat (independent from metadata extraction and OCR refinement)",
        "type": "model_picker",
        "sensitive": False,
        "required": False,
        "restart_required": False,
        "suggested_models": [
            "gpt-5-nano",
            "gpt-5-mini",
            "gpt-5",
            "gpt-4o",
            "claude-3-5-haiku-20241022",
            "claude-3-5-sonnet-20241022",
            "gemini-1.5-flash",
            "gemini-1.5-pro",
            "llama3.2",
        ],
    },
    "rag_query_planner_model": {
        "category": "AI Services",
        "description": "Optional model for the short document-retrieval planning request; empty reuses the RAG chat model",
        "type": "model_picker",
        "sensitive": False,
        "required": False,
        "restart_required": False,
        "suggested_models": ["gpt-5-nano", "gpt-5-mini", "gpt-4o"],
    },
    "rag_research_target_seconds": {
        "category": "AI Services",
        "description": "Target response seconds for adaptive document research (p90 SLO, not a hard timeout)",
        "type": "integer",
        "sensitive": False,
        "required": False,
        "restart_required": False,
        "min": 15,
        "max": 300,
    },
    "rag_research_lexical_min_score": {
        "category": "AI Services",
        "description": "Minimum Meilisearch ranking score for planned research candidates",
        "type": "float",
        "sensitive": False,
        "required": False,
        "restart_required": False,
        "min": 0.0,
        "max": 1.0,
    },
    "rag_research_semantic_min_score": {
        "category": "AI Services",
        "description": "Minimum Qdrant similarity score for semantic research expansion",
        "type": "float",
        "sensitive": False,
        "required": False,
        "restart_required": False,
        "min": 0.0,
        "max": 1.0,
    },
    "knowledge_research_retention_days": {
        "category": "AI Services",
        "description": "Days to retain completed, failed, or cancelled document research questions and answers",
        "type": "integer",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "anthropic_api_key": {
        "category": "AI Services",
        "description": "Anthropic API key (required when AI_PROVIDER=anthropic)",
        "type": "string",
        "sensitive": True,
        "required": False,
        "restart_required": False,
    },
    "gemini_api_key": {
        "category": "AI Services",
        "description": "Google AI Studio API key (required when AI_PROVIDER=gemini)",
        "type": "string",
        "sensitive": True,
        "required": False,
        "restart_required": False,
    },
    "ollama_base_url": {
        "category": "AI Services",
        "description": "Ollama server URL for local LLM inference (used when AI_PROVIDER=ollama)",
        "type": "string",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "openrouter_api_key": {
        "category": "AI Services",
        "description": "OpenRouter API key (required when AI_PROVIDER=openrouter)",
        "type": "string",
        "sensitive": True,
        "required": False,
        "restart_required": False,
    },
    "openrouter_base_url": {
        "category": "AI Services",
        "description": "OpenRouter gateway URL (default: https://openrouter.ai/api/v1)",
        "type": "string",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "portkey_api_key": {
        "category": "AI Services",
        "description": "Portkey account API key (required when AI_PROVIDER=portkey)",
        "type": "string",
        "sensitive": True,
        "required": False,
        "restart_required": False,
    },
    "portkey_virtual_key": {
        "category": "AI Services",
        "description": "Portkey Virtual Key – routes to provider credentials stored in the Portkey vault (optional)",
        "type": "string",
        "sensitive": True,
        "required": False,
        "restart_required": False,
    },
    "portkey_config": {
        "category": "AI Services",
        "description": "Portkey Config ID for advanced routing, fallbacks, and load balancing (optional, e.g. pc-my-config-abc123)",
        "type": "string",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "portkey_base_url": {
        "category": "AI Services",
        "description": "Portkey gateway URL (default: https://api.portkey.ai/v1; override for self-hosted deployments)",
        "type": "string",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "azure_openai_api_version": {
        "category": "AI Services",
        "description": "Azure OpenAI API version string (used when AI_PROVIDER=azure, default: 2024-02-01)",
        "type": "string",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    # Azure Document Intelligence (OCR) – separate from the AI provider above
    "azure_ai_key": {
        "category": "AI Services",
        "description": "Azure Document Intelligence API key for OCR processing",
        "type": "string",
        "sensitive": True,
        "required": False,
        "restart_required": False,
    },
    "azure_region": {
        "category": "AI Services",
        "description": "Azure region for Document Intelligence services (e.g., eastus)",
        "type": "autocomplete",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "azure_endpoint": {
        "category": "AI Services",
        "description": "Azure Document Intelligence endpoint URL",
        "type": "string",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    # Document Translation
    "default_document_language": {
        "category": "AI Services",
        "description": (
            "ISO 639-1 language code for the default document translation target "
            "(e.g. 'en', 'de', 'fr'). Documents whose detected language differs "
            "are automatically translated into this language after processing."
        ),
        "type": "string",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "auto_translate_enabled": {
        "category": "AI Services",
        "description": (
            "Automatically translate processed documents into the default document language. "
            "Disable to save AI calls; on-demand translation via the API/UI keeps working."
        ),
        "type": "boolean",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "auto_translate_max_chars": {
        "category": "AI Services",
        "description": (
            "Longest document text, in characters, that is translated automatically. "
            "Longer documents are skipped to limit AI cost. 0 means no limit."
        ),
        "type": "integer",
        "sensitive": False,
        "required": False,
        "restart_required": False,
        "min": 0,
    },
    # OCR Engine Configuration
    "ocr_providers": {
        "category": "OCR Engines",
        "description": (
            "Active OCR engines. Select one or more engines to enable. "
            "When multiple engines are selected all run in parallel and results are merged. "
            "Stored as a comma-separated list (e.g. azure,tesseract)."
        ),
        "type": "multiselect",
        "sensitive": False,
        "required": False,
        "restart_required": False,
        "options": KNOWN_OCR_PROVIDERS,
    },
    "ocr_photo_fallback": {
        "category": "OCR Engines",
        "description": (
            "Read pages again with the local rapidocr engine when they are phone photos or Tesseract's text is "
            "unusable. Needs onnxruntime (included in the lite image). Downloads 13 MB of models once."
        ),
        "type": "boolean",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "local_ocr_dir": {
        "category": "OCR Engines",
        "description": "Directory for the model files of the rapidocr engine. Default: <workdir>/models/ocr.",
        "type": "string",
        "sensitive": False,
        "required": False,
        "restart_required": True,
    },
    "scan_cleanup_enabled": {
        "category": "OCR Engines",
        "description": "Straighten, orient and trim scanner borders on image-only pages before OCR.",
        "description_key": "scan_cleanup.setting_enabled",
        "type": "boolean",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "scan_cleanup_max_pages": {
        "category": "OCR Engines",
        "description": "Skip scan clean-up for documents above this page count (default 40).",
        "description_key": "scan_cleanup.setting_max_pages",
        "type": "integer",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "ocr_embed_text_layer": {
        "category": "OCR Engines",
        "description": (
            "Put the recognized text into scanned PDFs, so you can search and select it in every copy. "
            "When this is off, only DocuElevate can search the text. "
            "Turn it off only when the worker is short of memory."
        ),
        "description_key": "scan_cleanup.setting_embedding",
        "type": "boolean",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "text_layer_backfill_enabled": {
        "category": "OCR Engines",
        "description": (
            "Allow the command docuelevate text-layer to add the recognized text to scans processed without it, "
            "and to replace the copies already delivered. The trial run always works."
        ),
        "description_key": "scan_cleanup.setting_text_layer_backfill",
        "type": "boolean",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "ocr_merge_strategy": {
        "category": "OCR Engines",
        "description": (
            "Strategy for merging results from multiple OCR providers. "
            "ai_merge: use AI to produce best merged text (default); "
            "longest: return the result with most characters; "
            "primary: return only the first provider's result."
        ),
        "type": "string",
        "sensitive": False,
        "required": False,
        "restart_required": False,
        "options": ["ai_merge", "longest", "primary"],
    },
    # OCR – Tesseract
    "tesseract_cmd": {
        "category": "OCR Engines",
        "description": "Path to the Tesseract binary (e.g. /usr/bin/tesseract). Leave blank to use system PATH.",
        "type": "string",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "tesseract_language": {
        "category": "OCR Engines",
        "description": (
            "Tesseract language code(s), e.g. 'eng' or 'eng+deu'. "
            "Combine multiple with '+'. Default: eng+deu (English + German)."
        ),
        "type": "autocomplete",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    # OCR – EasyOCR
    "easyocr_languages": {
        "category": "OCR Engines",
        "description": ("Comma-separated EasyOCR language codes, e.g. 'en,de,fr'. Default: en,de (English + German)."),
        "type": "autocomplete",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "easyocr_gpu": {
        "category": "OCR Engines",
        "description": "Enable GPU acceleration for EasyOCR (requires CUDA). Default: False.",
        "type": "boolean",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    # OCR – Mistral
    "mistral_api_key": {
        "category": "OCR Engines",
        "description": "Mistral API key (required when 'mistral' is in OCR_PROVIDERS).",
        "type": "string",
        "sensitive": True,
        "required": False,
        "restart_required": False,
    },
    "mistral_ocr_model": {
        "category": "OCR Engines",
        "description": "Mistral OCR model name. Default: mistral-ocr-latest.",
        "type": "string",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    # OCR – Google Cloud Document AI
    "google_docai_credentials_json": {
        "category": "OCR Engines",
        "description": (
            "Google Cloud service account credentials JSON for Document AI "
            "(optional; falls back to google_drive_credentials_json or Application Default Credentials)."
        ),
        "type": "string",
        "sensitive": True,
        "required": False,
        "restart_required": False,
    },
    "google_docai_project_id": {
        "category": "OCR Engines",
        "description": "GCP project ID for Google Cloud Document AI (required when 'google_docai' is in OCR_PROVIDERS).",
        "type": "string",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "google_docai_processor_id": {
        "category": "OCR Engines",
        "description": "Document AI processor ID (required when 'google_docai' is in OCR_PROVIDERS).",
        "type": "string",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "google_docai_location": {
        "category": "OCR Engines",
        "description": "Document AI processor location (e.g. 'us' or 'eu'). Default: us.",
        "type": "string",
        "sensitive": False,
        "required": False,
        "restart_required": False,
        "options": ["us", "eu"],
    },
    # Storage Providers - Dropbox
    "dropbox_enabled": {
        "category": "Storage Providers",
        "description": "Enable Dropbox as an upload destination. When disabled, no documents will be sent to Dropbox even if credentials are configured.",
        "type": "boolean",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "dropbox_app_key": {
        "category": "Storage Providers",
        "description": "Dropbox app key for OAuth authentication",
        "type": "string",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "dropbox_app_secret": {
        "category": "Storage Providers",
        "description": "Dropbox app secret for OAuth authentication",
        "type": "string",
        "sensitive": True,
        "required": False,
        "restart_required": False,
    },
    "dropbox_folder": {
        "category": "Storage Providers",
        "description": "Dropbox folder path for document storage",
        "type": "string",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "dropbox_refresh_token": {
        "category": "Storage Providers",
        "description": "Dropbox OAuth refresh token",
        "type": "string",
        "sensitive": True,
        "required": False,
        "restart_required": False,
    },
    "dropbox_allow_global_credentials_for_integrations": {
        "category": "Storage Providers",
        "description": (
            "When True, users may authorize their personal Dropbox integrations using the global "
            "DROPBOX_APP_KEY / DROPBOX_APP_SECRET credentials configured by the admin, without "
            "needing to create their own Dropbox app."
        ),
        "type": "boolean",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    # Storage Providers - Nextcloud
    "nextcloud_enabled": {
        "category": "Storage Providers",
        "description": "Enable Nextcloud as an upload destination. When disabled, no documents will be sent to Nextcloud even if credentials are configured.",
        "type": "boolean",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "nextcloud_upload_url": {
        "category": "Storage Providers",
        "description": "Nextcloud WebDAV upload URL",
        "type": "string",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "nextcloud_username": {
        "category": "Storage Providers",
        "description": "Nextcloud username for authentication",
        "type": "string",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "nextcloud_password": {
        "category": "Storage Providers",
        "description": "Nextcloud password or app password",
        "type": "string",
        "sensitive": True,
        "required": False,
        "restart_required": False,
    },
    "nextcloud_folder": {
        "category": "Storage Providers",
        "description": "Nextcloud folder path for document storage",
        "type": "string",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    # Storage Providers - Paperless-ngx
    "paperless_enabled": {
        "category": "Storage Providers",
        "description": "Enable Paperless-ngx as an upload destination. When disabled, no documents will be sent to Paperless-ngx even if credentials are configured.",
        "type": "boolean",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "paperless_ngx_api_token": {
        "category": "Storage Providers",
        "description": "Paperless-ngx API authentication token",
        "type": "string",
        "sensitive": True,
        "required": False,
        "restart_required": False,
    },
    "paperless_host": {
        "category": "Storage Providers",
        "description": "Paperless-ngx host URL (e.g., https://paperless.example.com)",
        "type": "string",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    # Storage Providers - Notion (global destination; single-user only)
    "notion_enabled": {
        "category": "Storage Providers",
        "description": "Enable global Notion uploads; blocked automatically when multi-user mode is enabled.",
        "type": "boolean",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "notion_api_token": {
        "category": "Storage Providers",
        "description": "Notion internal integration token",
        "type": "string",
        "sensitive": True,
        "required": False,
        "restart_required": False,
    },
    "notion_data_source_id": {
        "category": "Storage Providers",
        "description": "Notion data source UUID (or configure NOTION_DATABASE_ID)",
        "type": "string",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "notion_database_id": {
        "category": "Storage Providers",
        "description": "Notion database UUID resolved to a single data source",
        "type": "string",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "notion_title_property": {
        "category": "Storage Providers",
        "description": "Optional Notion title property name",
        "type": "string",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "notion_attach_pdf": {
        "category": "Storage Providers",
        "description": "Attach the processed PDF to the Notion page",
        "type": "boolean",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "notion_document_url_base": {
        "category": "Storage Providers",
        "description": "Optional HTTPS DocuElevate base URL linked from Notion pages",
        "type": "string",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    # Storage Providers - Google Drive
    "google_drive_enabled": {
        "category": "Storage Providers",
        "description": "Enable Google Drive as an upload destination. When disabled, no documents will be sent to Google Drive even if credentials are configured.",
        "type": "boolean",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "google_drive_credentials_json": {
        "category": "Storage Providers",
        "description": "Google Drive service account credentials JSON",
        "type": "string",
        "sensitive": True,
        "required": False,
        "restart_required": False,
    },
    "google_drive_folder_id": {
        "category": "Storage Providers",
        "description": "Google Drive folder ID for document storage",
        "type": "string",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "google_drive_delegate_to": {
        "category": "Storage Providers",
        "description": "Optional delegated user email for Google Drive service account",
        "type": "string",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "google_drive_use_oauth": {
        "category": "Storage Providers",
        "description": "Use OAuth instead of service account for Google Drive",
        "type": "boolean",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "google_drive_client_id": {
        "category": "Storage Providers",
        "description": "Google Drive OAuth client ID",
        "type": "string",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "google_drive_client_secret": {
        "category": "Storage Providers",
        "description": "Google Drive OAuth client secret",
        "type": "string",
        "sensitive": True,
        "required": False,
        "restart_required": False,
    },
    "google_drive_refresh_token": {
        "category": "Storage Providers",
        "description": "Google Drive OAuth refresh token",
        "type": "string",
        "sensitive": True,
        "required": False,
        "restart_required": False,
    },
    # Storage Providers - OneDrive
    "onedrive_enabled": {
        "category": "Storage Providers",
        "description": "Enable OneDrive as an upload destination. When disabled, no documents will be sent to OneDrive even if credentials are configured.",
        "type": "boolean",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "onedrive_client_id": {
        "category": "Storage Providers",
        "description": "OneDrive OAuth client ID",
        "type": "string",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "onedrive_client_secret": {
        "category": "Storage Providers",
        "description": "OneDrive OAuth client secret",
        "type": "string",
        "sensitive": True,
        "required": False,
        "restart_required": False,
    },
    "onedrive_tenant_id": {
        "category": "Storage Providers",
        "description": "OneDrive tenant ID (use 'common' for personal accounts)",
        "type": "string",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "onedrive_refresh_token": {
        "category": "Storage Providers",
        "description": "OneDrive OAuth refresh token",
        "type": "string",
        "sensitive": True,
        "required": False,
        "restart_required": False,
    },
    "onedrive_folder_path": {
        "category": "Storage Providers",
        "description": "OneDrive folder path for document storage",
        "type": "string",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    # Storage Providers - Box
    "box_client_id": {
        "category": "Storage Providers",
        "description": "Client ID of the Box app people sign in with to connect their own Box account",
        "type": "string",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "box_client_secret": {
        "category": "Storage Providers",
        "description": "Client secret of the Box app",
        "type": "string",
        "sensitive": True,
        "required": False,
        "restart_required": False,
    },
    # Storage Providers - SharePoint
    "sharepoint_client_id": {
        "category": "Storage Providers",
        "description": "SharePoint Azure AD application (client) ID",
        "type": "string",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "sharepoint_client_secret": {
        "category": "Storage Providers",
        "description": "SharePoint Azure AD client secret",
        "type": "string",
        "sensitive": True,
        "required": False,
        "restart_required": False,
    },
    "sharepoint_tenant_id": {
        "category": "Storage Providers",
        "description": "SharePoint Azure AD tenant ID (use 'common' for multi-tenant apps)",
        "type": "string",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "sharepoint_refresh_token": {
        "category": "Storage Providers",
        "description": "SharePoint OAuth refresh token",
        "type": "string",
        "sensitive": True,
        "required": False,
        "restart_required": False,
    },
    "sharepoint_site_url": {
        "category": "Storage Providers",
        "description": "SharePoint site URL (e.g. https://tenant.sharepoint.com/sites/sitename)",
        "type": "string",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "sharepoint_document_library": {
        "category": "Storage Providers",
        "description": "SharePoint document library name (default: 'Documents')",
        "type": "string",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "sharepoint_folder_path": {
        "category": "Storage Providers",
        "description": "Subfolder path inside the SharePoint document library",
        "type": "string",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    # Storage Providers - WebDAV
    "webdav_enabled": {
        "category": "Storage Providers",
        "description": "Enable WebDAV as an upload destination. When disabled, no documents will be sent to WebDAV even if credentials are configured.",
        "type": "boolean",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "webdav_url": {
        "category": "Storage Providers",
        "description": "WebDAV server URL",
        "type": "string",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "webdav_username": {
        "category": "Storage Providers",
        "description": "WebDAV username for authentication",
        "type": "string",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "webdav_password": {
        "category": "Storage Providers",
        "description": "WebDAV password for authentication",
        "type": "string",
        "sensitive": True,
        "required": False,
        "restart_required": False,
    },
    "webdav_folder": {
        "category": "Storage Providers",
        "description": "WebDAV folder path for document storage",
        "type": "string",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "webdav_verify_ssl": {
        "category": "Storage Providers",
        "description": "Verify SSL certificates for WebDAV connections",
        "type": "boolean",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    # Storage Providers - FTP
    "ftp_enabled": {
        "category": "Storage Providers",
        "description": "Enable FTP as an upload destination. When disabled, no documents will be sent to FTP even if credentials are configured.",
        "type": "boolean",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "ftp_host": {
        "category": "Storage Providers",
        "description": "FTP server hostname or IP address",
        "type": "string",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "ftp_port": {
        "category": "Storage Providers",
        "description": "FTP server port (default: 21)",
        "type": "integer",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "ftp_username": {
        "category": "Storage Providers",
        "description": "FTP username for authentication",
        "type": "string",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "ftp_password": {
        "category": "Storage Providers",
        "description": "FTP password for authentication",
        "type": "string",
        "sensitive": True,
        "required": False,
        "restart_required": False,
    },
    "ftp_folder": {
        "category": "Storage Providers",
        "description": "FTP folder path for document storage",
        "type": "string",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "ftp_use_tls": {
        "category": "Storage Providers",
        "description": "Use TLS encryption for FTP connections (FTPS)",
        "type": "boolean",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "ftp_allow_plaintext": {
        "category": "Storage Providers",
        "description": "Allow fallback to plaintext FTP if TLS fails",
        "type": "boolean",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    # Storage Providers - SFTP
    "sftp_enabled": {
        "category": "Storage Providers",
        "description": "Enable SFTP as an upload destination. When disabled, no documents will be sent to SFTP even if credentials are configured.",
        "type": "boolean",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "sftp_host": {
        "category": "Storage Providers",
        "description": "SFTP server hostname or IP address",
        "type": "string",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "sftp_port": {
        "category": "Storage Providers",
        "description": "SFTP server port (default: 22)",
        "type": "integer",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "sftp_username": {
        "category": "Storage Providers",
        "description": "SFTP username for authentication",
        "type": "string",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "sftp_password": {
        "category": "Storage Providers",
        "description": "SFTP password for authentication",
        "type": "string",
        "sensitive": True,
        "required": False,
        "restart_required": False,
    },
    "sftp_folder": {
        "category": "Storage Providers",
        "description": "SFTP folder path for document storage",
        "type": "string",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "sftp_private_key": {
        "category": "Storage Providers",
        "description": "SFTP private key for key-based authentication",
        "type": "string",
        "sensitive": True,
        "required": False,
        "restart_required": False,
    },
    "sftp_private_key_passphrase": {
        "category": "Storage Providers",
        "description": "Passphrase for encrypted SFTP private key",
        "type": "string",
        "sensitive": True,
        "required": False,
        "restart_required": False,
    },
    "sftp_known_hosts_file": {
        "category": "Storage Providers",
        "description": "Operator-managed known-hosts file used to verify SFTP server keys",
        "type": "string",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "sftp_disable_host_key_verification": {
        "category": "Storage Providers",
        "description": "Disable host key verification (not recommended for production)",
        "type": "boolean",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    # Storage Providers - iCloud Drive
    "icloud_enabled": {
        "category": "Storage Providers",
        "description": "Enable iCloud Drive as an upload destination. When disabled, no documents will be sent to iCloud Drive even if credentials are configured.",
        "type": "boolean",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "icloud_username": {
        "category": "Storage Providers",
        "description": "Apple ID email address for iCloud Drive authentication",
        "type": "string",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "icloud_password": {
        "category": "Storage Providers",
        "description": "App-specific password for iCloud Drive (generate at https://appleid.apple.com)",
        "type": "string",
        "sensitive": True,
        "required": False,
        "restart_required": False,
    },
    "icloud_folder": {
        "category": "Storage Providers",
        "description": "Target folder path in iCloud Drive (e.g. Documents/Uploads)",
        "type": "string",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "icloud_cookie_directory": {
        "category": "Storage Providers",
        "description": "Directory for persisting iCloud session cookies (default: ~/.pyicloud)",
        "type": "string",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    # Storage Providers - AWS S3
    "s3_enabled": {
        "category": "Storage Providers",
        "description": "Enable Amazon S3 as an upload destination. When disabled, no documents will be sent to S3 even if credentials are configured.",
        "type": "boolean",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "aws_access_key_id": {
        "category": "Storage Providers",
        "description": "AWS access key ID for S3",
        "type": "string",
        "sensitive": True,
        "required": False,
        "restart_required": False,
    },
    "aws_secret_access_key": {
        "category": "Storage Providers",
        "description": "AWS secret access key for S3",
        "type": "string",
        "sensitive": True,
        "required": False,
        "restart_required": False,
    },
    "aws_region": {
        "category": "Storage Providers",
        "description": "AWS region for S3 bucket (default: us-east-1)",
        "type": "autocomplete",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "s3_bucket_name": {
        "category": "Storage Providers",
        "description": "S3 bucket name for document storage",
        "type": "string",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "s3_folder_prefix": {
        "category": "Storage Providers",
        "description": "Optional folder prefix in S3 bucket (e.g., 'uploads/')",
        "type": "string",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "s3_storage_class": {
        "category": "Storage Providers",
        "description": "S3 storage class (e.g., STANDARD, INTELLIGENT_TIERING)",
        "type": "string",
        "sensitive": False,
        "required": False,
        "restart_required": False,
        "options": [
            "STANDARD",
            "REDUCED_REDUNDANCY",
            "STANDARD_IA",
            "ONEZONE_IA",
            "INTELLIGENT_TIERING",
            "GLACIER",
            "DEEP_ARCHIVE",
            "GLACIER_IR",
        ],
    },
    "s3_acl": {
        "category": "Storage Providers",
        "description": "S3 object ACL (e.g., private, public-read)",
        "type": "string",
        "sensitive": False,
        "required": False,
        "restart_required": False,
        "options": [
            "private",
            "public-read",
            "public-read-write",
            "authenticated-read",
            "aws-exec-read",
            "bucket-owner-read",
            "bucket-owner-full-control",
        ],
    },
    "s3_secondary_enabled": {
        "category": "Storage Providers",
        "description": "Enable the optional secondary S3-compatible destination",
        "type": "boolean",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "s3_secondary_endpoint": {
        "category": "Storage Providers",
        "description": "HTTPS endpoint for the secondary S3-compatible destination",
        "type": "string",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "s3_secondary_access_key": {
        "category": "Storage Providers",
        "description": "Access key for the secondary S3-compatible destination",
        "type": "string",
        "sensitive": True,
        "required": False,
        "restart_required": False,
    },
    "s3_secondary_secret_key": {
        "category": "Storage Providers",
        "description": "Secret key for the secondary S3-compatible destination",
        "type": "string",
        "sensitive": True,
        "required": False,
        "restart_required": False,
    },
    "s3_secondary_region": {
        "category": "Storage Providers",
        "description": "Region for the secondary S3-compatible destination",
        "type": "string",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "s3_secondary_bucket": {
        "category": "Storage Providers",
        "description": "Bucket for the secondary S3-compatible destination",
        "type": "string",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "s3_secondary_prefix": {
        "category": "Storage Providers",
        "description": "Optional key prefix for the secondary S3-compatible destination",
        "type": "string",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "s3_secondary_storage_class": {
        "category": "Storage Providers",
        "description": "Storage class for the secondary S3-compatible destination",
        "type": "string",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "s3_secondary_acl": {
        "category": "Storage Providers",
        "description": "Optional ACL for secondary S3 objects",
        "type": "string",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    # Email Settings
    "email_host": {
        "category": "Email",
        "description": "SMTP server hostname (shared – used for password reset and verification emails)",
        "type": "string",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "email_port": {
        "category": "Email",
        "description": "SMTP server port (default: 587)",
        "type": "integer",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "email_username": {
        "category": "Email",
        "description": "SMTP username for authentication",
        "type": "string",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "email_password": {
        "category": "Email",
        "description": "SMTP password for authentication",
        "type": "string",
        "sensitive": True,
        "required": False,
        "restart_required": False,
    },
    "email_use_tls": {
        "category": "Email",
        "description": "Use TLS encryption for SMTP",
        "type": "boolean",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "email_sender": {
        "category": "Email",
        "description": "From address for outgoing emails (defaults to email_username)",
        "type": "string",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "email_default_recipient": {
        "category": "Email",
        "description": "Default recipient email address (shared – used for system notifications)",
        "type": "string",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    # Email Destination Settings (dedicated SMTP for document delivery)
    "dest_email_enabled": {
        "category": "Email Destination",
        "description": "Enable Email as an upload destination. When disabled, no documents will be delivered via email even if credentials are configured.",
        "type": "boolean",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "dest_email_host": {
        "category": "Email Destination",
        "description": "SMTP server hostname for document delivery (separate from shared email settings)",
        "type": "string",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "dest_email_port": {
        "category": "Email Destination",
        "description": "SMTP port for document delivery (default: 587)",
        "type": "integer",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "dest_email_username": {
        "category": "Email Destination",
        "description": "SMTP username for document delivery",
        "type": "string",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "dest_email_password": {
        "category": "Email Destination",
        "description": "SMTP password for document delivery",
        "type": "string",
        "sensitive": True,
        "required": False,
        "restart_required": False,
    },
    "dest_email_use_tls": {
        "category": "Email Destination",
        "description": "Use TLS encryption for document delivery SMTP",
        "type": "boolean",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "dest_email_sender": {
        "category": "Email Destination",
        "description": "From address for document delivery emails (defaults to dest_email_username)",
        "type": "string",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "dest_email_default_recipient": {
        "category": "Email Destination",
        "description": "Default recipient email for document delivery when none is specified",
        "type": "string",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    # Watch Folder / Ingest Settings
    "watch_folders": {
        "category": "Watch Folders",
        "description": (
            "Comma-separated list of absolute local filesystem paths that DocuElevate will "
            "poll for new files to ingest. Works with any mounted path (SMB/CIFS, NFS, etc.). "
            "Example: /watchfolders/scanner,/mnt/shared/inbox"
        ),
        "type": "string",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "watch_folder_poll_interval": {
        "category": "Watch Folders",
        "description": "Poll interval in minutes for local watch folder scanning (default: 1)",
        "type": "integer",
        "sensitive": False,
        "required": False,
        "restart_required": True,
    },
    "watch_folder_delete_after_process": {
        "category": "Watch Folders",
        "description": (
            "Delete files from local watch folders after they have been enqueued for processing. "
            "When False (default), processed files are tracked via cache to avoid re-ingestion."
        ),
        "type": "boolean",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    # FTP Ingest
    "ftp_ingest_enabled": {
        "category": "Watch Folders",
        "description": "Enable FTP watch folder ingestion (requires FTP_INGEST_FOLDER and FTP connection settings)",
        "type": "boolean",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "ftp_ingest_folder": {
        "category": "Watch Folders",
        "description": (
            "FTP folder path to poll for new documents to ingest. "
            "Uses the existing FTP connection settings (FTP_HOST, FTP_USERNAME, FTP_PASSWORD)."
        ),
        "type": "string",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "ftp_ingest_delete_after_process": {
        "category": "Watch Folders",
        "description": "Delete files from the FTP ingest folder after they have been downloaded and enqueued",
        "type": "boolean",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    # SFTP Ingest
    "sftp_ingest_enabled": {
        "category": "Watch Folders",
        "description": "Enable SFTP watch folder ingestion (requires SFTP_INGEST_FOLDER and SFTP connection settings)",
        "type": "boolean",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "sftp_ingest_folder": {
        "category": "Watch Folders",
        "description": (
            "SFTP folder path to poll for new documents to ingest. "
            "Uses the existing SFTP connection settings (SFTP_HOST, SFTP_USERNAME, SFTP_PASSWORD/SFTP_PRIVATE_KEY)."
        ),
        "type": "string",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "sftp_ingest_delete_after_process": {
        "category": "Watch Folders",
        "description": "Delete files from the SFTP ingest folder after they have been downloaded and enqueued",
        "type": "boolean",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    # Cloud Provider Watch Folders — Dropbox
    "dropbox_ingest_enabled": {
        "category": "Watch Folders",
        "description": "Enable Dropbox watch folder ingestion (requires Dropbox OAuth credentials)",
        "type": "boolean",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "dropbox_ingest_folder": {
        "category": "Watch Folders",
        "description": "Dropbox folder path to poll for new documents (e.g. /Inbox/Scanner). Uses existing Dropbox credentials.",
        "type": "string",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "dropbox_ingest_delete_after_process": {
        "category": "Watch Folders",
        "description": "Delete files from Dropbox ingest folder after download and enqueue",
        "type": "boolean",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    # Cloud Provider Watch Folders — Google Drive
    "google_drive_ingest_enabled": {
        "category": "Watch Folders",
        "description": "Enable Google Drive watch folder ingestion (requires Google Drive credentials)",
        "type": "boolean",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "google_drive_ingest_folder_id": {
        "category": "Watch Folders",
        "description": "Google Drive folder ID to poll for new documents. Uses existing Google Drive credentials.",
        "type": "string",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "google_drive_ingest_delete_after_process": {
        "category": "Watch Folders",
        "description": "Delete files from Google Drive ingest folder after download and enqueue",
        "type": "boolean",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    # Cloud Provider Watch Folders — OneDrive
    "onedrive_ingest_enabled": {
        "category": "Watch Folders",
        "description": "Enable OneDrive watch folder ingestion (requires OneDrive MSAL credentials)",
        "type": "boolean",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "onedrive_ingest_folder_path": {
        "category": "Watch Folders",
        "description": "OneDrive folder path to poll for new documents (e.g. /Inbox/Scanner). Uses existing OneDrive credentials.",
        "type": "string",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "onedrive_ingest_delete_after_process": {
        "category": "Watch Folders",
        "description": "Delete files from OneDrive ingest folder after download and enqueue",
        "type": "boolean",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    # Cloud Provider Watch Folders — Nextcloud
    "nextcloud_ingest_enabled": {
        "category": "Watch Folders",
        "description": "Enable Nextcloud watch folder ingestion (requires Nextcloud WebDAV credentials)",
        "type": "boolean",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "nextcloud_ingest_folder": {
        "category": "Watch Folders",
        "description": "Nextcloud folder path to poll for new documents (e.g. /Scans/Inbox). Uses existing Nextcloud credentials.",
        "type": "string",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "nextcloud_ingest_delete_after_process": {
        "category": "Watch Folders",
        "description": "Delete files from Nextcloud ingest folder after download and enqueue",
        "type": "boolean",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    # Cloud Provider Watch Folders — S3
    "s3_ingest_enabled": {
        "category": "Watch Folders",
        "description": "Enable Amazon S3 prefix (watch folder) ingestion (requires S3/AWS credentials)",
        "type": "boolean",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "s3_ingest_prefix": {
        "category": "Watch Folders",
        "description": "S3 key prefix to poll for new objects to ingest (e.g. inbox/scanner/). Uses existing S3 credentials.",
        "type": "string",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "s3_ingest_delete_after_process": {
        "category": "Watch Folders",
        "description": "Delete objects from S3 ingest prefix after download and enqueue",
        "type": "boolean",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    # Cloud Provider Watch Folders — WebDAV
    "webdav_ingest_enabled": {
        "category": "Watch Folders",
        "description": "Enable WebDAV watch folder ingestion (requires WebDAV URL and credentials)",
        "type": "boolean",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "webdav_ingest_folder": {
        "category": "Watch Folders",
        "description": "WebDAV folder path to poll for new documents. Uses existing WebDAV URL and credentials.",
        "type": "string",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "webdav_ingest_delete_after_process": {
        "category": "Watch Folders",
        "description": "Delete files from WebDAV ingest folder after download and enqueue",
        "type": "boolean",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    # IMAP Settings - Account 1
    "imap1_host": {
        "category": "IMAP",
        "description": "IMAP server hostname for account 1",
        "type": "string",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "imap1_port": {
        "category": "IMAP",
        "description": "IMAP server port for account 1 (default: 993)",
        "type": "integer",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "imap1_username": {
        "category": "IMAP",
        "description": "IMAP username for account 1",
        "type": "string",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "imap1_password": {
        "category": "IMAP",
        "description": "IMAP password for account 1",
        "type": "string",
        "sensitive": True,
        "required": False,
        "restart_required": False,
    },
    "imap1_ssl": {
        "category": "IMAP",
        "description": "Use SSL for IMAP account 1",
        "type": "boolean",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "imap1_poll_interval_minutes": {
        "category": "IMAP",
        "description": "Poll interval in minutes for IMAP account 1 (default: 5)",
        "type": "integer",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "imap1_delete_after_process": {
        "category": "IMAP",
        "description": "Delete emails after processing for IMAP account 1",
        "type": "boolean",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    # IMAP Settings - Account 2
    "imap2_host": {
        "category": "IMAP",
        "description": "IMAP server hostname for account 2",
        "type": "string",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "imap2_port": {
        "category": "IMAP",
        "description": "IMAP server port for account 2 (default: 993)",
        "type": "integer",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "imap2_username": {
        "category": "IMAP",
        "description": "IMAP username for account 2",
        "type": "string",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "imap2_password": {
        "category": "IMAP",
        "description": "IMAP password for account 2",
        "type": "string",
        "sensitive": True,
        "required": False,
        "restart_required": False,
    },
    "imap2_ssl": {
        "category": "IMAP",
        "description": "Use SSL for IMAP account 2",
        "type": "boolean",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "imap2_poll_interval_minutes": {
        "category": "IMAP",
        "description": "Poll interval in minutes for IMAP account 2 (default: 10)",
        "type": "integer",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "imap2_delete_after_process": {
        "category": "IMAP",
        "description": "Delete emails after processing for IMAP account 2",
        "type": "boolean",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "imap_readonly_mode": {
        "category": "IMAP",
        "description": (
            "When enabled, IMAP processing fetches and processes attachments but does NOT modify "
            "the mailbox (no starring, labeling, deleting, or flag changes). "
            "Use for preprod instances sharing a mailbox with production."
        ),
        "type": "boolean",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "imap_attachment_filter": {
        "category": "IMAP",
        "description": (
            "Controls which attachment types are ingested from IMAP emails. "
            "Accepted values: 'documents_only' (PDFs and office files only, default) or 'all' (including images). "
            "Per-user IMAP accounts can override this global default."
        ),
        "type": "string",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "imap_attachment_exclude_patterns": {
        "category": "IMAP",
        "description": (
            "Comma-separated filename patterns (globs, case-insensitive) of IMAP attachments to skip even when "
            "their type is allowed, e.g. u2d-desc-*.txt (Sophos update notes). Empty ingests every allowed attachment."
        ),
        "type": "string",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "imap_pipeline_enabled": {
        "category": "IMAP",
        "description": "Enable the durable lane-separated IMAP scan and download pipeline",
        "type": "boolean",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "imap_pipeline_metadata_batch_size": {
        "category": "IMAP",
        "description": "Maximum number of messages inspected in one metadata scan batch (default: 750)",
        "type": "integer",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "imap_pipeline_download_batch_size": {
        "category": "IMAP",
        "description": "Maximum number of candidate mails claimed by one download task (default: 25)",
        "type": "integer",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "imap_pipeline_download_workers": {
        "category": "IMAP",
        "description": "Total IMAP download worker count; deploy one new-mail and four backlog workers separately (default: 5)",
        "type": "integer",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "imap_pipeline_backlog_active_batches": {
        "category": "IMAP",
        "description": "Maximum concurrent durable backlog download batches (default: 4)",
        "type": "integer",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "imap_pipeline_connection_ttl_seconds": {
        "category": "IMAP",
        "description": "Maximum lifetime of a reusable IMAP worker connection in seconds (default: 900)",
        "type": "integer",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "imap_pipeline_connection_idle_seconds": {
        "category": "IMAP",
        "description": "Close an unused reusable IMAP connection after this many seconds (default: 300)",
        "type": "integer",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "imap_pipeline_lease_seconds": {
        "category": "IMAP",
        "description": "Lease duration for a claimed IMAP download task in seconds (default: 900)",
        "type": "integer",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "imap_pipeline_target_scan_per_hour": {
        "category": "IMAP",
        "description": "Target historical metadata scan throughput per hour (default: 7200)",
        "type": "integer",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    # Monitoring - Uptime Kuma
    "uptime_kuma_url": {
        "category": "Monitoring",
        "description": "Uptime Kuma push monitor URL. Restart beat after setting the first URL.",
        "type": "string",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "uptime_kuma_ping_interval": {
        "category": "Monitoring",
        "description": "Uptime Kuma ping interval in minutes (default: 5)",
        "type": "integer",
        "sensitive": False,
        "required": False,
        "restart_required": True,
    },
    # Processing Settings
    "http_request_timeout": {
        "category": "Processing",
        "description": "Timeout for HTTP requests in seconds (default: 120)",
        "type": "integer",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "processall_throttle_threshold": {
        "category": "Processing",
        "description": "Number of files above which throttling is applied in /processall",
        "type": "integer",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "processall_throttle_delay": {
        "category": "Processing",
        "description": "Delay in seconds between task submissions when throttling in /processall",
        "type": "integer",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "corpus_backfill_batch_size": {
        "category": "Processing",
        "description": "Maximum provider entries requested per corpus backfill page (default: 10)",
        "type": "integer",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "corpus_backfill_download_concurrency": {
        "category": "Processing",
        "description": (
            "Parallel Dropbox downloads for opt-in index-first initial backfills; bounded to 8 (default: 1)"
        ),
        "type": "integer",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "corpus_backfill_deferred_ocr_enabled": {
        "category": "Processing",
        "description": ("Run a bounded OCR-only second pass for index-first corpus documents without embedded text"),
        "type": "boolean",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "corpus_backfill_deferred_conversion_enabled": {
        "category": "Processing",
        "description": (
            "Convert Office, text, HTML and Markdown files of an index-first corpus in a second pass (needs Gotenberg)"
        ),
        "type": "boolean",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "corpus_backfill_ocr_batch_size": {
        "category": "Processing",
        "description": "Maximum deferred corpus OCR tasks, and conversions, queued per coordinator pass (default: 2)",
        "type": "integer",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "corpus_backfill_ocr_recheck_seconds": {
        "category": "Processing",
        "description": "Seconds between deferred corpus OCR backlog capacity checks (default: 30)",
        "type": "integer",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "corpus_backfill_reconcile_batch_size": {
        "category": "Processing",
        "description": "Maximum stale corpus ledger items reconciled per coordinator pass (default: 10)",
        "type": "integer",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "corpus_backfill_stale_queue_seconds": {
        "category": "Processing",
        "description": "Minimum queued age before interrupted corpus work is recovered (default: 900 seconds)",
        "type": "integer",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "corpus_backfill_queue_high_watermark": {
        "category": "Processing",
        "description": "Pause corpus backfills at this queued plus worker-reserved Celery depth (default: 50)",
        "type": "integer",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "corpus_backfill_resume_delay_seconds": {
        "category": "Processing",
        "description": "Seconds before a queue-limited corpus backfill checks capacity again (default: 30)",
        "type": "integer",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "corpus_backfill_task_priority": {
        "category": "Processing",
        "description": "Celery priority for corpus backfill coordinator tasks (default: 9)",
        "type": "integer",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "corpus_backfill_daily_llm_token_budget": {
        "category": "Processing",
        "description": (
            "Conservative database-backed UTC-day LLM token budget for corpus imports only; "
            "0 disables the budget (default: 0)"
        ),
        "type": "integer",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "corpus_backfill_llm_token_reservation_per_document": {
        "category": "Processing",
        "description": (
            "Tokens reserved per queued corpus document, with automatic metadata prompt headroom (default: 10000)"
        ),
        "type": "integer",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "metadata_max_input_tokens": {
        "category": "Processing",
        "description": (
            "Maximum document-text tokens sent to metadata extraction. Longer documents retain the beginning "
            "and a short ending (default: 8000)."
        ),
        "type": "integer",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "upload_concurrency": {
        "category": "Processing",
        "description": (
            "Maximum number of files uploaded simultaneously from the browser. "
            "Limits parallel uploads to prevent API overload when dragging directories. Default: 3."
        ),
        "type": "integer",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "upload_queue_delay_ms": {
        "category": "Processing",
        "description": (
            "Delay in milliseconds between starting each upload slot when queue is active. "
            "Staggers upload starts to smooth out server load. Default: 500 ms."
        ),
        "type": "integer",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "text_repair_enabled": {
        "category": "Processing",
        "description": "Repair unreadable text with rotation and forced OCR before metadata extraction.",
        "description_key": "text_repair.setting_enabled",
        "type": "boolean",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "text_repair_max_pages": {
        "category": "Processing",
        "description": "Maximum pages eligible for automatic text repair (default 60).",
        "description_key": "text_repair.setting_max_pages",
        "type": "integer",
        "sensitive": False,
        "required": False,
        "restart_required": False,
        "min": 1,
    },
    "image_description_enabled": {
        "category": "Processing",
        "description": (
            "Describe picture-only documents (photos, drawings) with the AI vision model when OCR finds no "
            "usable text. Costs one extra AI call per such document (default: off)."
        ),
        "description_key": "image_description.setting_enabled",
        "type": "boolean",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "archive_sort_enabled": {
        "category": "Processing",
        "description": (
            "Allow users to copy an imported Dropbox archive into the recommended folder tree under "
            "/DocuElevate sortiert. Preview and dry run work without it; originals are never moved (default: off)."
        ),
        "description_key": "archive_sort.setting_enabled",
        "type": "boolean",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "image_description_max_pages": {
        "category": "Processing",
        "description": "Maximum pages sent as images for one picture description (default 4).",
        "description_key": "image_description.setting_max_pages",
        "type": "integer",
        "sensitive": False,
        "required": False,
        "restart_required": False,
        "min": 1,
        "max": 10,
    },
    "image_description_model": {
        "category": "Processing",
        "description": (
            "Vision model for picture descriptions. Empty uses the model of the document's AI quality level."
        ),
        "description_key": "image_description.setting_model",
        "type": "string",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "enable_text_quality_check": {
        "category": "Processing",
        "description": (
            "Enable AI-based quality check for embedded PDF text. "
            "When enabled, text extracted from non-digital PDFs is evaluated by the AI model. "
            "Poor-quality text (OCR artefacts, typos, incoherence) triggers automatic re-OCR. "
            "Digitally-created PDFs (Word, LibreOffice, LaTeX, etc.) are always trusted and skip the check."
        ),
        "type": "boolean",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "text_quality_threshold": {
        "category": "Processing",
        "description": (
            "Minimum quality score (0–100) required to accept embedded PDF text without re-OCR. "
            "Text scoring below this threshold triggers a fresh OCR pass. "
            "Default: 85. Lower values are more permissive; higher values enforce stricter quality."
        ),
        "type": "slider",
        "sensitive": False,
        "required": False,
        "restart_required": False,
        "min": 0,
        "max": 100,
        "step": 1,
    },
    "text_quality_significant_issues": {
        "category": "Processing",
        "description": (
            "Comma-separated list of quality issue labels that force OCR re-run even when the quality "
            "score meets TEXT_QUALITY_THRESHOLD. Any matching issue in the AI assessment will trigger "
            "re-OCR regardless of the numeric score. "
            "Default: excessive_typos,garbage_characters,incoherent_text,fragmented_sentences"
        ),
        "type": "list",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "telegram_enabled": {
        "category": "Notifications",
        "description": "Enable Telegram bot notifications.",
        "type": "boolean",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "telegram_bot_token": {
        "category": "Notifications",
        "description": "Telegram Bot API token from @BotFather.",
        "type": "string",
        "sensitive": True,
        "required": False,
        "restart_required": False,
    },
    "telegram_chat_id": {
        "category": "Notifications",
        "description": "Telegram chat ID to send notifications to.",
        "type": "string",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    # Notifications Settings
    "notification_urls": {
        "category": "Notifications",
        "description": "Comma-separated list of Apprise notification URLs (e.g., discord://, telegram://)",
        "type": "list",
        "sensitive": True,
        "required": False,
        "restart_required": False,
    },
    "notify_on_task_failure": {
        "category": "Notifications",
        "description": "Send notifications when Celery tasks fail",
        "type": "boolean",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "notify_on_credential_failure": {
        "category": "Notifications",
        "description": "Send notifications when credential checks fail",
        "type": "boolean",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "notify_on_startup": {
        "category": "Notifications",
        "description": "Send notifications when application starts",
        "type": "boolean",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "notify_on_shutdown": {
        "category": "Notifications",
        "description": "Send notifications when application shuts down",
        "type": "boolean",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "notify_on_file_processed": {
        "category": "Notifications",
        "description": "Send notifications when files are successfully processed",
        "type": "boolean",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "security_alerts_enabled": {
        "category": "Notifications",
        "description_key": "security_alert.setting",
        "description": "Warn at once about unusual sign-ins, new administrators and changed security settings",
        "type": "boolean",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "security_alert_failed_logins": {
        "category": "Notifications",
        "description_key": "security_alert.setting_failed",
        "description": "Warn from this number of failed sign-ins to one account within 15 minutes on (3 to 100)",
        "type": "integer",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "notify_on_user_signup": {
        "category": "Notifications",
        "description": "Send admin notifications when a new user signs up",
        "type": "boolean",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "notify_on_plan_change": {
        "category": "Notifications",
        "description": "Send admin notifications when a user changes their subscription plan",
        "type": "boolean",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "notify_on_payment_issue": {
        "category": "Notifications",
        "description": "Send admin notifications when a payment issue is reported for a user",
        "type": "boolean",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    # Feature Flags
    "allow_file_delete": {
        "category": "Feature Flags",
        "description": "Allow deleting files from the database",
        "type": "boolean",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "metadata_learn_from_corrections": {
        "category": "AI Services",
        "description": "Use each user's own metadata corrections for the same sender as examples for the AI",
        "type": "boolean",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "project_suggestions_enabled": {
        "category": "Processing",
        "description_key": "projects.setting_suggestions",
        "description": "Suggest projects from addresses in each person's documents once a week",
        "type": "boolean",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "matters_backfill_enabled": {
        "category": "Processing",
        "description_key": "matters.setting_backfill",
        "description": "Allow linking older letters that share a number into matters from the command line",
        "type": "boolean",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "paid_invoices_backfill_enabled": {
        "category": "Processing",
        "description_key": "payments.setting_backfill",
        "description": "Allow closing the reminders of invoices whose payment was linked earlier from the command line",
        "type": "boolean",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "matters_ai_enabled": {
        "category": "Processing",
        "description_key": "matters.setting_ai",
        "description": "Let the AI say whether two letters belong together when DocuElevate asks, with its reason",
        "type": "boolean",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "duplicate_check_enabled": {
        "category": "Processing",
        "description_key": "duplicate_check.setting",
        "description": "Ask before a document is filed whose content is in the archive already",
        "type": "boolean",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "duplicate_check_percent": {
        "category": "Processing",
        "description_key": "duplicate_check.setting_percent",
        "description": "Ask from this certainty on that a document is in the archive already, in percent (50 to 99)",
        "type": "integer",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "paper_keep_hint_enabled": {
        "category": "Processing",
        "description_key": "paper.setting_hint",
        "description": "Say at a letter whether its paper has to be kept, until when, or whether the file is enough",
        "type": "boolean",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "contract_review_ai_enabled": {
        "category": "Processing",
        "description_key": "contracts.setting_review_ai",
        "description": "Let the AI find the running contracts in a person's letters",
        "type": "boolean",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "tax_review_ai_enabled": {
        "category": "Processing",
        "description_key": "tax.setting_review_ai",
        "description": "Let the AI look at the open tax suggestions again after every ten answers",
        "type": "boolean",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "assignment_rules_ai_enabled": {
        "category": "Processing",
        "description_key": "rules.setting_ai",
        "description": "Let the AI turn a sentence about whom letters concern into a rule, after a click",
        "type": "boolean",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "deadline_rules_enabled": {
        "category": "Processing",
        "description_key": "deadline_rule.setting",
        "description": "Count the deadline to object to a German tax assessment by rules and show the steps",
        "type": "boolean",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "reply_ai_enabled": {
        "category": "Processing",
        "description_key": "reply.setting_ai",
        "description": "Let the AI write the text of a free reply or letter from a few notes, after a click",
        "type": "boolean",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "letter_details_ai_enabled": {
        "category": "Processing",
        "description_key": "letter_details.setting_ai",
        "description": "Let the AI read contract terms and the items of a utility statement out of a letter, after a click",
        "type": "boolean",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "project_ai_enabled": {
        "category": "Processing",
        "description_key": "projects.setting_ai",
        "description": "Let the AI suggest a project for new documents when similar documents give no clear answer",
        "type": "boolean",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "metadata_prefer_existing_names": {
        "category": "AI Services",
        "description_key": "known_names.setting_enabled",
        "description": "Prefer existing correspondents, document types and tags during AI metadata extraction",
        "type": "boolean",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "mcp_remote_enabled": {
        "category": "Feature Flags",
        "description": "Let users connect assistants (Claude, ChatGPT) to their documents: read-only MCP endpoint /mcp with OAuth",
        "type": "boolean",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "google_address_validation_api_key": {
        "category": "Feature Flags",
        "description": (
            "API key for the Google Address Validation API. Checks the address of a letter before it is paid for; "
            "empty means off."
        ),
        "type": "string",
        "sensitive": True,
        "required": False,
        "restart_required": False,
    },
    "address_check_monthly_limit": {
        "category": "Feature Flags",
        "description": "At most this many address checks a month (Google: 5,000 are free). 0 means off.",
        "type": "integer",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "fints_product_id": {
        "category": "Feature Flags",
        "description": (
            "FinTS product registration number (Deutsche Kreditwirtschaft). Switches on reading bank accounts; "
            "empty means off. Never publish it."
        ),
        "description_key": "bank.setting_product_id",
        "type": "string",
        "sensitive": True,
        "required": False,
        "restart_required": False,
    },
    "fints_bank_list_path": {
        "category": "Feature Flags",
        "description": "Path to the FinTS bank list (CSV) that registered manufacturers get by mail",
        "description_key": "bank.setting_bank_list",
        "type": "string",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "bank_pin_storage_allowed": {
        "category": "Feature Flags",
        "description": "Let users choose that their online banking PIN is kept encrypted (off: kept PINs are deleted)",
        "description_key": "bank.setting_pin_storage",
        "type": "boolean",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "enable_banking_enabled": {
        "category": "Feature Flags",
        "description": "Let users read bank accounts through the account data service Enable Banking",
        "description_key": "bank.setting_eb_enabled",
        "type": "boolean",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "enable_banking_application_id": {
        "category": "Feature Flags",
        "description": "Application id of the operator's Enable Banking access; empty: every user brings their own",
        "description_key": "bank.setting_eb_application",
        "type": "string",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "enable_banking_private_key": {
        "category": "Feature Flags",
        "description": "Private key (PEM) of the operator's Enable Banking access",
        "description_key": "bank.setting_eb_key",
        "type": "string",
        "sensitive": True,
        "required": False,
        "restart_required": False,
    },
    "scan_app_intake_enabled": {
        "category": "Feature Flags",
        "description": (
            "Take in documents from scan apps and scanners over WebDAV (/dav) and from apps for Paperless-ngx "
            "(/paperless); upload-only passwords under /account/scan-apps"
        ),
        "type": "boolean",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "sftp_intake_enabled": {
        "category": "Feature Flags",
        "description": "Offer the built-in SFTP intake service (upload-only logins under /account/sftp)",
        "type": "boolean",
        "sensitive": False,
        "required": False,
        "restart_required": True,
    },
    "sftp_intake_port": {
        "category": "Feature Flags",
        "description": "Port the SFTP intake service listens on",
        "type": "integer",
        "sensitive": False,
        "required": False,
        "restart_required": True,
    },
    "sftp_intake_bind": {
        "category": "Feature Flags",
        "description": "Address the SFTP intake service binds to",
        "type": "string",
        "sensitive": False,
        "required": False,
        "restart_required": True,
    },
    "sftp_intake_public_host": {
        "category": "Feature Flags",
        "description": "Host name shown to users for SFTP intake (default: host of PUBLIC_BASE_URL)",
        "type": "string",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "sftp_intake_public_port": {
        "category": "Feature Flags",
        "description": "Port shown to users for SFTP intake when it differs from the listening port",
        "type": "integer",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "sftp_intake_spool_dir": {
        "category": "Feature Flags",
        "description": "Folder shared by the SFTP service and workers for finished uploads",
        "type": "string",
        "sensitive": False,
        "required": False,
        "restart_required": True,
    },
    "sftp_intake_host_key_path": {
        "category": "Feature Flags",
        "description": "Private host key file of the SFTP intake service (created on first start)",
        "type": "string",
        "sensitive": False,
        "required": False,
        "restart_required": True,
    },
    "sftp_intake_max_file_mb": {
        "category": "Feature Flags",
        "description": "Largest file one SFTP upload may write, in MB",
        "type": "integer",
        "sensitive": False,
        "required": False,
        "restart_required": True,
    },
    "inbound_mail_address_pattern": {
        "category": "Feature Flags",
        "description": "Form of the users' own mail addresses, with {name}, e.g. {name}@inbox.example.com",
        "type": "string",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "inbound_mail_secret": {
        "category": "Feature Flags",
        "description": "Shared secret the mail provider sends with every incoming mail (at least 16 characters)",
        "type": "string",
        "sensitive": True,
        "required": False,
        "restart_required": False,
    },
    "inbound_mail_max_mb": {
        "category": "Feature Flags",
        "description": "Largest request a mail provider may send to /api/inbound/mail, in MB",
        "type": "integer",
        "sensitive": False,
        "required": False,
        "restart_required": True,
    },
    "inbound_mail_ses_topic_arn": {
        "category": "Feature Flags",
        "description": "ARN of the SNS topic that Amazon SES notifies about incoming mail",
        "type": "string",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "inbound_mail_ses_bucket": {
        "category": "Feature Flags",
        "description": "S3 bucket in which Amazon SES stores incoming mail",
        "type": "string",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "inbound_mail_sendgrid_public_key": {
        "category": "Feature Flags",
        "description": "Public key SendGrid signs incoming mail with (without it, the shared secret is checked)",
        "type": "string",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "inbound_mail_mailgun_signing_key": {
        "category": "Feature Flags",
        "description": "Webhook signing key of the Mailgun account",
        "type": "string",
        "sensitive": True,
        "required": False,
        "restart_required": False,
    },
    "mail_copy_cloudflare_account_id": {
        "category": "Feature Flags",
        "description": "Cloudflare account id for copies of incoming mail to users' own mailboxes",
        "type": "string",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "mail_copy_cloudflare_namespace_id": {
        "category": "Feature Flags",
        "description": "Workers KV namespace id the Cloudflare Email Worker reads",
        "type": "string",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "mail_copy_cloudflare_api_token": {
        "category": "Feature Flags",
        "description": "Cloudflare API token (Email Routing Addresses: Edit, Workers KV Storage: Edit)",
        "type": "string",
        "sensitive": True,
        "required": False,
        "restart_required": False,
    },
    "trash_retention_days": {
        "category": "Feature Flags",
        "description": "Days a deleted document stays in the trash and can be restored before it is removed for good",
        "type": "integer",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "enable_search": {
        "category": "Feature Flags",
        "description": "Enable Meilisearch full-text search integration. Default: True.",
        "type": "boolean",
        "sensitive": False,
        "required": False,
        "restart_required": True,
    },
    "demo_mode": {
        "category": "Feature Flags",
        "description": (
            "Run this instance as a public demo (#1534). Visitors get a throwaway account for 60 minutes and can "
            "replay prepared sample stacks; uploads, destinations, sources, AI keys and API tokens are refused. "
            "Only for a separate demo instance. Default: False."
        ),
        "type": "boolean",
        "sensitive": False,
        "required": False,
        "restart_required": True,
    },
    "webhook_enabled": {
        "category": "Feature Flags",
        "description": "Enable webhook delivery for document events. Default: False.",
        "type": "boolean",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "automation_hooks_enabled": {
        "category": "Feature Flags",
        "description": (
            "Enable Zapier / Make.com automation hook subscriptions and delivery. "
            "When enabled, external automation platforms can subscribe to DocuElevate events "
            "via the REST hooks protocol. Default: False."
        ),
        "type": "boolean",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "feature_document_chat": {
        "category": "Feature Flags",
        "description": (
            "Show the page /ask, where people ask questions about their whole archive. Each question costs AI "
            "calls. Search and the knowledge search API are not affected. Default: False."
        ),
        "type": "boolean",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "feature_comments_annotations": {
        "category": "Feature Flags",
        "description": ("Enable comments and annotations on documents. Default: False."),
        "type": "boolean",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "home_mode": {
        "category": "Feature Flags",
        "description": (
            "For an installation at home: no advertising start page, no prices and no legal pages of the hosted "
            "service. Visitors go straight to the sign-in page. Default: False (the lite image sets it to True)."
        ),
        "type": "boolean",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "feature_sharing": {
        "category": "Feature Flags",
        "description": (
            "Enable sharing documents with named users and public shared links. Handing documents to a Tribe "
            "member is not affected. Default: False."
        ),
        "type": "boolean",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "feature_document_mail": {
        "category": "Feature Flags",
        "description": (
            "Let people send a document of theirs by e-mail from its page, through their own mail account or through "
            "the mail server of this installation (EMAIL_HOST). Default: False."
        ),
        "type": "boolean",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "feature_emergency_folder": {
        "category": "Feature Flags",
        "description": (
            "Let people name trusted persons who may open chosen documents after a waiting period "
            "(/account/emergency-folder). Does not depend on sharing. While it is off, no folder opens. Default: True."
        ),
        "type": "boolean",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "feature_saved_searches": {
        "category": "Feature Flags",
        "description": ("Enable saved searches on the search page. Default: False."),
        "type": "boolean",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "feature_notification_channels": {
        "category": "Feature Flags",
        "description": (
            "Let people add their own mail servers and webhooks for notifications. While it is off, stored ones are "
            "kept but not used; single mails about deadlines and receipts need them. Inbox, push and the daily mail "
            "are not affected. Default: False."
        ),
        "type": "boolean",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "feature_graphql": {
        "category": "Feature Flags",
        "description": (
            "Serve the GraphQL API at /graphql. The REST API and the MCP server are not affected. Default: False."
        ),
        "type": "boolean",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "feature_user_pipelines": {
        "category": "Feature Flags",
        "description": (
            "Let every user edit pipelines, classification and routing rules and start Dropbox bulk imports. "
            "When off, only administrators can. Default: False."
        ),
        "type": "boolean",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "feature_tax_and_deadlines": {
        "category": "Feature Flags",
        "description": (
            "Show the tax folder, upcoming deadlines and calendar feed pages. Their API routes and data are "
            "not affected. Default: False."
        ),
        "type": "boolean",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "notify_on_document_processed": {
        "category": "Feature Flags",
        "description": (
            "Send in-app and push notifications for each processed document. Failure notifications stay enabled. "
            "Default: False."
        ),
        "type": "boolean",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "factory_reset_on_startup": {
        "category": "Feature Flags",
        "description": (
            "Wipe all user data on every startup so the instance always starts fresh. "
            "Useful for demo/testing environments. Default: False."
        ),
        "type": "boolean",
        "sensitive": False,
        "required": False,
        "restart_required": True,
    },
    "enable_factory_reset": {
        "category": "Feature Flags",
        "description": (
            "Show the System Reset page in the admin UI.  Allows administrators to "
            "trigger a full data wipe or a wipe-and-reimport from the web interface. Default: False."
        ),
        "type": "boolean",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    # Backup / Restore
    "backup_enabled": {
        "category": "Backup",
        "description": ("Enable automatic scheduled database backups (hourly, daily, weekly). Default: True."),
        "type": "boolean",
        "sensitive": False,
        "required": False,
        "restart_required": True,
    },
    "backup_restore_verification_enabled": {
        "category": "Backup",
        "description": (
            "Verify backups by restoring them into an isolated temporary database: SQLite right after each "
            "backup, PostgreSQL weekly on the verification server below. MySQL is not supported. "
            "Disabled by default."
        ),
        "type": "boolean",
        "sensitive": False,
        "required": False,
        "restart_required": True,
    },
    "backup_restore_verification_postgres_url": {
        "category": "Backup",
        "description": (
            "Separate PostgreSQL server for restore verification (user needs CREATEDB). Each run creates and "
            "drops a temporary database there. Must not be the live database server."
        ),
        "type": "string",
        "sensitive": True,
        "required": False,
        "restart_required": True,
    },
    "backup_restore_verification_timeout_seconds": {
        "category": "Backup",
        "description": "Maximum duration of one PostgreSQL restore verification in seconds. Default: 7200.",
        "type": "integer",
        "sensitive": False,
        "required": False,
        "restart_required": True,
    },
    "backup_dir": {
        "category": "Backup",
        "description": (
            "Directory where local backup archives are stored. Defaults to <workdir>/backups when not set."
        ),
        "type": "string",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "backup_remote_destination": {
        "category": "Backup",
        "description": (
            "Storage provider for remote backup copies. "
            "Accepted values: s3, dropbox, google_drive, onedrive, sharepoint, nextcloud, webdav, ftp, sftp, email. "
            "Leave empty to keep backups local only."
        ),
        "type": "string",
        "sensitive": False,
        "required": False,
        "restart_required": False,
        "options": [
            "",
            "s3",
            "dropbox",
            "google_drive",
            "onedrive",
            "sharepoint",
            "nextcloud",
            "webdav",
            "ftp",
            "sftp",
            "email",
        ],
    },
    "backup_remote_folder": {
        "category": "Backup",
        "description": (
            "Sub-folder / key prefix used when uploading backup archives to the remote destination. Default: 'backups'."
        ),
        "type": "string",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "backup_remote_tiers": {
        "category": "Backup",
        "description": "Comma-separated tiers (hourly, daily, weekly) uploaded to the remote destination. Tiers left out stay local only and their remote copies are pruned.",
        "type": "string",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "backup_remote_retain_hourly": {
        "category": "Backup",
        "description": "Remote hourly backups to keep. 0 uses the local retention for this tier.",
        "type": "integer",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "backup_remote_retain_daily": {
        "category": "Backup",
        "description": "Remote daily backups to keep. 0 uses the local retention for this tier.",
        "type": "integer",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "backup_remote_retain_weekly": {
        "category": "Backup",
        "description": "Remote weekly backups to keep. 0 uses the local retention for this tier.",
        "type": "integer",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "original_copy_destination": {
        "category": "Backup",
        "description": (
            "Copy each new original document to external storage within about a minute. s3 uses the AWS settings, "
            "s3_secondary the secondary S3 settings. Empty: off. Copies cost storage at that provider."
        ),
        "type": "string",
        "sensitive": False,
        "required": False,
        "restart_required": False,
        "options": ["", "s3", "s3_secondary"],
    },
    "original_copy_folder": {
        "category": "Backup",
        "description": "Folder in the bucket for the external copies of new originals.",
        "type": "string",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "backup_retain_hourly": {
        "category": "Backup",
        "description": "Number of hourly backups to retain (default 96 = 4 days × 24 h).",
        "type": "integer",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "backup_retain_daily": {
        "category": "Backup",
        "description": "Number of daily backups to retain (default 21 = 3 weeks).",
        "type": "integer",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "backup_retain_weekly": {
        "category": "Backup",
        "description": "Number of weekly backups to retain (default 13 ≈ 3 months / 91 days).",
        "type": "integer",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "backup_adaptive_cleanup_enabled": {
        "category": "Backup",
        "description": (
            "Remove the oldest redundant local snapshots before a dump when storage is low. "
            "The newest local snapshot in every tier is always preserved."
        ),
        "type": "boolean",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "backup_min_free_bytes": {
        "category": "Backup",
        "description": (
            "Free bytes to preserve on the backup filesystem. Zero automatically reserves 10%, capped at 1 GiB."
        ),
        "type": "integer",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "backup_max_local_bytes": {
        "category": "Backup",
        "description": (
            "Maximum bytes for local backup archives. Zero automatically uses 25% of the backup filesystem."
        ),
        "type": "integer",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    # UI / Appearance
    "ui_default_color_scheme": {
        "category": "UI",
        "description": (
            "Default color scheme for the web interface. "
            "Options: 'system' (follow OS preference), 'light', 'dark'. "
            "Individual users can override this with the in-app toggle; their choice is persisted in localStorage."
        ),
        "type": "string",
        "sensitive": False,
        "required": False,
        "restart_required": False,
        "options": ["system", "light", "dark"],
    },
    "ui_theme": {
        "category": "UI",
        "description": (
            "Default look of the web interface. "
            "Options: 'docuelevate' (brand blue, default), 'calm' (petrol, quiet), 'paper' (warm, serif headings), "
            "'precision' (cool, compact), 'classic' (the look before themes). "
            "Individual users can pick another theme under Account > Profile; their choice is saved to their account."
        ),
        "type": "string",
        "sensitive": False,
        "required": False,
        "restart_required": False,
        "options": ["docuelevate", "calm", "paper", "precision", "classic"],
    },
    "ui_interface_mode": {
        "category": "UI",
        "description": (
            "Which web interface accounts get. "
            "Options: 'off' (classic interface only), 'optional' (classic by default, accounts may switch to the new "
            "one), 'default_new' (new by default, accounts may switch back). "
            "UI_INTERFACE_MODE=off in the environment always wins over the value saved here."
        ),
        "type": "string",
        "sensitive": False,
        "required": False,
        "restart_required": False,
        "options": ["off", "optional", "default_new"],
    },
    # Authentication – additional
    "admin_group_name": {
        "category": "Authentication",
        "description": "Name of the admin group in the OAuth provider (e.g. Authentik). Default: admin.",
        "type": "string",
        "sensitive": False,
        "required": False,
        "restart_required": True,
    },
    "admin_requires_sso": {
        "category": "Authentication",
        "description": (
            "Give admin rights only to people who signed in through the OpenID Connect provider (e.g. Authentik). "
            "Other ways to sign in still work for normal use. First sign in through the provider and check that you "
            "are an admin there. While the provider is down, `docuelevate emergency-login` in a shell lets you in."
        ),
        "type": "boolean",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    # Storage Providers – S3 (additional)
    # (s3_bucket_name, s3_folder_prefix, s3_storage_class, s3_acl already in Storage Providers above)
    # Paperless – additional
    "paperless_custom_field_absender": {
        "category": "Storage Providers",
        "description": "Name of the 'absender' (sender) custom field in Paperless-ngx.",
        "type": "string",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "paperless_custom_fields_mapping": {
        "category": "Storage Providers",
        "description": (
            "JSON mapping of metadata field names to Paperless custom field names. "
            'Example: {"absender": "Sender", "empfaenger": "Recipient", "language": "Language"}.'
        ),
        "type": "string",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "paperless_poll_timeout": {
        "category": "Storage Providers",
        "description": (
            "Seconds to wait for Paperless-ngx to finish consuming an uploaded document before the upload "
            "counts as failed (30-800). Default: 300."
        ),
        "type": "integer",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "paperless_upload_timeout_max": {
        "category": "Storage Providers",
        "description": (
            "Upper limit in seconds for sending one document to Paperless-ngx (60-3600). The read timeout "
            "is 60 s plus 2 s per MB, at least HTTP_REQUEST_TIMEOUT. Default: 900."
        ),
        "type": "integer",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    # Meilisearch / Search
    "meilisearch_url": {
        "category": "Core",
        "description": "URL of the Meilisearch search engine instance. Default: http://meilisearch:7700.",
        "type": "string",
        "sensitive": False,
        "required": False,
        "restart_required": True,
    },
    "meilisearch_api_key": {
        "category": "Core",
        "description": "Meilisearch API key (master key or search-only key). Optional for local development.",
        "type": "string",
        "sensitive": True,
        "required": False,
        "restart_required": True,
    },
    "hybrid_search_mode": {
        "category": "Core",
        "description": (
            "Combine keyword search with search by meaning: off, on_request (only for requests with mode=hybrid or "
            "mode=semantic) or always. Every combined search computes one embedding of the query. Default: on_request."
        ),
        "type": "string",
        "options": ["off", "on_request", "always"],
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "hybrid_search_semantic_weight": {
        "category": "Core",
        "description": "Share of the meaning in the combined ranking, from 0 to 1. The rest is for the keywords.",
        "type": "float",
        "min": 0,
        "max": 1,
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "hybrid_search_recency_weight": {
        "category": "Core",
        "description": "Bonus for recently added documents in the combined ranking, from 0 (off) to 1.",
        "type": "float",
        "min": 0,
        "max": 1,
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "meilisearch_index_name": {
        "category": "Core",
        "description": "Name of the Meilisearch index for documents. Default: documents.",
        "type": "string",
        "sensitive": False,
        "required": False,
        "restart_required": True,
    },
    "meilisearch_deletion_mode": {
        "category": "Core",
        "description": "Operator-only account-deletion contract: managed always removes historical documents; never_used is allowed only after attesting that no application data was ever indexed.",
        "type": "string",
        "sensitive": False,
        "required": False,
        "restart_required": True,
    },
    # PDF/A Archival Conversion
    "scan_archive_enabled": {
        "category": "PDF/A Archival",
        "description": "Create separate PDF/A-2u scan copies after local text and veraPDF checks.",
        "description_key": "scan_archive.setting",
        "type": "boolean",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "scan_archive_ai_correction_enabled": {
        "category": "PDF/A Archival",
        "description": "Allow one AI request to correct the text layer of a permitted Tesseract scan archive.",
        "description_key": "scan_archive.correction_setting",
        "type": "boolean",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "enable_pdfa_conversion": {
        "category": "PDF/A Archival",
        "description": (
            "Master switch: enable PDF/A archival variant generation. "
            "When enabled, PDF/A copies of both the original and processed files are created. "
            "Uses ocrmypdf with Ghostscript for the conversion. Default: False."
        ),
        "type": "boolean",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "pdfa_format": {
        "category": "PDF/A Archival",
        "description": "PDF/A format variant to produce: 1 = PDF/A-1b, 2 = PDF/A-2b, 3 = PDF/A-3b. Default: 2.",
        "type": "string",
        "sensitive": False,
        "required": False,
        "restart_required": False,
        "options": ["1", "2", "3"],
    },
    "pdfa_upload_original": {
        "category": "PDF/A Archival",
        "description": (
            "Upload the original-file PDF/A variant to all configured storage providers. "
            "Files are placed in the provider's folder + PDFA_UPLOAD_FOLDER subfolder. Default: False."
        ),
        "type": "boolean",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "pdfa_upload_processed": {
        "category": "PDF/A Archival",
        "description": (
            "Upload the processed-file PDF/A variant to all configured storage providers. "
            "Files are placed in the provider's folder + PDFA_UPLOAD_FOLDER subfolder. Default: False."
        ),
        "type": "boolean",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "pdfa_upload_folder": {
        "category": "PDF/A Archival",
        "description": (
            "Subfolder name appended to each storage provider's configured folder for PDF/A uploads. "
            "For example if Dropbox folder is '/Documents' and this is 'pdfa', files go to '/Documents/pdfa'. "
            "Set to empty string to upload into the same folder. Default: pdfa."
        ),
        "type": "string",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "google_drive_pdfa_folder_id": {
        "category": "PDF/A Archival",
        "description": (
            "Google Drive folder ID for PDF/A uploads (Drive uses IDs not paths). "
            "If empty, uses the standard google_drive_folder_id."
        ),
        "type": "string",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "arrival_stamp_enabled": {
        "category": "PDF/A Archival",
        "description": (
            "Give the unchanged original of each new document a time stamp soon after it arrived. Only a checksum is "
            "sent to the service, never the document."
        ),
        "type": "boolean",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "arrival_stamp_archive_enabled": {
        "category": "PDF/A Archival",
        "description": (
            "Also stamp the originals from before the switch, whenever no new, processed or changed file waits for its "
            "stamp. With the default service about 4,000 documents a day."
        ),
        "type": "boolean",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "arrival_stamp_url": {
        "category": "PDF/A Archival",
        "description": "Address of the time stamping service (RFC 3161). The default service is on the EU trusted lists.",
        "type": "string",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "arrival_stamp_per_run": {
        "category": "PDF/A Archival",
        "description": (
            "Time stamps per run, every 5 seconds. Raise it only for a service that allows more; the default service "
            "asks for 15 seconds between two requests."
        ),
        "type": "integer",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "arrival_stamp_renewal_enabled": {
        "category": "PDF/A Archival",
        "description": (
            "Renew time stamps one year before their certificates run out. One new stamp covers thousands of old ones. "
            "The backup page shows when the first ones run out."
        ),
        "type": "boolean",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "archive_pdf_enabled": {
        "category": "PDF/A Archival",
        "description": (
            "File documents as PDF/A-2b. A document whose look or text would change stays an ordinary PDF. With time "
            "stamps for new originals switched on, the filed copy also gets a time stamp inside."
        ),
        "type": "boolean",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "pdfa_timestamp_enabled": {
        "category": "PDF/A Archival",
        "description": (
            "Enable RFC 3161 timestamping of PDF/A files via a Timestamp Authority (TSA). "
            "Creates a .tsr file alongside each PDF/A file for legal proof of existence. "
            "Requires openssl binary on PATH. Default: False."
        ),
        "type": "boolean",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "pdfa_timestamp_url": {
        "category": "PDF/A Archival",
        "description": (
            "URL of the RFC 3161 Timestamp Authority (TSA). "
            "Default: FreeTSA (https://freetsa.org/tsr). Other options: GlobalSign, DigiStamp, "
            "or any RFC 3161-compliant TSA."
        ),
        "type": "string",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    # Unreadable PDF repair
    "pdf_repair_enabled": {
        "category": "Processing",
        "description": (
            "Give a PDF that cannot be parsed one local repair attempt (qpdf, Ghostscript, then saving the surviving pages) "
            "before it is marked as invalid. Default: True."
        ),
        "type": "boolean",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "pdf_rasterize_fallback_enabled": {
        "category": "Processing",
        "description": (
            "If the repair fails, render the still readable pages to images and continue with OCR. "
            "Rescues badly damaged scans but costs an OCR run per page. Default: False."
        ),
        "type": "boolean",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    # Splitting multi-document scans
    "split_page_ocr_enabled": {
        "category": "Processing",
        "description": (
            "When a PDF has no text layer, read each page locally with Tesseract before looking for "
            "document boundaries. Costs CPU only. Default: True."
        ),
        "type": "boolean",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "split_separator_codes_enabled": {
        "category": "Processing",
        "description": (
            "Look for DocuElevate separator sheets (QR code) on every page of a scan and split the scan "
            "exactly at them. Runs locally, no AI. Default: True."
        ),
        "type": "boolean",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "split_separator_code_timeout_seconds": {
        "category": "Processing",
        "description": (
            "Time budget for finding separator sheet QR codes in one scan. When it runs out, the check "
            "falls back to the printed TRENNBLATT text. Default: 60."
        ),
        "type": "integer",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "data_processors_extra": {
        "category": "Processing",
        "description": (
            "JSON list of external services the instance uses that cannot be detected from the configuration (hosting, inbo"
            "und mail, model vendors behind an AI gateway). Each item: name, purpose, data, location, url (https), note, ai (true when it only applies while AI processing is on). Shown on /data-processors."
        ),
        "type": "string",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "ai_byok_enabled": {
        "category": "Processing",
        "description": (
            "Let accounts use their own AI provider key (OpenAI or Anthropic) and pick a model from "
            "AI_BYOK_MODEL_CHOICES. Their AI calls then go to that provider instead of the instance provider. "
            "Default: True."
        ),
        "type": "boolean",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "ai_byok_model_choices": {
        "category": "Processing",
        "description": (
            "JSON object of the models accounts may pick for their own key, per provider, e.g. "
            '{"openai": ["gpt-6-luna"], "anthropic": ["claude-haiku-5-5"]}. Empty uses the built-in list.'
        ),
        "type": "string",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "ai_processing_default_enabled": {
        "category": "Processing",
        "description": (
            "AI processing for accounts that have not chosen themselves. When an account turns AI off, "
            "no text or page image of its documents goes to an AI or cloud OCR provider. Default: True."
        ),
        "type": "boolean",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "split_ai_review_enabled": {
        "category": "Processing",
        "description": (
            "Let the AI model decide the document boundaries when the rule-based check finds more than "
            "one document or is unsure about a page. Default: False."
        ),
        "type": "boolean",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "paperless_create_correspondents": {
        "category": "Storage Providers",
        "description": (
            "Create a correspondent in Paperless-ngx when the extracted one does not exist yet. Existing ones are matched by name, ignoring case. Default: True."
        ),
        "type": "boolean",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "paperless_create_document_types": {
        "category": "Storage Providers",
        "description": (
            "Create a document type in Paperless-ngx when the extracted one does not exist yet. When off, the document arrives without a type and the delivery step says so. Default: False."
        ),
        "type": "boolean",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "paperless_create_tags": {
        "category": "Storage Providers",
        "description": (
            "Create tags in Paperless-ngx when an extracted tag does not exist yet. When off, unknown tags are left out and listed in the delivery step. Default: False."
        ),
        "type": "boolean",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "daily_mail_before_invitation": {
        "category": "Notifications",
        "description": (
            "Send the daily mail with open questions also to people who have a profile but never accepted an "
            "invitation, signed in or connected the app. Otherwise their first mail comes after that. Default: False."
        ),
        "type": "boolean",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "reminder_time_zone": {
        "category": "Notifications",
        "description": (
            "IANA time zone of this instance (for example 'Europe/Berlin'). The daily reminders for dates "
            "and payments (fact.due) go out from 07:00 in this time zone. Default: Europe/Berlin."
        ),
        "type": "string",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "split_on_ingest_enabled": {
        "category": "Processing",
        "description": (
            "Split a new PDF that holds several documents into one file per document before metadata "
            "extraction and delivery. Uses the same check as the dry run (rules, page OCR, AI). Unclear "
            "scans stay in one piece. Default: False."
        ),
        "type": "boolean",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "page_completeness_check_enabled": {
        "category": "Processing",
        "description": (
            "Read the page numbering ('Seite 2 von 3') of each new PDF and mark it as incomplete when pages "
            "are missing. Only sets a mark and a filter; nothing is moved or deleted. Default: True."
        ),
        "type": "boolean",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "rescan_supersede_enabled": {
        "category": "Processing",
        "description": (
            "When a complete rescan of an incomplete document arrives, mark the old file as replaced: it "
            "leaves the documents list, search and delivery and can be restored from the list 'Ersetzt "
            "durch Neuscan'. Nothing is deleted. Run 'docuelevate rescan-report' first. Default: False."
        ),
        "type": "boolean",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "split_on_ingest_min_confidence": {
        "category": "Processing",
        "description": (
            "Minimum confidence for splitting a new scan automatically. Below it the scan stays in one "
            "piece and its proposal is kept for review. Default: 0.6."
        ),
        "type": "float",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "split_on_ingest_ai_votes": {
        "category": "Processing",
        "description": (
            "How often the AI model is asked before a new scan is split on ingest. A split is only applied "
            "when all answers agree; otherwise the scan stays whole for review. Default: 2."
        ),
        "type": "integer",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "split_ai_model": {
        "category": "Processing",
        "description": "Model for the boundary decision. Empty uses AI_MODEL / OPENAI_MODEL.",
        "type": "string",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    # Deduplication
    "enable_deduplication": {
        "category": "Processing",
        "description": (
            "Enable deduplication check before processing. Files with the same SHA-256 hash "
            "as previously processed files will be skipped. Default: True."
        ),
        "type": "boolean",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "show_deduplication_step": {
        "category": "Processing",
        "description": (
            "Show the 'Check for Duplicates' step in processing history. "
            "If False, the check is still performed but not displayed. Default: True."
        ),
        "type": "boolean",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "near_duplicate_threshold": {
        "category": "Processing",
        "description": (
            "Minimum cosine similarity score (0.0–1.0) between two documents' text embeddings "
            "to consider them near-duplicates. Higher values require closer content matches. Default: 0.85."
        ),
        "type": "slider",
        "sensitive": False,
        "required": False,
        "restart_required": False,
        "min": 0,
        "max": 1,
        "step": 0.01,
    },
    # Embeddings
    "embedding_model": {
        "category": "AI Services",
        "description": (
            "Model name used for generating text embeddings via the OpenAI-compatible API. "
            "Embeddings drive the document similarity feature. Default: text-embedding-3-small."
        ),
        "type": "autocomplete",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "embedding_provider": {
        "category": "AI Services",
        "description": (
            "Where embeddings are computed: 'api' (OpenAI-compatible endpoint) or 'local' (small model on "
            "this server's CPU, no document text leaves the machine). Switching re-embeds all documents "
            "in the background. Default: api."
        ),
        "type": "string",
        "options": ["api", "local"],
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "local_embedding_model": {
        "category": "AI Services",
        "description": "Pinned local embedding model (fixed revision and checksums). Default: multilingual-e5-small.",
        "type": "string",
        "options": ["multilingual-e5-small"],
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "local_embedding_dir": {
        "category": "AI Services",
        "description": "Directory for the local embedding model files. Default: <workdir>/models/embeddings.",
        "type": "string",
        "sensitive": False,
        "required": False,
        "restart_required": True,
    },
    "local_embedding_threads": {
        "category": "AI Services",
        "description": "CPU threads for local embeddings and the rapidocr engine; 0 lets onnxruntime decide. Default: 0.",
        "type": "integer",
        "sensitive": False,
        "required": False,
        "restart_required": True,
    },
    "local_near_duplicate_threshold": {
        "category": "Processing",
        "description": (
            "Near-duplicate threshold used with local embeddings instead of near_duplicate_threshold. "
            "The local model needs a stricter value. Default: 0.95."
        ),
        "type": "slider",
        "sensitive": False,
        "required": False,
        "restart_required": False,
        "min": 0,
        "max": 1,
        "step": 0.01,
    },
    "embedding_max_tokens": {
        "category": "AI Services",
        "description": (
            "Maximum number of tokens to send to the embedding model. "
            "Text is truncated with the model tokenizer before calling the API. Default: 8000."
        ),
        "type": "integer",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "embedding_backfill_batch_size": {
        "category": "AI Services",
        "description": (
            "Maximum number of files to queue for embedding computation per backfill run. "
            "Keeps the worker and embedding API load bounded. Default: 50."
        ),
        "type": "integer",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "confidence_review_threshold": {
        "category": "AI Services",
        "description": "Queue extracted documents below this confidence score for human review. Default: 70.",
        "type": "slider",
        "sensitive": False,
        "required": False,
        "restart_required": False,
        "min": 0,
        "max": 100,
        "step": 1,
    },
    "pdf_password_auto_max_mb": {
        "category": "Core",
        "description": "Skip automatic PDF unlocking above this size in MB.",
        "description_key": "pdf_unlock.auto_size",
        "type": "integer",
        "min": 0,
        "sensitive": False,
        "required": False,
        "restart_required": True,
    },
    "pdf_password_auto_budget_seconds": {
        "category": "Core",
        "description": "Total time in seconds for automatic password checks and writing the unlocked copy.",
        "description_key": "pdf_unlock.auto_budget",
        "type": "float",
        "min": 0,
        "sensitive": False,
        "required": False,
        "restart_required": True,
    },
    "pdf_password_guess_enabled": {
        "category": "Core",
        "description": (
            "Offer to guess an unknown password for a locked PDF the account owns, using UPPPDF "
            "(a list of common passwords, and pdfcrack when the brute-force switch is on). Off by default."
        ),
        "description_key": "pdf_unlock.guess_enabled",
        "type": "boolean",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "pdf_password_bruteforce_enabled": {
        "category": "Core",
        "description": (
            "Let a guess run also try pdfcrack brute force. Needs the pdfcrack tool. "
            "Strong encryption cannot be broken this way. Off by default."
        ),
        "description_key": "pdf_unlock.bruteforce_enabled",
        "type": "boolean",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "pdf_password_guess_max_mb": {
        "category": "Core",
        "description": "Skip password guessing above this size in MB.",
        "description_key": "pdf_unlock.guess_size",
        "type": "integer",
        "min": 0,
        "sensitive": False,
        "required": False,
        "restart_required": True,
    },
    "pdf_password_guess_budget_seconds": {
        "category": "Core",
        "description": (
            "Hard time limit in seconds for one password-guessing attempt. The whole attempt is "
            "killed when it elapses, so this is the ceiling on compute spent per locked PDF."
        ),
        "description_key": "pdf_unlock.guess_budget",
        "type": "float",
        "min": 0,
        "sensitive": False,
        "required": False,
        "restart_required": True,
    },
    # File upload size limits
    "max_upload_size": {
        "category": "Core",
        "description": (
            "Maximum file upload size in bytes. Prevents resource exhaustion attacks. Default: 1073741824 (1 GB)."
        ),
        "type": "integer",
        "sensitive": False,
        "required": False,
        "restart_required": True,
    },
    "max_single_file_size": {
        "category": "Core",
        "description": (
            "Maximum size for a single file chunk in bytes. If set and file exceeds this, "
            "it will be split into smaller chunks for processing. Default: None (no splitting)."
        ),
        "type": "integer",
        "sensitive": False,
        "required": False,
        "restart_required": True,
    },
    "max_request_body_size": {
        "category": "Core",
        "description": (
            "Maximum request body size in bytes for non-file-upload requests. "
            "Prevents memory exhaustion via oversized JSON/form payloads. Default: 1048576 (1 MB)."
        ),
        "type": "integer",
        "sensitive": False,
        "required": False,
        "restart_required": True,
    },
    # Task Retry Settings
    "task_retry_max_retries": {
        "category": "Processing",
        "description": "Maximum number of automatic retry attempts for failed Celery tasks. Default: 3.",
        "type": "integer",
        "sensitive": False,
        "required": False,
        "restart_required": True,
    },
    "task_retry_delays": {
        "category": "Processing",
        "description": (
            "Comma-separated list of retry countdown values in seconds. "
            "Each value is the delay before the corresponding retry attempt. "
            "Default: 60,300,900 (1 min, 5 min, 15 min)."
        ),
        "type": "list",
        "sensitive": False,
        "required": False,
        "restart_required": True,
    },
    "task_retry_jitter": {
        "category": "Processing",
        "description": (
            "Apply ±20% random jitter to retry countdowns to prevent thundering-herd problems. Default: True."
        ),
        "type": "boolean",
        "sensitive": False,
        "required": False,
        "restart_required": True,
    },
    "step_timeout": {
        "category": "Processing",
        "description": (
            "Timeout in seconds for processing steps. Steps stuck in 'in_progress' longer "
            "than this are marked as failed. Default: 600 (10 minutes)."
        ),
        "type": "integer",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    # Security Headers
    "security_headers_enabled": {
        "category": "Security",
        "description": (
            "Enable security headers middleware. Set to True if deploying without a reverse proxy. "
            "Default: False (most deployments use Traefik/Nginx which add headers)."
        ),
        "type": "boolean",
        "sensitive": False,
        "required": False,
        "restart_required": True,
    },
    "security_header_hsts_enabled": {
        "category": "Security",
        "description": "Enable HTTP Strict Transport Security (HSTS) header. Only effective over HTTPS. Default: True.",
        "type": "boolean",
        "sensitive": False,
        "required": False,
        "restart_required": True,
    },
    "security_header_hsts_value": {
        "category": "Security",
        "description": "HSTS header value. Default: max-age=31536000; includeSubDomains.",
        "type": "string",
        "sensitive": False,
        "required": False,
        "restart_required": True,
    },
    "security_header_csp_enabled": {
        "category": "Security",
        "description": "Enable Content-Security-Policy (CSP) header. Default: True.",
        "type": "boolean",
        "sensitive": False,
        "required": False,
        "restart_required": True,
    },
    "security_header_csp_value": {
        "category": "Security",
        "description": (
            "CSP header value. Customize based on your application's resource loading needs. "
            "Default: default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; "
            "img-src 'self' data: https:; font-src 'self' data:;"
        ),
        "type": "string",
        "sensitive": False,
        "required": False,
        "restart_required": True,
    },
    "security_header_x_frame_options_enabled": {
        "category": "Security",
        "description": "Enable X-Frame-Options header to prevent clickjacking. Default: True.",
        "type": "boolean",
        "sensitive": False,
        "required": False,
        "restart_required": True,
    },
    "security_header_x_frame_options_value": {
        "category": "Security",
        "description": "X-Frame-Options header value.",
        "type": "string",
        "sensitive": False,
        "required": False,
        "restart_required": True,
        "options": ["DENY", "SAMEORIGIN"],
    },
    "security_header_x_content_type_options_enabled": {
        "category": "Security",
        "description": "Enable X-Content-Type-Options header (always set to 'nosniff'). Default: True.",
        "type": "boolean",
        "sensitive": False,
        "required": False,
        "restart_required": True,
    },
    # Audit Logging
    "audit_logging_enabled": {
        "category": "Security",
        "description": (
            "Enable audit/request logging middleware. Logs every HTTP request with method, path, "
            "status code, response time, and username. Sensitive query-parameter values are automatically masked. "
            "Default: True."
        ),
        "type": "boolean",
        "sensitive": False,
        "required": False,
        "restart_required": True,
    },
    "audit_log_include_client_ip": {
        "category": "Security",
        "description": (
            "Include the client IP address in audit log entries. "
            "Disable for privacy-sensitive deployments where IP logging is restricted. Default: True."
        ),
        "type": "boolean",
        "sensitive": False,
        "required": False,
        "restart_required": True,
    },
    "audit_siem_enabled": {
        "category": "Security",
        "description": "Enable forwarding of audit events to an external SIEM system (Syslog, Splunk, Logstash, etc.).",
        "type": "boolean",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "audit_siem_transport": {
        "category": "Security",
        "description": (
            "Transport used to forward audit events. 'syslog' sends RFC 5424 messages over UDP/TCP. "
            "'http' sends JSON POST payloads to a webhook URL (Splunk HEC, Logstash, Grafana Loki, etc.)."
        ),
        "type": "string",
        "sensitive": False,
        "required": False,
        "restart_required": False,
        "options": ["syslog", "http"],
    },
    "audit_siem_syslog_host": {
        "category": "Security",
        "description": "Hostname or IP of the syslog receiver.",
        "type": "string",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "audit_siem_syslog_port": {
        "category": "Security",
        "description": "Port of the syslog receiver. Default: 514.",
        "type": "integer",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "audit_siem_syslog_protocol": {
        "category": "Security",
        "description": "Protocol for syslog transport: 'udp' or 'tcp'. Default: udp.",
        "type": "string",
        "sensitive": False,
        "required": False,
        "restart_required": False,
        "options": ["udp", "tcp"],
    },
    "audit_siem_http_url": {
        "category": "Security",
        "description": (
            "HTTP endpoint URL for SIEM webhook delivery. Supports Splunk HEC, "
            "Logstash HTTP input, Grafana Loki push API, or any JSON-accepting endpoint."
        ),
        "type": "string",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "audit_siem_http_token": {
        "category": "Security",
        "description": "Bearer / HEC token included in the Authorization header of SIEM HTTP requests.",
        "type": "string",
        "sensitive": True,
        "required": False,
        "restart_required": False,
    },
    "audit_siem_http_custom_headers": {
        "category": "Security",
        "description": "Comma-separated 'Key:Value' pairs of extra headers for SIEM HTTP requests.",
        "type": "string",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    # Per-user upload rate limiting
    "upload_rate_limit_per_user": {
        "category": "Security",
        "description": (
            "Maximum number of uploads a single user may submit within upload_rate_limit_window seconds. "
            "The health-aware limiter may reduce this dynamically under high Redis queue depth or CPU load. "
            "Default: 20."
        ),
        "type": "integer",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "upload_rate_limit_window": {
        "category": "Security",
        "description": ("Sliding window in seconds over which upload_rate_limit_per_user is enforced. Default: 60."),
        "type": "integer",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    # Rate Limiting
    "rate_limiting_enabled": {
        "category": "Security",
        "description": "Enable rate limiting middleware. Recommended for production to prevent abuse. Default: True.",
        "type": "boolean",
        "sensitive": False,
        "required": False,
        "restart_required": True,
    },
    "rate_limit_default": {
        "category": "Security",
        "description": (
            "Default rate limit for all endpoints (format: 'count/period', e.g. '100/minute'). Default: 100/minute."
        ),
        "type": "string",
        "sensitive": False,
        "required": False,
        "restart_required": True,
    },
    "rate_limit_upload": {
        "category": "Security",
        "description": "Rate limit for file upload endpoints to prevent resource exhaustion. Default: 600/minute.",
        "type": "string",
        "sensitive": False,
        "required": False,
        "restart_required": True,
    },
    "rate_limit_auth": {
        "category": "Security",
        "description": (
            "Stricter rate limit for authentication endpoints to prevent brute force attacks. Default: 10/minute."
        ),
        "type": "string",
        "sensitive": False,
        "required": False,
        "restart_required": True,
    },
    "integration_allowed_private_hosts": {
        "category": "Security",
        "description": (
            "Comma-separated hostnames, IPs or CIDR ranges that user integrations may reach although they are "
            "private (e.g. 'paperless.home.lan,10.0.0.0/8'). Empty blocks all private targets (SSRF protection). "
            "Does not apply to IMAP, which always rejects private hosts."
        ),
        "type": "string",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    # CORS
    "cors_enabled": {
        "category": "Security",
        "description": (
            "Enable CORS middleware. Set to False if reverse proxy (Traefik, Nginx) handles CORS headers. "
            "Default: False."
        ),
        "type": "boolean",
        "sensitive": False,
        "required": False,
        "restart_required": True,
    },
    "cors_allowed_origins": {
        "category": "Security",
        "description": (
            "Comma-separated list of allowed CORS origins. Use '*' to allow all origins "
            "(not recommended with cors_allow_credentials=True). "
            "Default: * (all origins)."
        ),
        "type": "list",
        "sensitive": False,
        "required": False,
        "restart_required": True,
    },
    "cors_allow_credentials": {
        "category": "Security",
        "description": (
            "Allow credentials (cookies, Authorization headers) in CORS requests. "
            "Cannot be True when cors_allowed_origins is '*'. Default: False."
        ),
        "type": "boolean",
        "sensitive": False,
        "required": False,
        "restart_required": True,
    },
    "cors_allowed_methods": {
        "category": "Security",
        "description": (
            "Comma-separated list of allowed HTTP methods for CORS requests. "
            "Default: GET,POST,PUT,DELETE,OPTIONS,PATCH."
        ),
        "type": "list",
        "sensitive": False,
        "required": False,
        "restart_required": True,
    },
    "cors_allowed_headers": {
        "category": "Security",
        "description": "Comma-separated list of allowed request headers for CORS. Use '*' to allow all. Default: *.",
        "type": "list",
        "sensitive": False,
        "required": False,
        "restart_required": True,
    },
    "tribe_billing_enabled": {
        "category": "Subscriptions",
        "description": (
            "Packages per Tribe: plan, seats and document limit belong to the Tribe instead of the single account, "
            "and new accounts start with a trial. Tribes without a package and their members are not affected. "
            "Needs multi-user mode. Default: off."
        ),
        "type": "boolean",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "referral_program_enabled": {
        "category": "Subscriptions",
        "description": (
            "Recommend DocuElevate: people get a link of their own, and when somebody who signed up through it pays, "
            "the Tribe of the person who recommended gets one month free. Needs TRIBE_BILLING_ENABLED. Default: off."
        ),
        "type": "boolean",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "usage_ai_prices": {
        "category": "Subscriptions",
        "description": (
            "EUR per million tokens per model for the cost estimate per Tribe, as a JSON object, e.g. "
            '{"gpt-6-luna": {"input": 0.1, "output": 0.4}}. A model without an entry counts as unknown, not as free.'
        ),
        "type": "string",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "usage_ocr_prices": {
        "category": "Subscriptions",
        "description": (
            "EUR per 1,000 pages per cloud OCR provider for the cost estimate per Tribe, as a JSON object, e.g. "
            '{"azure": 1.4}. A provider without an entry counts as unknown. Local engines cost nothing.'
        ),
        "type": "string",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "usage_vat_percent": {
        "category": "Subscriptions",
        "description": (
            "VAT in percent that the plan prices contain. The usage page subtracts it before it compares revenue "
            "and cost. 0 when the prices contain none. Default: 19."
        ),
        "type": "float",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "fair_use_months": {
        "category": "Subscriptions",
        "description": (
            "Months (3 to 6) over which the documents of a Tribe are averaged for the fair-use check, so a single "
            "busy month never counts as overuse. Default: 3."
        ),
        "type": "integer",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "subscription_overage_percent": {
        "category": "Subscriptions",
        "description": (
            "Soft-limit overage buffer in percent (0–200). The announced monthly quota is increased by this "
            "percentage for actual enforcement. For example, 20 means a 150-doc/month plan enforces at 180 docs "
            "(150 × 1.20). Set to 0 to enforce exactly at the announced limit. Per-plan overage_percent configured "
            "in the Plan Designer overrides this global default. Default: 20."
        ),
        "type": "integer",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    # Local User Signup
    "allow_local_signup": {
        "category": "Authentication",
        "description": (
            "Allow users to self-register with email and password. "
            "Has no effect unless MULTI_USER_ENABLED is also True. "
            "Requires SMTP (EMAIL_HOST) to be configured so verification emails can be sent."
        ),
        "type": "boolean",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "allow_social_signup": {
        "category": "Authentication",
        "description": (
            "Create an account for people who sign in with Google, Microsoft, Apple or another provider for the first "
            "time. Off: only existing accounts, connected sign-ins and invited people get in."
        ),
        "type": "boolean",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "signup_invite_codes": {
        "category": "Authentication",
        "description": (
            "Comma-separated invitation codes. When set, a new account needs one of them. People with an open Tribe "
            "invitation need none. Empty: no code is asked for."
        ),
        "type": "string",
        "sensitive": True,
        "required": False,
        "restart_required": False,
    },
    # Stripe Billing
    "stripe_secret_key": {
        "category": "Billing",
        "description": "Stripe secret API key (starts with sk_). Required for payment processing.",
        "type": "string",
        "sensitive": True,
        "required": False,
        "restart_required": False,
    },
    "stripe_publishable_key": {
        "category": "Billing",
        "description": "Stripe publishable key (starts with pk_). Exposed to the browser for Checkout.",
        "type": "string",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "stripe_webhook_secret": {
        "category": "Billing",
        "description": "Stripe webhook signing secret (starts with whsec_). Required: the webhook rejects all events while it is unset.",
        "type": "string",
        "sensitive": True,
        "required": False,
        "restart_required": False,
    },
    "stripe_success_url": {
        "category": "Billing",
        "description": "Absolute URL Stripe redirects to after a successful checkout (e.g. https://app.example.com/billing/success).",
        "type": "string",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "stripe_cancel_url": {
        "category": "Billing",
        "description": "Absolute URL Stripe redirects to when a user cancels the checkout flow (e.g. https://app.example.com/pricing).",
        "type": "string",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    # Support / Help Center – Zammad integration
    "zammad_url": {
        "category": "Support",
        "description": "Base URL of your Zammad instance (e.g. https://zammad.example.com). Required for the chat widget and feedback form.",
        "type": "string",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "zammad_chat_enabled": {
        "category": "Support",
        "description": "Show a Zammad live-chat widget on the Help Center page.",
        "type": "boolean",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "zammad_chat_id": {
        "category": "Support",
        "description": "Zammad chat topic ID (see Channels → Chat → Topics in Zammad admin). Default: 1.",
        "type": "integer",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "zammad_form_enabled": {
        "category": "Support",
        "description": "Show a 'Submit a Ticket' feedback form on the Help Center page.",
        "type": "boolean",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "support_email": {
        "category": "Support",
        "description": "Support e-mail address displayed on the Help Center page.",
        "type": "string",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    # Logging
    "log_level": {
        "category": "Observability",
        "description": (
            "Python logging level for the application root logger. "
            "Accepts: DEBUG, INFO, WARNING, ERROR, CRITICAL. "
            "When DEBUG=True and LOG_LEVEL is not explicitly set, "
            "the effective level is automatically lowered to DEBUG."
        ),
        "type": "string",
        "sensitive": False,
        "required": False,
        "restart_required": True,
    },
    "log_format": {
        "category": "Observability",
        "description": (
            "Log output format: 'text' (human-readable, default) or "
            "'json' (structured JSON lines for SIEM / log aggregation)."
        ),
        "type": "string",
        "sensitive": False,
        "required": False,
        "restart_required": True,
    },
    "log_syslog_enabled": {
        "category": "Observability",
        "description": "Forward application logs to a syslog receiver in addition to stdout.",
        "type": "boolean",
        "sensitive": False,
        "required": False,
        "restart_required": True,
    },
    "log_syslog_host": {
        "category": "Observability",
        "description": "Hostname or IP of the syslog receiver for application logs.",
        "type": "string",
        "sensitive": False,
        "required": False,
        "restart_required": True,
    },
    "log_syslog_port": {
        "category": "Observability",
        "description": "Port of the syslog receiver for application logs.",
        "type": "integer",
        "sensitive": False,
        "required": False,
        "restart_required": True,
    },
    "log_syslog_protocol": {
        "category": "Observability",
        "description": "Protocol for syslog transport: 'udp' or 'tcp'.",
        "type": "string",
        "sensitive": False,
        "required": False,
        "restart_required": True,
    },
    # Observability – Sentry
    "sentry_dsn": {
        "category": "Observability",
        "description": (
            "Sentry DSN (Data Source Name) URL. When set, runtime errors and "
            "performance traces are automatically sent to Sentry. "
            "Leave blank to disable Sentry entirely."
        ),
        "type": "string",
        "sensitive": True,
        "required": False,
        "restart_required": True,
    },
    "sentry_environment": {
        "category": "Observability",
        "description": (
            "Environment label attached to every Sentry event "
            "(e.g. 'development', 'staging', 'production'). "
            "Helps you filter events in the Sentry dashboard. Default: 'production'."
        ),
        "type": "string",
        "sensitive": False,
        "required": False,
        "restart_required": True,
    },
    "sentry_traces_sample_rate": {
        "category": "Observability",
        "description": (
            "Fraction of transactions captured for Sentry performance monitoring (0.0–1.0). "
            "0.0 disables tracing; 1.0 captures every request. Default: 0.1 (10%)."
        ),
        "type": "float",
        "sensitive": False,
        "required": False,
        "restart_required": True,
    },
    "sentry_profiles_sample_rate": {
        "category": "Observability",
        "description": (
            "Fraction of profiled transactions sent to Sentry (0.0–1.0). "
            "Only active when sentry_traces_sample_rate > 0. Default: 0.0 (disabled)."
        ),
        "type": "float",
        "sensitive": False,
        "required": False,
        "restart_required": True,
    },
    "sentry_send_default_pii": {
        "category": "Observability",
        "description": (
            "Attach personally identifiable information (PII) such as IP addresses "
            "to Sentry events. Disabled by default for GDPR/CCPA compliance."
        ),
        "type": "boolean",
        "sensitive": False,
        "required": False,
        "restart_required": True,
    },
    "sentry_js_traces_sample_rate": {
        "category": "Observability",
        "description": (
            "Fraction of browser page-loads captured for client-side Sentry performance tracing (0.0–1.0). "
            "0.0 (default) disables browser tracing; 1.0 captures every navigation. "
            "Only active when SENTRY_DSN is set."
        ),
        "type": "float",
        "sensitive": False,
        "required": False,
        "restart_required": True,
    },
    "sentry_js_replay_session_sample_rate": {
        "category": "Observability",
        "description": (
            "Fraction of sessions recorded by Sentry Session Replay (0.0–1.0). "
            "0.0 (default) disables session recording; 1.0 records every session. "
            "Only active when SENTRY_DSN is set."
        ),
        "type": "float",
        "sensitive": False,
        "required": False,
        "restart_required": True,
    },
    "sentry_js_replay_on_error_sample_rate": {
        "category": "Observability",
        "description": (
            "Fraction of error sessions recorded by Sentry Session Replay (0.0–1.0). "
            "Defaults to 0.1 (10%) so that errors are captured with replay context "
            "even when session-level recording is disabled. "
            "Only active when SENTRY_DSN is set."
        ),
        "type": "float",
        "sensitive": False,
        "required": False,
        "restart_required": True,
    },
    # DearConcierge knowledge bridge
    "vector_index_enabled": {
        "category": "Knowledge Bridge",
        "description": "Enable chunk-level vector indexing and knowledge retrieval endpoints.",
        "type": "boolean",
        "sensitive": False,
        "required": False,
        "restart_required": True,
    },
    "vector_index_deletion_mode": {
        "category": "Knowledge Bridge",
        "description": "Operator-only account-deletion contract for Qdrant: managed cleans historical vectors; never_used requires an explicit no-data attestation and is rejected while vector indexing is enabled.",
        "type": "string",
        "sensitive": False,
        "required": False,
        "restart_required": True,
    },
    "vector_index_url": {
        "category": "Knowledge Bridge",
        "description": "Internal Qdrant service URL.",
        "type": "string",
        "sensitive": False,
        "required": False,
        "restart_required": True,
    },
    "vector_index_api_key": {
        "category": "Knowledge Bridge",
        "description": "API key used to authenticate to Qdrant.",
        "type": "password",
        "sensitive": True,
        "required": False,
        "restart_required": True,
    },
    "vector_index_collection": {
        "category": "Knowledge Bridge",
        "description": "Qdrant collection containing derived document chunks.",
        "type": "string",
        "sensitive": False,
        "required": False,
        "restart_required": True,
    },
    "vector_chunk_tokens": {
        "category": "Knowledge Bridge",
        "description": "Target token count for each indexed document chunk.",
        "type": "integer",
        "sensitive": False,
        "required": False,
        "restart_required": True,
    },
    "vector_chunk_overlap_tokens": {
        "category": "Knowledge Bridge",
        "description": "Token overlap retained between adjacent document chunks.",
        "type": "integer",
        "sensitive": False,
        "required": False,
        "restart_required": True,
    },
    "vector_embedding_batch_tokens": {
        "category": "Knowledge Bridge",
        "description": "Maximum aggregate token count sent in one chunk-embedding request.",
        "type": "integer",
        "min": 1000,
        "max": 250000,
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "vector_upsert_batch_size": {
        "category": "Knowledge Bridge",
        "description": "Maximum number of Qdrant points sent in one upsert request.",
        "type": "integer",
        "min": 1,
        "max": 1000,
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "vector_index_in_memory": {
        "category": "Knowledge Bridge",
        "description": "Keep a compressed copy of all document vectors in the memory of Qdrant, so that searches stay fast on slow or busy disks. Takes about 1.6 KB per text passage. A change is applied when the next document is indexed.",
        "type": "boolean",
        "sensitive": False,
        "required": False,
        "restart_required": False,
    },
    "vector_index_timeout_seconds": {
        "category": "Knowledge Bridge",
        "description": "Timeout in seconds for Qdrant operations.",
        "type": "float",
        "sensitive": False,
        "required": False,
        "restart_required": True,
    },
    "document_intake_shared_secret": {
        "category": "Knowledge Bridge",
        "description": "Dedicated secret accepted only from the controlled legacy intake sender.",
        "type": "password",
        "sensitive": True,
        "required": False,
        "restart_required": True,
    },
    "document_intake_shared_owner_id": {
        "category": "Knowledge Bridge",
        "description": "Principal and owner assigned to shared-secret document intake.",
        "type": "string",
        "sensitive": False,
        "required": False,
        "restart_required": True,
    },
    "document_bridge_enabled": {
        "category": "Knowledge Bridge",
        "description": "Forward completed documents to a remote DocuElevate intake endpoint.",
        "type": "boolean",
        "sensitive": False,
        "required": False,
        "restart_required": True,
    },
    "document_bridge_url": {
        "category": "Knowledge Bridge",
        "description": "HTTPS URL of the destination document intake endpoint.",
        "type": "string",
        "sensitive": False,
        "required": False,
        "restart_required": True,
    },
    "document_bridge_bearer_token": {
        "category": "Knowledge Bridge",
        "description": "Personal API token used by the outbound document bridge.",
        "type": "password",
        "sensitive": True,
        "required": False,
        "restart_required": True,
    },
    "document_bridge_shared_secret": {
        "category": "Knowledge Bridge",
        "description": "Dedicated intake secret fallback for the outbound document bridge.",
        "type": "password",
        "sensitive": True,
        "required": False,
        "restart_required": True,
    },
    "document_bridge_source": {
        "category": "Knowledge Bridge",
        "description": "Provenance label attached to outbound document deliveries.",
        "type": "string",
        "sensitive": False,
        "required": False,
        "restart_required": True,
    },
}


def get_setting_from_db(db: Session, key: str) -> Optional[str]:
    """
    Retrieve a setting value from the database.

    Automatically decrypts sensitive values if encryption is enabled.

    Args:
        db: Database session
        key: Setting key to retrieve

    Returns:
        Setting value as string (decrypted if necessary), or None if not found
    """
    try:
        setting = db.query(ApplicationSettings).filter(ApplicationSettings.key == key).first()
        if not setting:
            return None

        # Check if this setting is sensitive and should be decrypted
        metadata = get_setting_metadata(key)
        if metadata.get("sensitive", False):
            from app.utils.encryption import decrypt_value

            return decrypt_value(setting.value)

        return setting.value
    except SQLAlchemyError as e:
        logger.error(f"Error retrieving setting {key} from database: {e}")
        return None


def save_setting_to_db(db: Session, key: str, value: Optional[str], changed_by: str = "system") -> bool:
    """
    Save or update a setting in the database.

    Automatically encrypts sensitive values if encryption is enabled.
    Records an entry in the settings audit log.

    Args:
        db: Database session
        key: Setting key
        value: Setting value (as string)
        changed_by: Username of the admin performing the change (for audit log)

    Returns:
        True if successful, False otherwise
    """
    try:
        # Check if this setting is sensitive and should be encrypted
        metadata = get_setting_metadata(key)
        if metadata.get("environment_only", False):
            logger.error("Refusing to persist environment-only setting %s", key)
            db.rollback()
            return False
        storage_value = value

        is_sensitive = bool(metadata.get("sensitive", False))
        if is_sensitive and value:
            from app.utils.encryption import encrypt_value, is_encrypted, is_encryption_available

            if is_encryption_available():
                storage_value = encrypt_value(value)
                if not is_encrypted(storage_value):
                    logger.error("Refusing to store sensitive setting %s because encryption failed", key)
                    db.rollback()
                    return False
                logger.debug(f"Encrypted sensitive setting: {key}")
            else:
                logger.error("Refusing to store sensitive setting %s because encryption is unavailable", key)
                db.rollback()
                return False

        setting = db.query(ApplicationSettings).filter(ApplicationSettings.key == key).first()
        old_storage_value = setting.value if setting else None

        if setting:
            setting.value = storage_value
        else:
            setting = ApplicationSettings(key=key, value=storage_value)
            db.add(setting)

        # Write audit log entry
        audit_entry = SettingsAuditLog(
            key=key,
            # Sensitive history stays encrypted at rest. API responses redact
            # it, while rollback decrypts only the selected value in memory.
            old_value=old_storage_value,
            new_value=storage_value,
            changed_by=changed_by,
            action="update",
        )
        db.add(audit_entry)
        warn = note_setting_change(db, key, old_storage_value, value, changed_by, is_sensitive)

        db.commit()
        warn()
        logger.info(f"Saved setting {key} to database (changed_by={changed_by})")
        return True
    except SQLAlchemyError as e:
        logger.error(f"Error saving setting {key} to database: {e}")
        db.rollback()
        return False


def get_all_settings_from_db(db: Session) -> Dict[str, str]:
    """
    Retrieve all settings from the database.

    Automatically decrypts sensitive values if encryption is enabled.

    Args:
        db: Database session

    Returns:
        Dictionary of setting key-value pairs (decrypted)
    """
    try:
        settings = db.query(ApplicationSettings).all()
        result = {}

        for setting in settings:
            # Check if this setting is sensitive and should be decrypted
            metadata = get_setting_metadata(setting.key)
            if metadata.get("sensitive", False):
                from app.utils.encryption import decrypt_value

                result[setting.key] = decrypt_value(setting.value)
            else:
                result[setting.key] = setting.value

        return result
    except SQLAlchemyError as e:
        logger.error(f"Error retrieving all settings from database: {e}")
        return {}


def delete_setting_from_db(db: Session, key: str, changed_by: str = "system") -> bool:
    """
    Delete a setting from the database.

    Records an entry in the settings audit log.

    Args:
        db: Database session
        key: Setting key to delete
        changed_by: Username of the admin performing the change (for audit log)

    Returns:
        True if successful, False otherwise
    """
    try:
        setting = db.query(ApplicationSettings).filter(ApplicationSettings.key == key).first()
        if setting:
            db.delete(setting)

            audit_entry = SettingsAuditLog(
                key=key,
                old_value=setting.value,
                new_value=None,
                changed_by=changed_by,
                action="delete",
            )
            db.add(audit_entry)
            sensitive = bool(get_setting_metadata(key).get("sensitive", False))
            warn = note_setting_change(db, key, setting.value, None, changed_by, sensitive)

            db.commit()
            warn()
            logger.info(f"Deleted setting {key} from database (changed_by={changed_by})")
            return True
        return False
    except SQLAlchemyError as e:
        logger.error(f"Error deleting setting {key} from database: {e}")
        db.rollback()
        return False


def get_setting_metadata(key: str) -> Dict[str, Any]:
    """
    Get metadata for a specific setting.

    Args:
        key: Setting key

    Returns:
        Dictionary containing setting metadata
    """
    return SETTING_METADATA.get(
        key,
        {
            "category": "Other",
            "description": f"Setting: {key}",
            "type": "string",
            "sensitive": False,
            "required": False,
            "restart_required": False,
        },
    )


def get_settings_by_category() -> Dict[str, List[str]]:
    """
    Get settings organized by category.

    Returns:
        Dictionary mapping category names to lists of setting keys
    """
    categories = {}
    for key, metadata in SETTING_METADATA.items():
        if metadata.get("environment_only", False):
            continue
        category = metadata.get("category", "Other")
        if category not in categories:
            categories[category] = []
        categories[category].append(key)
    return categories


def validate_setting_value(key: str, value: str) -> Tuple[bool, Optional[str]]:
    """
    Validate a setting value based on its metadata.

    Args:
        key: Setting key
        value: Setting value to validate

    Returns:
        Tuple of (is_valid, error_message)
    """
    metadata = get_setting_metadata(key)
    if metadata.get("environment_only", False):
        return False, f"{key} must be configured through the deployment secret"
    setting_type = metadata.get("type", "string")

    # Check required fields
    if metadata.get("required", False) and not value:
        return False, f"{key} is required"

    # Type-specific validation
    if setting_type == "boolean":
        if value.lower() not in ["true", "false", "1", "0", "yes", "no"]:
            return False, f"{key} must be a boolean value (true/false)"

    elif setting_type == "integer":
        try:
            num = int(value)
            min_val = metadata.get("min")
            max_val = metadata.get("max")
            if min_val is not None and num < min_val:
                return False, f"{key} must be >= {min_val}"
            if max_val is not None and num > max_val:
                return False, f"{key} must be <= {max_val}"
        except ValueError:
            return False, f"{key} must be an integer"

    elif setting_type == "float":
        try:
            num = float(value)
            if not math.isfinite(num):
                return False, f"{key} must be a finite number"
            min_val = metadata.get("min")
            max_val = metadata.get("max")
            if min_val is not None and num < min_val:
                return False, f"{key} must be >= {min_val}"
            if max_val is not None and num > max_val:
                return False, f"{key} must be <= {max_val}"
        except (TypeError, ValueError):
            return False, f"{key} must be a number"

    elif setting_type == "slider":
        try:
            num = float(value)
            if not math.isfinite(num):
                return False, f"{key} must be a finite number"
            min_val = metadata.get("min")
            max_val = metadata.get("max")
            if min_val is not None and num < min_val:
                return False, f"{key} must be >= {min_val}"
            if max_val is not None and num > max_val:
                return False, f"{key} must be <= {max_val}"
        except ValueError:
            return False, f"{key} must be a number"

    # Special validation for specific keys
    if key == "session_secret" and value and len(value) < 32:
        return False, f"{key} must be at least 32 characters"

    return True, None


def get_audit_log(db: Session, limit: int = 100, offset: int = 0) -> List[Dict[str, Any]]:
    """
    Retrieve the settings audit log, most recent first.

    Sensitive values are masked in the returned list so the log is safe to
    display in the admin UI without leaking secrets.

    Args:
        db: Database session
        limit: Maximum number of entries to return
        offset: Number of entries to skip (for pagination)

    Returns:
        List of audit log entry dicts ordered by changed_at descending
    """
    try:
        entries = (
            db.query(SettingsAuditLog).order_by(SettingsAuditLog.changed_at.desc()).limit(limit).offset(offset).all()
        )
        result = []
        for entry in entries:
            meta = get_setting_metadata(entry.key)
            is_sensitive = meta.get("sensitive", False)
            result.append(
                {
                    "id": entry.id,
                    "key": entry.key,
                    "old_value": ("[REDACTED]" if is_sensitive and entry.old_value else entry.old_value),
                    "new_value": ("[REDACTED]" if is_sensitive and entry.new_value else entry.new_value),
                    "changed_by": entry.changed_by,
                    "changed_at": (entry.changed_at.isoformat() if entry.changed_at else None),
                    "action": entry.action,
                }
            )
        return result
    except SQLAlchemyError as e:
        logger.error(f"Error retrieving audit log: {e}")
        return []


def get_setting_history(db: Session, key: str) -> List[Dict[str, Any]]:
    """
    Retrieve the change history for a specific setting key, most recent first.

    Sensitive values are masked so the response is safe to surface in the UI.

    Args:
        db: Database session
        key: Setting key

    Returns:
        List of audit log entry dicts for this key
    """
    try:
        entries = (
            db.query(SettingsAuditLog)
            .filter(SettingsAuditLog.key == key)
            .order_by(SettingsAuditLog.changed_at.desc())
            .all()
        )
        meta = get_setting_metadata(key)
        is_sensitive = meta.get("sensitive", False)
        result = []
        for entry in entries:
            result.append(
                {
                    "id": entry.id,
                    "key": entry.key,
                    "old_value": ("[REDACTED]" if is_sensitive and entry.old_value else entry.old_value),
                    "new_value": ("[REDACTED]" if is_sensitive and entry.new_value else entry.new_value),
                    "changed_by": entry.changed_by,
                    "changed_at": (entry.changed_at.isoformat() if entry.changed_at else None),
                    "action": entry.action,
                }
            )
        return result
    except SQLAlchemyError as e:
        logger.error(f"Error retrieving history for setting {key}: {e}")
        return []


def rollback_setting(db: Session, key: str, history_id: int, changed_by: str = "system") -> bool:
    """
    Revert a setting to the value it had *before* a specific audit log entry.

    The value stored in the chosen history entry's ``old_value`` field is
    re-applied as the current database value, effectively undoing that change.
    If ``old_value`` is ``None`` (i.e. the setting did not exist before that
    change) the setting is removed from the database entirely, reverting to
    ENV/defaults.

    A new audit log entry is written to record the rollback operation.

    Args:
        db: Database session
        key: Setting key to roll back
        history_id: ID of the SettingsAuditLog entry whose ``old_value``
                    should become the restored value
        changed_by: Username performing the rollback (for audit log)

    Returns:
        True if successful, False if the history entry was not found or an
        error occurred
    """
    try:
        history_entry = (
            db.query(SettingsAuditLog).filter(SettingsAuditLog.id == history_id, SettingsAuditLog.key == key).first()
        )
        if not history_entry:
            logger.warning(f"Rollback failed: audit log entry {history_id} not found for key '{key}'")
            return False

        target_value = history_entry.old_value

        if target_value is None:
            # The old value was empty – remove the current db value to revert to ENV/default
            return delete_setting_from_db(db, key, changed_by=changed_by)
        else:
            if get_setting_metadata(key).get("sensitive", False):
                from app.utils.encryption import decrypt_value, is_encrypted

                if not is_encrypted(target_value):
                    logger.error("Rollback refused for legacy plaintext sensitive history: %s", key)
                    return False
                target_value = decrypt_value(target_value)
                if target_value in {"[ENCRYPTED - Cannot decrypt]", "[DECRYPTION FAILED]"}:
                    logger.error("Rollback could not decrypt sensitive history: %s", key)
                    return False
            return save_setting_to_db(db, key, target_value, changed_by=changed_by)
    except SQLAlchemyError as e:
        logger.error(f"Error rolling back setting {key} to history entry {history_id}: {e}")
        db.rollback()
        return False


def get_settings_for_export(db: Session, source: str = "db") -> Dict[str, str]:
    """
    Collect settings for export as environment variables.

    Args:
        db: Database session
        source: ``"db"`` to export only database-persisted settings (default);
                ``"effective"`` to export the full current runtime configuration
                (DB overrides ENV overrides application defaults) for every key
                listed in SETTING_METADATA.

    Returns:
        Ordered dict mapping uppercase ENV variable names to their string values.
        Sensitive values are included (the caller is responsible for access control).
    """
    if source == "effective":
        from app.config import settings as app_settings

        db_settings = get_all_settings_from_db(db)
        result = {}
        for key in sorted(SETTING_METADATA.keys()):
            # DB wins, then live settings object (ENV/default)
            if key in db_settings and db_settings[key] is not None:
                value = db_settings[key]
            else:
                value = getattr(app_settings, key, None)
            if value is not None:
                result[key.upper()] = str(value)
        return result
    else:
        # DB only
        db_settings = get_all_settings_from_db(db)
        return {k.upper(): v for k, v in sorted(db_settings.items()) if v is not None}
