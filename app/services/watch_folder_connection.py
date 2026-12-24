"""Read-only checks for personal Watch Folders. Never run ingestion or use worker accounts."""

import ftplib
import io
import ipaddress
import json
import os
import re
import ssl
from collections.abc import Callable
from contextlib import closing
from typing import Any
from urllib.parse import quote, urlsplit

import requests

from app.config import settings
from app.utils.dropbox_credentials import resolve_dropbox_oauth_credentials
from app.utils.filename_utils import sanitize_filename
from app.utils.i18n import translate
from app.utils.network import find_blocked_integration_host
from app.utils.onedrive_credentials import onedrive_tenant, resolve_onedrive_app

_TIMEOUT = 10
_CHECK_LOCAL = "_check_local"
_GOOGLE_TOKEN_URI = "https://oauth2.googleapis.com/token"
_Config = dict[str, Any]


def _text(data: _Config, key: str) -> str:
    value = data.get(key)
    if value is None:
        return ""
    if not isinstance(value, str):
        raise ValueError(key)
    return value if value.strip() else ""


def _http_failure(status: int) -> str:
    if status in (401, 403):
        return "not_authorized"
    if status in (400, 404, 409, 410):
        return "invalid_folder"
    return "unreachable"


def _one_container() -> bool:
    """Return whether web app and worker run in the same container (set by docker/lite/entrypoint.sh)."""
    return os.environ.get("DOCUELEVATE_EDITION") == "lite"


def _local(cfg: _Config, creds: _Config) -> str:
    # The worker may have different mounts, so the API only looks at the folder when both share one container.
    path = _text(cfg, "folder_path")
    if not path:
        return "local_missing"
    parts = path.rstrip("/").split("/")
    if (
        not path.startswith("/")
        or len(parts) < 2
        or any(not part or sanitize_filename(part) != part for part in parts[1:])
    ):
        return "local_invalid"
    if not cfg.get(_CHECK_LOCAL):
        return "local_valid"
    # The worker lists the folder and opens its files, so it needs both permissions.
    if not os.path.isdir(path):
        return "local_not_found"
    return "local_ok" if os.access(path, os.R_OK | os.X_OK) else "local_unreadable"


def _dropbox(cfg: _Config, creds: _Config) -> str:
    if not _text(creds, "refresh_token"):
        return "not_authorized"
    app_key, app_secret, refresh_token = resolve_dropbox_oauth_credentials(creds)
    folder = _text(cfg, "folder_path")
    if folder and not folder.startswith(("/", "id:", "ns:")):
        return "invalid_folder"

    import dropbox
    from dropbox.exceptions import ApiError, AuthError, BadInputError

    try:
        with closing(
            dropbox.Dropbox(
                app_key=app_key,
                app_secret=app_secret,
                oauth2_refresh_token=refresh_token,
                timeout=_TIMEOUT,
                max_retries_on_error=0,
                max_retries_on_rate_limit=0,
            )
        ) as client:
            if not folder:
                client.users_get_current_account()
                return "account_ok"
            client.files_list_folder(folder.rstrip("/"), limit=1)
            return "folder_ok"
    except (AuthError, BadInputError):
        return "not_authorized"
    except ApiError as exc:
        return "invalid_folder" if exc.error.is_path() else "unreachable"


def _google_drive(cfg: _Config, creds: _Config) -> str:
    token = _text(creds, "refresh_token")
    info = creds.get("credentials_json")
    if not token and not info:
        return "not_authorized"
    folder = _text(cfg, "folder_id")
    if not folder:
        return "incomplete"

    from google.auth.exceptions import RefreshError
    from google.auth.transport.requests import Request
    from google.oauth2 import service_account
    from google.oauth2.credentials import Credentials
    from googleapiclient.discovery import build
    from googleapiclient.errors import HttpError

    scope = "https://www.googleapis.com/auth/drive.readonly"
    try:
        if token:
            if not settings.google_drive_client_id or not settings.google_drive_client_secret:
                return "incomplete"
            credentials = Credentials(
                None,
                refresh_token=token,
                token_uri=_GOOGLE_TOKEN_URI,
                client_id=settings.google_drive_client_id,
                client_secret=settings.google_drive_client_secret,
                scopes=(_text(creds, "scope") or scope).split(),
            )
            credentials.refresh(Request())
        else:
            if isinstance(info, str):
                info = json.loads(info)
            # Service-account JSON is user input. Do not let it choose a token server.
            if not isinstance(info, dict) or info.get("token_uri") != _GOOGLE_TOKEN_URI:
                return "incomplete"
            account = {key: info.get(key) for key in ("client_email", "private_key", "private_key_id", "token_uri")}
            if not account["client_email"] or not account["private_key"]:
                return "incomplete"
            credentials = service_account.Credentials.from_service_account_info(account, scopes=[scope])
        service = build("drive", "v3", credentials=credentials, cache_discovery=False)
        item = service.files().get(fileId=folder, fields="mimeType,trashed", supportsAllDrives=True).execute()
        if item.get("trashed") or item.get("mimeType") != "application/vnd.google-apps.folder":
            return "invalid_folder"
        return "folder_ok"
    except RefreshError:
        return "not_authorized"
    except HttpError as exc:
        return _http_failure(exc.resp.status)


def _onedrive(cfg: _Config, creds: _Config) -> str:
    token = _text(creds, "refresh_token")
    if not token:
        return "not_authorized"
    # Without app credentials this raises a ValueError, which the caller reports as "incomplete".
    client_id, secret = resolve_onedrive_app(creds)
    folder = _text(cfg, "folder_path")
    if not folder:
        return "incomplete"
    response = requests.post(
        f"https://login.microsoftonline.com/{onedrive_tenant(cfg, creds)}/oauth2/v2.0/token",
        data={
            "grant_type": "refresh_token",
            "refresh_token": token,
            "client_id": client_id,
            "client_secret": secret,
            "scope": "https://graph.microsoft.com/.default",
        },
        timeout=_TIMEOUT,
        allow_redirects=False,
    )
    if response.status_code != 200:
        return "not_authorized" if response.status_code in (400, 401, 403) else "unreachable"
    access_token = response.json().get("access_token")
    if not access_token:
        return "not_authorized"
    url = "https://graph.microsoft.com/v1.0/me/drive/root"
    path = quote(folder.strip("/"))
    response = requests.get(
        f"{url}:/{path}" if path else url,
        headers={"Authorization": f"Bearer {access_token}"},
        params={"$select": "folder"},
        timeout=_TIMEOUT,
        allow_redirects=False,
    )
    if response.status_code != 200:
        return _http_failure(response.status_code)
    return "folder_ok" if response.json().get("folder") is not None else "invalid_folder"


def _valid_url(url: str) -> bool:
    parsed = urlsplit(url)
    return bool(
        parsed.scheme in ("http", "https")
        and parsed.hostname
        and parsed.username is None
        and parsed.port != 0
        and not parsed.query
        and not parsed.fragment
        and "\\" not in url
        and not any(ord(char) < 32 for char in url)
    )


def _s3(cfg: _Config, creds: _Config) -> str:
    bucket, endpoint = _text(cfg, "bucket"), _text(cfg, "endpoint_url")
    if not bucket or (endpoint and not _valid_url(endpoint)):
        return "incomplete"
    key, secret = _text(creds, "access_key_id"), _text(creds, "secret_access_key")
    if not key or not secret:
        return "incomplete" if key or secret else "not_authorized"
    if find_blocked_integration_host("WATCH_FOLDER", cfg):
        return "blocked_host"

    import boto3
    from botocore.config import Config
    from botocore.exceptions import ClientError

    try:
        client = boto3.client(
            "s3",
            region_name=_text(cfg, "region") or "us-east-1",
            aws_access_key_id=key,
            aws_secret_access_key=secret,
            endpoint_url=endpoint or None,
            config=Config(connect_timeout=_TIMEOUT, read_timeout=_TIMEOUT, retries={"max_attempts": 0}),
        )
        # Prefixes are filters, not directories. An empty listing is a valid result.
        with closing(client):
            client.list_objects_v2(Bucket=bucket, Prefix=_text(cfg, "prefix"), MaxKeys=1)
        return "bucket_ok"
    except ClientError as exc:
        code = exc.response.get("Error", {}).get("Code")
        if code in ("NoSuchBucket", "InvalidBucketName", "404"):
            return "invalid_bucket"
        if code in ("AccessDenied", "InvalidAccessKeyId", "SignatureDoesNotMatch", "ExpiredToken", "403"):
            return "not_authorized"
        return "unreachable"


def _dav(cfg: _Config, creds: _Config) -> str:
    from defusedxml import ElementTree

    url = _text(cfg, "url")
    if not _valid_url(url):
        return "incomplete"
    user, password = _text(creds, "username"), _text(creds, "password")
    if not user or not password:
        return "incomplete" if user or password else "not_authorized"
    if find_blocked_integration_host("WATCH_FOLDER", cfg):
        return "blocked_host"
    folder = _text(cfg, "folder_path").strip("/")
    if ".." in folder.split("/"):
        return "invalid_folder"
    target = url.rstrip("/") + "/" + (quote(folder) + "/" if folder else "")
    response = requests.request(
        "PROPFIND",
        target,
        auth=(user, password),
        headers={"Depth": "0", "Content-Type": "application/xml"},
        data=b'<propfind xmlns="DAV:"><prop><resourcetype/></prop></propfind>',
        timeout=_TIMEOUT,
        allow_redirects=False,
    )
    if response.status_code not in (200, 207):
        return _http_failure(response.status_code)
    root = ElementTree.fromstring(response.content)  # noqa: S314 - defusedxml
    # A 207 can include an authentication failure or a missing property.
    resource = root.find("{DAV:}response")
    if root.tag != "{DAV:}multistatus" or resource is None:
        return "unreachable"
    propstat = resource.find("{DAV:}propstat")
    status = (resource if propstat is None else propstat).findtext("{DAV:}status", "").split()
    if len(status) < 2 or not status[1].isdigit():
        return "unreachable"
    if status[1] != "200":
        return _http_failure(int(status[1]))
    collection = resource.find("{DAV:}propstat/{DAV:}prop/{DAV:}resourcetype/{DAV:}collection")
    return "folder_ok" if collection is not None else "invalid_folder"


def _transfer(cfg: _Config, creds: _Config) -> str:
    sftp = cfg["source_type"] == "sftp"
    host = _text(cfg, "host")
    if ":" in host:
        # Reject host:port syntax. The port has its own field.
        host = str(ipaddress.IPv6Address(host))
    port = int(cfg.get("port", 22 if sftp else 21))
    if not re.fullmatch(r"[a-zA-Z0-9._:-]+", host) or not 1 <= port <= 65535:
        return "incomplete"
    user = _text(creds, "username") or _text(cfg, "username")
    password = _text(creds, "password")
    private_key = _text(creds, "private_key") if sftp else ""
    if not user or not (password or private_key):
        return "incomplete" if user or password or private_key else "not_authorized"
    folder = _text(cfg, "folder_path") or _text(cfg, "folder") or "."
    if find_blocked_integration_host("WATCH_FOLDER", cfg):
        return "blocked_host"
    if sftp:
        return _sftp(host, port, user, password, folder, private_key, _text(creds, "private_key_passphrase"))

    ftp: ftplib.FTP
    if cfg.get("use_tls") is False:
        ftp = ftplib.FTP()  # noqa: S321 - explicit plaintext opt-in only
    else:
        ftp = ftplib.FTP_TLS(context=ssl.create_default_context())  # noqa: S321
    with closing(ftp):
        ftp.connect(host, port, timeout=_TIMEOUT)
        try:
            ftp.login(user, password)
        except ftplib.error_perm:
            return "not_authorized"
        try:
            ftp.cwd(folder)
        except ftplib.error_perm:
            return "invalid_folder"
    return "folder_ok"


def _sftp(host: str, port: int, user: str, password: str, folder: str, key: str, passphrase: str) -> str:
    import paramiko

    pkey = None
    if key:
        for key_type in (paramiko.Ed25519Key, paramiko.RSAKey, paramiko.ECDSAKey):
            try:
                pkey = key_type.from_private_key(io.StringIO(key), password=passphrase or None)
                break
            except (paramiko.SSHException, ValueError):
                continue
        if pkey is None:
            return "incomplete"

    with closing(paramiko.SSHClient()) as ssh:
        if settings.sftp_known_hosts_file:
            ssh.load_host_keys(settings.sftp_known_hosts_file)
        else:
            ssh.load_system_host_keys()
        ssh.set_missing_host_key_policy(paramiko.RejectPolicy())
        try:
            ssh.connect(
                hostname=host,
                port=port,
                username=user,
                password=password or None,
                pkey=pkey,
                allow_agent=False,
                look_for_keys=False,
                timeout=_TIMEOUT,
                banner_timeout=_TIMEOUT,
                auth_timeout=_TIMEOUT,
                channel_timeout=_TIMEOUT,
            )
        except paramiko.AuthenticationException:
            return "not_authorized"
        with closing(ssh.open_sftp()) as client:
            client.get_channel().settimeout(_TIMEOUT)
            try:
                client.chdir(folder)
            except (FileNotFoundError, NotADirectoryError, PermissionError, paramiko.SFTPError):
                return "invalid_folder"
    return "folder_ok"


_CHECKS: dict[str, Callable[[_Config, _Config], str]] = {
    "local": _local,
    "dropbox": _dropbox,
    "google_drive": _google_drive,
    "onedrive": _onedrive,
    "s3": _s3,
    "nextcloud": _dav,
    "webdav": _dav,
    "ftp": _transfer,
    "sftp": _transfer,
}


def check_watch_folder(
    config: _Config | None, credentials: _Config | None, locale: str, *, is_admin: bool = False
) -> dict[str, Any]:
    """Return a localized, secret-free result for a saved or proposed Watch Folder.

    Whether a local folder exists is only told to administrators, and only in the one-container image, where web app
    and worker see the same files. Everyone else gets a check of the path format.
    """
    cfg = config if isinstance(config, dict) else {}
    source = str(cfg.get("source_type", "local")).lower()
    provider, code = "", "unknown_source"
    check = _CHECKS.get(source)
    if check:
        provider = translate(f"integrations.source_{source}", locale)
        try:
            code = check(
                {**cfg, "source_type": source, _CHECK_LOCAL: is_admin and _one_container()},
                credentials if isinstance(credentials, dict) else {},
            )
        except (ValueError, TypeError):
            code = "incomplete"
        except ImportError:
            code = "unavailable"
        except Exception:
            # SDK errors can include credentials, raw URLs, paths and response bodies.
            code = "unreachable"
    return {
        "success": code in {"folder_ok", "account_ok", "bucket_ok", "local_valid", "local_ok"},
        "code": code,
        "message": translate(f"integrations.watch_test_{code}", locale, provider=provider),
    }
