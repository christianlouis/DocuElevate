"""FTP and SFTP destinations: connection test, confirmed host keys and delivery (#1812)."""

import contextlib
import ftplib
import os
import socket
import threading
from unittest.mock import MagicMock, patch

import paramiko
import pytest

from app.config import settings
from app.models import IntegrationDirection, UserIntegration
from app.services.file_server_connection import check_file_server
from app.tasks.upload_to_user_integration import _upload_ftp, _upload_sftp
from app.utils.destination_health import REASON_AUTH, classify_destination_error
from app.utils.sftp_client import ChangedHostKey, UnknownHostKey, connect_sftp

LOGIN = {"username": "scanner", "password": "nas-secret"}


class _Session(paramiko.ServerInterface):
    def __init__(self, seen: list[str]) -> None:
        self.seen = seen

    def check_auth_password(self, username, password):
        self.seen.append(password)
        good = (username, password) == (LOGIN["username"], LOGIN["password"])
        return paramiko.AUTH_SUCCESSFUL if good else paramiko.AUTH_FAILED

    def check_channel_request(self, kind, chanid):
        return paramiko.OPEN_SUCCEEDED

    def get_allowed_auths(self, username):
        return "password"


class _Files(paramiko.SFTPServerInterface):
    root = ""

    def _run(self, action, *args):
        try:
            return action(*args) or paramiko.SFTP_OK
        except OSError as exc:
            return paramiko.SFTPServer.convert_errno(exc.errno)

    def _path(self, path):
        return os.path.join(self.root, self.canonicalize(path).lstrip("/"))

    def stat(self, path):
        return self._run(lambda: paramiko.SFTPAttributes.from_stat(os.stat(self._path(path))))

    lstat = stat

    def mkdir(self, path, attr):
        return self._run(os.mkdir, self._path(path))

    def rmdir(self, path):
        return self._run(os.rmdir, self._path(path))

    def open(self, path, flags, attr):
        def opened():
            handle = paramiko.SFTPHandle(flags)
            handle.writefile = handle.readfile = open(self._path(path), "wb")  # noqa: SIM115
            handle.stat = lambda: paramiko.SFTPAttributes.from_stat(os.fstat(handle.writefile.fileno()))
            return handle

        return self._run(opened)


class _Server:
    """A small SFTP server on 127.0.0.1 whose host key can be exchanged."""

    def __init__(self, root) -> None:
        self.key = paramiko.ECDSAKey.generate()
        self.passwords: list[str] = []
        self.root = root
        files = type("Files", (_Files,), {"root": str(root)})
        self.listener = socket.create_server(("127.0.0.1", 0))
        self.port = self.listener.getsockname()[1]
        self.transports: list[paramiko.Transport] = []

        def serve():
            while True:
                try:
                    connection, _address = self.listener.accept()
                except OSError:
                    return
                transport = paramiko.Transport(connection)
                transport.add_server_key(self.key)
                transport.set_subsystem_handler("sftp", paramiko.SFTPServer, files)
                self.transports.append(transport)
                try:
                    transport.start_server(server=_Session(self.passwords), event=threading.Event())
                except paramiko.SSHException:
                    continue

        threading.Thread(target=serve, daemon=True).start()

    def config(self, **extra):
        return {"host": "127.0.0.1", "port": self.port, "folder": "/post", **extra}

    def close(self):
        with contextlib.suppress(OSError):
            self.listener.shutdown(socket.SHUT_RDWR)
        self.listener.close()
        for transport in self.transports:
            transport.close()


@pytest.fixture()
def nas(tmp_path, monkeypatch):
    root = tmp_path / "nas"
    (root / "post").mkdir(parents=True)
    monkeypatch.setattr(settings, "integration_allowed_private_hosts", "127.0.0.1")
    monkeypatch.setattr(settings, "sftp_known_hosts_file", str(tmp_path / "known_hosts"))
    server = _Server(root)
    yield server
    server.close()


def _confirmed(nas, **extra):
    """Return the config after a person confirmed the fingerprint the test showed."""
    shown = check_file_server("SFTP", nas.config(), LOGIN, "en")
    assert shown["code"] == "unknown_host_key"
    return nas.config(host_key=shown["host_key"], **extra)


def _letter(tmp_path) -> str:
    path = tmp_path / "letter.pdf"
    path.write_bytes(b"%PDF-1.4 letter")
    return str(path)


@pytest.mark.unit
class TestSftp:
    def test_unknown_server_shows_its_fingerprint_and_gets_no_password(self, nas):
        result = check_file_server("SFTP", nas.config(), LOGIN, "en")
        assert result["success"] is False
        assert result["code"] == "unknown_host_key"
        assert result["fingerprint"] == nas.key.fingerprint
        assert result["fingerprint"].startswith("SHA256:")
        assert nas.passwords == []

    def test_confirming_once_is_enough_for_the_delivery(self, nas, tmp_path):
        cfg = _confirmed(nas)
        assert check_file_server("SFTP", cfg, LOGIN, "en")["code"] == "ok"
        result = _upload_sftp(_letter(tmp_path), {**cfg, "folder": "/post/2026"}, LOGIN, "task")
        assert result["status"] == "Completed"
        assert (nas.root / "post/2026/letter.pdf").read_bytes() == b"%PDF-1.4 letter"

    def test_unconfirmed_server_stops_the_delivery(self, nas, tmp_path):
        with pytest.raises(UnknownHostKey, match="Test Connection") as error:
            _upload_sftp(_letter(tmp_path), nas.config(), LOGIN, "task")
        assert nas.passwords == []
        assert classify_destination_error(error.value) == REASON_AUTH

    def test_changed_key_stops_test_and_delivery(self, nas, tmp_path):
        cfg = _confirmed(nas)
        nas.key = paramiko.ECDSAKey.generate()
        with pytest.raises(ChangedHostKey, match="different host key"):
            _upload_sftp(_letter(tmp_path), cfg, LOGIN, "task")
        result = check_file_server("SFTP", cfg, LOGIN, "en")
        assert result["code"] == "changed_host_key"
        assert result["fingerprint"] == nas.key.fingerprint
        assert nas.passwords == []

    def test_a_confirmation_does_not_count_for_another_address(self, nas):
        cfg = _confirmed(nas)
        cfg["host_key"] = cfg["host_key"].replace(str(nas.port), "1")
        assert check_file_server("SFTP", cfg, LOGIN, "en")["code"] == "unknown_host_key"
        cfg["host_key"] = "nonsense"
        assert check_file_server("SFTP", cfg, LOGIN, "en")["code"] == "unknown_host_key"

    def test_operator_file_still_works_and_cannot_be_overruled(self, nas):
        line = check_file_server("SFTP", nas.config(), LOGIN, "en")["host_key"]
        with open(settings.sftp_known_hosts_file, "w") as file:
            file.write(line + "\n")
        assert check_file_server("SFTP", nas.config(), LOGIN, "en")["code"] == "ok"
        nas.key = paramiko.ECDSAKey.generate()
        result = check_file_server("SFTP", nas.config(), LOGIN, "en")
        assert result["code"] == "changed_host_key_operator"
        assert "host_key" not in result

    def test_folders(self, nas):
        cfg = _confirmed(nas)
        assert check_file_server("SFTP", {**cfg, "folder": "/post/new/deep"}, LOGIN, "en")["code"] == "folder_new"
        assert check_file_server("SFTP", {**cfg, "folder": "/post/{year}"}, LOGIN, "en")["code"] == "ok"
        assert os.listdir(nas.root / "post") == []
        (nas.root / "file").write_text("x")
        assert check_file_server("SFTP", {**cfg, "folder": "/file"}, LOGIN, "en")["code"] == "invalid_folder"
        with patch.object(_Files, "mkdir", return_value=paramiko.SFTP_PERMISSION_DENIED):
            assert check_file_server("SFTP", {**cfg, "folder": "/other"}, LOGIN, "en")["code"] == "invalid_folder"

    def test_wrong_password_and_unreachable(self, nas):
        cfg = _confirmed(nas)
        result = check_file_server("SFTP", cfg, {**LOGIN, "password": "wrong"}, "en")
        assert result["code"] == "not_authorized"
        assert "wrong" not in result["message"]
        nas.close()
        assert check_file_server("SFTP", cfg, LOGIN, "en")["code"] == "unreachable"

    def test_private_key_login_reaches_the_server(self, nas, tmp_path):
        """The delivery used a key class that newer paramiko versions no longer have."""
        key_file = tmp_path / "id"
        paramiko.ECDSAKey.generate().write_private_key_file(str(key_file))
        creds = {"username": "scanner", "private_key": key_file.read_text()}
        with pytest.raises(paramiko.AuthenticationException):
            connect_sftp(_confirmed(nas), creds)

    def test_blocked_and_incomplete(self, nas, monkeypatch):
        monkeypatch.setattr(settings, "integration_allowed_private_hosts", "")
        with patch("app.services.file_server_connection.connect_sftp") as connect:
            assert check_file_server("SFTP", nas.config(), LOGIN, "en")["code"] == "blocked_host"
            assert check_file_server("SFTP", {}, LOGIN, "en")["code"] == "incomplete"
            assert check_file_server("SFTP", nas.config(), None, "en")["code"] == "incomplete"
        connect.assert_not_called()


@pytest.mark.unit
class TestFtp:
    cfg = {"host": "ftp.example.com", "folder": "/post/new"}

    @pytest.fixture(autouse=True)
    def _public_host(self):
        with patch("app.services.file_server_connection.find_blocked_integration_host", return_value=None):
            yield

    @pytest.fixture()
    def ftp(self):
        with patch("ftplib.FTP_TLS") as tls:
            tls.return_value = MagicMock()
            yield tls.return_value

    def test_results(self, ftp):
        assert check_file_server("FTP", self.cfg, LOGIN, "en")["code"] == "ok"
        ftp.login.assert_called_once_with(user="scanner", passwd="nas-secret")
        # Neither the folder nor its last level exists; the parent does.
        missing = ftplib.error_perm("550 missing")  # noqa: S321 - mocked exception only
        ftp.cwd.side_effect = [missing, None, missing]
        assert check_file_server("FTP", self.cfg, LOGIN, "en")["code"] == "folder_new"
        ftp.mkd.assert_called_once_with("/post/new")
        ftp.rmd.assert_called_once_with("/post/new")
        ftp.cwd.side_effect = missing
        ftp.mkd.side_effect = ftplib.error_perm("550 denied")  # noqa: S321 - mocked exception only
        assert check_file_server("FTP", self.cfg, LOGIN, "en")["code"] == "invalid_folder"
        ftp.login.side_effect = ftplib.error_perm("530 nas-secret")  # noqa: S321 - mocked exception only
        result = check_file_server("FTP", self.cfg, LOGIN, "en")
        assert result["code"] == "not_authorized"
        assert "nas-secret" not in str(result)
        ftp.connect.side_effect = TimeoutError()
        assert check_file_server("FTP", self.cfg, LOGIN, "en")["code"] == "unreachable"

    def test_delivery_signs_in_with_the_name_from_the_form(self, ftp, tmp_path):
        """The form stores the user name with the credentials; the delivery looked for it in the config only."""
        assert _upload_ftp(_letter(tmp_path), self.cfg, LOGIN, "task")["status"] == "Completed"
        ftp.login.assert_called_once_with(user="scanner", passwd="nas-secret")


@pytest.mark.integration
class TestApi:
    def _saved(self, db_session, owner: str, config: str) -> int:
        from app.utils.encryption import encrypt_value

        row = UserIntegration(
            owner_id=owner,
            direction=IntegrationDirection.DESTINATION,
            integration_type="SFTP",
            name="NAS",
            config=config,
            credentials=encrypt_value('{"username": "scanner", "password": "nas-secret"}'),
        )
        db_session.add(row)
        db_session.commit()
        return row.id

    @pytest.fixture()
    def api(self, client):
        from app.api.integrations import _get_owner_id
        from app.main import app

        app.dependency_overrides[_get_owner_id] = lambda: "alice"
        yield client
        app.dependency_overrides.pop(_get_owner_id, None)

    def test_stored_password_goes_only_to_the_stored_server(self, api, db_session):
        saved = self._saved(db_session, "alice", '{"host": "nas.example.com", "port": 22}')
        other = self._saved(db_session, "bob", '{"host": "nas.example.com", "port": 22}')
        body = {"integration_type": "SFTP", "integration_id": saved, "config": {"host": "nas.example.com", "port": 22}}
        with patch("app.api.integrations.check_file_server", return_value={"success": True, "code": "ok"}) as check:
            assert api.post("/api/integrations/test", json=body).json()["code"] == "ok"
            assert check.call_args.args[2]["password"] == "nas-secret"
            evil = {**body, "config": {"host": "evil.example.com", "port": 22}}
            assert api.post("/api/integrations/test", json=evil).json()["code"] == "save_first"
            assert api.post("/api/integrations/test", json={**body, "integration_id": other}).status_code == 404
            assert check.call_count == 1

    def test_saved_destination(self, api, db_session):
        saved = self._saved(db_session, "alice", '{"host": "nas.example.com"}')
        answer = {"success": False, "code": "unreachable", "message": "no answer"}
        with patch("app.api.integrations.check_file_server", return_value=answer):
            assert api.post(f"/api/integrations/{saved}/test").json() == answer
        db_session.expire_all()
        assert db_session.get(UserIntegration, saved).last_error == "no answer"
