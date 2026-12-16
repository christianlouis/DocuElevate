"""Opt-in saving of known, synthetic PDF credentials after a successful manual unlock."""

from pathlib import Path
from unittest.mock import Mock, patch

import pikepdf
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.config import settings
from app.database import Base
from app.models import FileShare, PdfPassword, PdfPasswordPreference, ProcessingLog
from app.services.account_deletion import CONFIRMATION, delete_account
from app.tasks.process_document import process_document
from app.utils import encryption
from app.utils.pdf_unlock import record_password_use
from app.utils.privacy_rules import SINGLE_USER_PRIVACY_OWNER
from app.utils.tribe_scope import ensure_document_scope
from tests.test_pdf_passwords import API, VALUE, vault  # noqa: F401 - register the isolated autouse fixture
from tests.test_pdf_unlock import BATCH, _record, _url

pytestmark = pytest.mark.integration
PREFERENCES = f"{API}/preferences"


def _set_preference(client: TestClient, enabled: bool) -> None:
    expected = {"auto_save": enabled}
    response = client.patch(PREFERENCES, json=expected)
    assert response.status_code == 200 and response.json() == expected
    assert client.get(PREFERENCES).json() == expected


def test_off_by_default_and_after_switching_off(client: TestClient, db_session: Session):
    initial = client.get(PREFERENCES)
    assert initial.status_code == 200 and initial.json() == {"auto_save": False}
    assert initial.headers["cache-control"] == "no-store"
    first = _record(db_session, "default.pdf", password=VALUE)
    second = _record(db_session, "off.pdf", password=VALUE)
    with patch.object(process_document, "delay", return_value=Mock(id="queued")):
        assert client.post(_url(first), json={"password": VALUE}).status_code == 200
        assert client.get(API).json() == []
        _set_preference(client, True)
        _set_preference(client, False)
        assert client.post(_url(second), json={"password": VALUE}).status_code == 200
    assert db_session.query(PdfPassword).count() == 0


@pytest.mark.parametrize("admin", [False, True])
def test_preference_and_saved_entries_are_account_local(client: TestClient, db_session: Session, admin: bool):
    _set_preference(client, True)
    other = _record(db_session, "other.pdf", owner="bob", password=VALUE)
    with patch("app.auth.get_current_user", return_value={"sub": "bob", "is_admin": admin}):
        assert client.get(PREFERENCES).json() == {"auto_save": False}
        assert client.patch(PREFERENCES, json={"owner_id": "alice", "auto_save": False}).status_code == 422
        with patch.object(process_document, "delay", return_value=Mock(id="queued")):
            assert client.post(_url(other), json={"password": VALUE}).status_code == 200
        assert db_session.query(PdfPassword).count() == 0
        _set_preference(client, False)
    assert client.get(PREFERENCES).json() == {"auto_save": True}


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"auto_save": None},
        {"auto_save": 1},
        {"auto_save": "true"},
        {"auto_save": {"password": VALUE}},
        {"auto_save": True, "password": VALUE},
    ],
)
def test_invalid_preference_is_not_echoed_or_applied(client: TestClient, body: dict, caplog: pytest.LogCaptureFixture):
    response = client.patch(PREFERENCES, json=body)
    assert response.status_code == 422
    assert VALUE not in response.text + caplog.text
    assert client.get(PREFERENCES).json() == {"auto_save": False}


def test_cannot_enable_without_encryption_but_can_always_disable(client: TestClient):
    with patch("app.api.pdf_passwords.is_encryption_available", return_value=False):
        assert client.patch(PREFERENCES, json={"auto_save": True}).status_code == 409
        assert client.get(PREFERENCES).json() == {"auto_save": False}
    _set_preference(client, True)
    with patch("app.api.pdf_passwords.is_encryption_available", return_value=False):
        _set_preference(client, False)


@pytest.mark.parametrize("multi", [False, True])
def test_account_deletion_clears_own_preference_only(
    client: TestClient, db_session: Session, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, multi: bool
):
    monkeypatch.setattr(settings, "multi_user_enabled", multi)
    _set_preference(client, True)
    expected = "alice" if multi else SINGLE_USER_PRIVACY_OWNER
    assert db_session.query(PdfPasswordPreference).one().owner_id == expected
    db_session.add(PdfPasswordPreference(owner_id="bob", auto_save=True))
    db_session.commit()
    with patch("app.services.account_deletion._delete_external_indexes"):
        result = delete_account(db_session, "alice", confirmation=CONFIRMATION, workdir=tmp_path)
    assert result["status"] == "deleted"
    assert db_session.query(PdfPasswordPreference).one().owner_id == "bob"


@pytest.mark.parametrize("entered", [VALUE, "test-owner"], ids=["opening", "owner"])
@pytest.mark.parametrize("multi", [False, True])
def test_successful_unlock_saves_only_the_entered_password_and_publishes_an_unencrypted_copy(
    client: TestClient,
    db_session: Session,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
    entered: str,
    multi: bool,
):
    # _record creates a PDF with distinct opening and owner passwords.
    document = _record(db_session, "protected.pdf", password=VALUE)
    if not multi:
        monkeypatch.setattr(settings, "multi_user_enabled", False)
        document.owner_id = None
        db_session.commit()
    source = Path(document.original_file_path)
    original = source.read_bytes()
    _set_preference(client, True)
    with patch.object(process_document, "delay", return_value=Mock(id="queued")) as publish:
        response = client.post(_url(document), json={"password": entered})
    assert response.status_code == 200
    publish.assert_called_once()
    db_session.refresh(document)
    assert source.read_bytes() == original
    with pikepdf.open(document.original_file_path) as unlocked:
        assert not unlocked.is_encrypted and len(unlocked.pages) == 1
    entry = db_session.query(PdfPassword).one()
    assert entry.owner_id == ("alice" if multi else SINGLE_USER_PRIVACY_OWNER)
    assert entry.label == f"PDF {document.id}"
    assert encryption.is_encrypted(entry.password_encrypted)
    assert encryption.decrypt_value(entry.password_encrypted) == entered
    listing = client.get(API)
    assert listing.json()[0]["label"] == entry.label
    logs = [(row.message, row.detail) for row in db_session.query(ProcessingLog)]
    for secret in (VALUE, "test-owner", entry.password_encrypted):
        assert secret not in str((response.text, listing.text, publish.call_args, logs, caplog.text))


def test_wrong_password_is_never_saved(client: TestClient, db_session: Session):
    document = _record(db_session, "wrong.pdf", password=VALUE)
    _set_preference(client, True)
    with patch.object(process_document, "delay") as publish:
        assert client.post(_url(document), json={"password": "unrelated test input"}).status_code == 422
        publish.assert_not_called()
    assert db_session.query(PdfPassword).count() == 0


def test_shared_editor_can_only_unlock_once_even_when_both_accounts_opted_in(client: TestClient, db_session: Session):
    document = _record(db_session, "shared.pdf", owner="bob", password=VALUE)
    ensure_document_scope(db_session, "alice")
    db_session.add(FileShare(file_id=document.id, owner_id="bob", shared_with_user_id="alice", role="editor"))
    db_session.commit()
    with patch("app.auth.get_current_user", return_value={"sub": "bob"}):
        _set_preference(client, True)
    _set_preference(client, True)
    with patch.object(process_document, "delay", return_value=Mock(id="queued")):
        assert client.post(_url(document), json={"password": VALUE}).status_code == 200
    assert db_session.query(PdfPassword).count() == 0


def test_existing_label_is_preserved_when_the_same_password_is_entered_again(client: TestClient, db_session: Session):
    _set_preference(client, True)
    first = _record(db_session, "first.pdf", password=VALUE)
    second = _record(db_session, "second.pdf", password=VALUE)
    with patch.object(process_document, "delay", return_value=Mock(id="queued")):
        assert client.post(_url(first), json={"password": VALUE, "save_as": "Statements"}).status_code == 200
        entry_id = db_session.query(PdfPassword).one().id
        assert client.post(_url(second), json={"password": VALUE}).status_code == 200
    entry = db_session.query(PdfPassword).one()
    assert entry.id == entry_id and entry.label == "Statements"


def test_automatic_label_avoids_existing_names_and_duplicates_only_within_the_account(
    client: TestClient, db_session: Session
):
    _set_preference(client, True)
    document = _record(db_session, "label.pdf", password=VALUE)
    label = f"PDF {document.id}"
    assert client.post(API, json={"label": label, "password": "unrelated test input"}).status_code == 201
    with patch("app.auth.get_current_user", return_value={"sub": "bob"}):
        assert client.post(API, json={"label": "Personal", "password": VALUE}).status_code == 201
    with patch.object(process_document, "delay", return_value=Mock(id="queued")):
        assert client.post(_url(document), json={"password": VALUE}).status_code == 200
    entries = db_session.query(PdfPassword).filter_by(owner_id="alice").all()
    assert len(entries) == 2 and len({row.label for row in entries}) == 2
    by_label = {row.label: encryption.decrypt_value(row.password_encrypted) for row in entries}
    assert by_label.pop(label) == "unrelated test input"
    assert list(by_label.values()) == [VALUE]


def test_batch_saves_once_after_a_success(client: TestClient, db_session: Session):
    _set_preference(client, True)
    wrong = _record(db_session, "unrelated.pdf", password="other fixture")
    matches = [_record(db_session, name, password=VALUE) for name in ("one.pdf", "two.pdf")]
    ids = [doc.id for doc in matches]
    with patch.object(process_document, "apply_async", return_value=Mock(id="queued")) as publish:
        result = client.post(BATCH, json={"file_ids": [wrong.id, *ids], "password": VALUE})
    assert result.json() == {"unlocked": ids, "wrong_password": [wrong.id], "errors": []}
    assert publish.call_count == len(matches)
    entry = db_session.query(PdfPassword).one()
    assert entry.owner_id == "alice" and encryption.decrypt_value(entry.password_encrypted) == VALUE


def test_overlapping_sqlite_unlocks_count_both_uses_of_the_same_entry(tmp_path: Path):
    engine = create_engine(f"sqlite:///{tmp_path / 'usage.db'}")
    try:
        Base.metadata.create_all(engine)
        with Session(engine) as seed:
            ids = [_record(seed, name, password=VALUE).id for name in ("first.pdf", "second.pdf")]
            seed.add(
                PdfPassword(owner_id="alice", label="Statements", password_encrypted=encryption.encrypt_value(VALUE))
            )
            seed.commit()

        # SQLite ignores FOR UPDATE. Stage both uses before either transaction
        # writes so a Python read-modify-write would overwrite the first count.
        with Session(engine, autoflush=False) as first, Session(engine, autoflush=False) as second:
            record_password_use(first, first.query(PdfPassword).one(), ids[0])
            record_password_use(second, second.query(PdfPassword).one(), ids[1])
            first.commit()
            second.commit()

        with Session(engine) as check:
            entry = check.query(PdfPassword).one()
            assert entry.use_count == 2 and entry.last_used_at is not None
            matches = check.query(ProcessingLog).filter_by(step_name="pdf_password_match").all()
            assert sorted(log.file_id for log in matches) == sorted(ids)
            assert all(log.status == "success" and entry.label in log.message for log in matches)
    finally:
        engine.dispose()


@pytest.mark.parametrize("failure", ["collision", "commit"])
def test_failed_publication_rolls_back_auto_save(client: TestClient, db_session: Session, failure: str):
    _set_preference(client, True)
    document = _record(db_session, "publish.pdf", password=VALUE)
    source = Path(document.original_file_path)
    original = source.read_bytes()
    target = source.with_suffix(".unlocked.pdf")
    with patch.object(process_document, "delay") as publish:
        if failure == "collision":
            target.write_bytes(b"existing file")
            assert client.post(_url(document), json={"password": VALUE}).status_code == 409
            assert target.read_bytes() == b"existing file"
        else:
            with patch.object(db_session, "commit", side_effect=RuntimeError("test commit failed")):
                assert client.post(_url(document), json={"password": VALUE}).status_code == 500
            assert not target.exists()
        publish.assert_not_called()
    db_session.expire_all()
    assert source.read_bytes() == original and Path(document.original_file_path) == source
    assert db_session.query(PdfPassword).count() == 0
    assert client.get(PREFERENCES).json() == {"auto_save": True}
