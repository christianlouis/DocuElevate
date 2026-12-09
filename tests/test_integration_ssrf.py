"""SSRF protection for user-supplied integration hosts (issue #1352).

Covers the shared helper in ``app.utils.network`` and the three places that use it:
saving an integration or IMAP account, uploading to a destination, and polling a
watch folder.
"""

import json
from unittest.mock import MagicMock, patch

import pytest

from app.utils.network import find_blocked_integration_host

# ---------------------------------------------------------------------------
# Helper: find_blocked_integration_host
# ---------------------------------------------------------------------------


@pytest.mark.unit
class TestFindBlockedIntegrationHost:
    """Which config values count as private targets."""

    @pytest.mark.parametrize(
        ("itype", "config", "expected"),
        [
            ("WEBDAV", {"url": "http://127.0.0.1:8080/dav"}, "127.0.0.1"),
            ("NEXTCLOUD", {"url": "https://10.1.2.3/remote.php/dav"}, "10.1.2.3"),
            ("S3", {"endpoint_url": "http://169.254.169.254"}, "169.254.169.254"),
            ("FTP", {"host": "192.168.1.20"}, "192.168.1.20"),
            ("SFTP", {"host": "192.168.1.20:2222"}, "192.168.1.20"),
            ("EMAIL", {"host": "[::1]:25"}, "::1"),
            ("PAPERLESS", {"host": "http://172.16.0.5:8000"}, "172.16.0.5"),
            ("IMAP", {"host": "127.0.0.1"}, "127.0.0.1"),
            ("WATCH_FOLDER", {"source_type": "webdav", "url": "http://10.0.0.9/dav"}, "10.0.0.9"),
            ("WATCH_FOLDER", {"source_type": "s3", "endpoint_url": "http://127.0.0.1:9000"}, "127.0.0.1"),
        ],
    )
    def test_private_targets_are_blocked(self, itype, config, expected):
        """Private, loopback and link-local targets are reported for every host-bearing type."""
        assert find_blocked_integration_host(itype, config) == expected

    @pytest.mark.parametrize(
        ("itype", "config"),
        [
            ("WEBDAV", {"url": "https://8.8.8.8/dav"}),
            ("S3", {"bucket": "b"}),  # AWS default endpoint, nothing user-supplied
            ("DROPBOX", {"folder": "/x", "host": "127.0.0.1"}),  # type has no user host
            ("WATCH_FOLDER", {"source_type": "local", "url": "http://127.0.0.1"}),
            ("WEBDAV", None),
        ],
    )
    def test_public_or_irrelevant_configs_pass(self, itype, config):
        """Public IPs, missing hosts and types without a user host are not blocked."""
        assert find_blocked_integration_host(itype, config) is None

    def test_allowlist_permits_exact_host_and_cidr(self, monkeypatch):
        """INTEGRATION_ALLOWED_PRIVATE_HOSTS lets operators reach chosen internal services."""
        from app.config import settings

        monkeypatch.setattr(settings, "integration_allowed_private_hosts", "10.0.0.0/8, 127.0.0.1")
        assert find_blocked_integration_host("WEBDAV", {"url": "http://10.4.5.6/dav"}) is None
        assert find_blocked_integration_host("FTP", {"host": "127.0.0.1"}) is None
        assert find_blocked_integration_host("FTP", {"host": "192.168.1.1"}) == "192.168.1.1"

    def test_allowlist_does_not_apply_to_imap(self, monkeypatch):
        """IMAP keeps the strict rule because the poller has no allow-list."""
        from app.config import settings

        monkeypatch.setattr(settings, "integration_allowed_private_hosts", "127.0.0.1")
        assert find_blocked_integration_host("IMAP", {"host": "127.0.0.1"}) == "127.0.0.1"

    def test_allowlisted_hostname_must_resolve_inside_allowed_range(self, monkeypatch):
        """A hostname is only allowed by CIDR when every resolved address is inside the range."""
        from app.config import settings

        monkeypatch.setattr(settings, "integration_allowed_private_hosts", "10.0.0.0/8")
        answers = [(None, None, None, None, ("10.0.0.7", 0)), (None, None, None, None, ("192.168.0.7", 0))]
        with patch("app.utils.network.socket.getaddrinfo", return_value=answers):
            assert find_blocked_integration_host("WEBDAV", {"url": "http://nas.lan/dav"}) == "nas.lan"
        with patch("app.utils.network.socket.getaddrinfo", return_value=answers[:1]):
            assert find_blocked_integration_host("WEBDAV", {"url": "http://nas.lan/dav"}) is None


# ---------------------------------------------------------------------------
# Save time: integrations and IMAP accounts API
# ---------------------------------------------------------------------------


@pytest.fixture()
def ssrf_engine():
    """Isolated in-memory database."""
    from sqlalchemy import create_engine
    from sqlalchemy.pool import StaticPool

    from app.database import Base

    engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(bind=engine)
    yield engine
    Base.metadata.drop_all(bind=engine)


@pytest.fixture()
def ssrf_client(ssrf_engine):
    """TestClient with a fixed owner for both the integrations and IMAP routers."""
    from fastapi.testclient import TestClient
    from sqlalchemy.orm import sessionmaker

    from app.api.imap_accounts import _get_owner_id as imap_owner
    from app.api.integrations import _get_owner_id as integ_owner
    from app.database import get_db
    from app.main import app
    from app.models import SubscriptionPlan, UserProfile

    session_factory = sessionmaker(bind=ssrf_engine)
    with session_factory() as session:
        session.add(
            SubscriptionPlan(
                plan_id="business",
                name="Business",
                price_monthly=1,
                price_yearly=1,
                max_storage_destinations=10,
                max_mailboxes=0,
                is_active=True,
            )
        )
        session.add(UserProfile(user_id="owner@example.com", subscription_tier="business"))
        session.commit()

    def override_db():
        with session_factory() as session:
            yield session

    app.dependency_overrides[get_db] = override_db
    app.dependency_overrides[integ_owner] = lambda: "owner@example.com"
    app.dependency_overrides[imap_owner] = lambda: "owner@example.com"
    with TestClient(app, base_url="http://localhost") as client:
        yield client
    app.dependency_overrides.clear()


_WEBDAV = {
    "direction": "DESTINATION",
    "integration_type": "WEBDAV",
    "name": "Cloud",
    "config": {"url": "https://8.8.8.8/dav"},
    "credentials": {"username": "u", "password": "p"},
    "is_active": True,
}


@pytest.mark.integration
class TestSaveTimeChecks:
    """Private hosts are rejected before anything is stored."""

    def test_create_integration_with_private_host_is_rejected(self, ssrf_client):
        """POST /api/integrations/ returns 422 for an internal WebDAV URL."""
        body = {**_WEBDAV, "config": {"url": "http://169.254.169.254/latest/meta-data"}}
        resp = ssrf_client.post("/api/integrations/", json=body)
        assert resp.status_code == 422
        assert ssrf_client.get("/api/integrations/").json() == []

    def test_update_integration_to_private_host_is_rejected(self, ssrf_client):
        """PUT /api/integrations/{id} cannot switch a public target to an internal one."""
        created = ssrf_client.post("/api/integrations/", json=_WEBDAV)
        assert created.status_code == 201
        integration_id = created.json()["id"]

        resp = ssrf_client.put(f"/api/integrations/{integration_id}", json={"config": {"url": "http://127.0.0.1"}})
        assert resp.status_code == 422
        assert ssrf_client.get(f"/api/integrations/{integration_id}").json()["config"]["url"] == "https://8.8.8.8/dav"

    def test_create_imap_account_with_private_host_is_rejected(self, ssrf_client):
        """POST /api/imap-accounts/ returns 422 for a private IMAP host."""
        body = {"name": "Box", "host": "10.0.0.5", "port": 993, "username": "u", "password": "p"}
        resp = ssrf_client.post("/api/imap-accounts/", json=body)
        assert resp.status_code == 422

    def test_update_imap_account_to_private_host_is_rejected(self, ssrf_client):
        """PUT /api/imap-accounts/{id} rejects a private host."""
        body = {"name": "Box", "host": "8.8.8.8", "port": 993, "username": "u", "password": "p"}
        created = ssrf_client.post("/api/imap-accounts/", json=body)
        assert created.status_code == 201
        resp = ssrf_client.put(f"/api/imap-accounts/{created.json()['id']}", json={"host": "127.0.0.1"})
        assert resp.status_code == 422


# ---------------------------------------------------------------------------
# Connect time: destination upload and watch folder polling
# ---------------------------------------------------------------------------


@pytest.mark.unit
class TestConnectTimeChecks:
    """Workers re-check the host right before connecting (config edits, DNS rebinding)."""

    @patch("app.tasks.upload_to_user_integration.log_task_progress")
    @patch("app.tasks.upload_to_user_integration.SessionLocal")
    def test_upload_to_private_destination_is_refused(self, mock_session_local, mock_log_progress, tmp_path):
        """The destination handler is never called for an internal host."""
        from app.models import IntegrationDirection, IntegrationType
        from app.tasks.upload_to_user_integration import _UPLOAD_HANDLERS, upload_to_user_integration

        test_file = tmp_path / "doc.pdf"
        test_file.write_bytes(b"%PDF-1.4")
        integration = MagicMock()
        integration.id = 5
        integration.integration_type = IntegrationType.WEBDAV
        integration.owner_id = "owner@example.com"
        integration.name = "Dav"
        integration.config = json.dumps({"url": "http://169.254.169.254/dav"})
        integration.credentials = None
        integration.is_active = True
        integration.direction = IntegrationDirection.DESTINATION
        mock_db = MagicMock()
        mock_session_local.return_value.__enter__.return_value = mock_db
        mock_db.query.return_value.filter.return_value.first.return_value = integration

        handler = MagicMock()
        upload_to_user_integration.request.id = "ssrf-task"
        with patch.dict(_UPLOAD_HANDLERS, {IntegrationType.WEBDAV: handler}):
            with pytest.raises(ValueError, match="private or internal network"):
                upload_to_user_integration.__wrapped__(file_path=str(test_file), integration_id=5)

        handler.assert_not_called()
        assert "169.254.169.254" in integration.last_error

    @patch("app.tasks.watch_folder_tasks._get_db_session")
    @patch("app.tasks.watch_folder_tasks._load_cache", return_value={})
    @patch("app.tasks.watch_folder_tasks._save_cache")
    def test_watch_folder_with_private_host_is_skipped(self, mock_save, mock_load, mock_session_factory):
        """A WebDAV watch folder pointing at a LAN address is not scanned and records an error."""
        from app.tasks.watch_folder_tasks import _USER_WF_CLOUD_HANDLERS, _pull_user_integration_watch_folders

        integ = MagicMock()
        integ.id = 41
        integ.owner_id = "owner@example.com"
        integ.config = json.dumps({"source_type": "webdav", "url": "http://192.168.1.10/dav", "folder_path": "/in"})
        integ.credentials = None
        mock_db = MagicMock()
        mock_db.query.return_value.filter.return_value.all.return_value = [integ]
        mock_session_factory.return_value = mock_db

        handler = MagicMock(return_value=3)
        with patch.dict(_USER_WF_CLOUD_HANDLERS, {"webdav": handler}):
            result = _pull_user_integration_watch_folders()

        handler.assert_not_called()
        assert result["files_enqueued"] == 0
        assert "192.168.1.10" in integ.last_error
