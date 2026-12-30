"""Sections of the admin settings page (#1415): six tabs, a few common settings first, the rest under "Advanced".

Every settings category belongs to exactly one section. Within a section the common settings are shown first; all
other settings of its categories sit behind "Advanced". Search on the page still covers every setting.
This only changes how settings are shown: keys, values and their precedence (DB > env > default) stay the same.
"""

from __future__ import annotations

from dataclasses import dataclass

#: Most common settings one section may show before "Advanced" (about one screenful).
MAX_COMMON = 15


@dataclass(frozen=True)
class SettingsSection:
    """One tab of the settings page; the label is the translation key ``settings.section.<key>``."""

    key: str
    icon: str
    categories: tuple[str, ...]
    common: tuple[str, ...]


SECTIONS: tuple[SettingsSection, ...] = (
    SettingsSection(
        "basics",
        "fas fa-sliders",
        ("Core", "UI", "Email", "Support", "Other"),
        (
            "external_hostname",
            "public_base_url",
            "max_upload_size",
            "ui_theme",
            "ui_interface_mode",
            "ui_default_color_scheme",
            "email_host",
            "email_port",
            "email_username",
            "email_use_tls",
            "email_sender",
            "support_email",
        ),
    ),
    SettingsSection(
        "accounts",
        "fas fa-user-lock",
        ("Authentication", "Social Login", "Security", "Billing", "Subscriptions"),
        (
            "multi_user_enabled",
            "allow_local_signup",
            "allow_social_signup",
            "signup_invite_codes",
            "default_daily_upload_limit",
            "session_lifetime_days",
            "qr_login_enabled",
            "oauth_provider_name",
            "authentik_config_url",
            "sso_auto_login",
            "social_auth_google_enabled",
            "social_auth_microsoft_enabled",
            "social_auth_apple_enabled",
            "rate_limiting_enabled",
        ),
    ),
    SettingsSection(
        "ai",
        "fas fa-wand-magic-sparkles",
        ("AI Services", "OCR Engines", "Knowledge Bridge"),
        (
            "ai_provider",
            "openai_model",
            "ai_quality_default_level",
            "ocr_providers",
            "tesseract_language",
            "default_document_language",
            "auto_translate_enabled",
            "confidence_review_threshold",
            "embedding_provider",
            "embedding_model",
            "vector_index_enabled",
        ),
    ),
    SettingsSection(
        "processing",
        "fas fa-gears",
        ("Processing", "PDF/A Archival"),
        (
            "ai_processing_default_enabled",
            "ai_byok_enabled",
            "split_on_ingest_enabled",
            "page_completeness_check_enabled",
            "rescan_supersede_enabled",
            "enable_deduplication",
            "near_duplicate_threshold",
            "text_repair_enabled",
            "pdf_repair_enabled",
            "arrival_stamp_enabled",
            "arrival_stamp_archive_enabled",
            "archive_pdf_enabled",
            "scan_archive_enabled",
            "enable_pdfa_conversion",
            "pdfa_format",
        ),
    ),
    SettingsSection(
        "features",
        "fas fa-toggle-on",
        ("Feature Flags",),
        (
            "allow_file_delete",
            "enable_search",
            "webhook_enabled",
            "automation_hooks_enabled",
            "feature_document_chat",
            "feature_comments_annotations",
            "home_mode",
            "feature_sharing",
            "feature_document_mail",
            "feature_emergency_folder",
            "feature_saved_searches",
            "feature_user_pipelines",
            "feature_tax_and_deadlines",
            "notify_on_document_processed",
            "demo_mode",
        ),
    ),
    SettingsSection(
        "operations",
        "fas fa-server",
        (
            "IMAP",
            "Watch Folders",
            "Storage Providers",
            "Email Destination",
            "Backup",
            "Observability",
            "Monitoring",
            "Notifications",
        ),
        (
            "watch_folders",
            "imap_readonly_mode",
            "imap_attachment_filter",
            "backup_enabled",
            "backup_remote_destination",
            "backup_retain_daily",
            "log_level",
            "sentry_environment",
            "uptime_kuma_url",
            "notification_urls",
            "notify_on_task_failure",
            "notify_on_credential_failure",
            "reminder_time_zone",
        ),
    ),
)

DEFAULT_SECTION = SECTIONS[0].key
_BY_KEY = {section.key: section for section in SECTIONS}
_BY_CATEGORY = {category: section.key for section in SECTIONS for category in section.categories}
COMMON_KEYS: frozenset[str] = frozenset(key for section in SECTIONS for key in section.common)


def get_section(key: str | None) -> SettingsSection | None:
    """Return the section called *key*, or None for an unknown name."""
    return _BY_KEY.get(key or DEFAULT_SECTION)


def section_of_category(category: str) -> str:
    """Return the section a settings category belongs to; an unknown category goes to the first section."""
    return _BY_CATEGORY.get(category, DEFAULT_SECTION)


def is_common(key: str) -> bool:
    """Return whether *key* is shown before "Advanced"."""
    return key in COMMON_KEYS
