"""External copy of each new original, so that losing the storage costs minutes of documents, not a day (#1829).

A sweep once a minute compares the documents with ``original_copies`` instead of hooking into every way a document can
arrive. That also covers new intake routes, retries after an outage and originals that are replaced later. The object
key repeats the path below ``WORKDIR``, so the copies can be put back without the database, too.
"""

from __future__ import annotations

import hashlib
import logging
import os
import tempfile
import time
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import boto3
from boto3.exceptions import Boto3Error
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError
from sqlalchemy import and_, exists, func, or_, select
from sqlalchemy.engine import Row
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app import database
from app.config import settings
from app.models import FileRecord, OriginalCopy
from app.utils.s3_config import is_valid_s3_endpoint

logger = logging.getLogger(__name__)

#: Older documents are in the regular file backup. A week also bridges a few failed nights.
LOOKBACK = timedelta(days=7)
#: The sweep shares its queue with short tasks, so one run ends soon and the next one goes on.
RUN_SECONDS = 20
BATCH = 500
#: From this age on, a document without a copy means that something is wrong.
OVERDUE = timedelta(hours=1)
_MAX_FAILURES = 3
_REMOTE_ERRORS = (BotoCoreError, ClientError, Boto3Error)

# Plain table on purpose: ORM queries hide documents in the trash. They can still be restored, so they need a copy,
# and the clean-up must not mistake them for deleted ones.
_files = FileRecord.__table__
_copies = OriginalCopy.__table__
_has_original = func.coalesce(_files.c.original_file_path, "") != ""


class CopyNotConfiguredError(Exception):
    """The chosen storage has no bucket, credentials or valid endpoint."""


class DamagedCopyError(Exception):
    """The external copy does not have the checksum noted when it was made."""


def _reason(exc: Exception) -> str:
    """Say what went wrong without the message, which can hold paths and addresses."""
    code = exc.response.get("Error", {}).get("Code") if isinstance(exc, ClientError) else None
    return str(code or type(exc).__name__)


@dataclass(frozen=True)
class Target:
    """Where copies go."""

    destination: str
    bucket: str
    region: str | None
    access_key: str
    secret_key: str
    endpoint: str | None = None

    def client(self) -> Any:
        """Return an S3 client that gives up quickly, because the next run tries again."""
        return boto3.client(
            "s3",
            region_name=self.region,
            aws_access_key_id=self.access_key,
            aws_secret_access_key=self.secret_key,
            endpoint_url=self.endpoint,
            config=Config(connect_timeout=10, read_timeout=30, retries={"max_attempts": 2}),
        )


def target_for(destination: str) -> Target:
    """Return the configured storage called *destination*."""
    prefix, bucket, region, endpoint = "aws", settings.s3_bucket_name, settings.aws_region, None
    access, secret = settings.aws_access_key_id, settings.aws_secret_access_key
    if destination == "s3_secondary":
        prefix, bucket, region = "s3_secondary", settings.s3_secondary_bucket, settings.s3_secondary_region
        access, secret = settings.s3_secondary_access_key, settings.s3_secondary_secret_key
        endpoint = settings.s3_secondary_endpoint
        if not is_valid_s3_endpoint(endpoint):
            raise CopyNotConfiguredError("S3_SECONDARY_ENDPOINT is not a valid HTTPS address")
    if not (bucket and access and secret):
        raise CopyNotConfiguredError(f"bucket or credentials are missing ({prefix})")
    return Target(destination, bucket, region, access, secret, endpoint)


def provider_name() -> str | None:
    """Name the service that receives the copies, or None while the switch is off."""
    if settings.original_copy_destination == "s3":
        return "Amazon Web Services (S3)"
    if settings.original_copy_destination == "s3_secondary":
        return f"S3 ({urlparse(settings.s3_secondary_endpoint or '').hostname or 's3_secondary'})"
    return None


def _to_copy() -> Any:
    """Condition for documents that need a copy: new ones, and those whose original was replaced since."""
    return and_(
        _has_original,
        or_(
            and_(_copies.c.id.is_(None), _files.c.created_at >= datetime.now(UTC) - LOOKBACK),
            _copies.c.source_path != _files.c.original_file_path,
        ),
    )


def _joined(*columns: Any) -> Any:
    return select(*columns).select_from(_files.outerjoin(_copies, _copies.c.document_id == _files.c.id))


def inside_workdir(raw: str) -> Path | None:
    """Return the path below WORKDIR, or None for a link or a path outside of it."""
    root = Path(settings.workdir).resolve()
    path = Path(raw)
    path = path if path.is_absolute() else root / path
    if path.is_symlink() or not path.resolve().is_relative_to(root):
        return None
    return path.resolve().relative_to(root)


def sha256_of(path: Path) -> str:
    with path.open("rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


def _delete_object(db: Session, client: Any, destination: str, bucket: str, key: str, document_id: int) -> None:
    """Delete an object unless another document's copy uses the same one."""
    shared = db.execute(
        select(_copies.c.id).where(
            _copies.c.destination == destination,
            _copies.c.bucket == bucket,
            _copies.c.object_key == key,
            _copies.c.document_id != document_id,
        )
    ).first()
    if shared is None:
        client.delete_object(Bucket=bucket, Key=key)


def _copy_one(target: Target, client: Any, row: Row[Any], relative: Path) -> None:
    """Upload one original and note it. The replaced copy goes only after the new one is safe."""
    path = Path(settings.workdir).resolve() / relative
    key = "/".join(part for part in (settings.original_copy_folder.strip("/"), relative.as_posix()) if part)
    digest, size = sha256_of(path), path.stat().st_size
    client.upload_file(str(path), target.bucket, key)
    values = {
        "source_path": row.original_file_path,
        "destination": target.destination,
        "bucket": target.bucket,
        "object_key": key,
        "size_bytes": size,
        "sha256": digest,
        "copied_at": datetime.now(UTC),
    }
    with database.SessionLocal() as db:
        old = db.query(OriginalCopy).filter_by(document_id=row.id).one_or_none()
        if old is None:
            db.add(OriginalCopy(document_id=row.id, **values))
            try:
                db.commit()
            except IntegrityError:
                db.rollback()  # a second run was faster with the same object
            return
        before = (str(old.destination), str(old.bucket), str(old.object_key))
        if before != (target.destination, target.bucket, key):
            _delete_object(db, target_for(old.destination).client(), *before, row.id)
        for name, value in values.items():
            setattr(old, name, value)
        db.commit()


def copy_new_originals(deadline: float) -> dict[str, int]:
    """Copy originals that have no external copy yet, oldest first, until *deadline* (``time.monotonic``)."""
    result = {"copied": 0, "failed": 0, "missing": 0}
    if not settings.original_copy_destination:
        return result
    target = target_for(settings.original_copy_destination)
    with database.SessionLocal() as db:
        rows = db.execute(
            _joined(_files.c.id, _files.c.original_file_path).where(_to_copy()).order_by(_files.c.id).limit(BATCH)
        ).all()
    if not rows:
        return result
    client = target.client()
    for row in rows:
        if time.monotonic() >= deadline or result["failed"] >= _MAX_FAILURES:
            break
        relative = inside_workdir(row.original_file_path)
        if relative is None or not (Path(settings.workdir) / relative).is_file():
            result["missing"] += 1
            continue
        try:
            _copy_one(target, client, row, relative)
            result["copied"] += 1
        except (*_REMOTE_ERRORS, CopyNotConfiguredError, OSError) as exc:
            result["failed"] += 1
            logger.warning("External copy of document %s failed: %s", row.id, _reason(exc))
    return result


def remove_orphaned_copies(deadline: float) -> int:
    """Delete the copies of documents that were deleted for good. Works with the switch off, too."""
    keeps = exists().where(_files.c.id == _copies.c.document_id, _has_original)
    with database.SessionLocal() as db:
        rows = db.query(OriginalCopy).filter(~keeps).order_by(OriginalCopy.id).limit(BATCH).all()
        clients: dict[str, Any] = {}
        removed = 0
        for row in rows:
            if time.monotonic() >= deadline:
                break
            try:
                client = clients.get(row.destination) or target_for(row.destination).client()
                clients[row.destination] = client
                _delete_object(db, client, row.destination, row.bucket, row.object_key, row.document_id)
            except (*_REMOTE_ERRORS, CopyNotConfiguredError) as exc:
                # Error, not warning: a deleted document is still in the external storage.
                logger.error("Copy of deleted document %s not removed: %s", row.document_id, _reason(exc))
                break
            db.delete(row)
            db.commit()
            removed += 1
    return removed


def copy_status(db: Session) -> dict[str, Any]:
    """Numbers for the backup page and the overdue warning."""
    copies, size, last = db.execute(
        select(func.count(), func.coalesce(func.sum(_copies.c.size_bytes), 0), func.max(_copies.c.copied_at))
    ).one()
    waiting, oldest = 0, None
    if settings.original_copy_destination:
        waiting, oldest = db.execute(_joined(func.count(), func.min(_files.c.created_at)).where(_to_copy())).one()
    if oldest is not None and oldest.tzinfo is None:
        oldest = oldest.replace(tzinfo=UTC)
    return {
        "destination": provider_name(),
        "copies": copies,
        "bytes": int(size),
        "last_copied_at": last,
        "waiting": waiting,
        "overdue": oldest is not None and datetime.now(UTC) - oldest > OVERDUE,
    }


def restore_missing(*, apply: bool) -> dict[str, int]:
    """Put originals back that are missing on disk. Files that exist are never touched."""
    result = {"present": 0, "missing": 0, "restored": 0, "failed": 0}
    clients: dict[str, Any] = {}
    last_id = 0
    while True:
        with database.SessionLocal() as db:
            rows = db.execute(select(_copies).where(_copies.c.id > last_id).order_by(_copies.c.id).limit(BATCH)).all()
        if not rows:
            return result
        for row in rows:
            last_id = row.id
            relative = inside_workdir(row.source_path)
            if relative is None:
                result["failed"] += 1
                continue
            path = Path(settings.workdir).resolve() / relative
            if path.exists():
                result["present"] += 1
                continue
            result["missing"] += 1
            if not apply:
                continue
            try:
                client = clients.get(row.destination) or target_for(row.destination).client()
                clients[row.destination] = client
                _fetch(client, row, path)
                result["restored"] += 1
            except (*_REMOTE_ERRORS, CopyNotConfiguredError, DamagedCopyError, OSError) as exc:
                result["failed"] += 1
                logger.error("Original of document %s not restored: %s", row.document_id, _reason(exc))


def _fetch(client: Any, row: Row[Any], path: Path) -> None:
    """Download next to the target and move it into place only with the right checksum."""
    path.parent.mkdir(parents=True, exist_ok=True)
    handle, name = tempfile.mkstemp(dir=path.parent, prefix=".restore-")
    os.close(handle)
    temporary = Path(name)
    try:
        client.download_file(row.bucket, row.object_key, name)
        if sha256_of(temporary) != row.sha256:
            raise DamagedCopyError
        temporary.chmod(0o644)
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)
