"""Spool folder shared by the SFTP intake service and the workers (#1707).

Layout below ``SFTP_INTAKE_SPOOL_DIR``::

    incoming/<uuid>.part   a file that is still being uploaded (never ingested)
    ready/<uuid>.json      who uploaded it and under which name, written first
    ready/<uuid>.bin       the finished upload, moved here atomically on SFTP CLOSE

A ``.bin`` only appears after its ``.json`` exists, and both are created with ``os.replace`` so the ingest task never
sees half a file.  The owner travels in the ``.json``; it does not depend on the login still existing.
"""

from __future__ import annotations

import json
import logging
import os
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from app.config import settings

logger = logging.getLogger(__name__)

PART_SUFFIX = ".part"
DATA_SUFFIX = ".bin"
META_SUFFIX = ".json"


def spool_dir() -> str:
    """Root of the spool; ``WORKDIR/sftp-intake`` unless configured."""
    return settings.sftp_intake_spool_dir or os.path.join(settings.workdir, "sftp-intake")


def incoming_dir() -> str:
    """Folder for uploads in progress."""
    return os.path.join(spool_dir(), "incoming")


def ready_dir() -> str:
    """Folder for finished uploads waiting to be ingested."""
    return os.path.join(spool_dir(), "ready")


def ensure_dirs() -> None:
    """Create the spool folders with owner-only permissions."""
    for path in (spool_dir(), incoming_dir(), ready_dir()):
        os.makedirs(path, mode=0o700, exist_ok=True)


def new_upload_id() -> str:
    """A random id for one upload; never derived from user input."""
    return uuid.uuid4().hex


def part_path(upload_id: str) -> str:
    """Where an upload is written while it is in progress."""
    return os.path.join(incoming_dir(), upload_id + PART_SUFFIX)


def _write_json(path: str, data: dict[str, Any]) -> None:
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh)
    os.replace(tmp, path)


def finish_upload(upload_id: str, *, owner_id: str, filename: str, size: int) -> None:
    """Move a completed upload into ``ready/`` together with its metadata."""
    ready = ready_dir()
    _write_json(
        os.path.join(ready, upload_id + META_SUFFIX),
        {
            "owner_id": owner_id,
            "filename": filename,
            "size": size,
            "received_at": datetime.now(timezone.utc).isoformat(),
        },
    )
    os.replace(part_path(upload_id), os.path.join(ready, upload_id + DATA_SUFFIX))


def rename_ready(upload_id: str, filename: str) -> bool:
    """Change the name a finished upload will be ingested under (SFTP RENAME after upload)."""
    meta_path = os.path.join(ready_dir(), upload_id + META_SUFFIX)
    try:
        with open(meta_path, encoding="utf-8") as fh:
            meta = json.load(fh)
    except (OSError, ValueError):
        return False
    meta["filename"] = filename
    _write_json(meta_path, meta)
    return True


def discard(upload_id: str) -> None:
    """Remove every trace of an upload (aborted, deleted by the client, or ingested)."""
    for path in (
        part_path(upload_id),
        os.path.join(ready_dir(), upload_id + DATA_SUFFIX),
        os.path.join(ready_dir(), upload_id + META_SUFFIX),
    ):
        try:
            os.remove(path)
        except FileNotFoundError:
            pass
        except OSError as exc:
            logger.warning("Could not remove SFTP spool file %s: %s", os.path.basename(path), exc)


@dataclass(frozen=True)
class ReadyUpload:
    """A finished upload waiting in the spool."""

    upload_id: str
    data_path: str
    owner_id: str
    filename: str
    size: int
    modified_at: float


def ready_uploads(min_age_seconds: float = 0.0) -> list[ReadyUpload]:
    """List finished uploads that have rested for at least *min_age_seconds* (lets a client rename them first)."""
    ready = ready_dir()
    if not os.path.isdir(ready):
        return []
    now = datetime.now(timezone.utc).timestamp()
    found: list[ReadyUpload] = []
    for entry in os.scandir(ready):
        if not entry.name.endswith(DATA_SUFFIX) or not entry.is_file(follow_symlinks=False):
            continue
        upload_id = entry.name[: -len(DATA_SUFFIX)]
        stat = entry.stat(follow_symlinks=False)
        if now - stat.st_mtime < min_age_seconds:
            continue
        try:
            with open(os.path.join(ready, upload_id + META_SUFFIX), encoding="utf-8") as fh:
                meta = json.load(fh)
        except (OSError, ValueError):
            logger.warning("SFTP upload %s has no readable metadata; it is skipped", upload_id)
            continue
        if not isinstance(meta, dict) or not meta.get("owner_id"):
            continue
        found.append(
            ReadyUpload(
                upload_id=upload_id,
                data_path=entry.path,
                owner_id=str(meta["owner_id"]),
                filename=str(meta.get("filename") or "scan.pdf"),
                size=stat.st_size,
                modified_at=stat.st_mtime,
            )
        )
    found.sort(key=lambda item: item.modified_at)
    return found
