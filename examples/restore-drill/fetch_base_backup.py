"""Download a Barman base backup and its WAL files with a bandwidth limit.

Runs inside the database restore pod, which already has boto3. ``barman-cloud-restore`` has no
limit of its own. Usage:

    fetch_base_backup.py list
    fetch_base_backup.py base BACKUP_ID
    fetch_base_backup.py wal 2026-01-01T01:59:00+00:00 2026-01-01T03:05:00+00:00
"""

import datetime as dt
import gzip
import io
import os
import sys
import tarfile
import time
from typing import Any

import boto3

BUCKET = os.environ["BACKUP_BUCKET"]
PREFIX = os.environ["BACKUP_PREFIX"].rstrip("/") + "/"  # .../<server name>/
RATE = float(os.environ.get("MAX_BYTES_PER_SECOND", "7000000"))
DATA_DIR = "/data/pg"
WAL_DIR = "/data/wal"

s3 = boto3.client("s3", endpoint_url=os.environ["BACKUP_ENDPOINT"])


def list_objects(prefix: str) -> list[dict[str, Any]]:
    """Return every object below *prefix*."""
    found: list[dict[str, Any]] = []
    for page in s3.get_paginator("list_objects_v2").paginate(Bucket=BUCKET, Prefix=prefix):
        found += page.get("Contents", [])
    return found


class ThrottledObject(io.RawIOBase):
    """Read one object. All instances share the bandwidth limit."""

    started = time.time()
    received = 0

    def __init__(self, key: str) -> None:
        self.body = s3.get_object(Bucket=BUCKET, Key=key)["Body"]

    def readable(self) -> bool:
        return True

    def readinto(self, buffer: Any) -> int:
        data = self.body.read(min(len(buffer), 262144))
        buffer[: len(data)] = data
        ThrottledObject.received += len(data)
        wait = ThrottledObject.received / RATE - (time.time() - ThrottledObject.started)
        if wait > 0:
            time.sleep(wait)
        return len(data)


def open_object(key: str) -> io.BufferedReader:
    """Open an object as a buffered, throttled stream."""
    return io.BufferedReader(ThrottledObject(key), 1 << 20)


def restore_base(backup_id: str) -> None:
    """Unpack the base backup straight into the data directory."""
    os.makedirs(DATA_DIR, mode=0o700, exist_ok=True)
    archives = [o["Key"] for o in list_objects(f"{PREFIX}base/{backup_id}/") if ".tar" in o["Key"]]
    if not archives:
        sys.exit(f"No archive found for {backup_id}")
    for key in archives:
        with tarfile.open(fileobj=open_object(key), mode="r|gz") as archive:
            archive.extractall(DATA_DIR)  # noqa: S202 - our own backup, inside a throwaway pod
    os.chmod(DATA_DIR, 0o700)


def restore_wal(first: str, last: str) -> None:
    """Download the WAL files that were archived between two times."""
    os.makedirs(WAL_DIR, exist_ok=True)
    start, end = dt.datetime.fromisoformat(first), dt.datetime.fromisoformat(last)
    files = [o["Key"] for o in list_objects(f"{PREFIX}wals/") if start <= o["LastModified"] <= end]
    if not files:
        sys.exit("No WAL files in this window")
    for key in files:
        name = os.path.basename(key)
        with open_object(key) as stream:
            data = gzip.open(stream).read() if name.endswith(".gz") else stream.read()
        with open(os.path.join(WAL_DIR, name[:-3] if name.endswith(".gz") else name), "wb") as target:
            target.write(data)
    print(f"{len(files)} WAL files")


if __name__ == "__main__":
    command, arguments = sys.argv[1], sys.argv[2:]
    if command == "list":
        for item in list_objects(f"{PREFIX}base/") + list_objects(f"{PREFIX}wals/"):
            print(item["Key"], item["Size"], item["LastModified"].isoformat())
    elif command == "base":
        restore_base(*arguments)
    elif command == "wal":
        restore_wal(*arguments)
    else:
        sys.exit(__doc__)
    print(f"{ThrottledObject.received} bytes in {time.time() - ThrottledObject.started:.0f} s")
