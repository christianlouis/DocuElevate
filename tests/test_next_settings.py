"""Settings of the new interface, how post comes in and where it goes (#1859, #1860)."""

import json
from datetime import datetime, timedelta, timezone

import pytest

from app.config import settings
from app.models import (
    FileProcessingStep,
    FileRecord,
    InboundAddress,
    InboundMail,
    MobileDevice,
    NotificationPlan,
    PrivacyRuleModel,
    SharedLink,
    UserImapAccount,
    UserIntegration,
    UserProfile,
)
from app.services.scan_apps import create_connection
from app.utils.post_routes import moment
from tests.browser import launch_browser
from tests.live_app import live_app
from tests.next_pages import make_letter, make_tribe, signed_in

PATHS = ("/account", "/account/post-in", "/account/post-out")
NOW = datetime.now(timezone.utc)

pytestmark = pytest.mark.integration


@pytest.fixture
def tribe(client, db_session, monkeypatch):
    # A run that crosses midnight must not take the time of its start for "today".
    monkeypatch.setitem(globals(), "NOW", datetime.now(timezone.utc))
    monkeypatch.delenv("UI_INTERFACE_MODE", raising=False)
    monkeypatch.setattr(settings, "ui_interface_mode", "optional")
    monkeypatch.setattr(settings, "multi_user_enabled", True)
    monkeypatch.setattr(settings, "auth_enabled", True)
    monkeypatch.setattr(settings, "reminder_time_zone", "UTC")
    monkeypatch.setattr(settings, "inbound_mail_address_pattern", "{name}@post.example")
    monkeypatch.setattr(settings, "inbound_mail_secret", "s" * 40)
    make_tribe(db_session, "sonntag", {"anna": "Anna", "ben": "Ben"}, admin="anna")
    make_tribe(db_session, "other", {"zoe": "Zoe"}, admin="zoe")


@pytest.fixture(scope="module")
def browser():
    with launch_browser() as instance:
        yield instance


def _add(db, row):
    db.add(row)
    db.commit()
    return row


def _storage(db, owner="anna", name="Annas Dropbox", kind="DROPBOX", **fields) -> UserIntegration:
    fields.setdefault("config", json.dumps({"folder": "/Post"}))
    row = UserIntegration(owner_id=owner, name=name, integration_type=kind, direction="DESTINATION", **fields)
    return _add(db, row)


def _source(db, owner="anna", name="Scans", kind="WATCH_FOLDER", **fields) -> UserIntegration:
    return _add(db, UserIntegration(owner_id=owner, name=name, integration_type=kind, direction="SOURCE", **fields))


def _open(client, path, user="anna", **options) -> str:
    with signed_in(client, user, name=user.title(), email=f"{user}@example.com", **options):
        answer = client.get(path)
    assert answer.status_code == 200, path
    return " ".join(answer.text.split())


@pytest.mark.parametrize(
    ("path", "classic"),
    [
        ("/account", "/account/profile"),
        ("/account/post-in", "/integrations"),
        ("/account/post-out", "/integrations"),
    ],
)
def test_every_way_back_leads_to_the_classic_page(client, tribe, monkeypatch, path, classic):
    assert 'id="ui-rescue"' in _open(client, path)
    with signed_in(client, "anna"):
        answer = client.get(path + "?ui=classic", follow_redirects=False)
        assert (answer.status_code, answer.headers["location"]) == (302, classic + "?ui=classic")
    with signed_in(client, "anna", interface="classic"):
        assert client.get(path, follow_redirects=False).headers["location"] == classic

    def broken(*_):
        raise RuntimeError("broken")

    monkeypatch.setattr("app.views.next_settings.tribe_people", broken)
    with signed_in(client, "anna"):
        assert client.get(path, follow_redirects=False).headers["location"] == classic


def test_settings_of_a_new_account(client, tribe):
    html = _open(client, "/account", user="zoe")
    for text in (
        "Only what you add yourself",
        "Only to DocuElevate",
        "For your own letters",
        "No rule. You decide for each letter.",
        "None is active",
    ):
        assert text in html
    assert 'class="warn"' not in html


def test_settings_say_what_applies(client, db_session, tribe, monkeypatch):
    monkeypatch.setattr(settings, "email_host", "mail.example")
    for name in ("Scans", "Office", "Garage", "Attic"):
        _source(db_session, name=name)
    _source(db_session, name="Switched off", is_active=False)
    _storage(db_session)
    _add(db_session, NotificationPlan(owner_id="anna", digest_hour=6, push_enabled=False))
    for name, enabled in (("Doctor", True), ("Old", False)):
        _add(
            db_session,
            PrivacyRuleModel(owner_id="anna", name=name, rule_type="filename", pattern="x", enabled=enabled),
        )
    db_session.query(UserProfile).filter_by(user_id="anna").update(
        {"ai_processing_enabled": False, "preferred_theme": "dark", "contact_email": "anna@home.example"}
    )
    letter = make_letter(db_session, "anna", "Letter")
    links = (
        {},
        {"expires_at": NOW + timedelta(days=1), "max_views": 2, "view_count": 1},
        {"expires_at": NOW - timedelta(days=1)},
        {"max_views": 1, "view_count": 1},
        {"is_active": False},
    )
    for number, fields in enumerate(links):
        _add(db_session, SharedLink(token=f"t{number}", file_id=letter, owner_id="anna", **fields))

    html = _open(client, "/account")
    for text in (
        "Scans, Office, Garage and 1 more",
        "Annas Dropbox",
        "For 2 people",
        "Anna, anna@home.example",
        "One email a day at 06:00, only when a question is open<",
        "New interface, dark",
        "1 rule automatically makes letters private",
        "Does not read your letters",
        "2 are active",
        'href="/account/api-tokens"',
        'href="/account/delete"',
        'href="/setup/overview"',
    ):
        assert text in html, text
    assert "Switched off" not in html
    assert "Ben" not in html


def _waiting(db, owner, storage, count) -> None:
    for number in range(count):
        letter = make_letter(db, owner, f"{owner} waits {number}", processed_file_path="/w/letter.pdf")
        _add(
            db,
            FileProcessingStep(
                file_id=letter,
                step_name=f"upload_to_user_integration_{storage.id}",
                status="pending",
                error_message="destination_paused:auth",
            ),
        )


def test_a_stopped_storage_is_told_to_its_owner_and_the_admins_only(client, db_session, tribe):
    paused = {"paused_at": NOW, "paused_reason": "auth", "last_error": "invalid_grant token-123"}
    bens = _storage(db_session, "ben", "Bens OneDrive", "ONEDRIVE", **paused)
    _storage(db_session, "zoe", "Zoes Dropbox", **paused)
    _waiting(db_session, "ben", bens, 3)
    sentence = "is not accepting documents at the moment: the sign-in has expired."

    settings_page, out = _open(client, "/account"), _open(client, "/account/post-out")
    for html in (settings_page, out):
        assert f"Bens OneDrive of Ben {sentence}" in html
        assert "Zoes" not in html
        assert "token-123" not in html
    assert "3 letters are waiting and will be filed automatically when the pause ends." in out
    assert "Ben has to take care of it." in out
    assert "Fix it" not in out

    own = _open(client, "/account/post-out", user="ben")
    assert f"Bens OneDrive {sentence}" in own
    assert "Fix it" in own

    # Ben is not an admin: what stops at Anna's is hers.
    _storage(db_session, "anna", "Annas Dropbox", **paused)
    assert "Annas" not in _open(client, "/account/post-out", user="ben")
    assert "2 storage destinations are not accepting documents at the moment." in _open(client, "/account")


def test_borrowed_storage_names_the_person_who_can_fix_it(client, db_session, tribe):
    _storage(db_session, "ben", "Bens folder", paused_at=NOW, paused_reason="quota", credentials_owner_id="anna")
    assert "Anna has to take care of it." in _open(client, "/account/post-out", user="ben")
    assert "Fix it" in _open(client, "/account/post-out")


def test_post_in_shows_the_last_arrival(client, db_session, tribe):
    works = _source(db_session, name="Scans", last_used_at=NOW)
    _source(db_session, name="Silent folder", last_used_at=NOW)
    _source(db_session, name="Broken box", kind="IMAP", last_error="LOGIN failed for secret-user")
    _add(db_session, UserImapAccount(owner_id="anna", name="Mailbox", host="mail.example", username="a", password="x"))
    _source(db_session, "ben", "Bens folder")
    make_letter(db_session, "anna", "Scan", source_integration_id=works.id)
    db_session.query(FileRecord).update({"created_at": datetime(2026, 3, 4, 8, 0, tzinfo=timezone.utc)})
    address = _add(db_session, InboundAddress(owner_id="anna", name="anna", local_part="anna"))
    midnight = NOW.replace(hour=0, minute=0, second=0, microsecond=0)
    for key, state, at in (("1", "done", midnight - timedelta(hours=1)), ("2", "held", NOW)):
        _add(
            db_session,
            InboundMail(
                address_id=address.id, owner_id="anna", provider="p", message_key=key, state=state, received_at=at
            ),
        )
    for token in ("a", "b"):
        _add(db_session, MobileDevice(owner_id="anna", device_name="Annas iPhone", push_token=token))
    for owner in ("anna", "ben"):
        create_connection(db_session, owner, f"Scan app of {owner}")

    html = _open(client, "/account/post-in")
    lines = {
        "Scans": "Last post March 04, 2026",
        "Silent folder": "Nothing has arrived here yet",
        "Broken box": "The last attempt did not work",
        "Mailbox": "Nothing has arrived here yet",
        "anna@post.example": "Last post yesterday at 23:00",
        "Annas iPhone": "Last connected today at",
        "Scan app of anna": "Not used yet",
    }
    for name, now in lines.items():
        line = html.split(f"<strong>{name}</strong>")[1].split("</a>")[0]
        assert now in line, name
    assert html.count("<strong>Annas iPhone</strong>") == 1
    assert "secret-user" not in html
    assert "Bens folder" not in html
    assert "Scan app of ben" not in html
    assert html.count('href="/account/scan-apps"') == 2  # the connection and the way to add one
    assert "Your own email address" not in html  # she has one


def test_post_out_shows_the_last_delivery(client, db_session, tribe):
    _storage(db_session, last_used_at=NOW, credentials="very-secret")
    _storage(db_session, name="Nextcloud", kind="NEXTCLOUD", config=json.dumps({"url": "https://u:pw@cloud.example"}))
    _storage(db_session, name="For a project", config=json.dumps({"project_ids": [1]}))
    _storage(db_session, name="Search index", kind="VECTOR_DATABASE")
    db_session.query(UserProfile).filter_by(user_id="anna").update({"topic_folders": json.dumps(["Haus", "Schule"])})
    make_letter(db_session, "anna", "Letter", processed_file_path="/work/processed/2026-12-23 Letter.pdf")
    make_letter(db_session, "ben", "Private", processed_file_path="/work/processed/Bens secret.pdf")
    html = _open(client, "/account/post-out")
    assert "Dropbox › Post. Last filed today at" in html
    assert "Nextcloud › cloud.example. Nothing has been filed here yet" in html
    assert "Haus, Schule" in html
    assert "Most recently: 2026-12-23 Letter.pdf" in html
    for text in ("very-secret", "u:pw", "For a project", "Search index", "Bens secret", "/work/processed"):
        assert text not in html


def test_letters_that_were_not_filed_have_a_line(client, db_session, tribe):
    storage = _storage(db_session)
    letter = make_letter(db_session, "anna", "Letter", processed_file_path="/w/letter.pdf")
    for name, status in (("check_text", "success"), (f"upload_to_user_integration_{storage.id}", "failure")):
        _add(db_session, FileProcessingStep(file_id=letter, step_name=name, status=status))
    line = _open(client, "/account/post-out").split('href="/attention/delivery"')
    assert len(line) == 2
    assert "1 letter" in line[1]


def test_without_accounts_the_pages_open(client, monkeypatch):
    monkeypatch.delenv("UI_INTERFACE_MODE", raising=False)
    monkeypatch.setattr(settings, "ui_interface_mode", "default_new")
    client.cookies.clear()
    for path in PATHS:
        assert 'id="ui-rescue"' in client.get(path).text, path


def test_moment_uses_the_zone_of_the_installation(monkeypatch):
    monkeypatch.setattr(settings, "reminder_time_zone", "Europe/Berlin")
    now = datetime(2026, 12, 23, 23, 30, tzinfo=timezone.utc)  # already the 24th in Berlin
    assert moment(datetime(2026, 12, 23, 23, 10), now).day == "today"
    assert moment(datetime(2026, 12, 23, 22, 10, tzinfo=timezone.utc), now).day == "yesterday"
    assert moment(datetime(2026, 12, 21, 12, 0, tzinfo=timezone.utc), now).day == "date"
    assert moment(None) is None


@pytest.mark.parametrize("width", [360, 390, 768, 1280])
def test_fits_and_works_in_a_browser(client, db_session, tribe, browser, width):
    paused = {"paused_at": NOW, "paused_reason": "auth"}
    _storage(db_session, "ben", "Bens OneDrive with a rather long name for a small phone", "ONEDRIVE", **paused)
    _storage(db_session, last_used_at=NOW)
    _source(db_session, name="A-very-long-name-without-any-space-in-it-that-has-to-break-somewhere")
    _add(db_session, InboundAddress(owner_id="anna", name="anna", local_part="anna"))
    small = """() => [...document.querySelectorAll('main a, main button, main summary')].filter(e => {
        const box = e.getBoundingClientRect();
        return e.checkVisibility() && (box.height < 44 || box.width < 44);
    }).map(e => e.outerHTML.slice(0, 120))"""
    problems: list[str] = []
    with signed_in(client, "anna", name="Anna"), live_app(client) as address:
        context = browser.new_context(viewport={"width": width, "height": 800}, permissions=["clipboard-write"])
        context.set_default_timeout(8000)
        page = context.new_page()
        page.on("pageerror", lambda error: problems.append(str(error)))
        for path in PATHS:
            page.goto(address + path)
            if path == "/account":
                page.locator("summary").click()
                assert page.get_by_role("link", name="API tokens").is_visible()
            if path == "/account/post-in":
                page.get_by_role("button", name="Copy").click()
                page.locator("#notice", has_text="Copied").wait_for()
            assert page.evaluate("document.documentElement.scrollWidth") <= width, path
            assert page.evaluate(small) == [], path
    assert problems == []
