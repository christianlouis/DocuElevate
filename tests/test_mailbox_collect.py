"""Collecting attachments from a mailbox that was connected by signing in (#1536)."""

import re
from datetime import datetime, timedelta, timezone
from email import message_from_bytes
from email.message import EmailMessage
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.config import settings
from app.database import Base, get_db
from app.models import ImapPipelineCursor, ImapScanCursor, UserImapAccount, UserIntegration
from app.services.mailbox_preview import MailboxUnavailable, preview_mailbox
from app.utils import mail_collect, mail_oauth
from app.utils.allowed_types import ALL_CATEGORIES, get_allowed_types_for_categories
from app.utils.encryption import encrypt_value
from app.utils.imap_bodystructure import attachment_parts, joined_metadata, metadata_uid_and_structure
from app.utils.mail_collect import MailRules, skip_reason, text_is_document

pytestmark = pytest.mark.usefixtures("public_hosts")

_OWNER = "alice@example.com"
_OTHER = "bob@example.com"
_SINCE = datetime(2026, 11, 24, tzinfo=timezone.utc)
_RULES = MailRules(since=_SINCE, own_address=_OWNER)

_LETTER = (
    "Rechnung Nr. 4711\n\nSehr geehrte Frau Beispiel,\n\nfür die Reparatur Ihrer Heizung am 03.12.2026 berechnen wir "
    "Ihnen 184,50 EUR. Bitte überweisen Sie den Betrag innerhalb von 14 Tagen auf unser Konto.\n\n"
    "Mit freundlichen Grüßen\nHeizungsbau Muster\n"
)


# ---------------------------------------------------------------------------
# What counts as a document
# ---------------------------------------------------------------------------


@pytest.mark.unit
class TestTextRules:
    @pytest.mark.parametrize("encoding", ["utf-8", "utf-8-sig", "cp1252", "utf-16"])
    def test_letters_are_documents(self, encoding):
        assert text_is_document("rechnung.txt", _LETTER.encode(encoding))

    def test_an_english_order_is_a_document(self):
        text = (
            "Order confirmation\n\nThank you for your order of December 3, 2026. We will ship two shelves to your "
            "home address within five working days. The total is $129.00 and will be charged to your card.\n"
        )
        assert text_is_document("note.txt", text.encode())

    @pytest.mark.parametrize(
        "text",
        [
            "",
            "Rechnung vom 03.12.2026, 12,00 EUR",  # too short to be worth a document
            "Viele Grüße\n" + "Diese Nachricht ist vertraulich und nur für den Empfänger bestimmt. " * 5,
            "2026-12-03 10:00:01 INFO order 17 received, 12.00 EUR\n" * 20,
            "invoice_dir = /srv/invoices\nstart = 2026-12-03\nmax_amount = 12.00 EUR\n" * 5,
            "Received: from mx by mail; 3 Dec 2026\nX-Order: 1\nMessage-ID: <invoice@x>\n" * 4,
        ],
    )
    def test_junk_is_not(self, text):
        assert not text_is_document("datei.txt", text.encode())

    def test_binary_and_huge_files_are_not(self):
        assert not text_is_document("rechnung.txt", _LETTER.encode() + b"\x00" * 10)
        assert not text_is_document("rechnung.txt", _LETTER.encode() * 2000)


@pytest.mark.unit
@pytest.mark.parametrize(
    ("name", "mime", "size", "embedded", "expected"),
    [
        ("Rechnung.pdf", "application/pdf", 900, False, None),
        ("Vertrag.docx", "application/octet-stream", 900, False, None),
        ("Umsatz.csv", "text/plain", 900, False, None),
        ("IMG_1.jpg", "image/jpeg", 2_000_000, True, None),
        ("beleg.png", "image/png", 90_000, False, None),
        ("image001.png", "image/png", 90_000, True, "picture"),
        ("logo.gif", "image/gif", 4_000, False, "picture"),
        ("ATT00001.txt", "text/plain", 900, False, "generated"),
        ("ATT00001.htm", "text/html", 900, False, "generated"),
        ("notiz.txt", "text/plain", 900, False, "text"),
        ("app.unknown", "text/plain", 900, False, "text"),
    ],
)
def test_skip_reason(name, mime, size, embedded, expected):
    assert skip_reason(name, mime, size, embedded=embedded, payload=None) == expected


@pytest.mark.unit
@pytest.mark.parametrize(
    ("sender", "to", "expected"),
    [
        ("Alice <ALICE@example.com>", "shop@example.net", True),
        ("alice@example.com", "Alice <alice@example.com>", False),
        ("shop@example.net", "alice@example.com", False),
        ("alice@example.com", "", True),
    ],
)
def test_sent_mail_is_left_out_but_mail_to_oneself_is_not(sender, to, expected):
    message = EmailMessage()
    message["From"], message["To"] = sender, to
    assert mail_collect.sent_by_owner(message, _OWNER) is expected


@pytest.mark.unit
def test_imap_date_is_english_and_accounts_without_a_day_have_no_rules():
    assert mail_collect.imap_date(datetime(2026, 12, 3)) == "03-Dec-2026"
    assert mail_collect.rules_for(SimpleNamespace(collect_since=None)) is None


# ---------------------------------------------------------------------------
# BODYSTRUCTURE
# ---------------------------------------------------------------------------


def _parts(structure: bytes):
    return attachment_parts(structure)


@pytest.mark.unit
class TestAttachmentParts:
    def test_nested_multiparts_and_encoded_names(self):
        structure = (
            b'((("TEXT" "PLAIN" ("CHARSET" "utf-8") NIL NIL "7BIT" 10 1 NIL NIL NIL NIL)'
            b'("TEXT" "HTML" NIL NIL NIL "7BIT" 10 1 NIL NIL NIL NIL) "ALTERNATIVE" ("BOUNDARY" "b") NIL NIL)'
            b'("IMAGE" "PNG" ("NAME" "image001.png") "<cid@x>" NIL "BASE64" 4000 NIL ("INLINE" NIL) NIL)'
            b'("APPLICATION" "PDF" NIL NIL NIL "BASE64" 8000 NIL '
            b'("ATTACHMENT" ("FILENAME*" "utf-8\'\'K%C3%BCndigung.pdf")) NIL)'
            b'("TEXT" "PLAIN" ("NAME" "=?utf-8?Q?B=C3=BCro.txt?=") NIL NIL "QUOTED-PRINTABLE" 300 5 NIL NIL NIL)'
            b' "MIXED" ("BOUNDARY" "a") NIL NIL)'
        )
        found = [(p.section, p.filename, p.size, p.embedded) for p in _parts(structure)]
        assert found == [
            ("2", "image001.png", 3000, True),
            ("3", "Kündigung.pdf", 6000, False),
            ("4", "Büro.txt", 300, False),
        ]

    def test_attachments_of_a_forwarded_mail(self):
        structure = (
            b'(("TEXT" "PLAIN" NIL NIL NIL "7BIT" 1 1 NIL NIL NIL)'
            b'("MESSAGE" "RFC822" NIL NIL NIL "7BIT" 900 (NIL NIL NIL NIL NIL NIL NIL NIL NIL NIL) '
            b'(("TEXT" "PLAIN" NIL NIL NIL "7BIT" 1 1 NIL NIL NIL)'
            b'("APPLICATION" "PDF" ("NAME" "a.pdf") NIL NIL "BASE64" 40 NIL NIL NIL) "MIXED" NIL NIL NIL) 20 NIL NIL NIL)'
            b' "MIXED" NIL NIL NIL)'
        )
        assert [(p.section, p.filename) for p in _parts(structure)] == [("2.2", "a.pdf")]

    def test_a_mail_that_is_only_a_pdf(self):
        structure = b'("APPLICATION" "PDF" ("NAME" "scan.pdf") NIL NIL "BASE64" 40 NIL NIL NIL NIL)'
        assert [(p.section, p.filename) for p in _parts(structure)] == [("1", "scan.pdf")]

    def test_names_sent_as_literals(self):
        data = [
            (b'1 (UID 7 BODYSTRUCTURE ("APPLICATION" "PDF" ("NAME" {9}', b'a "b".pdf'),
            b') NIL NIL "BASE64" 40 NIL NIL NIL NIL))',
        ]
        (item,) = joined_metadata(data)
        uid, structure = metadata_uid_and_structure(item)
        assert uid == 7
        assert _parts(structure)[0].filename == 'a "b".pdf'

    @pytest.mark.parametrize("broken", [b"", b"(", b"()", b'("TEXT")', b"(((((", b'(("A" "B"))'])
    def test_broken_answers_are_reported_as_unreadable(self, broken):
        assert _parts(broken) is None


# ---------------------------------------------------------------------------
# A mailbox that refuses every change
# ---------------------------------------------------------------------------


def _mail(sender, *attachments, to=_OWNER, subject="Post") -> bytes:
    message = EmailMessage()
    message["From"], message["To"], message["Subject"] = sender, to, subject
    message["Date"] = "Thu, 03 Dec 2026 10:00:00 +0100"
    message["Message-ID"] = f"<{abs(hash((sender, subject)))}@example.net>"
    message.set_content("Hallo")
    for name, mime, payload in attachments:
        main, sub = mime.split("/")
        message.add_attachment(payload, maintype=main, subtype=sub, filename=name)
    return message.as_bytes()


def _structure(raw: bytes) -> bytes:
    """Describe a mail the way an IMAP server does."""

    def one(part):
        if part.is_multipart():
            return b"(" + b"".join(one(p) for p in part.get_payload()) + b' "MIXED" NIL NIL NIL)'
        name = part.get_filename()
        size = len(part.get_payload())
        lines = b" 1" if part.get_content_maintype() == "text" else b""
        disposition = f'("ATTACHMENT" ("FILENAME" "{name}"))'.encode() if name else b"NIL"
        encoding = (part.get("Content-Transfer-Encoding") or "7bit").upper()
        kind = f'"{part.get_content_maintype()}" "{part.get_content_subtype()}"'.upper()
        return f'({kind} NIL NIL NIL "{encoding}" {size}'.encode() + lines + b" NIL " + disposition + b" NIL NIL)"

    return one(message_from_bytes(raw))


class FakeMailbox:
    """The IMAP commands DocuElevate uses, on a few mails. Anything that would change the mailbox fails the test."""

    def __init__(self, mails: dict[int, bytes], old: tuple[int, ...] = ()):
        self.mails, self.old, self.commands = mails, set(old), []

    def __call__(self, *_args, **_kwargs):
        return self

    def authenticate(self, *_args):
        return "OK", []

    def list(self, *_args):
        return "OK", [rb'(\HasNoChildren \All) "/" "[Gmail]/All Mail"']

    def select(self, folder, readonly=False):
        assert readonly is True, "the mailbox must be opened read-only"
        self.folder = folder
        return "OK", [b"1"]

    def response(self, name):
        return name, [{"UIDVALIDITY": b"9", "UIDNEXT": str(max(self.mails) + 1).encode()}[name]]

    def uid(self, command, *args):
        self.commands.append((command, *args))
        assert command in {"search", "fetch"}, f"{command} would change the mailbox"
        if command == "search":
            uids = sorted(self.mails)
            if "SINCE" in args:
                uids = [u for u in uids if u not in self.old]
            if "UID" in args:
                low, high = map(int, args[args.index("UID") + 1].split(":"))
                uids = [u for u in uids if low <= u <= high]
            return "OK", [" ".join(map(str, uids)).encode()]
        uids, what = [int(u) for u in (args[0].decode() if isinstance(args[0], bytes) else args[0]).split(",")], args[1]
        assert "BODY[" not in what, "reading without PEEK marks a mail as read"
        if "BODYSTRUCTURE" in what:
            return "OK", [b"1 (UID %d BODYSTRUCTURE %s)" % (u, _structure(self.mails[u])) for u in uids]
        raw = self.mails[uids[0]]
        section = re.search(r"PEEK\[(\d+)\]", what)
        if section:
            raw = message_from_bytes(raw).get_payload()[int(section[1]) - 1].get_payload().encode()
        return "OK", [(b"1 (X {1}", raw), b")"]

    def noop(self):
        return "OK", []

    def close(self):
        return "OK", []

    def logout(self):
        return "BYE", []

    def shutdown(self):
        return None

    def __getattr__(self, name):
        raise AssertionError(f"unexpected IMAP command: {name}")


@pytest.fixture()
def mailbox():
    pdf = b"%PDF-1.4 x"
    return FakeMailbox(
        {
            1: _mail("old@example.net", ("alt.pdf", "application/pdf", pdf + b"1")),
            2: _mail("Shop <shop@example.net>", ("Rechnung.pdf", "application/pdf", pdf + b"2"), subject="Rechnung"),
            3: _mail("friend@example.net", ("notiz.txt", "text/plain", b"bis morgen")),
            4: _mail("firma@example.net", ("brief.txt", "text/plain", _LETTER.encode())),
            5: _mail(_OWNER, ("gesendet.pdf", "application/pdf", pdf + b"5"), to="x@example.net"),
            6: _mail("a@example.net", ("logo.png", "image/png", b"\x89PNG" + b"0" * 500)),
            7: _mail("b@example.net", ("Liste.xlsx", "application/octet-stream", b"PK" + b"0" * 99)),
            8: _mail("c@example.net"),
        },
        old=(1,),
    )


_COLLECTED = ["Liste.xlsx", "brief.txt", "Rechnung.pdf"]


def _preview(mailbox, **changes):
    options = {
        "host": "imap.gmail.com",
        "port": 993,
        "username": _OWNER,
        "secret": mail_oauth.XOAuth2Credential("token"),
        "rules": _RULES,
        "categories": ALL_CATEGORIES,
    }
    with patch("app.services.mailbox_preview.imaplib.IMAP4_SSL", mailbox):
        return preview_mailbox(**{**options, **changes})


@pytest.mark.unit
class TestPreview:
    def test_lists_documents_newest_first_and_counts_the_rest(self, mailbox):
        result = _preview(mailbox)
        assert [d["filename"] for d in result["documents"]] == _COLLECTED
        assert result["count"] == 3
        assert result["documents"][-1]["sender"] == "Shop"
        assert result["documents"][-1]["subject"] == "Rechnung"
        assert result["left_out"] == {"picture": 1, "text": 1}
        assert [d["filename"] for d in result["left_out_texts"]] == ["notiz.txt"]
        assert (result["mails"], result["checked"], result["complete"]) == (7, 7, True)
        assert mailbox.folder == '"[Gmail]/All Mail"'

    def test_a_full_mailbox_is_shown_in_part(self, mailbox):
        result = _preview(mailbox, budget_seconds=0)
        assert result["complete"] is False
        assert result["checked"] == 0

    def test_private_hosts_are_refused(self, mailbox, monkeypatch):
        monkeypatch.setattr("app.services.mailbox_preview.is_private_ip", lambda _host: True)
        with pytest.raises(MailboxUnavailable):
            _preview(mailbox)
        assert mailbox.commands == []

    def test_connection_errors_have_one_type(self):
        with pytest.raises(MailboxUnavailable):
            _preview(MagicMock(side_effect=OSError("no route")))


# ---------------------------------------------------------------------------
# The poller
# ---------------------------------------------------------------------------


@pytest.fixture()
def engine():
    eng = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(bind=eng)
    yield eng
    Base.metadata.drop_all(bind=eng)


@pytest.fixture()
def session(engine):
    s = sessionmaker(bind=engine)()
    yield s
    s.close()


def _account(session, *, auth=mail_oauth.AUTH_GOOGLE, owner=_OWNER, **values) -> UserImapAccount:
    provider = mail_oauth.provider_for(auth)
    fields = {
        "owner_id": owner,
        "name": "Post",
        "host": provider.imap_host if provider else "imap.example.net",
        "username": owner,
        "auth_type": auth,
        "is_active": False,
        "oauth_access_token": encrypt_value("access"),
        "oauth_refresh_token": encrypt_value("refresh"),
        "oauth_token_expires_at": datetime.now(timezone.utc) + timedelta(hours=1),
        **values,
    }
    account = UserImapAccount(**fields)
    session.add(account)
    session.commit()
    session.refresh(account)
    return account


def _poll(engine, mailbox, handed_over):
    from app.tasks import imap_tasks

    with (
        patch.object(imap_tasks, "_get_db_session", side_effect=sessionmaker(bind=engine)),
        patch.object(imap_tasks, "record_poll_success"),
        patch.object(imap_tasks, "_pump_pipeline_account"),
        patch.object(imap_tasks, "_historical_payload_admission_available", return_value=True),
        patch.object(imap_tasks.imaplib, "IMAP4_SSL", mailbox),
        patch("app.imap_pipeline.SessionLocal", sessionmaker(bind=engine)),
        patch("app.tasks.imap_intake.prepare_imap_attachment", side_effect=lambda **kw: handed_over.append(kw)),
    ):
        imap_tasks._pull_user_imap_accounts()


@pytest.mark.unit
class TestPoller:
    def test_collects_what_the_preview_showed_and_changes_nothing(self, session, engine, mailbox):
        account = _account(session, is_active=True, collect_since=_SINCE, delete_after_process=True)
        handed_over = []
        _poll(engine, mailbox, handed_over)
        session.refresh(account)
        assert account.last_error is None
        assert sorted(kw["filename"] for kw in handed_over) == sorted(_COLLECTED)
        assert all("ai_off" not in kw for kw in handed_over)
        # Second round: the start is remembered and no mail is read twice.
        mailbox.commands.clear()
        _poll(engine, mailbox, handed_over)
        assert len(handed_over) == 3
        assert ("search", None, "SINCE", "24-Nov-2026") not in mailbox.commands

    def test_ai_switch_of_the_mailbox_travels_with_the_documents(self, session, engine, mailbox):
        _account(session, is_active=True, collect_since=_SINCE, ai_processing=False)
        handed_over = []
        _poll(engine, mailbox, handed_over)
        assert len(handed_over) == 3
        assert all(kw["ai_off"] is True for kw in handed_over)

    def test_a_mailbox_that_waits_for_the_choice_is_not_opened(self, session, engine, mailbox):
        _account(session)
        _poll(engine, mailbox, [])
        assert mailbox.commands == []

    def test_an_empty_period_starts_with_the_next_mail(self, session, engine, mailbox):
        mailbox.old = set(mailbox.mails)
        _account(session, is_active=True, collect_since=_SINCE)
        _poll(engine, mailbox, [])
        assert session.query(ImapScanCursor.last_uid).scalar() == 8

    def test_pipeline_starts_at_the_chosen_day(self, session, engine, mailbox, monkeypatch):
        from app.config import settings
        from app.models import ImapMessageLedger

        monkeypatch.setattr(settings, "imap_pipeline_enabled", True)
        _account(session, is_active=True, collect_since=_SINCE)
        _poll(engine, mailbox, [])
        assert sorted(row.uid for row in session.query(ImapMessageLedger)) == [2, 3, 4, 5, 6, 7, 8]
        assert session.query(ImapPipelineCursor).count() == 2

    def test_pipeline_download_uses_the_same_rules(self, session):
        from app.imap_pipeline_download import _account_from_ref

        with patch("app.imap_pipeline_download._user_account_secret", return_value="x"):
            account = _account(session, is_active=True, collect_since=_SINCE, delete_after_process=True)
            found = _account_from_ref(session, f"user_{_OWNER}_{account.id}")
            assert found["delete_after_process"] is False
            assert found["gmail_apply_labels"] is False
            assert found["categories"] == ALL_CATEGORIES
            assert found["rules"].own_address == _OWNER
            account.collect_since = None
            session.commit()
            before = _account_from_ref(session, f"user_{_OWNER}_{account.id}")
        assert before["delete_after_process"] is True
        assert before["gmail_apply_labels"] is True
        assert before["rules"] is None

    def test_an_ended_sign_in_is_asked_about_once(self, session, engine, mailbox, monkeypatch):
        from app.config import settings

        monkeypatch.setattr(settings, "google_drive_client_id", "id")
        monkeypatch.setattr(settings, "google_drive_client_secret", "secret")
        account = _account(
            session,
            is_active=True,
            collect_since=_SINCE,
            oauth_token_expires_at=datetime.now(timezone.utc) - timedelta(hours=1),
        )
        refused = MagicMock(status_code=400)
        refused.json.return_value = {"error": "invalid_grant"}
        with patch("app.utils.mail_oauth.requests.post", return_value=refused) as post:
            for _ in range(3):
                _poll(engine, mailbox, [])
        assert post.call_count == 1
        session.refresh(account)
        assert account.last_error == mail_oauth.expired_message("google")
        assert mailbox.commands == []


@pytest.mark.unit
def test_other_mailboxes_keep_taking_every_text(tmp_path):
    from app.tasks.imap_tasks import fetch_attachments_and_enqueue

    mimes, extensions = get_allowed_types_for_categories(ALL_CATEGORIES)
    message = message_from_bytes(_mail("a@example.net", ("notiz.txt", "text/plain", b"kurz")))
    with patch("app.tasks.imap_intake.prepare_imap_attachment") as prepare:
        assert fetch_attachments_and_enqueue(
            message, effective_mime_types=mimes, effective_extensions=extensions, ingestion_prefix="x"
        )
    assert prepare.call_count == 1


@pytest.mark.unit
@pytest.mark.parametrize("ai_off", [True, False])
def test_the_document_itself_keeps_the_ai_block(engine, session, tmp_path, monkeypatch, ai_off):
    from app.config import settings
    from app.models import FileRecord
    from app.tasks import imap_intake

    monkeypatch.setattr(settings, "workdir", str(tmp_path))
    monkeypatch.setattr(imap_intake, "SessionLocal", sessionmaker(bind=engine))
    monkeypatch.setattr(imap_intake.process_imap_intake, "apply_async", MagicMock())
    task = MagicMock()
    task.apply.return_value.result = {"status": "ok"}
    monkeypatch.setattr(imap_intake, "process_document", task)
    intake = imap_intake.prepare_imap_attachment(
        owner_id=None,
        source_integration_id=None,
        idempotency_key="k",
        filename="a.pdf",
        payload=b"%PDF",
        mime_type="application/pdf",
        is_pdf=True,
        ai_off=ai_off,
    )
    assert imap_intake.process_imap_intake.apply(args=[intake]).result["status"] == "completed"
    assert session.query(FileRecord.ai_source_locked).scalar() is ai_off


# ---------------------------------------------------------------------------
# API
# ---------------------------------------------------------------------------


@pytest.fixture()
def api(engine):
    from app.api.imap_accounts import _get_owner_id
    from app.main import app

    def override_db():
        s = sessionmaker(bind=engine)()
        try:
            yield s
        finally:
            s.close()

    who = SimpleNamespace(owner=_OWNER)
    app.dependency_overrides[get_db] = override_db
    app.dependency_overrides[_get_owner_id] = lambda: who.owner
    with TestClient(app, base_url="http://localhost", raise_server_exceptions=False) as client:
        who.client = client
        yield who
    app.dependency_overrides.clear()


@pytest.mark.integration
class TestApi:
    def test_preview_then_switch_on(self, api, session, mailbox):
        account = _account(session)
        with patch("app.services.mailbox_preview.imaplib.IMAP4_SSL", mailbox):
            shown = api.client.post(f"/api/imap-accounts/{account.id}/preview")
        assert shown.status_code == 200
        assert (shown.json()["count"], shown.json()["days"]) == (3, 30)
        session.refresh(account)
        assert account.is_active is False
        assert account.collect_since is None

        started = api.client.post(f"/api/imap-accounts/{account.id}/collect", json={"ai_processing": False})
        assert started.status_code == 200
        body = started.json()
        assert (body["is_active"], body["ai_processing"], body["needs_choice"]) == (True, False, False)
        session.refresh(account)
        age = datetime.now(timezone.utc) - mail_collect.rules_for(account).since
        assert timedelta(days=29, hours=23) < age < timedelta(days=30, hours=1)

    @pytest.mark.parametrize("path", ["preview", "collect"])
    def test_other_people_and_password_mailboxes_get_404(self, api, session, path):
        theirs = _account(session, owner=_OTHER)
        password = _account(session, auth="password", password=encrypt_value("x"))
        for account in (theirs, password):
            assert api.client.post(f"/api/imap-accounts/{account.id}/{path}", json={}).status_code == 404
        session.refresh(theirs)
        assert theirs.is_active is False

    def test_a_mailbox_that_does_not_answer(self, api, session):
        account = _account(session)
        with patch("app.services.mailbox_preview.imaplib.IMAP4_SSL", side_effect=OSError("secret detail")):
            answer = api.client.post(f"/api/imap-accounts/{account.id}/preview")
        assert answer.status_code == 502
        assert "secret detail" not in answer.text

    def test_switching_on_without_the_preview_never_reads_everything(self, api, session):
        account = _account(session)
        assert api.client.put(f"/api/imap-accounts/{account.id}", json={"is_active": True}).status_code == 200
        session.refresh(account)
        assert account.is_active is True
        assert account.collect_since is not None

    def test_pausing_keeps_the_day_and_deleting_mails_is_refused(self, api, session):
        account = _account(session, is_active=True, collect_since=_SINCE)
        url = f"/api/imap-accounts/{account.id}"
        assert api.client.put(url, json={"is_active": False}).json()["needs_choice"] is False
        assert api.client.put(url, json={"is_active": True}).json()["collect_since"].startswith("2026-11-24")
        assert api.client.put(url, json={"delete_after_process": True}).status_code == 422
        assert api.client.put(url, json={"ai_processing": False}).json()["ai_processing"] is False

    def test_ai_switch_is_refused_for_password_mailboxes(self, api, session):
        account = _account(session, auth="password", password=encrypt_value("x"))
        assert api.client.put(f"/api/imap-accounts/{account.id}", json={"ai_processing": False}).status_code == 422


@pytest.mark.integration
class TestDisconnect:
    @pytest.fixture(autouse=True)
    def _no_drive_of_the_instance(self, monkeypatch):
        monkeypatch.setattr(settings, "google_drive_refresh_token", "")

    def _delete(self, api, account, status=200):
        with patch("app.utils.mail_oauth.requests.post", return_value=MagicMock(status_code=status)) as post:
            assert api.client.delete(f"/api/imap-accounts/{account.id}").status_code == 204
        return post

    @pytest.mark.parametrize("status", [200, 400])
    def test_google_access_is_ended(self, api, session, status, caplog):
        post = self._delete(api, _account(session), status)
        assert post.call_args.args[0] == mail_oauth.GOOGLE_REVOKE_URL
        assert post.call_args.kwargs["data"] == {"token": "refresh"}
        assert session.query(UserImapAccount).count() == 0
        assert "token=refresh" not in caplog.text

    def test_google_drive_keeps_working(self, api, session):
        account = _account(session)
        session.add(
            UserIntegration(
                owner_id=_OWNER, name="Drive", direction="DESTINATION", integration_type="GOOGLE_DRIVE", config="{}"
            )
        )
        session.commit()
        self._delete(api, account).assert_not_called()
        assert session.query(UserImapAccount).count() == 0

    def test_google_drive_of_the_instance_keeps_working(self, api, session, monkeypatch):
        monkeypatch.setattr(settings, "google_drive_refresh_token", "drive")
        self._delete(api, _account(session)).assert_not_called()

    def test_microsoft_has_nothing_to_end(self, api, session):
        self._delete(api, _account(session, auth=mail_oauth.AUTH_MICROSOFT)).assert_not_called()
