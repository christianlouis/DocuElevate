"""Decide before a restore whether a file backup and a database target belong together (#1663).

Reads what ``kubectl`` and the two backup listings say and prints a private record as JSON. It never
trusts a job state alone: the files must be listed from the snapshot, the base backup and every WAL
file must be listed from the storage. Exit code 0: usable, 1: rejected, with the reasons.

Needs only the Python standard library. The runbook shows how to create the input files.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

WAL_NAME = re.compile(r"/([0-9A-F]{8})([0-9A-F]{8})([0-9A-F]{8})(?:\.\w+)?$")
SEGMENTS_PER_LOG = 256  # 16 MB segments, the default of PostgreSQL


def parse_time(value: str) -> datetime:
    """Parse a time and insist on a time zone."""
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        raise ValueError(f"{value} has no time zone")
    return parsed


def items(document: dict[str, Any]) -> list[dict[str, Any]]:
    """Return the entries of a ``kubectl get -o json`` answer, for one object or a list."""
    return document["items"] if "items" in document else [document]


def objects(listing: str) -> list[tuple[str, int, datetime]]:
    """Parse the lines ``key size time`` of ``fetch_base_backup.py list``. Other lines are ignored."""
    found = []
    for line in listing.splitlines():
        parts = line.rsplit(" ", 2)
        if len(parts) == 3 and "/" in parts[0] and parts[1].isdigit():
            found.append((parts[0], int(parts[1]), parse_time(parts[2])))
    return found


def segment(name: str) -> int | None:
    """Return the position of a WAL file, or None. The timeline is left out, it changes after a failover."""
    match = WAL_NAME.search("/" + name)
    return int(match[2], 16) * SEGMENTS_PER_LOG + int(match[3], 16) if match else None


def file_backup(
    volumes: dict[str, Any], parent: dict[str, Any], file_list: str, namespace: str, volume: str, now: datetime
) -> tuple[dict[str, Any], list[str]]:
    """Check the backup of one volume. The parent run may have failed elsewhere without harm for this volume."""
    problems: list[str] = []
    name = parent["metadata"]["name"]
    state = parent.get("status", {})
    lines = [
        entry
        for entry in items(volumes)
        if entry["spec"]["pod"]["namespace"] == namespace
        and entry["spec"]["volume"] == volume
        and entry["metadata"].get("labels", {}).get("velero.io/backup-name") == name
    ]
    done = [
        entry for entry in lines if entry["status"].get("phase") == "Completed" and entry["status"].get("snapshotID")
    ]
    if not done:
        states = ", ".join(entry["status"].get("phase") or "unknown" for entry in lines) or "no entry"
        return {"backup": name}, [f"the volume {volume} was not saved in {name}: {states}"]
    # Several pods can mount the volume. The first upload is the most careful choice for the database target.
    status = min(done, key=lambda entry: entry["status"]["startTimestamp"])["status"]
    progress = status.get("progress", {})
    if not progress.get("totalBytes") or progress.get("bytesDone") != progress["totalBytes"]:
        problems.append("the upload of the volume is empty or incomplete")
    expires = state.get("expiration")
    if not expires or parse_time(expires) <= now:
        problems.append("the file backup has expired or has no expiry date")
    listed = sum(1 for line in file_list.splitlines() if line.strip() and not line.startswith("d"))
    if not listed:
        problems.append("the file list of the snapshot is empty, so nobody has seen its content")
    return {
        "backup": name,
        "backup_phase": state.get("phase"),
        "backup_errors": state.get("errors", 0),
        "snapshot": status["snapshotID"],
        "bytes": progress.get("totalBytes", 0),
        "files_listed": listed,
        "from": status["startTimestamp"],
        "until": status["completionTimestamp"],
        "expires": expires,
    }, problems


def database_backup(
    backups: dict[str, Any], cluster: dict[str, Any], storage: str, target: datetime
) -> tuple[dict[str, Any], list[str]]:
    """Check that a base backup before *target* and every WAL file up to *target* really exist."""
    finished = [
        entry
        for entry in items(backups)
        if entry.get("spec", {}).get("cluster", {}).get("name") == cluster["metadata"]["name"]
        and entry.get("status", {}).get("phase") == "completed"
        and parse_time(entry["status"]["stoppedAt"]) <= target
    ]
    if not finished:
        return {}, ["no finished base backup is older than the target"]
    status = max(finished, key=lambda entry: entry["status"]["stoppedAt"])["status"]
    problems: list[str] = []
    first = cluster.get("status", {}).get("firstRecoverabilityPoint")
    if not first or target < parse_time(first):
        problems.append("the target is older than the retention of the database backups")

    stored = objects(storage)
    base = [size for key, size, _ in stored if f"/base/{status['backupId']}/" in f"/{key}" and ".tar" in key]
    if not sum(base):
        problems.append(f"the base backup {status['backupId']} is not in the storage")
    wal = sorted(
        (number, time)
        for key, size, time in stored
        if size and "/wals/" in f"/{key}" and (number := segment(key)) is not None
    )
    start = segment(status["beginWal"])
    # The first file that was archived after the target closes the window.
    end = min(
        (number for number, time in wal if time >= target and start is not None and number >= start), default=None
    )
    if start is None or end is None:
        problems.append("no WAL file was archived after the target, so the target cannot be reached")
        missing = 0
    else:
        missing = len(set(range(start, end + 1)) - {number for number, _ in wal})
        if missing:
            problems.append(f"{missing} WAL files are missing between the base backup and the target")
    return {
        "base_backup": status["backupId"],
        "base_from": status["startedAt"],
        "base_until": status["stoppedAt"],
        "wal_files": end - start + 1 - missing if start is not None and end is not None else 0,
        "oldest_possible_target": first,
    }, problems


def main(arguments: list[str] | None = None) -> int:
    """Read the input files, print the record and return the exit code."""
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    for name, text in (
        ("backup", "kubectl get backups.velero.io NAME -o json"),
        ("volume-backups", "kubectl get podvolumebackups.velero.io -l velero.io/backup-name=NAME -o json"),
        ("file-list", "kopia ls -lr SNAPSHOT_ID"),
        ("base-backups", "kubectl get backups.postgresql.cnpg.io -o json"),
        ("cluster", "kubectl get clusters.postgresql.cnpg.io NAME -o json"),
        ("storage-list", "fetch_base_backup.py list"),
    ):
        parser.add_argument(f"--{name}", required=True, type=Path, help=f"file with the output of: {text}")
    parser.add_argument("--namespace", required=True, help="namespace of the production installation")
    parser.add_argument("--volume", default="workdir", help="name of the volume in the pod (default: workdir)")
    parser.add_argument("--documents", required=True, type=int, help="records at the target, counted in production")
    parser.add_argument("--target", type=parse_time, help="target of the database (default: start of the file upload)")
    options = parser.parse_args(arguments)

    def load(path: Path) -> dict[str, Any]:
        return json.loads(path.read_text("utf-8"))

    now = datetime.now(UTC)
    files, problems = file_backup(
        load(options.volume_backups),
        load(options.backup),
        options.file_list.read_text("utf-8", errors="replace"),
        options.namespace,
        options.volume,
        now,
    )
    target = options.target or (parse_time(files["from"]) if "from" in files else None)
    database: dict[str, Any] = {}
    notes: list[str] = []
    if target is not None:
        if target > now:
            problems.append("the target is in the future")
        database, found = database_backup(
            load(options.base_backups), load(options.cluster), options.storage_list.read_text("utf-8"), target
        )
        problems += found
    if target is not None and "from" in files:
        if target < parse_time(files["from"]):
            notes.append("files that arrived after the target have no record in the database")
        elif target > parse_time(files["from"]):
            notes.append("documents that arrived after the file upload began can lack their file")
    if options.documents <= 0:
        problems.append("the independent count of the documents is missing")
    print(
        json.dumps(
            {
                "usable": not problems,
                "problems": problems,
                "notes": notes,
                "checked_at": now.isoformat(timespec="seconds"),
                "target": target.isoformat() if target else None,
                "expected_documents": options.documents,
                "files": files,
                "database": database,
            },
            indent=2,
        )
    )
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
