"""One way to sign in to a person's own SFTP server: connection test, delivery and clean-up use it.

A server is trusted when its host key was confirmed for this destination (config key ``host_key``, one
``known_hosts`` line), or when the operator's ``SFTP_KNOWN_HOSTS_FILE`` or the system's ``known_hosts`` holds it.
Nothing is trusted silently: an unknown or changed key stops the connection before any credentials are sent.
"""

import io
import logging
import os
from typing import Any

from app.config import settings

logger = logging.getLogger(__name__)

HOST_KEY_CONFIG = "host_key"


class HostKeyError(Exception):
    """The server showed a host key that is not trusted."""

    def __init__(self, message: str, server: str, key: Any, *, confirmable: bool) -> None:
        super().__init__(message)
        self.fingerprint = str(key.fingerprint)
        self.key_type = str(key.get_name())
        self.line = f"{server} {key.get_name()} {key.get_base64()}"
        # False when the operator's own file contradicts the server: a user must not overrule that.
        self.confirmable = confirmable


class UnknownHostKey(HostKeyError):
    """Nobody has confirmed this server yet."""


class ChangedHostKey(HostKeyError):
    """The server shows another key than the confirmed one."""


class _RaiseUnknown:
    """Host key policy that refuses and says which key the server showed (paramiko only calls this method)."""

    def missing_host_key(self, _client: Any, hostname: str, key: Any) -> None:
        raise UnknownHostKey(
            f"The SFTP server {hostname} is not confirmed yet. Edit this destination, press Test Connection "
            "and confirm the fingerprint.",
            hostname,
            key,
            confirmable=True,
        )


def server_name(host: str, port: int) -> str:
    """Return the name of a server as ``known_hosts`` files write it."""
    return host if port == 22 else f"[{host}]:{port}"


def _confirmed_entry(cfg: dict[str, Any], server: str) -> Any | None:
    """Return the host key confirmed for this destination, if it belongs to *server*."""
    line = cfg.get(HOST_KEY_CONFIG)
    if not isinstance(line, str) or not line.strip():
        return None
    from paramiko.hostkeys import HostKeyEntry, InvalidHostKey

    try:
        entry = HostKeyEntry.from_line(line.strip())
    except InvalidHostKey:
        return None
    # After a change of host or port the old confirmation says nothing about the new server.
    return entry if entry and entry.key and entry.hostnames == [server] else None


def _load_known_hosts(ssh: Any, cfg: dict[str, Any]) -> None:
    path = settings.sftp_known_hosts_file or cfg.get("known_hosts_file")
    if not path:
        ssh.load_system_host_keys()
    elif os.path.exists(path):
        ssh.load_host_keys(path)
    else:
        logger.info("The configured known_hosts file does not exist yet; no server is trusted through it")


def _private_key(text: str, passphrase: str) -> Any:
    import paramiko

    for key_type in (paramiko.RSAKey, paramiko.Ed25519Key, paramiko.ECDSAKey):
        try:
            return key_type.from_private_key(io.StringIO(text), password=passphrase or None)
        except (paramiko.SSHException, ValueError):
            continue
    raise ValueError("SFTP private_key could not be parsed")


def connect_sftp(cfg: dict[str, Any], creds: dict[str, Any], timeout: float = 30) -> Any:
    """Return a signed-in ``paramiko.SSHClient`` for a destination. The caller closes it.

    Raises:
        ValueError: The settings are incomplete.
        UnknownHostKey: Nobody confirmed this server yet.
        ChangedHostKey: The server shows another host key than the confirmed one.
    """
    import paramiko

    host = str(cfg.get("host") or "").strip()
    if not host:
        raise ValueError("SFTP integration is missing host in config")
    port = int(cfg.get("port") or 22)
    password, private_key = creds.get("password") or "", creds.get("private_key") or ""
    if not password and not private_key:
        raise ValueError("SFTP integration requires password or private_key in credentials")
    kwargs: dict[str, Any] = (
        {"pkey": _private_key(private_key, creds.get("private_key_passphrase") or "")}
        if private_key
        else {"password": password}
    )

    server = server_name(host, port)
    ssh = paramiko.SSHClient()
    confirmed = _confirmed_entry(cfg, server)
    if confirmed is not None:
        ssh.get_host_keys().add(server, confirmed.key.get_name(), confirmed.key)
    else:
        _load_known_hosts(ssh, cfg)
    ssh.set_missing_host_key_policy(_RaiseUnknown())  # type: ignore[arg-type]
    try:
        ssh.connect(
            hostname=host,
            port=port,
            username=creds.get("username") or cfg.get("username") or "",
            # Never offer the keys of this machine to a server somebody typed in.
            allow_agent=False,
            look_for_keys=False,
            timeout=timeout,
            banner_timeout=timeout,
            auth_timeout=timeout,
            **kwargs,
        )
    except paramiko.BadHostKeyException as exc:
        ssh.close()
        raise ChangedHostKey(
            f"The SFTP server {server} shows a different host key than the confirmed one. Nothing was sent. "
            "If the server was set up again, edit this destination, press Test Connection and confirm the new "
            "fingerprint. Otherwise somebody may be in between.",
            server,
            exc.key,
            confirmable=confirmed is not None,
        ) from exc
    except Exception:
        ssh.close()
        raise
    return ssh
