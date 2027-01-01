"""
Backup and restore tasks for DocuElevate.

Retention strategy
------------------
- **hourly** backups  – retained for 4 days  (``backup_retain_hourly``, default 96)
- **daily** backups   – retained for 3 weeks (``backup_retain_daily``,  default 21)
- **weekly** backups  – retained for 13 weeks (``backup_retain_weekly``, default 13)

Three separate Celery-beat entries call ``create_backup`` with the appropriate
``backup_type`` argument:
- every hour  → ``create_backup("hourly")``
- every day   → ``create_backup("daily")``
- every week  → ``create_backup("weekly")``

After each backup is created ``_apply_retention`` prunes old local backups for
that tier.  Remote copies are pruned by ``_prune_remote_backups`` which mirrors
the same retention limits.

Supported database backends
----------------------------
- **SQLite**    – dumped via Python's built-in ``sqlite3.iterdump()``; archive extension ``.db.gz``
- **PostgreSQL** – dumped via ``pg_dump --format=plain``; archive extension ``.pgsql.gz``
- **MySQL / MariaDB** – dumped via ``mysqldump --single-transaction``; archive extension ``.mysql.gz``

Restore verification
--------------------
When ``backup_restore_verification_enabled`` is on, SQLite archives are
replayed into a temporary file right after the dump.  PostgreSQL archives are
replayed by the scheduled ``verify_backup_restore`` task into a temporary
database on the separate server named by
``backup_restore_verification_postgres_url``; that database is dropped again
afterwards.  No verification ever restores into the live database.
"""

import gzip
import hashlib
import logging
import os
import shutil
import subprocess
import tempfile
import time
import zlib
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

from sqlalchemy.orm import Session

from app.celery_app import celery
from app.config import settings
from app.database import SessionLocal
from app.models import BackupRecord

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------

_BACKUP_TYPE_RETAIN: dict[str, str] = {
    "hourly": "backup_retain_hourly",
    "daily": "backup_retain_daily",
    "weekly": "backup_retain_weekly",
}

_BACKUP_TYPE_REMOTE_RETAIN: dict[str, str] = {
    "hourly": "backup_remote_retain_hourly",
    "daily": "backup_remote_retain_daily",
    "weekly": "backup_remote_retain_weekly",
}


#: When the daily and the weekly backup start, in UTC. The beat schedule uses the same values.
DAILY_BACKUP_AT = (2, 30)
WEEKLY_BACKUP_AT = (3, 10)  # Sundays

#: A backup can wait behind another one, so it only counts as missed after this time.
_CATCH_UP_AFTER = timedelta(hours=2)


def _last_start(backup_type: str, before: datetime) -> datetime:
    """Return the last scheduled start of the daily or weekly backup up to *before*."""
    hour, minute = DAILY_BACKUP_AT if backup_type == "daily" else WEEKLY_BACKUP_AT
    start = before.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if backup_type == "weekly":
        start -= timedelta(days=(start.weekday() + 1) % 7)
    if start > before:
        start -= timedelta(days=1 if backup_type == "daily" else 7)
    return start


def _missed_backup_type(now: datetime) -> str | None:
    """Return ``"daily"`` or ``"weekly"`` if its last scheduled run left no trace.

    A worker that is stopped in the middle of a dump, for example by a rollout, writes no record, and Celery does not
    repeat the task. A run that failed has a record and is not repeated here.
    """
    with SessionLocal() as db:
        for backup_type in ("daily", "weekly"):
            start = _last_start(backup_type, now - _CATCH_UP_AFTER)
            # Without any older record this is a new installation (or tier) that has missed nothing.
            records = db.query(BackupRecord.id).filter(BackupRecord.backup_type == backup_type)
            if records.first() and not records.filter(BackupRecord.created_at >= start).first():
                return backup_type
    return None


def _already_made(backup_type: str, now: datetime) -> bool:
    """Return whether the daily or weekly backup of the last scheduled time exists already.

    Redis hands out a waiting task a second time when it was reserved for more than an hour, and the hourly run may
    have made the backup up in the meantime (#2021). A failed run does not count, so it gets another try.
    """
    with SessionLocal() as db:
        made = db.query(BackupRecord.id).filter(
            BackupRecord.backup_type == backup_type,
            BackupRecord.status == "ok",
            BackupRecord.created_at >= _last_start(backup_type, now),
        )
        return made.first() is not None


def _remote_tier_enabled(backup_type: str) -> bool:
    """Return whether archives of *backup_type* should be copied to the remote destination."""
    raw = getattr(settings, "backup_remote_tiers", None)
    if not isinstance(raw, str):
        return True
    tiers = {part.strip().lower() for part in raw.split(",") if part.strip()}
    unknown = tiers - set(_BACKUP_TYPE_RETAIN)
    if unknown:
        # Fail safe: a typo must never exclude a tier and prune its remote copies.
        logger.error("Ignoring BACKUP_REMOTE_TIERS with unknown tier(s) %s; uploading all tiers", sorted(unknown))
        return True
    return backup_type in tiers


def _remote_retain(backup_type: str) -> int:
    """Return how many remote copies of *backup_type* to keep (0 when the tier is not uploaded)."""
    if not _remote_tier_enabled(backup_type):
        return 0
    remote_attr = _BACKUP_TYPE_REMOTE_RETAIN.get(backup_type, "backup_remote_retain_hourly")
    remote_value = getattr(settings, remote_attr, 0)
    if isinstance(remote_value, int) and remote_value > 0:
        return remote_value
    retain_attr = _BACKUP_TYPE_RETAIN.get(backup_type, "backup_retain_hourly")
    return max(1, int(getattr(settings, retain_attr, 96)))


#: Map of backend name → archive file extension.
_BACKEND_EXTENSIONS: dict[str, str] = {
    "sqlite": ".db.gz",
    "postgresql": ".pgsql.gz",
    "mysql": ".mysql.gz",
}

_AUTO_BACKUP_BUDGET_DIVISOR = 4
_AUTO_MIN_FREE_DIVISOR = 10
_AUTO_MIN_FREE_CAP_BYTES = 1024 * 1024 * 1024
_AUTO_MIN_FREE_FLOOR_BYTES = 64 * 1024 * 1024
_RESTORE_VERIFY_MAX_SQL_BYTES = 64 * 1024 * 1024
_RESTORE_VERIFY_TIMEOUT_SECONDS = 30
_FIRST_BACKUP_MIN_BYTES = 64 * 1024 * 1024


def _backup_dir() -> Path:
    """Return (and create) the local backup directory."""
    raw = getattr(settings, "backup_dir", None) or os.path.join(settings.workdir, "backups")
    path = Path(raw)
    path.mkdir(parents=True, exist_ok=True)
    return path


def _db_backend() -> str:
    """Return the database backend name (e.g. ``'sqlite'``, ``'postgresql'``, ``'mysql'``)."""
    from sqlalchemy.engine.url import make_url

    url = make_url(settings.database_url)
    return url.get_backend_name()


def _db_path() -> Path | None:
    """Return the SQLite database file path, or None for non-SQLite databases."""
    from sqlalchemy.engine.url import make_url

    url = make_url(settings.database_url)
    if url.get_backend_name() != "sqlite":
        return None
    db = url.database
    if not db or db == ":memory:":
        return None
    return Path(db)


def _archive_ext_for_backend(backend: str) -> str:
    """Return the archive file extension for the given database backend.

    Args:
        backend: Backend name as returned by
            ``sqlalchemy.engine.url.URL.get_backend_name()`` (e.g. ``'sqlite'``).

    Returns:
        File extension string including the leading dot, e.g. ``'.db.gz'``.
        Falls back to ``'.sql.gz'`` for unknown backends.
    """
    return _BACKEND_EXTENSIONS.get(backend, ".sql.gz")


def _sha256(path: Path) -> str:
    """Return the SHA-256 hex digest of *path*."""
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _validate_local_archive(rec: BackupRecord) -> tuple[bool, str | None]:
    """Validate a local recovery point before retention can protect or prune it.

    The compressed stream is consumed to EOF so gzip CRC/trailer failures and
    truncation cannot pass.  The bounded sample then checks the expected SQL
    dump markers for the backend.  A full isolated restore is a separate
    operational verification job and must never run against the live database.
    """
    path = Path(rec.local_path) if rec.local_path else None
    try:
        if path is None or not path.is_file():
            return False, "Local backup archive is missing."
        if path.stat().st_size <= 0:
            return False, "Local backup archive is empty."
        if not rec.checksum:
            return False, "Local backup archive has no stored checksum."
        actual_checksum = _sha256(path)
        if actual_checksum != rec.checksum:
            return False, "Local backup archive checksum does not match."
        prefix = bytearray()
        tail = bytearray()
        total_payload_bytes = 0
        with gzip.open(path, "rb") as archive:
            while chunk := archive.read(65536):
                total_payload_bytes += len(chunk)
                if len(prefix) < 65536:
                    prefix.extend(chunk[: 65536 - len(prefix)])
                tail.extend(chunk)
                if len(tail) > 65536:
                    del tail[:-65536]
        if not total_payload_bytes:
            return False, "Local backup archive contains no data."
        first = bytes(prefix).lstrip()
        last = bytes(tail).rstrip()
        suffix = path.name.lower()
        if suffix.endswith(".db.gz"):
            if not first.startswith(b"BEGIN TRANSACTION;") or not last.endswith(b"COMMIT;"):
                return False, "SQLite backup does not contain a complete SQL dump."
        elif suffix.endswith(".pgsql.gz"):
            if b"PostgreSQL database dump" not in prefix or b"SET " not in prefix:
                return False, "PostgreSQL backup does not contain a recognizable SQL dump."
            if b"PostgreSQL database dump complete" not in last:
                return False, "PostgreSQL backup does not contain a recognizable SQL dump."
        elif suffix.endswith(".mysql.gz"):
            if not (
                (b"MySQL dump" in prefix or b"MariaDB dump" in prefix)
                and b"/*!" in prefix
                and last.find(b"Dump completed on") >= 0
            ):
                return False, "MySQL backup does not contain a recognizable SQL dump."
        else:
            return False, "Local backup archive has an unsupported extension."
    except (OSError, EOFError, UnicodeDecodeError, gzip.BadGzipFile, zlib.error) as exc:
        return False, f"Local backup archive is unreadable: {exc}"
    return True, None


def _verify_sqlite_archive(archive_path: Path) -> tuple[str, str | None]:
    """Replay a SQLite dump into a disposable temporary database only."""
    import re
    import sqlite3

    forbidden_vacuum = re.compile(rb"\bVACUUM\s+INTO\b", re.IGNORECASE)

    try:
        payload = bytearray()
        with gzip.open(archive_path, "rb") as archive:
            while chunk := archive.read(65536):
                payload.extend(chunk)
                if len(payload) > _RESTORE_VERIFY_MAX_SQL_BYTES:
                    return (
                        "failed",
                        "Isolated SQLite restore verification failed: SQL dump exceeds the 64 MiB safety limit.",
                    )
        if forbidden_vacuum.search(payload):
            return "failed", "Isolated SQLite restore verification failed: VACUUM INTO is not permitted."
        sql_script = bytes(payload).decode("utf-8")
        with tempfile.TemporaryDirectory(prefix="docuelevate-backup-verify-") as directory:
            target = Path(directory) / "verification.db"
            connection = sqlite3.connect(target)
            try:
                connection.enable_load_extension(False)

                def authorizer(action, arg1, _arg2, _database, _source):
                    if action in (sqlite3.SQLITE_ATTACH, sqlite3.SQLITE_DETACH):
                        return sqlite3.SQLITE_DENY
                    return sqlite3.SQLITE_OK

                connection.set_authorizer(authorizer)
                deadline = time.monotonic() + _RESTORE_VERIFY_TIMEOUT_SECONDS
                connection.set_progress_handler(lambda: 1 if time.monotonic() >= deadline else 0, 1000)
                connection.executescript(sql_script)
            finally:
                connection.set_progress_handler(None, 0)
                connection.close()
    except (OSError, EOFError, UnicodeError, gzip.BadGzipFile, sqlite3.Error, zlib.error) as exc:
        return "failed", f"Isolated SQLite restore verification failed: {exc}"
    return "passed", "Isolated SQLite restore verification passed."


# Statements that only carry ownership or privileges.  They reference roles of
# the source cluster that do not exist on the disposable verification server, so
# they are skipped like ``pg_restore --no-owner --no-privileges`` would.
_PG_OWNERSHIP_PREFIXES: tuple[bytes, ...] = (b"GRANT ", b"REVOKE ", b"ALTER DEFAULT PRIVILEGES ")
_PG_DEFAULT_PORT = 5432


def _pg_endpoint(url: object) -> tuple[str, int]:
    """Return a normalised ``(host, port)`` pair for a SQLAlchemy PostgreSQL URL."""
    host = (getattr(url, "host", None) or "localhost").strip().lower()
    port = getattr(url, "port", None) or _PG_DEFAULT_PORT
    return host, int(port)


def _restore_verification_postgres_url() -> str | None:
    """Return the configured isolated PostgreSQL verification server URL, if any."""
    raw = getattr(settings, "backup_restore_verification_postgres_url", None)
    if isinstance(raw, str) and raw.strip():
        return raw.strip()
    return None


def _restore_verification_timeout() -> int:
    """Return the restore timeout in seconds (at least one minute)."""
    return max(60, _configured_non_negative_int("backup_restore_verification_timeout_seconds", 7200))


def _psql_command(url: object, database: str, *extra: str) -> tuple[list[str], dict[str, str]]:
    """Build a ``psql`` command for *database* on the server in *url*.

    The password is passed through ``PGPASSWORD`` so it never appears on the
    process command line.  ``-X`` ignores any ``.psqlrc`` on the worker.
    """
    env = os.environ.copy()
    password = getattr(url, "password", None)
    if password:
        env["PGPASSWORD"] = str(password)
    cmd: list[str] = ["psql", "-X", "--no-password", "-v", "ON_ERROR_STOP=1"]
    host = getattr(url, "host", None)
    if host:
        cmd.extend(["-h", str(host)])
    port = getattr(url, "port", None)
    if port:
        cmd.extend(["-p", str(port)])
    username = getattr(url, "username", None)
    if username:
        cmd.extend(["-U", str(username)])
    cmd.extend(["-d", database, *extra])
    return cmd, env


def _run_psql(url: object, database: str, sql: str, timeout: int = 300) -> str:
    """Run one SQL command with ``psql`` and return its unaligned output.

    Raises:
        RuntimeError: When ``psql`` exits with a non-zero code.
    """
    cmd, env = _psql_command(url, database, "-q", "-t", "-A", "-c", sql)
    # Arguments come from the admin-configured verification URL and from a
    # generated database name; shell=False prevents any shell interpretation.
    proc = subprocess.run(cmd, capture_output=True, env=env, timeout=timeout, check=False)  # noqa: S603
    if proc.returncode != 0:
        raise RuntimeError(f"psql exited with code {proc.returncode}: {proc.stderr.decode(errors='replace').strip()}")
    return proc.stdout.decode(errors="replace").strip()


def _iter_restorable_pg_lines(archive_path: Path):
    """Yield the lines of a plain ``pg_dump`` archive without ownership/privilege statements.

    Lines inside ``COPY ... FROM stdin;`` data blocks are passed through
    unchanged, so row data is never altered.
    """
    in_copy = False
    with gzip.open(archive_path, "rb") as archive:
        for line in archive:
            if in_copy:
                if line.rstrip(b"\r\n") == b"\\.":
                    in_copy = False
                yield line
                continue
            if line.startswith(b"COPY ") and line.rstrip().endswith(b"FROM stdin;"):
                in_copy = True
                yield line
                continue
            if line.startswith(_PG_OWNERSHIP_PREFIXES):
                continue
            if line.startswith(b"ALTER ") and b" OWNER TO " in line and line.rstrip().endswith(b";"):
                continue
            yield line


def _verify_postgresql_archive(archive_path: Path, target_url: str) -> tuple[str, str]:
    """Restore a ``.pgsql.gz`` archive into a throw-away database on an isolated server.

    A uniquely named database is created on the server in *target_url*, the
    dump is replayed in a single transaction with ``ON_ERROR_STOP``, a sanity
    query checks that tables and the Alembic revision exist, and the database
    is dropped again in every case.  The live database is never touched: the
    call refuses to run when the verification server is the live server.

    Returns:
        ``(status, detail)`` where status is ``passed``, ``failed`` (the dump
        did not restore) or ``error`` (the verification itself could not run).
    """
    import secrets

    from sqlalchemy.engine.url import make_url

    try:
        target = make_url(target_url)
        live = make_url(settings.database_url)
    except Exception:  # noqa: BLE001 - invalid URLs must not leak their content
        return "error", "Isolated PostgreSQL restore verification is misconfigured: invalid server URL."
    if target.get_backend_name() != "postgresql":
        return "error", "Isolated PostgreSQL restore verification requires a postgresql:// server URL."
    if _pg_endpoint(target) == _pg_endpoint(live):
        return (
            "error",
            "Isolated PostgreSQL restore verification refused: the verification server is the live database server.",
        )

    maintenance_db = target.database or "postgres"
    scratch_db = f"docuelevate_restore_verify_{secrets.token_hex(6)}"
    timeout = _restore_verification_timeout()
    started = time.monotonic()
    try:
        _run_psql(target, maintenance_db, f'CREATE DATABASE "{scratch_db}"')
    except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
        return "error", f"Isolated PostgreSQL restore verification could not create a scratch database: {exc}"[:2000]

    status, detail = "failed", "Isolated PostgreSQL restore verification failed."
    try:
        status, detail = _replay_postgresql_dump(archive_path, target, scratch_db, started + timeout)
        if status == "passed":
            summary = _run_psql(
                target,
                scratch_db,
                "SELECT (SELECT count(*) FROM information_schema.tables WHERE table_schema = 'public')::text"
                " || '|' || coalesce((SELECT string_agg(version_num, ',') FROM alembic_version), '')",
            )
            table_count, _, revision = summary.partition("|")
            if not table_count.isdigit() or int(table_count) == 0 or not revision:
                status, detail = "failed", "Isolated PostgreSQL restore produced no tables or no Alembic revision."
            else:
                elapsed = int(time.monotonic() - started)
                detail = (
                    f"Isolated PostgreSQL restore verification passed: {table_count} tables, "
                    f"revision {revision}, {elapsed}s."
                )
    except (OSError, RuntimeError, subprocess.SubprocessError, EOFError, gzip.BadGzipFile, zlib.error) as exc:
        status, detail = "failed", f"Isolated PostgreSQL restore verification failed: {exc}"
    finally:
        try:
            _run_psql(target, maintenance_db, f'DROP DATABASE IF EXISTS "{scratch_db}" WITH (FORCE)')
        except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
            logger.error("Could not drop restore verification database %s: %s", scratch_db, exc)
            detail = f"{detail} Cleanup of scratch database {scratch_db} failed."
    return status, detail[:2000]


def _replay_postgresql_dump(archive_path: Path, target: object, database: str, deadline: float) -> tuple[str, str]:
    """Stream a plain dump into ``psql`` for *database* and return ``(status, detail)``."""
    cmd, env = _psql_command(target, database, "-q", "--single-transaction")
    with tempfile.TemporaryFile() as stderr_file:
        proc = subprocess.Popen(  # noqa: S603
            cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=stderr_file,
            env=env,
        )
        stdin = proc.stdin
        if stdin is None:  # pragma: no cover – guaranteed by stdin=PIPE
            proc.kill()
            raise RuntimeError("psql produced no stdin pipe")
        timed_out = False
        try:
            for line in _iter_restorable_pg_lines(archive_path):
                if time.monotonic() >= deadline:
                    timed_out = True
                    break
                stdin.write(line)
        except BrokenPipeError:
            pass  # psql stopped early (ON_ERROR_STOP); its exit code and stderr explain why
        finally:
            try:
                stdin.close()
            except BrokenPipeError:
                pass
        try:
            proc.wait(timeout=max(1.0, deadline - time.monotonic()))
        except subprocess.TimeoutExpired:
            timed_out = True
        if timed_out:
            proc.kill()
            proc.wait()
            return "error", "Isolated PostgreSQL restore verification timed out."
        stderr_file.seek(0)
        stderr_text = stderr_file.read(4000).decode(errors="replace").strip()
    if proc.returncode != 0:
        return "failed", f"Isolated PostgreSQL restore verification failed: {stderr_text or proc.returncode}"
    return "passed", "Isolated PostgreSQL restore replay completed."


def _validate_records_outside_transaction(
    db: object, records: list[BackupRecord]
) -> list[tuple[int, bool, str | None]]:
    """Validate local archives without holding a database transaction open.

    Validation hashes and decompresses every archive, which takes minutes for a
    realistic retention window. Holding the read transaction open meanwhile
    trips PostgreSQL's ``idle_in_transaction_session_timeout`` and kills the
    connection, so every backup run fails. The relevant columns are copied into
    plain objects and the (read-only) transaction is ended before any file I/O.

    Args:
        db: Active SQLAlchemy session with no pending changes.
        records: Records loaded from *db*.

    Returns:
        ``(record_id, valid, detail)`` tuples in the order of *records*.
    """
    snapshots = [
        SimpleNamespace(id=rec.id, local_path=rec.local_path, checksum=rec.checksum, filename=rec.filename)
        for rec in records
    ]
    db.commit()
    results: list[tuple[int, bool, str | None]] = []
    for snap in snapshots:
        valid, detail = _validate_local_archive(snap)  # type: ignore[arg-type]
        results.append((snap.id, valid, detail))
    return results


def _mark_invalid_archive(rec: BackupRecord, detail: str) -> None:
    rec.status = "failed"
    rec.error_detail = detail[:2000]
    logger.warning("Backup archive %s failed integrity validation: %s", rec.filename, detail)


def _configured_non_negative_int(name: str, default: int = 0) -> int:
    """Read a non-negative integer setting without trusting dynamic mocks or corrupt DB values."""
    raw = getattr(settings, name, default)
    if isinstance(raw, bool):
        return default
    if isinstance(raw, (int, float, str)):
        try:
            return max(0, int(raw))
        except (TypeError, ValueError):
            pass
    return default


def _adaptive_cleanup_enabled() -> bool:
    raw = getattr(settings, "backup_adaptive_cleanup_enabled", True)
    return raw if isinstance(raw, bool) else True


def _accounted_file_bytes(path: Path) -> int:
    """Return a file size, tolerating a concurrent rename/removal only."""
    try:
        return path.stat().st_size if path.is_file() else 0
    except FileNotFoundError:
        return 0


def _backup_storage_snapshot(directory: Path) -> dict[str, int]:
    """Return current filesystem and archive usage without exposing paths."""
    usage = shutil.disk_usage(directory)
    published_bytes = sum(_accounted_file_bytes(path) for path in directory.glob("backup_*.gz"))
    partial_bytes = sum(_accounted_file_bytes(path) for path in directory.glob(".backup_*.partial"))
    backup_bytes = published_bytes + partial_bytes
    configured_budget = _configured_non_negative_int("backup_max_local_bytes")
    configured_min_free = _configured_non_negative_int("backup_min_free_bytes")
    max_local_bytes = configured_budget or max(1, usage.total // _AUTO_BACKUP_BUDGET_DIVISOR)
    min_free_bytes = configured_min_free or min(
        _AUTO_MIN_FREE_CAP_BYTES,
        max(_AUTO_MIN_FREE_FLOOR_BYTES, usage.total // _AUTO_MIN_FREE_DIVISOR),
    )
    return {
        "total_bytes": usage.total,
        "used_bytes": usage.used,
        "free_bytes": usage.free,
        "backup_bytes": backup_bytes,
        "partial_bytes": partial_bytes,
        "max_local_bytes": max_local_bytes,
        "min_free_bytes": min_free_bytes,
    }


def backup_storage_status() -> dict[str, int | bool | str | None]:
    """Return a user-safe snapshot for the admin dashboard and diagnostics."""
    try:
        state = _backup_storage_snapshot(_backup_dir())
    except OSError as exc:
        logger.error("Could not inspect backup storage: %s", exc)
        return {
            "total_bytes": 0,
            "used_bytes": 0,
            "free_bytes": 0,
            "backup_bytes": 0,
            "partial_bytes": 0,
            "max_local_bytes": 0,
            "min_free_bytes": 0,
            "healthy": False,
            "adaptive_cleanup_enabled": _adaptive_cleanup_enabled(),
            "storage_error": str(exc)[:1000],
        }
    state["healthy"] = bool(
        state["free_bytes"] >= state["min_free_bytes"] and state["backup_bytes"] <= state["max_local_bytes"]
    )
    state["adaptive_cleanup_enabled"] = _adaptive_cleanup_enabled()
    state["storage_error"] = None
    return state


def _estimated_backup_bytes(db: object, backup_type: str) -> int:
    """Estimate the next compressed dump from the newest successful local snapshot."""
    for restrict_to_tier in (True, False):
        query = db.query(BackupRecord).filter(BackupRecord.status == "ok", BackupRecord.local_path.isnot(None))
        if restrict_to_tier:
            query = query.filter(BackupRecord.backup_type == backup_type)
        rec = query.order_by(*BackupRecord.newest_first()).first()
        size = getattr(rec, "size_bytes", 0) if rec is not None else 0
        if isinstance(size, (int, float)) and size > 0:
            # Leave headroom for normal database growth and gzip ratio changes.
            return int(size * 1.25)
    # A first backup has no historical compressed size to extrapolate from.
    # Reserve a non-zero floor so a nearly-full volume cannot start a dump that
    # exhausts the filesystem before its final archive is available.
    db_path = _db_path()
    if db_path is not None:
        try:
            return max(_FIRST_BACKUP_MIN_BYTES, int(db_path.stat().st_size * 1.25))
        except OSError:
            pass
    return _FIRST_BACKUP_MIN_BYTES


def _apply_storage_budget(
    db: object,
    directory: Path,
    *,
    required_bytes: int = 0,
) -> dict[str, int | bool]:
    """Reclaim redundant local snapshots until the next dump can complete safely.

    The newest available local snapshot in each tier is protected. Remote copies
    remain recorded when their local copy is reclaimed.
    """
    state = _backup_storage_snapshot(directory)
    required_bytes = max(0, int(required_bytes))

    def has_capacity(snapshot: dict[str, int]) -> bool:
        return bool(
            snapshot["free_bytes"] >= snapshot["min_free_bytes"] + required_bytes
            and snapshot["backup_bytes"] + required_bytes <= snapshot["max_local_bytes"]
        )

    pruned_count = 0
    pruned_bytes = 0
    if not has_capacity(state) and _adaptive_cleanup_enabled():
        records = (
            db.query(BackupRecord)
            .filter(BackupRecord.status == "ok", BackupRecord.local_path.isnot(None))
            .order_by(*BackupRecord.newest_first())
            .all()
        )
        tiers = {rec.id: rec.backup_type for rec in records}
        validation = _validate_records_outside_transaction(db, records)
        protected_paths: set[str] = set()
        valid_records: list[BackupRecord] = []
        for tier in _BACKUP_TYPE_RETAIN:
            newest = None
            for record_id, valid, detail in validation:
                if tiers[record_id] != tier:
                    continue
                rec = db.get(BackupRecord, record_id)
                if rec is None:
                    continue
                if valid:
                    valid_records.append(rec)
                    if newest is None:
                        newest = rec
                else:
                    _mark_invalid_archive(rec, detail or "Local backup archive failed integrity validation.")
            if newest is not None:
                protected_paths.add(str(newest.local_path))

        for rec in reversed(valid_records):
            local_path = str(rec.local_path or "")
            if not local_path or local_path in protected_paths or not os.path.exists(local_path):
                continue
            try:
                size = os.path.getsize(local_path)
                os.remove(local_path)
            except OSError as exc:
                logger.warning("Failed to reclaim local backup %s: %s", rec.filename, exc)
                continue
            rec.local_path = None
            if not rec.remote_path:
                db.delete(rec)
            pruned_count += 1
            pruned_bytes += size
            logger.info("Reclaimed redundant local backup %s (%s bytes)", rec.filename, size)
            state = _backup_storage_snapshot(directory)
            if has_capacity(state):
                break
        db.commit()

    state = _backup_storage_snapshot(directory)
    return {
        **state,
        "required_bytes": required_bytes,
        "pruned_count": pruned_count,
        "pruned_bytes": pruned_bytes,
        "has_capacity": has_capacity(state),
        "adaptive_cleanup_enabled": _adaptive_cleanup_enabled(),
    }


def _prepare_backup_storage(backup_type: str, directory: Path) -> dict[str, int | bool]:
    """Apply normal retention first, then enforce the filesystem safety budget."""
    with SessionLocal() as db:
        for tier in _BACKUP_TYPE_RETAIN:
            _apply_retention(tier, db)
        required_bytes = _estimated_backup_bytes(db, backup_type)
        return _apply_storage_budget(db, directory, required_bytes=required_bytes)


def _storage_error_detail(state: dict[str, int | bool]) -> str:
    free_mib = int(state["free_bytes"]) // (1024 * 1024)
    reserve_mib = (int(state["min_free_bytes"]) + int(state["required_bytes"])) // (1024 * 1024)
    used_mib = int(state["backup_bytes"]) // (1024 * 1024)
    budget_mib = int(state["max_local_bytes"]) // (1024 * 1024)
    cleanup_hint = (
        "Adaptive cleanup could not reclaim enough redundant snapshots."
        if state["adaptive_cleanup_enabled"]
        else "Adaptive cleanup is disabled."
    )
    return (
        "Insufficient backup storage: "
        f"{free_mib} MiB free (at least {reserve_mib} MiB required); "
        f"local backups use {used_mib} MiB of a {budget_mib} MiB budget. "
        f"{cleanup_hint} Configure a separate backup directory or remote destination, or adjust the backup storage limits."
    )


def _record_backup_failure(filename: str, backup_type: str, detail: str) -> None:
    """Persist a bounded, user-safe failure message for the admin dashboard."""
    try:
        with SessionLocal() as db:
            db.add(
                BackupRecord(
                    filename=filename,
                    local_path=None,
                    backup_type=backup_type,
                    size_bytes=0,
                    checksum=None,
                    status="failed",
                    error_detail=detail[:2000],
                )
            )
            db.commit()
    except Exception:
        # A full local filesystem can also prevent a SQLite failure record.
        # Never hide the original backup diagnostic with a secondary write error.
        logger.exception("Could not persist backup failure status for %s", filename)


def _dump_sqlite(db_path: Path, dest: Path) -> None:
    """Write a gzip-compressed SQL dump of *db_path* to *dest*."""
    import sqlite3

    conn = sqlite3.connect(str(db_path))
    try:
        with gzip.open(str(dest), "wt", encoding="utf-8") as gz:
            for line in conn.iterdump():
                gz.write(line + "\n")
    finally:
        conn.close()


def _dump_postgresql(db_url: str, dest: Path) -> None:
    """Write a gzip-compressed ``pg_dump`` of the PostgreSQL database to *dest*.

    Uses ``PGPASSWORD`` environment variable so the password is never exposed on
    the process command line.

    Args:
        db_url: Full SQLAlchemy database URL (e.g. ``postgresql://user:pass@host/db``).
        dest: Destination path for the ``.pgsql.gz`` archive.

    Raises:
        RuntimeError: If ``pg_dump`` exits with a non-zero return code.
        FileNotFoundError: If the ``pg_dump`` binary is not found.
    """
    from sqlalchemy.engine.url import make_url

    url = make_url(db_url)
    env = os.environ.copy()
    if url.password:
        env["PGPASSWORD"] = str(url.password)

    # Command arguments are built from the SQLAlchemy URL (admin-configured DATABASE_URL),
    # not from user-controlled input.  shell=False (the default when passing a list) is used
    # so there is no shell interpretation of the argument values.
    cmd: list[str] = ["pg_dump", "--format=plain", "--no-password"]
    if url.host:
        cmd.extend(["-h", url.host])
    if url.port:
        cmd.extend(["-p", str(url.port)])
    if url.username:
        cmd.extend(["-U", url.username])
    if url.database:
        cmd.append(url.database)

    with gzip.open(str(dest), "wb") as gz:
        proc = subprocess.Popen(  # noqa: S603
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
        )
        stdout = proc.stdout
        if stdout is None:  # pragma: no cover – guaranteed by stdout=PIPE
            raise RuntimeError("pg_dump produced no stdout pipe")
        try:
            while True:
                chunk = stdout.read(65536)
                if not chunk:
                    break
                gz.write(chunk)
        finally:
            stdout.close()
            stderr_bytes = proc.stderr.read() if proc.stderr else b""
            proc.wait()

    if proc.returncode != 0:
        dest.unlink(missing_ok=True)
        raise RuntimeError(
            f"pg_dump exited with code {proc.returncode}: {stderr_bytes.decode(errors='replace').strip()}"
        )


def _dump_mysql(db_url: str, dest: Path) -> None:
    """Write a gzip-compressed ``mysqldump`` of the MySQL database to *dest*.

    Uses the ``MYSQL_PWD`` environment variable so the password is never exposed
    on the process command line.

    Args:
        db_url: Full SQLAlchemy database URL
            (e.g. ``mysql+pymysql://user:pass@host/db``).
        dest: Destination path for the ``.mysql.gz`` archive.

    Raises:
        RuntimeError: If ``mysqldump`` exits with a non-zero return code.
        FileNotFoundError: If the ``mysqldump`` binary is not found.
    """
    from sqlalchemy.engine.url import make_url

    url = make_url(db_url)
    env = os.environ.copy()
    if url.password:
        env["MYSQL_PWD"] = str(url.password)

    # Command arguments are built from the SQLAlchemy URL (admin-configured DATABASE_URL).
    # shell=False (list form) prevents shell interpretation of argument values.
    cmd: list[str] = ["mysqldump", "--single-transaction", "--routines", "--triggers"]
    if url.host:
        cmd.extend(["-h", url.host])
    if url.port:
        cmd.extend(["-P", str(url.port)])
    if url.username:
        cmd.extend(["-u", url.username])
    if url.database:
        cmd.append(url.database)

    with gzip.open(str(dest), "wb") as gz:
        proc = subprocess.Popen(  # noqa: S603
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
        )
        stdout = proc.stdout
        if stdout is None:  # pragma: no cover – guaranteed by stdout=PIPE
            raise RuntimeError("mysqldump produced no stdout pipe")
        try:
            while True:
                chunk = stdout.read(65536)
                if not chunk:
                    break
                gz.write(chunk)
        finally:
            stdout.close()
            stderr_bytes = proc.stderr.read() if proc.stderr else b""
            proc.wait()

    if proc.returncode != 0:
        dest.unlink(missing_ok=True)
        raise RuntimeError(
            f"mysqldump exited with code {proc.returncode}: {stderr_bytes.decode(errors='replace').strip()}"
        )


def _restore_sqlite(db_path: Path, archive_path: Path) -> None:
    """Restore a SQLite database from a gzip-compressed SQL dump archive.

    Validates the SQL by replaying it on an in-memory database before touching
    the live file.  Saves a ``<db_path>.pre_restore`` rollback copy first.

    Args:
        db_path: Path to the live SQLite database file to overwrite.
        archive_path: Path to the ``.db.gz`` gzip-compressed SQL dump.

    Raises:
        ValueError: If the archive cannot be decompressed or contains invalid SQL.
        RuntimeError: If writing the restored database fails.
    """
    import shutil
    import sqlite3

    # Decompress and read SQL statements
    try:
        with gzip.open(str(archive_path), "rt", encoding="utf-8") as gz:
            sql_script = gz.read()
    except Exception as exc:
        raise ValueError(f"Failed to decompress backup file: {exc}") from exc

    # Validate by replaying on an in-memory database
    try:
        mem_conn = sqlite3.connect(":memory:")
        mem_conn.executescript(sql_script)
        mem_conn.close()
    except sqlite3.Error as exc:
        raise ValueError(f"Backup file contains invalid SQL: {exc}") from exc

    # Preserve the current DB before overwriting
    bak = str(db_path) + ".pre_restore"
    try:
        shutil.copy2(str(db_path), bak)
    except OSError as exc:
        logger.warning(f"Could not create pre-restore backup at {bak}: {exc}")

    try:
        restore_conn = sqlite3.connect(str(db_path))
        restore_conn.executescript(sql_script)
        restore_conn.close()
    except sqlite3.Error as exc:
        # Attempt rollback to the pre-restore copy
        try:
            if os.path.exists(bak):
                shutil.copy2(bak, str(db_path))
        except OSError as rollback_exc:
            logger.error(f"Rollback failed; database may be corrupted: {rollback_exc}")
        raise RuntimeError(f"SQLite restore failed: {exc}") from exc


def _restore_postgresql(db_url: str, archive_path: Path) -> None:
    """Restore a PostgreSQL database from a gzip-compressed SQL dump archive.

    Pipes the decompressed dump to ``psql``.  Uses ``PGPASSWORD`` so the
    password is never exposed on the process command line.

    Args:
        db_url: Full SQLAlchemy database URL.
        archive_path: Path to the ``.pgsql.gz`` gzip-compressed ``pg_dump`` archive.

    Raises:
        RuntimeError: If ``psql`` exits with a non-zero return code.
        FileNotFoundError: If the ``psql`` binary is not found.
    """
    from sqlalchemy.engine.url import make_url

    url = make_url(db_url)
    env = os.environ.copy()
    if url.password:
        env["PGPASSWORD"] = str(url.password)

    # Command arguments are built from the SQLAlchemy URL (admin-configured DATABASE_URL).
    # shell=False (list form) prevents shell interpretation of argument values.
    cmd: list[str] = ["psql", "--no-password"]
    if url.host:
        cmd.extend(["-h", url.host])
    if url.port:
        cmd.extend(["-p", str(url.port)])
    if url.username:
        cmd.extend(["-U", url.username])
    if url.database:
        cmd.append(url.database)

    with gzip.open(str(archive_path), "rb") as gz:
        proc = subprocess.Popen(  # noqa: S603
            cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
        )
        _, stderr_bytes = proc.communicate(input=gz.read())

    if proc.returncode != 0:
        raise RuntimeError(f"psql exited with code {proc.returncode}: {stderr_bytes.decode(errors='replace').strip()}")


def _restore_mysql(db_url: str, archive_path: Path) -> None:
    """Restore a MySQL database from a gzip-compressed SQL dump archive.

    Pipes the decompressed dump to ``mysql``.  Uses the ``MYSQL_PWD``
    environment variable so the password is never exposed on the command line.

    Args:
        db_url: Full SQLAlchemy database URL.
        archive_path: Path to the ``.mysql.gz`` gzip-compressed ``mysqldump`` archive.

    Raises:
        RuntimeError: If ``mysql`` exits with a non-zero return code.
        FileNotFoundError: If the ``mysql`` binary is not found.
    """
    from sqlalchemy.engine.url import make_url

    url = make_url(db_url)
    env = os.environ.copy()
    if url.password:
        env["MYSQL_PWD"] = str(url.password)

    # Command arguments are built from the SQLAlchemy URL (admin-configured DATABASE_URL).
    # shell=False (list form) prevents shell interpretation of argument values.
    cmd: list[str] = ["mysql"]
    if url.host:
        cmd.extend(["-h", url.host])
    if url.port:
        cmd.extend(["-P", str(url.port)])
    if url.username:
        cmd.extend(["-u", url.username])
    if url.database:
        cmd.append(url.database)

    with gzip.open(str(archive_path), "rb") as gz:
        proc = subprocess.Popen(  # noqa: S603
            cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
        )
        _, stderr_bytes = proc.communicate(input=gz.read())

    if proc.returncode != 0:
        raise RuntimeError(f"mysql exited with code {proc.returncode}: {stderr_bytes.decode(errors='replace').strip()}")


def _apply_retention(backup_type: str, db: object) -> None:
    """Delete local backups beyond the retention limit for *backup_type*.

    Args:
        backup_type: One of ``hourly``, ``daily``, ``weekly``.
        db: Active SQLAlchemy session.
    """
    retain_attr = _BACKUP_TYPE_RETAIN.get(backup_type, "backup_retain_hourly")
    # A local tier must always keep at least one recovery point, even if a
    # stale database-backed setting predates the current validation rules.
    retain = max(1, int(getattr(settings, retain_attr, 96)))

    # Count actual successful local recovery points. Failed attempts and
    # remote-only records must never evict the newest usable local archive.
    candidates = (
        db.query(BackupRecord)
        .filter(
            BackupRecord.backup_type == backup_type,
            BackupRecord.status == "ok",
            BackupRecord.local_path.isnot(None),
        )
        .order_by(*BackupRecord.newest_first())
        .all()
    )

    records = []
    for record_id, valid, detail in _validate_records_outside_transaction(db, candidates):
        rec = db.get(BackupRecord, record_id)
        if rec is None:
            continue
        if valid:
            records.append(rec)
            continue
        _mark_invalid_archive(rec, detail or "Local backup archive failed integrity validation.")

    to_prune = records[retain:]
    for rec in to_prune:
        removed = not (rec.local_path and os.path.exists(rec.local_path))
        if rec.local_path and os.path.exists(rec.local_path):
            try:
                os.remove(rec.local_path)
                removed = True
                logger.info(f"Pruned local backup: {rec.local_path}")
            except OSError as exc:
                logger.warning(f"Failed to remove local backup {rec.local_path}: {exc}")
        if not removed:
            continue
        rec.local_path = None
        # If no remote copy either, delete the record entirely
        if not rec.remote_path:
            db.delete(rec)

    db.commit()


def _prune_remote_backups(backup_type: str, db: object) -> None:
    """Prune remote backup records beyond the retention limit.

    The actual remote deletion is best-effort (logged but not fatal).

    Args:
        backup_type: One of ``hourly``, ``daily``, ``weekly``.
        db: Active SQLAlchemy session.
    """
    retain = _remote_retain(backup_type)

    # Count only successful records that still have a remote recovery point.
    records = (
        db.query(BackupRecord)
        .filter(
            BackupRecord.backup_type == backup_type,
            BackupRecord.status == "ok",
            BackupRecord.remote_path.isnot(None),
        )
        .order_by(*BackupRecord.newest_first())
        .all()
    )

    to_prune = [r for r in records[retain:] if r.remote_path]
    for rec in to_prune:
        if not _delete_remote_copy(rec):
            continue
        rec.remote_path = None
        rec.remote_destination = None
        if not rec.local_path:
            db.delete(rec)

    db.commit()


def _delete_remote_copy(rec: BackupRecord) -> bool:  # noqa: C901
    """Best-effort deletion of the remote copy described by *rec*.

    Return ``True`` only when the provider confirms deletion. Retention keeps
    the database reference when deletion is unsupported or fails so a remote
    recovery point never becomes an untracked orphan.
    """
    dest = rec.remote_destination
    remote_path = rec.remote_path
    if not dest or not remote_path:
        return False

    try:
        if dest == "s3":
            import boto3

            s3 = boto3.client(
                "s3",
                region_name=settings.aws_region,
                aws_access_key_id=settings.aws_access_key_id,
                aws_secret_access_key=settings.aws_secret_access_key,
            )
            s3.delete_object(Bucket=settings.s3_bucket_name, Key=remote_path)
            logger.info(f"Deleted remote S3 backup: s3://{settings.s3_bucket_name}/{remote_path}")
            return True

        elif dest == "dropbox":
            import dropbox as dbx_module

            dbx = dbx_module.Dropbox(settings.dropbox_refresh_token)
            dbx.files_delete_v2(remote_path)
            logger.info(f"Deleted remote Dropbox backup: {remote_path}")
            return True

        elif dest in ("ftp", "sftp", "nextcloud", "webdav", "google_drive", "onedrive", "email"):
            # For other providers best-effort is logged only – deletion not implemented yet.
            logger.debug(f"Remote deletion not implemented for destination '{dest}', skipping {remote_path}")
            return False

        logger.warning("Unknown remote backup destination '%s'; keeping its recovery record", dest)
        return False

    except Exception as exc:
        logger.warning(f"Failed to delete remote backup {remote_path} from {dest}: {exc}")
        return False


def _upload_remote(archive_path: Path, filename: str) -> tuple[str, str] | None:  # noqa: C901
    """Upload *archive_path* to the configured remote destination.

    Returns:
        ``(destination, remote_path)`` on success, ``None`` on failure or when
        no remote destination is configured.
    """
    dest = getattr(settings, "backup_remote_destination", None)
    if not dest:
        return None

    remote_folder = getattr(settings, "backup_remote_folder", "backups") or "backups"
    remote_key = f"{remote_folder}/{filename}"

    try:
        if dest == "s3":
            import boto3

            s3 = boto3.client(
                "s3",
                region_name=settings.aws_region,
                aws_access_key_id=settings.aws_access_key_id,
                aws_secret_access_key=settings.aws_secret_access_key,
            )
            with open(archive_path, "rb") as fh:
                s3.upload_fileobj(fh, settings.s3_bucket_name, remote_key)
            logger.info(f"Uploaded backup to S3: s3://{settings.s3_bucket_name}/{remote_key}")
            return (dest, remote_key)

        elif dest == "dropbox":
            import dropbox as dbx_module

            dbx = dbx_module.Dropbox(settings.dropbox_refresh_token)
            dropbox_path = f"/{remote_key}"
            with open(archive_path, "rb") as fh:
                dbx.files_upload(fh.read(), dropbox_path, mode=dbx_module.files.WriteMode("overwrite"))
            logger.info(f"Uploaded backup to Dropbox: {dropbox_path}")
            return (dest, dropbox_path)

        elif dest == "email":
            _email_backup(archive_path, filename)
            return (dest, f"email:{filename}")

        elif dest == "nextcloud":
            import requests

            url = f"{settings.nextcloud_upload_url}/{remote_key}"
            with open(archive_path, "rb") as fh:
                resp = requests.put(
                    url,
                    data=fh,
                    auth=(settings.nextcloud_username, settings.nextcloud_password),
                    timeout=120,
                )
            resp.raise_for_status()
            logger.info(f"Uploaded backup to Nextcloud: {url}")
            return (dest, url)

        elif dest == "webdav":
            import requests

            url = f"{settings.webdav_url}/{remote_key}"
            with open(archive_path, "rb") as fh:
                resp = requests.put(
                    url,
                    data=fh,
                    auth=(settings.webdav_username, settings.webdav_password),
                    verify=settings.webdav_verify_ssl,
                    timeout=120,
                )
            resp.raise_for_status()
            logger.info(f"Uploaded backup to WebDAV: {url}")
            return (dest, url)

        else:
            logger.warning(f"Backup remote destination '{dest}' upload not implemented; keeping local only.")
            return None

    except Exception as exc:
        logger.error(f"Failed to upload backup to {dest}: {exc}", exc_info=True)
        return None


def _email_backup(archive_path: Path, filename: str) -> None:
    """Send *archive_path* as an e-mail attachment to the default recipient."""
    import smtplib
    from email.mime.application import MIMEApplication
    from email.mime.multipart import MIMEMultipart
    from email.mime.text import MIMEText

    recipient = settings.email_default_recipient
    if not recipient:
        raise ValueError("email_default_recipient is not configured")

    msg = MIMEMultipart()
    msg["Subject"] = f"[DocuElevate] Database backup – {filename}"
    msg["From"] = settings.email_sender or settings.email_username or "docuelevate@localhost"
    msg["To"] = recipient

    body = MIMEText(f"Automated database backup from DocuElevate.\n\nFile: {filename}\n", "plain")
    msg.attach(body)

    with open(archive_path, "rb") as fh:
        part = MIMEApplication(fh.read(), Name=filename)
        part["Content-Disposition"] = f'attachment; filename="{filename}"'
        msg.attach(part)

    with smtplib.SMTP(settings.email_host, settings.email_port, timeout=60) as server:
        if settings.email_use_tls:
            server.starttls()
        if settings.email_username and settings.email_password:
            server.login(settings.email_username, settings.email_password)
        server.sendmail(msg["From"], [recipient], msg.as_string())

    logger.info(f"Backup e-mailed to {recipient}: {filename}")


# ---------------------------------------------------------------------------
# Public Celery tasks
# ---------------------------------------------------------------------------


@celery.task(name="app.tasks.backup_tasks.create_backup", bind=True)
def create_backup(self, backup_type: str = "hourly", catch_up: bool = False, scheduled: bool = False) -> dict:
    """Create a database backup archive and apply retention.

    Supports SQLite (``.db.gz``), PostgreSQL (``.pgsql.gz``), and
    MySQL / MariaDB (``.mysql.gz``) databases.  The native dump tool for the
    configured backend (``sqlite3``, ``pg_dump``, or ``mysqldump``) must be
    available on the worker's ``PATH``.

    Args:
        backup_type: ``"hourly"``, ``"daily"``, or ``"weekly"``.
        catch_up: Make the daily or weekly backup instead if its last scheduled run was cut off.
        scheduled: Skip a daily or weekly backup that exists already for its last scheduled time. A backup that
            somebody starts by hand is always made.

    Returns:
        A dict with ``filename``, ``size_bytes``, and ``status``.
    """
    if backup_type not in _BACKUP_TYPE_RETAIN:
        backup_type = "hourly"

    if not getattr(settings, "backup_enabled", True):
        logger.debug("Backup is disabled; skipping create_backup task.")
        return {"status": "disabled"}

    if catch_up:
        try:
            missed = _missed_backup_type(datetime.now(timezone.utc))
        except Exception:
            logger.exception("Could not check for a missed backup; making the %s one", backup_type)
        else:
            if missed:
                logger.warning(
                    "The last %s backup is missing; making it now instead of the %s one", missed, backup_type
                )
                backup_type = missed

    if scheduled and backup_type != "hourly":
        try:
            made = _already_made(backup_type, datetime.now(timezone.utc))
        except Exception:
            logger.exception("Could not check for an existing %s backup; making it", backup_type)
        else:
            if made:
                logger.info("The %s backup for this scheduled time exists already; skipping", backup_type)
                return {"status": "skipped", "detail": "already made"}

    backend = _db_backend()
    ext = _archive_ext_for_backend(backend)

    # Microseconds prevent concurrent hourly/daily/weekly schedules from
    # targeting the same archive name at a tier boundary.
    ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H-%M-%S-%f")
    filename = f"backup_{backup_type}_{ts}{ext}"
    try:
        directory = _backup_dir()
    except OSError as exc:
        detail = f"Backup directory is unavailable: {exc}"
        logger.error("%s", detail, exc_info=True)
        _record_backup_failure(filename, backup_type, detail)
        return {"status": "error", "detail": detail}
    archive_path = directory / filename
    partial_path = directory / f".{filename}.partial"

    # SQLite: verify the database file exists before attempting to dump it
    db_path: Path | None = None
    if backend == "sqlite":
        db_path = _db_path()
        if db_path is None:
            logger.warning("Backup task skipped: in-memory SQLite databases are not supported.")
            return {"status": "unsupported_db"}
        if not db_path.exists():
            logger.error(f"Database file not found: {db_path}")
            return {"status": "error", "detail": f"DB file missing: {db_path}"}
    elif backend not in ("postgresql", "mysql"):
        logger.warning(f"Backup task skipped: unsupported database backend '{backend}'.")
        return {"status": "unsupported_db"}

    try:
        storage_state = _prepare_backup_storage(backup_type, directory)
    except Exception as exc:
        detail = f"Backup storage preflight failed: {exc}"
        logger.error("%s", detail, exc_info=True)
        _record_backup_failure(filename, backup_type, detail)
        return {"status": "error", "detail": detail}
    if not storage_state["has_capacity"]:
        detail = _storage_error_detail(storage_state)
        logger.error("Backup skipped before dump: %s", detail)
        _record_backup_failure(filename, backup_type, detail)
        return {"status": "error", "detail": detail, "storage": storage_state}

    checksum: str | None = None
    size_bytes = 0
    remote_destination: str | None = None
    remote_path: str | None = None

    try:
        if backend == "sqlite":
            # db_path is guaranteed non-None: we returned early if it were None
            if db_path is None:  # pragma: no cover
                return {"status": "error", "detail": "db_path unexpectedly None"}
            _dump_sqlite(db_path, partial_path)
        elif backend == "postgresql":
            _dump_postgresql(settings.database_url, partial_path)
        elif backend == "mysql":
            _dump_mysql(settings.database_url, partial_path)
        size_bytes = partial_path.stat().st_size
        checksum = _sha256(partial_path)
        partial_path.replace(archive_path)
        logger.info(f"Created {backup_type} backup: {archive_path} ({size_bytes:,} bytes)")
    except Exception as exc:
        partial_path.unlink(missing_ok=True)
        logger.error(f"Failed to create backup archive {filename}: {exc}", exc_info=True)
        _record_backup_failure(filename, backup_type, str(exc))
        return {"status": "error", "detail": str(exc)}

    # Do not let a structurally invalid replacement evict an older recovery
    # point. Keep the archive and a failed record for diagnosis.
    candidate = BackupRecord(
        filename=filename,
        local_path=str(archive_path),
        backup_type=backup_type,
        size_bytes=size_bytes,
        checksum=checksum,
        status="ok",
    )
    valid, validation_detail = _validate_local_archive(candidate)
    if not valid:
        detail = validation_detail or "Backup archive failed integrity validation."
        _mark_invalid_archive(candidate, detail)
        with SessionLocal() as db:
            db.add(candidate)
            db.commit()
        return {"status": "error", "detail": detail, "filename": filename}

    verification_enabled = getattr(settings, "backup_restore_verification_enabled", False) is True
    if not verification_enabled:
        candidate.verification_status = "skipped"
        candidate.verification_detail = "Isolated restore verification is disabled."
    elif backend == "sqlite":
        candidate.verification_at = datetime.now(timezone.utc)
        candidate.verification_status, candidate.verification_detail = _verify_sqlite_archive(archive_path)
    elif backend == "postgresql" and _restore_verification_postgres_url():
        # A full PostgreSQL restore can take as long as the dump, so it runs in
        # the scheduled ``verify_backup_restore`` task instead of here.  The
        # status stays empty until that task records a result.
        candidate.verification_status = None
        candidate.verification_detail = None
    else:
        candidate.verification_status = "unsupported"
        candidate.verification_detail = (
            f"Isolated restore verification is not available for the {backend} backend without "
            "an isolated verification server; backup was structurally validated."
        )

    if candidate.verification_status == "failed":
        detail = candidate.verification_detail or "Isolated restore verification failed."
        _mark_invalid_archive(candidate, detail)
        with SessionLocal() as db:
            db.add(candidate)
            db.commit()
        return {"status": "error", "detail": detail, "filename": filename}

    # Optional remote upload (only for tiers listed in BACKUP_REMOTE_TIERS)
    remote_configured = bool(getattr(settings, "backup_remote_destination", None))
    if remote_configured and _remote_tier_enabled(backup_type):
        result = _upload_remote(archive_path, filename)
        if result:
            remote_destination, remote_path = result
    elif remote_configured:
        logger.info("Skipping remote upload for %s backup: tier not in BACKUP_REMOTE_TIERS", backup_type)

    with SessionLocal() as db:
        rec = candidate
        rec.error_detail = None
        rec.remote_destination = remote_destination
        rec.remote_path = remote_path
        db.add(rec)
        db.commit()

        # Apply retention policy for this tier
        _apply_retention(backup_type, db)
        if remote_configured:
            _prune_remote_backups(backup_type, db)

    return {
        "filename": filename,
        "size_bytes": size_bytes,
        "status": "ok",
        "remote_destination": remote_destination,
        "storage": backup_storage_status(),
    }


@celery.task(name="app.tasks.backup_tasks.cleanup_old_backups")
def cleanup_old_backups() -> dict:
    """Manually trigger retention clean-up for all backup tiers.

    This is also called automatically after each ``create_backup`` run.
    """
    with SessionLocal() as db:
        for btype in ("hourly", "daily", "weekly"):
            _apply_retention(btype, db)
            _prune_remote_backups(btype, db)
        storage = _apply_storage_budget(db, _backup_dir())
    return {"status": "ok", "storage": storage}


def _select_restore_candidate(db: Session, record_id: int | None) -> SimpleNamespace | None:
    """Return a detached snapshot of the archive to verify, or ``None``.

    Without *record_id* the newest successful local archive of the current
    backend is chosen.  The read transaction is ended before returning so the
    long-running file work below never holds a database connection idle.
    """
    query = db.query(BackupRecord).filter(BackupRecord.status == "ok", BackupRecord.local_path.isnot(None))
    if record_id is not None:
        query = query.filter(BackupRecord.id == record_id)
    else:
        query = query.filter(BackupRecord.filename.like(f"%{_archive_ext_for_backend(_db_backend())}"))
    rec = query.order_by(*BackupRecord.newest_first()).first()
    snapshot = (
        SimpleNamespace(id=rec.id, local_path=rec.local_path, checksum=rec.checksum, filename=rec.filename)
        if rec is not None
        else None
    )
    db.commit()
    return snapshot


@celery.task(
    name="app.tasks.backup_tasks.verify_backup_restore",
    soft_time_limit=max(60, int(getattr(settings, "backup_restore_verification_timeout_seconds", 7200) or 7200)) + 300,
    time_limit=max(60, int(getattr(settings, "backup_restore_verification_timeout_seconds", 7200) or 7200)) + 600,
)
def verify_backup_restore(record_id: int | None = None) -> dict:
    """Restore a local backup archive into an isolated, disposable database.

    The archive's size, checksum, and gzip stream are validated first.  A
    PostgreSQL archive is then replayed into a temporary database on the
    server named by ``BACKUP_RESTORE_VERIFICATION_POSTGRES_URL`` and dropped
    afterwards; a SQLite archive is replayed into a temporary file.  The
    result is stored on the archive's ``BackupRecord`` so the backup dashboard
    and ``/api/backup/storage`` show when the last restore was proven.

    Args:
        record_id: Archive to verify.  Defaults to the newest successful archive.

    Returns:
        A dict with ``status`` and, when an archive was checked, ``filename``,
        ``verification_status`` and ``verification_detail``.
    """
    if getattr(settings, "backup_restore_verification_enabled", False) is not True:
        return {"status": "disabled"}

    with SessionLocal() as db:
        snapshot = _select_restore_candidate(db, record_id)
    if snapshot is None:
        return {"status": "no_backup"}

    filename = str(snapshot.filename).lower()
    valid, structural_detail = _validate_local_archive(snapshot)  # type: ignore[arg-type]
    if not valid:
        status, detail = "failed", structural_detail or "Backup archive failed integrity validation."
    elif filename.endswith(".pgsql.gz"):
        target_url = _restore_verification_postgres_url()
        if target_url is None:
            return {"status": "not_configured"}
        status, detail = _verify_postgresql_archive(Path(snapshot.local_path), target_url)
    elif filename.endswith(".db.gz"):
        status, detail = _verify_sqlite_archive(Path(snapshot.local_path))
        detail = detail or ""
    else:
        return {"status": "unsupported", "filename": snapshot.filename}

    with SessionLocal() as db:
        rec = db.query(BackupRecord).filter(BackupRecord.id == snapshot.id).first()
        if rec is not None:
            rec.verification_at = datetime.now(timezone.utc)
            rec.verification_status = status
            rec.verification_detail = detail[:2000]
            if not valid:
                # Same treatment as retention: a corrupt archive is no recovery point.
                _mark_invalid_archive(rec, detail)
            db.commit()

    log = logger.info if status == "passed" else logger.error
    log("Restore verification of %s: %s (%s)", snapshot.filename, status, detail)
    return {
        "status": "ok",
        "filename": snapshot.filename,
        "verification_status": status,
        "verification_detail": detail,
    }
