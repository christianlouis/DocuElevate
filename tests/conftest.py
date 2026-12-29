"""
Pytest configuration and shared fixtures for DocuElevate tests.
"""

import os
import sqlite3
import tempfile
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Dict, Generator, Optional
from unittest.mock import Mock, patch

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

# Capture original environment variables before overriding with test defaults.
# This allows integration tests to detect when real API credentials are available
# (e.g., injected via GitHub Actions secrets) and run live API verification.
_EXTERNAL_API_ENV_KEYS = [
    "OPENAI_API_KEY",
    "OPENAI_BASE_URL",
    "AZURE_AI_KEY",
    "AZURE_ENDPOINT",
    "AZURE_REGION",
    "AWS_ACCESS_KEY_ID",
    "AWS_SECRET_ACCESS_KEY",
    "S3_BUCKET_NAME",
    "S3_FOLDER_PREFIX",
    "DROPBOX_APP_KEY",
    "DROPBOX_APP_SECRET",
    "DROPBOX_REFRESH_TOKEN",
    "ONEDRIVE_CLIENT_ID",
    "ONEDRIVE_CLIENT_SECRET",
    "ONEDRIVE_REFRESH_TOKEN",
    "ONEDRIVE_TENANT_ID",
    "ONEDRIVE_FOLDER_PATH",
    "GOOGLE_DRIVE_CREDENTIALS_JSON",
    "GOOGLE_DRIVE_FOLDER_ID",
    "AUTHENTIK_CLIENT_ID",
    "AUTHENTIK_CLIENT_SECRET",
    "AUTHENTIK_CONFIG_URL",
    "SESSION_SECRET",
]
_PLACEHOLDER_VALUES = {"test-key", "test", "", "NOT_SET"}
_original_env: Dict[str, Optional[str]] = {key: os.environ.get(key) for key in _EXTERNAL_API_ENV_KEYS}

# Set test environment variables before importing app
os.environ["DATABASE_URL"] = "sqlite:///:memory:"
# Each pytest-xdist worker gets its own Redis database. CI runs a real Redis, and a
# shared database lets one worker's settings-version bump make another worker's
# app reload settings in the middle of a test. Database 15 is left for
# test_provider_limits_redis.py.
_xdist_worker = os.environ.get("PYTEST_XDIST_WORKER", "gw0")
_redis_db = 1 + int(_xdist_worker[2:]) % 14 if _xdist_worker[2:].isdigit() else 1
os.environ["REDIS_URL"] = f"redis://localhost:6379/{_redis_db}"
os.environ["OPENAI_API_KEY"] = "test-key"
os.environ["AZURE_AI_KEY"] = "test-key"
os.environ["AZURE_REGION"] = "test"
os.environ["AZURE_ENDPOINT"] = "https://test.cognitiveservices.azure.com/"
os.environ["GOTENBERG_URL"] = "http://localhost:3000"
os.environ["WORKDIR"] = "/tmp"
# Do not let the runner's free disk space decide whether upload tests pass.
os.environ["WORKDIR_MIN_FREE_MB"] = "0"
os.environ["AUTH_ENABLED"] = "False"
os.environ["ADMIN_PASSWORD"] = "test_admin_password_for_completed_setup"
os.environ["SESSION_SECRET"] = "test_secret_key_for_testing_must_be_at_least_32_characters_long"
os.environ["LOG_FORMAT"] = "text"

# Keep pytest-created files inside WORKDIR on macOS, where the system TMPDIR
# otherwise resolves to /private/var while /tmp resolves to /private/tmp.
tempfile.tempdir = "/tmp"

from app.config import settings as _settings  # noqa: E402
from app.database import Base  # noqa: E402
from app.main import app as fastapi_app  # noqa: E402

# Import models to register them with SQLAlchemy Base
from app.models import (  # noqa: F401, E402
    ApiToken,
    AuditLog,
    AutomationHook,
    ClassificationRuleModel,
    ComplianceTemplate,
    DocumentAnnotation,
    DocumentComment,
    DocumentMetadata,
    DocumentReviewItem,
    FileRecord,
    FileShare,
    Pipeline,
    PipelineRoutingRule,
    PipelineStep,
    ProcessingLog,
    SavedSearch,
    ScheduledJob,
    UserImapAccount,
    UserIntegration,
    UserProfile,
    WebhookConfig,
    WebhookDeliveryAttempt,
)
from tests.sharding import shard  # noqa: E402

# The suite covers both interfaces. Tests see the classic one unless they switch the new one on.
_settings.ui_interface_mode = "off"


@pytest.fixture(scope="session")
def test_workdir() -> Generator[str, None, None]:
    """Create a temporary work directory for tests."""
    with tempfile.TemporaryDirectory() as tmpdir:
        yield tmpdir


_schema_template: Optional[sqlite3.Connection] = None


def _schema_template_connection() -> sqlite3.Connection:
    """Return an in-memory SQLite database that already holds every table.

    ``Base.metadata.create_all`` costs about 40 ms for the full schema, and every
    test pays for it through the autouse ``_central_session_factory`` fixture.
    Building the schema once and copying it with SQLite's backup API takes under
    1 ms and gives each test the same empty database as before.
    """
    global _schema_template
    if _schema_template is None:
        template = sqlite3.connect(":memory:", check_same_thread=False)
        template_engine = create_engine("sqlite://", creator=lambda: template, poolclass=StaticPool)
        Base.metadata.create_all(bind=template_engine)
        _schema_template = template
    return _schema_template


@pytest.fixture(scope="function")
def db_session():
    """Create a fresh database session for each test.

    Each test gets its own in-memory SQLite database, copied from a schema
    template (see ``_schema_template_connection``), so no data leaks between tests.
    """
    connection = sqlite3.connect(":memory:", check_same_thread=False)
    _schema_template_connection().backup(connection)
    engine = create_engine("sqlite://", creator=lambda: connection, poolclass=StaticPool)

    # Create a session
    TestingSessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    session = TestingSessionLocal()

    try:
        yield session
    finally:
        session.close()
        engine.dispose()
        connection.close()


@pytest.fixture
def delivery_not_suppressed():
    """For dispatch tests without a database: no document is a relinked old record (#1780)."""
    with patch("app.tasks.send_to_all.delivery_suppressed", return_value=False):
        yield


@pytest.fixture(autouse=True)
def _skip_app_init_db():
    """Skip ``init_db`` when a test starts the app through ``TestClient``.

    In tests the app engine is ``sqlite:///:memory:`` with a ``NullPool``, so
    ``init_db`` builds every table and stamps Alembic into a database that is
    thrown away right after (about 70 ms per started client).  Tests use
    ``db_session`` instead.  Tests of ``init_db`` itself call
    ``app.database.init_db`` directly and are not affected.
    """
    with patch("app.main.init_db"):
        yield


@pytest.fixture
def public_hosts(monkeypatch):
    """Treat made-up hostnames as public so SSRF checks do not depend on DNS.

    IP literals and ``localhost`` keep the real private-address check. Tests that need
    a specific answer can still patch ``app.utils.network.is_private_ip`` themselves.
    """
    import ipaddress

    from app.utils import network

    real_is_private_ip = network.is_private_ip

    def _is_private_ip(hostname: str) -> bool:
        try:
            ipaddress.ip_address(hostname)
        except ValueError:
            return hostname.lower() == "localhost"
        return real_is_private_ip(hostname)

    monkeypatch.setattr(network, "is_private_ip", _is_private_ip)


# Optional features (app/utils/features.py) are off on a fresh install, but most of the
# suite was written when they were always on.  Switch them on for every test; tests of
# the defaults use the ``features_off`` fixture or ``Settings()`` directly.
OPTIONAL_FEATURE_SETTINGS = (
    "feature_document_chat",
    "feature_comments_annotations",
    "feature_sharing",
    "feature_document_mail",
    "feature_saved_searches",
    "feature_notification_channels",
    "feature_graphql",
    "feature_user_pipelines",
    "feature_tax_and_deadlines",
    "webhook_enabled",
    "automation_hooks_enabled",
    "notify_on_document_processed",
)


@pytest.fixture(autouse=True)
def _optional_features_on(monkeypatch):
    """Switch every optional feature on (see ``OPTIONAL_FEATURE_SETTINGS``)."""
    from app.config import settings

    for name in OPTIONAL_FEATURE_SETTINGS:
        monkeypatch.setattr(settings, name, True)


@pytest.fixture(autouse=True)
def _own_translation_locks(monkeypatch, test_workdir):
    """Keep translation lock files apart: parallel test processes all use file id 1 (#1913)."""
    from app.services import translation_file_lock

    monkeypatch.setattr(translation_file_lock, "settings", SimpleNamespace(workdir=test_workdir))


@pytest.fixture
def features_off(monkeypatch):
    """Switch the given optional features off again: ``features_off("sharing", "graphql")``."""
    from app.config import settings

    def _off(*names: str) -> None:
        for name in names:
            attribute = name if name in OPTIONAL_FEATURE_SETTINGS else f"feature_{name}"
            monkeypatch.setattr(settings, attribute, False)

    return _off


@pytest.fixture(autouse=True)
def _isolated_auth_rate_limiter(monkeypatch):
    """Give every test a fresh in-memory auth rate limiter.

    CI runs a real Redis, so a shared limiter would carry login attempts from one
    test into the next and turn unrelated auth tests into 429s.
    """
    from limits.storage import MemoryStorage
    from limits.strategies import FixedWindowRateLimiter

    from app.middleware import rate_limit

    monkeypatch.setattr(rate_limit, "_auth_limiter", FixedWindowRateLimiter(MemoryStorage()))


@pytest.fixture(autouse=True)
def _central_session_factory(db_session, request):
    """Keep direct ``SessionLocal`` users on the test database.

    Request middleware and background helpers deliberately open their own
    sessions to enforce the account-deletion fence.  With the production
    ``sqlite:///:memory:`` NullPool engine those sessions otherwise see a
    different empty database than the dependency-injected test session.
    """
    from app import database

    test_session_factory = sessionmaker(
        autocommit=False,
        autoflush=False,
        bind=db_session.get_bind(),
    )
    with patch.object(database, "SessionLocal", test_session_factory):
        # Upload task unit tests execute the Celery wrapper with synthetic IDs.
        # Give those IDs real, shared-space records so the lifecycle fence is
        # exercised without weakening its missing-file fail-closed behavior.
        module_name = request.node.path.name
        lifecycle_task_modules = {
            "test_coverage_uploads_notification.py",
            "test_coverage_polish.py",
            "test_upload_to_notion.py",
        }
        if (
            module_name.startswith("test_upload_")
            or module_name == "test_send_to_all.py"
            or module_name in lifecycle_task_modules
        ):
            synthetic_ids = set(range(1, 51)) | {88, 99, 100, 123, 200, 300, 400, 456, 500}
            for file_id in synthetic_ids:
                db_session.add(
                    FileRecord(
                        id=file_id,
                        filehash=f"test-file-{file_id}",
                        local_filename=f"/tmp/test-file-{file_id}",
                        file_size=0,
                        owner_id="test-owner",
                    )
                )
            # Celery's task-prerun hook reloads settings through a separate
            # SessionLocal.  Commit these fixture-only rows so that session
            # can observe the synthetic records on the shared test engine.
            db_session.commit()
        yield


@pytest.fixture(autouse=True)
def _mock_database_lifecycle_lock():
    """Let unit tests using ``MagicMock`` sessions exercise auth flow logic.

    Production code still rejects unknown database dialects.  These legacy
    unit tests provide an unconfigured mock session whose dialect is itself a
    ``MagicMock``; treating that as a test-only no-op keeps the contract test
    focused on authentication behavior while real SQLite/PostgreSQL sessions
    continue through the actual lock implementation.
    """
    from app.services import account_lifecycle_lock as lifecycle

    real_lock = lifecycle.async_account_lifecycle_lock

    @asynccontextmanager
    async def lock_for_test(db, owner_id):
        dialect = getattr(getattr(db.get_bind(), "dialect", None), "name", None)
        if isinstance(dialect, str):
            async with real_lock(db, owner_id):
                yield
        else:
            yield

    with patch.object(lifecycle, "async_account_lifecycle_lock", lock_for_test):
        yield


@pytest.fixture(autouse=True)
def _mock_account_deletion_check_for_mock_sessions():
    """Keep legacy auth unit mocks from masquerading as tombstone rows.

    A few unit tests configure ``query().first()`` to return a ``UserProfile``
    mock, while the lifecycle check queries a different model.  Real sessions
    always execute the unchanged deletion check; only an explicitly mocked
    session gets the test-only compatibility behavior.
    """
    from app.services import account_deletion

    real_check = account_deletion.assert_account_active

    def check_for_test(db, owner_id):
        if isinstance(db, Mock):
            return None
        return real_check(db, owner_id)

    with patch.object(account_deletion, "assert_account_active", check_for_test):
        yield


@pytest.fixture(scope="function")
def client(db_session) -> TestClient:
    """Create a test client with a fresh database."""

    # Import the canonical get_db function
    from app.database import get_db
    from app.middleware.upload_rate_limit import require_upload_rate_limit

    # Override the get_db dependency to use our test database
    def override_get_db():
        try:
            yield db_session
        finally:
            pass

    # Override the single canonical get_db dependency
    fastapi_app.dependency_overrides[get_db] = override_get_db

    # Disable per-user upload rate limiting in tests so that upload-heavy
    # test suites are not rejected with 429 Too Many Requests.
    async def _no_rate_limit() -> None:
        """No-op override: skip upload rate limiting during tests."""
        return None

    fastapi_app.dependency_overrides[require_upload_rate_limit] = _no_rate_limit

    # Each client starts with a fresh database. Let the real settings poller
    # learn its initial Redis version instead of reloading another test's
    # settings in a second session on the fixture's single SQLite connection.
    with (
        patch("app.utils.settings_sync._last_seen_version", ""),
        TestClient(fastapi_app, base_url="http://localhost") as test_client,
    ):
        yield test_client

    # Clean up
    fastapi_app.dependency_overrides.clear()


@pytest.fixture
def sample_pdf_path(test_workdir) -> str:
    """Create a sample PDF file for testing."""
    pdf_path = os.path.join(test_workdir, "test.pdf")

    # Create a minimal valid PDF
    pdf_content = b"""%PDF-1.4
1 0 obj
<<
/Type /Catalog
/Pages 2 0 R
>>
endobj
2 0 obj
<<
/Type /Pages
/Kids [3 0 R]
/Count 1
>>
endobj
3 0 obj
<<
/Type /Page
/Parent 2 0 R
/MediaBox [0 0 612 792]
>>
endobj
xref
0 4
0000000000 65535 f
0000000009 00000 n
0000000058 00000 n
0000000115 00000 n
trailer
<<
/Size 4
/Root 1 0 R
>>
startxref
197
%%EOF
"""

    with open(pdf_path, "wb") as f:
        f.write(pdf_content)

    return pdf_path


@pytest.fixture
def sample_pdf_file(test_workdir):
    """Create a sample PDF file for testing, returning Path object."""
    from pathlib import Path

    pdf_path = Path(test_workdir) / "test.pdf"

    # Create a minimal valid PDF
    pdf_content = b"""%PDF-1.4
1 0 obj
<<
/Type /Catalog
/Pages 2 0 R
>>
endobj
2 0 obj
<<
/Type /Pages
/Kids [3 0 R]
/Count 1
>>
endobj
3 0 obj
<<
/Type /Page
/Parent 2 0 R
/MediaBox [0 0 612 792]
>>
endobj
xref
0 4
0000000000 65535 f
0000000009 00000 n
0000000058 00000 n
0000000115 00000 n
trailer
<<
/Size 4
/Root 1 0 R
>>
startxref
197
%%EOF
"""

    pdf_path.write_bytes(pdf_content)
    return pdf_path


@pytest.fixture
def sample_text_file(test_workdir) -> str:
    """Create a sample text file for testing."""
    text_path = os.path.join(test_workdir, "test.txt")

    with open(text_path, "w") as f:
        f.write("This is a test document.\nWith multiple lines.\n")

    return text_path


@pytest.fixture
def mock_openai_response():
    """Mock OpenAI API response for testing."""
    return {
        "choices": [
            {
                "message": {
                    "content": '{"document_type": "invoice", "summary": "Test invoice", "tags": ["test", "invoice"]}'
                }
            }
        ]
    }


@pytest.fixture
def mock_azure_response():
    """Mock Azure Document Intelligence API response for testing."""
    return {"analyzeResult": {"content": "Test document content extracted by OCR", "pages": [{"pageNumber": 1}]}}


def has_real_env(*keys: str) -> bool:
    """Check if real (non-placeholder) environment variables were set before test overrides.

    Returns True only if ALL specified keys had non-placeholder values in the
    original environment.  Used by integration tests to decide whether to skip
    when real credentials are unavailable.
    """
    for key in keys:
        value = _original_env.get(key)
        if value is None or value in _PLACEHOLDER_VALUES:
            return False
    return True


@pytest.fixture(scope="session")
def original_env() -> Dict[str, Optional[str]]:
    """Provide access to the original environment variables captured before test overrides."""
    return dict(_original_env)


# Markers for categorizing tests
@pytest.hookimpl(trylast=True)
def pytest_collection_modifyitems(items):
    """Keep only this machine's share of the tests when CI sets ``TEST_SHARD``."""
    if spec := os.environ.get("TEST_SHARD"):
        items[:] = [items[i] for i in shard([item.nodeid for item in items], spec)]


def pytest_configure(config):
    """Configure custom pytest markers."""
    config.addinivalue_line("markers", "unit: Unit tests for individual functions/methods")
    config.addinivalue_line("markers", "integration: Integration tests for API endpoints and workflows")
    config.addinivalue_line("markers", "slow: Tests that take significant time to run")
    config.addinivalue_line("markers", "security: Security-related tests")
    config.addinivalue_line("markers", "requires_external: Tests requiring external services")
    config.addinivalue_line("markers", "requires_db: Tests requiring database")
    config.addinivalue_line("markers", "requires_redis: Tests requiring Redis")
    config.addinivalue_line("markers", "requires_docker: Tests requiring Docker")
    config.addinivalue_line("markers", "e2e: End-to-end tests with full infrastructure")


# Import OAuth fixtures (must be at end to avoid circular imports)
try:
    from tests.conftest_oauth import (
        mock_oauth_server,
        oauth_config,
        oauth_enabled_app,
        oauth_test_token,
        test_user_info,
        use_real_oauth,
    )

    # Make fixtures available
    __all__ = [
        "mock_oauth_server",
        "oauth_config",
        "oauth_enabled_app",
        "oauth_test_token",
        "test_user_info",
        "use_real_oauth",
    ]
except ImportError:
    # OAuth fixtures not available (testcontainers may not be installed)
    pass


@pytest.fixture
def admin_via_auth_helper():
    """Authenticate as an admin through ``app.auth.get_current_user``.

    Admin guards resolve the user through the central auth helper, which
    validates the server-side session. Unit tests that call admin-only handlers
    directly with a mock request use this fixture instead of a bare session dict.
    """
    admin_user = {"id": "admin", "email": "admin@example.com", "is_admin": True}
    with patch("app.auth.get_current_user", return_value=admin_user):
        yield admin_user
