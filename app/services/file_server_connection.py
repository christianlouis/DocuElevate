"""Connection test for FTP and SFTP destinations (#1812).

It signs in exactly like the delivery does and leaves nothing behind on the server. A missing folder is created and
removed again, because only that shows whether the first document could create it.
"""

import contextlib
import ftplib
import logging
from typing import Any, cast

from app.models import IntegrationType
from app.utils.i18n import translate
from app.utils.network import find_blocked_integration_host
from app.utils.sftp_client import ChangedHostKey, HostKeyError, connect_sftp

logger = logging.getLogger(__name__)

FILE_SERVER_TYPES = frozenset({IntegrationType.FTP, IntegrationType.SFTP})
TIMEOUT_SECONDS = 10
# Config keys that decide who receives the stored credentials.
TARGET_KEYS = ("host", "port", "username", "use_tls", "known_hosts_file")


def connect_ftp(cfg: dict[str, Any], creds: dict[str, Any], timeout: float = 120) -> ftplib.FTP:
    """Return a signed-in FTP client. Explicit TLS is used unless ``use_tls`` is false. The caller closes it."""
    host = str(cfg.get("host") or "").strip()
    if not host:
        raise ValueError("FTP integration is missing host in config")
    use_tls = cfg.get("use_tls", True)
    ftp: ftplib.FTP = ftplib.FTP_TLS() if use_tls else ftplib.FTP()  # nosec B321  # noqa: S321
    try:
        ftp.connect(host=host, port=int(cfg.get("port") or 21), timeout=timeout)
        ftp.login(user=creds.get("username") or cfg.get("username") or "", passwd=creds.get("password") or "")
        if use_tls:
            cast(ftplib.FTP_TLS, ftp).prot_p()
    except Exception:
        ftp.close()
        raise
    return ftp


def _fixed_part(folder: Any) -> str:
    """Return *folder* up to the first level with a placeholder such as ``{year}``; the rest depends on the document."""
    levels = str(folder or "").split("/")
    fixed = next((index for index, level in enumerate(levels) if "{" in level), len(levels))
    return "/".join(levels[:fixed])


def _levels(folder: str) -> list[str]:
    """Return every level of *folder*, outermost first: ``/a/b`` gives ``/a`` and ``/a/b``."""
    start = "/" if folder.startswith("/") else ""
    parts = [part for part in folder.split("/") if part]
    return [start + "/".join(parts[: index + 1]) for index in range(len(parts))]


def _check_sftp(cfg: dict[str, Any], creds: dict[str, Any]) -> str:
    import stat

    ssh = connect_sftp(cfg, creds, TIMEOUT_SECONDS)
    try:
        sftp = ssh.open_sftp()
        sftp.get_channel().settimeout(TIMEOUT_SECONDS)
        for level in _levels(cfg["folder"]):
            try:
                if not stat.S_ISDIR(sftp.stat(level).st_mode or 0):
                    return "invalid_folder"
            except FileNotFoundError:
                try:
                    sftp.mkdir(level)
                except OSError:
                    return "invalid_folder"
                with contextlib.suppress(OSError):
                    sftp.rmdir(level)
                return "folder_new"
            except OSError:
                return "invalid_folder"
        return "ok"
    finally:
        ssh.close()


def _check_ftp(cfg: dict[str, Any], creds: dict[str, Any]) -> str:
    try:
        ftp = connect_ftp(cfg, creds, TIMEOUT_SECONDS)
    except ftplib.error_perm:
        return "not_authorized"
    try:
        # The delivery first tries the folder below the login folder, then builds it from the top.
        folder = cfg["folder"].strip("/")
        if not folder:
            return "ok"
        try:
            ftp.cwd(folder)
            return "ok"
        except ftplib.error_perm:
            pass
        for level in _levels(f"/{folder}"):
            try:
                ftp.cwd(level)
            except ftplib.error_perm:
                try:
                    ftp.mkd(level)
                except ftplib.error_perm:
                    return "invalid_folder"
                with contextlib.suppress(ftplib.error_perm):
                    ftp.rmd(level)
                return "folder_new"
        return "ok"
    finally:
        ftp.close()


def check_file_server(
    integration_type: str, config: dict[str, Any] | None, credentials: dict[str, Any] | None, locale: str | None
) -> dict[str, Any]:
    """Return a localized result without secrets for an FTP or SFTP destination.

    For a server nobody confirmed yet the result also holds ``fingerprint``, ``key_type`` and ``host_key``, the line
    to store as ``config.host_key`` once the person confirmed it.
    """
    cfg, creds = dict(config or {}), credentials or {}
    cfg["folder"] = _fixed_part(cfg.get("folder"))
    extra: dict[str, Any] = {}
    host = str(cfg.get("host") or "").strip()
    try:
        if not host or not (creds.get("password") or creds.get("private_key")):
            code = "incomplete"
        elif find_blocked_integration_host(integration_type, cfg):
            code = "blocked_host"
        else:
            code = (_check_sftp if integration_type == IntegrationType.SFTP else _check_ftp)(cfg, creds)
    except HostKeyError as exc:
        changed = isinstance(exc, ChangedHostKey)
        code = "changed_host_key" if changed else "unknown_host_key"
        if exc.confirmable:
            extra = {"fingerprint": exc.fingerprint, "key_type": exc.key_type, "host_key": exc.line}
        else:
            code = "changed_host_key_operator"
    except (ValueError, TypeError):
        code = "incomplete"
    except Exception as exc:  # noqa: BLE001
        # Server answers can repeat what was sent, so only the kind of error is logged and nothing is returned.
        is_auth = type(exc).__name__ in {"AuthenticationException", "BadAuthenticationType"}
        code = "not_authorized" if is_auth else "unreachable"
        logger.warning("%s connection test failed: %s", integration_type, type(exc).__name__)
    return {
        "success": code in {"ok", "folder_new"},
        "code": code,
        "message": translate(f"integrations.server_test_{code}", locale, server=host, folder=cfg["folder"] or "/"),
        **extra,
    }
