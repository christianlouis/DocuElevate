"""Process-safe per-account coordination between deletion and document work."""

import asyncio
import fcntl
import hashlib
import logging
import threading
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass
from pathlib import Path

from sqlalchemy import create_engine, text
from sqlalchemy.engine import Connection, Engine
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.pool import NullPool

from app.config import settings

logger = logging.getLogger(__name__)

_local = threading.local()
_registry_guard = threading.Lock()
_thread_locks: dict[str, threading.RLock] = {}
_pg_engines: dict[Engine, Engine] = {}
_shared_locks: dict[Engine, "_SharedPgLocks"] = {}


def _dedicated_pg_engine(bind):
    # Locks must not exhaust the application's bounded connection pool.
    with _registry_guard:
        if bind not in _pg_engines:
            _pg_engines[bind] = create_engine(
                bind.url,
                creator=bind.pool._creator,
                poolclass=NullPool,
                isolation_level="AUTOCOMMIT",
            )
        return _pg_engines[bind]


# A session that already holds a shared lock gets it again even while a deletion
# waits for the exclusive one. Look for that waiter first, so a busy account
# cannot keep its own deletion waiting forever.
_TRY_SHARED_LOCK = text(
    """
    SELECT CASE WHEN EXISTS (
        SELECT 1 FROM pg_locks
        WHERE locktype = 'advisory' AND NOT granted AND mode = 'ExclusiveLock' AND objsubid = 1
          AND database = (SELECT oid FROM pg_database WHERE datname = current_database())
          AND ((classid::bigint << 32) | objid::bigint) = :key
    ) THEN false ELSE pg_try_advisory_lock_shared(:key) END
    """
)


@dataclass(frozen=True)
class _SharedLease:
    lock_id: int
    generation: int


class _SharedPgLocks:
    """Hold the shared account locks of all requests in this process on one connection.

    PostgreSQL counts advisory locks per session, so any number of requests can
    lock and unlock on the same connection. A connection per request would let a
    burst of requests use up every connection of the server.
    """

    def __init__(self, engine: Engine) -> None:
        self._engine = engine
        self._guard = threading.Lock()
        self._connection: Connection | None = None
        self._generation = 0

    def acquire(self, lock_id: int) -> _SharedLease | None:
        """Take the lock without waiting; ``None`` while a deletion holds it or waits for it."""
        with self._guard:
            reused = self._connection is not None
            try:
                acquired = self._try_lock(lock_id)
            except SQLAlchemyError:
                self._discard()
                if not reused:
                    raise
                # The server closed the connection since the last request.
                try:
                    acquired = self._try_lock(lock_id)
                except SQLAlchemyError:
                    self._discard()
                    raise
            return _SharedLease(lock_id, self._generation) if acquired else None

    def release(self, lease: _SharedLease) -> None:
        """Give one lock back. PostgreSQL already dropped it when the connection was lost."""
        with self._guard:
            if self._connection is None or lease.generation != self._generation:
                logger.warning("Account lock was lost with its database connection before the request ended")
                return
            try:
                released = self._connection.execute(
                    text("SELECT pg_advisory_unlock_shared(:key)"), {"key": lease.lock_id}
                ).scalar()
            except SQLAlchemyError:
                self._discard()
                raise
            if released is not True:
                raise RuntimeError("PostgreSQL lifecycle lock was not released")

    def _try_lock(self, lock_id: int) -> bool:
        if self._connection is None:
            self._connection = self._engine.connect()
        return self._connection.execute(_TRY_SHARED_LOCK, {"key": lock_id}).scalar() is True

    def _discard(self) -> None:
        connection, self._connection = self._connection, None
        self._generation += 1
        if connection is not None:
            connection.invalidate()
            connection.close()


def _shared_pg_locks(bind: Engine) -> _SharedPgLocks:
    engine = _dedicated_pg_engine(bind)
    with _registry_guard:
        return _shared_locks.setdefault(engine, _SharedPgLocks(engine))


async def _acquire_in_thread(shared: _SharedPgLocks, lock_id: int) -> _SharedLease | None:
    """Acquire off the event loop, and give the lock back if the request is cancelled meanwhile."""
    loop = asyncio.get_running_loop()
    pending = loop.run_in_executor(None, shared.acquire, lock_id)
    try:
        return await asyncio.shield(pending)
    except asyncio.CancelledError:

        def give_back(done: asyncio.Future[_SharedLease | None]) -> None:
            if not done.cancelled() and done.exception() is None and (lease := done.result()) is not None:
                loop.run_in_executor(None, shared.release, lease)

        pending.add_done_callback(give_back)
        raise


@contextmanager
def account_lifecycle_lock(db, owner_id: str, *, exclusive: bool = False):
    """Hold a shared task lock or exclusive deletion lock until the context exits.

    PostgreSQL uses a dedicated connection, so application session commits do
    not return the advisory lock to the pool. SQLite uses a local workdir lock;
    all processes using that SQLite database must share this workdir.
    """
    if not owner_id:
        raise ValueError("owner is required for lifecycle locking")
    digest = hashlib.sha256(owner_id.encode("utf-8")).digest()
    key = digest.hex()
    held = getattr(_local, "held", None)
    if held is None:
        held = _local.held = {}
    if key in held:
        if exclusive and not held[key]:
            raise RuntimeError("cannot upgrade a shared lifecycle lock")
        yield
        return
    dialect = db.get_bind().dialect.name
    if dialect == "postgresql":
        lock_id = int.from_bytes(digest[:8], "big", signed=True)
        suffix = "" if exclusive else "_shared"
        with _dedicated_pg_engine(db.get_bind()).connect() as connection:
            connection.execute(text(f"SELECT pg_advisory_lock{suffix}(:key)"), {"key": lock_id})
            held[key] = exclusive
            try:
                yield
            finally:
                held.pop(key, None)
                try:
                    released = connection.execute(
                        text(f"SELECT pg_advisory_unlock{suffix}(:key)"), {"key": lock_id}
                    ).scalar()
                    if released is not True:
                        raise RuntimeError("PostgreSQL lifecycle lock was not released")
                except BaseException:
                    # A pooled session must never retain a session-level lock.
                    connection.invalidate()
                    raise
    elif dialect == "sqlite":
        with _registry_guard:
            lock = _thread_locks.setdefault(key, threading.RLock())
        with lock:
            directory = Path(settings.workdir) / ".account-lifecycle-locks"
            directory.mkdir(parents=True, exist_ok=True, mode=0o700)
            with (directory / key).open("a+b") as handle:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH)
                held[key] = exclusive
                try:
                    yield
                finally:
                    held.pop(key, None)
                    fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
    else:
        raise RuntimeError(f"account lifecycle locking unsupported for database dialect {dialect}")


@asynccontextmanager
async def async_account_lifecycle_lock(db, owner_id: str):
    """Hold a shared lock across async request awaits without blocking the loop.

    On PostgreSQL all requests of a process share one lock connection.
    """
    if not owner_id:
        raise ValueError("owner is required for lifecycle locking")
    digest = hashlib.sha256(owner_id.encode("utf-8")).digest()
    dialect = db.get_bind().dialect.name
    if dialect == "sqlite":
        directory = Path(settings.workdir) / ".account-lifecycle-locks"
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        with (directory / digest.hex()).open("a+b") as handle:
            while True:
                try:
                    fcntl.flock(handle.fileno(), fcntl.LOCK_SH | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    await asyncio.sleep(0.025)
            try:
                yield
            finally:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
    elif dialect == "postgresql":
        lock_id = int.from_bytes(digest[:8], "big", signed=True)
        shared = _shared_pg_locks(db.get_bind())
        while (lease := await _acquire_in_thread(shared, lock_id)) is None:
            await asyncio.sleep(0.1)
        try:
            yield
        finally:
            loop = asyncio.get_running_loop()
            # The unlock must run even when the request is cancelled here.
            await asyncio.shield(loop.run_in_executor(None, shared.release, lease))
    else:
        raise RuntimeError(f"account lifecycle locking unsupported for database dialect {dialect}")
