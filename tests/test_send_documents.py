"""Send a document by e-mail or as a link, here and at the person's own storages."""

import json
import os
import smtplib
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import dropbox
import httplib2
import pytest
from googleapiclient.errors import HttpError
from sqlalchemy.orm import Session

from app.config import settings
from app.models import (
    AuditLog,
    FileProcessingStep,
    FileRecord,
    SentMail,
    SharedLink,
    StorageLink,
    TribeMembership,
    UserImapAccount,
    UserIntegration,
)
from app.services import document_mail, storage_links
from app.services.storage_links import LinkRefused, MadeLink
from app.utils import copy_removal
from app.utils import destination_cleanup as cleanup
from app.utils.copy_removal import DeliveredCopy
from app.utils.encryption import encrypt_value
from app.utils.mail_oauth import AUTH_GOOGLE, XOAuth2Credential
from app.utils.protection import LEVEL_E
from tests.browser import launch_browser
from tests.live_app import live_app
from tests.mail_catcher import mail_catcher
from tests.next_pages import signed_in

pytestmark = pytest.mark.integration

PDF = b"%PDF-1.4\n" + b"x" * 200
UNTIL = datetime(2027, 1, 5, 12, tzinfo=timezone.utc)
COPY = DeliveredCopy("Rechnung März.pdf")


class Shelf:
    """A storage that only remembers its links."""

    made: list[tuple[str, datetime | None]] = []
    ended: list[dict] = []
    problem: Exception | None = None
    existing = False

    def __init__(self, cfg, creds) -> None:
        pass

    def make(self, copy, until):
        if self.problem:
            raise self.problem
        self.made.append((copy.name, until))
        return MadeLink("https://box.example/s/1", {} if self.existing else {"url": "https://box.example/s/1"})

    def end(self, remote) -> None:
        if self.problem:
            raise self.problem
        self.ended.append(remote)


@pytest.fixture
def world(client, db_session: Session, monkeypatch, tmp_path: Path):
    """Alice and Bob share a Tribe, Zoe is in another one. Alice's invoice is at her Dropbox."""
    monkeypatch.setattr(settings, "multi_user_enabled", True)
    monkeypatch.setattr(settings, "workdir", str(tmp_path))
    monkeypatch.setattr(settings, "public_base_url", "https://docs.example.com")
    for name, value in (("made", []), ("ended", []), ("problem", None), ("existing", False)):
        monkeypatch.setattr(Shelf, name, value)
    monkeypatch.setattr(storage_links, "LINKERS", {"DROPBOX": Shelf})
    for user, tribe in (("alice", "family"), ("bob", "family"), ("zoe", "other")):
        db_session.add(TribeMembership(user_id=user, tenant_id="t", tribe_id=tribe))
    path = tmp_path / "rechnung.pdf"
    path.write_bytes(PDF)
    record = FileRecord(
        owner_id="alice",
        tenant_id="t",
        tribe_id="family",
        filehash="h",
        file_size=len(PDF),
        original_filename="scan.pdf",
        document_title="Rechnung März",
        local_filename=str(path),
        processed_file_path=str(path),
        mime_type="application/pdf",
    )
    box = UserIntegration(
        owner_id="alice", direction="DESTINATION", integration_type="DROPBOX", name="Meine Dropbox", config="{}"
    )
    db_session.add_all([record, box])
    db_session.flush()
    db_session.add(
        FileProcessingStep(file_id=record.id, step_name=f"upload_to_user_integration_{box.id}", status="success")
    )
    db_session.commit()
    with signed_in(client, "alice", "de"):
        yield SimpleNamespace(record=record, box=box, url=f"/api/files/{record.id}")


@pytest.fixture
def server(monkeypatch):
    """The mail server of the installation."""
    with mail_catcher() as catcher:
        for name, value in (
            ("email_host", "127.0.0.1"),
            ("email_port", catcher.port),
            ("email_username", None),
            ("email_password", None),
            ("email_use_tls", False),
            ("email_sender", "post@docs.example.com"),
        ):
            monkeypatch.setattr(settings, name, value)
        yield catcher


def _body(number: int = 1, **fields) -> dict:
    return {
        "request_id": f"0123456789abcdef-{number}",
        "sender": "installation",
        "recipients": ["Steuer@Kanzlei.example"],
        "subject": "Rechnung März",
        "message": "Hallo,\n\nviele Grüße",
    } | fields


def _error(answer) -> str:
    return answer.json()["detail"]


# ------------------------------------------------------------------------------------------------------------ mails


def test_a_document_goes_out_as_an_attachment_exactly_once(client, db_session, world, server):
    first = client.post(f"{world.url}/send-mail", json=_body())
    again = client.post(f"{world.url}/send-mail", json=_body())
    assert first.status_code == again.status_code == 201, first.text
    assert first.json()["status"] == again.json()["status"] == "sent"
    assert first.json()["id"] == again.json()["id"]
    (mail,) = server.mails
    assert mail["To"] == "Steuer@Kanzlei.example"  # the part before the @ keeps its capitals
    assert mail["Subject"] == "Rechnung März"
    assert "post@docs.example.com" in mail["From"]
    (attachment,) = mail.iter_attachments()
    assert attachment.get_filename() == "Rechnung März.pdf"
    assert attachment.get_content() == PDF
    assert "viele Grüße" in mail.get_body().get_content()
    row = db_session.query(SentMail).one()
    assert (row.status, row.via_server, row.shared_link_id) == ("sent", True, None)
    log = db_session.query(AuditLog).filter_by(action="document.mail").one()
    assert "Kanzlei" not in str(log.details)
    assert client.get(f"{world.url}/sending").json()["mails"][0]["recipients"] == ["Steuer@Kanzlei.example"]


def test_answers_go_to_the_person(client, db_session, world, server):
    from app.models import UserProfile

    db_session.add(UserProfile(user_id="alice", display_name="Alice Beispiel", contact_email="alice@example.com"))
    db_session.commit()
    assert client.post(f"{world.url}/send-mail", json=_body()).status_code == 201
    assert server.mails[0]["Reply-To"] == "alice@example.com"
    assert "Alice Beispiel" in server.mails[0]["From"]


def test_a_link_in_a_mail_opens_the_document(client, db_session, world, server):
    answer = client.post(f"{world.url}/send-mail", json=_body(way="link", days=7, password="geheim"))
    assert answer.status_code == 201, answer.text
    link = db_session.query(SharedLink).one()
    text = server.mails[0].get_content()
    assert f"https://docs.example.com/share/{link.token}" in text
    assert "Der Link gilt bis" in text and "geheim" not in text
    assert db_session.query(SentMail).one().shared_link_id == link.id
    assert client.get(f"/api/share/{link.token}/download").status_code in (401, 403)
    good = client.post(f"/api/share/{link.token}/download", json={"password": "geheim"})
    assert good.content == PDF


def test_a_link_at_the_storage_goes_along(client, db_session, world, server):
    body = _body(way="storage", integration_id=world.box.id, days=None)
    assert client.post(f"{world.url}/send-mail", json=body).status_code == 201
    text = server.mails[0].get_content()
    assert "https://box.example/s/1" in text and "gilt bis" not in text
    assert Shelf.made == [("rechnung.pdf", None)]


def test_a_mail_that_fails_leaves_no_open_link(client, db_session, world, server, monkeypatch):
    monkeypatch.setattr(settings, "email_port", 1)
    answer = client.post(f"{world.url}/send-mail", json=_body(way="link"))
    assert answer.status_code == 502
    assert "nicht rausgegangen" in _error(answer)
    db_session.expire_all()
    assert db_session.query(SentMail).one().status == "failed"
    assert db_session.query(SharedLink).one().is_active is False


def test_a_lost_answer_is_unclear_and_not_repeated(client, db_session, world, server, monkeypatch):
    calls = []

    def lost(self, mail):
        calls.append(mail)
        raise smtplib.SMTPServerDisconnected("gone")

    monkeypatch.setattr(smtplib.SMTP, "send_message", lost)
    for _ in range(2):
        answer = client.post(f"{world.url}/send-mail", json=_body(way="link"))
        assert (answer.status_code, answer.json()["status"]) == (201, "unclear")
    assert len(calls) == 1
    db_session.expire_all()
    assert db_session.query(SharedLink).one().is_active is True  # the mail may have arrived


def test_a_break_after_the_confirmation_does_not_matter(world, server, monkeypatch):
    def broken(self, *args):
        raise ConnectionResetError

    monkeypatch.setattr(smtplib.SMTP, "__exit__", broken)
    sender = document_mail.Sender("installation", "a@b.example", "127.0.0.1", server.port, False, "", str, server=True)
    mail = document_mail.build(sender, ("", ""), ["c@d.example"], "x", "y", None)
    assert document_mail.deliver(sender, mail) == []


def test_the_shared_mail_server_has_a_daily_limit(client, db_session, world, server, monkeypatch):
    monkeypatch.setattr(document_mail, "SERVER_LIMIT", 2)
    many = _body(recipients=["a@x.example", "b@x.example"])
    assert client.post(f"{world.url}/send-mail", json=many).status_code == 201
    answer = client.post(f"{world.url}/send-mail", json=_body(2))
    assert answer.status_code == 409 and "am Tag 2 Empf" in _error(answer)
    assert len(server.mails) == 1


def test_a_file_that_is_too_large_is_not_attached(client, world, server, monkeypatch):
    monkeypatch.setattr(document_mail, "MAX_ATTACHMENT", 10)
    answer = client.post(f"{world.url}/send-mail", json=_body())
    assert answer.status_code == 409 and "Link" in _error(answer)
    assert server.mails == []


@pytest.mark.parametrize(
    "wrong",
    [
        {"recipients": ["a@b.example\r\nBcc: c@d.example"]},
        {"recipients": ["Name <a@b.example>"]},
        {"recipients": []},
        {"recipients": [f"a{n}@b.example" for n in range(11)]},
        {"subject": "Hallo\nBcc: c@d.example"},
        {"subject": " "},
        {"days": 0},
        {"request_id": "short"},
        {"unknown": 1},
    ],
)
def test_what_a_mail_must_not_contain(client, db_session, world, server, wrong):
    assert client.post(f"{world.url}/send-mail", json=_body(**wrong)).status_code == 422
    assert db_session.query(SentMail).count() == 0


def test_own_mailboxes_come_first(db_session, world, server, monkeypatch):
    account = {"owner_id": "alice", "name": "x", "port": 993}
    db_session.add_all(
        [
            UserImapAccount(host="imap.gmail.com", username="alice@gmail.example", auth_type=AUTH_GOOGLE, **account),
            UserImapAccount(host="imap.other.example", username="alice@other.example", **account),
            UserIntegration(
                owner_id="alice",
                direction="DESTINATION",
                integration_type="EMAIL",
                name="Mail",
                config=json.dumps({"host": "smtp.own.example", "port": 25, "sender": "own@own.example"}),
                credentials=encrypt_value(json.dumps({"username": "own", "password": "pw"})),
            ),
            UserIntegration(
                owner_id="alice",
                direction="DESTINATION",
                integration_type="EMAIL",
                name="Borrowed",
                config=json.dumps({"host": "smtp.bob.example", "sender": "bob@bob.example"}),
                credentials_owner_id="bob",
            ),
        ]
    )
    db_session.commit()
    ways = document_mail.senders(db_session, "alice")
    assert [one.address for one in ways] == ["alice@gmail.example", "own@own.example", "post@docs.example.com"]
    assert (ways[0].host, ways[1].host, ways[1].secret()) == ("smtp.gmail.com", "smtp.own.example", "pw")
    assert [one.key for one in document_mail.senders(db_session, "bob")] == ["installation"]


def test_gmail_gets_the_token_and_no_password(monkeypatch):
    smtp = MagicMock()
    smtp.docmd.return_value = (235, b"ok")
    sender = document_mail.Sender("mailbox-1", "a@g.example", "smtp.gmail.com", 587, True, "a@g.example", str)
    document_mail._sign_in(smtp, sender, XOAuth2Credential(access_token="token"))
    assert smtp.docmd.call_args.args[0] == "AUTH"
    smtp.login.assert_not_called()
    smtp.docmd.return_value = (535, b"no")
    with pytest.raises(smtplib.SMTPAuthenticationError):
        document_mail._sign_in(smtp, sender, XOAuth2Credential(access_token="token"))


def test_a_server_in_the_own_network_is_not_called(monkeypatch):
    monkeypatch.setattr(document_mail, "find_blocked_integration_host", lambda *args: "10.0.0.1")
    monkeypatch.setattr(smtplib, "SMTP", MagicMock(side_effect=AssertionError))
    sender = document_mail.Sender("server-1", "a@b.example", "10.0.0.1", 25, False, "", str)
    with pytest.raises(document_mail.MailRefused, match="unreachable"):
        document_mail.deliver(sender, document_mail.build(sender, ("", ""), ["c@d.example"], "x", "y", None))


# ----------------------------------------------------------------------------------------------------------- rights


@pytest.mark.parametrize("user", ["bob", "zoe"])
def test_only_the_owner_can_send(client, db_session, world, server, user):
    made = client.post(f"{world.url}/storage-links", json={"integration_id": world.box.id}).json()
    expected = (403, 404) if user == "bob" else (404,)
    with signed_in(client, user, "de"):
        for answer in (
            client.post(f"{world.url}/send-mail", json=_body()),
            client.post(f"{world.url}/storage-links", json={"integration_id": world.box.id}),
            client.get(f"{world.url}/sending"),
            client.get(f"/files/{world.record.id}/send"),
        ):
            assert answer.status_code in expected
        assert client.delete(f"/api/storage-links/{made['id']}").status_code == 404
        assert client.get("/api/storage-links").json() == []
    assert server.mails == [] and Shelf.ended == [] and len(Shelf.made) == 1


def test_the_highest_level_stays_here(client, db_session, world, server):
    world.record.protection_level = LEVEL_E
    db_session.commit()
    for answer in (
        client.post(f"{world.url}/send-mail", json=_body()),
        client.post(f"{world.url}/storage-links", json={"integration_id": world.box.id}),
        client.get(f"/files/{world.record.id}/send"),
    ):
        assert answer.status_code == 409
    assert server.mails == [] and Shelf.made == []


def test_limited_tokens_cannot_send(client, world, server, monkeypatch):
    monkeypatch.setattr("app.api.send_documents.is_limited_token", lambda request: True)
    assert client.post(f"{world.url}/send-mail", json=_body()).status_code == 403
    assert client.get("/api/storage-links").status_code == 403


def test_each_switch_hides_its_part(client, world, server, monkeypatch):
    page = f"/files/{world.record.id}/send"
    monkeypatch.setattr(settings, "feature_sharing", False)
    assert client.post(f"{world.url}/send-mail", json=_body(way="link")).status_code == 404
    assert client.post(f"{world.url}/storage-links", json={"integration_id": world.box.id}).status_code == 404
    text = client.get(page).text
    assert "Jetzt abschicken" in text and "Link machen" not in text
    monkeypatch.setattr(settings, "feature_document_mail", False)
    assert client.post(f"{world.url}/send-mail", json=_body()).status_code == 404
    assert client.get(page).status_code == 404
    assert f'{page}"' not in client.get(f"/files/{world.record.id}").text


# ------------------------------------------------------------------------------------------------ links at storages


def test_a_link_is_made_once_and_ended(client, db_session, world):
    first = client.post(f"{world.url}/storage-links", json={"integration_id": world.box.id, "days": 7})
    again = client.post(f"{world.url}/storage-links", json={"integration_id": world.box.id, "days": 7})
    assert first.status_code == 201, first.text
    assert first.json()["id"] == again.json()["id"] and len(Shelf.made) == 1
    assert (first.json()["storage"], first.json()["existing"]) == ("Meine Dropbox", False)
    assert client.get(f"{world.url}/sending").json()["storage_links"][0]["url"] == "https://box.example/s/1"
    Shelf.problem = RuntimeError("down")
    answer = client.delete(f"/api/storage-links/{first.json()['id']}")
    assert answer.status_code == 409 and "gilt also noch" in _error(answer).replace("er ", "", 1)
    Shelf.problem = None
    assert client.delete(f"/api/storage-links/{first.json()['id']}").json() == {"ended": True}
    assert client.get("/api/storage-links").json() == []


def test_a_link_somebody_made_there_is_shown_but_not_ours(client, db_session, world):
    Shelf.existing = True
    answer = client.post(f"{world.url}/storage-links", json={"integration_id": world.box.id}).json()
    assert answer == {"url": "https://box.example/s/1", "storage": "Meine Dropbox", "existing": True}
    assert db_session.query(StorageLink).count() == 0


@pytest.mark.parametrize("key", ["dropbox_scope", "copy_missing", "storage_forbids", "storage_failed"])
def test_the_reason_is_told(client, world, key):
    Shelf.problem = LinkRefused(key) if key != "storage_failed" else RuntimeError("secret")
    answer = client.post(f"{world.url}/storage-links", json={"integration_id": world.box.id})
    assert answer.status_code == (502 if key == "storage_failed" else 409)
    assert _error(answer) and "secret" not in _error(answer) and "send.error" not in _error(answer)


def test_foreign_and_borrowed_storages_are_not_offered(client, db_session, world):
    assert client.post(f"{world.url}/storage-links", json={"integration_id": 9999}).status_code == 404
    world.box.credentials_owner_id = "bob"
    db_session.commit()
    assert client.post(f"{world.url}/storage-links", json={"integration_id": world.box.id}).status_code == 404


@pytest.mark.parametrize("reason", ["day", "trash", "level", "private", "gone"])
def test_the_worker_ends_what_is_over(client, db_session, world, reason):
    client.post(f"{world.url}/storage-links", json={"integration_id": world.box.id, "days": 7})
    assert storage_links.end_due(db_session) == {"ended": 0, "left": 0}
    link = db_session.query(StorageLink).one()
    if reason == "day":
        link.expires_at = datetime.now(timezone.utc) - timedelta(minutes=1)
    elif reason == "trash":
        world.record.deleted_at = datetime.now(timezone.utc)
    elif reason == "level":
        assert client.put(f"{world.url}/protection-level", json={"level": "E"}).status_code == 200
    elif reason == "private":
        from app.utils.file_privacy import apply_privacy_decision

        apply_privacy_decision(db_session, world.record, is_private=True, source="manual", manual_override=True)
    else:
        link.file_id = None
    db_session.commit()
    Shelf.problem = RuntimeError("down")
    assert storage_links.end_due(db_session) == {"ended": 0, "left": 1}
    Shelf.problem = None
    assert storage_links.end_due(db_session) == {"ended": 1, "left": 0}
    assert storage_links.end_due(db_session) == {"ended": 0, "left": 0}
    assert len(Shelf.ended) == 1


def test_links_end_before_the_storage_is_disconnected(client, db_session, world):
    made = client.post(f"{world.url}/storage-links", json={"integration_id": world.box.id}).json()
    Shelf.problem = RuntimeError("down")
    assert client.delete(f"/api/integrations/{world.box.id}").status_code == 204
    (left,) = client.get("/api/storage-links").json()
    assert left["reachable"] is False
    assert storage_links.end_due(db_session) == {"ended": 0, "left": 0}  # nothing it could do
    assert client.delete(f"/api/storage-links/{made['id']}").json() == {"ended": False}
    assert client.get("/api/storage-links").json() == []


# ------------------------------------------------------------------------------------------------- the four services


def _dropbox(monkeypatch) -> MagicMock:
    box = MagicMock()
    box.files_get_metadata.return_value = dropbox.files.FileMetadata(
        name=COPY.name, id="id:1", rev="123456789", path_display=f"/Post/{COPY.name}"
    )
    monkeypatch.setattr(cleanup.DropboxHandler, "_client", lambda self: box)
    return box


def test_dropbox(monkeypatch):
    box, shared = _dropbox(monkeypatch), dropbox.sharing.CreateSharedLinkWithSettingsError
    linker = storage_links._Dropbox({"folder": "/Post"}, {})
    paid = dropbox.exceptions.ApiError(
        "1", shared.settings_error(dropbox.sharing.SharedLinkSettingsError.not_authorized), None, None
    )
    made = SimpleNamespace(url="https://www.dropbox.com/scl/fi/1?dl=0")
    create = box.sharing_create_shared_link_with_settings
    create.side_effect = [paid, made]
    assert linker.make(COPY, UNTIL) == MadeLink(made.url, {"url": made.url})
    first, second = (call.args for call in create.call_args_list)
    assert first[0] == f"/Post/{COPY.name}"
    assert first[1].expires == UNTIL.replace(tzinfo=None) and second[1].expires is None
    assert second[1].requested_visibility.is_public()

    create.side_effect = [paid, paid]
    with pytest.raises(LinkRefused, match="storage_forbids"):
        linker.make(COPY, UNTIL)
    create.side_effect = dropbox.exceptions.ApiError("1", shared.shared_link_already_exists(None), None, None)
    box.sharing_list_shared_links.return_value.links = [made]
    assert linker.make(COPY, None) == MadeLink(made.url)
    scope = dropbox.auth.AuthError.missing_scope(dropbox.auth.TokenScopeError("sharing.write"))
    create.side_effect = dropbox.exceptions.AuthError("1", scope)
    with pytest.raises(LinkRefused, match="dropbox_scope"):
        linker.make(COPY, None)

    linker.end({"url": made.url})
    box.sharing_revoke_shared_link.assert_called_once_with(made.url)
    gone = dropbox.sharing.RevokeSharedLinkError.shared_link_not_found
    box.sharing_revoke_shared_link.side_effect = dropbox.exceptions.ApiError("1", gone, None, None)
    linker.end({"url": made.url})


def test_google_drive(monkeypatch):
    service = MagicMock()
    monkeypatch.setattr(cleanup.GoogleDriveHandler, "_service", lambda self: service)
    files, rights = service.files.return_value, service.permissions.return_value
    files.list.return_value.execute.return_value = {"files": [{"id": "f1", "name": COPY.name}]}
    about = {"webViewLink": "https://drive.google.com/file/d/f1/view", "permissions": [{"id": "o", "type": "user"}]}
    files.get.return_value.execute.return_value = about
    rights.create.return_value.execute.return_value = {"id": "p1"}
    linker = storage_links._GoogleDrive({}, {})
    assert linker.make(COPY, UNTIL) == MadeLink(about["webViewLink"], {"file": "f1", "permission": "p1"})
    assert rights.create.call_args.kwargs["body"] == {"type": "anyone", "role": "reader"}

    def refuse(status: int) -> HttpError:
        return HttpError(httplib2.Response({"status": status}), b"")

    rights.create.return_value.execute.side_effect = refuse(403)
    with pytest.raises(LinkRefused, match="storage_forbids"):
        linker.make(COPY, None)
    about["permissions"].append({"id": "a", "type": "anyone"})
    assert linker.make(COPY, None) == MadeLink(about["webViewLink"])
    rights.delete.return_value.execute.side_effect = refuse(404)
    linker.end({"file": "f1", "permission": "p1"})
    assert rights.delete.call_args.kwargs["permissionId"] == "p1"
    rights.delete.return_value.execute.side_effect = refuse(500)
    with pytest.raises(HttpError):
        linker.end({"file": "f1", "permission": "p1"})


class Web:
    """Answers HTTP calls from a list and remembers them."""

    def __init__(self, *answers) -> None:
        self.answers, self.calls = list(answers), []

    def request(self, method, url, **options):
        self.calls.append((method, url, options))
        status, body = self.answers.pop(0)
        answer = MagicMock(status_code=status, json=lambda: body)
        if status >= 400:
            answer.raise_for_status.side_effect = RuntimeError(status)
        return answer

    def post(self, url, **options):
        return self.request("POST", url, **options)

    def delete(self, url, **options):
        return self.request("DELETE", url, **options)

    def get(self, url, **options):
        return self.request("GET", url, **options)


def test_onedrive(monkeypatch):
    monkeypatch.setattr(cleanup.OneDriveHandler, "_headers", lambda self: {"Authorization": "Bearer x"})
    right = {"id": "p/1", "link": {"webUrl": "https://1drv.ms/b/1"}}
    web = Web((200, {"id": "i!1"}), (400, {}), (201, right), (200, {"id": "i!1"}), (200, right), (204, {}), (404, {}))
    monkeypatch.setattr(storage_links, "requests", web)
    monkeypatch.setattr(copy_removal, "requests", web)
    linker = storage_links._OneDrive({}, {})
    assert linker.make(COPY, UNTIL) == MadeLink("https://1drv.ms/b/1", {"item": "i!1", "permission": "p/1"})
    assert web.calls[1][1].endswith("/me/drive/items/i%211/createLink")
    assert web.calls[1][2]["json"]["expirationDateTime"] == "2027-01-05T12:00:00Z"
    assert web.calls[2][2]["json"] == {"type": "view", "scope": "anonymous"}
    assert linker.make(COPY, None) == MadeLink("https://1drv.ms/b/1")  # it was there before
    linker.end({"item": "i!1", "permission": "p/1"})
    linker.end({"item": "i!1", "permission": "p/1"})


def test_nextcloud(monkeypatch):
    share = {"ocs": {"data": {"id": 7, "url": "https://cloud.example/s/abc"}}}
    web = Web((200, share), (200, {}), (404, {}), (403, {}))
    monkeypatch.setattr(storage_links, "requests", web)
    cfg = {"url": "https://cloud.example/nc/remote.php/dav/files/alice/", "folder": "Post/2026"}
    linker = storage_links._Nextcloud(cfg, {"username": "alice", "password": "pw"})
    assert linker.make(COPY, UNTIL) == MadeLink("https://cloud.example/s/abc", {"share": "7"})
    method, url, options = web.calls[0]
    assert (method, url) == ("POST", "https://cloud.example/nc/ocs/v2.php/apps/files_sharing/api/v1/shares")
    assert options["data"] == {
        "path": f"/Post/2026/{COPY.name}",
        "shareType": 3,
        "permissions": 1,
        "expireDate": "2027-01-05",
    }
    assert options["auth"] == ("alice", "pw") and options["allow_redirects"] is False
    linker.end({"share": "7"})
    assert web.calls[1][:2] == ("DELETE", f"{url}/7")
    linker.end({"share": "7"})
    with pytest.raises(LinkRefused, match="storage_forbids"):
        linker.make(COPY, None)
    with pytest.raises(LinkRefused, match="storage_forbids"):
        storage_links._Nextcloud({"url": "https://cloud.example/dav"}, {}).make(COPY, None)


# --------------------------------------------------------------------------------------------- looking at a shared link


def _link(client, world, **fields) -> str:
    answer = client.post("/api/shared-links/", json={"file_id": world.record.id} | fields)
    assert answer.status_code in (200, 201), answer.text
    return answer.json()["share_url"].rpartition("/")[2]


def test_a_visitor_can_look_at_a_pdf(client, db_session, world, monkeypatch):
    monkeypatch.setattr(settings, "ui_interface_mode", "default_new")
    token = _link(client, world, max_views=1)
    assert client.get(f"/api/share/{token}/info").json()["viewable"] is True
    assert f"/api/share/{token}/view" in client.get(f"/share/{token}").text
    answer = client.get(f"/api/share/{token}/view")
    assert (answer.status_code, answer.content) == (200, PDF)
    assert answer.headers["content-type"] == "application/pdf"
    assert answer.headers["content-disposition"].startswith("inline")
    assert client.get(f"/api/share/{token}/view").status_code == 410  # that was the only look


@pytest.mark.parametrize("content", [b"<html><script>alert(1)</script>", b"<svg xmlns='http://www.w3.org/2000/svg'/>"])
def test_nothing_that_could_run_is_shown(client, world, content):
    Path(world.record.processed_file_path).write_bytes(content)
    token = _link(client, world)
    assert client.get(f"/api/share/{token}/info").json()["viewable"] is False
    assert client.get(f"/api/share/{token}/view").status_code == 415
    assert client.get(f"/api/share/{token}/download").headers["content-disposition"].startswith("attachment")


def test_looking_needs_the_password_too(client, world):
    token = _link(client, world, password="geheim")
    assert client.get(f"/api/share/{token}/info").json()["viewable"] is False
    assert client.get(f"/api/share/{token}/view").status_code in (401, 403)


# --------------------------------------------------------------------------------------------------------- in a browser


@pytest.fixture(scope="module")
def browser():
    with launch_browser() as started:
        yield started


def test_in_a_browser(client, db_session, world, server, browser) -> None:
    """Send a mail with a link, make a link at the storage, copy nothing by hand, end both."""
    shots = os.environ.get("SEND_SHOTS")
    with signed_in(client, "alice", "de"), live_app(client) as address:
        page = browser.new_context(base_url=address, locale="de-DE", device_scale_factor=2).new_page()
        page.set_default_timeout(15_000)
        page.route(lambda url: not url.startswith(address), lambda route: route.abort())
        problems: list[str] = []
        page.on("pageerror", lambda error: problems.append(str(error)))

        def shot(name: str) -> None:
            if shots:
                page.screenshot(path=f"{shots}/{name}.png", full_page=True)

        page.goto(f"/files/{world.record.id}")
        page.get_by_role("link", name="Per E-Mail oder Link schicken").click()
        page.get_by_label("An", exact=True).fill("steuer@kanzlei.example")
        shot("form")
        page.get_by_label("Als Link zu DocuElevate").check()
        page.get_by_role("button", name="Jetzt abschicken").click()
        page.get_by_text("Die Mail an steuer@kanzlei.example ist unterwegs.").wait_for()
        assert "https://docs.example.com/share/" in server.wait_for("steuer@kanzlei.example").get_content()
        page.get_by_label("Wohin führt der Link?").select_option(label="Meine Dropbox")
        page.get_by_role("button", name="Link machen").click()
        page.get_by_role("link", name="https://box.example/s/1").wait_for()
        shot("done")
        page.set_viewport_size({"width": 390, "height": 844})
        assert page.evaluate("document.documentElement.scrollWidth") <= 390
        shot("phone")
        for left in (1, 0):
            page.get_by_role("button", name="Link beenden").first.click()
            page.wait_for_function(
                "left => [...document.querySelectorAll('button')].filter(b => b.textContent === 'Link beenden').length === left",
                arg=left,
            )
        page.goto("/account/shared-links")
        assert problems == []
    assert len(Shelf.ended) == 1
