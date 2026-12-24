"""Mail addresses for shops with a copy to the user's own mailbox (#1634). Cloudflare is a stand-in here."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
import requests

from app.config import settings
from app.models import FileRecord, InboundAddress, InboundCopyTarget, InboundMail
from app.services import inbound_mail, mail_copies
from app.tasks.inbound_mail import sync_mail_copies
from tests.test_inbound_mail import ALEX, BO, SECRET, _address, _as, _mail, enabled  # noqa: F401 - fixture

pytestmark = pytest.mark.integration

ACCOUNT, NAMESPACE, TOKEN = "a" * 32, "b" * 32, "cf-token"
MAILBOX = "alex.private@example.net"
SHOPS = "alex-shops@inbox.example.org"
CONFIRMED = "mx.cloudflare.net; dkim=pass; spf=pass; dmarc=pass"


class Cloudflare:
    """The parts of the Cloudflare API that DocuElevate uses."""

    def __init__(self) -> None:
        self.destinations: list[dict[str, Any]] = []
        self.routes: dict[str, dict[str, Any]] = {}
        self.calls: list[tuple[str, str]] = []
        self.down = False
        self.created = 0

    def route(self, address: str = SHOPS) -> dict[str, Any] | None:
        entry = self.routes.get(mail_copies.route_key(address))
        return json.loads(entry["value"]) if entry else None

    def add(self, email: str, verified: bool = False) -> dict[str, Any]:
        self.created += 1
        row = {"id": f"dest{self.created}", "email": email, "verified": "2026-12-24T09:00:00Z" if verified else None}
        self.destinations.append(row)
        return row

    def confirm(self, email: str = MAILBOX) -> None:
        next(row for row in self.destinations if row["email"] == email)["verified"] = "2026-12-24T10:00:00Z"

    def request(self, method: str, url: str, *, headers, timeout, allow_redirects, params=None, json=None):
        assert headers == {"Authorization": f"Bearer {TOKEN}"} and not allow_redirects and timeout
        path = url.removeprefix(f"https://api.cloudflare.com/client/v4/accounts/{ACCOUNT}")
        self.calls.append((method, path))
        if self.down:
            raise requests.ConnectionError("no connection")
        status, body = self._answer(method, path, params or {}, json)
        response = requests.Response()
        response.status_code = status
        response._content = globals()["json"].dumps({"success": status == 200, **body}).encode()
        return response

    def _answer(self, method: str, path: str, params: dict[str, Any], body: Any) -> tuple[int, dict[str, Any]]:
        kv = f"/storage/kv/namespaces/{NAMESPACE}"
        if (method, path) == ("GET", "/email/routing/addresses"):
            start = (params["page"] - 1) * params["per_page"]
            return 200, {"result": self.destinations[start : start + params["per_page"]]}
        if (method, path) == ("POST", "/email/routing/addresses"):
            return 200, {"result": self.add(body["email"])}
        if method == "DELETE" and path.startswith("/email/routing/addresses/"):
            before = len(self.destinations)
            self.destinations = [row for row in self.destinations if row["id"] != path.rsplit("/", 1)[1]]
            return (200 if len(self.destinations) < before else 404), {}
        if (method, path) == ("GET", f"{kv}/keys"):
            keys = [{"name": key, "metadata": row["metadata"]} for key, row in sorted(self.routes.items())]
            start = int(params.get("cursor") or 0)
            more = str(start + 2) if len(keys) > start + 2 else ""  # small pages, so the paging is used
            return 200, {"result": keys[start : start + 2], "result_info": {"cursor": more}}
        if (method, path) == ("PUT", f"{kv}/bulk"):
            self.routes.update({row["key"]: row for row in body})
            return 200, {"result": {"unsuccessful_keys": []}}
        if (method, path) == ("POST", f"{kv}/bulk/delete"):
            for key in body:
                self.routes.pop(key, None)
            return 200, {"result": {"unsuccessful_keys": []}}
        raise AssertionError((method, path))


@pytest.fixture
def cloudflare(enabled, monkeypatch):  # noqa: F811
    """Copies are set up, and synchronisation runs at once."""
    monkeypatch.setattr(settings, "mail_copy_cloudflare_account_id", ACCOUNT)
    monkeypatch.setattr(settings, "mail_copy_cloudflare_namespace_id", NAMESPACE)
    monkeypatch.setattr(settings, "mail_copy_cloudflare_api_token", TOKEN)
    monkeypatch.setattr(mail_copies, "_counted", None)
    monkeypatch.setattr("app.api.inbound_mail._may_ask_for_confirmation", lambda owner: True)
    from app import database

    monkeypatch.setattr("app.tasks.inbound_mail.SessionLocal", database.SessionLocal)
    fake = Cloudflare()
    with (
        patch("app.services.mail_copies.requests.request", side_effect=fake.request),
        patch("app.tasks.inbound_mail.sync_mail_copies.delay", side_effect=sync_mail_copies.run),
    ):
        yield fake


def _shops(client, name: str = "alex-shops") -> int:
    answer = client.post("/api/mail-address", json={"name": name, "with_secret": False, "kind": "shops"})
    assert answer.status_code == 201, answer.text
    return answer.json()["id"]


def _copy(client, address_id: int, email: str = MAILBOX):
    return client.put(f"/api/mail-address/{address_id}/copy", json={"email": email})


def _worker(client, raw: bytes, to: str = SHOPS, results: str = CONFIRMED, **headers: str):
    return client.post(
        f"/api/inbound/mail/cloudflare?recipient={to}",
        content=f"Authentication-Results: {results}\r\n".encode() + raw,
        headers={"X-Inbound-Secret": SECRET, **headers},
    )


def test_copies_start_only_after_the_confirmation(client, db_session, cloudflare, monkeypatch):
    _as(monkeypatch, ALEX)
    assert client.get("/api/mail-address").json()["can_create_shops"] is True
    address_id = _shops(client)
    state = client.get("/api/mail-address").json()
    assert state["can_create_shops"] is False and state["can_create_own"] is True
    assert cloudflare.route() == {
        "id": mail_copies.route_key(SHOPS)[6:22],
        "kind": "shops",
        "copy_to": None,
        "copy_state": None,
    }

    answer = _copy(client, address_id, " Alex.Private@Example.net ")
    assert (answer.json()["copy_to"], answer.json()["copy_state"]) == (MAILBOX, "pending")
    assert [row["email"] for row in cloudflare.destinations] == [MAILBOX]
    assert (cloudflare.route()["copy_to"], cloudflare.route()["copy_state"]) == (None, "pending")
    assert client.post(f"/api/mail-address/{address_id}/copy/check").json()["copy_state"] == "pending"

    cloudflare.confirm()
    assert client.post(f"/api/mail-address/{address_id}/copy/check").json()["copy_state"] == "verified"
    assert (cloudflare.route()["copy_to"], cloudflare.route()["copy_state"]) == (MAILBOX, "verified")

    # Nothing to do any more, so nothing is written.
    assert sync_mail_copies.run() == {"written": 0, "removed": 0, "destinations_removed": 0}
    stopped = client.delete(f"/api/mail-address/{address_id}/copy").json()
    assert (stopped["copy_to"], stopped["copy_state"]) == (None, None)
    assert cloudflare.destinations == [] and cloudflare.route()["copy_to"] is None
    db_session.expire_all()
    assert db_session.query(InboundCopyTarget).count() == 0


def test_regular_run_notices_the_confirmation_and_repairs_routes(client, db_session, cloudflare, monkeypatch):
    _as(monkeypatch, ALEX)
    _copy(client, _shops(client))
    scanner = _address(db_session)
    cloudflare.confirm()
    cloudflare.routes.clear()
    cloudflare.routes["route:gone"] = {"key": "route:gone", "value": "{}", "metadata": {"sha": "x"}}
    assert sync_mail_copies.run() == {"written": 2, "removed": 1, "destinations_removed": 0}
    assert cloudflare.route()["copy_to"] == MAILBOX
    assert cloudflare.route("alex@inbox.example.org")["kind"] == "scanner"
    assert len(cloudflare.routes) == 2

    # A new random part is a new address; the former one has no route any more.
    client.post(f"/api/mail-address/{scanner.id}/rotate")
    assert cloudflare.route("alex@inbox.example.org") is None and len(cloudflare.routes) == 2


def test_asking_again_sends_a_new_confirmation(client, cloudflare, monkeypatch):
    _as(monkeypatch, ALEX)
    address_id = _shops(client)
    _copy(client, address_id)
    first = cloudflare.destinations[0]["id"]
    assert _copy(client, address_id).json()["copy_state"] == "pending"
    assert [row["email"] for row in cloudflare.destinations] == [MAILBOX]
    assert cloudflare.destinations[0]["id"] != first

    # Another mailbox replaces the first one, also at Cloudflare.
    assert _copy(client, address_id, "other@example.net").json()["copy_to"] == "other@example.net"
    assert [row["email"] for row in cloudflare.destinations] == ["other@example.net"]


def test_mailboxes_that_are_refused(client, db_session, cloudflare, monkeypatch):
    _as(monkeypatch, ALEX)
    address_id = _shops(client)
    for wrong in ("nobody", "a@b", "a b@example.net", f"{'a' * 80}@example.net", "someone@inbox.example.org"):
        assert _copy(client, address_id, wrong).status_code == 422, wrong

    # A destination that somebody else set up in the account stays untouched.
    cloudflare.add("office@example.net", verified=True)
    assert _copy(client, address_id, "office@example.net").status_code == 409
    # The own sign-in address is fine and is confirmed already.
    cloudflare.add(ALEX, verified=True)
    assert _copy(client, address_id, ALEX).json()["copy_state"] == "verified"
    client.delete(f"/api/mail-address/{address_id}/copy")
    assert [row["email"] for row in cloudflare.destinations] == ["office@example.net", ALEX]

    # A mailbox of another person here.
    _copy(client, address_id)
    _as(monkeypatch, BO)
    other = _shops(client, "bo-shops")
    assert _copy(client, other).status_code == 409

    for number in range(200 - len(cloudflare.destinations)):
        cloudflare.add(f"d{number}@example.com", verified=True)
    full = _copy(client, other, "bo.private@example.net")
    assert full.status_code == 409 and "operator" in full.json()["detail"]
    assert db_session.get(InboundAddress, other).copy_to is None


def test_cloudflare_is_down(client, db_session, cloudflare, monkeypatch, caplog):
    _as(monkeypatch, ALEX)
    address_id = _shops(client)
    cloudflare.down = True
    answer = _copy(client, address_id)
    assert answer.status_code == 502 and "Cloudflare" in answer.json()["detail"]
    db_session.expire_all()
    assert db_session.get(InboundAddress, address_id).copy_state is None
    assert sync_mail_copies.run() == {}
    # Stopping copies works at once here; Cloudflare follows later.
    assert client.delete(f"/api/mail-address/{address_id}/copy").status_code == 200
    assert TOKEN not in caplog.text and MAILBOX not in caplog.text


def test_too_many_confirmation_mails(client, cloudflare, monkeypatch):
    _as(monkeypatch, ALEX)
    address_id = _shops(client)
    monkeypatch.setattr("app.api.inbound_mail._may_ask_for_confirmation", lambda owner: False)
    assert _copy(client, address_id).status_code == 429
    assert cloudflare.destinations == []


def test_nobody_else_can_touch_the_copy(client, db_session, cloudflare, monkeypatch):
    _as(monkeypatch, ALEX)
    address_id = _shops(client)
    _copy(client, address_id)
    _as(monkeypatch, BO)
    assert _copy(client, address_id, "bo.private@example.net").status_code == 404
    assert client.post(f"/api/mail-address/{address_id}/copy/check").status_code == 404
    assert client.delete(f"/api/mail-address/{address_id}/copy").status_code == 404
    assert MAILBOX not in client.get("/api/mail-address").text


def test_only_the_own_address_for_shops_has_copies(client, db_session, cloudflare, monkeypatch):
    _as(monkeypatch, ALEX)
    scanner = _address(db_session)
    assert _copy(client, scanner.id).status_code == 404
    both = {"name": "ours", "with_secret": False, "kind": "shops", "tribe_id": "some-tribe"}
    assert client.post("/api/mail-address", json=both).status_code == 422
    _shops(client)
    again = client.post("/api/mail-address", json={"name": "more-shops", "with_secret": False, "kind": "shops"})
    assert again.status_code == 409


def test_not_offered_without_cloudflare(client, enabled, monkeypatch):  # noqa: F811
    _as(monkeypatch, ALEX)
    assert client.get("/api/mail-address").json()["can_create_shops"] is False
    answer = client.post("/api/mail-address", json={"name": "alex-shops", "with_secret": False, "kind": "shops"})
    assert answer.status_code == 404


def test_copied_mail_without_document_leaves_one_line(client, db_session, cloudflare, monkeypatch):
    _as(monkeypatch, ALEX)
    _shops(client)
    note = _mail("shop@example.com", pdf=None)
    assert _worker(client, note, **{"X-DocuElevate-Copy": "copied"}).json()["mails"] == 1
    assert db_session.query(FileRecord).count() == 0
    mail = db_session.query(InboundMail).one()
    assert (mail.state, mail.copy_result, mail.raw_path) == ("no_documents", "copied", None)
    assert not [path for path in Path(settings.workdir).rglob("*.eml")]
    lines = client.get("/api/mail-address").json()["mails"]
    assert [(line["sender"], line["copy"], line["documents"]) for line in lines] == [("shop@example.com", "copied", [])]

    # An unknown shop is welcome here, and its invoice becomes one document.
    bill = _mail("shop@example.com", "<2@example.com>")
    assert _worker(client, bill, **{"X-DocuElevate-Copy": "copied"}).json()["mails"] == 1
    db_session.expire_all()
    assert db_session.query(FileRecord).one().owner_id == ALEX

    db_session.query(InboundMail).update({"received_at": datetime.now(timezone.utc) - timedelta(days=31)})
    db_session.commit()
    inbound_mail.sweep(db_session)
    db_session.expire_all()
    assert [row.state for row in db_session.query(InboundMail)] == ["done"]


def test_unconfirmed_sender_waits(client, db_session, cloudflare, monkeypatch):
    _as(monkeypatch, ALEX)
    _shops(client)
    failed = "mx.cloudflare.net; dkim=none; spf=pass; dmarc=fail"
    _worker(client, _mail("shop@example.com"), results=failed, **{"X-DocuElevate-Copy": "auth"})
    mail = db_session.query(InboundMail).one()
    assert (mail.state, mail.hold_reason, mail.copy_result) == ("held", "suspicious", "auth")


def test_copies_pause_after_three_failures(client, db_session, cloudflare, monkeypatch):
    _as(monkeypatch, ALEX)
    address_id = _shops(client)
    _copy(client, address_id)
    cloudflare.confirm()
    client.post(f"/api/mail-address/{address_id}/copy/check")
    for number in (1, 2, 3):
        assert mail_copies.paused_query(db_session, ALEX).count() == 0
        report = {"X-DocuElevate-Copy": "failed", "X-DocuElevate-Copy-Failures": str(number)}
        _worker(client, _mail("shop@example.com", f"<{number}@example.com>"), **report)
        db_session.expire_all()
    assert mail_copies.paused_query(db_session, ALEX).count() == 1
    assert mail_copies.paused_query(db_session, BO).count() == 0
    assert db_session.query(FileRecord).count() >= 1  # the documents arrive all the same
    sync_mail_copies.run()
    assert (cloudflare.route()["copy_to"], cloudflare.route()["copy_state"]) == (None, "paused")

    # The start page says so; apps in use have no text for that card.
    assert "Copies of your mail have stopped" in client.get("/").text
    assert "mail_copies" not in client.get("/api/mobile/start").text

    assert client.post(f"/api/mail-address/{address_id}/copy/check").json()["copy_state"] == "verified"
    assert cloudflare.route()["copy_to"] == MAILBOX


def test_account_deletion_cleans_up_at_cloudflare(client, db_session, cloudflare, monkeypatch):
    monkeypatch.setattr("app.services.account_deletion._delete_external_indexes", lambda owner, ids: None)
    from app.services.account_deletion import delete_account

    _as(monkeypatch, ALEX)
    _copy(client, _shops(client))
    assert cloudflare.route() and cloudflare.destinations
    delete_account(db_session, ALEX, confirmation="DELETE MY ACCOUNT", workdir=settings.workdir)
    assert cloudflare.routes == {} and cloudflare.destinations == []
    db_session.expire_all()
    assert db_session.query(InboundCopyTarget).count() == 0


def test_operator_hears_when_destinations_run_out(cloudflare, monkeypatch):
    for number in range(149):
        cloudflare.add(f"d{number}@example.com", verified=True)
    assert mail_copies.crowded_destinations() == 0
    cloudflare.add("one-more@example.com")
    assert mail_copies.crowded_destinations() == 0  # asked a moment ago
    monkeypatch.setattr(mail_copies, "_counted", None)
    assert mail_copies.crowded_destinations() == 150
    monkeypatch.setattr(mail_copies, "_counted", None)
    cloudflare.down = True
    assert mail_copies.crowded_destinations() == 0
