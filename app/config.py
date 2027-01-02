#!/usr/bin/env python3

import json
import os
from typing import Any, List, Literal, Optional, Union

from pydantic import Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

#: SESSION_SECRET values that have been published (for example in ``.env.demo``)
#: and must never be used as the active key. Anyone who knows the key can forge
#: session cookies and derive the credential-encryption key. They remain
#: allowed as ``SESSION_SECRET_PREVIOUS`` so operators can rotate away from them.
PUBLICLY_KNOWN_SESSION_SECRETS: frozenset[str] = frozenset(
    {
        "b39fd43f68d0491ca942f28a16e484b1e763fe9accf4445ca2669a5f3b179eb4",
    }
)


# Default model when nothing is configured (the previous default was retired by OpenAI on 2027-01-14).
DEFAULT_AI_MODEL = "gpt-5-mini"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env")

    database_url: str
    redis_url: str = "redis://redis:6379/0"
    celery_broker_url: Optional[str] = Field(
        default=None,
        description="Optional Celery broker URL; falls back to REDIS_URL.",
    )
    celery_result_backend: Optional[str] = Field(
        default=None,
        description="Optional Celery result-backend URL; falls back to REDIS_URL.",
    )
    celery_backup_queue: str = Field(
        default="document_processor",
        description=(
            "Celery queue for database backup and backup-cleanup tasks. "
            "Defaults to document_processor for standalone compatibility."
        ),
    )
    celery_upload_queue: str = Field(
        default="document_processor",
        description=(
            "Celery queue for external document-upload tasks. "
            "Defaults to document_processor for standalone compatibility."
        ),
    )
    upload_destination_concurrency: int = Field(
        default=0,
        ge=0,
        le=128,
        description="Maximum concurrent uploads per destination; zero disables distributed admission.",
    )
    upload_destination_lease_seconds: int = Field(
        default=1200,
        ge=1200,
        le=7200,
        description="Redis lease TTL for one upload destination slot; must exceed the upload hard deadline.",
    )

    @property
    def effective_celery_broker_url(self) -> str:
        """Resolve the broker independently while preserving REDIS_URL compatibility."""
        return self.celery_broker_url or self.redis_url

    @property
    def effective_celery_result_backend(self) -> str:
        """Resolve the result backend independently from the broker."""
        return self.celery_result_backend or self.redis_url

    # Database connection-pool tuning (ignored for SQLite, which uses NullPool).
    db_pool_size: int = Field(
        default=10,
        description="Number of persistent connections kept in the pool per worker process.",
    )
    db_max_overflow: int = Field(
        default=20,
        description="Additional connections allowed beyond db_pool_size under burst load.",
    )
    db_pool_timeout: int = Field(
        default=30,
        description="Seconds to wait for a connection from the pool before raising a TimeoutError.",
    )
    db_pool_recycle: int = Field(
        default=1800,
        description="Recycle (close and reopen) connections after this many seconds to avoid stale connections.",
    )
    openai_api_key: str = ""
    openai_base_url: str = "https://api.openai.com/v1"  # Default to OpenAI's endpoint
    openai_model: str = DEFAULT_AI_MODEL  # Default model

    # AI provider abstraction layer
    # Supported values: openai, azure, anthropic, gemini, ollama, openrouter, litellm
    ai_provider: str = "openai"
    # Override model for any provider; falls back to openai_model when not set
    ai_model: Optional[str] = None
    ai_quality_levels: str | None = None
    ai_quality_default_level: str = "standard"

    # Optional distributed upstream admission control.  Zero means unlimited;
    # when enabled, Redis outages fail closed so workers cannot amplify a 429.
    provider_limits_enabled: bool = False
    provider_limits_rpm: int = Field(default=0, ge=0, description="Requests per minute per provider/model/credential.")
    provider_limits_tpm: int = Field(
        default=0, ge=0, description="Estimated input tokens per minute per provider/model/credential."
    )
    provider_limits_pages_per_minute: int = Field(
        default=0, ge=0, description="Document pages per minute for OCR providers."
    )
    provider_limits_concurrency: int = Field(
        default=0, ge=0, description="Concurrent in-flight calls per provider/model/credential."
    )
    provider_limits_lease_seconds: int = Field(default=300, ge=10, le=3600)
    provider_limits_overrides: str = Field(default="", description="JSON provider/model budget overrides.")
    provider_limits_max_retries: int = Field(default=20, ge=3, le=1000)
    # Independent model for document-grounded RAG answers. This remains
    # separate from metadata/OCR model selection and is live-reloadable from
    # the database-backed settings service.
    rag_chat_model: str = "gpt-5-nano"
    # Optional model override for the short retrieval-planning request. When
    # unset, the RAG chat model is reused; this is a small request, not
    # necessarily a smaller model.
    rag_query_planner_model: Optional[str] = None
    rag_research_target_seconds: int = Field(
        default=60,
        ge=15,
        le=300,
        description="Target response time used for adaptive research completion (p90 SLO, not a hard timeout).",
    )
    rag_research_lexical_min_score: float = Field(
        default=0.65,
        ge=0.0,
        le=1.0,
        description="Minimum Meilisearch ranking score for planned research candidates.",
    )
    rag_research_semantic_min_score: float = Field(
        default=0.35,
        ge=0.0,
        le=1.0,
        description="Minimum Qdrant similarity score for semantic research expansion.",
    )
    hybrid_search_mode: Literal["off", "on_request", "always"] = Field(
        default="on_request",
        description=(
            "Search that combines keywords with meaning: off, only when a request asks for it with mode=hybrid, "
            "or always. Every combined search computes one embedding of the query."
        ),
    )
    hybrid_search_semantic_weight: float = Field(
        default=0.45,
        ge=0.0,
        le=1.0,
        description="Share of the meaning in the combined ranking; the rest is the share of the keywords.",
    )
    hybrid_search_recency_weight: float = Field(
        default=0.0,
        ge=0.0,
        le=1.0,
        description="Bonus for recently added documents in the combined ranking. It halves with every year of age.",
    )
    knowledge_research_retention_days: int = Field(
        default=30,
        ge=1,
        le=365,
        description="Days to retain completed, failed, or cancelled document research jobs.",
    )

    # Anthropic Claude settings (used when ai_provider="anthropic")
    anthropic_api_key: Optional[str] = None

    # Google Gemini settings (used when ai_provider="gemini")
    gemini_api_key: Optional[str] = None

    # Ollama local LLM settings (used when ai_provider="ollama")
    ollama_base_url: str = "http://localhost:11434"

    # OpenRouter settings (used when ai_provider="openrouter")
    openrouter_api_key: Optional[str] = None
    openrouter_base_url: str = "https://openrouter.ai/api/v1"

    # Portkey AI gateway settings (used when ai_provider="portkey")
    # See https://portkey.ai for setup instructions
    portkey_api_key: Optional[str] = None
    portkey_virtual_key: Optional[str] = None  # Routes to a specific provider via Portkey vault
    portkey_config: Optional[str] = None  # Portkey Config ID for advanced routing rules
    portkey_base_url: str = "https://api.portkey.ai/v1"

    # Azure OpenAI API version (used when ai_provider="azure")
    azure_openai_api_version: str = "2024-02-01"
    workdir: str = "/workdir"
    workdir_min_free_mb: int = Field(
        default=5120,
        ge=0,
        description=(
            "Minimum free space (MB) on the work directory. Below it, new intake (uploads, watch folders, "
            "IMAP) pauses until space is available; already accepted documents keep processing."
        ),
    )
    debug: bool = False  # Default to False

    # Logging level for the application.  Accepts standard Python level names:
    # DEBUG, INFO, WARNING, ERROR, CRITICAL.  When *debug* is True and
    # *log_level* has not been explicitly set, the effective level is forced to
    # DEBUG so that all ``logger.debug()`` calls produce output.
    log_level: str = Field(
        default="INFO",
        description=(
            "Python logging level for the application root logger.  "
            "Accepts: DEBUG, INFO, WARNING, ERROR, CRITICAL.  "
            "When DEBUG=True and LOG_LEVEL is not explicitly set, "
            "the effective level is automatically lowered to DEBUG."
        ),
    )

    # Log output format.  ``text`` is the human-readable default.
    # ``json`` emits one JSON object per line, ideal for log collectors
    # (Promtail, Fluentd, Filebeat, Datadog agent) and SIEM ingestion.
    log_format: str = Field(
        default="text",
        description=(
            "Log output format: 'text' (human-readable, default) or "
            "'json' (structured JSON lines for SIEM / log aggregation)."
        ),
    )

    # Optional syslog forwarding for application logs (not just audit events).
    # When enabled, a Python SysLogHandler is added to the root logger so that
    # every log message is also sent to the configured syslog receiver.
    log_syslog_enabled: bool = Field(
        default=False,
        description="Forward application logs to a syslog receiver in addition to stdout.",
    )
    log_syslog_host: str = Field(
        default="localhost",
        description="Hostname or IP of the syslog receiver for application logs.",
    )
    log_syslog_port: int = Field(
        default=514,
        description="Port of the syslog receiver for application logs.",
    )
    log_syslog_protocol: str = Field(
        default="udp",
        description="Protocol for syslog transport: 'udp' or 'tcp'.",
    )

    # Making Dropbox optional
    dropbox_enabled: bool = Field(
        default=True,
        description="Enable Dropbox as an upload destination.",
    )
    dropbox_app_key: Optional[str] = None
    dropbox_app_secret: Optional[str] = None
    dropbox_folder: Optional[str] = None
    dropbox_refresh_token: Optional[str] = None
    dropbox_allow_global_credentials_for_integrations: bool = Field(
        default=False,
        description=(
            "When True, users may authorize their personal Dropbox integrations using the global "
            "DROPBOX_APP_KEY / DROPBOX_APP_SECRET credentials configured by the admin, without "
            "needing to create their own Dropbox app. The Dropbox OAuth flow is initiated "
            "server-side so the app secret is never exposed to the browser. "
            "Default: False (each user must supply their own app credentials)."
        ),
    )

    # Making Nextcloud optional
    nextcloud_enabled: bool = Field(
        default=True,
        description="Enable Nextcloud as an upload destination. Set to False to disable uploads even when credentials are configured.",
    )
    nextcloud_upload_url: Optional[str] = None
    nextcloud_username: Optional[str] = None
    nextcloud_password: Optional[str] = None
    nextcloud_folder: Optional[str] = None

    # Making Paperless optional
    paperless_enabled: bool = Field(
        default=True,
        description="Enable Paperless-ngx as an upload destination. Set to False to disable uploads even when credentials are configured.",
    )
    paperless_ngx_api_token: Optional[str] = None
    paperless_host: Optional[str] = None
    paperless_custom_field_absender: Optional[str] = None  # Name of the "absender" custom field in Paperless
    # JSON mapping of metadata field names to Paperless custom field names
    # Example: {"absender": "Sender", "empfaenger": "Recipient",
    #           "language": "Language", "correspondent": "Correspondent"}
    paperless_custom_fields_mapping: Optional[str] = None
    paperless_poll_timeout: int = Field(
        default=300,
        ge=30,
        le=800,
        description=(
            "Seconds to wait for Paperless-ngx to finish consuming an uploaded document before the upload "
            "counts as failed. The wait starts with short checks and backs off to one check every 30 seconds."
        ),
    )
    paperless_upload_timeout_max: int = Field(
        default=900,
        ge=60,
        le=3600,
        description=(
            "Upper limit in seconds for sending one document to Paperless-ngx. The actual read timeout is "
            "60 s plus 2 s per MB of the file, at least HTTP_REQUEST_TIMEOUT and at most this value."
        ),
    )

    # Global Notion destination settings. This is opt-in and single-user-only.
    notion_enabled: bool = Field(
        default=False,
        description="Enable the global Notion destination for single-user deployments only.",
    )
    notion_api_token: Optional[str] = None
    notion_data_source_id: Optional[str] = None
    notion_database_id: Optional[str] = None
    notion_title_property: Optional[str] = None
    notion_attach_pdf: bool = False
    notion_document_url_base: Optional[str] = None

    azure_ai_key: str = ""
    azure_region: str = ""
    azure_endpoint: str = ""
    gotenberg_url: str = "http://gotenberg:3000"

    # ---------------------------------------------------------------------------
    # OCR provider settings
    # ---------------------------------------------------------------------------
    # Comma-separated list of OCR engines to use.
    # Supported values: azure, tesseract, easyocr, mistral, google_docai, aws_textract
    # When multiple engines are listed all are run and results are merged.
    # The packaged image includes Tesseract, so a fresh installation can OCR
    # scans without requiring a paid cloud credential.  Operators may opt into
    # Azure or combine providers explicitly.
    # Example: OCR_PROVIDERS=azure,tesseract
    ocr_providers: str = "tesseract"
    ocr_photo_fallback: bool = Field(
        default=False,
        description=(
            "Read a page again with the local 'rapidocr' engine when it is a phone photo or the text from Tesseract "
            "is unusable. Needs onnxruntime (requirements-local-ai.txt, included in the lite image, "
            "where this is on). Default: false."
        ),
    )
    local_ocr_dir: str | None = Field(
        default=None,
        description=(
            "Directory for the downloaded models of the 'rapidocr' engine (13 MB). Defaults to <workdir>/models/ocr. "
            "Put the files there yourself to run without internet access."
        ),
    )
    scan_cleanup_enabled: bool = True
    scan_cleanup_max_pages: int = 40

    # Put the recognized text into the scanned PDF, so that every stored and
    # delivered copy can be searched and selected outside DocuElevate too.
    # With Tesseract alone, scan clean-up does this in its one OCRmyPDF pass.
    ocr_embed_text_layer: bool = True
    # Allow `docuelevate text-layer --apply` to add the layer to documents processed without it.
    text_layer_backfill_enabled: bool = False

    # Strategy for merging results from multiple OCR providers.
    # - ai_merge  : Ask the AI model to produce the best merged text (default).
    # - longest   : Return the result with the most characters.
    # - primary   : Return only the first provider's result (no merging).
    ocr_merge_strategy: str = "ai_merge"

    # Tesseract OCR settings (used when "tesseract" is in OCR_PROVIDERS)
    tesseract_cmd: Optional[str] = None  # Path to tesseract binary (e.g. /usr/bin/tesseract)
    tesseract_language: str = "eng+deu"  # Tesseract language code(s), e.g. "eng" or "eng+deu"

    # EasyOCR settings (used when "easyocr" is in OCR_PROVIDERS)
    easyocr_languages: str = "en,de"  # Comma-separated language codes, e.g. "en,de,fr"
    easyocr_gpu: bool = False  # Enable GPU acceleration for EasyOCR

    # Mistral OCR settings (used when "mistral" is in OCR_PROVIDERS)
    mistral_api_key: Optional[str] = None
    mistral_ocr_model: str = "mistral-ocr-latest"

    # Google Cloud Document AI settings (used when "google_docai" is in OCR_PROVIDERS)
    # Falls back to google_drive_credentials_json for service account credentials.
    google_docai_credentials_json: Optional[str] = None
    google_docai_project_id: Optional[str] = None
    google_docai_processor_id: Optional[str] = None
    google_docai_location: str = "us"  # Processor location, e.g. "us" or "eu"
    external_hostname: str = "localhost"  # Default to localhost
    public_base_url: Optional[str] = Field(
        default=None,
        description=(
            "The full public base URL of the application, including scheme "
            "(e.g., 'https://docuelevate.example.com'). "
            "When set, this overrides the auto-detected URL for OAuth redirect URIs. "
            "This is required when the application is behind a reverse proxy that does "
            "not forward X-Forwarded-Proto headers correctly."
        ),
    )
    mobile_app_url: Optional[str] = Field(
        default=None,
        description=(
            "Public link to the mobile app (App Store or a public TestFlight link). When set, invitation mails to "
            "members without a login offer the app and bring them in with a one-time code."
        ),
    )
    deployment_label: str = Field(
        default="",
        description=(
            "Optional human-readable deployment suffix, for example 'Preprod' or 'Canary'. "
            "It is displayed during onboarding so users can distinguish installations."
        ),
    )
    default_storage_path: str = Field(
        default="/DocuElevate",
        description=(
            "Default folder suggested for newly configured source and destination integrations. "
            "Set this per deployment, for example to '/DocuElevate Preprod'."
        ),
    )

    # ---------------------------------------------------------------------------
    # Document Translation Settings
    # ---------------------------------------------------------------------------
    # Default target language for automatic document translation (ISO 639-1 code).
    # After OCR / metadata extraction, if the detected document language differs
    # from this value the system translates the extracted text into this language
    # and stores it alongside the original.  Other language translations are
    # generated on the fly via the AI provider and are NOT persisted.
    # Per-user overrides are stored in UserProfile.default_document_language.
    default_document_language: str = Field(
        default="en",
        description=(
            "ISO 639-1 language code for the default translation target "
            "(e.g. 'en', 'de', 'fr'). Documents whose detected language "
            "differs are automatically translated into this language after "
            "processing. Default: 'en' (English)."
        ),
    )

    auto_translate_enabled: bool = Field(
        default=False,
        description=(
            "Automatically translate processed documents into the default document "
            "language. Disable to save AI calls; on-demand translation via the API/UI "
            "keeps working. Env: AUTO_TRANSLATE_ENABLED. Default: False."
        ),
    )

    auto_translate_max_chars: int = Field(
        default=400_000,
        ge=0,
        description=(
            "Longest document text, in characters, that is translated automatically. Longer documents are "
            "skipped to limit AI cost. 0 means no limit. Env: AUTO_TRANSLATE_MAX_CHARS. Default: 400000."
        ),
    )

    # Authentication settings
    auth_enabled: bool = True  # Default to enabled
    admin_username: Optional[str] = None
    admin_password: Optional[str] = None
    session_secret: Optional[str] = None
    session_secret_previous: Optional[str] = Field(
        default=None,
        description=(
            "Temporary previous SESSION_SECRET used only during an operator-managed "
            "database encryption-key rotation. Remove it after all encrypted rows have "
            "been re-encrypted and verified with the current SESSION_SECRET."
        ),
    )
    session_lifetime_days: int = Field(
        default=30,
        description=(
            "Session lifetime in days.  Common values: 30, 60, 90.  "
            "Determines how long a user stays logged in before being required to re-authenticate.  "
            "Applies to both browser sessions and the session cookie max_age."
        ),
    )
    session_lifetime_custom_days: int | None = Field(
        default=None,
        description=(
            "Override session_lifetime_days with a custom value.  "
            "When set, this takes precedence over session_lifetime_days.  "
            "Useful for admin-configured non-standard durations."
        ),
    )
    qr_login_enabled: bool = Field(
        default=True,
        description="Enable QR code-based login for mobile device authentication (default: True).",
    )
    qr_login_challenge_ttl_seconds: int = Field(
        default=120,
        description="Time-to-live in seconds for QR login challenges (default: 2 minutes).",
    )
    admin_group_name: str = "admin"
    admin_requires_sso: bool = Field(
        default=False,
        description=(
            "Give admin rights only to people who signed in through the OpenID Connect provider. Passwords, "
            "passkeys and social logins still work for normal use. `docuelevate emergency-login` stays as the way in "
            "while the provider is down."
        ),
    )

    # Multi-user settings
    multi_user_enabled: bool = Field(
        default=False,
        description=(
            "Enable multi-user mode with individual document spaces per user. "
            "When enabled, each authenticated user sees only their own documents, "
            "uploads, and search results. Shared settings (AI, OCR) remain global. "
            "Requires auth_enabled=True. Default: False (auth-free compatibility fallback)."
        ),
    )
    strict_user_destination_routing: bool = Field(
        default=False,
        description=(
            "Route owned documents only to the owner's active destinations. "
            "When enabled, destination lookup failures and missing personal destinations "
            "are retried instead of falling back to global destinations. Default: False "
            "for backward-compatible rollout."
        ),
    )
    default_daily_upload_limit: int = Field(
        default=0,
        description=(
            "Default maximum number of document uploads allowed per user per day "
            "in multi-user mode. Set to 0 for unlimited. "
            "Individual user limits can override this default. Default: 0 (unlimited)."
        ),
    )
    unowned_docs_visible_to_all: bool = Field(
        default=False,
        description=(
            "Include unclaimed documents in discovery within the user's Tribes. "
            "This setting never grants access across Tribes. Members can already view "
            "non-private documents in their own Tribes. Default: False."
        ),
    )
    default_owner_id: Optional[str] = Field(
        default=None,
        description=(
            "When set, automatically assigns this owner ID to newly ingested documents that would "
            "otherwise have no owner (e.g. documents from IMAP, API without session, or legacy imports). "
            "Use the admin /api/files/assign-owner endpoint to bulk-assign existing unclaimed documents. "
            "Default: None (documents remain unowned until claimed)."
        ),
    )

    tribe_billing_enabled: bool = Field(
        default=False,
        description=(
            "Packages per Tribe: plan, seats and document limit belong to the Tribe instead of the single account, "
            "and new accounts start with a trial. Tribes without a package and their members are not affected. "
            "Needs multi-user mode; has no effect in home mode. Default: False."
        ),
    )
    referral_program_enabled: bool = Field(
        default=False,
        description=(
            "Recommend DocuElevate: people get a link of their own, and when somebody who signed up through it pays, "
            "the Tribe of the person who recommended gets one month free. Needs TRIBE_BILLING_ENABLED. Default: False."
        ),
    )
    usage_ai_prices: str | None = Field(
        default=None,
        description=(
            "Price table for the cost estimate per Tribe: JSON object with EUR per million tokens per model, e.g. "
            '{"gpt-6-luna": {"input": 0.1, "output": 0.4}}. Use the model names as they are configured here. '
            "A model without an entry counts as unknown, not as free."
        ),
    )
    usage_ocr_prices: str | None = Field(
        default=None,
        description=(
            "Price table for cloud OCR in the cost estimate per Tribe: JSON object with EUR per 1,000 pages per "
            'provider, e.g. {"azure": 1.4}. A provider without an entry counts as unknown. Local engines cost nothing.'
        ),
    )
    usage_vat_percent: float = Field(
        default=19.0,
        ge=0,
        description=(
            "VAT in percent that the plan prices contain. The usage page subtracts it before it compares revenue "
            "and cost. 0 when the prices contain none. Default: 19."
        ),
    )
    fair_use_months: int = Field(
        default=3,
        ge=3,
        le=6,
        description=(
            "Months (3 to 6) over which the documents of a Tribe are averaged for the fair-use check, "
            "so a single busy month never counts as overuse. Default: 3."
        ),
    )

    subscription_overage_percent: int = Field(
        default=20,
        ge=0,
        le=200,
        description=(
            "Soft-limit overage buffer in percent (0–200). The announced monthly quota is "
            "increased by this percentage for actual enforcement. E.g. 20 means a 150-doc/month "
            "plan enforces at 180 docs (150 × 1.20). Set 0 to enforce exactly at the announced "
            "limit. Per-plan overage_percent (set in Plan Designer) overrides this global default. "
            "Default: 20."
        ),
    )

    # Authentik / Generic OIDC
    authentik_client_id: Optional[str] = None
    authentik_client_secret: Optional[str] = None
    authentik_config_url: Optional[str] = None
    oauth_provider_name: Optional[str] = None  # Name to display for the OAuth provider
    sso_auto_login: bool = Field(
        default=False,
        description=(
            "Automatically redirect to SSO login when authentication is required. "
            "When enabled, users are sent directly to the SSO provider instead of "
            "seeing the login page. Only effective when OIDC is configured."
        ),
    )

    # Keycloak SSO
    social_auth_keycloak_enabled: bool = False
    social_auth_keycloak_client_id: Optional[str] = None
    social_auth_keycloak_client_secret: Optional[str] = None
    social_auth_keycloak_server_url: Optional[str] = None
    social_auth_keycloak_realm: Optional[str] = None

    # Generic OAuth2 SSO
    social_auth_generic_oauth2_enabled: bool = False
    social_auth_generic_oauth2_client_id: Optional[str] = None
    social_auth_generic_oauth2_client_secret: Optional[str] = None
    social_auth_generic_oauth2_authorize_url: Optional[str] = None
    social_auth_generic_oauth2_token_url: Optional[str] = None
    social_auth_generic_oauth2_userinfo_url: Optional[str] = None
    social_auth_generic_oauth2_scope: str = "openid profile email"
    social_auth_generic_oauth2_name: str = "OAuth2"

    # SAML2 SSO
    social_auth_saml2_enabled: bool = False
    social_auth_saml2_entity_id: Optional[str] = None
    social_auth_saml2_sso_url: Optional[str] = None
    social_auth_saml2_certificate: Optional[str] = None
    social_auth_saml2_name: str = "SAML2"

    # Social Login Providers
    # Google OAuth2
    social_auth_google_enabled: bool = False
    social_auth_google_client_id: Optional[str] = None
    social_auth_google_client_secret: Optional[str] = None
    social_auth_google_use_global_credentials: bool = Field(
        default=False,
        description=(
            "When True, Google social login uses the global GOOGLE_DRIVE_CLIENT_ID / "
            "GOOGLE_DRIVE_CLIENT_SECRET credentials (the Google Drive OAuth integration credentials) "
            "instead of requiring separate SOCIAL_AUTH_GOOGLE_CLIENT_ID / "
            "SOCIAL_AUTH_GOOGLE_CLIENT_SECRET values. "
            "Requires SOCIAL_AUTH_GOOGLE_ENABLED=True and the global Google Drive OAuth credentials to be set. "
            "Default: False."
        ),
    )

    # Microsoft OAuth2 (Azure AD / Microsoft Entra ID)
    social_auth_microsoft_enabled: bool = False
    social_auth_microsoft_client_id: Optional[str] = None
    social_auth_microsoft_client_secret: Optional[str] = None
    social_auth_microsoft_tenant: str = Field(
        default="common",
        description=(
            "Azure AD tenant ID or one of 'common', 'organizations', 'consumers'. "
            "Use 'common' to allow any Microsoft account and any Azure AD org. "
            "Use a specific tenant ID (GUID) to restrict to a single organization. "
            "Default: common."
        ),
    )
    social_auth_microsoft_use_global_credentials: bool = Field(
        default=False,
        description=(
            "When True, Microsoft social login uses the global ONEDRIVE_CLIENT_ID / "
            "ONEDRIVE_CLIENT_SECRET credentials (the OneDrive integration credentials) "
            "instead of requiring separate SOCIAL_AUTH_MICROSOFT_CLIENT_ID / "
            "SOCIAL_AUTH_MICROSOFT_CLIENT_SECRET values. "
            "Requires SOCIAL_AUTH_MICROSOFT_ENABLED=True and the global OneDrive credentials to be set. "
            "Default: False."
        ),
    )

    # Apple Sign-In
    social_auth_apple_enabled: bool = False
    social_auth_apple_client_id: Optional[str] = None
    social_auth_apple_team_id: Optional[str] = None
    social_auth_apple_key_id: Optional[str] = None
    social_auth_apple_private_key: Optional[str] = None

    # Dropbox OAuth2
    social_auth_dropbox_enabled: bool = False
    social_auth_dropbox_client_id: Optional[str] = None
    social_auth_dropbox_client_secret: Optional[str] = None
    social_auth_dropbox_use_global_credentials: bool = Field(
        default=False,
        description=(
            "When True, Dropbox social login uses the global DROPBOX_APP_KEY / DROPBOX_APP_SECRET "
            "credentials (the storage integration credentials) instead of requiring separate "
            "SOCIAL_AUTH_DROPBOX_CLIENT_ID / SOCIAL_AUTH_DROPBOX_CLIENT_SECRET values. "
            "Requires SOCIAL_AUTH_DROPBOX_ENABLED=True and the global Dropbox app credentials to be set. "
            "Default: False."
        ),
    )

    # GitHub OAuth2
    social_auth_github_enabled: bool = False
    social_auth_github_client_id: Optional[str] = None
    social_auth_github_client_secret: Optional[str] = None

    # Local user signup
    allow_local_signup: bool = Field(
        default=False,
        description=(
            "Allow users to self-register with email and password. "
            "Has no effect unless MULTI_USER_ENABLED is also True. "
            "Requires SMTP to be configured so verification emails can be sent. "
            "Default: False (registration disabled — admin creates users manually)."
        ),
    )
    allow_social_signup: bool = Field(
        default=True,
        description=(
            "Create an account for people who sign in with Google, Microsoft, Apple or another provider for the "
            "first time. Off: only existing accounts, connected sign-ins and invited people get in. "
            "Sign-in through Authentik/OIDC is not affected. Default: True."
        ),
    )
    signup_invite_codes: Optional[str] = Field(
        default=None,
        description=(
            "Comma-separated invitation codes. When set, a new account needs one of them, with a password or with a "
            "provider such as Google. People with an open Tribe invitation need none. Default: empty (no code)."
        ),
    )

    # Stripe billing
    stripe_secret_key: Optional[str] = None
    stripe_publishable_key: Optional[str] = None
    stripe_webhook_secret: Optional[str] = None
    stripe_success_url: Optional[str] = None  # e.g. https://app.example.com/billing/success
    stripe_cancel_url: Optional[str] = None  # e.g. https://app.example.com/pricing

    # ---------------------------------------------------------------------------
    # Watch Folder Ingestion
    # ---------------------------------------------------------------------------
    # Local filesystem watch folders (comma-separated list of absolute paths).
    # DocuElevate will poll each path for new files and automatically ingest them.
    # Works with any mounted path, including SMB/CIFS (via system mount), NFS, etc.
    # Example: /watchfolders/scanner,/mnt/shared/inbox
    watch_folders: Optional[str] = Field(
        default=None,
        description=(
            "Comma-separated list of local filesystem paths (absolute) that DocuElevate will "
            "poll for new files to ingest. Each file found is enqueued for document processing. "
            "Works with any mounted path including SMB/CIFS (mounted via system) and NFS. "
            "Example: /watchfolders/scanner,/mnt/shared/inbox"
        ),
    )
    watch_folder_poll_interval: int = Field(
        default=1,
        description=("Poll interval in minutes for local watch folder scanning. Default: 1 minute."),
    )
    watch_folder_delete_after_process: bool = Field(
        default=False,
        description=(
            "Delete files from local watch folders after they have been successfully enqueued "
            "for processing. When False (default), files are left in place and tracked via a "
            "cache file to avoid re-ingesting them."
        ),
    )

    # FTP Ingest / Watch Folder
    # Uses the existing FTP credentials (ftp_host, ftp_username, ftp_password) to poll
    # a source folder on the FTP server for new files to ingest.
    ftp_ingest_folder: Optional[str] = Field(
        default=None,
        description=(
            "FTP folder path to monitor for new files to ingest. "
            "Uses the existing FTP connection settings (FTP_HOST, FTP_USERNAME, FTP_PASSWORD). "
            "When set, DocuElevate will periodically poll this folder and download new files for processing."
        ),
    )
    ftp_ingest_enabled: bool = Field(
        default=False,
        description="Enable FTP watch folder ingestion. Requires FTP_INGEST_FOLDER and FTP connection settings.",
    )
    ftp_ingest_delete_after_process: bool = Field(
        default=False,
        description=(
            "Delete files from the FTP ingest folder after they have been successfully downloaded "
            "and enqueued for processing. Default: False (files are left in place)."
        ),
    )

    # SFTP Ingest / Watch Folder
    # Uses the existing SFTP credentials (sftp_host, sftp_username, sftp_password/sftp_private_key)
    # to poll a source folder on the SFTP server for new files to ingest.
    sftp_ingest_folder: Optional[str] = Field(
        default=None,
        description=(
            "SFTP folder path to monitor for new files to ingest. "
            "Uses the existing SFTP connection settings (SFTP_HOST, SFTP_USERNAME, SFTP_PASSWORD/SFTP_PRIVATE_KEY). "
            "When set, DocuElevate will periodically poll this folder and download new files for processing."
        ),
    )
    sftp_ingest_enabled: bool = Field(
        default=False,
        description="Enable SFTP watch folder ingestion. Requires SFTP_INGEST_FOLDER and SFTP connection settings.",
    )
    sftp_ingest_delete_after_process: bool = Field(
        default=False,
        description=(
            "Delete files from the SFTP ingest folder after they have been successfully downloaded "
            "and enqueued for processing. Default: False (files are left in place)."
        ),
    )

    # ---------------------------------------------------------------------------
    # Cloud Provider Watch Folders
    # ---------------------------------------------------------------------------
    # Each cloud provider has three settings:
    #   <provider>_ingest_enabled  — enable the watch-folder for this provider
    #   <provider>_ingest_folder   — the remote path / folder ID to poll
    #   <provider>_ingest_delete_after_process — delete from cloud after download

    # Dropbox ingest — reuses existing Dropbox OAuth credentials
    dropbox_ingest_enabled: bool = Field(
        default=False,
        description="Enable Dropbox watch folder ingestion. Requires Dropbox OAuth credentials.",
    )
    dropbox_ingest_folder: Optional[str] = Field(
        default=None,
        description=(
            "Dropbox folder path to poll for new files to ingest (e.g. /Inbox/Scanner). "
            "Uses the existing Dropbox OAuth credentials."
        ),
    )
    dropbox_ingest_delete_after_process: bool = Field(
        default=False,
        description="Delete files from Dropbox ingest folder after download and enqueue.",
    )

    # Google Drive ingest — reuses existing Google Drive credentials
    google_drive_ingest_enabled: bool = Field(
        default=False,
        description="Enable Google Drive watch folder ingestion. Requires Google Drive credentials.",
    )
    google_drive_ingest_folder_id: Optional[str] = Field(
        default=None,
        description=(
            "Google Drive folder ID to poll for new files to ingest. "
            "Uses the existing Google Drive service-account or OAuth credentials."
        ),
    )
    google_drive_ingest_delete_after_process: bool = Field(
        default=False,
        description="Delete files from Google Drive ingest folder after download and enqueue.",
    )

    # OneDrive ingest — reuses existing OneDrive MSAL credentials
    onedrive_ingest_enabled: bool = Field(
        default=False,
        description="Enable OneDrive watch folder ingestion. Requires OneDrive MSAL credentials.",
    )
    onedrive_ingest_folder_path: Optional[str] = Field(
        default=None,
        description=(
            "OneDrive folder path to poll for new files to ingest (e.g. /Inbox/Scanner). "
            "Uses the existing OneDrive client credentials."
        ),
    )
    onedrive_ingest_delete_after_process: bool = Field(
        default=False,
        description="Delete files from OneDrive ingest folder after download and enqueue.",
    )

    # Nextcloud ingest — reuses existing Nextcloud WebDAV credentials
    nextcloud_ingest_enabled: bool = Field(
        default=False,
        description="Enable Nextcloud watch folder ingestion. Requires Nextcloud WebDAV credentials.",
    )
    nextcloud_ingest_folder: Optional[str] = Field(
        default=None,
        description=(
            "Nextcloud folder path to poll for new files to ingest (e.g. /Scans/Inbox). "
            "Uses the existing Nextcloud upload URL and credentials."
        ),
    )
    nextcloud_ingest_delete_after_process: bool = Field(
        default=False,
        description="Delete files from Nextcloud ingest folder after download and enqueue.",
    )

    # S3 ingest — reuses existing AWS/S3 credentials
    s3_ingest_enabled: bool = Field(
        default=False,
        description="Enable Amazon S3 watch folder (prefix) ingestion. Requires S3 credentials.",
    )
    s3_ingest_prefix: Optional[str] = Field(
        default=None,
        description=(
            "S3 key prefix to poll for new objects to ingest (e.g. inbox/scanner/). "
            "Uses the existing S3 bucket and AWS credentials."
        ),
    )
    s3_ingest_delete_after_process: bool = Field(
        default=False,
        description="Delete objects from S3 ingest prefix after download and enqueue.",
    )

    # WebDAV ingest — reuses existing WebDAV credentials
    webdav_ingest_enabled: bool = Field(
        default=False,
        description="Enable WebDAV watch folder ingestion. Requires WebDAV URL and credentials.",
    )
    webdav_ingest_folder: Optional[str] = Field(
        default=None,
        description=(
            "WebDAV folder path to poll for new files to ingest (e.g. /remote.php/webdav/Inbox). "
            "Uses the existing WebDAV URL and credentials."
        ),
    )
    webdav_ingest_delete_after_process: bool = Field(
        default=False,
        description="Delete files from WebDAV ingest folder after download and enqueue.",
    )

    # IMAP 1
    imap1_host: Optional[str] = None
    imap1_port: Optional[int] = 993
    imap1_username: Optional[str] = None
    imap1_password: Optional[str] = None
    imap1_ssl: bool = True
    imap1_poll_interval_minutes: int = 5
    imap1_delete_after_process: bool = False

    # IMAP 2
    imap2_host: Optional[str] = None
    imap2_port: Optional[int] = 993
    imap2_username: Optional[str] = None
    imap2_password: Optional[str] = None
    imap2_ssl: bool = True
    imap2_poll_interval_minutes: int = 10
    imap2_delete_after_process: bool = False

    # Lane-separated IMAP pipeline. Disabled by default for additive rollout.
    imap_pipeline_enabled: bool = False
    imap_pipeline_metadata_batch_size: int = Field(default=750, ge=50, le=5000)
    imap_pipeline_download_batch_size: int = Field(default=25, ge=1, le=100)
    imap_pipeline_download_workers: int = Field(default=5, ge=1, le=8)
    imap_pipeline_backlog_active_batches: int = Field(default=4, ge=1, le=8)
    imap_pipeline_connection_ttl_seconds: int = Field(default=900, ge=60, le=7200)
    imap_pipeline_connection_idle_seconds: int = Field(default=300, ge=30, le=3600)
    imap_pipeline_lease_seconds: int = Field(default=900, ge=300, le=7200)
    imap_pipeline_target_scan_per_hour: int = Field(default=7200, ge=6000)

    # Google Drive settings
    google_drive_enabled: bool = Field(
        default=True,
        description="Enable Google Drive as an upload destination. Set to False to disable uploads even when credentials are configured.",
    )
    google_drive_credentials_json: Optional[str] = ""
    google_drive_folder_id: Optional[str] = ""
    google_drive_delegate_to: Optional[str] = ""  # Optional delegated user email

    # Google Drive OAuth settings
    google_drive_use_oauth: bool = False  # Default to service account method
    google_drive_client_id: Optional[str] = ""
    google_drive_client_secret: Optional[str] = ""
    google_drive_refresh_token: Optional[str] = ""

    # WebDAV settings
    webdav_enabled: bool = Field(
        default=True,
        description="Enable WebDAV as an upload destination. Set to False to disable uploads even when credentials are configured.",
    )
    webdav_url: Optional[str] = None
    webdav_username: Optional[str] = None
    webdav_password: Optional[str] = None
    webdav_folder: Optional[str] = None
    webdav_verify_ssl: bool = True

    # FTP settings
    ftp_enabled: bool = Field(
        default=True,
        description="Enable FTP as an upload destination. Set to False to disable uploads even when credentials are configured.",
    )
    ftp_host: Optional[str] = None
    ftp_port: Optional[int] = 21
    ftp_username: Optional[str] = None
    ftp_password: Optional[str] = None
    ftp_folder: Optional[str] = None
    ftp_use_tls: bool = True  # Default to attempting TLS connection first
    ftp_allow_plaintext: bool = True  # Default to allowing plaintext fallback

    # SFTP settings
    sftp_enabled: bool = Field(
        default=True,
        description="Enable SFTP as an upload destination. Set to False to disable uploads even when credentials are configured.",
    )
    sftp_host: Optional[str] = None
    sftp_port: Optional[int] = 22
    sftp_username: Optional[str] = None
    sftp_password: Optional[str] = None
    sftp_folder: Optional[str] = None
    sftp_private_key: Optional[str] = None
    sftp_private_key_passphrase: Optional[str] = None
    sftp_known_hosts_file: Optional[str] = None
    # Security: Host key verification is enabled by default for security
    # In development/testing, set to True to disable verification (not recommended)
    sftp_disable_host_key_verification: bool = False  # Default enforces host key verification

    # Email settings (shared SMTP – used for password reset, verification emails, etc.)
    email_host: Optional[str] = None
    email_port: Optional[int] = 587
    email_username: Optional[str] = None
    email_password: Optional[str] = None
    email_use_tls: bool = True
    email_sender: Optional[str] = None  # From address, defaults to email_username if not set
    email_default_recipient: Optional[str] = None

    # Email destination settings (dedicated SMTP for document delivery – decoupled from shared email above)
    dest_email_enabled: bool = Field(
        default=True,
        description="Enable Email as an upload destination. Set to False to disable document delivery via email even when credentials are configured.",
    )
    dest_email_host: Optional[str] = None
    dest_email_port: Optional[int] = 587
    dest_email_username: Optional[str] = None
    dest_email_password: Optional[str] = None
    dest_email_use_tls: bool = True
    dest_email_sender: Optional[str] = None  # From address for delivered documents
    dest_email_default_recipient: Optional[str] = None  # Fallback recipient for document delivery

    # OneDrive settings
    onedrive_enabled: bool = Field(
        default=True,
        description="Enable OneDrive as an upload destination. Set to False to disable uploads even when credentials are configured.",
    )
    onedrive_client_id: Optional[str] = None
    onedrive_client_secret: Optional[str] = None
    onedrive_tenant_id: Optional[str] = "common"  # Default to "common" for personal accounts
    onedrive_refresh_token: Optional[str] = None  # Required for personal accounts
    onedrive_folder_path: Optional[str] = None

    # Box: the app people sign in with to connect their own Box account
    box_client_id: Optional[str] = None
    box_client_secret: Optional[str] = None

    # SharePoint settings
    sharepoint_client_id: Optional[str] = None
    sharepoint_client_secret: Optional[str] = None
    sharepoint_tenant_id: Optional[str] = "common"
    sharepoint_refresh_token: Optional[str] = None
    sharepoint_site_url: Optional[str] = None  # e.g. https://tenant.sharepoint.com/sites/sitename
    sharepoint_document_library: Optional[str] = "Documents"  # Document library name
    sharepoint_folder_path: Optional[str] = None  # Subfolder inside the library

    # AWS S3 settings
    s3_enabled: bool = Field(
        default=True,
        description="Enable Amazon S3 as an upload destination. Set to False to disable uploads even when credentials are configured.",
    )
    aws_access_key_id: Optional[str] = None
    aws_secret_access_key: Optional[str] = None
    aws_region: Optional[str] = "us-east-1"  # Default region
    s3_bucket_name: Optional[str] = None
    s3_folder_prefix: Optional[str] = ""  # Optional folder prefix (e.g. "uploads/")
    s3_storage_class: Optional[str] = "STANDARD"  # Default storage class
    s3_acl: Optional[str] = "private"  # Default ACL

    # Optional secondary S3-compatible destination (disabled by default)
    s3_secondary_enabled: bool = False
    s3_secondary_endpoint: Optional[str] = None
    s3_secondary_access_key: Optional[str] = None
    s3_secondary_secret_key: Optional[str] = None
    s3_secondary_region: Optional[str] = "us-east-1"
    s3_secondary_bucket: Optional[str] = None
    s3_secondary_prefix: Optional[str] = ""
    s3_secondary_storage_class: Optional[str] = "STANDARD"
    s3_secondary_acl: Optional[str] = None

    # iCloud Drive settings
    icloud_enabled: bool = Field(
        default=True,
        description="Enable iCloud Drive as an upload destination. Set to False to disable uploads even when credentials are configured.",
    )
    icloud_username: Optional[str] = None  # Apple ID email address
    icloud_password: Optional[str] = None  # App-specific password (required for 2FA accounts)
    icloud_folder: Optional[str] = None  # Target folder path in iCloud Drive (e.g. "Documents/Uploads")
    icloud_cookie_directory: Optional[str] = None  # Directory for session cookies (default: ~/.pyicloud)

    # Uptime Kuma settings
    uptime_kuma_url: Optional[str] = None
    uptime_kuma_ping_interval: int = 5  # Default ping interval in minutes

    # Meilisearch settings (full-text search engine)
    # Default uses the Docker Compose / K8s service name so container-to-container
    # networking works without any extra configuration.  Override to
    # "http://localhost:7700" only when running the API process outside of Docker.
    meilisearch_url: str = "http://meilisearch:7700"
    meilisearch_api_key: Optional[str] = None  # Master or API key (optional for local dev)
    meilisearch_index_name: str = "documents"
    enable_search: bool = True  # Enable Meilisearch full-text search integration
    demo_mode: bool = False  # Public demo instance: throwaway accounts, replayed sample stacks (#1534)
    meilisearch_deletion_mode: Literal["managed", "never_used"] = Field(
        default="managed",
        description="Account deletion index contract. Use never_used only with an operator attestation that no historical data exists.",
    )

    # HTTP request settings
    http_request_timeout: int = 120  # Default timeout for HTTP requests in seconds (handles large file operations)

    # Feature flags
    allow_file_delete: bool = True  # Default to allowing file deletion from database
    metadata_learn_from_corrections: bool = Field(
        default=False,
        description=(
            "Show a user's most recent corrections of AI metadata (title, sender, type, tags, date) for the same "
            "sender to the AI as examples when a later document of that user mentions that sender. Corrections are "
            "stored and counted for the user either way (#1932). "
            "Off by default because it changes what the AI is asked (#1709)."
        ),
    )
    metadata_prefer_existing_names: bool = Field(
        default=False,
        description=(
            "Offer the owner's existing correspondents, document types and tags to the AI and reuse matching "
            "spellings, including names from the document's Paperless destination (#1735)."
        ),
    )
    project_suggestions_enabled: bool = Field(
        default=True,
        description=(
            "Look for addresses in each person's documents once a week and suggest them as projects (#1564). "
            "No AI is used, and a project only exists after the person confirms it."
        ),
    )
    matters_backfill_enabled: bool = Field(
        default=False,
        description=(
            "Allow `docuelevate matters-link --apply` to link older letters that share a number into matters (#1936). "
            "Reads stored text only and uses no AI. The trial run without --apply always works."
        ),
    )
    paid_invoices_backfill_enabled: bool = Field(
        default=False,
        description=(
            "Allow `docuelevate payments-close --apply` to close the payment reminders of invoices whose payment was "
            "linked before links did that themselves (#1970). Uses no AI. The trial run without --apply always works."
        ),
    )
    matters_ai_enabled: bool = Field(
        default=False,
        description=(
            "Let the AI say whether two letters belong together when DocuElevate has to ask, with its reason (#1936). "
            "Up to three small calls per question; the person still decides."
        ),
    )
    security_alerts_enabled: bool = Field(
        default=False,
        description=(
            "Warn at once about unusual sign-ins (new device, new country, administrator account, many attempts), new "
            "administrators, changed security settings and opened database backups."
        ),
    )
    security_alert_failed_logins: int = Field(
        default=5,
        ge=3,
        le=100,
        description="Warn from this number of failed sign-ins to one account within 15 minutes on.",
    )
    duplicate_check_enabled: bool = Field(
        default=False,
        description=(
            "Compare every new document with the archive before it is filed. If the same content is there already, "
            "although the file is a different one (scanned twice, photographed), the document waits for an answer. "
            "Uses no AI."
        ),
    )
    duplicate_check_percent: int = Field(
        default=80,
        ge=50,
        le=99,
        description="Ask about a new document from this certainty on that it is in the archive already, in percent.",
    )
    paper_keep_hint_enabled: bool = Field(
        default=False,
        description=(
            "Say at a letter whether its paper has to be kept, and until when at least. Only rules with a source, no "
            "AI. For a few everyday papers with a qualified time stamp it says that the file is enough."
        ),
    )
    contract_review_ai_enabled: bool = Field(
        default=False,
        description=(
            "Let the AI find the running contracts in the letters of a person: on a click for all letters, then every "
            "night for the senders of new ones. It sees title, sender, kind, date, number, amounts and description, "
            "never the text of a letter."
        ),
    )
    tax_review_ai_enabled: bool = Field(
        default=False,
        description=(
            "After every ten answers about tax entries, let the AI look at the open suggestions of that year again, "
            "with the answers as examples. One small call per 25 open letters; the person still decides."
        ),
    )
    assignment_rules_ai_enabled: bool = Field(
        default=False,
        description=(
            "Let the AI turn a sentence about whom letters concern into a rule, after a click. One small call per click "
            "at the default quality level; the person checks the rule before it is stored, and letters are compared "
            "with it without AI."
        ),
    )
    deadline_rules_enabled: bool = Field(
        default=False,
        description=(
            "Count the deadline to object to a German tax assessment by the rules of the law and show each step, "
            "instead of taking the date the AI worked out. Other deadlines that start with the delivery of a letter "
            "then stay without a date."
        ),
    )
    reply_ai_enabled: bool = Field(
        default=False,
        description=(
            "Let the AI write a free reply from the letter and the person's notes, or a letter from notes alone, or "
            "read which documents a letter asks for, after a click. "
            "One call per click at the default quality level. Cancellations and objections never use AI."
        ),
    )
    letter_details_ai_enabled: bool = Field(
        default=False,
        description=(
            "Let the AI read the terms of a contract or the items of a utility statement out of a letter, after a "
            "click. At most three calls per click at the default quality level."
        ),
    )
    project_ai_enabled: bool = Field(
        default=False,
        description=(
            "Ask the AI which project a new document belongs to when similar documents give a hint but no clear "
            "answer (#1564). One small call per such document; the answer is only a suggestion."
        ),
    )
    mcp_remote_enabled: bool = Field(
        default=False,
        description=(
            "Let users connect assistants such as Claude or ChatGPT over the internet: serves the read-only MCP "
            "endpoint /mcp with OAuth sign-in and a consent page (#1560). Needs AUTH_ENABLED and a public HTTPS "
            "address (PUBLIC_BASE_URL)."
        ),
    )
    google_address_validation_api_key: str | None = Field(
        default=None,
        description=(
            "Key for the Google Address Validation API. DocuElevate then checks the address of a letter before it is "
            "paid for. Empty: nothing is checked."
        ),
    )
    address_check_monthly_limit: int = Field(
        default=4500,
        ge=0,
        description="At most this many address checks a month on the whole instance. 0 switches them off.",
    )
    fints_product_id: str | None = Field(
        default=None,
        description=(
            "Product registration number of the Deutsche Kreditwirtschaft for reading bank accounts over FinTS "
            "(#1633). Empty: the feature is off and hidden. Treat it as a secret and never publish it."
        ),
    )
    fints_bank_list_path: str | None = Field(
        default=None,
        description=(
            "Path to the FinTS bank list (CSV) that registered manufacturers get by mail. With it users only enter "
            "a bank code. Without it a short built-in list is used and other banks need their server address."
        ),
    )
    bank_pin_storage_allowed: bool = Field(
        default=True,
        description=(
            "Let users choose, per bank, that their online banking PIN is kept encrypted, so that they do not type it "
            "for every FinTS fetch (#1633). Nobody's PIN is kept unless they ask for it. Off: nobody can choose it, "
            "and PINs that were kept are no longer used and are deleted."
        ),
    )
    enable_banking_enabled: bool = Field(
        default=False,
        description=(
            "Let users read their bank accounts through the account data service Enable Banking (#1633), with their "
            "own access or that of the operator. The transactions then pass through that company."
        ),
    )
    enable_banking_application_id: str | None = Field(
        default=None,
        description="Application id of the operator's Enable Banking access. Empty: every user brings their own.",
    )
    enable_banking_private_key: str | None = Field(
        default=None,
        description="Private key (PEM) of the operator's Enable Banking access. Treat it as a secret.",
    )
    scan_app_intake_enabled: bool = Field(
        default=True,
        description=(
            "Take in documents from scan apps and scanners (#1737): a WebDAV inbox at /dav and an interface at "
            "/paperless that apps for Paperless-ngx can upload to. Each user creates upload-only passwords under "
            "/account/scan-apps."
        ),
    )
    sftp_intake_enabled: bool = Field(
        default=False,
        description=(
            "Offer the built-in SFTP intake service (#1707). Each user creates an upload-only login under "
            "/account/sftp; scanners upload there and the files become that user's documents. The server itself runs "
            "as a separate process: python -m app.sftp_intake."
        ),
    )
    sftp_intake_port: int = Field(default=2222, ge=1, le=65535, description="Port the SFTP intake service listens on.")
    sftp_intake_bind: str = Field(
        default="0.0.0.0",  # noqa: S104  # nosec B104 - a network service; the operator restricts access
        description="Address the SFTP intake service binds to.",
    )
    sftp_intake_public_host: str | None = Field(
        default=None,
        description="Host name shown to users for SFTP intake. Defaults to the host of PUBLIC_BASE_URL.",
    )
    sftp_intake_public_port: int | None = Field(
        default=None,
        ge=1,
        le=65535,
        description="Port shown to users when it differs from SFTP_INTAKE_PORT (for example behind a load balancer).",
    )
    sftp_intake_spool_dir: str | None = Field(
        default=None,
        description="Folder shared by the SFTP service and the workers for finished uploads. Default: WORKDIR/sftp-intake.",
    )
    sftp_intake_host_key_path: str | None = Field(
        default=None,
        description="Private host key of the SFTP service; created on first start. Default: WORKDIR/sftp-intake-host-key.",
    )
    sftp_intake_max_file_mb: int = Field(
        default=500, ge=1, description="Largest file one SFTP upload may write, in MB. Bigger uploads are cut off."
    )
    inbound_mail_address_pattern: str | None = Field(
        default=None,
        description=(
            "Form of the mail addresses users can choose for their documents (#1557), with {name} for their part, "
            "for example {name}@inbox.example.com or 0123abcd+{name}@inbound.postmarkapp.com."
        ),
    )
    inbound_mail_secret: str | None = Field(
        default=None,
        description=(
            "Shared secret (at least 16 characters) the mail provider sends with every incoming mail. Without it "
            "/api/inbound/mail answers 503."
        ),
    )
    inbound_mail_max_mb: int = Field(
        default=110,
        ge=1,
        le=500,
        description="Largest request a mail provider may send, in MB. Attachments grow by a third in transit.",
    )
    inbound_mail_ses_topic_arn: str | None = Field(
        default=None,
        description=(
            "Amazon SES (#1837): the only SNS topic whose notifications are accepted. Without it the endpoint answers 503."
        ),
    )
    inbound_mail_ses_bucket: str | None = Field(
        default=None,
        description=(
            "Amazon SES (#1837): the only S3 bucket from which incoming mail is read, with the AWS credentials of this instance."
        ),
    )
    inbound_mail_sendgrid_public_key: str | None = Field(
        default=None,
        description=(
            "SendGrid (#1839): public key of the security policy. If it is empty, the shared secret is checked instead."
        ),
    )
    inbound_mail_mailgun_signing_key: str | None = Field(
        default=None,
        description=("Mailgun (#1840): webhook signing key of the account. Without it the endpoint answers 503."),
    )
    mail_copy_cloudflare_account_id: str | None = Field(
        default=None,
        description="Cloudflare account whose Email Worker sends copies of mail to users' own mailboxes (#1634).",
    )
    mail_copy_cloudflare_namespace_id: str | None = Field(
        default=None,
        description="Workers KV namespace from which the Email Worker reads where each mail address leads (#1634).",
    )
    mail_copy_cloudflare_api_token: str | None = Field(
        default=None,
        description=(
            "Cloudflare API token for mail copies (#1634), limited to Email Routing Addresses and Workers KV Storage. "
            "Without all three settings nobody can set up an address for shops."
        ),
    )
    trash_retention_days: int = Field(
        default=30,
        ge=1,
        description=(
            "Days a deleted document stays in the trash and can be restored. After that the daily purge removes it "
            "for good. Default: 30."
        ),
    )

    # System reset / factory reset settings
    factory_reset_on_startup: bool = Field(
        default=False,
        description=(
            "When enabled, DocuElevate wipes all user data (database rows and "
            "work-files on disk) on every startup so the instance always comes "
            "up in a clean, fresh state.  Useful for demo or testing environments. "
            "Default: False."
        ),
    )
    enable_factory_reset: bool = Field(
        default=False,
        description=(
            "Show the 'System Reset' page in the admin UI.  When enabled, "
            "administrators can trigger a full data wipe or a wipe-and-reimport "
            "directly from the web interface.  Default: False."
        ),
    )

    # PDF/A archival conversion settings
    scan_archive_enabled: bool = Field(
        default=False,
        description="Create separate owner-only PDF/A-2u scan copies after local text and veraPDF checks.",
    )
    scan_archive_ai_correction_enabled: bool = Field(
        default=False,
        description="Allow one AI request to correct the text layer of a permitted Tesseract scan archive.",
    )
    enable_pdfa_conversion: bool = Field(
        default=False,
        description=(
            "Enable PDF/A archival variant generation. When enabled, PDF/A copies of both the "
            "original ingested file and the processed file are created and saved alongside the "
            "standard copies. Uses ocrmypdf with Ghostscript for the conversion. "
            "This may double or triple storage but provides better legal coverage. Default: False."
        ),
    )
    pdfa_format: str = Field(
        default="2",
        description=(
            "PDF/A format variant to produce. Passed to ocrmypdf --output-type pdfa-N. "
            "Valid values: '1' (PDF/A-1b), '2' (PDF/A-2b), '3' (PDF/A-3b). Default: '2'."
        ),
    )
    pdfa_upload_original: bool = Field(
        default=False,
        description=(
            "Upload the original-file PDF/A variant to all configured storage providers. "
            "Files are placed in the provider's folder + PDFA_UPLOAD_FOLDER subfolder. Default: False."
        ),
    )
    pdfa_upload_processed: bool = Field(
        default=False,
        description=(
            "Upload the processed-file PDF/A variant to all configured storage providers. "
            "Files are placed in the provider's folder + PDFA_UPLOAD_FOLDER subfolder. Default: False."
        ),
    )
    pdfa_upload_folder: str = Field(
        default="pdfa",
        description=(
            "Subfolder name appended to each storage provider's configured folder for PDF/A uploads. "
            "For example if Dropbox folder is '/Documents' and this is 'pdfa', PDF/A files go to "
            "'/Documents/pdfa'. Set to empty string to upload into the same folder. Default: 'pdfa'."
        ),
    )
    google_drive_pdfa_folder_id: str = Field(
        default="",
        description=(
            "Google Drive folder ID for PDF/A uploads. Since Google Drive uses IDs not paths, "
            "this must be set separately. If empty, uses the standard google_drive_folder_id."
        ),
    )
    pdfa_timestamp_enabled: bool = Field(
        default=False,
        description=(
            "Enable RFC 3161 timestamping of PDF/A files via a Timestamp Authority (TSA). "
            "Creates a .tsr file alongside each PDF/A file for legal proof of existence. "
            "Requires openssl binary on PATH. Default: False."
        ),
    )
    pdfa_timestamp_url: str = Field(
        default="https://freetsa.org/tsr",
        description=(
            "URL of the RFC 3161 Timestamp Authority. Default: FreeTSA (https://freetsa.org/tsr). "
            "Other options: GlobalSign, DigiStamp, or any RFC 3161-compliant TSA."
        ),
    )

    # Time stamps for new originals
    arrival_stamp_enabled: bool = Field(
        default=False,
        description=(
            "Give the unchanged original of each new document a time stamp (RFC 3161) soon after it arrived. "
            "Only a checksum is sent to the service, never the document. Default: False."
        ),
    )
    arrival_stamp_archive_enabled: bool = Field(
        default=False,
        description=(
            "Also stamp the originals from before the switch, newest first, whenever no new, processed or changed "
            "file waits for its stamp. Needs arrival_stamp_enabled. Default: False."
        ),
    )
    arrival_stamp_url: str = Field(
        default="http://timestamp.sectigo.com/qualified",
        description=(
            "Address of the time stamping service (RFC 3161). The default is a service on the EU trusted lists. "
            "http is fine: the answer is signed, and the signature is checked."
        ),
    )
    arrival_stamp_per_run: int = Field(
        default=1,
        ge=1,
        le=50,
        description=(
            "Time stamps per run; a run starts every 5 seconds. The default service asks for 15 seconds between "
            "two requests, so raise this only for a service that allows it."
        ),
    )

    arrival_stamp_renewal_enabled: bool = Field(
        default=False,
        description=(
            "Renew time stamps one year before their certificates run out: one new stamp covers thousands of old ones. "
            "Runs once a day. Default: False."
        ),
    )

    archive_pdf_enabled: bool = Field(
        default=False,
        description=(
            "File documents as PDF/A-2b. A document whose look or text would change stays an ordinary PDF. With "
            "ARRIVAL_STAMP_ENABLED the filed copy also gets a time stamp inside. Default: False."
        ),
    )

    imap_readonly_mode: bool = Field(
        default=False,
        description=(
            "When enabled, IMAP processing will fetch and process attachments but will NOT modify "
            "the mailbox state (no starring, labeling, deleting, or flag changes). "
            "Use this for pre-production instances that share a mailbox with production to prevent "
            "preprod from interfering with production email processing."
        ),
    )

    imap_attachment_filter: str = Field(
        default="documents_only",
        description=(
            "Controls which attachment types are ingested from IMAP emails. "
            "Accepted values: "
            "'documents_only' – ingest only PDFs and office files (Word, Excel, PowerPoint, ODT, etc.); "
            "'all' – ingest all supported file types including images. "
            "This is the global default; individual user IMAP accounts can override it."
        ),
    )

    imap_attachment_exclude_patterns: str = Field(
        default="u2d-desc-*.txt,SpamAssassinReport.txt,mailscanner-information.txt",
        description=(
            "Comma-separated filename patterns (globs, case-insensitive) of IMAP attachments to skip even when "
            "their file type is allowed. Default skips Sophos UTM update notes and mail-server spam reports. "
            "Set to an empty string to ingest every allowed attachment."
        ),
    )

    # Batch processing settings
    processall_throttle_threshold: int = Field(
        default=20,
        description="Number of files above which throttling is applied in /processall endpoint",
    )
    processall_throttle_delay: int = Field(
        default=3,
        description="Delay in seconds between each task submission when throttling in /processall",
    )
    corpus_backfill_batch_size: int = Field(
        default=10,
        ge=1,
        le=2000,
        description="Maximum provider entries requested per corpus backfill page. Default: 10.",
    )
    corpus_backfill_download_concurrency: int = Field(
        default=1,
        ge=1,
        le=8,
        description=(
            "Parallel Dropbox downloads per index-first corpus page. "
            "Only opt-in initial backfills use values above 1. Default: 1."
        ),
    )
    corpus_backfill_deferred_ocr_enabled: bool = Field(
        default=False,
        description=(
            "Run a bounded OCR-only second pass for index-first corpus documents "
            "without embedded text. Metadata LLM and destination distribution remain skipped. Default: False."
        ),
    )
    corpus_backfill_deferred_conversion_enabled: bool = Field(
        default=False,
        description=(
            "Convert Office, text, HTML and Markdown files of an index-first corpus to PDF in a bounded second pass "
            "and index their text. Needs Gotenberg. Metadata LLM and destination distribution remain skipped. "
            "Default: False."
        ),
    )
    corpus_backfill_ocr_batch_size: int = Field(
        default=2,
        ge=1,
        le=100,
        description="Maximum deferred corpus OCR tasks, and conversions, queued per coordinator pass. Default: 2.",
    )
    corpus_backfill_ocr_recheck_seconds: int = Field(
        default=30,
        ge=1,
        description="Delay between deferred corpus OCR backlog capacity checks. Default: 30 seconds.",
    )
    corpus_backfill_reconcile_batch_size: int = Field(
        default=10,
        ge=1,
        le=100,
        description="Maximum stale corpus ledger items reconciled per coordinator pass. Default: 10.",
    )
    corpus_backfill_stale_queue_seconds: int = Field(
        default=900,
        ge=60,
        description=(
            "Minimum age before a queued corpus item can be recovered after a worker or broker interruption. "
            "Default: 900 seconds."
        ),
    )
    corpus_backfill_queue_high_watermark: int = Field(
        default=50,
        ge=1,
        description=(
            "Pause corpus backfills when queued plus worker-reserved Celery work reaches this value. Default: 50."
        ),
    )
    corpus_backfill_resume_delay_seconds: int = Field(
        default=30,
        ge=1,
        description="Delay before a queue-limited corpus backfill checks for capacity again. Default: 30 seconds.",
    )
    corpus_backfill_task_priority: int = Field(
        default=9,
        ge=0,
        le=9,
        description=(
            "Celery priority for corpus backfill coordinator tasks. Redis consumes lower numeric priorities first, "
            "so the default 9 keeps backfills behind interactive work."
        ),
    )
    corpus_backfill_daily_llm_token_budget: int = Field(
        default=0,
        ge=0,
        description=(
            "Conservative, database-backed UTC-day token budget reserved by corpus imports before queuing documents. "
            "Set to 0 to disable the budget. Interactive uploads are not affected. Default: 0."
        ),
    )
    corpus_backfill_llm_token_reservation_per_document: int = Field(
        default=10000,
        ge=1,
        description=(
            "LLM tokens conservatively reserved for each corpus document. The effective reservation is never "
            "lower than METADATA_MAX_INPUT_TOKENS plus prompt/output headroom. Default: 10000."
        ),
    )

    # Client-side upload throttling settings (applied when uploading files via the web UI)
    upload_concurrency: int = Field(
        default=3,
        description=(
            "Maximum number of files uploaded simultaneously from the browser. "
            "Limits parallel uploads to prevent API overload when dragging directories. Default: 3."
        ),
    )
    upload_queue_delay_ms: int = Field(
        default=500,
        description=(
            "Delay in milliseconds between starting each upload slot when queue is active. "
            "Staggers upload starts to smooth out server load. Default: 500 ms."
        ),
    )

    # Telegram Bot
    telegram_bot_token: Optional[str] = None
    telegram_chat_id: Optional[str] = None
    telegram_enabled: bool = False

    # Notification settings
    notification_urls: Union[List[str], str] = Field(
        default_factory=list,
        description="List of Apprise notification URLs (e.g., discord://, telegram://, etc.)",
    )
    notify_on_task_failure: bool = Field(default=True, description="Send notifications when Celery tasks fail")
    notify_on_credential_failure: bool = Field(
        default=True, description="Send notifications when credential checks fail"
    )
    notify_on_startup: bool = Field(default=True, description="Send notifications when application starts")
    notify_on_shutdown: bool = Field(default=False, description="Send notifications when application shuts down")
    notify_on_file_processed: bool = Field(
        default=True,
        description="Send notifications when files are successfully processed",
    )
    notify_on_user_signup: bool = Field(
        default=True,
        description="Send admin notifications when a new user signs up",
    )
    notify_on_plan_change: bool = Field(
        default=True,
        description="Send admin notifications when a user changes their subscription plan",
    )
    notify_on_payment_issue: bool = Field(
        default=True,
        description="Send admin notifications when a payment issue is reported for a user",
    )

    # ── Optional features (app/utils/features.py) ─────────────────────────────
    # Rarely used features are off on a fresh install (only the emergency folder is on). While a feature is off, its
    # menu entries are hidden and its pages and API routes answer 404; code and data
    # stay, so an operator can switch it back on at any time.
    feature_document_chat: bool = Field(
        default=False,
        description="Show the page /ask, where people ask questions about their whole archive. Search is not affected.",
    )
    feature_comments_annotations: bool = Field(
        default=False,
        description="Enable comments and annotations on documents.",
    )
    home_mode: bool = Field(
        default=False,
        description=(
            "For an installation at home: no advertising start page, no prices and no legal pages of the hosted "
            "service. Visitors go straight to the sign-in page. The lite image switches this on."
        ),
    )
    feature_sharing: bool = Field(
        default=False,
        description=(
            "Enable sharing documents with named users and public shared links. "
            "Handing documents to a Tribe member is not affected."
        ),
    )
    feature_document_mail: bool = Field(
        default=False,
        description=(
            "Let people send a document of theirs by e-mail from its page, through their own mail account or "
            "through the mail server of this installation."
        ),
    )
    feature_emergency_folder: bool = Field(
        default=True,
        description=(
            "Let people name trusted persons who may open chosen documents after a waiting period "
            "(/account/emergency-folder). Nothing is shared or sent until somebody names a person."
        ),
    )
    feature_saved_searches: bool = Field(
        default=False,
        description="Enable saved searches on the search page.",
    )
    feature_notification_channels: bool = Field(
        default=False,
        description=(
            "Let people add their own mail servers and webhooks for notifications on /notifications. "
            "Inbox, push and the daily mail are not affected."
        ),
    )
    feature_graphql: bool = Field(
        default=False,
        description="Serve the GraphQL API at /graphql. The REST API and the MCP server are not affected.",
    )
    feature_user_pipelines: bool = Field(
        default=False,
        description=(
            "Let every user edit pipelines, classification rules and routing rules and start Dropbox bulk "
            "imports. When off, only administrators can. Processing always uses the active pipeline."
        ),
    )
    feature_tax_and_deadlines: bool = Field(
        default=False,
        description=(
            "Show the tax folder, upcoming deadlines and calendar feed pages. "
            "Their API routes and stored data are not affected."
        ),
    )
    notify_on_document_processed: bool = Field(
        default=False,
        description=(
            "Send in-app and push notifications for each processed document. Failure notifications stay enabled."
        ),
    )

    # Webhook settings
    webhook_enabled: bool = Field(
        default=False,
        description="Enable webhook delivery for document events",
    )

    # Automation hooks (Zapier / Make.com)
    automation_hooks_enabled: bool = Field(
        default=False,
        description="Enable Zapier / Make.com automation hook subscriptions and delivery",
    )

    # ── Backup / restore settings ──────────────────────────────────────────────
    backup_enabled: bool = Field(
        default=True,
        description=(
            "Enable automatic scheduled database backups. "
            "When enabled, hourly, daily, and weekly backups are created automatically. Default: True."
        ),
    )
    backup_restore_verification_enabled: bool = Field(
        default=False,
        description=(
            "Run isolated restore verification: new SQLite backups are replayed into a temporary file, and "
            "PostgreSQL backups are restored on a schedule into a throw-away database on "
            "backup_restore_verification_postgres_url. MySQL verification is not supported. Disabled by default."
        ),
    )
    backup_restore_verification_postgres_url: Optional[str] = Field(
        default=None,
        description=(
            "PostgreSQL server used only for restore verification, e.g. postgresql://verify:pass@scratch-db:5432/postgres. "
            "The user needs CREATEDB. Each run creates and drops a temporary database there. "
            "Must not be the live database server; verification refuses to run against it."
        ),
    )
    backup_restore_verification_timeout_seconds: int = Field(
        default=7200,
        ge=60,
        description="Maximum duration of one isolated PostgreSQL restore verification in seconds. Default: 7200.",
    )
    backup_dir: Optional[str] = Field(
        default=None,
        description=("Directory where local backup archives are stored. Defaults to <workdir>/backups when not set."),
    )
    # Remote destination: one of s3, dropbox, google_drive, onedrive, nextcloud,
    # webdav, ftp, sftp, email, or empty/None for local-only.
    backup_remote_destination: Optional[str] = Field(
        default=None,
        description=(
            "Storage provider to upload remote backup copies to. "
            "Accepted values: s3, dropbox, google_drive, onedrive, nextcloud, webdav, ftp, sftp, email. "
            "Leave empty to keep backups local only."
        ),
    )
    backup_remote_folder: str = Field(
        default="backups",
        description=(
            "Sub-folder / key prefix used when uploading backup archives to the remote destination. Default: 'backups'."
        ),
    )
    backup_remote_tiers: str = Field(
        default="hourly,daily,weekly",
        description=(
            "Comma-separated backup tiers (hourly, daily, weekly) that are uploaded to the remote destination. "
            "Tiers left out stay local only, and their existing remote copies are pruned. "
            "Default: all tiers."
        ),
    )
    backup_remote_retain_hourly: int = Field(
        default=0,
        ge=0,
        description="Remote hourly backups to keep. 0 uses BACKUP_RETAIN_HOURLY.",
    )
    backup_remote_retain_daily: int = Field(
        default=0,
        ge=0,
        description="Remote daily backups to keep. 0 uses BACKUP_RETAIN_DAILY.",
    )
    backup_remote_retain_weekly: int = Field(
        default=0,
        ge=0,
        description="Remote weekly backups to keep. 0 uses BACKUP_RETAIN_WEEKLY.",
    )
    # External copy of each new original right after intake (#1829). Empty = off.
    original_copy_destination: Literal["", "s3", "s3_secondary"] = Field(
        default="",
        description=(
            "Copy each new original document to external storage within about a minute. 's3' uses the AWS_* and "
            "S3_BUCKET_NAME settings, 's3_secondary' the S3_SECONDARY_* settings. Empty (default): off."
        ),
    )
    original_copy_folder: str = Field(
        default="docuelevate-originals",
        description="Folder in the bucket for the external copies of new originals. Default: 'docuelevate-originals'.",
    )
    # Retention counts (number of snapshots to keep per tier)
    backup_retain_hourly: int = Field(
        default=96,
        ge=1,
        description="Number of hourly backups to retain (default 96 = 4 days × 24 h).",
    )
    backup_retain_daily: int = Field(
        default=21,
        ge=1,
        description="Number of daily backups to retain (default 21 = 3 weeks).",
    )
    backup_retain_weekly: int = Field(
        default=13,
        ge=1,
        description="Number of weekly backups to retain (default 13 ≈ 3 months / 91 days).",
    )
    backup_adaptive_cleanup_enabled: bool = Field(
        default=True,
        description=(
            "Allow local backup retention to remove the oldest redundant snapshots before a dump when the backup "
            "filesystem is low on space. The newest local snapshot in every tier is always preserved."
        ),
    )
    backup_min_free_bytes: int = Field(
        default=0,
        ge=0,
        description=(
            "Minimum free space to preserve on the backup filesystem. Zero automatically preserves 10% of the "
            "filesystem, capped at 1 GiB."
        ),
    )
    backup_max_local_bytes: int = Field(
        default=0,
        ge=0,
        description=(
            "Maximum bytes used by local backup archives. Zero selects a safe automatic budget of 25% of the "
            "backup filesystem."
        ),
    )

    # One budget for automatic checks of the document owner's saved PDF passwords.
    pdf_password_auto_max_mb: int = Field(default=50, ge=0)
    pdf_password_auto_budget_seconds: float = Field(default=20, ge=0, allow_inf_nan=False)

    # Guess an unknown password for the account's own locked PDF with UPPPDF
    # (abozaralizadeh/UPPPDF, MIT): a list of common passwords and, when the
    # brute-force switch is on, pdfcrack. Off by default. The budget is a hard
    # compute cap: the whole attempt is killed when it elapses, so brute force
    # stays short unless this is raised, and never blocks document processing.
    pdf_password_guess_enabled: bool = Field(default=False)
    pdf_password_bruteforce_enabled: bool = Field(default=False)
    pdf_password_guess_max_mb: int = Field(default=25, ge=0)
    pdf_password_guess_budget_seconds: float = Field(default=60, ge=0, allow_inf_nan=False)

    # File upload size limits (for security - see SECURITY_AUDIT.md)
    max_upload_size: int = Field(
        default=1073741824,  # 1GB in bytes (1024 * 1024 * 1024)
        description="Maximum file upload size in bytes. Default: 1GB. Prevents resource exhaustion attacks.",
    )
    max_single_file_size: Optional[int] = Field(
        default=None,
        description=(
            "Maximum size for a single file chunk in bytes. If set and file exceeds this,"
            " it will be split into smaller chunks for processing. Default: None (no splitting)."
        ),
    )
    max_request_body_size: int = Field(
        default=1048576,  # 1MB in bytes (1024 * 1024)
        description=(
            "Maximum request body size in bytes for non-file-upload requests. Default: 1MB."
            " Prevents memory exhaustion attacks via oversized JSON/form payloads."
            " File uploads are governed by MAX_UPLOAD_SIZE instead."
        ),
    )

    # Unreadable PDFs (#1349): one repair attempt before the file is marked invalid
    pdf_repair_enabled: bool = Field(
        default=True,
        description=(
            "Give a PDF that cannot be parsed one local repair attempt (qpdf, Ghostscript, then saving the surviving pages) "
            "before it is marked as invalid. Default: True."
        ),
    )
    pdf_rasterize_fallback_enabled: bool = Field(
        default=False,
        description=(
            "If the repair fails, render the still readable pages to images and continue with OCR. "
            "Rescues badly damaged scans but costs an OCR run per page. Default: False."
        ),
    )

    # Data processors shown to users on /data-processors
    data_processors_extra: str | None = Field(
        default=None,
        description=(
            "JSON list of external services the instance uses that cannot be detected from the configuration (hosting, inbo"
            "und mail, model vendors behind an AI gateway). Each item: name, purpose, data, location, url (https), note, ai (true when it only applies while AI processing is on). Shown on /data-processors."
        ),
    )

    # Bring your own AI key
    ai_byok_enabled: bool = Field(
        default=True,
        description=(
            "Let accounts use their own AI provider key (OpenAI or Anthropic) and pick a model from "
            "AI_BYOK_MODEL_CHOICES. Their AI calls then go to that provider instead of the instance provider. "
            "Default: True."
        ),
    )
    ai_byok_model_choices: str | None = Field(
        default=None,
        description=(
            "JSON object of the models accounts may pick for their own key, per provider, e.g. "
            '{"openai": ["gpt-6-luna"], "anthropic": ["claude-haiku-5-5"]}. Empty uses the built-in list.'
        ),
    )

    # Second key for documents that must not be used for training (#1555)
    openai_no_training_api_key: str | None = Field(
        default=None,
        description=(
            "Second key for the endpoint that OPENAI_API_KEY belongs to, from a project without data sharing for "
            "training. When set, every AI call and embedding uses it, except for documents that belong only to an "
            "account that allowed training. Empty: OPENAI_API_KEY is used for everything."
        ),
    )

    # Per-account AI switch
    ai_processing_default_enabled: bool = Field(
        default=True,
        description=(
            "AI processing for accounts that have not chosen themselves. When an account turns AI off, "
            "no text or page image of its documents goes to an AI or cloud OCR provider. Default: True."
        ),
    )

    # Splitting multi-document scans (#1355)
    split_page_ocr_enabled: bool = Field(
        default=True,
        description=(
            "When a PDF has no text layer, read each page locally with Tesseract before looking for "
            "document boundaries. Costs CPU only. Default: True."
        ),
    )
    split_separator_codes_enabled: bool = Field(
        default=True,
        description=(
            "Look for DocuElevate separator sheets (QR code) on every page of a scan and split the scan "
            "exactly at them. Runs locally, no AI. Default: True."
        ),
    )
    split_separator_code_timeout_seconds: int = Field(
        default=60,
        ge=5,
        le=600,
        description=(
            "Time budget for finding separator sheet QR codes in one scan. When it runs out, the check "
            "falls back to the printed TRENNBLATT text. Default: 60."
        ),
    )
    split_ai_review_enabled: bool = Field(
        default=False,
        description=(
            "Let the AI model decide the document boundaries when the rule-based check finds more than "
            "one document or is unsure about a page. Default: False."
        ),
    )
    paperless_create_correspondents: bool = Field(
        default=True,
        description=(
            "Create a correspondent in Paperless-ngx when the extracted one does not exist yet. "
            "Existing ones are matched by name, ignoring case. Default: True."
        ),
    )
    paperless_create_document_types: bool = Field(
        default=False,
        description=(
            "Create a document type in Paperless-ngx when the extracted one does not exist yet. "
            "When off, the document arrives without a type and the delivery step says so. Default: False."
        ),
    )
    paperless_create_tags: bool = Field(
        default=False,
        description=(
            "Create tags in Paperless-ngx when an extracted tag does not exist yet. "
            "When off, unknown tags are left out and listed in the delivery step. Default: False."
        ),
    )
    reminder_time_zone: str = Field(
        default="Europe/Berlin",
        description=(
            "IANA time zone of this instance (for example 'Europe/Berlin'). The daily reminders for dates "
            "and payments (fact.due) go out from 07:00 in this time zone. Default: Europe/Berlin."
        ),
    )
    daily_mail_before_invitation: bool = Field(
        default=False,
        description=(
            "Send the daily mail with open questions also to people who have a profile but never accepted an "
            "invitation, signed in or connected the app. Otherwise their first mail comes after that. Default: False."
        ),
    )
    split_on_ingest_enabled: bool = Field(
        default=False,
        description=(
            "Split a new PDF that holds several documents into one file per document before metadata "
            "extraction and delivery. Uses the same check as the dry run (rules, page OCR, AI). Unclear "
            "scans stay in one piece. Default: False."
        ),
    )
    split_on_ingest_min_confidence: float = Field(
        default=0.6,
        ge=0.0,
        le=1.0,
        description=(
            "Minimum confidence for splitting a new scan automatically. Below it the scan stays in one "
            "piece and its proposal is kept for review. Default: 0.6."
        ),
    )
    split_on_ingest_ai_votes: int = Field(
        default=2,
        ge=1,
        le=5,
        description=(
            "How often the AI model is asked before a new scan is split on ingest. A split is only applied "
            "when all answers agree; otherwise the scan stays whole for review. Default: 2."
        ),
    )
    page_completeness_check_enabled: bool = Field(
        default=True,
        description=(
            "Read the page numbering ('Seite 2 von 3') of each new PDF and mark it as incomplete when pages "
            "are missing. Only sets a mark and a filter; nothing is moved or deleted. Default: True."
        ),
    )
    rescan_supersede_enabled: bool = Field(
        default=False,
        description=(
            "When a complete rescan of an incomplete document arrives, mark the old file as replaced: it "
            "leaves the documents list, search and delivery and can be restored from the list 'Ersetzt "
            "durch Neuscan'. Nothing is deleted. Run 'docuelevate rescan-report' first. Default: False."
        ),
    )
    split_ai_model: str | None = Field(
        default=None,
        description="Model for the boundary decision. Empty uses AI_MODEL / OPENAI_MODEL.",
    )

    # Deduplication settings - prevents processing of duplicate files
    enable_deduplication: bool = Field(
        default=True,
        description=(
            "Enable deduplication check before processing. If enabled, files with the same SHA-256 hash"
            " as previously processed files will not be processed again. Default: True (enabled)."
        ),
    )
    show_deduplication_step: bool = Field(
        default=True,
        description=(
            "Show the 'Check for Duplicates' step in processing history."
            " If False, the check is still performed but not displayed. Default: True."
        ),
    )
    near_duplicate_threshold: float = Field(
        default=0.85,
        description=(
            "Minimum cosine similarity score (0–1) between two documents' text embeddings to consider "
            "them near-duplicates.  Higher values require closer content matches.  Default: 0.85."
        ),
    )
    embedding_model: str = Field(
        default="text-embedding-3-small",
        description=(
            "Model name used for generating text embeddings via the OpenAI-compatible API.  "
            "Embeddings drive the document similarity feature.  Default: text-embedding-3-small."
        ),
    )
    embedding_provider: Literal["api", "local"] = Field(
        default="api",
        description=(
            "Where document embeddings are computed. 'api' calls the OpenAI-compatible endpoint with "
            "EMBEDDING_MODEL. 'local' runs a small multilingual model on this machine's CPU, so no "
            "document text leaves the server. Needs onnxruntime (requirements-local-ai.txt, included "
            "in the lite image). Default: api."
        ),
    )
    local_embedding_model: Literal["multilingual-e5-small"] = Field(
        default="multilingual-e5-small",
        description=(
            "Local embedding model used when EMBEDDING_PROVIDER=local. Only pinned models with a fixed "
            "revision and checksums are allowed. Default: multilingual-e5-small (int8, about 120 MB)."
        ),
    )
    local_embedding_dir: str | None = Field(
        default=None,
        description=(
            "Directory for the downloaded local embedding model. Defaults to <workdir>/models/embeddings. "
            "Put the files there yourself to run without internet access."
        ),
    )
    local_embedding_threads: int = Field(
        default=0,
        ge=0,
        le=64,
        description="CPU threads for local embeddings and the rapidocr engine. 0 lets onnxruntime decide. Default: 0.",
    )
    local_near_duplicate_threshold: float = Field(
        default=0.95,
        ge=0.0,
        le=1.0,
        description=(
            "Near-duplicate threshold used instead of NEAR_DUPLICATE_THRESHOLD when "
            "EMBEDDING_PROVIDER=local. The local model scores unrelated texts higher than API models, "
            "so it needs a stricter value. Default: 0.95."
        ),
    )
    embedding_max_tokens: int = Field(
        default=8000,
        description=(
            "Maximum number of tokens to send to the embedding model.  "
            "Text is truncated with the model tokenizer before calling the API."
            " Set this below the model's context window (e.g. 8000 for an 8192-token model)."
        ),
    )
    metadata_max_input_tokens: int = Field(
        default=8000,
        ge=1000,
        description=(
            "Maximum document-text tokens sent to metadata extraction. Longer documents retain the beginning "
            "and a short ending before the LLM call. Default: 8000."
        ),
    )
    embedding_backfill_batch_size: int = Field(
        default=50,
        description=(
            "Maximum number of files to queue for embedding computation per "
            "backfill run.  Keeps the worker and embedding API load bounded."
        ),
    )
    vector_index_enabled: bool = Field(
        default=False,
        description=(
            "Export token-sized OCR text chunks to an external Qdrant index. "
            "Disabled by default so existing installations keep their current behaviour."
        ),
    )
    vector_index_deletion_mode: Literal["managed", "never_used"] = Field(
        default="managed",
        description="Account deletion vector-index contract. Use never_used only with an operator attestation that no historical data exists.",
    )
    vector_index_url: str = Field(
        default="http://qdrant:6333",
        description="Base URL of the private Qdrant service used for document retrieval.",
    )
    vector_index_api_key: Optional[str] = Field(
        default=None,
        description="Optional Qdrant API key. Keep this value in an external secret store.",
    )
    vector_index_collection: str = Field(
        default="docuelevate_documents",
        min_length=1,
        description="Qdrant collection containing searchable document chunks.",
    )
    vector_chunk_tokens: int = Field(
        default=600,
        ge=100,
        le=4000,
        description="Maximum number of embedding tokens per searchable document chunk.",
    )
    vector_chunk_overlap_tokens: int = Field(
        default=80,
        ge=0,
        le=1000,
        description="Number of tokens repeated between adjacent chunks to preserve context.",
    )
    vector_embedding_batch_tokens: int = Field(
        default=200000,
        ge=1000,
        le=250000,
        description=(
            "Maximum aggregate token count sent in one chunk-embedding request. "
            "Large documents are split across multiple requests to stay below provider request limits."
        ),
    )
    vector_upsert_batch_size: int = Field(
        default=100,
        ge=1,
        le=1000,
        description=(
            "Maximum number of Qdrant points sent in one upsert request. "
            "Large documents are split across requests to stay below Qdrant payload limits."
        ),
    )
    vector_index_in_memory: bool = Field(
        default=True,
        description=(
            "Keep a compressed copy of all document vectors in the memory of Qdrant (about 1.6 KB per text passage), "
            "so that a search does not read thousands of vectors from disk."
        ),
    )
    vector_index_timeout_seconds: float = Field(
        default=30.0,
        gt=0,
        le=300,
        description="Timeout for Qdrant HTTP requests.",
    )
    document_intake_shared_secret: Optional[str] = Field(
        default=None,
        description=(
            "Optional dedicated shared secret accepted by the document intake endpoint. "
            "Prefer personal API tokens for normal clients and reserve this for a controlled legacy bridge."
        ),
    )
    document_intake_shared_owner_id: str = Field(
        default="legacy-bridge",
        min_length=1,
        description="Owner/principal assigned to documents received with the shared intake secret.",
    )
    document_bridge_enabled: bool = Field(
        default=False,
        description="Send completed documents to another DocuElevate intake endpoint.",
    )
    document_bridge_url: Optional[str] = Field(
        default=None,
        description="HTTPS URL of the receiving /api/intake/documents endpoint.",
    )
    document_bridge_bearer_token: Optional[str] = Field(
        default=None,
        description="Dedicated receiving DocuElevate API token for the document bridge.",
    )
    document_bridge_shared_secret: Optional[str] = Field(
        default=None,
        description="Dedicated intake shared secret when a Bearer token is not used.",
    )
    document_bridge_source: str = Field(
        default="docuelevate-legacy",
        min_length=1,
        max_length=100,
        description="Stable source identifier included in bridge deliveries and idempotency keys.",
    )
    confidence_review_threshold: int = Field(
        default=70,
        ge=0,
        le=100,
        description="Queue extracted documents below this confidence score for human review.",
    )

    # Text quality check - AI-based assessment of embedded PDF text
    text_repair_enabled: bool = Field(default=True, description="Repair unusable text before metadata extraction.")
    text_repair_max_pages: int = Field(default=60, ge=1, description="Maximum pages for forced OCR text repair.")
    image_description_enabled: bool = Field(
        default=False,
        description=(
            "Describe picture-only documents (photos, drawings) with the AI vision model when OCR finds no "
            "usable text. The description replaces the OCR noise as input for metadata extraction. "
            "Costs one extra AI call with a few small page images per such document. Default: off."
        ),
    )
    archive_sort_enabled: bool = Field(
        default=False,
        description=(
            "Allow users to copy an imported Dropbox archive into the recommended folder tree under "
            "/DocuElevate sortiert (#1610). Preview and dry run work without it; originals are never moved. "
            "Default: off."
        ),
    )
    image_description_max_pages: int = Field(
        default=4,
        ge=1,
        le=10,
        description="Maximum pages sent as images for one picture description, spread over the document.",
    )
    image_description_model: str | None = Field(
        default=None,
        description=(
            "Vision model for picture descriptions. Empty: the model of the document's AI quality level. "
            "Must accept image input."
        ),
    )

    enable_text_quality_check: bool = Field(
        default=True,
        description=(
            "Enable AI-based quality check for embedded PDF text. "
            "When enabled, text extracted from non-digital PDFs is evaluated by the AI model. "
            "If the text is poor quality (OCR artefacts, typos, incoherence), the file is "
            "re-processed with OCR instead of using the embedded text. "
            "Digitally-created PDFs (Word, LibreOffice, LaTeX, etc.) are always trusted and "
            "bypass the check. Default: True (enabled)."
        ),
    )
    text_quality_threshold: int = Field(
        default=85,
        description=(
            "Minimum quality score (0–100) required to accept embedded PDF text without re-OCR. "
            "Text scoring below this threshold is discarded and the file is re-processed with OCR. "
            "Default: 85. The stricter this value, the more files will be re-OCR'd."
        ),
    )
    text_quality_significant_issues: Union[List[str], str] = Field(
        default_factory=lambda: ["excessive_typos", "garbage_characters", "incoherent_text", "fragmented_sentences"],
        description=(
            "Comma-separated list of quality issue labels that force OCR re-run even when the quality "
            "score is above TEXT_QUALITY_THRESHOLD. Any of these issues present in the AI assessment "
            "will trigger re-OCR. Default: excessive_typos,garbage_characters,incoherent_text,fragmented_sentences"
        ),
    )

    # ---------------------------------------------------------------------------
    # Task retry settings (see app/tasks/retry_config.py)
    # ---------------------------------------------------------------------------
    task_retry_max_retries: int = Field(
        default=3,
        description=("Maximum number of automatic retry attempts for failed Celery tasks. Default: 3."),
    )
    task_retry_delays: Union[List[int], str] = Field(
        default_factory=lambda: [60, 300, 900],
        description=(
            "Comma-separated list of retry countdown values in seconds. "
            "Each value is the delay before the corresponding retry attempt. "
            "If a task fails more times than entries in this list, the last delay "
            "is doubled for each additional attempt. "
            "Default: 60,300,900 (1 min, 5 min, 15 min)."
        ),
    )
    task_retry_jitter: bool = Field(
        default=True,
        description=(
            "Apply ±20 % random jitter to retry countdowns to prevent "
            "thundering-herd problems when many tasks fail simultaneously. "
            "Default: True (enabled)."
        ),
    )

    # Processing step timeout - prevents files from getting stuck in "in_progress" state
    step_timeout: int = Field(
        default=600,
        description=(
            "Timeout in seconds for processing steps. If a step is 'in_progress' for longer than this,"
            " it will be marked as failed. Default: 600 seconds (10 minutes)."
        ),
    )

    # Security Headers Configuration (see SECURITY_AUDIT.md and docs/DeploymentGuide.md)
    # Disabled by default since most deployments use a reverse proxy (Traefik, Nginx, etc.)
    # that already adds these headers. Enable if deploying directly without a reverse proxy.
    security_headers_enabled: bool = Field(
        default=False,
        description="Enable security headers middleware. Set to True if deploying without reverse proxy.",
    )

    # Strict-Transport-Security (HSTS) - Forces HTTPS connections
    security_header_hsts_enabled: bool = Field(
        default=True, description="Enable HSTS header. Only effective over HTTPS."
    )
    security_header_hsts_value: str = Field(
        default="max-age=31536000; includeSubDomains",
        description="HSTS header value. Default: 1 year with subdomains.",
    )

    # Content-Security-Policy (CSP) - Controls resource loading
    security_header_csp_enabled: bool = Field(default=True, description="Enable CSP header.")
    security_header_csp_value: str = Field(
        default=(
            "default-src 'self'; script-src 'self' 'unsafe-inline';"
            " style-src 'self' 'unsafe-inline'; img-src 'self' data: https:; font-src 'self' data:;"
        ),
        description="CSP header value. Customize based on your application's resource loading needs.",
    )

    # X-Frame-Options - Prevents clickjacking
    security_header_x_frame_options_enabled: bool = Field(default=True, description="Enable X-Frame-Options header.")
    security_header_x_frame_options_value: str = Field(
        default="DENY",
        description="X-Frame-Options header value. Options: DENY, SAMEORIGIN, or ALLOW-FROM uri",
    )

    # X-Content-Type-Options - Prevents MIME sniffing
    security_header_x_content_type_options_enabled: bool = Field(
        default=True,
        description="Enable X-Content-Type-Options header (always set to 'nosniff').",
    )

    # Audit Logging Configuration (see SECURITY_AUDIT.md – Infrastructure Security)
    # Logs every HTTP request and security-relevant events (auth failures, 5xx errors).
    # Sensitive query-parameter values (passwords, tokens, keys) are always masked.
    audit_logging_enabled: bool = Field(
        default=True,
        description=(
            "Enable audit/request logging middleware. Logs every HTTP request with "
            "method, path, status code, response time, and username. "
            "Sensitive query-parameter values are automatically masked."
        ),
    )
    audit_log_include_client_ip: bool = Field(
        default=True,
        description=(
            "Include the client IP address in audit log entries. "
            "Disable for privacy-sensitive deployments where IP logging is restricted."
        ),
    )

    # SIEM / External Audit Log Forwarding
    # Forward audit events to external SIEM systems for centralised monitoring.
    audit_siem_enabled: bool = Field(
        default=False,
        description="Enable forwarding of audit events to an external SIEM system.",
    )
    audit_siem_transport: str = Field(
        default="syslog",
        description=(
            "Transport used to forward audit events. "
            "Options: 'syslog' (RFC 5424 over UDP/TCP), 'http' (JSON POST to a webhook URL, "
            "compatible with Splunk HEC, Logstash HTTP input, Grafana Loki, etc.)."
        ),
    )
    audit_siem_syslog_host: str = Field(
        default="localhost",
        description="Hostname or IP of the syslog receiver.",
    )
    audit_siem_syslog_port: int = Field(
        default=514,
        description="Port of the syslog receiver.",
    )
    audit_siem_syslog_protocol: str = Field(
        default="udp",
        description="Protocol for syslog transport: 'udp' or 'tcp'.",
    )
    audit_siem_http_url: str = Field(
        default="",
        description=(
            "HTTP endpoint URL for SIEM webhook delivery. "
            "Supports Splunk HEC (https://splunk:8088/services/collector/event), "
            "Logstash HTTP input, Grafana Loki push API, or any JSON-accepting endpoint."
        ),
    )
    audit_siem_http_token: str = Field(
        default="",
        description="Bearer / HEC token included in the Authorization header of SIEM HTTP requests.",
    )
    audit_siem_http_custom_headers: str = Field(
        default="",
        description="Comma-separated 'Key:Value' pairs of extra headers for SIEM HTTP requests.",
    )

    # UI / Appearance
    ui_default_color_scheme: str = Field(
        default="system",
        description=(
            "Default color scheme for the web interface. "
            "Options: 'system' (follow OS preference), 'light', 'dark'. "
            "Individual users can override this with the in-app toggle; their choice is persisted in localStorage."
        ),
    )

    ui_theme: str = Field(
        default="docuelevate",
        description=(
            "Default look of the web interface. "
            "Options: 'docuelevate' (brand blue, default), 'calm' (petrol, quiet), 'paper' (warm, serif headings), "
            "'precision' (cool, compact), 'classic' (the look before themes). "
            "Individual users can pick another theme under Account > Profile; their choice is saved to their account."
        ),
    )

    ui_interface_mode: str = Field(
        default="default_new",
        description=(
            "Which web interface accounts get. "
            "Options: 'off' (classic interface only), 'optional' (classic by default, accounts may switch to the new "
            "one), 'default_new' (new by default, accounts may switch back). Unknown values count as 'off'. "
            "UI_INTERFACE_MODE=off in the environment always wins over a value saved in the settings."
        ),
    )

    # Per-user upload rate limiting (health-aware, Redis-backed sliding window)
    upload_rate_limit_per_user: int = Field(
        default=20,
        description=(
            "Maximum number of file uploads allowed per user within the sliding window. "
            "The effective limit may be reduced dynamically when the system is under heavy load "
            "(high queue depth or CPU usage). Set to 0 to disable per-user upload rate limiting."
        ),
    )
    upload_rate_limit_window: int = Field(
        default=60,
        description="Sliding window size in seconds for per-user upload rate limiting (default: 60).",
    )

    # Rate Limiting Configuration (see SECURITY_AUDIT.md and docs/API.md)
    # Protects against DoS attacks and API abuse
    rate_limiting_enabled: bool = Field(
        default=True,
        description="Enable rate limiting middleware. Recommended for production to prevent abuse.",
    )
    rate_limit_default: str = Field(
        default="100/minute",
        description="Default rate limit for all endpoints (format: 'count/period', e.g., '100/minute', '1000/hour').",
    )
    rate_limit_upload: str = Field(
        default="600/minute",
        description="Rate limit for file upload endpoints to prevent resource exhaustion.",
    )
    rate_limit_auth: str = Field(
        default="10/minute",
        description="Stricter rate limit for authentication endpoints to prevent brute force attacks.",
    )

    integration_allowed_private_hosts: Optional[str] = Field(
        default=None,
        description=(
            "Comma-separated hostnames, IPs or CIDR ranges that user integrations (storage destinations, "
            "WebDAV/Nextcloud/S3 watch folders) may reach even though they are private or internal, "
            "e.g. 'paperless.home.lan,10.0.0.0/8'. Empty (default) blocks all private targets (SSRF protection)."
        ),
    )

    # CORS Configuration (see SECURITY_AUDIT.md – Infrastructure Security section)
    # Disabled by default since most deployments use a reverse proxy (Traefik, Nginx, etc.)
    # that already adds CORS headers. Enable only if deploying without a reverse proxy or if
    # the proxy does not handle CORS. See docs/DeploymentGuide.md for rationale.
    cors_enabled: bool = Field(
        default=False,
        description=(
            "Enable CORS middleware. Set to False if reverse proxy (Traefik, Nginx) handles CORS headers. "
            "When True, CORSMiddleware is added to the application with the settings below."
        ),
    )
    cors_allowed_origins: Union[List[str], str] = Field(
        default_factory=lambda: ["*"],
        description=(
            "List of allowed CORS origins. Use ['*'] to allow all origins (not recommended with "
            "cors_allow_credentials=True). Comma-separated string is also accepted via env var, "
            "e.g. CORS_ALLOWED_ORIGINS=https://app.example.com,https://admin.example.com"
        ),
    )
    cors_allow_credentials: bool = Field(
        default=False,
        description=(
            "Allow credentials (cookies, Authorization headers) in CORS requests. "
            "Cannot be True when cors_allowed_origins=['*']. "
            "When True, set cors_allowed_origins to specific origins."
        ),
    )
    cors_allowed_methods: Union[List[str], str] = Field(
        default_factory=lambda: ["GET", "POST", "PUT", "DELETE", "OPTIONS", "PATCH"],
        description="Allowed HTTP methods for CORS requests.",
    )
    cors_allowed_headers: Union[List[str], str] = Field(
        default_factory=lambda: ["*"],
        description="Allowed request headers for CORS. Use ['*'] to allow all headers.",
    )

    # ---------------------------------------------------------------------------
    # Support / Help Center – Zammad integration
    # ---------------------------------------------------------------------------
    zammad_url: Optional[str] = Field(
        default=None,
        description=(
            "Base URL of your Zammad instance (e.g. https://zammad.example.com). "
            "Required for the chat widget and feedback form on the Help Center page."
        ),
    )
    zammad_chat_enabled: bool = Field(
        default=False,
        description="Show the Zammad live-chat widget on the Help Center page.",
    )
    zammad_chat_id: int = Field(
        default=1,
        description="Zammad chat topic ID to use for the live-chat widget.",
    )
    zammad_form_enabled: bool = Field(
        default=False,
        description="Show the Zammad feedback / ticket form on the Help Center page.",
    )
    support_email: Optional[str] = Field(
        default=None,
        description="Support e-mail address displayed on the Help Center page.",
    )

    # ---------------------------------------------------------------------------
    # Observability – Sentry error & performance monitoring
    # ---------------------------------------------------------------------------
    sentry_dsn: Optional[str] = Field(
        default=None,
        description=(
            "Sentry Data Source Name (DSN).  When set, error reporting and "
            "performance tracing are enabled automatically.  Leave blank (or unset) "
            "to disable Sentry entirely."
        ),
    )
    sentry_environment: str = Field(
        default="production",
        description=(
            "Environment tag sent to Sentry (e.g. 'development', 'staging', 'production'). "
            "Helps you filter events in the Sentry dashboard."
        ),
    )
    sentry_traces_sample_rate: float = Field(
        default=0.1,
        description=(
            "Fraction of transactions to capture for performance monitoring (0.0–1.0). "
            "Set to 0.0 to disable tracing, 1.0 to capture every transaction. "
            "Values above 0 may increase Sentry quota usage."
        ),
    )
    sentry_profiles_sample_rate: float = Field(
        default=0.0,
        description=(
            "Fraction of profiled transactions to send to Sentry (0.0–1.0). "
            "Profiling is only active when traces_sample_rate > 0. "
            "Defaults to 0.0 (disabled) to minimise overhead."
        ),
    )
    sentry_send_default_pii: bool = Field(
        default=False,
        description=(
            "Whether to attach personally identifiable information (PII) – such as "
            "IP addresses and user agents – to Sentry events.  Disabled by default "
            "for privacy compliance (GDPR / CCPA).  Enable only if your Sentry "
            "project is configured to handle PII."
        ),
    )

    # ---------------------------------------------------------------------------
    # Observability – Sentry Browser JavaScript SDK (client-side)
    # ---------------------------------------------------------------------------
    # The same SENTRY_DSN is reused for the browser SDK.  The DSN is a *public*
    # key in Sentry's model and is intentionally embedded in client-side code.
    # All three settings below default to 0.0 / disabled so that operators opt-in
    # to the level of browser monitoring they want.
    # ---------------------------------------------------------------------------
    sentry_js_traces_sample_rate: float = Field(
        default=0.0,
        description=(
            "Fraction of browser page-loads captured for client-side performance tracing "
            "(0.0 – 1.0).  0.0 disables browser tracing; 1.0 captures every navigation. "
            "Only active when SENTRY_DSN is set."
        ),
    )
    sentry_js_replay_session_sample_rate: float = Field(
        default=0.0,
        description=(
            "Fraction of sessions recorded by Sentry Session Replay (0.0 – 1.0). "
            "0.0 disables session recording; 1.0 records every session. "
            "Only active when SENTRY_DSN is set."
        ),
    )
    sentry_js_replay_on_error_sample_rate: float = Field(
        default=0.1,
        description=(
            "Fraction of sessions with an error that will be recorded by Sentry Session "
            "Replay (0.0 – 1.0).  Defaults to 0.1 (10 %) so that errors are captured "
            "with replay context even when session-level recording is disabled.  "
            "Only active when SENTRY_DSN is set."
        ),
    )

    @model_validator(mode="before")
    @classmethod
    def strip_outer_quotes(cls, data: Any) -> Any:
        """
        Strip matching surrounding quotes from string values.

        In Kubernetes (and some other environments) env var values can arrive
        with literal quote characters included, e.g. the value for DATABASE_URL
        may be ``"postgresql://..."`` (with the quotes as part of the string)
        rather than just ``postgresql://...``.  Docker Compose strips these
        automatically; Kubernetes does not.
        """
        if isinstance(data, dict):
            for key, value in data.items():
                if isinstance(value, str) and len(value) >= 2:
                    if (value[0] == '"' and value[-1] == '"') or (value[0] == "'" and value[-1] == "'"):
                        data[key] = value[1:-1]
        return data

    @field_validator("backup_remote_tiers", mode="before")
    @classmethod
    def validate_backup_remote_tiers(cls, v: Any) -> str:
        """Normalise BACKUP_REMOTE_TIERS and reject unknown tier names.

        A typo such as ``daliy`` must not silently exclude a tier, because excluded
        tiers have their remote copies pruned. An empty value is allowed and means
        no tier is uploaded.
        """
        if v is None:
            return ""
        tiers = [part.strip().lower() for part in str(v).split(",") if part.strip()]
        unknown = sorted(set(tiers) - {"hourly", "daily", "weekly"})
        if unknown:
            raise ValueError(
                f"BACKUP_REMOTE_TIERS contains unknown tier(s): {', '.join(unknown)}. Allowed: hourly, daily, weekly."
            )
        return ",".join(dict.fromkeys(tiers))

    @field_validator("notification_urls", mode="before")
    @classmethod
    def parse_notification_urls(cls, v: str | list[str]) -> list[str]:
        """Parse notification URLs from string or list"""
        if isinstance(v, str):
            if "," in v:
                return [url.strip() for url in v.split(",") if url.strip()]
            elif v.strip():
                return [v.strip()]
            return []
        return v

    @field_validator("text_quality_significant_issues", mode="before")
    @classmethod
    def parse_text_quality_significant_issues(cls, v: str | list[str]) -> list[str]:
        """Parse significant issue labels from comma-separated string or list."""
        if isinstance(v, str):
            if "," in v:
                return [item.strip() for item in v.split(",") if item.strip()]
            elif v.strip():
                return [v.strip()]
            return []
        return v

    @field_validator("cors_allowed_origins", "cors_allowed_methods", "cors_allowed_headers", mode="before")
    @classmethod
    def parse_comma_separated_list(cls, v: str | list[str]) -> list[str]:
        """Parse comma-separated string or list for CORS list settings."""
        if isinstance(v, str):
            if "," in v:
                return [item.strip() for item in v.split(",") if item.strip()]
            elif v.strip():
                return [v.strip()]
            return []
        return v

    @field_validator("task_retry_delays", mode="before")
    @classmethod
    def parse_task_retry_delays(cls, v: str | list) -> list[int]:
        """Parse task retry delays from comma-separated string or list of ints."""
        if isinstance(v, str):
            parts = [p.strip() for p in v.split(",") if p.strip()]
            return [int(p) for p in parts]
        return [int(item) for item in v]

    @field_validator("session_secret")
    @classmethod
    def validate_session_secret(cls, v: str | None, info: object) -> str | None:
        """Validate that session_secret is set and has sufficient length when auth is enabled"""
        if info.data.get("auth_enabled") and not v:
            raise ValueError("SESSION_SECRET must be set when AUTH_ENABLED=True")
        if info.data.get("auth_enabled") and v and len(v) < 32:
            raise ValueError("SESSION_SECRET must be at least 32 characters long")
        if v and v.strip() in PUBLICLY_KNOWN_SESSION_SECRETS:
            raise ValueError(
                "SESSION_SECRET is the publicly known example value from .env.demo. "
                "Generate a new one with: python -c 'import secrets; print(secrets.token_hex(32))'. "
                "To keep stored credentials readable, set SESSION_SECRET_PREVIOUS to the old value "
                "and run 'python -m app.rotate_encryption_key' (see docs/CredentialRotationGuide.md)."
            )
        return v

    @field_validator("session_secret_previous")
    @classmethod
    def validate_previous_session_secret(cls, v: str | None, info: object) -> str | None:
        """Keep the temporary fallback key strong and prevent a no-op rotation."""
        if not v:
            return None
        if len(v) < 32:
            raise ValueError("SESSION_SECRET_PREVIOUS must be at least 32 characters long")
        if v == info.data.get("session_secret"):
            raise ValueError("SESSION_SECRET_PREVIOUS must differ from SESSION_SECRET")
        return v

    # Get build date from environment or file
    @property
    def build_date(self) -> str:
        # First try to get build date from environment
        env_build_date = os.environ.get("BUILD_DATE")
        if env_build_date:
            return env_build_date

        # Then try to get build date from BUILD_DATE file
        build_date_file = os.path.join(os.path.dirname(os.path.dirname(__file__)), "BUILD_DATE")
        if os.path.exists(build_date_file):
            with open(build_date_file, "r") as f:
                return f.read().strip()

        # Default to unknown if not found
        return "Unknown build date"

    # Get version from file or environment
    @property
    def version(self) -> str:
        # First try to get version from environment
        env_version = os.environ.get("APP_VERSION")
        if env_version:
            return env_version

        # Then try to get version from VERSION file
        version_file = os.path.join(os.path.dirname(os.path.dirname(__file__)), "VERSION")
        if os.path.exists(version_file):
            with open(version_file, "r") as f:
                return f.read().strip()

        # Default version if not found
        return "unknown"

    @property
    def git_sha(self) -> str:
        """Get Git commit SHA from environment or file."""
        # First try to get from environment
        env_sha = os.environ.get("GIT_COMMIT_SHA")
        if env_sha:
            return env_sha

        # Then try to get from GIT_SHA file
        git_sha_file = os.path.join(os.path.dirname(os.path.dirname(__file__)), "GIT_SHA")
        if os.path.exists(git_sha_file):
            with open(git_sha_file, "r") as f:
                return f.read().strip()

        # Default if not found
        return "unknown"

    @property
    def runtime_info(self) -> str:
        """Get runtime information from file."""
        runtime_info_file = os.path.join(os.path.dirname(os.path.dirname(__file__)), "RUNTIME_INFO")
        if os.path.exists(runtime_info_file):
            with open(runtime_info_file, "r") as f:
                return f.read().strip()

        # Return basic info if file not found
        return f"Version: {self.version}\nBuild Date: {self.build_date}\nGit SHA: {self.git_sha}"

    @property
    def release_name(self) -> str | None:
        """Get the release codename for the current version from release_names.json.

        Looks up the current version's minor version prefix (e.g., '0.5' for '0.5.3')
        in release_names.json to find the associated codename. Returns None if no
        codename is defined for the current version.

        Returns:
            The release codename string, or None if not found.
        """
        version = self.version
        if not version or version == "unknown":
            return None

        release_names_file = os.path.join(os.path.dirname(os.path.dirname(__file__)), "release_names.json")
        if not os.path.exists(release_names_file):
            return None

        try:
            with open(release_names_file, "r") as f:
                data = json.load(f)

            releases = data.get("releases", {})

            # Try exact version match first (e.g., "0.5.0")
            if version in releases:
                return releases[version].get("codename")

            # Try minor version prefix (e.g., "0.5" for "0.5.3")
            parts = version.split(".")
            if len(parts) >= 2:
                minor_prefix = f"{parts[0]}.{parts[1]}"
                if minor_prefix in releases:
                    return releases[minor_prefix].get("codename")

            # Try major version prefix (e.g., "1" for "1.0.0")
            if len(parts) >= 1:
                major_prefix = parts[0]
                if major_prefix in releases:
                    return releases[major_prefix].get("codename")

            return None
        except (json.JSONDecodeError, KeyError, IndexError):
            return None


settings = Settings()
