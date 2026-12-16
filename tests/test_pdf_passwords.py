"""Owner-only PDF credentials and manual unlocking with synthetic PDFs."""

from pathlib import Path
from unittest.mock import Mock, patch

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations
from fastapi.testclient import TestClient
from limits.storage import MemoryStorage
from limits.strategies import FixedWindowRateLimiter
from sqlalchemy.orm import Session

from app.config import settings
from app.models import PdfPassword, ProcessingLog
from app.services.account_deletion import CONFIRMATION, delete_account
from app.tasks.process_document import process_document
from app.utils import encryption
from app.utils.pdf_unlock import WrongPdfPasswordError
from app.utils.privacy_rules import SINGLE_USER_PRIVACY_OWNER
from tests.test_pdf_unlock import BATCH, _record, _url

pytestmark = pytest.mark.integration
API = "/api/pdf-passwords"
VALUE = "synthetic input 42"
ENTRY = {"label": "Statements", "password": VALUE}


@pytest.fixture(autouse=True)
def vault(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    (tmp_path / "original").mkdir()
    monkeypatch.setattr(settings, "workdir", str(tmp_path))
    monkeypatch.setattr(settings, "multi_user_enabled", True)
    monkeypatch.setattr(settings, "session_secret", "synthetic-only-temporary-key")
    monkeypatch.setattr(encryption, "_cipher_suite", None)
    monkeypatch.setattr(encryption, "_primary_cipher", None)
    monkeypatch.setattr("app.auth.get_current_user", lambda request: {"sub": "alice"})
    limiter = FixedWindowRateLimiter(MemoryStorage())
    monkeypatch.setattr("app.api.files._get_auth_limiter", lambda: limiter)
    monkeypatch.setattr("app.api.files.invalidate_attention_counts", Mock())


def test_password_migration_keeps_owners_separate_and_never_recycles_deleted_ids():
    from importlib import import_module

    migration = import_module("migrations.versions.090_pdf_passwords")
    engine = sa.create_engine("sqlite://")
    with engine.begin() as conn, patch.object(migration, "op", Operations(MigrationContext.configure(conn))):
        migration.upgrade()
        schema = sa.inspect(conn)
        assert [idx["column_names"] for idx in schema.get_indexes("pdf_passwords")] == [["owner_id"]]
        assert [key["column_names"] for key in schema.get_unique_constraints("pdf_passwords")] == [
            ["owner_id", "label"]
        ]
        cols = {col["name"]: col for col in schema.get_columns("pdf_passwords")}
        assert cols.keys() == set(PdfPassword.__table__.columns.keys())
        assert {k for k, col in cols.items() if col["nullable"]} == {"last_used_at"}
        insert = sa.text(
            "INSERT INTO pdf_passwords (owner_id, label, password_encrypted) VALUES (:owner, 'Bank', 'enc:fixture')"
        )
        conn.execute(insert, {"owner": "alice"})
        conn.execute(insert, {"owner": "bob"})
        first = conn.execute(sa.text("SELECT id, created_at, use_count FROM pdf_passwords WHERE owner_id='bob'")).one()
        assert first.created_at and first.use_count == 0
        conn.execute(sa.text("DELETE FROM pdf_passwords WHERE owner_id='bob'"))
        assert conn.execute(insert, {"owner": "bob"}).lastrowid > first.id
        migration.downgrade()
        assert not sa.inspect(conn).has_table("pdf_passwords")
    engine.dispose()


def test_saving_preference_migration_defaults_to_off():
    from importlib import import_module

    migration = import_module("migrations.versions.091_pdf_password_preference")
    engine = sa.create_engine("sqlite://")
    with engine.begin() as conn, patch.object(migration, "op", Operations(MigrationContext.configure(conn))):
        migration.upgrade()
        conn.execute(sa.text("INSERT INTO pdf_password_preferences (owner_id) VALUES ('alice')"))
        assert conn.execute(sa.text("SELECT auto_save FROM pdf_password_preferences")).scalar() == 0
        migration.downgrade()
        assert not sa.inspect(conn).has_table("pdf_password_preferences")
    engine.dispose()


def test_complete_lifecycle(client: TestClient, db_session: Session, caplog: pytest.LogCaptureFixture):
    response = client.post(API, json=ENTRY)
    assert response.status_code == 201
    result = response.json()
    assert set(result) == {"id", "label", "created_at", "last_used_at", "use_count"}
    assert result["use_count"] == 0 and result["last_used_at"] is None
    assert result["created_at"].endswith(("Z", "+00:00"))
    raw = db_session.query(PdfPassword).one().password_encrypted
    assert raw != VALUE and encryption.decrypt_value(raw) == VALUE
    listing = client.get(API)
    assert listing.json() == [result] and listing.headers["cache-control"] == "no-store"
    assert client.post(API, json={**ENTRY, "label": " Statements "}).status_code == 409
    url = f"{API}/{result['id']}"
    assert client.patch(url, json=ENTRY).status_code == 422
    assert client.patch(url, json={"label": " "}).status_code == 422
    renamed = client.patch(url, json={"label": "Weekly"})
    assert renamed.status_code == 200 and renamed.json()["label"] == "Weekly"
    assert db_session.query(PdfPassword).one().password_encrypted == raw
    assert client.get(API + "?labels_only=true").json() == ["Weekly"]
    other = client.post(API, json=ENTRY).json()
    assert client.patch(url, json={"label": "Statements"}).status_code == 409
    assert client.delete(url).status_code == 204
    assert client.delete(url).status_code == 404
    assert client.get(API).json() == [other]
    for secret in [raw, VALUE]:
        assert secret not in response.text + listing.text + renamed.text + caplog.text


@pytest.mark.parametrize("new_owner", ["alice", "bob"])
def test_removed_id_cannot_be_reused_by_an_open_form(client: TestClient, db_session: Session, new_owner: str):
    old_id = client.post(API, json=ENTRY).json()["id"]
    url = f"{API}/{old_id}"
    assert client.delete(url).status_code == 204
    with patch("app.auth.get_current_user", return_value={"sub": new_owner}):
        new = client.post(API, json={**ENTRY, "label": "Replacement"}).json()
    assert new["id"] != old_id
    document = _record(db_session, "old.pdf", password=VALUE)
    assert client.post(_url(document), json={"password_id": old_id}).status_code == 404
    assert client.patch(url, json={"label": "Old form"}).status_code == 404
    assert client.delete(url).status_code == 404
    with patch("app.auth.get_current_user", return_value={"sub": new_owner}):
        assert client.get(API).json() == [new]


def test_storage_beyond_25_and_owner_isolation(client: TestClient, db_session: Session):
    for i in range(25):
        assert client.post(API, json={**ENTRY, "label": f"Sender {i}"}).status_code == 201
    assert client.post(API, json=ENTRY).status_code == 201
    assert len(client.get(API).json()) == 26
    password_id = client.get(API).json()[0]["id"]
    url = f"{API}/{password_id}"
    document = _record(db_session, "bob.pdf", owner="bob", password=VALUE)
    with patch("app.auth.get_current_user", return_value={"sub": "bob", "is_admin": True}):
        assert client.get(API).json() == []
        assert client.get(API + "?labels_only=true").json() == []
        assert client.patch(url, json={"label": "Copy"}).status_code == 404
        assert client.delete(url).status_code == 404
        assert client.post(BATCH, json={"file_ids": [document.id], "password_id": password_id}).status_code == 404
        assert client.post(_url(document), json={"password_id": password_id}).status_code == 404
        assert client.post(API, json={**ENTRY, "label": "Sender 1"}).status_code == 201
    assert client.delete(url).status_code == 204
    assert client.post(API, json=ENTRY).status_code == 201


@pytest.mark.parametrize(
    "body",
    [
        {"label": "", "password": VALUE},
        {"label": "x" * 121, "password": VALUE},
        {"label": "\r\n", "password": VALUE},
        {"label": VALUE, "password": VALUE},
        {"label": "Short", "password": {"value": VALUE}},
        {**ENTRY, "extra": VALUE},
        {"label": "Short", "password": ""},
        {"label": "Long", "password": VALUE * 15},
    ],
)
def test_bad_input_never_echoed(client: TestClient, body: dict):
    bad = client.post(API, json=body)
    assert bad.status_code == 422 and VALUE not in bad.text
    assert client.get(API).json() == []


def test_unavailable_or_plaintext_fallback_never_saved(client: TestClient, db_session: Session):
    f = _record(db_session, "encrypted.pdf", password=VALUE)
    with patch("app.api.pdf_passwords.is_encryption_available", return_value=False):
        assert client.post(API, json=ENTRY).status_code == 409
        assert client.post(_url(f), json={"password": VALUE, "save_as": "Bank"}).status_code == 409
    with patch("app.api.pdf_passwords.encrypt_value", side_effect=lambda value: value):
        assert client.post(API, json={**ENTRY, "password": "enc:" + VALUE}).status_code == 409
    assert not db_session.query(PdfPassword).count()
    assert not Path(f.original_file_path).with_suffix(".unlocked.pdf").exists()


def test_save_only_after_success_and_use_by_id(
    client: TestClient, db_session: Session, caplog: pytest.LogCaptureFixture
):
    first = _record(db_session, "first.pdf", password=VALUE)
    another = _record(db_session, "next.pdf", password=VALUE)
    old = Path(first.original_file_path)
    assert client.post(_url(first), json={"password": "bad", "save_as": "Bank"}).status_code == 422
    assert not db_session.query(PdfPassword).count()
    with patch.object(process_document, "delay", return_value=Mock(id="queued")) as publish:
        assert client.post(_url(first), json={"password": VALUE, "save_as": "Bank"}).status_code == 200
        assert old.exists()
        entry = db_session.query(PdfPassword).one()
        assert entry.label == "Bank" and entry.owner_id == "alice"
        assert entry.password_encrypted != VALUE and encryption.decrypt_value(entry.password_encrypted) == VALUE
        assert client.post(_url(another), json={"password": VALUE, "save_as": "Bank"}).status_code == 409
        assert client.post(_url(another), json={"password_id": entry.id}).status_code == 200
    db_session.refresh(entry)
    assert entry.use_count == 1 and entry.last_used_at
    logs = db_session.query(ProcessingLog).all()
    assert any(log.step_name == "pdf_password_match" and "Bank" in log.message for log in logs)
    for secret in (VALUE, entry.password_encrypted):
        assert secret not in caplog.text + str(publish.call_args_list) + str([vars(log) for log in logs])


def test_batch_save_once_after_first_success_and_retry_saved(client: TestClient, db_session: Session):
    wrong = _record(db_session, "wrong.pdf", password="other")
    ok = [_record(db_session, f"{i}.pdf", password=VALUE) for i in range(3)]
    with patch.object(process_document, "apply_async", return_value=Mock(id="queued")):
        result = client.post(
            BATCH, json={"file_ids": [wrong.id, ok[0].id, ok[1].id], "password": VALUE, "save_as": "Monthly"}
        )
        assert result.json() == {"unlocked": [ok[0].id, ok[1].id], "wrong_password": [wrong.id], "errors": []}
        entry = db_session.query(PdfPassword).one()
        assert client.post(BATCH, json={"file_ids": [wrong.id], "password_id": entry.id}).json()["wrong_password"] == [
            wrong.id
        ]
        assert client.post(API, json={"label": "Different", "password": "irrelevant"}).status_code == 201
        result = client.post(BATCH, json={"file_ids": [ok[2].id, wrong.id], "try_saved": True})
        assert result.json() == {"unlocked": [ok[2].id], "wrong_password": [wrong.id], "errors": []}
    db_session.refresh(entry)
    assert entry.use_count == 1


def test_no_ambiguous_choice_and_no_saved_password_on_shared_files(client: TestClient, db_session: Session):
    other = _record(db_session, "foreign.pdf", owner="bob", password=VALUE)
    pid = client.post(API, json=ENTRY).json()["id"]
    for bad in [
        {"password": VALUE, "password_id": pid},
        {"password_id": pid, "try_saved": True},
        {"save_as": "Name", "password_id": pid},
        {"try_saved": 1},
        {"password_id": False},
        {},
    ]:
        response = client.post(_url(other), json=bad)
        assert response.status_code == 422 and VALUE not in response.text
    with patch("app.api.files._editable_file", return_value=other), patch("app.api.files.unlock_pdf") as unlock:
        for body in [{"password_id": pid}, {"try_saved": True}, {"save_as": "Bank", "password": VALUE}]:
            assert client.post(_url(other), json=body).status_code == 404
        unlock.assert_not_called()


@pytest.mark.parametrize("multi", [False, True])
def test_unlock_write_lock_uses_only_the_vault_account_id(
    client: TestClient, db_session: Session, monkeypatch: pytest.MonkeyPatch, multi: bool
):
    from app.services.account_lifecycle_lock import account_lifecycle_lock

    doc = _record(db_session, "lock.pdf", password=VALUE)
    monkeypatch.setattr(settings, "multi_user_enabled", multi)
    with (
        patch("app.api.pdf_passwords.account_lifecycle_lock", wraps=account_lifecycle_lock) as lock,
        patch.object(process_document, "delay", return_value=Mock(id="queued")),
    ):
        result = client.post(_url(doc), json={"password": VALUE, "save_as": "Private"})
    assert result.status_code == 200
    account = "alice" if multi else SINGLE_USER_PRIVACY_OWNER
    lock.assert_called_once_with(db_session, "pdf-passwords\0" + account, exclusive=True)


def test_manual_saved_attempts_share_the_limit(client: TestClient, db_session: Session):
    doc = _record(db_session, "attempts.pdf", password="other")
    ids = [client.post(API, json={**ENTRY, "label": label}).json()["id"] for label in ["A", "B"]]
    with patch("app.api.files.unlock_pdf", side_effect=WrongPdfPasswordError) as attempt:
        for _ in range(50):
            for entry_id in ids:
                assert client.post(_url(doc), json={"password_id": entry_id}).status_code == 422
        result = client.post(_url(doc), json={"password": VALUE})
        assert result.status_code == 429 and "Retry-After" in result.headers
        assert attempt.call_count == 100


def test_saved_set_reaches_last_entry_and_counts_once_per_document(
    client: TestClient, db_session: Session, caplog: pytest.LogCaptureFixture
):
    doc = _record(db_session, "last.pdf", password=VALUE)
    entry_id = client.post(API, json=ENTRY).json()["id"]
    for i in range(24):
        assert client.post(API, json={"label": f"Sender {i}", "password": "unrelated"}).status_code == 201
    assert client.get(API).json()[-1]["id"] == entry_id
    with patch.object(process_document, "delay", return_value=Mock(id="queued")) as publish:
        response = client.post(_url(doc), json={"try_saved": True})
        assert response.status_code == 200
        publish.assert_called_once()
        assert VALUE not in str((response.text, caplog.text, publish.call_args))
    assert client.get(API).json()[0]["id"] == entry_id
    assert client.get(API).json()[0]["use_count"] == 1
    other = _record(db_session, "other.pdf", password="other")
    with patch("app.api.files.check_saved_for_request", return_value=None) as check:
        for _ in range(99):
            assert client.post(_url(other), json={"try_saved": True}).status_code == 422
        assert check.call_count == 99
        assert all(len(call.args[2]) == 25 for call in check.call_args_list)
        with patch("app.api.files.saved_passwords") as lookup:
            denied = client.post(_url(other), json={"try_saved": True})
            lookup.assert_not_called()
        assert denied.status_code == 429 and "Retry-After" in denied.headers
        assert check.call_count == 99


def test_legacy_and_ownerless_files_share_one_single_user_window(monkeypatch: pytest.MonkeyPatch):
    from fastapi import HTTPException

    from app.api.files import _count_unlock_attempt

    monkeypatch.setattr(settings, "multi_user_enabled", False)
    for i in range(100):
        _count_unlock_attempt("legacy" if i % 2 else None, "en")
    with pytest.raises(HTTPException) as limited:
        _count_unlock_attempt("another-legacy-id", "en")
    assert limited.value.status_code == 429
    assert 0 < int(limited.value.headers["Retry-After"]) <= 300


def test_expired_saved_batch_does_not_read_any_more_entries(client: TestClient, db_session: Session):
    ids = [_record(db_session, f"expired{i}.pdf").id for i in range(2)]
    with (
        patch("app.api.files._saved_deadline", return_value=0),
        patch("app.api.files.saved_passwords") as lookup,
        patch("app.api.files._count_unlock_attempt") as count,
        patch("app.api.files._editable_file") as open_document,
    ):
        result = client.post(BATCH, json={"file_ids": ids, "try_saved": True})
    assert result.status_code == 200
    assert [row["file_id"] for row in result.json()["errors"]] == ids
    lookup.assert_not_called()
    count.assert_not_called()
    open_document.assert_not_called()


def test_saved_batch_shares_one_deadline_and_retains_progress_on_limit(
    client: TestClient, db_session: Session, monkeypatch: pytest.MonkeyPatch
):
    docs = [_record(db_session, f"bounded{i}.pdf", password=VALUE) for i in range(3)]
    ids = [doc.id for doc in docs]
    monkeypatch.setattr(settings, "pdf_password_auto_budget_seconds", 0)
    assert client.post(API, json=ENTRY).status_code == 201
    with patch("app.api.files.check_saved_for_request", side_effect=[None, TimeoutError()]) as check:
        response = client.post(BATCH, json={"file_ids": ids[:2], "try_saved": True})
        assert response.json()["wrong_password"] == [ids[0]]
        assert response.json()["errors"][0]["file_id"] == ids[1]
        assert check.call_args_list[0].args[3] == check.call_args_list[1].args[3]
    assert all(not Path(doc.original_file_path).name.endswith(".unlocked.pdf") for doc in docs)
    with patch("app.api.files.check_saved_for_request", return_value=None):
        for _ in range(97):
            assert client.post(_url(docs[0]), json={"try_saved": True}).status_code == 422
    with patch.object(process_document, "apply_async", return_value=Mock(id="queued")) as publish:
        response = client.post(BATCH, json={"file_ids": ids, "try_saved": True})
    assert response.status_code == 429 and "Retry-After" in response.headers
    assert response.json()["unlocked"] == [ids[0]]
    assert [err["file_id"] for err in response.json()["errors"]] == ids[1:]
    publish.assert_called_once()


@pytest.mark.parametrize("multi", [False, True])
def test_account_deletion_removes_only_its_passwords(
    client: TestClient, db_session: Session, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, multi: bool
):
    monkeypatch.setattr(settings, "multi_user_enabled", multi)
    assert client.post(API, json=ENTRY).status_code == 201
    assert db_session.query(PdfPassword).one().owner_id == ("alice" if multi else SINGLE_USER_PRIVACY_OWNER)
    db_session.add(
        PdfPassword(owner_id="bob", label="Statements", password_encrypted=encryption.encrypt_value("example"))
    )
    db_session.commit()
    with patch("app.services.account_deletion._delete_external_indexes"):
        result = delete_account(db_session, "alice", confirmation=CONFIRMATION, workdir=tmp_path)
    assert result["status"] == "deleted"
    assert db_session.query(PdfPassword).one().owner_id == "bob"


def test_concurrent_writers_preserve_unique_labels_without_a_fixed_storage_cap(tmp_path: Path):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    from fastapi import HTTPException
    from sqlalchemy import create_engine

    from app.api.pdf_passwords import CreatePassword, _create

    engine = create_engine(f"sqlite:///{tmp_path / 'vault.db'}")
    PdfPassword.__table__.create(engine)
    gate = Barrier(2)

    def create(label: str):
        with Session(engine) as db:
            gate.wait(timeout=10)
            try:
                _create(db, "alice", CreatePassword.model_validate({**ENTRY, "label": label}), "en")
                return 201
            except HTTPException as error:
                return error.status_code

    try:
        with Session(engine) as db:
            db.add_all(
                [
                    PdfPassword(owner_id="alice", label=str(i), password_encrypted=encryption.encrypt_value(VALUE))
                    for i in range(24)
                ]
            )
            db.commit()
        with ThreadPoolExecutor(max_workers=2) as pool:
            assert sorted(pool.map(create, ("A", "B"))) == [201, 201]
            assert sorted(pool.map(create, ("C", "C"))) == [201, 409]
        with Session(engine) as db:
            assert db.query(PdfPassword).count() == 27
    finally:
        engine.dispose()


@pytest.mark.parametrize("kind", ["save", "select"])
def test_failed_manual_publish_leaves_original_and_statistics_unchanged(
    client: TestClient, db_session: Session, kind: str
):
    doc = _record(db_session, "collision.pdf", password=VALUE)
    before = Path(doc.original_file_path)
    target = before.with_suffix(".unlocked.pdf")
    target.write_bytes(b"already here")
    if kind == "save":
        body = {"save_as": "Bank", "password": VALUE}
    else:
        body = {"password_id": client.post(API, json=ENTRY).json()["id"]}
    with patch.object(process_document, "delay") as send:
        assert client.post(_url(doc), json=body).status_code == 409
        send.assert_not_called()
    db_session.expire_all()
    assert before.exists() and Path(doc.original_file_path) == before
    assert target.read_bytes() == b"already here"
    rows = db_session.query(PdfPassword).all()
    assert len(rows) == (0 if kind == "save" else 1)
    assert not any(row.use_count for row in rows)


def test_late_batch_commit_failure_keeps_original_and_allows_retry(client: TestClient, db_session: Session):
    docs = [_record(db_session, f"retry{i}.pdf", password=VALUE) for i in range(2)]
    ids = [doc.id for doc in docs]
    second = Path(docs[1].original_file_path)
    commit = db_session.commit
    attempts = 0

    def fail_second_commit():
        nonlocal attempts
        attempts += 1
        if attempts == 2:
            raise RuntimeError("interrupted database operation")
        commit()

    with (
        patch.object(db_session, "commit", side_effect=fail_second_commit),
        patch.object(process_document, "apply_async", return_value=Mock(id="queued")),
    ):
        result = client.post(BATCH, json={"file_ids": ids, "password": VALUE, "save_as": "Private"})
    assert result.json()["unlocked"] == [ids[0]]
    assert result.json()["errors"][0]["file_id"] == ids[1]
    assert db_session.query(PdfPassword).one().label == "Private"
    assert second.is_file() and not second.with_suffix(".unlocked.pdf").exists()
    assert Path(docs[1].original_file_path) == second
    with patch.object(process_document, "delay", return_value=Mock(id="retry")):
        assert client.post(_url(docs[1]), json={"password": VALUE}).status_code == 200


def test_batch_validates_storage_before_trying_and_saves_once_on_broker_failure(
    client: TestClient, db_session: Session
):
    docs = [_record(db_session, f"sample{i}.pdf", password=VALUE) for i in range(2)]
    request = {"file_ids": [d.id for d in docs], "password": VALUE}
    with patch("app.api.files.unlock_pdf") as decrypt:
        response = client.post(BATCH, json={**request, "save_as": " "})
        assert response.status_code == 422
        with patch("app.api.pdf_passwords.is_encryption_available", return_value=False):
            assert client.post(BATCH, json={**request, "save_as": "Monthly"}).status_code == 409
        decrypt.assert_not_called()
    with patch.object(process_document, "apply_async", side_effect=[RuntimeError(), Mock(id="queued")]):
        result = client.post(BATCH, json={**request, "save_as": "Monthly"})
    assert result.json()["unlocked"] == [docs[1].id]
    assert result.json()["errors"][0]["file_id"] == docs[0].id
    assert db_session.query(PdfPassword).one().label == "Monthly"
    for doc in docs:
        db_session.refresh(doc)
        path = Path(doc.original_file_path)
        assert path.name.endswith(".unlocked.pdf") and path.is_file()
