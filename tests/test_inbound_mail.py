"""Own mail addresses and mails from a provider (#1557)."""

from __future__ import annotations

import base64
import json
import os
import shutil
import subprocess
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.config import settings
from app.models import (
    AttentionItem,
    DocumentIntake,
    FileRecord,
    InboundAddress,
    InboundCopyTarget,
    InboundMail,
    InboundMailFile,
    MailStamp,
    RetiredInboundName,
    Tenant,
    Tribe,
    TribeMembership,
    TribeSubscription,
    UserIntegration,
)
from app.services import inbound_addresses as addresses
from app.services import inbound_mail
from app.utils.subscription import seed_default_plans
from app.utils.tribe_scope import ensure_personal_scope

pytestmark = pytest.mark.integration

SECRET = "correct-horse-battery"  # noqa: S105 - test value
ALEX, BO = "alex@example.com", "bo@example.com"
PDF = b"%PDF-1.4\n1 0 obj<<>>endobj\ntrailer<<>>\n%%EOF\n"


@pytest.fixture
def enabled(db_session: Session, monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    """The feature is on, tasks run at once and the document pipeline is a stub."""
    monkeypatch.setattr(settings, "inbound_mail_secret", SECRET)
    monkeypatch.setattr(settings, "inbound_mail_address_pattern", "{name}@inbox.example.org")
    monkeypatch.setattr(settings, "multi_user_enabled", True)
    monkeypatch.setattr(settings, "workdir", str(tmp_path))
    monkeypatch.setattr(settings, "workdir_min_free_mb", 0)
    if db_session.get(Tenant, "default") is None:
        db_session.add(Tenant(id="default", name="Default"))
        db_session.flush()
    for user in (ALEX, BO):
        ensure_personal_scope(db_session, user)
    db_session.commit()

    from app import database

    monkeypatch.setattr("app.tasks.imap_intake.SessionLocal", database.SessionLocal)

    class Done:
        result = {"status": "ok"}

    def intake(intake_id: int) -> None:
        from app.tasks.imap_intake import process_imap_intake

        process_imap_intake.run(intake_id)

    with (
        patch("app.tasks.imap_intake.process_document.apply", return_value=Done()),
        patch("app.tasks.imap_intake._dispatch_intake", side_effect=intake),
        patch("app.services.inbound_mail.enqueue", side_effect=_process),
    ):
        yield tmp_path


def _process(mail_id: int) -> str:
    from app.database import SessionLocal

    with SessionLocal() as db:
        return inbound_mail.process(db, mail_id)


def _address(db: Session, owner: str = ALEX, name: str = "alex", **kwargs) -> InboundAddress:
    options = {"with_secret": False, "tribe_id": None, "senders": [owner], **kwargs}
    return addresses.create(db, owner, name, **options)


def _mail(sender: str = ALEX, message_id: str = "<1@example.com>", pdf: bytes | None = PDF, **headers) -> bytes:
    message = EmailMessage()
    message["From"] = sender
    message["To"] = "alex@inbox.example.org"
    message["Subject"] = "Rechnung"
    message["Message-ID"] = message_id
    for name, value in headers.items():
        message[name.replace("_", "-")] = value
    message.set_content("Hallo")
    if pdf is not None:
        message.add_attachment(pdf, maintype="application", subtype="pdf", filename="rechnung.pdf")
        message.set_boundary("part")  # the same mail has the same bytes
    return message.as_bytes()


def _postmark(raw: bytes | None = None, to: str = "alex@inbox.example.org", **fields) -> dict:
    data = {"OriginalRecipient": to, "MessageID": "pm-1", "Headers": [], **fields}
    if raw is not None:
        data["RawEmail"] = raw.decode()
    return data


def _send(client: TestClient, payload: dict, password: str | None = SECRET):
    return client.post(
        "/api/inbound/mail/postmark", json=payload, auth=("postmark", password) if password is not None else None
    )


def _as(monkeypatch: pytest.MonkeyPatch, user: str) -> None:
    person = {"sub": user, "email": user}
    monkeypatch.setattr("app.auth.get_current_user", lambda request: person)
    monkeypatch.setattr("app.api.inbound_mail.get_current_user", lambda request: person)


# ---------------------------------------------------------------------------
# The public endpoint
# ---------------------------------------------------------------------------


def test_signed_mail_creates_one_document_even_when_sent_twice(client, db_session, enabled):
    address = _address(db_session)
    first = _send(client, _postmark(_mail()))
    assert (first.status_code, first.json()) == (200, {"status": "accepted", "mails": 1})
    assert _send(client, _postmark(_mail(), MessageID="pm-2")).json() == {"status": "ignored", "mails": 0}

    db_session.expire_all()
    record = db_session.query(FileRecord).one()
    assert record.owner_id == ALEX
    assert record.original_filename == "rechnung.pdf"
    assert record.source_integration_id == address.integration_id
    mail = db_session.query(InboundMail).one()
    assert mail.state == "done"
    assert Path(mail.raw_path).read_bytes() == _mail()
    assert db_session.query(InboundMailFile).one().file_id == record.id


@pytest.mark.parametrize("password", [None, "", "wrong"])
def test_missing_or_wrong_secret_creates_nothing(client, db_session, enabled, password):
    _address(db_session)
    assert _send(client, _postmark(_mail()), password).status_code == 401
    assert client.post("/api/inbound/mail/raw", content=_mail()).status_code == 401
    assert db_session.query(InboundMail).count() == 0
    assert not (enabled / "inbound-mail").exists()


@pytest.mark.parametrize("secret", [None, "", "too-short"])
def test_without_a_usable_secret_the_endpoint_is_closed(client, db_session, enabled, monkeypatch, secret):
    _address(db_session)
    monkeypatch.setattr(settings, "inbound_mail_secret", secret)
    assert _send(client, _postmark(_mail()), secret or "").status_code == 503
    assert db_session.query(InboundMail).count() == 0


def test_unknown_provider_recipient_and_body(client, db_session, enabled):
    _address(db_session)
    assert client.post("/api/inbound/mail/other", content=b"x", auth=("x", SECRET)).status_code == 404
    assert _send(client, _postmark(_mail(), to="nobody@inbox.example.org")).json()["status"] == "ignored"
    assert _send(client, _postmark(_mail(), to="alex@elsewhere.example")).json()["status"] == "ignored"
    for body in (b"not json", b"[]", b"{}"):
        assert client.post("/api/inbound/mail/postmark", content=body, auth=("x", SECRET)).status_code == 400
    assert db_session.query(InboundMail).count() == 0


def test_mail_without_raw_content_is_rebuilt(client, db_session, enabled):
    _address(db_session)
    payload = _postmark(
        From=f"Alex <{ALEX}>",
        Subject="Brief\r\nBcc: x@example.com",
        TextBody="Hallo",
        Headers=[{"Name": "Message-ID", "Value": "<2@example.com>"}],
        Attachments=[
            {"Name": "../../brief.pdf", "ContentType": "application/pdf", "Content": base64.b64encode(PDF).decode()}
        ],
    )
    assert _send(client, payload).json()["mails"] == 1
    db_session.expire_all()
    assert db_session.query(FileRecord).one().original_filename == "brief.pdf"
    assert b"\nBcc:" not in Path(db_session.query(InboundMail).one().raw_path).read_bytes()
    payload["Attachments"][0]["Content"] = "%%%"
    assert _send(client, payload).status_code == 400


def test_raw_adapter(client, db_session, enabled):
    _address(db_session)
    headers = {"X-Inbound-Secret": SECRET}
    assert client.post("/api/inbound/mail/raw", content=_mail(), headers=headers).json()["mails"] == 1
    other = _mail(message_id="<9@example.com>")
    url = "/api/inbound/mail/raw?recipient=unknown@inbox.example.org"
    assert client.post(url, content=other, headers=headers).json()["mails"] == 0
    assert client.post("/api/inbound/mail/raw", content=b"", headers=headers).status_code == 400


CLOUDFLARE = "/api/inbound/mail/cloudflare?recipient=alex@inbox.example.org"


def _from_cloudflare(client: TestClient, *results: str, secret: str = SECRET, message_id: str = "<1@example.com>"):
    fields = "".join(f"Authentication-Results: {value}\r\n" for value in results)
    body = fields.encode() + _mail(message_id=message_id)
    return client.post(CLOUDFLARE, content=body, headers={"X-Inbound-Secret": secret})


def test_cloudflare_mail_creates_one_document_even_when_sent_twice(client, db_session, enabled, monkeypatch):
    _address(db_session)
    passed = "mx.cloudflare.net; spf=pass smtp.mailfrom=example.com; dkim=pass; dmarc=pass"
    assert _from_cloudflare(client, passed, secret="wrong").status_code == 401
    assert _from_cloudflare(client, passed).json()["mails"] == 1
    assert _from_cloudflare(client, passed).json()["mails"] == 0
    db_session.expire_all()
    assert db_session.query(FileRecord).count() == 1
    mail = db_session.query(InboundMail).one()
    assert (mail.provider, mail.state) == ("cloudflare", "done")
    monkeypatch.setattr(settings, "inbound_mail_secret", None)
    assert _from_cloudflare(client, passed, message_id="<2@x>").status_code == 503


@pytest.mark.parametrize(
    ("results", "state"),
    [
        (["mx.cloudflare.net; spf=softfail; dkim=pass; dmarc=pass"], "done"),  # forwarded, but signed by the sender
        (["mx.cloudflare.net 1; spf=pass; dmarc=none"], "done"),
        (["mx.cloudflare.net;\r\n spf=pass;\r\n dkim=pass; dmarc=fail (p=none)"], "held"),
        (["mx.cloudflare.net; spf=softfail; dkim=pass; dmarc=none"], "done"),
        (["mx.cloudflare.net; spf=softfail; dkim=none; dmarc=none"], "held"),
        (["mx.cloudflare.net; dmarc=fail; spf=pass", "mx.cloudflare.net; dmarc=pass"], "held"),
        (['mx.cloudflare.net; spf=pass smtp.mailfrom="x; dmarc=pass"@evil.example; dmarc=fail'], "held"),
        (["other.example; dmarc=pass", "mx.cloudflare.net; dmarc=pass"], "held"),
        (["mx.cloudflare.net; none"], "held"),
        ([], "held"),
    ],
)
def test_cloudflare_result_decides_about_an_allowed_sender(client, db_session, enabled, results, state):
    _address(db_session)
    assert _from_cloudflare(client, *results).json()["mails"] == 1
    db_session.expire_all()
    mail = db_session.query(InboundMail).one()
    assert (mail.state, mail.hold_reason) == (state, "suspicious" if state == "held" else None)


def test_cloudflare_worker_script():
    """Run the tests of the Worker in ``examples/`` with Node's own test runner."""
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not installed")
    folder = Path(__file__).parents[1] / "examples" / "cloudflare-email-worker"
    done = subprocess.run(  # noqa: S603
        [node, "--test", *map(str, sorted(folder.glob("*.test.mjs")))],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert done.returncode == 0, done.stdout + done.stderr


def test_size_limit_with_and_without_content_length(client, db_session, enabled, monkeypatch):
    monkeypatch.setattr(settings, "inbound_mail_max_mb", 1)
    headers = {"X-Inbound-Secret": SECRET}

    def chunks():
        for _ in range(5):
            yield b"x" * 300_000

    assert client.post("/api/inbound/mail/raw", content=chunks(), headers=headers).status_code == 413
    # Larger than MAX_REQUEST_BODY_SIZE (1 MB) but within the limit for mail: the middleware lets it through.
    monkeypatch.setattr(settings, "inbound_mail_max_mb", 110)
    _address(db_session)
    big = _mail(pdf=PDF + b"%" * 1_500_000)
    assert client.post("/api/inbound/mail/raw", content=big, headers=headers).json()["mails"] == 1


def test_rate_limit(client, db_session, enabled, monkeypatch):
    from limits import parse

    monkeypatch.setattr(settings, "rate_limiting_enabled", True)
    monkeypatch.setattr("app.api.inbound_mail.RATE", parse("2/minute"))
    codes = [_send(client, _postmark(_mail()), "wrong").status_code for _ in range(3)]
    assert codes == [401, 401, 429]


def test_plus_addressing_pattern(db_session, enabled, monkeypatch):
    monkeypatch.setattr(settings, "inbound_mail_address_pattern", "0aBc+{name}@inbound.postmarkapp.com")
    assert addresses.full_address("alex.x7") == "0abc+alex.x7@inbound.postmarkapp.com"
    assert addresses.local_part_of("0ABC+Alex.x7@Inbound.postmarkapp.com") == "alex.x7"
    assert addresses.local_part_of("0abc+@inbound.postmarkapp.com") is None
    for wrong in (None, "", "no-placeholder@example.com", "{name}", "a@{name}.com"):
        monkeypatch.setattr(settings, "inbound_mail_address_pattern", wrong)
        assert not addresses.available()


# ---------------------------------------------------------------------------
# Unknown senders
# ---------------------------------------------------------------------------


def _held(client, db, **kwargs) -> InboundMail:
    assert _send(client, _postmark(_mail(sender="Shop <shop@store.example>", **kwargs))).json()["mails"] == 1
    db.expire_all()
    return db.query(InboundMail).order_by(InboundMail.id.desc()).first()


def test_unknown_sender_waits_and_can_be_allowed(client, db_session, enabled, monkeypatch):
    _address(db_session)
    _as(monkeypatch, ALEX)
    mail = _held(client, db_session)
    assert (mail.state, mail.hold_reason, mail.sender) == ("held", "unknown_sender", "shop@store.example")
    assert db_session.query(FileRecord).count() == 0
    assert db_session.query(DocumentIntake).count() == 0
    assert client.get("/api/attention/summary").json()["mails"] == 1
    item = client.get("/api/attention/items").json()["items"][0]
    assert item["kind"] == "mail" and item["agent_may_answer"] is False and item["url"] == "/account/mail-address"

    assert client.post(f"/api/attention/items/{item['id']}/answer", json={"answer_key": "allow"}).status_code == 200
    db_session.expire_all()
    assert db_session.query(FileRecord).count() == 1
    assert client.get("/api/attention/summary").json()["mails"] == 0
    # From now on the sender is known.
    assert _held(client, db_session, message_id="<2@x>").state == "done"


def test_webhooks_hear_of_a_waiting_mail_without_sender_and_subject(client, db_session, enabled, monkeypatch):
    _address(db_session)
    _as(monkeypatch, ALEX)
    events: list[tuple[str, dict]] = []
    monkeypatch.setattr("app.utils.webhook.dispatch_webhook_event", lambda name, data: events.append((name, data)))
    first, second = _held(client, db_session), _held(client, db_session, message_id="<2@x>")
    answer = client.post(f"/api/attention/items/{first.attention_item_id}/answer", json={"answer_key": "reject"})
    assert answer.status_code == 200 and answer.json()["confirmation"]
    client.post(f"/api/mail-address/mails/{second.id}/decision", json={"decision": "reject"})
    waiting = [(name, data) for name, data in events if data.get("kind") == "mail"]
    assert [name for name, _ in waiting] == ["attention.created"] * 2 + ["attention.answered"] * 2
    assert all(data["question"] and "store.example" not in json.dumps(data) for _, data in waiting)


def test_decisions_on_the_page(client, db_session, enabled, monkeypatch):
    _address(db_session)
    _as(monkeypatch, ALEX)
    mail = _held(client, db_session)
    url = f"/api/mail-address/mails/{mail.id}/decision"
    assert client.post(url, json={"decision": "delete"}).status_code == 422
    assert client.post(url, json={"decision": "reject"}).json()["state"] == "rejected"
    assert client.post(url, json={"decision": "once"}).status_code == 409
    second = _held(client, db_session, message_id="<2@x>")
    assert client.post(f"/api/mail-address/mails/{second.id}/decision", json={"decision": "once"}).status_code == 200
    db_session.expire_all()
    assert db_session.query(FileRecord).count() == 1
    assert {item.state for item in db_session.query(AttentionItem)} == {"answered"}
    assert _held(client, db_session, message_id="<3@x>").state == "held"  # "once" does not allow the sender


@pytest.mark.parametrize(
    "header", [("X-Spam-Status", "Yes, score=7"), ("X-Spam-Score", "5.1"), ("Received-SPF", "Fail (sender not ok)")]
)
def test_spam_and_forged_senders_wait_even_when_allowed(client, db_session, enabled, header):
    _address(db_session)
    payload = _postmark(_mail(), Headers=[{"Name": header[0], "Value": header[1]}])
    assert _send(client, payload).json()["mails"] == 1
    db_session.expire_all()
    mail = db_session.query(InboundMail).one()
    assert (mail.state, mail.hold_reason) == ("held", "suspicious")


def test_two_senders_in_one_header_are_not_trusted(client, db_session, enabled):
    _address(db_session)
    _send(client, _postmark(_mail(sender=f"{ALEX}, shop@store.example")))
    db_session.expire_all()
    mail = db_session.query(InboundMail).one()
    assert (mail.state, mail.sender) == ("held", "")


def test_allowed_domain_and_switched_off_check(client, db_session, enabled):
    address = _address(db_session, senders=["@store.example"])
    assert _held(client, db_session).state == "done"
    address = db_session.get(InboundAddress, address.id)
    address.allowed_senders = "[]"
    address.hold_unknown = False
    db_session.commit()
    assert _held(client, db_session, message_id="<2@x>").state == "done"
    assert not addresses.sender_allowed(address, "shop@evil-store.example")


def test_too_many_waiting_mails_ask_the_provider_to_retry(client, db_session, enabled, monkeypatch):
    monkeypatch.setattr(inbound_mail, "MAX_HELD", 1)
    _address(db_session)
    _held(client, db_session)
    again = _postmark(_mail(sender="shop@store.example", message_id="<2@x>"))
    assert _send(client, again).status_code == 503
    assert _send(client, _postmark(_mail(message_id="<3@x>"))).status_code == 200  # known senders still get through


# ---------------------------------------------------------------------------
# Processing
# ---------------------------------------------------------------------------


def test_mail_without_attachment_and_failures(client, db_session, enabled, monkeypatch):
    _address(db_session)
    _send(client, _postmark(_mail(pdf=None)))
    db_session.expire_all()
    assert db_session.query(InboundMail).one().state == "no_documents"

    with patch("app.tasks.imap_tasks.fetch_attachments_and_enqueue", side_effect=OSError("secret path")):
        _send(client, _postmark(_mail(message_id="<2@x>")))
        db_session.expire_all()
        mail = db_session.query(InboundMail).filter_by(state="queued").one()
        assert mail.error == "OSError"
        states = [_process(mail.id) for _ in range(inbound_mail.MAX_ATTEMPTS - 1)]
    assert states[-1] == "failed"
    db_session.expire_all()
    _as(monkeypatch, ALEX)
    retry = client.post(f"/api/mail-address/mails/{mail.id}/decision", json={"decision": "once"})
    assert retry.status_code == 200
    db_session.expire_all()
    assert db_session.get(InboundMail, mail.id).state == "done"


def test_over_quota_mail_is_kept_for_later(client, db_session, enabled):
    _address(db_session)
    with patch("app.services.inbound_mail._over_quota", return_value=True):
        _send(client, _postmark(_mail()))
    db_session.expire_all()
    mail = db_session.query(InboundMail).one()
    assert (mail.state, mail.error, mail.attempts) == ("queued", "quota", 0)
    assert _process(mail.id) == "done"


def test_mail_waits_while_the_package_of_the_tribe_has_ended(client, db_session, enabled, monkeypatch):
    """The Tribe of the address pays, not the sender's own plan (#1503)."""
    monkeypatch.setattr(settings, "tribe_billing_enabled", True)
    seed_default_plans(db_session)
    _tribe(db_session, "krakau", alex="admin")
    package = TribeSubscription(tribe_id="krakau", plan_id="family", status="ended")
    db_session.add(package)
    db_session.commit()
    _address(db_session, name="krakau", tribe_id="krakau")
    assert _send(client, _postmark(_mail(), to="krakau@inbox.example.org")).status_code == 200
    db_session.expire_all()
    mail = db_session.query(InboundMail).one()
    assert (mail.state, mail.error) == ("queued", "quota")
    package.status = "active"
    db_session.commit()
    assert _process(mail.id) == "done"
    assert db_session.query(FileRecord).one().billing_tribe_id == "krakau"


def test_sweep_restarts_stuck_mails_and_removes_old_originals(client, db_session, enabled):
    _address(db_session)
    _send(client, _postmark(_mail()))
    _held(client, db_session, message_id="<2@x>")
    done, held = db_session.query(InboundMail).order_by(InboundMail.id).all()
    old = datetime.now(timezone.utc) - timedelta(days=31)
    done.received_at = held.received_at = old
    db_session.commit()
    done_file, held_file = Path(done.raw_path), Path(held.raw_path)
    assert inbound_mail.sweep(db_session)["removed"] == 1
    assert done_file.exists() and not held_file.exists()
    assert held.state == "expired"
    assert db_session.query(AttentionItem).one().state == "expired"

    done.state, done.updated_at = "processing", old
    db_session.commit()
    assert inbound_mail.sweep(db_session)["ids"] == [done.id]


# ---------------------------------------------------------------------------
# Addresses: account API, a second user, a second Tribe
# ---------------------------------------------------------------------------


def test_setting_up_an_address(client, db_session, enabled, monkeypatch):
    _as(monkeypatch, ALEX)
    state = client.get("/api/mail-address").json()
    assert state["addresses"] == [] and state["can_create_own"] is True
    created = client.post("/api/mail-address", json={"name": "Alex"})
    assert created.status_code == 201
    body = created.json()
    assert body["address"].startswith("alex.") and body["has_secret"] is True
    assert body["allowed_senders"] == [ALEX] and body["hold_unknown"] is True
    assert client.post("/api/mail-address", json={"name": "second"}).status_code == 409

    url = f"/api/mail-address/{body['id']}"
    changed = client.patch(url, json={"allowed_senders": [" Shop@Store.example ", "@bank.example"]}).json()
    assert changed["allowed_senders"] == ["shop@store.example", "@bank.example"]
    assert client.patch(url, json={"allowed_senders": ["nonsense"]}).status_code == 422
    assert client.patch(url, json={"ai_processing": False}).json()["ai_processing"] is False
    source = db_session.query(UserIntegration).one()
    assert json.loads(source.config) == {"ai_processing": False}

    rotated = client.post(f"{url}/rotate").json()
    assert rotated["address"] != body["address"]
    assert _send(client, _postmark(_mail(), to=body["address"])).json()["status"] == "ignored"
    assert _send(client, _postmark(_mail(), to=rotated["address"])).json()["status"] == "accepted"
    # The source belongs to the page, not to the integrations dashboard.
    assert client.delete(f"/api/integrations/{source.id}").status_code == 409


@pytest.mark.parametrize("name", ["ab", "-alex", "alex.", "a..b", "al ex", "älex", "a" * 41, "a@b"])
def test_names_that_do_not_work(client, db_session, enabled, monkeypatch, name):
    _as(monkeypatch, ALEX)
    assert client.post("/api/mail-address", json={"name": name}).status_code == 422


def test_taken_and_reserved_names(client, db_session, enabled, monkeypatch):
    _address(db_session)
    _as(monkeypatch, BO)
    assert client.get("/api/mail-address/available?name=alex").json() == {"available": False, "suggestion": "alex-2"}
    assert client.get("/api/mail-address/available?name=postmaster").json()["available"] is False
    assert client.post("/api/mail-address", json={"name": "alex", "with_secret": False}).status_code == 409


def test_nobody_else_gets_a_former_address(client, db_session, enabled, monkeypatch):
    address = _address(db_session)
    address_id = address.id
    mail = _held(client, db_session)
    raw = Path(mail.raw_path)
    _send(client, _postmark(_mail(message_id="<2@x>")))
    _as(monkeypatch, ALEX)
    assert client.delete(f"/api/mail-address/{address_id}").status_code == 204
    db_session.expire_all()
    assert not raw.exists()
    assert db_session.query(InboundAddress).count() == 0
    kept = db_session.query(InboundMail).one()  # the mail that became a document stays with it
    assert kept.address_id is None and Path(kept.raw_path).exists()
    assert client.get(f"/api/files/{db_session.query(FileRecord).one().id}/mail").status_code == 200

    assert addresses.is_free(db_session, "alex", ALEX)
    assert not addresses.is_free(db_session, "alex", BO)


def test_second_user_sees_and_changes_nothing(client, db_session, enabled, monkeypatch):
    address_id = _address(db_session).id
    _send(client, _postmark(_mail()))
    mail = _held(client, db_session, message_id="<2@x>")
    file_id = db_session.query(FileRecord).one().id
    item_id = db_session.query(AttentionItem).one().id

    _as(monkeypatch, BO)
    state = client.get("/api/mail-address").json()
    assert state["addresses"] == [] and state["mails"] == []
    assert client.patch(f"/api/mail-address/{address_id}", json={"hold_unknown": False}).status_code == 404
    assert client.post(f"/api/mail-address/{address_id}/rotate").status_code == 404
    assert client.delete(f"/api/mail-address/{address_id}").status_code == 404
    decision = {"decision": "allow"}
    assert client.post(f"/api/mail-address/mails/{mail.id}/decision", json=decision).status_code == 404
    assert client.post(f"/api/attention/items/{item_id}/answer", json={"answer_key": "allow"}).status_code == 404
    assert client.get(f"/api/files/{file_id}/mail").status_code == 404
    assert client.get("/api/attention/summary").json()["mails"] == 0

    _as(monkeypatch, ALEX)
    download = client.get(f"/api/files/{file_id}/mail")
    assert download.content == _mail()
    assert "attachment" in download.headers["content-disposition"]


def _tribe(db: Session, tribe_id: str, **roles: str) -> None:
    db.add(Tribe(id=tribe_id, tenant_id="default", name=tribe_id.title()))
    db.flush()
    people = {"alex": ALEX, "bo": BO}
    for person, role in roles.items():
        db.add(TribeMembership(tenant_id="default", tribe_id=tribe_id, user_id=people[person], role=role))
    db.commit()


def test_tribe_address_belongs_to_its_admins(client, db_session, enabled, monkeypatch):
    _tribe(db_session, "krakau", alex="admin", bo="member")
    _tribe(db_session, "other", bo="admin")
    _as(monkeypatch, BO)
    wanted = {"name": "krakau", "tribe_id": "krakau", "with_secret": False}
    assert client.post("/api/mail-address", json=wanted).status_code == 403  # a member, and admin of another Tribe
    _as(monkeypatch, ALEX)
    created = client.post("/api/mail-address", json=wanted).json()
    assert created["tribe"] == {"id": "krakau", "name": "Krakau"}
    _as(monkeypatch, BO)
    assert client.get("/api/mail-address").json()["addresses"] == []
    assert client.patch(f"/api/mail-address/{created['id']}", json={"hold_unknown": False}).status_code == 404

    _send(client, _postmark(_mail(), to="krakau@inbox.example.org"))
    db_session.expire_all()
    record = db_session.query(FileRecord).one()
    assert (record.tribe_id, record.tribe_intake, record.assignment_pending) == ("krakau", True, True)

    # Once the document is handed to somebody else, the whole letter is no longer the admin's to read.
    _as(monkeypatch, ALEX)
    assert client.get(f"/api/files/{record.id}/mail").status_code == 200
    record.owner_id = BO
    record.is_private = True
    db_session.commit()
    assert client.get(f"/api/files/{record.id}/mail").status_code == 404


def test_tribe_address_moves_to_a_current_admin(client, db_session, enabled):
    _tribe(db_session, "krakau", alex="admin", bo="admin")
    _address(db_session, name="krakau", tribe_id="krakau")
    db_session.query(TribeMembership).filter_by(tribe_id="krakau", user_id=ALEX).delete()
    db_session.commit()
    _send(client, _postmark(_mail(), to="krakau@inbox.example.org"))
    db_session.expire_all()
    assert db_session.query(InboundAddress).one().owner_id == BO
    record = db_session.query(FileRecord).one()
    assert record.owner_id == BO and record.tribe_intake is True


# ---------------------------------------------------------------------------
# Deleting
# ---------------------------------------------------------------------------


def test_permanent_delete_removes_the_original(client, db_session, enabled):
    from app.utils.trash import delete_permanently

    _address(db_session)
    _send(client, _postmark(_mail()))
    db_session.expire_all()
    mail = db_session.query(InboundMail).one()
    path = Path(mail.raw_path)
    delete_permanently(db_session, [db_session.query(FileRecord).one()])
    assert not path.exists()
    db_session.expire_all()
    assert db_session.query(InboundMail).one().raw_path is None
    assert _send(client, _postmark(_mail())).json()["status"] == "ignored"  # a late retry does not bring it back


def test_account_deletion(client, db_session, enabled):
    _tribe(db_session, "krakau", alex="admin", bo="admin")
    _address(db_session)
    _address(db_session, name="krakau", tribe_id="krakau")
    path = Path(_held(client, db_session).raw_path)
    addresses.release_for_account_deletion(db_session, ALEX)
    assert inbound_mail.originals_of_owner(db_session, ALEX) == [path]
    owners = dict(db_session.query(InboundAddress.name, InboundAddress.owner_id).all())
    assert owners == {"alex": ALEX, "krakau": BO}
    db_session.query(InboundAddress).filter_by(name="alex").delete()
    assert not addresses.is_free(db_session, "alex", BO)


def test_stored_path_outside_the_folder_is_never_read(db_session, enabled):
    outside = enabled / "secret.txt"
    outside.write_text("x")
    assert inbound_mail.raw_file(InboundMail(raw_path=str(outside))) is None


# ---------------------------------------------------------------------------
# Page
# ---------------------------------------------------------------------------


def test_mail_is_exempt_from_csrf_and_the_account_api_is_not():
    from app.middleware.csrf import CSRF_EXEMPT_PREFIX

    assert "/api/inbound/mail/postmark".startswith(CSRF_EXEMPT_PREFIX)
    assert not "/api/mail-address".startswith(CSRF_EXEMPT_PREFIX)


def test_migrations_match_the_models(tmp_path):
    """Migrations 157, 162, 197, 205 and 221 create the tables of the models, may run twice and can be undone."""
    import importlib.util

    import sqlalchemy as sa
    from alembic.migration import MigrationContext
    from alembic.operations import Operations

    migrations = []
    for name in ("157_inbound_mail", "162_mail_copies", "197_kept_originals", "205_mail_stamps", "221_stamp_renewals"):
        path = Path(__file__).parents[1] / "migrations" / "versions" / f"{name}.py"
        spec = importlib.util.spec_from_file_location(name, path)
        migrations.append(importlib.util.module_from_spec(spec))
        spec.loader.exec_module(migrations[-1])
    models = (InboundAddress, RetiredInboundName, InboundMail, InboundMailFile, InboundCopyTarget, MailStamp)
    engine = sa.create_engine(os.environ.get("MIGRATION_TEST_URL") or f"sqlite:///{tmp_path / 'm.db'}")
    with engine.begin() as connection:
        connection.execute(sa.text("CREATE TABLE files (id INTEGER PRIMARY KEY)"))
        connection.execute(sa.text("CREATE TABLE user_integrations (id INTEGER PRIMARY KEY)"))
        connection.execute(sa.text("CREATE TABLE tribes (id VARCHAR(64) PRIMARY KEY)"))
        for migration in migrations:
            migration.op = Operations(MigrationContext.configure(connection))
            migration.upgrade()
            migration.upgrade()
        inspector = sa.inspect(connection)
        for model in models:
            columns = {c["name"]: c["nullable"] for c in inspector.get_columns(model.__tablename__)}
            assert columns == {c.name: c.nullable for c in model.__table__.columns}
            indexes = {i["name"] for i in inspector.get_indexes(model.__tablename__)}
            assert {i.name for i in model.__table__.indexes} <= indexes
        for migration in reversed(migrations):
            migration.downgrade()
        assert not {m.__tablename__ for m in models} & set(sa.inspect(connection).get_table_names())


def test_page_only_when_configured(client, enabled, monkeypatch):
    page = client.get("/account/mail-address")
    assert page.status_code == 200 and "mailAddress()" in page.text
    monkeypatch.setattr(settings, "inbound_mail_secret", None)
    assert client.get("/account/mail-address", follow_redirects=False).status_code == 302
    _as(monkeypatch, ALEX)
    assert client.get("/api/mail-address").status_code == 404
