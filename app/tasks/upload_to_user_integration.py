#!/usr/bin/env python3
"""
Upload dispatcher for user-specific destination integrations.

This module provides a Celery task that uploads a processed document to a
specific ``UserIntegration`` record using that integration's own stored
config and decrypted credentials — instead of the global application settings.

It is the per-destination counterpart of :func:`send_to_all_destinations`
and is dispatched by :func:`send_to_user_destinations` once per active
DESTINATION integration that belongs to the document's owner.

Credential shapes per integration type (mirrors the UserIntegration docstring):

DROPBOX     credentials = {"refresh_token", "app_key", "app_secret"}
            config      = {"folder": "/DocuElevate"}

S3          credentials = {"access_key_id", "secret_access_key"}
            config      = {"bucket", "region", "endpoint_url", "folder_prefix"}

GOOGLE_DRIVE
  OAuth     credentials = {"refresh_token", "scope"}; provider app
            client_id/client_secret come from operator settings
            config      = {"folder_id"}
  SA        credentials = {"credentials_json"}
            config      = {"folder_id"}

ONEDRIVE    credentials = {"client_id", "client_secret", "refresh_token"}
            config      = {"folder_path", "tenant_id"}

BOX         credentials = {"refresh_token", "access_token", "expires_at"}; written and
            renewed only by :mod:`app.utils.box_client`
            config      = {"folder_path"}

AZURE_STORAGE
            credentials = {"access_key"}   (account key or shared access signature)
            config      = {"account_name", "container", "folder_prefix"}

WEBDAV /
NEXTCLOUD   credentials = {"username", "password"}
            config      = {"url", "folder"}

FTP         credentials = {"password"}
            config      = {"host", "username", "port", "folder", "use_tls"}

SFTP        credentials = {"password"} or {"private_key"}
            config      = {"host", "username", "port", "folder"}

EMAIL       credentials = {"username", "password"}
            config      = {"host", "username", "port", "recipient",
                           "use_tls", "sender", "sender_name"}

PAPERLESS   credentials = {"api_token"}
            config      = {"host"}

OUTGOING_WEBHOOK
            credentials = {"headers": {name: value}, "signing_key"}
            config      = see :mod:`app.utils.outgoing_webhook`

RCLONE      credentials = {"rclone_conf"}   (full rclone config file text)
            config      = {"remote": "myremote:", "folder": "dest/path"}
"""

import ftplib  # nosec B402
import hashlib
import json
import logging
import os
import subprocess  # nosec B404
import time
from datetime import datetime, timezone
from typing import Any
from urllib.parse import urljoin, urlsplit

from app.celery_app import celery
from app.config import settings
from app.database import SessionLocal
from app.models import DestinationDeliveryPart, FileRecord, IntegrationDirection, IntegrationType, UserIntegration
from app.tasks.retry_config import UploadTaskWithRetry
from app.tasks.upload_to_notion import NotionPageCreationUncertain, NotionWorkspaceLimitError, upload_to_notion
from app.utils import destination_health
from app.utils.agent_sidecar import SIDECAR_TYPES, sidecar_enabled
from app.utils.box_client import BoxClient, bound_credentials
from app.utils.branding import instance_brand
from app.utils.destination_links import build_destination_link, record_destination_link
from app.utils.destination_rules import NO_TRIBE_CONSENT, blocking_rule, skip_message, tribe_blocked
from app.utils.dropbox_credentials import resolve_dropbox_oauth_credentials
from app.utils.encryption import decrypt_value
from app.utils.folder_template import resolve_destination_config
from app.utils.logging import log_task_progress
from app.utils.network import find_blocked_integration_host
from app.utils.outgoing_webhook import PayloadError, is_tribe_webhook, with_level_limit
from app.utils.pdf_delivery import SmallerCopyNeeded, delivery_path, discard_delivery_copies, size_message
from app.utils.project_delivery import NOT_IN_PROJECT
from app.utils.project_delivery import blocked as project_blocked
from app.utils.receipt_inbox import PATTERN_KEY, SKIPPED_REASON, attachment_name, confirmed_item, is_receipt_inbox
from app.utils.signed_pdf import add_page, deliver_whole

logger = logging.getLogger(__name__)

# Maximum characters to store in UserIntegration.last_error
_MAX_ERROR_LENGTH = 500


class DestinationSizeLimitError(ValueError):
    """A destination cannot accept the serialized delivery size."""


class DestinationDeliveryUncertain(RuntimeError):
    """SMTP outcome is not safe to replay automatically."""


def _smtp_refusal_error(refused: dict[Any, Any]) -> Exception:
    """Classify recipient refusal without ever falling back or retrying inline."""
    if any(str(value[0]) == "552" for value in refused.values() if isinstance(value, tuple) and value):
        return DestinationSizeLimitError("SMTP refused the message as too large")
    return DestinationDeliveryUncertain("SMTP returned refused recipients; delivery outcome is uncertain")


def _email_content_hash(file_path: str) -> str:
    """Return the immutable source-content identity used by the email ledger."""
    with open(file_path, "rb") as original:
        return hashlib.sha256(original.read()).hexdigest()


def _assert_email_delivery_plan_is_safe(
    *, file_id: int, integration_id: int, content_hash: str, policy_hash: str
) -> None:
    """Do not create a different email plan after a delivery may have happened.

    A split plan and its original/link alternatives intentionally have distinct
    policy hashes.  Looking up only the new hash would therefore permit a
    changed cap or mode to duplicate pages already accepted under the old plan.
    """
    with SessionLocal() as db:
        prior_rows = (
            db.query(DestinationDeliveryPart)
            .filter_by(file_id=file_id, integration_id=integration_id, content_hash=content_hash)
            .filter(DestinationDeliveryPart.status.in_(("accepted", "sending", "unknown")))
            .all()
        )
        if any(row.policy_hash != policy_hash for row in prior_rows):
            raise DestinationDeliveryUncertain(
                "Email delivery plan changed after a prior delivery attempt; resend suppressed"
            )


def _effective_size_config(cfg: dict[str, Any], file_record: FileRecord | None) -> dict[str, Any]:
    """Apply a source override only when provenance came from the DB ledger."""
    if file_record is None or file_record.source_integration_id is None:
        return cfg
    overrides = cfg.get("size_policy_overrides")
    if not isinstance(overrides, dict):
        return cfg
    override = overrides.get(str(file_record.source_integration_id))
    if override is None:
        override = overrides.get(file_record.source_integration_id)
    if isinstance(override, str):
        override = {"size_policy": override}
    if not isinstance(override, dict):
        return cfg
    merged = dict(cfg)
    for key in ("size_policy", "oversize_policy", "optimize_pdf", "lossless_optimize", "shrink_pdf"):
        if key in override:
            merged[key] = override[key]
    return merged


def _user_facing_upload_error(integration_type: str, error_message: str) -> str:
    """Return a safe, actionable error for integration cards and progress UI."""
    if integration_type == IntegrationType.VECTOR_DATABASE:
        return "Document search indexing failed. Test this integration and verify the AI settings."
    return error_message


# ---------------------------------------------------------------------------
# Per-type upload helpers
# ---------------------------------------------------------------------------


def _upload_dropbox(file_path: str, cfg: dict[str, Any], creds: dict[str, Any], task_id: str) -> dict[str, Any]:
    """Upload *file_path* to Dropbox using per-user OAuth credentials."""
    import dropbox

    app_key, app_secret, refresh_token = resolve_dropbox_oauth_credentials(creds)

    dbx = dropbox.Dropbox(app_key=app_key, app_secret=app_secret, oauth2_refresh_token=refresh_token)

    remote_folder = cfg.get("folder", "/DocuElevate").rstrip("/")
    filename = os.path.basename(file_path)
    remote_path = f"{remote_folder}/{filename}"
    if not remote_path.startswith("/"):
        remote_path = "/" + remote_path

    file_size = os.path.getsize(file_path)
    with open(file_path, "rb") as fh:
        if file_size > 10 * 1024 * 1024:
            chunk_size = 4 * 1024 * 1024
            session_start = dbx.files_upload_session_start(fh.read(chunk_size))
            cursor = dropbox.files.UploadSessionCursor(session_start.session_id, fh.tell())
            while fh.tell() < file_size:
                if (file_size - fh.tell()) <= chunk_size:
                    dbx.files_upload_session_finish(
                        fh.read(chunk_size),
                        cursor,
                        dropbox.files.CommitInfo(path=remote_path, mode=dropbox.files.WriteMode.overwrite),
                    )
                else:
                    dbx.files_upload_session_append_v2(fh.read(chunk_size), cursor)
                    cursor.offset = fh.tell()
        else:
            dbx.files_upload(fh.read(), remote_path, mode=dropbox.files.WriteMode.overwrite)

    logger.info("[%s] Dropbox upload complete: %s", task_id, remote_path)
    return {"status": "Completed", "dropbox_path": remote_path}


def _upload_s3(file_path: str, cfg: dict[str, Any], creds: dict[str, Any], task_id: str) -> dict[str, Any]:
    """Upload *file_path* to Amazon S3 (or S3-compatible) using per-user credentials."""
    import boto3
    from botocore.exceptions import ClientError

    bucket = cfg.get("bucket") or ""
    region = cfg.get("region") or "us-east-1"
    endpoint_url = cfg.get("endpoint_url") or None
    folder_prefix = cfg.get("folder_prefix") or ""
    storage_class = cfg.get("storage_class") or "STANDARD"

    access_key = creds.get("access_key_id") or ""
    secret_key = creds.get("secret_access_key") or ""

    if not bucket:
        raise ValueError("S3 integration is missing bucket in config")
    if not (access_key and secret_key):
        raise ValueError("S3 integration is missing access_key_id or secret_access_key in credentials")

    client_kwargs: dict[str, Any] = {
        "region_name": region,
        "aws_access_key_id": access_key,
        "aws_secret_access_key": secret_key,
    }
    if endpoint_url:
        client_kwargs["endpoint_url"] = endpoint_url

    s3 = boto3.client("s3", **client_kwargs)

    filename = os.path.basename(file_path)
    s3_key = f"{folder_prefix.rstrip('/')}/{filename}" if folder_prefix else filename

    try:
        s3.upload_file(file_path, bucket, s3_key, ExtraArgs={"StorageClass": storage_class})
    except ClientError as exc:
        raise RuntimeError(f"S3 upload failed: {exc}") from exc

    logger.info("[%s] S3 upload complete: s3://%s/%s", task_id, bucket, s3_key)
    return {"status": "Completed", "s3_bucket": bucket, "s3_key": s3_key}


def _upload_google_drive(file_path: str, cfg: dict[str, Any], creds: dict[str, Any], task_id: str) -> dict[str, Any]:
    """Upload *file_path* to Google Drive using per-user OAuth or service-account credentials."""
    from googleapiclient.discovery import build
    from googleapiclient.http import MediaFileUpload

    from app.tasks.upload_to_google_drive import extract_metadata_from_file, truncate_property_value

    folder_id = cfg.get("folder_id") or ""
    filename = os.path.basename(file_path)

    # Prefer OAuth credentials (client_id + client_secret + refresh_token)
    client_id = settings.google_drive_client_id or ""
    client_secret = settings.google_drive_client_secret or ""
    refresh_token = creds.get("refresh_token") or ""
    scope = creds.get("scope") or "https://www.googleapis.com/auth/drive.file"
    credentials_json = creds.get("credentials_json") or ""

    if client_id and client_secret and refresh_token:
        from google.auth.transport.requests import Request
        from google.oauth2.credentials import Credentials as OAuthCredentials

        google_creds = OAuthCredentials(
            None,
            refresh_token=refresh_token,
            token_uri="https://oauth2.googleapis.com/token",
            client_id=client_id,
            client_secret=client_secret,
            scopes=[scope],
        )
        google_creds.refresh(Request())
        service = build("drive", "v3", credentials=google_creds)
    elif credentials_json:
        from google.oauth2.service_account import Credentials as SACredentials

        creds_dict = json.loads(credentials_json)
        sa_creds = SACredentials.from_service_account_info(creds_dict, scopes=["https://www.googleapis.com/auth/drive"])
        service = build("drive", "v3", credentials=sa_creds)
    else:
        raise ValueError("Google Drive integration requires either OAuth credentials or credentials_json")

    file_metadata: dict[str, Any] = {"name": filename}
    if folder_id:
        file_metadata["parents"] = [folder_id]

    if cfg.get("include_metadata", True):
        metadata = extract_metadata_from_file(file_path)
        if metadata:
            properties = {}
            for key, value in metadata.items():
                if not isinstance(value, (dict, list)):
                    properties[key] = truncate_property_value(key, value)
            file_metadata["properties"] = properties
            file_metadata["appProperties"] = {"docuelevate": "true"}
            file_metadata["description"] = "Document Metadata:\n\n```json\n" + json.dumps(metadata, indent=2) + "\n```"

    media = MediaFileUpload(file_path, mimetype="application/pdf", resumable=True)
    file_obj = (
        service.files()
        .create(
            body=file_metadata,
            media_body=media,
            fields="id,name,webViewLink,properties,appProperties,description",
        )
        .execute()
    )

    gdrive_id = file_obj.get("id")
    web_link = file_obj.get("webViewLink")
    logger.info("[%s] Google Drive upload complete: %s (%s)", task_id, gdrive_id, web_link)
    return {"status": "Completed", "google_drive_file_id": gdrive_id, "web_link": web_link}


def _drive_item_web_url(response: Any) -> str | None:
    """Return the ``webUrl`` of the driveItem in a final Graph upload response, if any."""
    if getattr(response, "status_code", None) not in (200, 201):
        return None
    try:
        body = response.json()
    except Exception:  # noqa: BLE001
        return None
    url = body.get("webUrl") if isinstance(body, dict) else None
    return url if isinstance(url, str) else None


def _upload_onedrive(
    file_path: str, cfg: dict[str, Any], creds: dict[str, Any], task_id: str, *, integration_id: int | None = None
) -> dict[str, Any]:
    """Upload *file_path* to OneDrive using per-user MSAL credentials."""
    import urllib.parse

    import msal
    import requests as _requests

    from app.utils.onedrive_credentials import keep_renewed_token, onedrive_tenant, resolve_onedrive_app

    client_id, client_secret = resolve_onedrive_app(creds)
    refresh_token = creds.get("refresh_token") or ""
    tenant = onedrive_tenant(cfg, creds)
    folder_path = (cfg.get("folder_path") or "").strip("/")

    scopes = ["https://graph.microsoft.com/.default"]
    msal_app = msal.ConfidentialClientApplication(
        client_id=client_id,
        client_credential=client_secret,
        authority=f"https://login.microsoftonline.com/{tenant}",
    )

    if refresh_token:
        token_resp = msal_app.acquire_token_by_refresh_token(refresh_token=refresh_token, scopes=scopes)
    else:
        token_resp = msal_app.acquire_token_for_client(scopes=scopes)

    if "access_token" not in token_resp:
        raise ValueError(f"OneDrive token acquisition failed: {token_resp.get('error_description', 'unknown')}")
    if refresh_token:
        keep_renewed_token(integration_id, refresh_token, token_resp.get("refresh_token"))

    access_token = token_resp["access_token"]
    filename = os.path.basename(file_path)

    # Build upload-session URL
    if folder_path:
        folder_path = folder_path.strip("/")
        encoded_path = "/".join(urllib.parse.quote(p) for p in folder_path.split("/"))
        encoded_file = urllib.parse.quote(filename)
        item_path = f"/root:/{encoded_path}/{encoded_file}:/createUploadSession"
    else:
        encoded_file = urllib.parse.quote(filename)
        item_path = f"/root:/{encoded_file}:/createUploadSession"

    session_url = f"https://graph.microsoft.com/v1.0/me/drive{item_path}"
    headers = {"Authorization": f"Bearer {access_token}", "Content-Type": "application/json"}
    resp = _requests.post(
        session_url, headers=headers, json={"item": {"@microsoft.graph.conflictBehavior": "replace"}}, timeout=30
    )
    resp.raise_for_status()
    upload_url = resp.json()["uploadUrl"]

    file_size = os.path.getsize(file_path)
    chunk_size = 10 * 1024 * 1024
    web_url: str | None = None
    with open(file_path, "rb") as fh:
        chunk_num = 0
        while True:
            chunk = fh.read(chunk_size)
            if not chunk:
                break
            start = chunk_num * chunk_size
            end = start + len(chunk) - 1
            upload_headers = {
                "Content-Length": str(len(chunk)),
                "Content-Range": f"bytes {start}-{end}/{file_size}",
            }
            upload_resp = _requests.put(upload_url, headers=upload_headers, data=chunk, timeout=120)
            # 200 OK: the last chunk replaced an existing item (conflictBehavior=replace).
            if upload_resp.status_code not in (200, 201, 202):
                raise RuntimeError(f"OneDrive chunk upload failed: {upload_resp.status_code}")
            web_url = _drive_item_web_url(upload_resp) or web_url
            chunk_num += 1

    logger.info("[%s] OneDrive upload complete: %s/%s", task_id, folder_path, filename)
    return {"status": "Completed", "onedrive_folder": folder_path, "filename": filename, "web_url": web_url}


def _upload_box(file_path: str, cfg: dict[str, Any], creds: dict[str, Any], task_id: str) -> dict[str, Any]:
    """Upload *file_path* to the person's own Box account."""
    client = BoxClient(creds)
    file_id = client.upload(client.ensure_folder(cfg.get("folder_path")), file_path)
    logger.info("[%s] Box upload complete: file %s", task_id, file_id)
    return {"status": "Completed", "box_file_id": file_id, "web_url": f"https://app.box.com/file/{file_id}"}


def _upload_azure_storage(file_path: str, cfg: dict[str, Any], creds: dict[str, Any], task_id: str) -> dict[str, Any]:
    """Upload *file_path* to a container of an Azure storage account."""
    from app.utils.azure_storage import upload_file

    name = upload_file(file_path, cfg, creds)
    logger.info("[%s] Azure Storage upload complete: %s", task_id, name)
    return {"status": "Completed", "azure_blob": name}


def _create_webdav_folders(base_url: str, folder: str, auth: tuple[str, str], verify_ssl: bool) -> None:
    """Create *folder* below *base_url*, one level at a time. An existing level answers 405, which is fine."""
    import requests as _requests

    current = base_url.rstrip("/") + "/"
    for part in folder.strip("/").split("/"):
        if not part:
            continue
        current = f"{current}{part}/"
        _requests.request("MKCOL", current, auth=auth, verify=verify_ssl, timeout=30)


def webdav_address(cfg: dict[str, Any], filename: str) -> str:
    """Return the address of *filename* in the folder of a WebDAV destination."""
    target = urljoin((cfg.get("url") or "").rstrip("/") + "/", (cfg.get("folder") or "").lstrip("/"))
    if not target.endswith("/"):
        target += "/"
    return urljoin(target, filename)


def _upload_webdav(file_path: str, cfg: dict[str, Any], creds: dict[str, Any], task_id: str) -> dict[str, Any]:
    """Upload *file_path* to a WebDAV server using per-user credentials."""
    import requests as _requests

    url = cfg.get("url") or ""
    folder = cfg.get("folder") or ""
    username = creds.get("username") or ""
    password = creds.get("password") or ""
    verify_ssl = cfg.get("verify_ssl", True)

    if not url:
        raise ValueError("WebDAV integration is missing url in config")

    dest = webdav_address(cfg, os.path.basename(file_path))

    def _put() -> _requests.Response:
        with open(file_path, "rb") as fh:
            return _requests.put(dest, auth=(username, password), data=fh, verify=verify_ssl, timeout=120)

    resp = _put()
    if resp.status_code in (404, 409) and folder.strip("/"):
        # The folder is missing: WebDAV answers 409, Nextcloud 404. Create it and try once more.
        _create_webdav_folders(url, folder, (username, password), verify_ssl)
        resp = _put()

    if resp.status_code not in (200, 201, 204):
        raise RuntimeError(f"WebDAV upload failed: {resp.status_code} {resp.text[:200]}")

    logger.info("[%s] WebDAV upload complete: %s", task_id, dest)
    return {"status": "Completed", "webdav_url": dest}


def _upload_nextcloud(file_path: str, cfg: dict[str, Any], creds: dict[str, Any], task_id: str) -> dict[str, Any]:
    """Upload *file_path* to Nextcloud (WebDAV) using per-user credentials."""
    # Nextcloud uses WebDAV under the hood; reuse the WebDAV helper.
    return _upload_webdav(file_path, cfg, creds, task_id)


def _upload_ftp(file_path: str, cfg: dict[str, Any], creds: dict[str, Any], task_id: str) -> dict[str, Any]:
    """Upload *file_path* to an FTP/FTPS server using per-user credentials."""
    from app.services.file_server_connection import connect_ftp

    host = cfg.get("host") or ""
    folder = cfg.get("folder") or ""
    filename = os.path.basename(file_path)
    ftp = connect_ftp(cfg, creds)

    if folder:
        folder_stripped = folder.lstrip("/")
        try:
            ftp.cwd(folder_stripped)
        except ftplib.error_perm:
            parts = folder_stripped.split("/")
            current = ""
            for part in parts:
                if not part:
                    continue
                current += f"/{part}"
                try:
                    ftp.cwd(current)
                except ftplib.error_perm:
                    ftp.mkd(current)
                    ftp.cwd(current)

    with open(file_path, "rb") as fh:
        ftp.storbinary(f"STOR {filename}", fh)
    ftp.quit()

    logger.info("[%s] FTP upload complete: %s/%s", task_id, host, filename)
    return {"status": "Completed", "ftp_host": host, "filename": filename}


def _create_sftp_folders(sftp: Any, folder: str) -> None:
    """Create *folder* on the server, one level at a time, where it is missing."""
    current = "/" if folder.startswith("/") else ""
    for part in folder.strip("/").split("/"):
        current = f"{current}{part}/"
        try:
            sftp.stat(current)
        except FileNotFoundError:
            sftp.mkdir(current)


def _upload_sftp(file_path: str, cfg: dict[str, Any], creds: dict[str, Any], task_id: str) -> dict[str, Any]:
    """Upload *file_path* to an SFTP server using per-user credentials."""
    from app.utils.sftp_client import connect_sftp

    host = cfg.get("host") or ""
    folder = cfg.get("folder") or ""
    filename = os.path.basename(file_path)
    ssh = connect_sftp(cfg, creds)
    sftp = ssh.open_sftp()

    remote_path = f"{folder.rstrip('/')}/{filename}" if folder else filename
    if folder and folder.startswith("/") and not remote_path.startswith("/"):
        remote_path = "/" + remote_path

    try:
        sftp.put(file_path, remote_path)
    except FileNotFoundError:
        if not folder.strip("/") or not os.path.exists(file_path):
            raise
        _create_sftp_folders(sftp, folder)
        sftp.put(file_path, remote_path)
    sftp.close()
    ssh.close()

    logger.info("[%s] SFTP upload complete: %s:%s", task_id, host, remote_path)
    return {"status": "Completed", "sftp_host": host, "sftp_path": remote_path}


def _upload_paperless(
    file_path: str,
    cfg: dict[str, Any],
    creds: dict[str, Any],
    task_id: str,
    *,
    file_id: int | None = None,
    integration_id: int | None = None,
) -> dict[str, Any]:
    """Upload *file_path* to a Paperless-ngx instance using per-user API token.

    A complete rescan goes to the document of the scan it replaces, as a new version, when Paperless can do that.
    """
    import time

    import requests as _requests

    from app.tasks.paper_number import send_number_of
    from app.tasks.upload_to_paperless import (
        _is_duplicate_error,
        file_checksums,
        find_existing_document,
        normalize_metadata_value,
        paperless_poll_delays,
        paperless_upload_timeout,
        read_task_outcome,
        wait_for_document_by_checksum,
    )
    from app.utils.paperless_fields import NUMBER_TAKEN
    from app.utils.paperless_versions import rescan_target, send_version, update_fields

    # The destination form stores the address as "url"; older configs use "host".
    host = (cfg.get("host") or cfg.get("url") or "").rstrip("/")
    api_token = creds.get("api_token") or ""
    filename = os.path.basename(file_path)

    if not host:
        raise ValueError("Paperless integration is missing host in config")
    if not api_token:
        raise ValueError("Paperless integration is missing api_token in credentials")

    headers = {"Authorization": f"Token {api_token}"}
    post_url = f"{host}/api/documents/post_document/"

    metadata = {}
    metadata_path = os.path.splitext(file_path)[0] + ".json"
    if os.path.exists(metadata_path):
        try:
            with open(metadata_path, "r", encoding="utf-8") as fh:
                loaded = json.load(fh)
            metadata = loaded if isinstance(loaded, dict) else {}
        except (OSError, ValueError) as exc:
            # A broken sidecar only costs the custom fields; the document
            # itself must still be delivered.
            logger.warning(
                "[%s] Could not read metadata sidecar for Paperless (%s); uploading without custom fields",
                task_id,
                exc,
            )
            metadata = {}

    if find_existing_document(host, headers, file_path) is not None:
        logger.info("[%s] Paperless already holds this file; upload skipped", task_id)
        return {"status": "Skipped", "reason": "already_exists", "provider": "paperless"}

    try:
        file_size: int | None = os.path.getsize(file_path)
    except OSError:
        file_size = None
    upload_timeout = paperless_upload_timeout(file_size)
    doc_id = None
    raw_task_id = ""
    from app.tasks.upload_to_paperless import _handover

    handover = _handover(metadata, filename, task_id, cfg=cfg, host=host, headers=headers)
    notes = [handover.note] if handover.note else []
    replaced = rescan_target(file_id, integration_id, host)
    version_of: int | None = None
    if replaced is not None:
        with open(file_path, "rb") as fh:
            version_task = send_version(
                host,
                headers,
                replaced[0],
                replaced[1],
                (filename, fh, "application/pdf"),
                file_checksums(file_path),
                upload_timeout,
                paperless_poll_delays(),
            )
        if version_task is None:
            notes.append("Paperless could not add a version to the replaced scan, so this is a new document")
        else:
            version_of, raw_task_id = replaced[0], version_task
            doc_id = None if version_task else version_of
    try:
        if version_of is None:
            with open(file_path, "rb") as fh:
                resp = _requests.post(
                    post_url,
                    headers=headers,
                    files={"document": (filename, fh, "application/pdf")},
                    data=handover.data,
                    timeout=upload_timeout,
                )
            resp.raise_for_status()
            raw_task_id = resp.text.strip().strip('"').strip("'")
    except _requests.exceptions.ReadTimeout:
        # Paperless may still have accepted the file. Only let the task retry
        # when the document does not show up, so a retry cannot duplicate it.
        logger.warning(
            "[%s] Paperless upload read timeout after %.0f s; checking whether it arrived", task_id, upload_timeout[1]
        )
        doc_id = wait_for_document_by_checksum(host, headers, file_checksums(file_path))
        if doc_id is None:
            raise

    # Poll for completion with back-off (settings.paperless_poll_timeout, default
    # 300 s). A timeout is a failed upload, never a successful personal
    # destination delivery.
    task_url = f"{host}/api/tasks/"
    poll_delays = paperless_poll_delays() if doc_id is None else []
    for delay in poll_delays:
        time.sleep(delay)
        try:
            poll_resp = _requests.get(task_url, headers=headers, params={"task_id": raw_task_id}, timeout=30)
            poll_resp.raise_for_status()
            tasks_data = poll_resp.json()
            if isinstance(tasks_data, dict) and "results" in tasks_data:
                tasks_data = tasks_data["results"]
            if tasks_data:
                info = tasks_data[0]
                state, document_id, result_message = read_task_outcome(info)
                if state == "success":
                    doc_id = document_id
                    break
                if state == "failure":
                    if _is_duplicate_error(result_message):
                        # Paperless has already rejected/retained this document as
                        # a duplicate.  This is a terminal provider outcome: do
                        # not turn it into another upload claim or Celery retry.
                        logger.info("[%s] Paperless reported an existing document; upload skipped", task_id)
                        return {"status": "Skipped", "reason": "already_exists", "provider": "paperless"}
                    # What Paperless says is the only explanation the person gets on the card and in the lists.
                    why = " ".join(result_message.split())[:300]
                    raise RuntimeError(f"Paperless processing failed: {why}" if why else "Paperless processing failed")
        except RuntimeError:
            raise
        except Exception as poll_exc:
            logger.warning("[%s] Paperless poll error: %s", task_id, poll_exc)

    if doc_id is None:
        raise TimeoutError(f"Paperless task {raw_task_id} did not complete within {sum(poll_delays):.0f} seconds")
    if version_of is not None:
        # The task names the version. Links, title and custom fields belong to the document that holds it.
        doc_id = version_of
        update_fields(host, headers, doc_id, handover.data)
        notes.append("added as a new version of the replaced scan")

    if send_number_of(file_id, host, headers, doc_id, integration_id) == NUMBER_TAKEN:
        notes.append("the number of the paper original was not taken over, because it is in use there")

    custom_fields = {}
    mapping = cfg.get("custom_fields_mapping")
    if isinstance(mapping, str):
        mapping = json.loads(mapping)
    if mapping:
        for metadata_key, paperless_field in mapping.items():
            value = normalize_metadata_value(metadata.get(metadata_key))
            if value:
                custom_fields[paperless_field] = value
    legacy_field = cfg.get("custom_field_absender")
    if legacy_field and legacy_field not in custom_fields:
        value = normalize_metadata_value(metadata.get("absender"))
        if value:
            custom_fields[legacy_field] = value
    if custom_fields:
        fields = []
        field_resp = _requests.get(f"{host}/api/custom_fields/", headers=headers, timeout=30)
        field_resp.raise_for_status()
        raw_fields = field_resp.json()
        for field_name, value in custom_fields.items():
            available = raw_fields.get("results", []) if isinstance(raw_fields, dict) else raw_fields
            match = next((item for item in available if item.get("name") == field_name), None)
            if match:
                fields.append({"field": match["id"], "value": value})
        if fields:
            patch_resp = _requests.patch(
                f"{host}/api/documents/{doc_id}/",
                headers=headers,
                json={"custom_fields": fields},
                timeout=30,
            )
            patch_resp.raise_for_status()

    logger.info("[%s] Paperless upload complete: doc_id=%s", task_id, doc_id)
    result = {"status": "Completed", "paperless_host": host, "paperless_document_id": doc_id}
    if notes:
        result["note"] = "; ".join(notes)
    return result


def _own_address() -> str | None:
    """Return the address of this installation, or None while nobody has set one."""
    if settings.public_base_url:
        return settings.public_base_url.rstrip("/")
    host = settings.external_hostname
    return None if host.partition(":")[0] == "localhost" else f"https://{host}"


def _upload_email(
    file_path: str,
    cfg: dict[str, Any],
    creds: dict[str, Any],
    task_id: str,
    *,
    file_id: int | None = None,
    integration_id: int | None = None,
) -> dict[str, Any]:
    """Send *file_path* as an email attachment using per-user SMTP credentials."""
    import smtplib
    from email.mime.application import MIMEApplication
    from email.mime.multipart import MIMEMultipart
    from email.mime.text import MIMEText
    from email.policy import SMTP as SMTP_POLICY
    from email.utils import parseaddr

    host = cfg.get("host") or ""
    port = int(cfg.get("port") or 587)
    username = creds.get("username") or cfg.get("username") or ""
    recipient = cfg.get("recipient") or ""
    use_tls = cfg.get("use_tls", True)
    product = instance_brand().name
    sender_name = cfg.get("sender_name") or product
    sender = cfg.get("sender") or ""
    password = creds.get("password") or ""
    # A receipt inbox (#1649) gets a telling attachment name, a plain subject and a two-line body.
    filename = cfg.get("_attachment_name") or os.path.basename(file_path)
    receipt_mail = is_receipt_inbox(cfg) and bool(cfg.get("_attachment_name"))

    if not (host and recipient):
        raise ValueError("Email integration is missing host or recipient in config")

    # Postmark and similar SMTP providers use a token as the login username.
    # Never put that credential in the message headers; use an explicit sender
    # address, with a legacy username fallback only when it is an email.
    sender = sender.strip() or username.strip()
    parsed_sender = parseaddr(sender)[1]
    if not parsed_sender or parsed_sender != sender or "@" not in parsed_sender:
        raise ValueError("Email integration requires a valid sender address in config")

    def _message(
        *,
        attach: bool,
        link: bool = False,
        attachment_bytes: bytes | None = None,
        subject_suffix: str = "",
        attachment_name: str | None = None,
    ):
        msg = MIMEMultipart()
        msg["From"] = f"{sender_name} <{sender}>" if sender_name else sender
        msg["To"] = recipient
        msg["Subject"] = (
            f"{os.path.splitext(filename)[0]}{subject_suffix}"
            if receipt_mail
            else f"Document: {filename}{subject_suffix}"
        )
        body = f"Please find the attached document: {filename}" if attach else f"Document: {filename}"
        if receipt_mail:
            body = f"Beleg: {filename}\nGesendet von {product}"
        if link:
            base = str(
                cfg.get("public_url_base") or cfg.get("document_url_base") or getattr(settings, "public_base_url", "")
            ).rstrip("/")
            parsed = urlsplit(base)
            if (
                parsed.scheme != "https"
                or not parsed.netloc
                or parsed.username
                or parsed.password
                or parsed.query
                or parsed.fragment
            ):
                raise ValueError("Email link fallback requires a configured HTTPS public URL")
            if file_id is None:
                raise ValueError("Email link fallback requires a file ID")
            body += f"\n\nView it in {product}: {base}/files/{file_id}"
        elif file_id is not None and not receipt_mail and (address := _own_address()):
            body += f"\n\nView it in {product}: {address}/files/{file_id}"
        msg.attach(MIMEText(body, "plain"))
        if attach:
            if attachment_bytes is None:
                with open(file_path, "rb") as fh:
                    attachment_bytes = fh.read()
            attachment_name = attachment_name or filename
            part = MIMEApplication(attachment_bytes, Name=attachment_name)
            part["Content-Disposition"] = f'attachment; filename="{attachment_name}"'
            msg.attach(part)
        return msg

    # The recipient of a mail may have no account here, so a link is never sent unasked.
    cfg = deliver_whole(file_path, cfg, link=False)
    policy = str(cfg.get("size_policy") or cfg.get("oversize_policy") or "stop").lower()
    if policy not in {"stop", "link", "split"}:
        raise ValueError("Email size policy must be stop, link, or split")
    optimized_bytes = None
    prepared = cfg.get("_prepared_copy")
    if prepared:
        from pathlib import Path

        optimized_bytes = Path(prepared).read_bytes()
    elif (cfg.get("lossless_optimize") or cfg.get("optimize_pdf")) and filename.lower().endswith(".pdf"):
        from app.utils.pdf_delivery import optimize_pdf_bytes

        optimized_bytes = optimize_pdf_bytes(file_path)
    msg = _message(attach=True, attachment_bytes=optimized_bytes)
    serialized = msg.as_bytes(policy=SMTP_POLICY)
    delivery_mode = "optimized" if optimized_bytes is not None else "original"
    if prepared:
        delivery_mode = "shrink"
    configured_cap = cfg.get("max_message_size_bytes")
    if configured_cap is not None and (isinstance(configured_cap, bool) or not isinstance(configured_cap, int)):
        raise ValueError("Email max_message_size_bytes must be an integer")
    if configured_cap is not None and configured_cap <= 0:
        raise ValueError("Email max_message_size_bytes must be positive")

    content_hash = _email_content_hash(file_path) if file_id is not None and integration_id is not None else None

    def _policy_hash(*, mode: str, part_count: int = 1) -> str:
        return hashlib.sha256(
            json.dumps(
                {
                    "policy": policy,
                    "mode": mode,
                    "optimize_pdf": bool(cfg.get("optimize_pdf") or cfg.get("lossless_optimize")),
                    "part_count": part_count,
                },
                sort_keys=True,
            ).encode("utf-8")
        ).hexdigest()

    def _set_ledger_status(row_id: int | None, status: str, error: Exception | None = None) -> None:
        if row_id is None:
            return
        with SessionLocal() as db:
            values: dict[str, Any] = {"status": status}
            if error is not None:
                values["error"] = str(error)[:500]
            db.query(DestinationDeliveryPart).filter_by(id=row_id).update(values)
            db.commit()

    sent_parts = 0
    already_accepted_parts = 0

    def _send(smtp):
        nonlocal msg, serialized, delivery_mode, sent_parts, already_accepted_parts
        advertised = getattr(smtp, "esmtp_features", {}).get("size")
        limit = configured_cap
        if advertised and str(advertised).isdigit() and int(advertised) > 0:
            limit = min(limit, int(advertised)) if limit else int(advertised)
        if (
            limit
            and len(serialized) > limit
            and not prepared
            and cfg.get("shrink_pdf")
            and filename.lower().endswith(".pdf")
        ):
            if not (cfg.get("lossless_optimize") or cfg.get("optimize_pdf")):
                from app.utils.pdf_delivery import optimize_pdf_bytes

                optimized = optimize_pdf_bytes(file_path)
                if optimized:
                    msg = _message(attach=True, attachment_bytes=optimized)
                    serialized = msg.as_bytes(policy=SMTP_POLICY)
                    delivery_mode = "optimized"
            if len(serialized) > limit:
                # Reserve the exact MIME envelope plus CRLFs for 76-character Base64 lines.
                envelope = len(_message(attach=True, attachment_bytes=b"").as_bytes(policy=SMTP_POLICY))
                target = max(0, (limit - envelope) // 78 * 57)
                raise SmallerCopyNeeded(
                    target, size_message("Serialized email exceeds the SMTP size limit", len(serialized), limit)
                )
        if (limit and len(serialized) > limit) or cfg.get("_delivery_override") in ("link", "split"):
            if policy == "link":
                msg = _message(attach=False, link=True)
                serialized = msg.as_bytes(policy=SMTP_POLICY)
                delivery_mode = "link"
                if limit and len(serialized) > limit:
                    raise DestinationSizeLimitError(
                        size_message("Email link message still exceeds the SMTP size limit", len(serialized), limit)
                    )
            elif policy == "split":
                if not filename.lower().endswith(".pdf"):
                    raise DestinationSizeLimitError("Email splitting is supported for PDF attachments only")
                from io import BytesIO

                from pypdf import PdfReader, PdfWriter

                reader = PdfReader(file_path)
                split_messages = []
                for page_number, page in enumerate(reader.pages, start=1):
                    writer = PdfWriter()
                    add_page(writer, page)
                    output = BytesIO()
                    writer.write(output)
                    part_message = _message(
                        attach=True,
                        attachment_bytes=output.getvalue(),
                        subject_suffix=f" (part {page_number}/{len(reader.pages)})",
                        attachment_name=f"{os.path.splitext(filename)[0]}-part-{page_number}-of-{len(reader.pages)}.pdf",
                    )
                    part_bytes = part_message.as_bytes(policy=SMTP_POLICY)
                    if limit and len(part_bytes) > limit:
                        raise DestinationSizeLimitError(
                            size_message(
                                f"Email PDF part {page_number} still exceeds the SMTP size limit",
                                len(part_bytes),
                                limit,
                            )
                        )
                    split_messages.append((part_message, part_bytes))
                if not split_messages:
                    raise DestinationSizeLimitError("Email PDF contains no pages to split")
                if file_id is None or integration_id is None:
                    raise DestinationSizeLimitError("Email splitting requires a persisted file and destination ID")
                if content_hash is None:
                    raise ValueError("Email delivery content hash is missing")
                policy_hash = _policy_hash(mode="split", part_count=len(split_messages))
                _assert_email_delivery_plan_is_safe(
                    file_id=file_id,
                    integration_id=integration_id,
                    content_hash=content_hash,
                    policy_hash=policy_hash,
                )
                with SessionLocal() as db:
                    for index, (_part_message, part_bytes) in enumerate(split_messages, start=1):
                        row = (
                            db.query(DestinationDeliveryPart)
                            .filter_by(
                                file_id=file_id,
                                integration_id=integration_id,
                                content_hash=content_hash,
                                policy_hash=policy_hash,
                                part_number=index,
                            )
                            .first()
                        )
                        if row is not None:
                            if row.status in {"unknown", "sending"}:
                                raise DestinationDeliveryUncertain(
                                    f"Delivery part {index} has an unknown prior outcome; resend suppressed"
                                )
                            continue
                        row = DestinationDeliveryPart(
                            file_id=file_id,
                            integration_id=integration_id,
                            content_hash=content_hash,
                            policy_hash=policy_hash,
                            part_number=index,
                            part_count=len(split_messages),
                            filename=f"{os.path.splitext(filename)[0]}-part-{index}-of-{len(split_messages)}.pdf",
                            size_bytes=len(part_bytes),
                            status="pending",
                        )
                        db.add(row)
                        db.commit()
                for index, (part_message, part_bytes) in enumerate(split_messages, start=1):
                    with SessionLocal() as db:
                        row = (
                            db.query(DestinationDeliveryPart)
                            .filter_by(
                                file_id=file_id,
                                integration_id=integration_id,
                                content_hash=content_hash,
                                policy_hash=policy_hash,
                                part_number=index,
                            )
                            .first()
                        )
                        if row is None:
                            raise DestinationDeliveryUncertain(f"Delivery part {index} ledger row is missing")
                        if row.status == "accepted":
                            already_accepted_parts += 1
                            continue
                        if row.status in {"unknown", "sending"}:
                            raise DestinationDeliveryUncertain(
                                f"Delivery part {index} has an unknown prior outcome; resend suppressed"
                            )
                        claimed = (
                            db.query(DestinationDeliveryPart)
                            .filter(
                                DestinationDeliveryPart.id == row.id,
                                DestinationDeliveryPart.status == "pending",
                            )
                            .update({"status": "sending"}, synchronize_session=False)
                        )
                        db.commit()
                        if claimed != 1:
                            raise DestinationDeliveryUncertain(
                                f"Concurrent delivery claim prevented sending part {index}"
                            )
                        row_id = row.id
                    try:
                        refused = smtp.sendmail(part_message["From"], [recipient], part_bytes.decode("ascii"))
                        if refused:
                            raise _smtp_refusal_error(refused)
                    except DestinationSizeLimitError as exc:
                        _set_ledger_status(row_id, "pending", exc)
                        raise
                    except DestinationDeliveryUncertain as exc:
                        _set_ledger_status(row_id, "unknown", exc)
                        raise
                    except smtplib.SMTPRecipientsRefused as exc:
                        refusal = _smtp_refusal_error(exc.recipients)
                        if isinstance(refusal, DestinationSizeLimitError):
                            _set_ledger_status(row_id, "pending", refusal)
                            raise refusal from exc
                        _set_ledger_status(row_id, "unknown", refusal)
                        raise refusal from exc
                    except smtplib.SMTPResponseException as exc:
                        if exc.smtp_code == 552:
                            size_error = DestinationSizeLimitError("SMTP rejected a split message as too large")
                            _set_ledger_status(row_id, "pending", size_error)
                            raise size_error from exc
                        uncertain = DestinationDeliveryUncertain("SMTP delivery outcome is unknown; resend suppressed")
                        _set_ledger_status(row_id, "unknown", uncertain)
                        raise uncertain from exc
                    except Exception as exc:
                        uncertain = DestinationDeliveryUncertain("SMTP delivery outcome is unknown; resend suppressed")
                        _set_ledger_status(row_id, "unknown", uncertain)
                        raise uncertain from exc
                    _set_ledger_status(row_id, "accepted")
                    sent_parts += 1
                msg = split_messages[-1][0] if split_messages else msg
                serialized = split_messages[-1][1] if split_messages else serialized
                delivery_mode = "split"
                return limit
            else:
                raise DestinationSizeLimitError(
                    size_message("Serialized email exceeds the SMTP size limit", len(serialized), limit)
                )
        try:
            ledger_id = None
            if file_id is not None and integration_id is not None:
                if content_hash is None:
                    raise ValueError("Email delivery content hash is missing")
                policy_hash = _policy_hash(mode=delivery_mode)
                _assert_email_delivery_plan_is_safe(
                    file_id=file_id,
                    integration_id=integration_id,
                    content_hash=content_hash,
                    policy_hash=policy_hash,
                )
                with SessionLocal() as db:
                    row = (
                        db.query(DestinationDeliveryPart)
                        .filter_by(
                            file_id=file_id,
                            integration_id=integration_id,
                            content_hash=content_hash,
                            policy_hash=policy_hash,
                            part_number=1,
                        )
                        .first()
                    )
                    if row is not None and row.status in {"unknown", "sending"}:
                        raise DestinationDeliveryUncertain("Prior email outcome is unknown; resend suppressed")
                    if row is not None and row.status == "accepted":
                        already_accepted_parts += 1
                        return limit
                    if row is None:
                        row = DestinationDeliveryPart(
                            file_id=file_id,
                            integration_id=integration_id,
                            content_hash=content_hash,
                            policy_hash=policy_hash,
                            part_number=1,
                            part_count=1,
                            filename=filename,
                            size_bytes=len(serialized),
                            status="pending",
                        )
                        db.add(row)
                        db.commit()
                    claimed = (
                        db.query(DestinationDeliveryPart)
                        .filter(
                            DestinationDeliveryPart.id == row.id,
                            DestinationDeliveryPart.status == "pending",
                        )
                        .update({"status": "sending"}, synchronize_session=False)
                    )
                    db.commit()
                    if claimed != 1:
                        raise DestinationDeliveryUncertain("Concurrent email delivery claim prevented resend")
                    ledger_id = row.id
            refused = smtp.sendmail(msg["From"], [recipient], serialized.decode("ascii"))
            if refused:
                raise _smtp_refusal_error(refused)
            _set_ledger_status(ledger_id, "accepted")
            sent_parts += 1
        except DestinationSizeLimitError as exc:
            _set_ledger_status(ledger_id, "pending", exc)
            raise
        except DestinationDeliveryUncertain as exc:
            _set_ledger_status(ledger_id, "unknown", exc)
            raise
        except smtplib.SMTPRecipientsRefused as exc:
            refusal = _smtp_refusal_error(exc.recipients)
            if isinstance(refusal, DestinationSizeLimitError):
                _set_ledger_status(ledger_id, "pending", refusal)
                raise refusal from exc
            _set_ledger_status(ledger_id, "unknown", refusal)
            raise refusal from exc
        except smtplib.SMTPResponseException as exc:
            if exc.smtp_code == 552:
                size_error = DestinationSizeLimitError("SMTP rejected the serialized message as too large")
                _set_ledger_status(ledger_id, "pending", size_error)
                raise size_error from exc
            uncertain = DestinationDeliveryUncertain("SMTP delivery outcome is unknown; resend suppressed")
            _set_ledger_status(ledger_id, "unknown", uncertain)
            raise uncertain from exc
        except Exception as exc:
            uncertain = DestinationDeliveryUncertain("SMTP delivery outcome is unknown; resend suppressed")
            _set_ledger_status(ledger_id, "unknown", uncertain)
            raise uncertain from exc
        return limit

    if use_tls:
        import ssl

        tls_context = ssl.create_default_context()
        with smtplib.SMTP(host, port, timeout=30) as smtp:
            smtp.starttls(context=tls_context)
            smtp.ehlo()
            if username and password:
                smtp.login(username, password)
            limit = _send(smtp)
    else:
        # Plaintext SMTP — only use when explicitly configured and TLS is unavailable.
        # Credentials and content will be transmitted without encryption.
        with smtplib.SMTP(host, port, timeout=30) as smtp:  # nosec B608
            smtp.ehlo()
            if username and password:
                smtp.login(username, password)
            limit = _send(smtp)

    logger.info("[%s] Email upload complete: sent to %s", task_id, recipient)
    return {
        "status": "Completed",
        "recipient": recipient,
        "delivery_mode": delivery_mode,
        "message_size_bytes": len(serialized),
        "size_limit_bytes": limit,
        "sent_parts": sent_parts,
        "already_accepted_parts": already_accepted_parts,
    }


def _upload_rclone(file_path: str, cfg: dict[str, Any], creds: dict[str, Any], task_id: str) -> dict[str, Any]:
    """Copy *file_path* to an rclone remote using per-user rclone config."""
    import re
    import tempfile

    remote = cfg.get("remote") or ""
    folder = cfg.get("folder") or ""
    rclone_conf_text = creds.get("rclone_conf") or ""
    filename = os.path.basename(file_path)

    if not remote:
        raise ValueError("Rclone integration is missing remote in config")
    if not rclone_conf_text:
        raise ValueError("Rclone integration is missing rclone_conf in credentials")

    # Validate remote and folder to prevent shell metacharacter injection.
    # rclone remote names are alphanumeric + hyphens/underscores followed by ':'.
    # folder paths must not contain shell-dangerous characters.
    _SAFE_REMOTE_RE = re.compile(r"^[A-Za-z0-9_\-]+:(/[A-Za-z0-9_.@\-/ ]*)?$")
    _SAFE_FOLDER_RE = re.compile(r"^[A-Za-z0-9_.@\-/ ]*$")
    if not _SAFE_REMOTE_RE.match(remote):
        raise ValueError(f"Rclone remote contains unsafe characters: {remote!r}")
    if folder and not _SAFE_FOLDER_RE.match(folder):
        raise ValueError(f"Rclone folder contains unsafe characters: {folder!r}")

    # Write the user's rclone config to a temp file so we don't touch the system config
    with tempfile.NamedTemporaryFile(mode="w", suffix=".conf", delete=False) as tmp_conf:
        tmp_conf.write(rclone_conf_text)
        conf_path = tmp_conf.name

    dest = f"{remote.rstrip('/')}/{folder.strip('/')}/{filename}" if folder else f"{remote.rstrip('/')}/{filename}"
    dest = dest.replace("//", "/")

    try:
        result = subprocess.run(  # nosec B603  # noqa: S603 S607
            ["rclone", "copyto", f"--config={conf_path}", file_path, dest],  # noqa: S603 S607
            capture_output=True,
            text=True,
            timeout=300,
            check=False,
        )
        if result.returncode != 0:
            raise RuntimeError(f"rclone exited {result.returncode}: {result.stderr[:300]}")
    finally:
        os.unlink(conf_path)

    logger.info("[%s] Rclone upload complete: %s", task_id, dest)
    return {"status": "Completed", "rclone_dest": dest}


def _upload_sharepoint(file_path: str, cfg: dict[str, Any], creds: dict[str, Any], task_id: str) -> dict[str, Any]:
    """Upload *file_path* to SharePoint using per-user MSAL credentials."""
    import urllib.parse

    import msal
    import requests as _requests

    client_id = creds.get("client_id") or ""
    client_secret = creds.get("client_secret") or ""
    refresh_token = creds.get("refresh_token") or ""
    tenant = cfg.get("tenant_id") or "common"
    site_url = cfg.get("site_url") or ""
    library_name = cfg.get("document_library") or "Documents"
    folder_path = cfg.get("folder_path") or ""

    if not (client_id and client_secret):
        raise ValueError("SharePoint integration is missing client_id or client_secret in credentials")
    if not site_url:
        raise ValueError("SharePoint integration is missing site_url in config")

    scopes = ["https://graph.microsoft.com/.default"]
    msal_app = msal.ConfidentialClientApplication(
        client_id=client_id,
        client_credential=client_secret,
        authority=f"https://login.microsoftonline.com/{tenant}",
    )

    if refresh_token:
        token_resp = msal_app.acquire_token_by_refresh_token(refresh_token=refresh_token, scopes=scopes)
    else:
        token_resp = msal_app.acquire_token_for_client(scopes=scopes)

    if "access_token" not in token_resp:
        raise ValueError(f"SharePoint token acquisition failed: {token_resp.get('error_description', 'unknown')}")

    access_token = token_resp["access_token"]
    headers = {"Authorization": f"Bearer {access_token}"}

    # Resolve site ID
    parsed = urllib.parse.urlparse(site_url)
    hostname = parsed.hostname
    site_path = parsed.path.rstrip("/")
    if not hostname or not site_path:
        raise ValueError(f"Invalid SharePoint site URL: {site_url}")

    resp = _requests.get(f"https://graph.microsoft.com/v1.0/sites/{hostname}:{site_path}", headers=headers, timeout=30)
    resp.raise_for_status()
    site_id = resp.json()["id"]

    # Resolve drive ID
    resp = _requests.get(f"https://graph.microsoft.com/v1.0/sites/{site_id}/drives", headers=headers, timeout=30)
    resp.raise_for_status()
    drive_id = None
    for drive in resp.json().get("value", []):
        if drive.get("name", "").lower() == library_name.lower():
            drive_id = drive["id"]
            break
    if not drive_id:
        raise RuntimeError(f"Document library '{library_name}' not found on SharePoint site")

    filename = os.path.basename(file_path)

    # Build upload-session URL
    base_url = f"https://graph.microsoft.com/v1.0/sites/{site_id}/drives/{drive_id}"
    if folder_path:
        folder_path = folder_path.strip("/")
        encoded_path = "/".join(urllib.parse.quote(p) for p in folder_path.split("/"))
        encoded_file = urllib.parse.quote(filename)
        item_path = f"/root:/{encoded_path}/{encoded_file}:/createUploadSession"
    else:
        encoded_file = urllib.parse.quote(filename)
        item_path = f"/root:/{encoded_file}:/createUploadSession"

    session_url = f"{base_url}{item_path}"
    session_headers = {"Authorization": f"Bearer {access_token}", "Content-Type": "application/json"}
    resp = _requests.post(
        session_url,
        headers=session_headers,
        json={"item": {"@microsoft.graph.conflictBehavior": "replace"}},
        timeout=30,
    )
    resp.raise_for_status()
    upload_url = resp.json()["uploadUrl"]

    file_size = os.path.getsize(file_path)
    chunk_size = 10 * 1024 * 1024
    web_url: str | None = None
    with open(file_path, "rb") as fh:
        chunk_num = 0
        while True:
            chunk = fh.read(chunk_size)
            if not chunk:
                break
            start = chunk_num * chunk_size
            end = start + len(chunk) - 1
            upload_headers = {
                "Content-Length": str(len(chunk)),
                "Content-Range": f"bytes {start}-{end}/{file_size}",
            }
            upload_resp = _requests.put(upload_url, headers=upload_headers, data=chunk, timeout=120)
            # 200 OK: the last chunk replaced an existing item (conflictBehavior=replace).
            if upload_resp.status_code not in (200, 201, 202):
                raise RuntimeError(f"SharePoint chunk upload failed: {upload_resp.status_code}")
            web_url = _drive_item_web_url(upload_resp) or web_url
            chunk_num += 1

    logger.info("[%s] SharePoint upload complete: %s/%s", task_id, folder_path, filename)
    return {"status": "Completed", "sharepoint_folder": folder_path, "filename": filename, "web_url": web_url}


def _upload_icloud(file_path: str, cfg: dict[str, Any], creds: dict[str, Any], task_id: str) -> dict[str, Any]:
    """Upload *file_path* to iCloud Drive using per-user credentials.

    Expected *cfg* keys:
        * ``folder`` – target folder path inside iCloud Drive (e.g. ``Documents/Uploads``).
        * ``cookie_directory`` – (optional) path for session cookie persistence.

    Expected *creds* keys:
        * ``username`` – Apple ID email address.
        * ``password`` – app-specific password.
    """
    from app.tasks.upload_to_icloud import _get_icloud_api, _navigate_to_folder

    username = creds.get("username") or ""
    password = creds.get("password") or ""
    folder = cfg.get("folder") or ""
    cookie_directory = cfg.get("cookie_directory") or None

    if not username or not password:
        raise ValueError("iCloud integration is missing username or password in credentials")

    api = _get_icloud_api(username, password, cookie_directory)
    folder_node = _navigate_to_folder(api.drive, folder)

    with open(file_path, "rb") as fh:
        folder_node.upload(fh)

    logger.info("[%s] iCloud Drive upload complete: folder=%s", task_id, folder or "/")
    return {"status": "Completed", "icloud_folder": folder or "/"}


def _upload_vector_database(
    file_path: str,
    cfg: dict[str, Any],
    creds: dict[str, Any],
    task_id: str,
    *,
    file_id: int | None,
    integration_owner_id: str,
) -> dict[str, Any]:
    """Index one processed document in the operator-managed Qdrant collection."""
    provider = str(cfg.get("provider") or "qdrant").lower()
    if provider != "qdrant":
        raise ValueError(f"Unsupported vector database provider: {provider}")
    if not settings.vector_index_enabled:
        raise ValueError("Vector indexing is disabled by the operator")
    if file_id is None:
        raise ValueError("Vector database destination requires a file_id")

    from app.models import FileRecord
    from app.tasks.vector_index import index_source
    from app.utils.vector_index import IndexSource

    started_at = time.time()
    with SessionLocal() as db:
        record = db.query(FileRecord).filter(FileRecord.id == file_id).first()
        if record is None:
            raise ValueError(f"FileRecord {file_id} not found")
        if settings.multi_user_enabled and record.owner_id != integration_owner_id:
            raise ValueError("Vector destination owner does not match the document owner")
        source = IndexSource.from_record(record)
    # The session is closed: embedding and storing can take minutes.
    count, _gone = index_source(source, started_at=started_at)

    logger.info("[%s] Indexed %d Qdrant chunks for file %s", task_id, count, file_id)
    return {
        "status": "Completed",
        "provider": "qdrant",
        "collection": settings.vector_index_collection,
        "file_id": file_id,
        "chunks_indexed": count,
    }


def _upload_outgoing_webhook(
    file_path: str,
    cfg: dict[str, Any],
    creds: dict[str, Any],
    task_id: str,
    *,
    file_id: int | None,
    integration_id: int,
    attempt: int,
    last: bool,
) -> dict[str, Any]:
    """Call the person's own web address for this document (#1558)."""
    from app.services.outgoing_webhook import deliver

    logger.info("[%s] Calling webhook destination %d for file %s", task_id, integration_id, file_id)
    return deliver(file_path, cfg, creds, file_id=file_id, integration_id=integration_id, attempt=attempt, last=last)


# Map IntegrationType → upload helper
_UPLOAD_HANDLERS = {
    IntegrationType.DROPBOX: _upload_dropbox,
    IntegrationType.S3: _upload_s3,
    IntegrationType.GOOGLE_DRIVE: _upload_google_drive,
    IntegrationType.ONEDRIVE: _upload_onedrive,
    IntegrationType.BOX: _upload_box,
    IntegrationType.AZURE_STORAGE: _upload_azure_storage,
    IntegrationType.WEBDAV: _upload_webdav,
    IntegrationType.NEXTCLOUD: _upload_nextcloud,
    IntegrationType.FTP: _upload_ftp,
    IntegrationType.SFTP: _upload_sftp,
    IntegrationType.PAPERLESS: _upload_paperless,
    IntegrationType.EMAIL: _upload_email,
    IntegrationType.RCLONE: _upload_rclone,
    IntegrationType.SHAREPOINT: _upload_sharepoint,
    IntegrationType.ICLOUD: _upload_icloud,
    IntegrationType.VECTOR_DATABASE: _upload_vector_database,
    IntegrationType.NOTION: upload_to_notion,
    IntegrationType.OUTGOING_WEBHOOK: _upload_outgoing_webhook,
}


# ---------------------------------------------------------------------------
# Celery task
# ---------------------------------------------------------------------------


def _queue_sidecar(task_id: str, file_id: int, integration_id: int, filename: str) -> None:
    """Queue the agent-readable companion file (#1578); a queueing problem never fails the PDF delivery."""
    try:
        from app.tasks.agent_sidecar import deliver_agent_sidecar

        deliver_agent_sidecar.delay(file_id, integration_id, filename)
    except Exception as exc:  # noqa: BLE001
        logger.warning("[%s] Could not queue companion file for file %s: %s", task_id, file_id, exc)


def _defer_delivery(
    task_id: str, file_id: int | None, integration_id: int, itype: str, int_name: str, reason: str
) -> dict[str, Any]:
    """Keep a delivery waiting for a paused destination instead of failing it."""
    log_task_progress(
        task_id,
        f"upload_to_user_integration_{integration_id}",
        "pending",
        f"Waiting: {itype} '{int_name}' is paused ({reason}); will be sent when it works again",
        file_id=file_id,
    )
    with SessionLocal() as db:
        destination_health.mark_delivery_deferred(db, file_id, integration_id, reason)
    return {"status": "Deferred", "reason": reason, "integration_id": integration_id}


def _resume_after_probe(integration_id: int, itype: str, int_name: str) -> None:
    """A probe delivery worked: resume the destination and queue its waiting deliveries."""
    with SessionLocal() as db:
        if not destination_health.resume_destination(db, integration_id):
            return
        waiting = destination_health.deferred_deliveries(db, integration_id)
    logger.info(
        "Destination %d (%s '%s') works again; queueing %d deliveries", integration_id, itype, int_name, len(waiting)
    )
    destination_health.notify_resumed(int_name, itype, len(waiting))
    for waiting_file_id, path in waiting:
        upload_to_user_integration.delay(path, integration_id, waiting_file_id)


@celery.task
def probe_paused_destinations() -> dict[str, Any]:
    """Try one waiting delivery per paused destination; success resumes it (#1346)."""
    probed = 0
    resumed = 0
    with SessionLocal() as db:
        paused = (
            db.query(UserIntegration.id)
            .filter(
                UserIntegration.paused_at.is_not(None),
                UserIntegration.is_active.is_(True),
                UserIntegration.direction == IntegrationDirection.DESTINATION,
            )
            .all()
        )
        plan: list[tuple[int, tuple[int, str] | None]] = []
        for (integration_id,) in paused:
            waiting = destination_health.deferred_deliveries(db, integration_id, limit=1)
            plan.append((integration_id, waiting[0] if waiting else None))
        for integration_id, first in plan:
            if first is None:
                # Nothing is waiting: resume, the next real delivery checks the destination.
                if destination_health.resume_destination(db, integration_id):
                    resumed += 1
                continue
            file_id, path = first
            upload_to_user_integration.delay(path, integration_id, file_id, probe=True)
            probed += 1
    return {"probed": probed, "resumed_without_waiting": resumed}


@celery.task(
    base=UploadTaskWithRetry,
    bind=True,
    dont_autoretry_for=(
        NotionPageCreationUncertain,
        NotionWorkspaceLimitError,
        DestinationSizeLimitError,
        DestinationDeliveryUncertain,
        PayloadError,
    ),
)
def upload_to_user_integration(
    self, file_path: str, integration_id: int, file_id: int | None = None, probe: bool = False
) -> dict[str, Any]:
    """Upload *file_path* to the destination described by the given UserIntegration record.

    This task is dispatched once per active DESTINATION UserIntegration that
    belongs to a document's owner.  Credentials are decrypted at runtime so
    they never travel across the Celery message bus in plaintext.

    Args:
        file_path: Absolute path to the processed document file.
        integration_id: Primary key of the ``UserIntegration`` record.
        file_id: Optional ``FileRecord.id`` used for progress logging.
        probe: Send even though the destination is paused; on success the
            destination resumes and its waiting deliveries are queued (#1346).

    Returns:
        A dict with at least ``{"status": "Completed", ...}`` on success, or
        ``{"status": "Deferred", ...}`` while the destination is paused.

    Raises:
        FileNotFoundError: When *file_path* does not exist.
        ValueError: When the integration record is not found or has missing config.
        RuntimeError: When the underlying upload operation fails.
    """
    task_id = self.request.id
    filename = os.path.basename(file_path)

    log_task_progress(
        task_id,
        f"upload_to_user_integration_{integration_id}",
        "in_progress",
        f"Uploading {filename} to integration {integration_id}",
        file_id=file_id,
    )

    if not os.path.exists(file_path):
        error_msg = f"File not found: {file_path}"
        logger.error("[%s] %s", task_id, error_msg)
        log_task_progress(
            task_id, f"upload_to_user_integration_{integration_id}", "failure", error_msg, file_id=file_id
        )
        raise FileNotFoundError(error_msg)

    with SessionLocal() as db:
        integration: UserIntegration | None = (
            db.query(UserIntegration).filter(UserIntegration.id == integration_id).first()
        )
        if integration is None:
            error_msg = f"UserIntegration {integration_id} not found"
            logger.error("[%s] %s", task_id, error_msg)
            # Release the lookup connection before progress logging opens its
            # own session.  The task lifecycle wrapper already holds one
            # session, so keeping this one open can exhaust a small worker
            # pool on this error path.
            db.close()
            log_task_progress(
                task_id, f"upload_to_user_integration_{integration_id}", "failure", error_msg, file_id=file_id
            )
            raise ValueError(error_msg)

        # Dispatch is only valid for enabled destination records.  The
        # type checks retain compatibility with older mock-shaped unit rows;
        # persisted SQL values are always bool/str here.
        if isinstance(integration.is_active, bool) and not integration.is_active:
            raise ValueError(f"UserIntegration {integration_id} is inactive")
        if isinstance(integration.direction, str) and integration.direction != IntegrationDirection.DESTINATION:
            raise ValueError(f"UserIntegration {integration_id} is not a destination integration")

        itype = integration.integration_type
        int_name = integration.name
        owner_id = integration.owner_id
        paused_reason = integration.paused_reason if isinstance(integration.paused_at, datetime) else None
        file_record = db.query(FileRecord).filter(FileRecord.id == file_id).first() if file_id is not None else None
        if file_id is not None and file_record is None:
            raise ValueError(f"FileRecord {file_id} not found")
        if file_record is not None and file_record.owner_id != owner_id:
            from app.utils.document_recipients import is_delivery_recipient

            # A recipient of the document (#1487) gets a copy in their own destination.
            if not is_delivery_recipient(db, int(file_record.id), owner_id):
                raise ValueError("File does not belong to the destination owner")

        # Parse config (non-sensitive) and decrypt credentials (sensitive)
        try:
            cfg: dict[str, Any] = json.loads(integration.config) if integration.config else {}
        except json.JSONDecodeError as exc:
            raise ValueError(f"Integration {integration_id} has invalid JSON in config: {exc}") from exc

        try:
            raw_creds = decrypt_value(integration.credentials) if integration.credentials else None
            creds: dict[str, Any] = json.loads(raw_creds) if raw_creds else {}
        except json.JSONDecodeError as exc:
            raise ValueError(f"Integration {integration_id} has invalid JSON in credentials: {exc}") from exc
        creds = bound_credentials(itype, integration_id, creds)

        cfg = _effective_size_config(cfg, file_record)
        # Fill folder templates such as /Posteingang/{Eingangsjahr}ff for this file (#1599).
        cfg = resolve_destination_config(itype, cfg, file_record)
        destination = f"upload_to_user_integration_{integration_id}"
        # Never accept internal paths or a one-off override from a settings payload.
        cfg.pop("_prepared_copy", None)
        cfg.pop("_delivery_override", None)
        cfg.pop("_attachment_name", None)
        if itype == IntegrationType.OUTGOING_WEBHOOK:
            if is_tribe_webhook(cfg):
                raise PayloadError("A webhook of a Tribe is not a personal destination")
            cfg = with_level_limit(cfg)
        # Receipt inbox (#1649): only documents with a confirmed tax entry, under a telling name.
        skip_reason: str | None = None
        if itype == IntegrationType.EMAIL and is_receipt_inbox(cfg) and file_record is not None:
            receipt = confirmed_item(db, int(file_record.id))
            if receipt is None:
                skip_reason = SKIPPED_REASON
            else:
                cfg["_attachment_name"] = attachment_name(file_record, receipt, cfg.get(PATTERN_KEY))
        # Kinds of documents the user keeps out of this destination (#1605). Checked here, right before the upload,
        # so that redelivery, copies for recipients and waiting deliveries cannot go around it.
        rule_hit = blocking_rule(cfg, file_record)
        if rule_hit is not None:
            skip_reason = skip_message(rule_hit)
        elif project_blocked(db, cfg, file_record, owner_id):
            skip_reason = skip_message(NOT_IN_PROJECT)
        # Asked last and right before the upload, so that taking the consent back stops waiting copies too (#1146).
        if skip_reason is None and tribe_blocked(cfg, file_record, owner_id):
            skip_reason = skip_message(NO_TRIBE_CONSENT)
        if file_id is not None and itype in (IntegrationType.EMAIL, IntegrationType.NOTION):
            from app.models import FileProcessingStep

            step = db.query(FileProcessingStep).filter_by(file_id=file_id, step_name=destination).first()
            mode = step.delivery_override if step else None
            if mode in ("as_is", "shrink", "link", "split"):
                cfg.update(
                    _delivery_override=mode,
                    size_policy=mode if mode in ("link", "split") else "stop",
                    optimize_pdf=False,
                    lossless_optimize=False,
                    shrink_pdf=mode == "shrink",
                )
            if cfg.get("shrink_pdf"):
                copy = delivery_path(file_id, destination)
                if copy.is_file() and copy.stat().st_mtime_ns >= os.stat(file_path).st_mtime_ns:
                    cfg["_prepared_copy"] = str(copy)

    if skip_reason is not None:
        log_task_progress(
            task_id, f"upload_to_user_integration_{integration_id}", "skipped", skip_reason, file_id=file_id
        )
        return {"status": "Skipped", "reason": "rule"}

    # SSRF protection at connect time: the host may have changed or now resolve to an internal address.
    blocked_host = find_blocked_integration_host(itype, cfg)
    if blocked_host:
        error_msg = f"Destination host {blocked_host} is on a private or internal network and is not allowed"
        logger.warning("[%s] SSRF blocked for integration %d (%s): %s", task_id, integration_id, itype, blocked_host)
        with SessionLocal() as db:
            integ = db.query(UserIntegration).filter(UserIntegration.id == integration_id).first()
            if integ:
                integ.last_error = error_msg
                db.commit()
        log_task_progress(
            task_id, f"upload_to_user_integration_{integration_id}", "failure", error_msg, file_id=file_id
        )
        raise ValueError(error_msg)

    handler = _UPLOAD_HANDLERS.get(itype)
    if handler is None:
        error_msg = f"No upload handler registered for integration type '{itype}' (integration {integration_id})"
        logger.warning("[%s] %s", task_id, error_msg)
        log_task_progress(
            task_id, f"upload_to_user_integration_{integration_id}", "skipped", error_msg, file_id=file_id
        )
        return {"status": "Skipped", "reason": error_msg}

    logger.info(
        "[%s] Uploading %s via %s integration '%s' (id=%d, owner=%s)",
        task_id,
        filename,
        itype,
        int_name,
        integration_id,
        owner_id,
    )

    if paused_reason and not probe:
        return _defer_delivery(task_id, file_id, integration_id, itype, int_name, paused_reason)

    notion_page_created = False
    try:
        if itype == IntegrationType.VECTOR_DATABASE:
            result = handler(
                file_path,
                cfg,
                creds,
                task_id,
                file_id=file_id,
                integration_owner_id=owner_id,
            )
        elif itype == IntegrationType.NOTION:
            result = handler(file_path, cfg, creds, task_id, file_id=file_id)
            notion_page_created = True
        elif itype in (IntegrationType.EMAIL, IntegrationType.PAPERLESS):
            result = handler(file_path, cfg, creds, task_id, file_id=file_id, integration_id=integration_id)
        elif itype == IntegrationType.ONEDRIVE:
            result = handler(file_path, cfg, creds, task_id, integration_id=integration_id)
        elif itype == IntegrationType.OUTGOING_WEBHOOK:
            attempt = int(self.request.retries or 0) + 1
            result = handler(
                file_path,
                cfg,
                creds,
                task_id,
                file_id=file_id,
                integration_id=integration_id,
                attempt=attempt,
                last=attempt > int(self.max_retries or 0),
            )
        else:
            result = handler(file_path, cfg, creds, task_id)

        # Update last_used_at on success
        with SessionLocal() as db:
            integ = db.query(UserIntegration).filter(UserIntegration.id == integration_id).first()
            if integ:
                integ.last_used_at = datetime.now(timezone.utc)
                integ.last_error = None
                db.commit()

        result_status = result.get("status") if isinstance(result, dict) else None
        if result_status == "Skipped":
            progress_status = "skipped"
            progress_message = f"Skipped upload to {itype} '{int_name}': document already exists"
        else:
            progress_status = "success"
            progress_message = f"Uploaded to {itype} '{int_name}': {filename}"
            if (
                isinstance(result, dict)
                and result.get("delivery_mode")
                and isinstance(result.get("message_size_bytes"), int)
            ):
                progress_message += f" ({result['delivery_mode']}, {result['message_size_bytes']} bytes)"
            if isinstance(result, dict) and result.get("note"):
                progress_message += f" ({result['note']})"
        if progress_status == "success":
            record_destination_link(
                file_id, f"user_integration_{integration_id}", build_destination_link(itype, cfg, result)
            )
            if file_id is not None and itype in SIDECAR_TYPES and sidecar_enabled(cfg):
                _queue_sidecar(task_id, file_id, integration_id, filename)
        log_task_progress(
            task_id,
            f"upload_to_user_integration_{integration_id}",
            progress_status,
            progress_message,
            file_id=file_id,
        )
        if file_id is not None and itype in (IntegrationType.EMAIL, IntegrationType.NOTION):
            discard_delivery_copies(file_id, destination)
            if cfg.get("_delivery_override"):
                with SessionLocal() as db:
                    db.query(FileProcessingStep).filter_by(file_id=file_id, step_name=destination).update(
                        {"delivery_override": None}
                    )
                    db.commit()
        if paused_reason:
            _resume_after_probe(integration_id, itype, int_name)
        return result

    except SmallerCopyNeeded as exc:
        from app.tasks.prepare_delivery_copy import queue_smaller_copy

        if file_id is None:
            raise DestinationSizeLimitError(str(exc)) from exc
        queue_smaller_copy(
            task_id, file_id, destination, exc, bool((self.request.headers or {}).get("redelivery_owner"))
        )
        return {"status": "Preparing"}
    except Exception as exc:
        error_msg = str(exc)[:_MAX_ERROR_LENGTH]
        public_error = _user_facing_upload_error(itype, error_msg)
        logger.error(
            "[%s] Upload to integration %d (%s '%s') failed: %s",
            task_id,
            integration_id,
            itype,
            int_name,
            error_msg,
        )

        # Persist error for operator visibility
        try:
            with SessionLocal() as db:
                integ = db.query(UserIntegration).filter(UserIntegration.id == integration_id).first()
                if integ:
                    integ.last_used_at = datetime.now(timezone.utc)
                    integ.last_error = public_error
                    db.commit()
        except Exception as db_exc:  # noqa: BLE001
            logger.warning("[%s] Could not persist last_error for integration %d: %s", task_id, integration_id, db_exc)

        creation_outcome_uncertain = itype == IntegrationType.NOTION and (
            notion_page_created or isinstance(exc, NotionPageCreationUncertain)
        )
        pause_reason = None if creation_outcome_uncertain else destination_health.classify_destination_error(exc)
        if pause_reason:
            # The destination itself cannot accept documents: pause it once and
            # let this document wait instead of burning its retries.
            try:
                with SessionLocal() as db:
                    newly_paused = destination_health.pause_destination(db, integration_id, pause_reason, public_error)
                if newly_paused:
                    logger.warning(
                        "[%s] Paused destination %d (%s '%s'): %s",
                        task_id,
                        integration_id,
                        itype,
                        int_name,
                        pause_reason,
                    )
                    destination_health.notify_paused(int_name, itype, pause_reason)
                return _defer_delivery(task_id, file_id, integration_id, itype, int_name, pause_reason)
            except Exception as pause_exc:  # noqa: BLE001 - fall back to the normal failure path
                logger.warning("[%s] Could not pause destination %d: %s", task_id, integration_id, pause_exc)
        try:
            log_task_progress(
                task_id,
                f"upload_to_user_integration_{integration_id}",
                "failure",
                "Notion page creation outcome is uncertain; inspect Notion before retrying"
                if creation_outcome_uncertain
                else f"Upload to {itype} '{int_name}' failed: {public_error}",
                file_id=file_id,
            )
        finally:
            if creation_outcome_uncertain:
                if isinstance(exc, NotionPageCreationUncertain):
                    raise exc
                raise NotionPageCreationUncertain(
                    "Notion page was created, but DocuElevate could not record the result; inspect Notion before retrying"
                ) from None
        raise
