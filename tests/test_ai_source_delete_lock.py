"""A deleted source keeps its AI block on its files (#1428 follow-up).

Synthetic end-to-end check: a file is queued from a source with AI turned off,
the source is deleted (the database nulls the file's source reference), the
worker starts with a fresh session, and the queued task is retried. No AI chat
call and no cloud OCR call may happen.
"""

from __future__ import annotations

import json
from unittest.mock import MagicMock, patch

import pytest
from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.models import (
    DEFAULT_TENANT_ID,
    QUARANTINE_TRIBE_ID,
    Base,
    FileRecord,
    Tenant,
    Tribe,
    TribeMembership,
    TribeSettings,
    UserIntegration,
)
from app.utils import ai_consent
from app.utils.ai_consent import AIProcessingDisabledError, ai_enabled_file_condition, ai_enabled_for_file


@pytest.fixture
def fk_db():
    """SQLite with foreign keys enforced, so deleting a source really nulls ``source_integration_id``."""
    engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False}, poolclass=StaticPool)

    @event.listens_for(engine, "connect")
    def _fk_on(dbapi_conn, _record):  # pragma: no cover - SQLite hook
        dbapi_conn.execute("PRAGMA foreign_keys=ON")

    Base.metadata.create_all(bind=engine)
    factory = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    with factory() as seed:  # files default to the quarantine Tribe of the default tenant
        seed.add(Tenant(id=DEFAULT_TENANT_ID, name="Default"))
        seed.add(Tribe(id=QUARANTINE_TRIBE_ID, tenant_id=DEFAULT_TENANT_ID, name="Quarantine"))
        seed.commit()
    yield factory
    Base.metadata.drop_all(bind=engine)


def _source(db, config):
    source = UserIntegration(
        owner_id="christian", direction="SOURCE", integration_type="IMAP", name="Scanner", config=json.dumps(config)
    )
    db.add(source)
    db.commit()
    record = FileRecord(
        filehash="h", local_filename="/tmp/a.pdf", file_size=1, owner_id="christian", source_integration_id=source.id
    )
    db.add(record)
    db.commit()
    return source.id, record.id


def _delete_via_api(db, source_id):
    from app.api.integrations import delete_integration

    delete_integration(source_id, MagicMock(), db, "christian")


def _task():
    def run(file_id: int) -> None:  # the signature the guard inspects
        return None

    task = MagicMock()
    task.run = run
    task.name = "app.tasks.process_document"
    return task


@pytest.mark.unit
class TestSourceDeleteKeepsBlock:
    def test_queue_delete_restart_retry_makes_no_ai_or_ocr_call(self, fk_db):
        db = fk_db()
        source_id, file_id = _source(db, {"ai_processing": False})
        assert ai_enabled_for_file(file_id, db=db) is False

        _delete_via_api(db, source_id)
        db.close()

        # "Worker restart": a fresh session, nothing cached.
        fresh = fk_db()
        record = fresh.get(FileRecord, file_id)
        assert record.source_integration_id is None  # the FK really nulled it
        assert record.ai_source_locked is True
        fresh.close()

        with patch("app.database.SessionLocal", fk_db):
            ai_consent._on_task_prerun(task_id="retry-1", task=_task(), args=(), kwargs={"file_id": file_id})
            try:
                assert ai_consent.ai_blocked()
                # Cloud OCR providers and the AI chat wrapper both go through this check.
                with pytest.raises(AIProcessingDisabledError):
                    ai_consent.ensure_ai_allowed("Cloud OCR")
                from app.utils.ai_provider import OpenAIProvider

                with patch("openai.OpenAI") as client_cls:
                    provider = OpenAIProvider(api_key="fake-key-instance-0000", base_url="https://api.openai.com/v1")
                    with pytest.raises(AIProcessingDisabledError):
                        provider.chat_completion([{"role": "user", "content": "x"}], model="m")
                client_cls.return_value.chat.completions.create.assert_not_called()
            finally:
                ai_consent._on_task_postrun(task_id="retry-1")

        check = fk_db()
        assert file_id not in {r[0] for r in check.query(FileRecord.id).filter(ai_enabled_file_condition(check))}
        check.close()

    def test_tribe_source_with_consent_policy_is_locked_too(self, fk_db):
        db = fk_db()
        db.add(Tribe(id="fam", tenant_id=DEFAULT_TENANT_ID, name="Family"))
        db.add(TribeMembership(tenant_id=DEFAULT_TENANT_ID, tribe_id="fam", user_id="christian", role="admin"))
        db.add(TribeSettings(tribe_id="fam", tribe_source_ai_policy="all_consent", ai_default_enabled=False))
        db.commit()
        source_id, file_id = _source(db, {"scope": "tribe", "tribe_id": "fam"})
        _delete_via_api(db, source_id)
        assert db.get(FileRecord, file_id).ai_source_locked is True
        db.close()

    def test_source_allowing_ai_does_not_lock(self, fk_db):
        db = fk_db()
        source_id, file_id = _source(db, {})
        _delete_via_api(db, source_id)
        record = db.get(FileRecord, file_id)
        assert record.ai_source_locked is False
        assert ai_enabled_for_file(file_id, db=db) is True
        db.close()

    def test_unreadable_decision_locks(self, fk_db):
        db = fk_db()
        source_id, file_id = _source(db, {"ai_processing": False})
        with patch.object(ai_consent, "source_decision", side_effect=RuntimeError("db down")):
            assert ai_consent.lock_files_of_source(source_id, db) == 1
        db.close()

    def test_split_check_respects_lock(self, tmp_path):
        from app.tasks import document_split

        record = FileRecord(id=9, filehash="h", file_size=1, owner_id="o", ai_source_locked=True)
        with (
            patch.object(document_split, "source_pdf_path", return_value=str(tmp_path / "x.pdf")),
            patch.object(document_split, "analyse_pdf", return_value={"status": "single"}) as analyse,
        ):
            document_split.analyse_file(record, owner_allows_ai=True)
        assert analyse.call_args.kwargs["owner_allows_ai"] is False
