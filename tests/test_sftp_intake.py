"""SFTP intake for scanners (#1707): logins, the upload-only server, and ingestion."""

from __future__ import annotations

import json
import os
import threading
from pathlib import Path
from unittest.mock import patch

import paramiko
import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session, sessionmaker

from app.config import settings
from app.models import SftpCredential
from app.services import sftp_credentials
from app.sftp_intake import server as sftp_server
from app.utils import sftp_spool

pytestmark = pytest.mark.integration


@pytest.fixture
def enabled(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    monkeypatch.setattr(settings, "sftp_intake_enabled", True)
    monkeypatch.setattr(settings, "multi_user_enabled", True)
    monkeypatch.setattr(settings, "workdir", str(tmp_path))
    monkeypatch.setattr(settings, "sftp_intake_spool_dir", str(tmp_path / "spool"))
    monkeypatch.setattr(settings, "sftp_intake_host_key_path", str(tmp_path / "host_key"))
    monkeypatch.setattr(settings, "sftp_intake_public_host", "scan.example.com")
    monkeypatch.setattr(settings, "sftp_intake_max_file_mb", 1)
    monkeypatch.setattr(settings, "workdir_min_free_mb", 0)
    sftp_server.FAILED_LOGINS.reset()
    sftp_server.UPLOADS.reset()
    return tmp_path


def _as(monkeypatch: pytest.MonkeyPatch, user: str) -> None:
    monkeypatch.setattr("app.auth.get_current_user", lambda request: {"sub": user})


# ---------------------------------------------------------------------------
# Logins
# ---------------------------------------------------------------------------


def test_password_is_hashed_and_checked(db_session: Session, enabled):
    credential, password = sftp_credentials.create_or_rotate_password(db_session, "alice")
    assert credential.username.startswith("scan-")
    assert password not in (credential.password_hash or "")
    assert sftp_credentials.check_password(db_session, credential.username, password) == "alice"
    assert sftp_credentials.check_password(db_session, credential.username, "wrong") is None
    assert sftp_credentials.check_password(db_session, "scan-nobody", password) is None

    _, rotated = sftp_credentials.create_or_rotate_password(db_session, "alice")
    assert sftp_credentials.check_password(db_session, credential.username, password) is None
    assert sftp_credentials.check_password(db_session, credential.username, rotated) == "alice"


def test_public_key_must_be_valid(db_session: Session, enabled):
    with pytest.raises(sftp_credentials.InvalidPublicKey):
        sftp_credentials.set_public_key(db_session, "alice", "ssh-rsa not-base64!!")
    with pytest.raises(sftp_credentials.InvalidPublicKey):
        sftp_credentials.set_public_key(db_session, "alice", "ssh-dss AAAAB3NzaC1kc3MAAACBAP")
    key = paramiko.ECDSAKey.generate()
    credential = sftp_credentials.set_public_key(db_session, "alice", f"{key.get_name()} {key.get_base64()} me@pc")
    assert credential.public_key_fingerprint == key.fingerprint
    assert sftp_credentials.check_public_key(db_session, credential.username, key) == "alice"
    assert sftp_credentials.check_public_key(db_session, credential.username, paramiko.ECDSAKey.generate()) is None


# ---------------------------------------------------------------------------
# Account API
# ---------------------------------------------------------------------------


def test_api_is_hidden_while_switched_off(client: TestClient, monkeypatch):
    monkeypatch.setattr(settings, "sftp_intake_enabled", False)
    _as(monkeypatch, "alice")
    assert client.get("/api/sftp-intake").status_code == 404
    assert client.post("/api/sftp-intake/password").status_code == 404


def test_password_is_shown_once_and_logins_are_per_user(client: TestClient, db_session: Session, enabled, monkeypatch):
    _as(monkeypatch, "alice")
    created = client.post("/api/sftp-intake/password")
    assert created.status_code == 200
    assert created.headers["cache-control"] == "no-store"
    body = created.json()
    assert body["host"] == "scan.example.com"
    assert body["password"]
    alice_user = body["username"]

    again = client.get("/api/sftp-intake").json()
    assert "password" not in again
    assert again["username"] == alice_user
    assert again["has_password"] is True

    _as(monkeypatch, "bob")
    assert client.get("/api/sftp-intake").json()["username"] is None
    assert client.delete("/api/sftp-intake").status_code == 404
    bob = client.post("/api/sftp-intake/password").json()
    assert bob["username"] != alice_user
    client.delete("/api/sftp-intake")

    db_session.expire_all()
    assert db_session.query(SftpCredential).filter_by(owner_id="alice").one().username == alice_user
    assert db_session.query(SftpCredential).filter_by(owner_id="bob").first() is None


def test_bad_public_key_is_rejected_with_422(client: TestClient, enabled, monkeypatch):
    _as(monkeypatch, "alice")
    resp = client.put("/api/sftp-intake/public-key", json={"public_key": "ssh-ed25519 definitely-not-a-key"})
    assert resp.status_code == 422


def test_account_page_renders_only_when_enabled(client: TestClient, enabled, monkeypatch):
    _as(monkeypatch, "alice")
    page = client.get("/account/sftp")
    assert page.status_code == 200
    assert "Scanner upload (SFTP)" in page.text
    monkeypatch.setattr(settings, "sftp_intake_enabled", False)
    assert client.get("/account/sftp", follow_redirects=False).status_code == 302


# ---------------------------------------------------------------------------
# Server
# ---------------------------------------------------------------------------


@pytest.fixture
def running_server(db_session: Session, enabled):
    factory = sessionmaker(bind=db_session.get_bind())
    stop = threading.Event()
    bound: dict[str, int] = {}
    started = threading.Event()

    def on_ready(port: int) -> None:
        bound["port"] = port
        started.set()

    with (
        patch.object(sftp_server, "SessionLocal", factory),
        patch.object(settings, "sftp_intake_bind", "127.0.0.1"),
        patch.object(settings, "sftp_intake_port", 0),
    ):
        thread = threading.Thread(target=sftp_server.serve, args=(stop, on_ready), daemon=True)
        thread.start()
        assert started.wait(30)
        yield bound["port"]
        stop.set()
        thread.join(5)
        for leftover in threading.enumerate():
            if leftover.name == "sftp-intake-conn":
                leftover.join(5)
        assert not [t for t in threading.enumerate() if t.name == "sftp-intake-conn"]


def _login(db_session: Session, owner: str) -> tuple[str, str]:
    credential, password = sftp_credentials.create_or_rotate_password(db_session, owner)
    return credential.username, password


def _connect(port: int, username: str, password: str) -> tuple[paramiko.Transport, paramiko.SFTPClient]:
    transport = paramiko.Transport(("127.0.0.1", port))
    try:
        transport.connect(username=username, password=password)
        return transport, paramiko.SFTPClient.from_transport(transport)
    except Exception:
        # Leave no client thread behind: other tests patch time.sleep globally.
        transport.close()
        raise


def _ready_meta() -> list[dict]:
    ready = sftp_spool.ready_dir()
    return [json.load(open(os.path.join(ready, n))) for n in sorted(os.listdir(ready)) if n.endswith(".json")]


def test_upload_becomes_uploaders_file_and_others_cannot_see_it(db_session: Session, running_server):
    alice = _login(db_session, "alice")
    bob = _login(db_session, "bob")

    transport, sftp = _connect(running_server, *alice)
    with sftp.open("/scans/letter.tmp", "wb") as fh:
        fh.write(b"%PDF-1.4 hello")
    sftp.rename("/scans/letter.tmp", "/scans/letter.pdf")
    assert sftp.stat("/scans/letter.pdf").st_size == 14
    with pytest.raises(PermissionError):
        sftp.open("/scans/letter.pdf", "rb").read()
    transport.close()

    meta = _ready_meta()
    assert meta == [{"owner_id": "alice", "filename": "letter.pdf", "size": 14, "received_at": meta[0]["received_at"]}]

    transport, sftp = _connect(running_server, *bob)
    assert sftp.listdir("/") == []
    with pytest.raises(FileNotFoundError):
        sftp.stat("/scans/letter.pdf")
    with pytest.raises(FileNotFoundError):
        sftp.remove("/scans/letter.pdf")
    transport.close()
    assert len(_ready_meta()) == 1


def test_cut_off_upload_is_never_ingested(db_session: Session, running_server):
    alice = _login(db_session, "alice")
    transport, sftp = _connect(running_server, *alice)
    fh = sftp.open("/big.pdf", "wb")
    fh.write(b"%PDF-1.4 partial")
    fh.flush()
    transport.close()  # connection drops before CLOSE
    # Wait for the server side to notice the disconnect and clean up.
    for _ in range(50):
        if not os.listdir(sftp_spool.incoming_dir()):
            break
        threading.Event().wait(0.1)
    assert os.listdir(sftp_spool.incoming_dir()) == []
    assert _ready_meta() == []


def test_too_big_upload_is_discarded(db_session: Session, running_server):
    alice = _login(db_session, "alice")
    transport, sftp = _connect(running_server, *alice)
    with pytest.raises(OSError):
        with sftp.open("/huge.pdf", "wb") as fh:
            fh.write(b"x" * (1024 * 1024 + 10))
    transport.close()
    assert _ready_meta() == []


def test_failed_logins_are_limited(db_session: Session, running_server):
    username, password = _login(db_session, "alice")
    for _ in range(sftp_server.MAX_FAILED_LOGINS):
        with pytest.raises(paramiko.AuthenticationException):
            _connect(running_server, username, "wrong")
    # Even the right password is refused while the limit holds.
    with pytest.raises(paramiko.AuthenticationException):
        _connect(running_server, username, password)


def test_no_shell_or_exec(db_session: Session, running_server):
    username, password = _login(db_session, "alice")
    transport, _sftp = _connect(running_server, username, password)
    channel = transport.open_session()
    with pytest.raises(paramiko.SSHException):
        channel.exec_command("id")
    transport.close()


def test_host_key_is_created_owner_only(enabled):
    path = enabled / "key"
    key = sftp_server.load_or_create_host_key(str(path))
    assert oct(path.stat().st_mode & 0o777) == "0o600"
    assert sftp_server.load_or_create_host_key(str(path)).fingerprint == key.fingerprint


# ---------------------------------------------------------------------------
# Ingestion
# ---------------------------------------------------------------------------


def _ready_upload(owner: str, filename: str, data: bytes = b"%PDF-1.4") -> str:
    sftp_spool.ensure_dirs()
    upload_id = sftp_spool.new_upload_id()
    Path(sftp_spool.part_path(upload_id)).write_bytes(data)
    sftp_spool.finish_upload(upload_id, owner_id=owner, filename=filename, size=len(data))
    return upload_id


def test_ingest_hands_files_to_the_pipeline_with_owner(enabled):
    from app.tasks import sftp_intake

    _ready_upload("alice", "letter.pdf")
    _ready_upload("bob", "virus.exe")
    with (
        patch.object(sftp_intake, "SETTLE_SECONDS", 0),
        patch.object(sftp_intake, "_enqueue_file") as enqueue,
        patch.object(sftp_intake, "intake_allowed", return_value=True),
        patch.object(sftp_intake, "_quota_allows", return_value=True),
    ):
        result = sftp_intake.ingest_sftp_uploads()
    assert result == {"ingested": 1, "rejected": 1, "waiting": 0}
    path = enqueue.call_args.args[0]
    assert enqueue.call_args.kwargs == {"filename": "letter.pdf", "owner_id": "alice"}
    assert Path(path).read_bytes() == b"%PDF-1.4"
    assert sftp_spool.ready_uploads() == []


def test_ingest_keeps_files_while_quota_is_used_up(enabled):
    from app.tasks import sftp_intake

    _ready_upload("alice", "letter.pdf")
    with (
        patch.object(sftp_intake, "SETTLE_SECONDS", 0),
        patch.object(sftp_intake, "_enqueue_file") as enqueue,
        patch.object(sftp_intake, "intake_allowed", return_value=True),
        patch.object(sftp_intake, "_quota_allows", return_value=False),
    ):
        result = sftp_intake.ingest_sftp_uploads()
    enqueue.assert_not_called()
    assert result["waiting"] == 1
    assert len(sftp_spool.ready_uploads()) == 1


def test_ingest_does_nothing_while_switched_off(enabled, monkeypatch):
    from app.tasks import sftp_intake

    monkeypatch.setattr(settings, "sftp_intake_enabled", False)
    _ready_upload("alice", "letter.pdf")
    assert sftp_intake.ingest_sftp_uploads() == {"ingested": 0, "rejected": 0, "waiting": 0}


def test_spool_is_not_reachable_through_client_paths(enabled):
    assert sftp_server.IntakeSFTPServer.canonicalize("../../etc/passwd") == "/etc/passwd"
    assert sftp_server.IntakeSFTPServer.canonicalize("C:\\x\\..\\y") == "/C:/y"


def test_server_refuses_to_start_when_switched_off(monkeypatch):
    monkeypatch.setattr(settings, "sftp_intake_enabled", False)
    with pytest.raises(SystemExit):
        sftp_server.main()
