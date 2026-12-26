"""Emergency folder for trusted people (#1543): asking, refusing, the waiting period, and what the links show."""

import datetime as dt
import re
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.config import Settings, settings
from app.middleware.csrf import EMERGENCY_PATH
from app.models import (
    AttentionItem,
    AuditLog,
    Branding,
    EmergencyContact,
    EmergencyDocument,
    EmergencyFolder,
    FileRecord,
    InAppNotification,
    Tribe,
    UserProfile,
)
from app.services import emergency_folder as folder
from app.tasks.emergency_folder import advance_emergency_folders
from app.utils import trash
from app.utils.answer_links import csrf_proof
from app.utils.attention_events import _payload
from app.utils.attention_items import AlreadyAnswered, NotAllowed, answer_question, describe, visible_items
from app.utils.document_transfer import transfer
from app.utils.log_masking import mask_feed_path
from app.views.account_nav import ACCOUNT_AREA_NAV
from tests.test_attention_items import _file, db  # noqa: F401 - db is a fixture
from tests.test_branding import _fresh_look  # noqa: F401 - forgets the look after each test

OWNER, FRIEND = "christian", "vera@example.org"
API = "/api/emergency-folder"


@pytest.fixture(autouse=True)
def _settings(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(settings, "public_base_url", "http://localhost")
    monkeypatch.setattr(settings, "session_secret", "0123456789abcdef0123456789abcdef")
    monkeypatch.setattr(settings, "email_host", "mail.example.org")
    # The production setup: sharing is off, the emergency folder works without it.
    monkeypatch.setattr(settings, "feature_sharing", False)
    monkeypatch.setattr(settings, "rate_limiting_enabled", False)
    monkeypatch.setattr(settings, "workdir", str(tmp_path))


@pytest.fixture
def person(db: Session):  # noqa: F811
    """Who is signed in; tests change ``person["id"]``."""
    db.add(UserProfile(user_id=OWNER, display_name="Christian", contact_email="christian@example.org"))
    db.commit()
    signed_in = {"id": OWNER}
    user = lambda _request: {"sub": signed_in["id"], "email": f"{signed_in['id']}@example.org"}  # noqa: E731
    with patch("app.auth.get_current_user", side_effect=user):
        yield signed_in


@pytest.fixture
def mails():
    """Collect mails as ``(address, subject, text)`` instead of sending them."""
    sent: list[tuple[str, str, str]] = []

    def send(subject, _html, plain, recipient, **_options):
        sent.append((recipient, subject, plain))

    with patch("app.utils.local_auth._smtp_send", side_effect=send), patch.object(folder, "_notify"):
        yield sent


def _token(mails: list, to: str = FRIEND) -> str:
    text = next(text for address, _, text in reversed(mails) if address == to and "/emergency/" in text)
    return re.findall(r"/emergency/([\w-]{20,})", text)[-1]


def _pdf(db: Session, tmp: str, **extra) -> FileRecord:  # noqa: F811
    record = _file(db, **extra)
    path = Path(tmp) / f"{record.id}.pdf"
    path.write_bytes(b"%PDF-1.4 " + str(record.id).encode())
    record.processed_file_path = str(path)
    db.commit()
    return record


def _name(client: TestClient, db: Session, mails: list) -> tuple[EmergencyContact, str]:  # noqa: F811
    response = client.post(f"{API}/contacts", json={"name": "Vera", "email": FRIEND})
    assert response.status_code == 201, response.text
    return db.query(EmergencyContact).one(), _token(mails)


def _post(client: TestClient, token: str, action: str, proof: str | None = None):
    data = {"csrf_token": csrf_proof(token) if proof is None else proof}
    return client.post(f"/emergency/{token}/{action}", data=data, follow_redirects=False)


def _later(db: Session, contact: EmergencyContact, **ago: float) -> None:  # noqa: F811
    """Move the whole request into the past."""
    delta = dt.timedelta(**ago)
    for field in ("requested_at", "opens_at", "opened_at", "closes_at", "access_sent_at", "refused_at"):
        if value := getattr(contact, field):
            setattr(contact, field, value - delta)
    db.commit()


def _open(client: TestClient, db: Session, mails: list) -> tuple[EmergencyContact, str, str]:  # noqa: F811
    """Return the trusted person with an open folder, the lasting and the document token."""
    contact, token = _name(client, db, mails)
    _post(client, token, "ask")
    db.refresh(contact)
    _later(db, contact, days=7, minutes=1)
    assert folder.advance(db)["opened"] == 1
    db.refresh(contact)
    return contact, token, _token(mails)


# ── The way through ──────────────────────────────────────────────────────────


@pytest.mark.parametrize("interface", ["off", "default_new"])
def test_whole_way(client: TestClient, db: Session, person, mails, tmp_path, monkeypatch, interface) -> None:  # noqa: F811
    monkeypatch.setattr(settings, "ui_interface_mode", interface)
    record = _pdf(db, tmp_path, is_private=True, document_title="Patientenverfügung")
    other = _pdf(db, tmp_path, document_title="Steuerbescheid")
    assert client.put(f"{API}/documents/{record.id}").json() == {"inside": True}
    contact, token = _name(client, db, mails)
    assert token not in (contact.token_hash, contact.access_hash) and len(mails) == 1

    page = client.get(f"/emergency/{token}")
    assert page.status_code == 200 and "Patientenverfügung" not in page.text
    assert page.headers["referrer-policy"] == "no-referrer" and page.headers["cache-control"] == "no-store"
    assert ('data-interface="next"' in page.text) == (interface == "default_new")
    db.refresh(contact)
    assert contact.status == "idle"  # looking asks for nothing

    assert _post(client, token, "ask").status_code == 303
    db.refresh(contact)
    assert contact.status == "waiting"
    assert abs(folder._utc(contact.opens_at) - folder._now() - dt.timedelta(days=7)) < dt.timedelta(minutes=1)
    address, subject, text = mails[-1]
    assert address == "christian@example.org" and "Vera" in subject and "http://localhost/a/" in text
    item = db.get(AttentionItem, contact.attention_item_id)
    assert [i.id for i in visible_items(db, OWNER)] == [item.id] and not item.agent_may_answer

    assert folder.advance(db) == dict.fromkeys(("told", "reminded", "opened", "sent", "closed"), 0)
    assert "Patientenverfügung" not in client.get(f"/emergency/{token}").text
    assert client.get(f"/emergency/{token}/files/{record.id}").status_code == 404

    _later(db, contact, days=6, hours=1)
    assert folder.advance(db)["reminded"] == 1
    assert folder.advance(db)["reminded"] == 0
    assert mails[-1][0] == "christian@example.org"

    _later(db, contact, days=1)
    assert folder.advance(db)["opened"] == 1
    db.refresh(contact)
    db.refresh(item)
    assert (contact.status, item.state) == ("open", "expired")
    assert {mail[0] for mail in mails[-2:]} == {FRIEND, "christian@example.org"}

    access = _token(mails)
    assert access != token
    page = client.get(f"/emergency/{access}")
    assert "Patientenverfügung" in page.text and "Steuerbescheid" not in page.text
    shown = client.get(f"/emergency/{access}/files/{record.id}")
    assert shown.content.startswith(b"%PDF") and shown.headers["content-disposition"].startswith("inline")
    saved = client.get(f"/emergency/{access}/files/{record.id}?download=true")
    assert saved.headers["content-disposition"].startswith("attachment")
    assert client.get(f"/emergency/{access}/files/{other.id}").status_code == 404
    # The lasting link still shows no document.
    assert "Patientenverfügung" not in client.get(f"/emergency/{token}").text
    assert client.get(f"/emergency/{token}/files/{record.id}").status_code == 404
    actions = {row.action for row in db.query(AuditLog)}
    assert {"emergency_ask", "emergency_folder_viewed", "emergency_document_opened"} <= actions

    _later(db, contact, days=folder.OPEN_DAYS)
    assert client.get(f"/emergency/{access}").status_code == 404  # at once, not only when the clock ran
    assert folder.advance(db)["closed"] == 1
    db.refresh(contact)
    assert contact.status == "idle" and contact.access_hash is None


def test_page_has_the_look_of_the_instance(client: TestClient, db: Session, person, mails) -> None:  # noqa: F811
    _, token = _name(client, db, mails)
    db.add(Branding(scope="instance", product_name="Acme Archive", accent="#0f766e"))
    db.commit()
    page = client.get(f"/emergency/{token}").text
    assert "data-brand" in page and "<title>Acme Archive - " in page
    assert "<title>Acme Archive - " in client.get("/emergency/wrong").text


def test_owner_refuses_from_the_mail(client: TestClient, db: Session, person, mails) -> None:  # noqa: F811
    contact, token = _name(client, db, mails)
    _post(client, token, "ask")
    answer = re.search(r"/a/([\w-]+)", mails[-1][2]).group(1)
    assert "Vera" in client.get(f"/a/{answer}").text
    done = client.post(f"/a/{answer}", data={"answer_key": "emergency_refuse", "csrf_token": csrf_proof(answer)})
    assert done.status_code == 200
    db.refresh(contact)
    assert contact.status == "refused" and mails[-1][0] == FRIEND
    _later(db, contact, days=8)
    db.refresh(contact)
    contact.refused_at = folder._now()
    db.commit()
    assert folder.advance(db)["opened"] == 0
    assert _post(client, token, "ask").status_code == 303
    db.refresh(contact)
    assert contact.status == "refused"  # not again on the same day
    _later(db, contact, hours=25)
    _post(client, token, "ask")
    db.refresh(contact)
    assert contact.status == "waiting" and contact.refused_at is None


def test_only_one_of_refusal_and_opening_wins(client: TestClient, db: Session, person, mails) -> None:  # noqa: F811
    contact, token = _name(client, db, mails)
    _post(client, token, "ask")
    db.refresh(contact)
    item_id = contact.attention_item_id
    _later(db, contact, days=8)
    assert folder.open_folder(db, contact) and not folder.open_folder(db, contact)
    with pytest.raises(AlreadyAnswered):
        answer_question(db, item_id, "emergency_refuse", OWNER, "web")
    # On the page the owner can still close it, and the documents are gone at once.
    access = _token(mails)
    assert client.get(f"/emergency/{access}").status_code == 200
    assert client.post(f"{API}/contacts/{contact.id}/refuse").status_code == 200
    assert client.get(f"/emergency/{access}").status_code == 404
    assert client.post(f"{API}/contacts/{contact.id}/refuse").status_code == 409


def test_owner_opens_at_once(client: TestClient, db: Session, person, mails) -> None:  # noqa: F811
    contact, token = _name(client, db, mails)
    assert client.post(f"{API}/contacts/{contact.id}/open").status_code == 409  # nobody asked
    _post(client, token, "ask")
    assert client.post(f"{API}/contacts/{contact.id}/open").status_code == 200
    db.refresh(contact)
    assert contact.status == "open" and db.get(AttentionItem, contact.attention_item_id).state == "answered"
    assert mails[-1][0] == FRIEND


# ── Nothing opens behind the owner's back ────────────────────────────────────


def test_waiting_starts_only_when_the_owner_was_told(client: TestClient, db: Session, person, mails) -> None:  # noqa: F811
    contact, token = _name(client, db, mails)
    with patch("app.utils.local_auth._smtp_send", side_effect=OSError("down")):
        _post(client, token, "ask")
        db.refresh(contact)
        assert (contact.status, contact.opens_at) == ("requested", None)
        assert db.query(AttentionItem).count() == 0
        _later(db, contact, days=60)
        assert folder.advance(db)["opened"] == 0
    assert folder.advance(db)["told"] == 1
    db.refresh(contact)
    assert contact.status == "waiting" and folder._utc(contact.opens_at) > folder._now() + dt.timedelta(days=6)


def test_without_mail_nobody_can_be_named(client: TestClient, db: Session, person, mails, monkeypatch) -> None:  # noqa: F811
    monkeypatch.setattr(settings, "email_host", None)
    assert client.post(f"{API}/contacts", json={"name": "Vera", "email": FRIEND}).status_code == 409
    assert db.query(EmergencyContact).count() == 0 and not mails
    assert client.get(API).json()["mail_ready"] is False


def test_failed_link_mail_changes_nothing(client: TestClient, db: Session, person, mails) -> None:  # noqa: F811
    contact, token = _name(client, db, mails)
    with patch("app.utils.local_auth._smtp_send", side_effect=OSError("down")):
        assert client.post(f"{API}/contacts", json={"name": "Uli", "email": "uli@example.org"}).status_code == 409
        assert client.post(f"{API}/contacts/{contact.id}/resend").status_code == 409
    assert db.query(EmergencyContact).count() == 1
    assert client.get(f"/emergency/{token}").status_code == 200
    assert client.post(f"{API}/contacts/{contact.id}/resend").status_code == 200
    assert client.get(f"/emergency/{token}").status_code == 404
    assert client.get(f"/emergency/{_token(mails)}").status_code == 200


def test_lost_access_mail_is_sent_again(client: TestClient, db: Session, person, mails) -> None:  # noqa: F811
    contact, token = _name(client, db, mails)
    _post(client, token, "ask")
    db.refresh(contact)
    _later(db, contact, days=8)
    with patch("app.utils.local_auth._smtp_send", side_effect=OSError("down")):
        assert folder.advance(db)["opened"] == 1
    db.refresh(contact)
    assert contact.status == "open" and contact.access_sent_at is None
    assert folder.advance(db)["sent"] == 1
    first = _token(mails)
    count = len(mails)
    _post(client, token, "resend")
    assert len(mails) == count  # too soon
    _later(db, contact, minutes=11)
    _post(client, token, "resend")
    assert client.get(f"/emergency/{first}").status_code == 404
    assert client.get(f"/emergency/{_token(mails)}").status_code == 200


def test_blocked_owner_and_switched_off_feature(client: TestClient, db: Session, person, mails, monkeypatch) -> None:  # noqa: F811
    contact, token, access = _open(client, db, mails)
    profile = db.query(UserProfile).filter_by(user_id=OWNER).one()
    profile.is_blocked = True
    db.commit()
    assert client.get(f"/emergency/{access}").status_code == client.get(f"/emergency/{token}").status_code == 404
    profile.is_blocked = False
    db.commit()
    monkeypatch.setattr(settings, "feature_emergency_folder", False)
    assert client.get(f"/emergency/{access}").status_code == client.get(API).status_code == 404
    assert client.get("/account/emergency-folder").status_code == 404
    assert advance_emergency_folders.run() == {}


def test_emergency_folder_is_on_by_default_and_in_the_menu_without_sharing(monkeypatch) -> None:
    monkeypatch.delenv("FEATURE_EMERGENCY_FOLDER", raising=False)
    assert Settings().feature_emergency_folder is True
    entries = {item.key: item for section in ACCOUNT_AREA_NAV for item in section.items}
    assert entries["emergency_folder"].enabled() is True
    assert entries["shared_links"].enabled() is False
    monkeypatch.setattr(settings, "feature_emergency_folder", False)
    assert entries["emergency_folder"].enabled() is False


def test_forged_form_and_unknown_link(client: TestClient, db: Session, person, mails) -> None:  # noqa: F811
    contact, token = _name(client, db, mails)
    assert _post(client, token, "ask", proof="wrong").status_code == 403
    db.refresh(contact)
    assert contact.status == "idle"
    unknown = client.get("/emergency/" + "x" * 43)
    assert client.delete(f"{API}/contacts/{contact.id}").status_code == 200
    gone = client.get(f"/emergency/{token}")
    assert unknown.status_code == gone.status_code == 404 and unknown.text == gone.text


def test_withdraw(client: TestClient, db: Session, person, mails) -> None:  # noqa: F811
    contact, token = _name(client, db, mails)
    _post(client, token, "ask")
    _post(client, token, "withdraw")
    db.refresh(contact)
    assert contact.status == "idle" and visible_items(db, OWNER) == []


def test_later_never_hides_the_question_past_the_last_day(client: TestClient, db: Session, person, mails) -> None:  # noqa: F811
    client.put(API, json={"wait_days": 3, "note": ""})
    contact, token = _name(client, db, mails)
    _post(client, token, "ask")
    db.refresh(contact)
    item, _ = answer_question(db, contact.attention_item_id, "later_7d", OWNER, "app")
    assert folder._utc(item.snooze_until) <= folder._utc(contact.opens_at) - dt.timedelta(hours=23)


def test_question_is_the_owners_alone(client: TestClient, db: Session, person, mails) -> None:  # noqa: F811
    contact, token = _name(client, db, mails)
    _post(client, token, "ask")
    db.refresh(contact)
    item = db.get(AttentionItem, contact.attention_item_id)
    with pytest.raises(NotAllowed):
        answer_question(db, item.id, "emergency_refuse", "julia", "web")
    with pytest.raises(NotAllowed):
        answer_question(db, item.id, "emergency_refuse", OWNER, "mcp")
    assert describe(db, item, "de")[0] == "Vera bittet um deinen Notfallordner. Liegt ein Notfall vor?"
    assert "Vera" not in _payload(db, item)["question"]


# ── What the folder holds ────────────────────────────────────────────────────


def test_only_own_documents(client: TestClient, db: Session, person, mails) -> None:  # noqa: F811
    mine = _file(db, document_title="Vollmacht Bank")
    theirs = _file(db, owner="julia", is_private=False, document_title="Vollmacht Auto")
    db.commit()
    found = client.get(f"{API}/candidates", params={"q": "vollmacht"}).json()["documents"]
    assert [one["file_id"] for one in found] == [mine.id]
    for method in (client.get, client.put):
        assert method(f"{API}/documents/{theirs.id}").status_code == 404
    client.put(f"{API}/documents/{mine.id}")
    contact, _ = _name(client, db, mails)

    for other in ("julia", "mallory"):  # the same Tribe, and another one
        person["id"] = other
        state = client.get(API).json()
        assert state["documents"] == state["contacts"] == []
        assert client.put(f"{API}/documents/{mine.id}").status_code == 404
        client.delete(f"{API}/documents/{mine.id}")
        assert client.delete(f"{API}/contacts/{contact.id}").status_code == 404
        for action in ("open", "refuse", "resend"):
            assert client.post(f"{API}/contacts/{contact.id}/{action}").status_code == 404
    assert db.query(EmergencyDocument).count() == db.query(EmergencyContact).count() == 1


def test_documents_are_checked_on_every_view(client: TestClient, db: Session, person, mails, tmp_path) -> None:  # noqa: F811
    locked, given, binned, old, fine = (_pdf(db, tmp_path, document_title=f"Titel-{i}") for i in range(5))
    new = _pdf(db, tmp_path, document_title="Titel-neu")
    for record in (locked, given, binned, old, fine):
        assert client.put(f"{API}/documents/{record.id}").status_code == 200
    _, _, access = _open(client, db, mails)
    locked.protection_level = "E"
    given.owner_id = "julia"
    binned.deleted_at = folder._now()
    old.superseded_by_id = new.id
    db.commit()
    db.expire_all()
    text = client.get(f"/emergency/{access}").text
    assert [name for name in re.findall(r"Titel-\w+", text) if name] and "Titel-4" in text and "Titel-neu" in text
    for name in ("Titel-0", "Titel-1", "Titel-2", "Titel-3"):
        assert name not in text
    for record in (locked, given, binned):
        assert client.get(f"/emergency/{access}/files/{record.id}").status_code == 404
    assert client.get(f"/emergency/{access}/files/{old.id}").content.endswith(str(new.id).encode())


def test_level_e_cannot_be_added(client: TestClient, db: Session, person) -> None:  # noqa: F811
    record = _file(db, protection_level="E")
    db.commit()
    assert client.put(f"{API}/documents/{record.id}").status_code == 409


def test_deleting_and_handing_over_take_documents_out(client: TestClient, db: Session, person) -> None:  # noqa: F811
    first, second = _file(db), _file(db)
    db.commit()
    for record in (first, second):
        client.put(f"{API}/documents/{record.id}")
    with patch("app.tasks.agent_sidecar.queue_property_index"):
        trash.delete_permanently(db, [first])
    transfer(db, [second], actor_id=OWNER, tribe=db.get(Tribe, "family"), target_id="julia", visibility="private")
    db.commit()
    assert db.query(EmergencyDocument).count() == 0


def test_active_content_is_only_downloaded(client: TestClient, db: Session, person, mails, tmp_path) -> None:  # noqa: F811
    record = _file(db, mime_type="text/html")
    path = tmp_path / "x.html"
    path.write_text("<script>1</script>")
    record.processed_file_path = str(path)
    db.commit()
    client.put(f"{API}/documents/{record.id}")
    _, _, access = _open(client, db, mails)
    response = client.get(f"/emergency/{access}/files/{record.id}")
    assert response.headers["content-disposition"].startswith("attachment")


# ── The owner's page ─────────────────────────────────────────────────────────


def test_settings_and_note(client: TestClient, db: Session, person, mails) -> None:  # noqa: F811
    assert client.get(API).json()["wait_days"] == 7
    assert client.put(API, json={"wait_days": 0, "note": ""}).status_code == 409
    saved = client.put(API, json={"wait_days": 14, "note": "Ruf Uli an <b>"}).json()
    assert (saved["wait_days"], saved["note"]) == (14, "Ruf Uli an <b>")
    assert "Uli" not in db.query(EmergencyFolder).one().note
    _, _, access = _open_after(client, db, mails, 14)
    assert "Ruf Uli an &lt;b&gt;" in client.get(f"/emergency/{access}").text


def _open_after(client: TestClient, db: Session, mails: list, days: int):  # noqa: F811
    contact, token = _name(client, db, mails)
    _post(client, token, "ask")
    db.refresh(contact)
    _later(db, contact, days=days - 1)
    assert folder.advance(db)["opened"] == 0
    _later(db, contact, days=1, minutes=1)
    assert folder.advance(db)["opened"] == 1
    return contact, token, _token(mails)


@pytest.mark.parametrize(
    "body",
    [
        {"name": " ", "email": FRIEND},
        {"name": "Vera", "email": "vera"},
        {"name": "Vera", "email": "a@example.org,b@example.org"},
        {"name": "Vera", "email": "CHRISTIAN@example.org"},
    ],
)
def test_bad_people(client: TestClient, db: Session, person, mails, body) -> None:  # noqa: F811
    assert client.post(f"{API}/contacts", json=body).status_code == 409
    assert not mails


def test_people_are_limited_and_unique(client: TestClient, db: Session, person, mails) -> None:  # noqa: F811
    codes = [
        client.post(f"{API}/contacts", json={"name": "V", "email": f"v{i}@example.org"}).status_code
        for i in (0, 0, 1, 2, 3, 4, 5)
    ]
    assert codes == [201, 409, 201, 201, 201, 201, 409]


def test_page_and_start_page(client: TestClient, db: Session, person, mails) -> None:  # noqa: F811
    assert client.get("/account/emergency-folder").status_code == 200
    contact, token = _name(client, db, mails)
    with patch("app.views.general.get_current_user", return_value={"sub": OWNER}, create=True):
        assert "Someone asks for your emergency folder" not in client.get("/").text
        _post(client, token, "ask")
        assert "Someone asks for your emergency folder" in client.get("/").text


def test_owner_gets_a_notification(client: TestClient, db: Session, person) -> None:  # noqa: F811
    with (
        patch("app.utils.local_auth._smtp_send"),
        patch("app.utils.user_notification.dispatch_user_notification") as dispatch,
    ):
        contact = folder.add_contact(db, OWNER, "Vera", FRIEND)
        assert folder.ask(db, contact)
    assert dispatch.call_args.args[:2] == (OWNER, folder.EVENT) and "Vera" in dispatch.call_args.args[2]
    assert db.query(InAppNotification).count() == 0


def test_secrets_stay_out_of_logs_and_csrf_covers_only_these_pages() -> None:
    assert mask_feed_path("GET /emergency/abc123/files/4") == "GET /emergency/[REDACTED]/files/4"
    assert mask_feed_path("/account/emergency-folder") == "/account/emergency-folder"
    for path in ("/emergency/abc", "/emergency/abc/ask", "/emergency/abc/files/3"):
        assert EMERGENCY_PATH.fullmatch(path)
    for path in ("/api/emergency-folder", "/account/emergency-folder", "/emergency/abc/other"):
        assert not EMERGENCY_PATH.fullmatch(path)


def test_request_is_a_decision_card(client, db, person, mails):  # noqa: F811
    contact, token = _name(client, db, mails)
    _post(client, token, "ask")
    db.refresh(contact)
    html = client.get("/attention/cards?kind=emergency").text
    assert "The emergency folder stays closed." in html
    assert f"Opens on {folder.when(contact.opens_at, 'en')}" in html
    assert 'href="/account/emergency-folder"' in html
