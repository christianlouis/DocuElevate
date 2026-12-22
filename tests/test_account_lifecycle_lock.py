import os
import threading

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.database import Base
from app.models import AccountDeletionTombstone, FileRecord, Tenant, Tribe
from app.services.account_deletion import tombstone_key
from app.services.account_lifecycle_lock import account_lifecycle_lock
from app.tasks.retry_config import BaseTaskWithRetry

POSTGRES_URL = os.environ.get("IMAP_PIPELINE_TEST_DATABASE_URL")


def test_exclusive_waits_for_active_shared_task(tmp_path, monkeypatch):
    from app.config import settings

    monkeypatch.setattr(settings, "workdir", str(tmp_path))
    engine = create_engine(f"sqlite:///{tmp_path / 'db.sqlite'}")
    factory = sessionmaker(bind=engine)
    acquired = threading.Event()
    release = threading.Event()
    exclusive = threading.Event()

    def active():
        with factory() as db, account_lifecycle_lock(db, "alice"):
            acquired.set()
            assert release.wait(5)

    def delete():
        assert acquired.wait(5)
        with factory() as db, account_lifecycle_lock(db, "alice", exclusive=True):
            exclusive.set()

    first = threading.Thread(target=active)
    second = threading.Thread(target=delete)
    first.start()
    second.start()
    assert acquired.wait(5)
    assert not exclusive.wait(0.1)
    release.set()
    first.join(5)
    second.join(5)
    assert exclusive.is_set()


def test_queued_document_task_checks_fence_after_wait(tmp_path, monkeypatch):
    import app.database
    from app.config import settings

    monkeypatch.setattr(settings, "workdir", str(tmp_path))
    engine = create_engine(f"sqlite:///{tmp_path / 'db.sqlite'}")
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine)
    monkeypatch.setattr(app.database, "SessionLocal", factory)
    with factory() as db:
        db.add_all(
            [Tenant(id="default", name="test"), Tribe(id="default-quarantine", tenant_id="default", name="quarantine")]
        )
        db.add(
            FileRecord(
                id=10,
                owner_id="alice",
                filehash="a",
                local_filename="x",
                file_size=1,
                tenant_id="default",
                tribe_id="default-quarantine",
            )
        )
        db.commit()
    ran = []

    class DocumentTask(BaseTaskWithRetry):
        def run(self, file_id):
            ran.append(file_id)

    result = []
    with factory() as db, account_lifecycle_lock(db, "alice", exclusive=True):
        worker = threading.Thread(target=lambda: result.append(DocumentTask()(10)))
        worker.start()
        db.add(AccountDeletionTombstone(owner_id=tombstone_key("alice"), status="deleting"))
        db.commit()
    worker.join(5)
    assert not worker.is_alive()
    assert result == [{"status": "skipped", "reason": "account_deletion"}]
    assert ran == []


def test_unrelated_task_is_unchanged():
    class GlobalTask(BaseTaskWithRetry):
        def run(self, value):
            return value + 1

    from celery import Celery

    task = Celery("test").register_task(GlobalTask())
    assert task(4) == 5


def test_missing_file_never_runs(tmp_path, monkeypatch):
    import app.database

    engine = create_engine(f"sqlite:///{tmp_path / 'db.sqlite'}")
    Base.metadata.create_all(engine)
    monkeypatch.setattr(app.database, "SessionLocal", sessionmaker(bind=engine))
    ran = []

    class DocumentTask(BaseTaskWithRetry):
        def run(self, file_id):
            ran.append(file_id)

    assert DocumentTask()(123) == {"status": "skipped", "reason": "file_not_found"}
    assert ran == []


def test_unsupported_backend_fails_closed():
    class DB:
        def get_bind(self):
            class Bind:
                class dialect:
                    name = "mysql"

            return Bind()

    import pytest

    with pytest.raises(RuntimeError, match="unsupported"):
        with account_lifecycle_lock(DB(), "alice", exclusive=True):
            pass


def test_ownerless_single_user_task_runs(tmp_path, monkeypatch):
    from celery import Celery

    import app.database
    from app.config import settings

    engine = create_engine(f"sqlite:///{tmp_path / 'db.sqlite'}")
    Base.metadata.create_all(engine)
    monkeypatch.setattr(app.database, "SessionLocal", sessionmaker(bind=engine))
    monkeypatch.setattr(settings, "multi_user_enabled", False)

    class DocumentTask(BaseTaskWithRetry):
        name = "test.ownerless"

        def run(self, file_id=None):
            return "ran"

    task = Celery("test-ownerless").register_task(DocumentTask())
    assert task() == "ran"
    monkeypatch.setattr(settings, "multi_user_enabled", True)
    assert task() == {"status": "skipped", "reason": "owner_unavailable"}


def test_postgres_unlocks_when_task_raises(monkeypatch):
    from unittest.mock import MagicMock

    import pytest

    db = MagicMock()
    db.get_bind.return_value.dialect.name = "postgresql"
    import app.services.account_lifecycle_lock as lifecycle

    monkeypatch.setattr(lifecycle, "_dedicated_pg_engine", lambda bind: bind)
    connection = db.get_bind.return_value.connect.return_value.__enter__.return_value
    connection.execute.return_value.scalar.return_value = True
    with pytest.raises(ValueError, match="crash"):
        with account_lifecycle_lock(db, "alice"):
            raise ValueError("crash")
    assert connection.execute.call_count == 2
    assert "pg_advisory_unlock_shared" in str(connection.execute.call_args.args[0])
    connection.invalidate.assert_not_called()


def test_postgres_failed_unlock_invalidates_connection(monkeypatch):
    from unittest.mock import MagicMock

    import pytest

    db = MagicMock()
    db.get_bind.return_value.dialect.name = "postgresql"
    import app.services.account_lifecycle_lock as lifecycle

    monkeypatch.setattr(lifecycle, "_dedicated_pg_engine", lambda bind: bind)
    connection = db.get_bind.return_value.connect.return_value.__enter__.return_value
    connection.execute.side_effect = [MagicMock(), RuntimeError("connection failed")]
    with pytest.raises(RuntimeError, match="connection failed"):
        with account_lifecycle_lock(db, "alice", exclusive=True):
            pass
    connection.invalidate.assert_called_once()


@pytest.mark.skipif(not POSTGRES_URL, reason="IMAP_PIPELINE_TEST_DATABASE_URL is not configured")
def test_postgres_lifecycle_lock_is_autocommit_and_released():
    import hashlib

    from sqlalchemy import create_engine, text

    import app.services.account_lifecycle_lock as lifecycle

    engine = create_engine(POSTGRES_URL)
    factory = sessionmaker(bind=engine)
    lock_id = int.from_bytes(hashlib.sha256(b"integration-owner").digest()[:8], "big", signed=True)
    lock_bits = lock_id & ((1 << 64) - 1)
    classid, objid = lock_bits >> 32, lock_bits & 0xFFFFFFFF
    try:
        with factory() as db:
            with account_lifecycle_lock(db, "integration-owner"):
                with engine.connect() as observer:
                    holder = observer.execute(
                        text(
                            "SELECT pid FROM pg_locks "
                            "WHERE locktype='advisory' AND granted "
                            "AND classid=:classid AND objid=:objid"
                        ),
                        {"classid": classid, "objid": objid},
                    ).scalar_one()
                    state, xact_start = observer.execute(
                        text("SELECT state, xact_start FROM pg_stat_activity WHERE pid=:pid"), {"pid": holder}
                    ).one()
                    assert state == "idle"
                    assert xact_start is None
            with engine.connect() as observer:
                assert (
                    observer.execute(
                        text(
                            "SELECT count(*) FROM pg_locks "
                            "WHERE locktype='advisory' AND granted "
                            "AND classid=:classid AND objid=:objid"
                        ),
                        {"classid": classid, "objid": objid},
                    ).scalar_one()
                    == 0
                )
    finally:
        lifecycle._pg_engines.pop(engine, None)
        engine.dispose()


def _mock_pg_session(monkeypatch, connections):
    from unittest.mock import MagicMock

    import app.services.account_lifecycle_lock as lifecycle

    db = MagicMock()
    db.get_bind.return_value.dialect.name = "postgresql"
    engine = MagicMock()
    engine.connect.side_effect = connections
    monkeypatch.setattr(lifecycle, "_dedicated_pg_engine", lambda bind: engine)
    monkeypatch.setattr(lifecycle, "_shared_locks", {})
    return lifecycle, db, engine


def test_async_postgres_waits_on_the_shared_connection(monkeypatch):
    import asyncio
    from unittest.mock import MagicMock

    connection = MagicMock()
    # Busy with a deletion, then acquired, then released.
    connection.execute.return_value.scalar.side_effect = [False, True, True]
    lifecycle, db, engine = _mock_pg_session(monkeypatch, [connection])

    async def run():
        async with lifecycle.async_account_lifecycle_lock(db, "alice"):
            assert connection.execute.call_count == 2

    asyncio.run(run())
    assert connection.execute.call_count == 3
    engine.connect.assert_called_once()


def test_async_postgres_reconnects_after_the_server_closed_the_connection(monkeypatch):
    import asyncio
    from unittest.mock import MagicMock

    from sqlalchemy.exc import OperationalError

    first, second = MagicMock(), MagicMock()
    first.execute.return_value.scalar.side_effect = [True, OperationalError("lock", {}, Exception("closed"))]
    second.execute.return_value.scalar.return_value = True
    lifecycle, db, engine = _mock_pg_session(monkeypatch, [first, second])

    async def run():
        async with lifecycle.async_account_lifecycle_lock(db, "alice"):
            async with lifecycle.async_account_lifecycle_lock(db, "bob"):
                pass
        # Alice's lock went away with the first connection. The second one never held it.

    asyncio.run(run())
    first.invalidate.assert_called_once()
    assert engine.connect.call_count == 2
    assert second.execute.call_count == 2


def test_cancelled_request_gives_the_lock_back(monkeypatch):
    import asyncio
    from unittest.mock import MagicMock

    started, proceed, released = threading.Event(), threading.Event(), threading.Event()
    connection = MagicMock()

    def execute(statement, params):
        if "unlock" in str(statement):
            released.set()
        else:
            started.set()
            assert proceed.wait(5)
        result = MagicMock()
        result.scalar.return_value = True
        return result

    connection.execute.side_effect = execute
    lifecycle, db, _engine = _mock_pg_session(monkeypatch, [connection])

    async def request():
        async with lifecycle.async_account_lifecycle_lock(db, "alice"):
            raise AssertionError("a cancelled request must not start")

    async def run():
        task = asyncio.create_task(request())
        assert await asyncio.to_thread(started.wait, 5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        proceed.set()
        assert await asyncio.to_thread(released.wait, 5)

    asyncio.run(run())


@pytest.mark.skipif(not POSTGRES_URL, reason="IMAP_PIPELINE_TEST_DATABASE_URL is not configured")
def test_postgres_many_requests_share_one_connection_and_let_a_deletion_in():
    """A burst of requests must neither fill the server nor starve the account's deletion."""
    import asyncio

    from sqlalchemy import text

    import app.services.account_lifecycle_lock as lifecycle

    engine = create_engine(POSTGRES_URL, connect_args={"application_name": "lifecycle-burst"})
    factory = sessionmaker(bind=engine)
    count = text(
        "SELECT count(*) FROM pg_stat_activity WHERE application_name = 'lifecycle-burst' AND pid <> pg_backend_pid()"
    )
    deleted = threading.Event()

    def delete():
        with factory() as db, account_lifecycle_lock(db, "burst", exclusive=True):
            deleted.set()

    async def run():
        inside = 0
        everyone = asyncio.Event()
        finish = asyncio.Event()

        async def request(db):
            nonlocal inside
            async with lifecycle.async_account_lifecycle_lock(db, "burst"):
                inside += 1
                if inside == 50:
                    everyone.set()
                await finish.wait()

        with factory() as db:
            requests = [asyncio.create_task(request(db)) for _ in range(50)]
            await asyncio.wait_for(everyone.wait(), 10)
            with engine.connect() as observer:
                assert observer.execute(count).scalar_one() == 1

            deletion = threading.Thread(target=delete)
            deletion.start()
            await asyncio.sleep(0.5)
            assert not deleted.is_set()
            late = asyncio.create_task(request(db))
            await asyncio.sleep(0.5)
            assert inside == 50, "a new request must queue behind the waiting deletion"
            finish.set()
            await asyncio.gather(*requests)
            await asyncio.wait_for(late, 10)
            await asyncio.to_thread(deletion.join, 10)
            assert deleted.is_set()
            assert inside == 51

    try:
        asyncio.run(run())
    finally:
        lock_engine = lifecycle._pg_engines.pop(engine, None)
        shared = lifecycle._shared_locks.pop(lock_engine, None)
        if shared is not None:
            shared._discard()
        engine.dispose()
