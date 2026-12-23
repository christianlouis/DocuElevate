"""Crash and duplicate-delivery coverage for the IMAP consumer handoff."""

import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import ANY, MagicMock, patch

import pytest
from sqlalchemy.orm import sessionmaker

from app.models import DocumentIntake, FileRecord
from app.tasks import imap_intake
from app.utils.pdf_security import (
    INVALID_PDF_ERROR_CODE,
    INVALID_PDF_MESSAGE,
    XML_PDF_ERROR_CODE,
    XML_PDF_MESSAGE,
    ZIP_PDF_ERROR_CODE,
    ZIP_PDF_MESSAGE,
)


@pytest.fixture
def intake_env(db_session, tmp_path):
    factory = sessionmaker(bind=db_session.get_bind(), expire_on_commit=False)
    with (
        patch.object(imap_intake, "SessionLocal", factory),
        patch.object(imap_intake.settings, "workdir", str(tmp_path)),
        patch.object(imap_intake.settings, "default_owner_id", None),
        patch.object(imap_intake.process_imap_intake, "apply_async") as publish,
        patch.object(imap_intake, "document_scope", return_value={"tenant_id": "default", "tribe_id": "quarantine"}),
        patch.object(imap_intake, "_trusted_source_integration_id", return_value=None),
    ):
        yield factory, publish


def _prepare(key: str = "message-1", payload: bytes = b"%PDF test") -> int:
    return imap_intake.prepare_imap_attachment(
        owner_id="owner-a",
        source_integration_id=None,
        idempotency_key=key,
        filename="scan.pdf",
        payload=payload,
        mime_type="application/pdf",
        is_pdf=True,
    )


@pytest.mark.unit
def test_repeated_delivery_and_failed_stage_reuse_one_record(intake_env):
    factory, publish = intake_env
    intake_id = _prepare()
    assert _prepare() == intake_id
    assert publish.call_count == 1
    with patch.object(imap_intake.process_document, "apply", side_effect=RuntimeError("handoff interrupted")):
        with pytest.raises(RuntimeError):
            imap_intake.process_imap_intake.run(intake_id)
    with factory() as db:
        assert db.query(FileRecord).count() == 1
        row = db.query(DocumentIntake).filter_by(id=intake_id).one()
        assert row.state == "failed"
        metadata = __import__("json").loads(row.metadata_json)
        metadata["next_retry_at"] = (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat()
        row.metadata_json = __import__("json").dumps(metadata)
        db.commit()
    successful = MagicMock()
    successful.result = {"status": "Queued for OCR"}
    with patch.object(imap_intake.process_document, "apply", return_value=successful) as run:
        result = imap_intake.process_imap_intake.run(intake_id)
        assert imap_intake.process_imap_intake.run(intake_id)["status"] == "already_completed"
        assert run.call_count == 1
        assert run.call_args.kwargs["kwargs"]["file_id"] == result["file_id"]
        assert run.call_args.kwargs["kwargs"]["fresh_intake"] is True
    with factory() as db:
        assert db.query(FileRecord).count() == 1


@pytest.mark.unit
def test_background_intake_preserves_backlog_priority_for_handoff_and_child(intake_env):
    factory, publish = intake_env
    intake_id = imap_intake.prepare_imap_attachment(
        owner_id="owner-a",
        source_integration_id=None,
        idempotency_key="historical-uid",
        filename="scan.pdf",
        payload=b"%PDF test",
        mime_type="application/pdf",
        is_pdf=True,
        background=True,
    )
    assert publish.call_args.kwargs["priority"] == 6
    assert publish.call_args.kwargs["headers"] == {"imap_backlog": True}
    with factory() as db:
        assert __import__("json").loads(db.query(DocumentIntake).get(intake_id).metadata_json)["background"] is True
    successful = MagicMock()
    successful.result = {"status": "Queued for OCR"}
    with patch.object(imap_intake.process_document, "apply", return_value=successful) as run:
        assert imap_intake.process_imap_intake.run(intake_id)["status"] == "completed"
    assert run.call_args.kwargs["priority"] == 6
    assert run.call_args.kwargs["headers"] == {"imap_backlog": True}


@pytest.mark.unit
def test_reprioritized_legacy_delivery_persists_and_propagates_background(intake_env):
    factory, _ = intake_env
    intake_id = _prepare("legacy-queue-migration")
    successful = MagicMock()
    successful.result = {"status": "Queued for OCR"}
    with patch.object(imap_intake.process_document, "apply", return_value=successful) as run:
        result = imap_intake.process_imap_intake.apply(
            args=[intake_id], headers={"imap_backlog": True}, priority=6, throw=True
        ).result
    assert result["status"] == "completed"
    assert run.call_args.kwargs["priority"] == 6
    assert run.call_args.kwargs["headers"] == {"imap_backlog": True}
    with factory() as db:
        row = db.query(DocumentIntake).filter_by(id=intake_id).one()
        assert __import__("json").loads(row.metadata_json)["background"] is True


@pytest.mark.unit
def test_reconciliation_republishes_expired_claim_only(intake_env):
    factory, publish = intake_env
    intake_id = _prepare()
    with factory() as db:
        row = db.query(DocumentIntake).filter_by(id=intake_id).one()
        row.state = "processing"
        row.updated_at = datetime.now(timezone.utc) - timedelta(seconds=imap_intake.CLAIM_SECONDS + 1)
        db.commit()
    publish.reset_mock()
    with patch.object(imap_intake, "_broker_intake_inventory", return_value=set()):
        assert imap_intake.reconcile_imap_intakes() == 1
    publish.assert_called_once()
    assert publish.call_args.kwargs["args"] == [intake_id]


@pytest.mark.unit
def test_existing_file_is_matched_within_owner(intake_env):
    factory, _ = intake_env
    intake_id = _prepare()
    import hashlib

    with factory() as db:
        db.add(
            FileRecord(
                owner_id="other",
                filehash=hashlib.sha256(b"%PDF test").hexdigest(),
                original_filename="old.pdf",
                local_filename="/tmp/old",
                file_size=9,
            )
        )
        db.commit()
    successful = MagicMock()
    successful.result = {"status": "Queued for OCR"}
    with patch.object(imap_intake.process_document, "apply", return_value=successful):
        imap_intake.process_imap_intake.run(intake_id)
    with factory() as db:
        assert db.query(FileRecord).count() == 2


@pytest.mark.unit
def test_existing_owner_file_skips_pipeline(intake_env):
    factory, _ = intake_env
    intake_id = _prepare()
    import hashlib

    with factory() as db:
        db.add(
            FileRecord(
                owner_id="owner-a",
                filehash=hashlib.sha256(b"%PDF test").hexdigest(),
                original_filename="old.pdf",
                local_filename="/tmp/old",
                file_size=9,
            )
        )
        db.commit()
    with patch.object(imap_intake.process_document, "apply") as run:
        assert imap_intake.process_imap_intake.run(intake_id)["status"] == "existing"
        run.assert_not_called()
    with factory() as db:
        assert db.query(FileRecord).count() == 1


@pytest.mark.unit
def test_fresh_processing_claim_blocks_second_consumer(intake_env):
    factory, _ = intake_env
    intake_id = _prepare()
    with factory() as db:
        row = db.query(DocumentIntake).filter_by(id=intake_id).one()
        row.state, row.updated_at = "processing", datetime.now(timezone.utc)
        db.commit()
    with patch.object(imap_intake.process_document, "apply") as run:
        assert imap_intake.process_imap_intake.run(intake_id)["status"] == "already_processing"
        run.assert_not_called()
    with factory() as db:
        assert db.query(FileRecord).count() == 0


@pytest.mark.unit
def test_failed_publish_returns_to_pending_and_recovers(intake_env):
    factory, publish = intake_env
    publish.side_effect = RuntimeError("broker unavailable")
    with pytest.raises(RuntimeError):
        _prepare()
    with factory() as db:
        row = db.query(DocumentIntake).one()
        assert row.state == "pending"
        assert row.local_path and os.path.isfile(row.local_path)
        intake_id = row.id
    publish.side_effect = None
    assert imap_intake.reconcile_imap_intakes() == 1
    assert publish.call_args.kwargs["args"] == [intake_id]
    with factory() as db:
        assert db.query(DocumentIntake).one().state == "dispatched"


@pytest.mark.unit
def test_ambiguous_published_message_is_republished_after_lease(intake_env):
    factory, publish = intake_env
    intake_id = _prepare()
    with factory() as db:
        row = db.query(DocumentIntake).filter_by(id=intake_id).one()
        row.updated_at = datetime.now(timezone.utc) - timedelta(seconds=imap_intake.DISPATCH_RECOVERY_SECONDS + 1)
        db.commit()
    publish.reset_mock()
    with patch.object(imap_intake, "_broker_intake_inventory", return_value=set()):
        assert imap_intake.reconcile_imap_intakes() == 1
    publish.assert_called_once()
    assert publish.call_args.kwargs["args"] == [intake_id]


@pytest.mark.unit
def test_dispatched_waiting_in_broker_is_not_republished_at_consumer_lease(intake_env):
    factory, publish = intake_env
    intake_id = _prepare()
    with factory() as db:
        row = db.query(DocumentIntake).filter_by(id=intake_id).one()
        row.updated_at = datetime.now(timezone.utc) - timedelta(seconds=imap_intake.CLAIM_SECONDS + 1)
        db.commit()
    publish.reset_mock()
    assert imap_intake.reconcile_imap_intakes() == 0
    publish.assert_not_called()


@pytest.mark.unit
def test_multihour_queued_dispatch_is_not_republished_while_inventory_contains_it(intake_env):
    factory, publish = intake_env
    intake_id = _prepare()
    with factory() as db:
        row = db.query(DocumentIntake).filter_by(id=intake_id).one()
        row.updated_at = datetime.now(timezone.utc) - timedelta(hours=8)
        db.commit()
    publish.reset_mock()
    with patch.object(imap_intake, "_broker_intake_inventory", return_value={intake_id}):
        assert imap_intake.reconcile_imap_intakes() == 0
    publish.assert_not_called()


@pytest.mark.unit
def test_old_dispatch_is_republished_with_token_and_stale_delivery_is_noop(intake_env):
    factory, publish = intake_env
    intake_id = _prepare()
    with factory() as db:
        row = db.query(DocumentIntake).filter_by(id=intake_id).one()
        row.updated_at = datetime.now(timezone.utc) - timedelta(seconds=imap_intake.DISPATCH_RECOVERY_SECONDS + 1)
        db.commit()
    publish.reset_mock()
    with patch.object(imap_intake, "_broker_intake_inventory", return_value=set()):
        assert imap_intake.reconcile_imap_intakes() == 1
    new_token = publish.call_args.kwargs["kwargs"]["dispatch_token"]
    with factory() as db:
        current_token = __import__("json").loads(db.query(DocumentIntake).get(intake_id).metadata_json)[
            "dispatch_token"
        ]
    assert new_token == current_token
    assert imap_intake.process_imap_intake.run(intake_id, dispatch_token="old-token")["status"] == "stale_dispatch"


@pytest.mark.unit
def test_failed_stage_is_backed_off_before_reconcile(intake_env):
    factory, publish = intake_env
    intake_id = _prepare()
    successful = MagicMock()
    successful.result = None
    with patch.object(imap_intake.process_document, "apply", return_value=successful):
        with pytest.raises(RuntimeError):
            imap_intake.process_imap_intake.run(intake_id)
    publish.reset_mock()
    assert imap_intake.reconcile_imap_intakes() == 0
    publish.assert_not_called()
    with factory() as db:
        row = db.query(DocumentIntake).get(intake_id)
        metadata = __import__("json").loads(row.metadata_json)
        assert metadata["intake_attempts"] == 1
        assert metadata["next_retry_at"]


@pytest.mark.unit
def test_legacy_delivery_obeys_failed_backoff(intake_env):
    factory, _ = intake_env
    intake_id = _prepare()
    with patch.object(imap_intake.process_document, "apply", side_effect=RuntimeError("poison")):
        with pytest.raises(RuntimeError):
            imap_intake.process_imap_intake.run(intake_id)
    with patch.object(imap_intake.process_document, "apply") as run:
        assert imap_intake.process_imap_intake.run(intake_id)["status"] == "retry_backoff"
        run.assert_not_called()


@pytest.mark.unit
def test_stale_dispatch_recovery_fails_closed_when_inventory_unknown(intake_env):
    factory, publish = intake_env
    intake_id = _prepare()
    with factory() as db:
        row = db.query(DocumentIntake).filter_by(id=intake_id).one()
        row.updated_at = datetime.now(timezone.utc) - timedelta(seconds=imap_intake.DISPATCH_RECOVERY_SECONDS + 1)
        db.commit()
    publish.reset_mock()
    with patch.object(imap_intake, "_broker_intake_inventory", return_value=None):
        assert imap_intake.reconcile_imap_intakes() == 0
    publish.assert_not_called()


@pytest.mark.unit
def test_celery_inventory_extracts_intake_id_from_message():
    import base64
    import json

    body = base64.b64encode(json.dumps([[123], {"dispatch_token": "t"}, None]).encode()).decode()
    raw = json.dumps(
        {
            "headers": {"task": "app.tasks.imap_intake.process_imap_intake"},
            "body": body,
        }
    )
    assert imap_intake._celery_intake_id(raw) == 123
    assert imap_intake._celery_intake_id(json.dumps({"headers": {"task": "other"}})) is None


@pytest.mark.unit
def test_celery_inventory_extracts_intake_id_from_kombu_unacked_envelope():
    import base64
    import json

    body = base64.b64encode(json.dumps([[456], {}, None]).encode()).decode()
    envelope = {"headers": {"task": "app.tasks.imap_intake.process_imap_intake"}, "body": body}
    assert imap_intake._celery_intake_id(json.dumps([envelope, "", "document_processor"])) == 456


@pytest.mark.unit
def test_broker_inventory_uses_effective_redis_broker_and_atomic_snapshot(monkeypatch):
    client = MagicMock()
    client.eval.return_value = [1, 0, 0]
    monkeypatch.setattr(imap_intake, "_broker_client", None)
    monkeypatch.setattr(imap_intake, "_broker_client_url", None)
    monkeypatch.setattr(imap_intake.settings, "redis_url", "redis://cache:6379/0")
    monkeypatch.setattr(imap_intake.settings, "celery_broker_url", "redis://broker:6379/7")
    with patch.object(imap_intake.redis.StrictRedis, "from_url", return_value=client) as from_url:
        assert imap_intake._broker_intake_inventory() == set()
    from_url.assert_called_once_with(
        "redis://broker:6379/7", decode_responses=True, socket_connect_timeout=2, socket_timeout=5
    )
    assert client.eval.call_args.args[1] == len(imap_intake.BROKER_QUEUE_NAMES) + 1
    assert client.llen.call_count == 0
    assert client.hvals.call_count == 0


@pytest.mark.unit
def test_broker_inventory_fails_closed_for_nonredis_or_over_limit(monkeypatch):
    client = MagicMock()
    monkeypatch.setattr(imap_intake, "_broker_client", None)
    monkeypatch.setattr(imap_intake, "_broker_client_url", None)
    monkeypatch.setattr(imap_intake.settings, "celery_broker_url", "amqp://broker")
    with patch.object(imap_intake.redis.StrictRedis, "from_url") as from_url:
        assert imap_intake._broker_intake_inventory() is None
    from_url.assert_not_called()

    monkeypatch.setattr(imap_intake.settings, "celery_broker_url", "redis://broker:6379/7")
    client.eval.return_value = [0, imap_intake.BROKER_INVENTORY_MAX_MESSAGES + 1, 0]
    with patch.object(imap_intake.redis.StrictRedis, "from_url", return_value=client):
        assert imap_intake._broker_intake_inventory() is None


@pytest.mark.unit
def test_lost_legacy_claim_cannot_complete_replacement_claim(intake_env):
    factory, _ = intake_env
    intake_id = _prepare()

    def replace_claim(*_args, **_kwargs):
        with factory() as db:
            row = db.query(DocumentIntake).filter_by(id=intake_id).one()
            metadata = __import__("json").loads(row.metadata_json)
            metadata["claim_token"] = "replacement-claim"
            row.metadata_json = __import__("json").dumps(metadata)
            row.state = "processing"
            db.commit()
        result = MagicMock()
        result.result = {"status": "Queued for OCR"}
        return result

    with patch.object(imap_intake.process_document, "apply", side_effect=replace_claim):
        assert imap_intake.process_imap_intake.run(intake_id)["status"] == "stale_dispatch"
    with factory() as db:
        assert db.query(DocumentIntake).filter_by(id=intake_id).one().state == "processing"


@pytest.mark.unit
def test_permanent_conversion_failure_preserves_stage_but_stops_automatic_retry(intake_env):
    factory, publish = intake_env
    intake_id = imap_intake.prepare_imap_attachment(
        owner_id="owner-a",
        source_integration_id=None,
        idempotency_key="unsupported-source",
        filename="unsupported.bin",
        payload=b"not a supported document",
        mime_type="application/octet-stream",
        is_pdf=False,
    )
    with patch.object(
        imap_intake.convert_to_pdf, "apply", side_effect=imap_intake.PermanentConversionError("unsupported")
    ) as convert:
        assert imap_intake.process_imap_intake.run(intake_id)["status"] == "permanent_failure"
    assert convert.call_args.kwargs["kwargs"]["raise_on_error"] is True
    with factory() as db:
        row = db.query(DocumentIntake).filter_by(id=intake_id).one()
        assert row.state == "failed"
        assert __import__("json").loads(row.metadata_json)["suppress_automatic_retry"] is True
        assert row.local_path
    publish.reset_mock()
    assert imap_intake.reconcile_imap_intakes() == 0
    publish.assert_not_called()


@pytest.mark.unit
@pytest.mark.parametrize(
    ("payload", "error_code", "message"),
    [
        (b"%PDF test", INVALID_PDF_ERROR_CODE, INVALID_PDF_MESSAGE),
        (b"PK\x03\x04test", ZIP_PDF_ERROR_CODE, ZIP_PDF_MESSAGE),
        (b'<?xml version="1.0"?><report/>', XML_PDF_ERROR_CODE, XML_PDF_MESSAGE),
    ],
)
def test_invalid_pdf_preserves_stage_but_stops_automatic_retry(
    intake_env: tuple[sessionmaker, MagicMock], payload: bytes, error_code: str, message: str
) -> None:
    """Keep the original attachment and suppress redelivery after a permanent PDF failure."""
    factory, publish = intake_env
    intake_id = _prepare(payload=payload)
    invalid_pdf = {"error": message, "error_code": error_code}

    with patch.object(imap_intake.process_document, "apply", return_value=MagicMock(result=invalid_pdf)):
        result = imap_intake.process_imap_intake.run(intake_id)

    assert result["status"] == "permanent_failure"
    with factory() as db:
        row = db.query(DocumentIntake).filter_by(id=intake_id).one()
        assert row.state == "failed"
        assert row.error == message
        metadata = json.loads(row.metadata_json)
        assert metadata["suppress_automatic_retry"] is True
        assert "next_retry_at" not in metadata
        assert Path(row.local_path).read_bytes() == payload

    publish.reset_mock()
    assert imap_intake.reconcile_imap_intakes() == 0
    publish.assert_not_called()


@pytest.mark.unit
def test_suppressed_failed_rows_do_not_starve_due_retry(intake_env):
    factory, publish = intake_env
    suppressed_id = _prepare("suppressed")
    due_id = _prepare("due")
    with factory() as db:
        for intake_id, suppress in ((suppressed_id, True), (due_id, False)):
            row = db.query(DocumentIntake).filter_by(id=intake_id).one()
            metadata = __import__("json").loads(row.metadata_json)
            if suppress:
                metadata["suppress_automatic_retry"] = True
            else:
                metadata["next_retry_at"] = (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat()
            row.metadata_json, row.state = __import__("json").dumps(metadata), "failed"
        db.commit()
    publish.reset_mock()
    assert imap_intake.reconcile_imap_intakes(limit=1) == 1
    assert publish.call_args.kwargs["args"] == [due_id]


@pytest.mark.unit
def test_existing_owner_hash_is_seeded_before_publish(intake_env):
    factory, publish = intake_env
    import hashlib

    with factory() as db:
        existing = FileRecord(
            owner_id="owner-a",
            filehash=hashlib.sha256(b"%PDF test").hexdigest(),
            original_filename="old.pdf",
            local_filename="/tmp/old",
            file_size=9,
        )
        db.add(existing)
        db.commit()
        existing_id = existing.id
    with patch.object(imap_intake, "_stage_payload") as stage:
        intake_id = _prepare()
        assert _prepare() == intake_id
    stage.assert_not_called()
    publish.assert_not_called()
    with factory() as db:
        import json

        row = db.query(DocumentIntake).filter_by(id=intake_id).one()
        assert row.state == "completed"
        assert json.loads(row.metadata_json)["file_id"] == existing_id


@pytest.mark.unit
def test_real_eager_celery_consumer_can_invoke_pipeline_task(intake_env):
    intake_id = _prepare()
    with patch.object(imap_intake.process_document, "run", return_value={"status": "Queued for OCR"}) as run:
        outcome = imap_intake.process_imap_intake.apply(args=[intake_id], throw=True).result
    assert outcome["status"] == "completed"
    assert run.call_args.kwargs["file_id"] == outcome["file_id"]


@pytest.mark.unit
def test_deduplication_disabled_keeps_distinct_uid_intakes_as_records(intake_env):
    factory, _ = intake_env
    with patch.object(imap_intake.settings, "enable_deduplication", False):
        first = _prepare("uid-101")
        second = _prepare("uid-102")
        assert _prepare("uid-101") == first
        with factory() as db:
            rows = db.query(FileRecord).order_by(FileRecord.id).all()
            assert len(rows) == 0
        successful = MagicMock()
        successful.result = {"status": "Queued for OCR"}
        with patch.object(imap_intake.process_document, "apply", return_value=successful):
            assert imap_intake.process_imap_intake.run(first)["status"] == "completed"
            assert imap_intake.process_imap_intake.run(second)["status"] == "completed"
        with factory() as db:
            assert db.query(FileRecord).count() == 2


@pytest.mark.unit
def test_original_filename_is_basename_and_existing_stage_is_reused(intake_env):
    factory, _ = intake_env
    intake_id = imap_intake.prepare_imap_attachment(
        owner_id="owner-a",
        source_integration_id=None,
        idempotency_key="uid-103",
        filename=r"C:\\incoming/..\\scan.pdf",
        payload=b"%PDF test",
        mime_type="application/pdf",
        is_pdf=True,
    )
    with factory() as db:
        row = db.query(DocumentIntake).filter_by(id=intake_id).one()
        assert row.original_filename == "scan.pdf"
        staged = row.local_path
    assert (
        imap_intake.prepare_imap_attachment(
            owner_id="owner-a",
            source_integration_id=None,
            idempotency_key="uid-103",
            filename="different-name.pdf",
            payload=b"%PDF test",
            mime_type="application/pdf",
            is_pdf=True,
        )
        == intake_id
    )
    assert staged.endswith(".pdf")


@pytest.mark.unit
@pytest.mark.parametrize("filename", (".", "..", r"C:\\incoming\\.."))
def test_dot_filenames_use_safe_attachment_basename(intake_env, filename):
    factory, _ = intake_env
    intake_id = imap_intake.prepare_imap_attachment(
        owner_id="owner-a",
        source_integration_id=None,
        idempotency_key=f"dot-{filename}",
        filename=filename,
        payload=b"%PDF test",
        mime_type="application/pdf",
        is_pdf=True,
    )
    with factory() as db:
        assert db.query(DocumentIntake).filter_by(id=intake_id).one().original_filename == "attachment"


@pytest.mark.unit
def test_inactive_owner_is_rejected_before_staging(intake_env):
    with patch.object(imap_intake, "assert_account_active", side_effect=ValueError("deleted")):
        with pytest.raises(ValueError, match="deleted"):
            _prepare("uid-deleted")
    assert not os.path.exists(os.path.join(imap_intake.settings.workdir, "imap-staging"))


@pytest.mark.unit
def test_same_intake_key_rejects_different_payload_without_new_stage(intake_env):
    factory, _ = intake_env
    intake_id = _prepare("uid-conflict")
    with pytest.raises(ValueError, match="different attachment content"):
        imap_intake.prepare_imap_attachment(
            owner_id="owner-a",
            source_integration_id=None,
            idempotency_key="uid-conflict",
            filename="replacement.pdf",
            payload=b"not the first payload",
            mime_type="application/pdf",
            is_pdf=True,
        )
    with factory() as db:
        assert db.query(DocumentIntake).count() == 1
        assert db.query(DocumentIntake).one().id == intake_id


@pytest.mark.unit
def test_distinct_reservations_use_isolated_staged_paths(intake_env):
    factory, _ = intake_env
    _prepare("uid-isolated-1")
    _prepare("uid-isolated-2")
    with factory() as db:
        paths = [row.local_path for row in db.query(DocumentIntake).order_by(DocumentIntake.id)]
    assert len(paths) == 2
    assert len(set(paths)) == 2
    assert all(os.path.isfile(path) for path in paths)


@pytest.mark.unit
def test_reservation_failure_removes_only_unreserved_stage(intake_env):
    factory, _ = intake_env
    owned_id = _prepare("uid-owned-stage")
    with factory() as db:
        owned_path = db.query(DocumentIntake).filter_by(id=owned_id).one().local_path

    def failing_session():
        session = factory()

        def fail_commit():
            raise RuntimeError("reservation commit failed")

        session.commit = fail_commit
        return session

    with patch.object(imap_intake, "SessionLocal", failing_session):
        with pytest.raises(RuntimeError, match="reservation commit failed"):
            _prepare("uid-commit-failure")
    staging = os.path.join(imap_intake.settings.workdir, "imap-staging")
    assert os.path.isdir(staging)
    assert os.path.isfile(owned_path)
    assert os.listdir(staging) == [os.path.basename(owned_path)]


@pytest.mark.unit
def test_consumer_reservation_holds_owner_lifecycle_lock(intake_env):
    intake_id = _prepare("uid-consumer-fence")
    successful = MagicMock()
    successful.result = {"status": "Queued for OCR"}
    lock = MagicMock(return_value=imap_intake.nullcontext())
    with (
        patch.object(imap_intake, "account_lifecycle_lock", lock),
        patch.object(imap_intake.process_document, "apply", return_value=successful),
    ):
        assert imap_intake.process_imap_intake.run(intake_id)["status"] == "completed"
    lock.assert_called_once_with(ANY, "owner-a", exclusive=False)


@pytest.mark.unit
def test_transient_failures_stop_retrying_after_attempt_cap():
    """An input that always fails transiently must not be retried forever."""
    row = MagicMock(id=7)
    metadata = {"intake_attempts": imap_intake.FAILED_RETRY_MAX_ATTEMPTS - 2}

    imap_intake._record_intake_failure(row, metadata, RuntimeError("Status code: 503"))
    assert "next_retry_at" in metadata
    assert not metadata.get("suppress_automatic_retry")

    imap_intake._record_intake_failure(row, metadata, RuntimeError("Status code: 503"))
    assert metadata["intake_attempts"] == imap_intake.FAILED_RETRY_MAX_ATTEMPTS
    assert metadata["suppress_automatic_retry"] is True
    assert "next_retry_at" not in metadata
    assert row.state == "failed"
