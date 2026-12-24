"""Receipt inbox by mail (#1649): names, intake rule, sending on confirmation, year send and its scoping."""

import datetime as dt
import json
from email import message_from_string
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session, sessionmaker

from app.models import FileProcessingStep, FileRecord, IntegrationDirection, IntegrationType, TaxItem, UserIntegration
from app.tasks.upload_to_user_integration import DestinationSizeLimitError
from app.utils import receipt_inbox
from app.utils.receipt_inbox import (
    DEFAULT_PATTERN,
    attachment_name,
    bulk_plan,
    plan_for_file,
    queue_after_confirm,
    valid_recipient,
    validate_pattern,
)
from app.utils.tribe_scope import ensure_document_scope


def _smtp():
    server = MagicMock()
    server.esmtp_features = {}
    server.sendmail.return_value = {}
    server.__enter__.return_value = server
    server.__exit__.return_value = False
    return server


def _file(db: Session, tmp_path, owner: str = "alice", **metadata) -> FileRecord:
    path = tmp_path / f"{owner}-{db.query(FileRecord).count()}.pdf"
    path.write_bytes(b"%PDF-1.4 receipt")
    meta = {"filename": "2026-03-14_Rechnung_Praxis", "correspondent": "Praxis Dr. Muster", **metadata}
    tenant, tribe = ensure_document_scope(db, owner)
    record = FileRecord(
        filehash=f"h-{path.name}",
        tenant_id=tenant,
        tribe_id=tribe,
        original_filename="scan.pdf",
        local_filename=str(path),
        owner_id=owner,
        file_size=path.stat().st_size,
        ai_metadata=json.dumps(meta),
    )
    db.add(record)
    db.commit()
    return record


def _item(db: Session, record: FileRecord, status: str = "confirmed", year: int = 2026) -> TaxItem:
    item = TaxItem(
        file_id=record.id,
        owner_id=record.owner_id,
        tax_year=year,
        category="health",
        amount_cents=8450,
        status=status,
        source="user",
    )
    db.add(item)
    db.commit()
    return item


def _inbox(db: Session, owner: str = "alice", receipt: bool = True, **extra) -> UserIntegration:
    config = {
        "host": "smtp.example.test",
        "sender": "sender@example.test",
        "recipient": "belege@example.test",
        "use_tls": False,
        "receipt_inbox": receipt,
        **extra,
    }
    row = UserIntegration(
        owner_id=owner,
        direction=IntegrationDirection.DESTINATION,
        integration_type=IntegrationType.EMAIL,
        name="Steuer-Box",
        config=json.dumps(config),
        credentials=json.dumps({}),
        is_active=True,
    )
    db.add(row)
    db.commit()
    return row


def _run(db: Session, record: FileRecord, integration: UserIntegration, server):
    from app.tasks.upload_to_user_integration import upload_to_user_integration

    factory = sessionmaker(autocommit=False, autoflush=False, bind=db.get_bind())
    upload_to_user_integration.request.id = "test-task-id"
    with (
        patch("app.tasks.upload_to_user_integration.SessionLocal", factory),
        patch("app.tasks.upload_to_user_integration.decrypt_value", side_effect=lambda value: value),
        patch("app.tasks.upload_to_user_integration.find_blocked_integration_host", return_value=None),
        patch("app.tasks.upload_to_user_integration.log_task_progress") as progress,
        patch("smtplib.SMTP", return_value=server),
    ):
        result = upload_to_user_integration.__wrapped__(
            file_path=record.local_filename, integration_id=integration.id, file_id=record.id
        )
    return result, progress


# --- names and validation ---------------------------------------------------------------------------------


def test_default_name_is_date_sender_amount_category(db_session: Session, tmp_path) -> None:
    record = _file(db_session, tmp_path)
    item = _item(db_session, record)
    assert attachment_name(record, item) == "2026-03-14_Praxis_Dr._Muster_84.50_Krankheitskosten.pdf"


def test_name_leaves_no_gaps_and_never_carries_path_parts(db_session: Session, tmp_path) -> None:
    record = _file(db_session, tmp_path, correspondent="unknown", title="../../etc/passwd")
    item = _item(db_session, record)
    item.amount_cents = None
    name = attachment_name(record, item, "{date}_{sender}_{amount}_{title}")
    assert "/" not in name and ".." not in name.replace("..pdf", "")
    assert "__" not in name and name.startswith("2026-03-14_") and name.endswith(".pdf")


def test_bad_pattern_falls_back_to_the_default(db_session: Session, tmp_path) -> None:
    record = _file(db_session, tmp_path)
    item = _item(db_session, record)
    assert attachment_name(record, item, "{nope}") == attachment_name(record, item, DEFAULT_PATTERN)


@pytest.mark.parametrize(
    ("value", "ok"),
    [
        ("belege@example.test", True),
        ("Name <belege@example.test>", False),
        ("a@example.test, b@example.test", False),
        ("belege@example.test\r\nBcc: x@example.test", False),
        ("no-at-sign", False),
        ("", False),
    ],
)
def test_valid_recipient(value: str, ok: bool) -> None:
    assert valid_recipient(value) is ok


def test_validate_pattern() -> None:
    assert validate_pattern(DEFAULT_PATTERN) is None
    assert validate_pattern("{year}/{title}") is None
    assert validate_pattern("{password}") is not None
    assert validate_pattern("{date") is not None
    assert validate_pattern("") is not None


# --- the upload task --------------------------------------------------------------------------------------


def test_intake_without_confirmed_entry_is_skipped_by_rule(db_session: Session, tmp_path) -> None:
    record = _file(db_session, tmp_path)
    _item(db_session, record, status="suggested")
    inbox = _inbox(db_session)
    server = _smtp()
    result, progress = _run(db_session, record, inbox, server)
    assert result == {"status": "Skipped", "reason": "rule"}
    assert server.sendmail.call_count == 0
    assert progress.call_args.args[2] == "skipped"


def test_confirmed_receipt_is_sent_with_telling_name_and_plain_text(db_session: Session, tmp_path) -> None:
    record = _file(db_session, tmp_path)
    _item(db_session, record)
    inbox = _inbox(db_session)
    server = _smtp()
    result, _progress = _run(db_session, record, inbox, server)
    assert result["status"] == "Completed"
    message = message_from_string(server.sendmail.call_args.args[2])
    assert message["Subject"] == "2026-03-14_Praxis_Dr._Muster_84.50_Krankheitskosten"
    body, attachment = message.get_payload()
    assert "View it in DocuElevate" not in body.get_payload(decode=True).decode()
    assert attachment.get_filename() == "2026-03-14_Praxis_Dr._Muster_84.50_Krankheitskosten.pdf"


def test_other_mail_destinations_are_unchanged(db_session: Session, tmp_path) -> None:
    record = _file(db_session, tmp_path)
    inbox = _inbox(db_session, receipt=False)
    server = _smtp()
    result, _progress = _run(db_session, record, inbox, server)
    assert result["status"] == "Completed"
    message = message_from_string(server.sendmail.call_args.args[2])
    assert message["Subject"].startswith("Document: ")
    assert message.get_payload()[1].get_filename() == record.local_filename.rsplit("/", 1)[-1]


# --- queueing on confirmation -----------------------------------------------------------------------------


def test_confirming_queues_once_per_destination(db_session: Session, tmp_path) -> None:
    record = _file(db_session, tmp_path)
    _item(db_session, record)
    inbox = _inbox(db_session)
    _inbox(db_session, receipt=False)  # an ordinary mail destination gets nothing extra
    _inbox(db_session, owner="bob")  # someone else's receipt inbox neither
    with patch("app.tasks.upload_to_user_integration.upload_to_user_integration.delay") as delay:
        assert queue_after_confirm(db_session, record.id) == 1
        delay.assert_called_once_with(record.local_filename, inbox.id, record.id)
        db_session.add(
            FileProcessingStep(file_id=record.id, step_name=f"upload_to_user_integration_{inbox.id}", status="success")
        )
        db_session.commit()
        assert queue_after_confirm(db_session, record.id) == 0
    assert delay.call_count == 1


def test_no_confirmed_entry_means_nothing_to_send(db_session: Session, tmp_path) -> None:
    record = _file(db_session, tmp_path)
    _item(db_session, record, status="rejected")
    _inbox(db_session)
    assert plan_for_file(db_session, record) == []


def test_queue_never_raises(db_session: Session, tmp_path) -> None:
    with patch.object(receipt_inbox, "plan_for_file", side_effect=RuntimeError("boom")):
        assert queue_after_confirm(db_session, 1) == 0


def test_api_confirmation_queues_the_mail(
    client: TestClient, db_session: Session, tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.config import settings

    monkeypatch.setattr(settings, "multi_user_enabled", True)
    monkeypatch.setattr("app.auth.get_current_user", lambda request: {"sub": "alice"})
    record = _file(db_session, tmp_path)
    item = _item(db_session, record, status="suggested")
    _inbox(db_session)
    with patch("app.tasks.upload_to_user_integration.upload_to_user_integration.delay") as delay:
        assert client.patch(f"/api/tax-items/{item.id}", json={"status": "confirmed"}).status_code == 200
        assert delay.call_count == 1
        # Changing an already confirmed entry sends nothing again.
        assert client.patch(f"/api/tax-items/{item.id}", json={"note": "Zuzahlung"}).status_code == 200
        assert delay.call_count == 1


# --- year send --------------------------------------------------------------------------------------------


def test_bulk_plan_lists_only_own_confirmed_unsent_documents(db_session: Session, tmp_path) -> None:
    mine = _file(db_session, tmp_path)
    _item(db_session, mine)
    _item(db_session, mine, year=2026)  # a second entry must not list the document twice
    other_year = _file(db_session, tmp_path)
    _item(db_session, other_year, year=2025)
    theirs = _file(db_session, tmp_path, owner="bob")
    _item(db_session, theirs)
    inbox = _inbox(db_session)
    plan = bulk_plan(db_session, "alice", inbox.id, 2026)
    assert [entry["file_id"] for entry in plan] == [mine.id]
    assert plan[0]["attachment"].endswith("_Krankheitskosten.pdf")


@pytest.fixture
def owner_client(client: TestClient):
    from app.api.integrations import _get_owner_id
    from app.main import app

    def use(owner: str) -> TestClient:
        app.dependency_overrides[_get_owner_id] = lambda: owner
        return client

    yield use
    app.dependency_overrides.pop(_get_owner_id, None)


def test_send_year_dry_run_then_apply(owner_client, db_session: Session, tmp_path) -> None:
    record = _file(db_session, tmp_path)
    _item(db_session, record)
    inbox = _inbox(db_session)
    client = owner_client("alice")
    url = f"/api/integrations/{inbox.id}/receipt-inbox/send-year"
    with patch("app.tasks.upload_to_user_integration.upload_to_user_integration.delay") as delay:
        dry = client.post(url, json={"year": 2026})
        assert dry.status_code == 200 and dry.json()["dry_run"] is True and dry.json()["queued"] == 0
        assert [d["file_id"] for d in dry.json()["documents"]] == [record.id]
        assert delay.call_count == 0
        done = client.post(url, json={"year": 2026, "apply": True})
        assert done.json()["queued"] == 1 and delay.call_count == 1


def test_send_year_is_scoped_to_the_owner(owner_client, db_session: Session, tmp_path) -> None:
    inbox = _inbox(db_session, owner="alice")
    plain = _inbox(db_session, owner="bob", receipt=False)
    url = "/api/integrations/{}/receipt-inbox/send-year"
    assert owner_client("bob").post(url.format(inbox.id), json={"year": 2026}).status_code == 404
    assert owner_client("bob").post(url.format(plain.id), json={"year": 2026}).status_code == 409
    inbox.is_active = False
    db_session.commit()
    assert owner_client("alice").post(url.format(inbox.id), json={"year": 2026}).status_code == 409


def test_saving_refuses_bad_recipient_and_pattern() -> None:
    from fastapi import HTTPException

    from app.api.integrations import _validate_mail_destination

    good = {"recipient": "belege@example.test", "receipt_inbox": True, "attachment_name": DEFAULT_PATTERN}
    _validate_mail_destination(IntegrationType.EMAIL, good)
    _validate_mail_destination(IntegrationType.WEBDAV, {"recipient": "x"})
    for bad in (
        {**good, "recipient": "Name <belege@example.test>"},
        {**good, "attachment_name": "{secret}"},
        {"receipt_inbox": True},
    ):
        with pytest.raises(HTTPException) as caught:
            _validate_mail_destination(IntegrationType.EMAIL, bad)
        assert caught.value.status_code == 400


def test_created_at_is_the_fallback_date(db_session: Session, tmp_path) -> None:
    record = _file(db_session, tmp_path, filename="")
    record.created_at = dt.datetime(2026, 5, 2, 10, 0)
    item = _item(db_session, record)
    assert attachment_name(record, item).startswith("2026-05-02_")


def test_redelivery_does_not_send_a_second_mail(db_session: Session, tmp_path) -> None:
    record = _file(db_session, tmp_path)
    _item(db_session, record)
    inbox = _inbox(db_session)
    server = _smtp()
    first, _ = _run(db_session, record, inbox, server)
    again, _ = _run(db_session, record, inbox, server)
    assert first["status"] == "Completed" and again["status"] == "Completed"
    assert server.sendmail.call_count == 1


def test_skipped_delivery_counts_as_resolved() -> None:
    from app.utils.delivery_status import _RESOLVED

    assert "skipped" in _RESOLVED


def test_programs_have_hints_in_english_and_german() -> None:
    folder = Path(__file__).parent.parent / "frontend" / "translations"
    for locale in ("en", "de"):
        texts = json.loads((folder / f"{locale}.json").read_text(encoding="utf-8"))
        for program in receipt_inbox.PROGRAMS:
            assert texts[f"integrations.receipt_program_{program.key}"]
            assert program.help_url.startswith("https://")
            assert not program.recipient or valid_recipient(program.recipient)


def test_saving_refuses_an_unknown_program(owner_client) -> None:
    config = {"host": "93.184.216.34", "sender": "a@example.test", "recipient": "b@example.test", "receipt_inbox": True}
    body = {"direction": "DESTINATION", "integration_type": "EMAIL", "name": "Receipts"}
    client = owner_client("alice")
    answer = client.post("/api/integrations/", json={**body, "config": {**config, "receipt_program": "nope"}})
    assert answer.status_code == 400
    answer = client.post("/api/integrations/", json={**body, "config": {**config, "receipt_program": "sevdesk"}})
    assert answer.status_code == 201
    assert answer.json()["config"]["receipt_program"] == "sevdesk"


@pytest.mark.parametrize(("size", "sent"), [(9_990_000, True), (10_400_000, False)])
def test_ten_megabytes_are_the_limit_of_buchhaltungsbutler(db_session: Session, tmp_path, size, sent) -> None:
    program = next(p for p in receipt_inbox.PROGRAMS if p.key == "buchhaltungsbutler")
    record = _file(db_session, tmp_path)
    Path(record.local_filename).write_bytes(b"%PDF-1.4 " + b"x" * size)
    _item(db_session, record)
    inbox = _inbox(db_session, max_message_size_bytes=program.max_message_size_bytes)
    server = _smtp()
    if sent:
        _run(db_session, record, inbox, server)
    else:
        with pytest.raises(DestinationSizeLimitError):
            _run(db_session, record, inbox, server)
    assert server.sendmail.called is sent
