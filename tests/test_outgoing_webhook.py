"""Webhook as a destination: settings, template, signature, sending, waiting, Tribe webhooks, log and API (#1558)."""

from __future__ import annotations

import base64
import hashlib
import hmac
import importlib.util
import json
import threading
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session, sessionmaker

from app.models import (
    DocumentFact,
    DocumentRecipient,
    FileProcessingStep,
    FileRecord,
    IntegrationDirection,
    IntegrationType,
    OutgoingWebhookCall,
    SharedLink,
    Tenant,
    Tribe,
    TribeMembership,
    UserIntegration,
    UserProfile,
)
from app.services import outgoing_webhook as service
from app.tasks import outgoing_webhook as tasks
from app.utils import outgoing_webhook as hook
from app.utils.outgoing_webhook import PayloadError, WebhookConfigError

pytestmark = pytest.mark.usefixtures("public_hosts")

URL = "https://n8n.example.com/webhook/post"
API = "/api/integrations"
SECRET = "Bearer top-secret-value"  # noqa: S105 - made up


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


class Receiver:
    """Stands in for the network: records requests and answers with the given status."""

    def __init__(self) -> None:
        self.requests: list[dict[str, Any]] = []
        self.status = 200
        self.error: Exception | None = None

    def __call__(self, method, parts, address, body, headers, *, excerpt_bytes=0):
        self.requests.append(
            {"method": method, "url": parts.geturl(), "address": address, "body": body, "headers": headers}
        )
        if self.error:
            raise self.error
        return self.status, b"thanks"

    @property
    def payload(self) -> dict[str, Any]:
        return json.loads(self.requests[-1]["body"])


@pytest.fixture
def receiver(monkeypatch) -> Receiver:
    fake = Receiver()
    monkeypatch.setattr(service, "send_pinned_request", fake)
    monkeypatch.setattr(service, "resolve_allowed_address", lambda host, port: "93.184.216.34")
    return fake


@pytest.fixture
def db(db_session: Session, monkeypatch) -> Session:
    """One database for the test, the tasks and the services."""
    factory = sessionmaker(bind=db_session.get_bind(), autoflush=False)
    for module in (
        "app.database",
        "app.tasks.outgoing_webhook",
        "app.tasks.upload_to_user_integration",
        "app.tasks.send_to_all",
        "app.utils.logging",
    ):
        monkeypatch.setattr(f"{module}.SessionLocal", factory)
    monkeypatch.setattr("app.config.settings.public_base_url", "https://docs.example.com")
    if db_session.get(Tenant, "default") is None:
        db_session.add(Tenant(id="default", name="Default tenant"))
    db_session.add_all([Tribe(id=name, tenant_id="default", name=name) for name in ("fam", "other")])
    db_session.flush()
    for tribe, user, role in (("fam", "anna", "admin"), ("fam", "ben", "member"), ("other", "olga", "admin")):
        db_session.add(TribeMembership(tenant_id="default", tribe_id=tribe, user_id=user, role=role))
    db_session.commit()
    return db_session


def _file(db: Session, tmp_path: Path, owner: str = "anna", **values: Any) -> FileRecord:
    path = tmp_path / f"letter-{owner}.pdf"
    path.write_bytes(hook.SAMPLE_PDF)
    fields = {
        "protection_level": "B",
        "tribe_id": "fam",
        "is_private": False,
        "processed_file_path": str(path),
        "ocr_text": "Full text of the letter",
        "document_title": "Letter",
        "ai_metadata": json.dumps({"title": "Letter", "absender": "Energy Ltd", "tags": ["power"]}),
        **values,
    }
    record = FileRecord(
        filehash="h", original_filename="scan.pdf", local_filename=str(path), file_size=10, owner_id=owner,
        tenant_id="default", **fields,
    )  # fmt: skip
    db.add(record)
    db.commit()
    return record


def _webhook(db: Session, owner: str = "anna", **config: Any) -> UserIntegration:
    row = UserIntegration(
        owner_id=owner,
        direction=IntegrationDirection.DESTINATION,
        integration_type=IntegrationType.OUTGOING_WEBHOOK,
        name="My flow",
        config=json.dumps(hook.clean_config({"url": URL, **config})),
        credentials=json.dumps({"headers": {"Authorization": SECRET}, "signing_key": "whsec_key"}),
        is_active=True,
    )
    db.add(row)
    db.commit()
    return row


def _deliver(record: FileRecord, row: UserIntegration, **kwargs: Any) -> dict[str, Any]:
    cfg, credentials = json.loads(str(row.config)), json.loads(str(row.credentials))
    return service.deliver(
        str(record.processed_file_path), cfg, credentials, file_id=record.id, integration_id=row.id, **kwargs
    )


def _calls(db: Session) -> list[OutgoingWebhookCall]:
    db.expire_all()
    return db.query(OutgoingWebhookCall).order_by(OutgoingWebhookCall.id).all()


def _error(config: dict[str, Any]) -> str:
    with pytest.raises(WebhookConfigError) as caught:
        hook.clean_config({"url": URL, **config})
    return caught.value.key


# ---------------------------------------------------------------------------
# Settings
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("config", "key"),
    [
        ({"url": "ftp://example.com"}, "url"),
        ({"url": "https://"}, "url"),
        ({"url": "https://example.com/a b"}, "url"),
        ({"url": "https://example.com:99999/"}, "url"),
        ({"url": "https://user:pw@example.com/"}, "url_password"),
        ({"url": "https://127.0.0.1/"}, "url_private"),
        ({"url": "https://169.254.169.254/latest"}, "url_private"),
        ({"url": "http://example.com/"}, "url_https"),
        ({"method": "GET"}, "choice"),
        ({"event": "document.exploded"}, "choice"),
        ({"file_mode": "ftp"}, "choice"),
        ({"max_protection_level": "E"}, "choice"),
        ({"link_days": 0}, "link_days"),
        ({"link_days": True}, "link_days"),
        ({"link_days": 31}, "link_days"),
        ({"content_type": hook.CONTENT_FORM}, "form"),
        ({"content_type": hook.CONTENT_FORM, "template": "a=1", "file_mode": "multipart"}, "form"),
        ({"template": "{{ document.text | tojson }}"}, "needs_text"),
        ({"template": "{{ document['text'] | tojson }}"}, "needs_text"),
        ({"template": "{{ file.url | tojson }}"}, "needs_file"),
        ({"template": "{{ file.base64 | tojson }}", "file_mode": "link"}, "needs_file"),
        ({"template": '{"a": {{ document.title }}}'}, "template_json"),
        ({"template": "{{ document.titel | tojson }}"}, "template_fill"),
        ({"template": "{{ nonsense | default('x') | tojson }}"}, "template_fill"),
        ({"template": "{{ document.title"}, "template_syntax"),
        ({"template": "x" * 20_001}, "template_long"),
    ],
)
def test_settings_are_checked_on_saving(config, key):
    assert _error(config) == key


def test_private_host_may_be_permitted_by_the_operator(monkeypatch):
    monkeypatch.setattr("app.config.settings.integration_allowed_private_hosts", "10.0.0.5")
    assert hook.clean_config({"url": "http://10.0.0.5:5678/webhook"})["url"] == "http://10.0.0.5:5678/webhook"


def test_missing_list_items_and_open_conditions_are_no_mistake():
    template = '{"a": {{ document.tags[9] | tojson }}, "b": "{{ document.date if document.id }}"}'
    assert hook.clean_config({"url": URL, "template": template})["template"] == template


def test_a_webhook_always_has_a_level_limit():
    for raw in ({}, {"max_protection_level": None}, {"max_protection_level": ""}):
        assert hook.clean_config({"url": URL, **raw})["max_protection_level"] == "C"
    assert hook.clean_config({"url": URL, "max_protection_level": "D2"})["max_protection_level"] == "D2"


@pytest.mark.parametrize(
    "template",
    [
        "{{ document.__class__ }}",
        "{{ ''.__class__.__mro__ }}",
        "{{ document.items() }}",
        "{{ self }}",
        "{{ lipsum }}",
        "{{ 10 ** 10 }}",
        "{{ 'a' * 999999999 }}",
        "{{ 'a' ~ 'b' }}",
        "{{ range(10) }}",
        "{% set x = 1 %}{{ x }}",
        "{% macro m() %}{% endmacro %}",
        "{% include 'base.html' %}",
        "{% import 'base.html' as b %}",
        "{{ document.title | attr('x') }}",
        "{{ document.tags | map('upper') }}",
        "{% for a in document.tags %}{% for b in document.tags %}x{% endfor %}{% endfor %}",
        "{% for a in document.title %}x{% endfor %}",
        "{{ document.tags | join('x' ~ 'y') }}",
    ],
)
def test_template_cannot_do_more_than_fill_fields(template):
    assert _error({"template": template}).startswith("template_")
    context = hook.sample_context({})
    try:
        text = hook.render(template, context)
    except PayloadError:
        return
    assert "class" not in text and "object" not in text


def test_template_output_is_limited(monkeypatch):
    monkeypatch.setattr(hook, "MAX_BODY_CHARS", 1000)
    context = hook.sample_context({"include_text": True})
    context["document"]["text"] = "x" * 900
    with pytest.raises(PayloadError, match="too large"):
        hook.render("{% for t in document.tags %}{{ document.text }}{% endfor %}", context)


def test_template_escapes_quotes_and_line_breaks():
    text = hook.render(
        '{"t": {{ document.title | tojson }}, "s": {{ document.summary | tojson }}}', hook.sample_context({})
    )
    assert json.loads(text)["t"] == 'Invoice "January"'


@pytest.mark.parametrize("preset", hook.PRESETS, ids=lambda preset: preset["key"])
def test_every_example_can_be_saved_and_sent(preset):
    config = hook.clean_config({"url": URL, **preset["config"]})
    request = hook.build_request(config, {"signing_key": "k"}, hook.sample_context(config), hook.SAMPLE_PDF, test=True)
    assert request.headers["X-DocuElevate-Test"] == "true"
    assert request.body


def test_headers_keep_stored_values_and_refuse_dangerous_ones():
    stored = {"headers": {"Authorization": SECRET}, "signing_key": "whsec_old"}
    result = hook.clean_credentials({"headers": {"authorization": "", "X-Extra": "1"}, "signing_key": "mine"}, stored)
    assert result == {"headers": {"authorization": SECRET, "X-Extra": "1"}, "signing_key": "whsec_old"}
    for name, value in (
        ("Host", "x"), ("Content-Length", "1"), ("X-DocuElevate-Signature", "x"), ("a b", "x"),
        ("X-A", "a\r\nX-B: c"), ("X-A", ""), ("X-A", "ä"),
    ):  # fmt: skip
        with pytest.raises(WebhookConfigError):
            hook.clean_headers({name: value})
    with pytest.raises(WebhookConfigError):
        hook.clean_headers({f"X-{n}": "1" for n in range(21)})


# ---------------------------------------------------------------------------
# Signature
# ---------------------------------------------------------------------------


def test_signature_covers_time_and_body_and_both_keys_during_a_change():
    def expected(key: str, stamp: str) -> str:
        return hmac.new(key.encode(), f"{stamp}.body".encode(), hashlib.sha256).hexdigest()

    now = datetime(2026, 1, 1, tzinfo=timezone.utc)
    stamp = str(int(now.timestamp()))
    assert hook.sign(b"body", {"signing_key": "a"}, now.timestamp()) == f"t={stamp},v1={expected('a', stamp)}"

    changed = hook.rotate_signing_key({"headers": {"X": "1"}, "signing_key": "a"}, now)
    assert changed["headers"] == {"X": "1"} and changed["signing_key"].startswith("whsec_")
    both = hook.sign(b"body", changed, now.timestamp())
    assert both.split(",")[1:] == [f"v1={expected(key, stamp)}" for key in (changed["signing_key"], "a")]
    later = (now + timedelta(hours=25)).timestamp()
    assert hook.sign(b"body", changed, later).count("v1=") == 1


# ---------------------------------------------------------------------------
# One delivery
# ---------------------------------------------------------------------------


def test_delivery_sends_all_fields_signed_and_logs_without_content(db, tmp_path, receiver):
    record = _file(db, tmp_path)
    db.add(UserProfile(user_id="ben", display_name="Ben Example"))
    db.add(DocumentRecipient(file_id=record.id, user_id="ben", tribe_id="fam", reason="manual"))
    db.add(DocumentFact(file_id=record.id, owner_id="anna", kind="payment_due", label="Pay", status="open"))
    db.commit()
    row = _webhook(db)
    _deliver(record, row)

    sent = receiver.requests[0]
    assert (sent["method"], sent["url"], sent["address"]) == ("POST", URL, "93.184.216.34")
    assert sent["headers"]["Authorization"] == SECRET
    assert sent["headers"]["X-DocuElevate-Event-Id"] == f"evt_{row.id}_{record.id}_processed"
    stamp, signature = (part.split("=", 1)[1] for part in sent["headers"]["X-DocuElevate-Signature"].split(","))
    assert signature == hmac.new(b"whsec_key", stamp.encode() + b"." + sent["body"], hashlib.sha256).hexdigest()

    data = receiver.payload
    assert data["version"] == "1.0"
    assert data["document"]["protection_level"] == "B"
    assert data["document"]["sender"] == "Energy Ltd"
    assert data["document"]["persons"] == ["Ben Example"]
    assert data["document"]["text"] is None
    assert data["deadlines"][0]["kind"] == "payment_due"
    assert data["file"]["url"] is None and data["file"]["base64"] is None

    (call,) = _calls(db)
    assert (call.status, call.response_status, call.attempt, call.is_test) == ("delivered", 200, 1, False)
    stored = " ".join(str(getattr(call, column.name)) for column in call.__table__.columns)
    assert SECRET not in stored and "Letter" not in stored


@pytest.mark.parametrize(
    ("limit", "level", "allowed"),
    [("C", "C", True), ("C", "D1", False), ("C", None, False), ("D1", "D1", True), ("D1", "D2", False),
     ("D2", None, True), ("D2", "E", False)],
)  # fmt: skip
def test_levels_are_checked_again_right_before_sending(db, tmp_path, receiver, limit, level, allowed):
    record = _file(db, tmp_path, protection_level=level)
    row = _webhook(db, max_protection_level=limit)
    if allowed:
        _deliver(record, row)
    else:
        with pytest.raises(PayloadError):
            _deliver(record, row)
    assert len(receiver.requests) == int(allowed)


def test_a_config_without_limit_is_treated_as_c(db, tmp_path, receiver):
    row = _webhook(db)
    row.config = json.dumps({**json.loads(str(row.config)), "max_protection_level": None})
    db.commit()
    with pytest.raises(PayloadError):
        _deliver(_file(db, tmp_path, protection_level="D1"), row)
    assert receiver.requests == []


def test_file_and_text_go_along_when_released(db, tmp_path, receiver):
    record = _file(db, tmp_path)
    _deliver(record, _webhook(db, file_mode="base64", include_text=True))
    assert base64.b64decode(receiver.payload["file"]["base64"]) == hook.SAMPLE_PDF
    assert receiver.payload["document"]["text"] == "Full text of the letter"

    _deliver(record, _webhook(db, file_mode="multipart"))
    body = receiver.requests[-1]["body"]
    assert receiver.requests[-1]["headers"]["Content-Type"].startswith("multipart/form-data; boundary=")
    assert b'name="payload"' in body and hook.SAMPLE_PDF in body


def test_a_large_file_is_not_put_into_a_request(db, tmp_path, receiver, monkeypatch):
    monkeypatch.setattr(service, "MAX_FILE_BYTES", 5)
    with pytest.raises(PayloadError):
        _deliver(_file(db, tmp_path), _webhook(db, file_mode="base64"))
    assert _calls(db)[0].status == "given_up"


def test_link_ends_is_reused_and_belongs_to_the_owner(db, tmp_path, receiver):
    record = _file(db, tmp_path)
    row = _webhook(db, file_mode="link", link_days=3)
    _deliver(record, row)
    _deliver(record, row)
    (link,) = db.query(SharedLink).all()
    assert receiver.payload["file"]["url"] == f"https://docs.example.com/api/share/{link.token}/download"
    assert link.owner_id == "anna" and link.label == "Webhook: My flow"
    left = link.expires_at.replace(tzinfo=timezone.utc) - datetime.now(timezone.utc)
    assert timedelta(days=2, hours=23) < left <= timedelta(days=3)


def test_a_copy_of_somebody_elses_document_says_nothing_about_others(db, tmp_path, receiver):
    record = _file(db, tmp_path, owner="anna")
    db.add(UserProfile(user_id="ben", display_name="Ben Example"))
    db.add(DocumentRecipient(file_id=record.id, user_id="ben", tribe_id="fam", reason="manual"))
    db.commit()
    _deliver(record, _webhook(db, owner="ben", file_mode="link"))
    data = receiver.payload
    assert data["document"]["persons"] == [] and data["deadlines"] == [] and data["file"]["url"] is None
    assert db.query(SharedLink).count() == 0


def test_refused_and_unreachable_calls_are_logged_without_secrets(db, tmp_path, receiver):
    record, row = _file(db, tmp_path), _webhook(db)
    receiver.status = 500
    with pytest.raises(service.WebhookCallError) as caught:
        _deliver(record, row)
    assert caught.value.response.status_code == 500
    receiver.error = OSError(f"could not send {SECRET}")
    with pytest.raises(service.WebhookCallError) as caught:
        _deliver(record, row, attempt=4, last=True)
    assert caught.value.response.status_code == 503 and SECRET not in str(caught.value)
    first, second = _calls(db)
    assert (first.status, first.response_status) == ("failed", 500)
    assert (second.status, second.response_status, second.attempt) == ("given_up", None, 4)
    assert SECRET not in second.error


def test_address_is_checked_when_connecting(monkeypatch):
    def resolve(address: str):
        monkeypatch.setattr("app.utils.network.socket.getaddrinfo", lambda *a, **k: [(2, 1, 6, "", (address, 443))])

    sender = MagicMock(return_value=(200, b""))
    monkeypatch.setattr(service, "send_pinned_request", sender)
    request = hook.WebhookRequest("POST", URL, {}, b"{}", "d")
    for private in ("127.0.0.1", "10.0.0.1", "169.254.169.254", "::1", "::ffff:10.0.0.1", "100.64.0.1"):
        resolve(private)
        with pytest.raises(service.WebhookCallError):
            service.send_request(request)
    sender.assert_not_called()
    resolve("93.184.216.34")
    assert service.send_request(request) == (200, "")
    assert sender.call_args.args[2] == "93.184.216.34"


def test_redirects_are_not_followed(receiver):
    receiver.status = 302
    with pytest.raises(service.WebhookCallError):
        service.send_request(hook.WebhookRequest("POST", URL, {}, b"{}", "d"))
    assert len(receiver.requests) == 1


def test_a_real_server_gets_the_document_and_can_check_it(db, tmp_path, monkeypatch):
    """Nothing is replaced here: a server on this computer receives the call."""
    seen: list[tuple[str, Any, bytes]] = []

    class Handler(BaseHTTPRequestHandler):
        def do_PUT(self) -> None:  # noqa: N802 - name given by the base class
            seen.append((self.path, self.headers, self.rfile.read(int(self.headers["Content-Length"]))))
            self.send_response(202)
            self.end_headers()

        def log_message(self, *args: Any) -> None:
            """Keep the test output quiet."""

    server = HTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.handle_request, daemon=True)
    thread.start()
    try:
        url = f"http://127.0.0.1:{server.server_port}/hook?a=1"
        monkeypatch.setattr("app.config.settings.integration_allowed_private_hosts", "127.0.0.1")
        _deliver(_file(db, tmp_path), _webhook(db, url=url, method="PUT", file_mode="multipart"))
    finally:
        thread.join(timeout=5)
        server.server_close()
    ((path, headers, body),) = seen
    assert path == "/hook?a=1" and headers["Authorization"] == SECRET and hook.SAMPLE_PDF in body
    stamp, signature = (part.split("=", 1)[1] for part in headers["X-DocuElevate-Signature"].split(","))
    assert signature == hmac.new(b"whsec_key", stamp.encode() + b"." + body, hashlib.sha256).hexdigest()
    assert _calls(db)[0].response_status == 202


# ---------------------------------------------------------------------------
# Through the normal upload task
# ---------------------------------------------------------------------------


def _upload(record: FileRecord, row: UserIntegration) -> dict[str, Any]:
    from app.tasks.upload_to_user_integration import upload_to_user_integration

    return upload_to_user_integration.apply(args=[str(record.processed_file_path), row.id, record.id], throw=True).get()


def test_personal_webhook_runs_through_the_upload_task(db, tmp_path, receiver):
    record, row = _file(db, tmp_path), _webhook(db)
    assert _upload(record, row)["status"] == "Completed"
    step = db.query(FileProcessingStep).filter_by(step_name=f"upload_to_user_integration_{row.id}").one()
    assert step.status == "success"


def test_upload_task_skips_a_document_above_the_level(db, tmp_path, receiver):
    record, row = _file(db, tmp_path, protection_level="D1"), _webhook(db)
    assert _upload(record, row)["status"] == "Skipped"
    assert receiver.requests == []


def test_upload_task_refuses_a_tribe_webhook(db, tmp_path, receiver):
    record, row = _file(db, tmp_path), _webhook(db, scope="tribe", tribe_id="fam")
    with pytest.raises(PayloadError):
        _upload(record, row)
    assert receiver.requests == []


# ---------------------------------------------------------------------------
# document.distributed
# ---------------------------------------------------------------------------


def _step(db: Session, record: FileRecord, name: str, status: str, age: int = 0, **values: Any) -> FileProcessingStep:
    moment = datetime.now(timezone.utc) - timedelta(seconds=age)
    done = moment if status in ("success", "failure", "skipped") else None
    step = FileProcessingStep(
        file_id=record.id, step_name=name, status=status, started_at=moment, completed_at=done, **values
    )
    db.add(step)
    db.commit()
    return step


@pytest.fixture
def queued(monkeypatch) -> dict[str, MagicMock]:
    """Catch what is queued instead of running it."""
    from app.tasks.upload_to_user_integration import upload_to_user_integration

    upload, tribe = MagicMock(), MagicMock()
    monkeypatch.setattr(upload_to_user_integration, "delay", upload)
    monkeypatch.setattr(tasks.send_tribe_webhook, "delay", tribe)
    return {"upload": upload, "tribe": tribe}


@pytest.mark.parametrize(
    ("status", "age", "sent", "reported"),
    [
        ("in_progress", 5, 0, None),
        ("success", 5, 1, "delivered"),
        ("skipped", 5, 1, "skipped"),
        ("failure", 5, 0, None),  # an automatic attempt may still come
        ("failure", 7200, 1, "failed"),
    ],
)
def test_distributed_waits_for_the_other_destinations(db, tmp_path, receiver, queued, status, age, sent, reported):
    record = _file(db, tmp_path)
    dropbox = UserIntegration(
        owner_id="anna", direction="DESTINATION", integration_type="DROPBOX", name="Archive", config="{}"
    )
    db.add(dropbox)
    row = _webhook(db, event="document.distributed")
    _step(db, record, "send_to_user_destinations", "success", 90)
    _step(db, record, f"upload_to_user_integration_{dropbox.id}", status, age)
    name = f"upload_to_user_integration_{row.id}"
    service.mark_waiting(db, record.id, name)
    waiting = db.query(FileProcessingStep).filter_by(step_name=name).one()

    assert tasks.send_waiting_webhooks()["sent"] == 0  # the dispatcher may still add destinations
    db.expire_all()
    waiting.started_at = datetime.now(timezone.utc) - timedelta(seconds=100)
    db.commit()
    assert tasks.send_waiting_webhooks()["sent"] == sent
    assert queued["upload"].call_count == sent
    assert tasks.send_waiting_webhooks()["sent"] == 0  # once only
    if reported:
        _deliver(record, row)
        assert receiver.payload["event"] == "document.distributed"
        assert receiver.payload["destinations"] == [{"name": "Archive", "type": "DROPBOX", "status": reported}]


def test_distributed_gives_up_waiting_after_a_day(db, tmp_path, queued):
    record, row = _file(db, tmp_path), _webhook(db, event="document.distributed")
    _step(db, record, "send_to_user_destinations", "in_progress")
    _step(
        db, record, f"upload_to_user_integration_{row.id}", "pending", 25 * 3600, error_message=service.WAITING_MARKER
    )
    assert tasks.send_waiting_webhooks()["sent"] == 1


def test_switched_off_webhook_leaves_the_queue(db, tmp_path, queued):
    record, row = _file(db, tmp_path), _webhook(db, event="document.distributed")
    _step(db, record, f"upload_to_user_integration_{row.id}", "pending", 100, error_message=service.WAITING_MARKER)
    row.is_active = False
    db.commit()
    assert tasks.send_waiting_webhooks() == {"sent": 0, "waiting": 0, "dropped": 1}
    queued["upload"].assert_not_called()


def test_dispatcher_queues_one_kind_and_lets_the_other_wait(db, tmp_path, queued):
    from app.tasks.send_to_all import send_to_user_destinations

    record = _file(db, tmp_path)
    now, later = _webhook(db), _webhook(db, event="document.distributed")
    _webhook(db, scope="tribe", tribe_id="fam")
    send_to_user_destinations.apply(args=[str(record.processed_file_path), "anna", record.id], throw=True)
    assert [call.args[1] for call in queued["upload"].call_args_list] == [now.id]
    step = db.query(FileProcessingStep).filter_by(step_name=f"upload_to_user_integration_{later.id}").one()
    assert (step.status, step.error_message) == ("pending", service.WAITING_MARKER)


# ---------------------------------------------------------------------------
# Webhook of a Tribe
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("values", "sent"),
    [
        ({}, 1),
        ({"tribe_id": "other"}, 0),
        ({"tribe_id": None}, 0),
        ({"is_private": True}, 0),
        ({"assignment_pending": True}, 0),
        ({"protection_level": "D1"}, 0),
        ({"protection_level": None}, 0),
    ],
)
def test_tribe_webhook_gets_only_shared_documents_of_its_tribe(db, tmp_path, receiver, queued, values, sent):
    record = _file(db, tmp_path, owner="ben", **values)
    row = _webhook(db, scope="tribe", tribe_id="fam")
    assert service.queue_tribe_webhooks(record.id) == sent
    assert queued["tribe"].call_count == sent
    # The worker decides again, whatever was queued.
    tasks.send_tribe_webhook.apply(args=[row.id, record.id], throw=True)
    assert len(receiver.requests) == sent
    if sent:
        step = db.query(FileProcessingStep).filter_by(step_name=f"tribe_webhook_{row.id}").one()
        assert step.status == "success"


def test_tribe_webhook_is_called_once_the_document_has_its_people(db, tmp_path, queued):
    from app.api.tribe_inbox import _deliver_now

    record, row = _file(db, tmp_path, owner="ben"), _webhook(db, scope="tribe", tribe_id="fam")
    _deliver_now(record, [])
    queued["tribe"].assert_called_once_with(row.id, record.id)


def test_tribe_webhook_stops_when_its_owner_is_no_longer_admin(db, tmp_path, receiver, queued):
    record = _file(db, tmp_path, owner="ben")
    row = _webhook(db, scope="tribe", tribe_id="fam")
    db.query(TribeMembership).filter_by(user_id="anna").update({"role": "member"})
    db.commit()
    assert service.queue_tribe_webhooks(record.id) == 0
    assert tasks.send_tribe_webhook.apply(args=[row.id, record.id], throw=True).get()["reason"] == "no_admin"
    assert receiver.requests == []


def test_tribe_webhook_hides_the_names_of_the_members_destinations(db, tmp_path, receiver):
    record = _file(db, tmp_path, owner="ben")
    dropbox = UserIntegration(
        owner_id="ben", direction="DESTINATION", integration_type="DROPBOX", name="Bens Geheimnis", config="{}"
    )
    db.add(dropbox)
    db.commit()
    _step(db, record, f"upload_to_user_integration_{dropbox.id}", "success")
    _deliver(record, _webhook(db, scope="tribe", tribe_id="fam"))
    assert receiver.payload["destinations"] == [{"name": None, "type": "DROPBOX", "status": "delivered"}]


def test_members_see_the_webhook_of_their_tribe(db):
    _webhook(db, scope="tribe", tribe_id="fam")
    _webhook(db)
    notes = service.tribe_webhook_notes(db, ["fam", "other"])
    assert notes == {
        "fam": [{"name": "My flow", "host": "n8n.example.com", "max_protection_level": "C"}],
        "other": [],
    }


# ---------------------------------------------------------------------------
# API
# ---------------------------------------------------------------------------


@pytest.fixture
def act_as(client: TestClient, monkeypatch):
    """Sign in as somebody for the integration endpoints."""
    from app.api.integrations import _get_owner_id
    from app.main import app

    def switch(user: str) -> TestClient:
        app.dependency_overrides[_get_owner_id] = lambda: user
        return client

    yield switch
    app.dependency_overrides.pop(_get_owner_id, None)


def _body(**config: Any) -> dict[str, Any]:
    return {
        "direction": "DESTINATION",
        "integration_type": "OUTGOING_WEBHOOK",
        "name": "My flow",
        "config": {"url": URL, **config},
        "credentials": {"headers": {"Authorization": SECRET}},
    }


@pytest.fixture
def unlimited(monkeypatch):
    monkeypatch.setattr("app.api.integrations.has_unlimited_destinations", lambda *a, **k: True)


@pytest.mark.usefixtures("unlimited")
class TestApi:
    """Create, change, test, log and resend, always with a second person."""

    def test_secrets_are_shown_once_or_never(self, db, act_as):
        anna = act_as("anna")
        created = anna.post(f"{API}/", json=_body())
        assert created.status_code == 201, created.text
        data = created.json()
        assert data["signing_key"].startswith("whsec_")
        assert data["config"]["header_names"] == ["Authorization"]
        assert data["config"]["max_protection_level"] == "C"
        assert SECRET not in created.text
        listed = anna.get(f"{API}/").text
        assert SECRET not in listed and data["signing_key"] not in listed
        stored = db.query(UserIntegration).one().credentials
        assert SECRET not in stored and data["signing_key"] not in stored

    def test_changes_keep_the_secrets(self, db, act_as):
        anna = act_as("anna")
        data = anna.post(f"{API}/", json=_body()).json()
        change = {"config": {**data["config"], "method": "PUT"}, "credentials": {"headers": {"Authorization": ""}}}
        assert anna.put(f"{API}/{data['id']}", json=change).status_code == 200
        assert anna.put(f"{API}/{data['id']}", json={"credentials": {}}).status_code == 200
        db.expire_all()
        row = db.query(UserIntegration).one()
        assert service.credentials_of(row) == {
            "headers": {"Authorization": SECRET},
            "signing_key": data["signing_key"],
        }
        assert json.loads(row.config)["method"] == "PUT"

    def test_errors_are_readable(self, db, act_as):
        anna = act_as("anna")
        answer = anna.post(f"{API}/", json=_body(url="http://example.com"), headers={"Accept-Language": "de"})
        assert answer.status_code == 400 and "https://" in answer.json()["detail"]
        assert anna.post(f"{API}/", json={**_body(), "direction": "SOURCE"}).status_code == 400
        assert anna.post(f"{API}/", json=_body(template="{{ 1 + 1 }}")).status_code == 400

    def test_only_an_admin_binds_a_webhook_to_their_tribe(self, db, act_as):
        body = _body(scope="tribe", tribe_id="fam")
        assert act_as("ben").post(f"{API}/", json=body).status_code == 403
        assert act_as("olga").post(f"{API}/", json=body).status_code == 403
        assert act_as("anna").post(f"{API}/", json=body).status_code == 201
        assert act_as("anna").post(f"{API}/", json=_body(scope="tribe", tribe_id="other")).status_code == 403

    def test_a_personal_webhook_cannot_be_moved_to_a_foreign_tribe(self, db, act_as):
        ben = act_as("ben")
        data = ben.post(f"{API}/", json=_body()).json()
        change = {"config": {**data["config"], "scope": "tribe", "tribe_id": "fam"}}
        assert ben.put(f"{API}/{data['id']}", json=change).status_code == 403

    def test_test_button_sends_the_sample(self, db, act_as, receiver):
        anna = act_as("anna")
        data = anna.post(f"{API}/", json=_body()).json()
        saved = anna.post(f"{API}/{data['id']}/test").json()
        assert saved["success"] is True
        assert receiver.payload["document"]["title"] == 'Invoice "January"'
        assert receiver.requests[0]["headers"]["X-DocuElevate-Test"] == "true"
        assert _calls(db)[0].is_test is True

        receiver.status = 401
        form = {
            "integration_type": "OUTGOING_WEBHOOK",
            "integration_id": data["id"],
            "config": data["config"],
            "credentials": {"headers": {"Authorization": ""}},
        }
        refused = anna.post(f"{API}/test", json=form).json()
        assert refused["success"] is False and "401" in refused["message"]
        assert receiver.requests[-1]["headers"]["Authorization"] == SECRET

    def test_stored_headers_never_go_to_a_new_address(self, db, act_as, receiver):
        anna = act_as("anna")
        data = anna.post(f"{API}/", json=_body()).json()
        form = {
            "integration_type": "OUTGOING_WEBHOOK",
            "integration_id": data["id"],
            "config": {**data["config"], "url": "https://evil.example.net/"},
            "credentials": {"headers": {"Authorization": ""}},
        }
        assert anna.post(f"{API}/test", json=form).json()["code"] == "save_first"
        assert act_as("ben").post(f"{API}/test", json={**form, "config": data["config"]}).status_code == 404
        assert receiver.requests == []

    def test_presets_and_preview(self, db, act_as):
        anna = act_as("anna")
        presets = anna.get(f"{API}/webhook/presets").json()
        assert [preset["key"] for preset in presets] == ["json", "n8n", "postmark", "sendgrid", "twilio"]
        assert not any(preset["label"].startswith("outgoing_webhook.") for preset in presets)
        shown = anna.post(f"{API}/webhook/preview", json={"config": {"url": URL, "file_mode": "multipart"}}).json()
        assert shown["with_file"] is True and json.loads(shown["body"])["document"]["type"] == "Invoice"

    def test_log_and_resend(self, db, act_as, tmp_path, receiver, queued):
        good, bad = _file(db, tmp_path), _file(db, tmp_path)
        row = _webhook(db)
        _deliver(good, row)
        receiver.status = 500
        with pytest.raises(service.WebhookCallError):
            _deliver(bad, row, last=True)
        anna = act_as("anna")
        calls = anna.get(f"{API}/{row.id}/calls").json()
        assert [call["status"] for call in calls] == ["given_up", "delivered"]

        url = f"{API}/{row.id}/resend"
        assert anna.post(url, json={}).json() == {"documents": 2, "queued": 0, "slice": 500, "dry_run": True}
        queued["upload"].assert_not_called()
        assert anna.post(url, json={"only_failed": True, "apply": True}).json()["queued"] == 1
        assert queued["upload"].call_args.args[1:] == (row.id, bad.id)
        assert anna.post(url, json={"hours": 169}).status_code == 422

        db.query(OutgoingWebhookCall).update({"created_at": datetime.now(timezone.utc) - timedelta(hours=30)})
        db.commit()
        assert anna.post(url, json={}).json()["documents"] == 0

    def test_new_signing_key(self, db, act_as):
        row = _webhook(db)
        answer = act_as("anna").post(f"{API}/{row.id}/signing-key").json()
        assert answer["overlap_hours"] == 24 and answer["signing_key"] != "whsec_key"
        db.expire_all()
        stored = service.credentials_of(row)
        assert stored["signing_key"] == answer["signing_key"] and stored["previous_signing_key"] == "whsec_key"
        assert stored["headers"] == {"Authorization": SECRET}

    @pytest.mark.parametrize(
        ("method", "path"),
        [("get", "calls"), ("post", "resend"), ("post", "signing-key"), ("post", "test")],
    )
    @pytest.mark.parametrize("stranger", ["ben", "olga"])
    def test_nobody_else_reaches_a_webhook(self, db, act_as, method, path, stranger):
        row = _webhook(db, scope="tribe", tribe_id="fam")
        other = act_as(stranger)
        kwargs = {"json": {"apply": True}} if path == "resend" else {}
        assert getattr(other, method)(f"{API}/{row.id}/{path}", **kwargs).status_code == 404

    def test_integrations_page_has_the_form(self, client):
        page = client.get("/integrations").text
        assert "/static/js/outgoing-webhook.js" in page
        assert 'id="webhook-template"' in page and "outgoing_webhook." not in page.replace("outgoing-webhook.js", "")


# ---------------------------------------------------------------------------
# Housekeeping
# ---------------------------------------------------------------------------


def test_old_log_lines_are_removed(db, tmp_path, receiver):
    record, row = _file(db, tmp_path), _webhook(db)
    _deliver(record, row)
    _deliver(record, row)
    _calls(db)[0].created_at = datetime.now(timezone.utc) - timedelta(days=91)
    db.commit()
    assert tasks.purge_webhook_calls() == 1
    assert len(_calls(db)) == 1


def test_migration_up_and_down():
    path = Path(__file__).parents[1] / "migrations" / "versions" / "167_outgoing_webhook_calls.py"
    spec = importlib.util.spec_from_file_location("outgoing_webhook_calls", path)
    assert spec and spec.loader
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    engine = sa.create_engine("sqlite://")
    with engine.begin() as connection:
        connection.execute(sa.text("CREATE TABLE files (id INTEGER PRIMARY KEY)"))
        connection.execute(sa.text("CREATE TABLE user_integrations (id INTEGER PRIMARY KEY)"))
        with Operations.context(MigrationContext.configure(connection)):
            migration.upgrade()
            migration.upgrade()  # a second run changes nothing
            columns = {c["name"] for c in sa.inspect(connection).get_columns("outgoing_webhook_calls")}
            assert columns == {c.name for c in OutgoingWebhookCall.__table__.columns}
            migration.downgrade()
        assert "outgoing_webhook_calls" not in sa.inspect(connection).get_table_names()
    engine.dispose()
