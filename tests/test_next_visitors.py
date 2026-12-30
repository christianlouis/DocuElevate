"""Pages for people without an account, and the first setup, in the new interface (#1863)."""

import datetime as dt
import json
import re
from pathlib import Path
from unittest.mock import patch

import pytest

from app.config import settings
from app.models import (
    AttentionAnswerLink,
    FileRecord,
    SharedLink,
    Tribe,
    TribeInvitation,
    TribeMembership,
    UserIntegration,
    UserProfile,
)
from app.services.tribe_invitations import hash_token
from app.utils import answer_links
from app.utils.attention_items import produce_review
from tests.browser import launch_browser
from tests.live_app import live_app
from tests.next_pages import make_letter, make_tribe, signed_in
from tests.test_attention_items import _review

ENGLISH = json.loads(Path("frontend/translations/en.json").read_text(encoding="utf-8"))
NEW = 'data-interface="next"'
"""Every page that extends next/_visitor.html has it, no classic page does."""

WITHOUT_ACCOUNT = ["/login", "/signup", "/verify-email-sent", "/forgot-password", "/forgot-username", "/reset-password"]

pytestmark = pytest.mark.integration


def _open_login(monkeypatch) -> None:
    """Add the sign-in page, which the app only has when it was started with accounts."""
    from app.auth import login
    from app.main import app as application

    routes = list(application.router.routes)
    application.add_api_route("/login", login, methods=["GET"])
    monkeypatch.setattr(application.router, "routes", [application.router.routes[-1], *routes])


@pytest.fixture
def app(client, monkeypatch):
    """The app with accounts, open sign-up and the new interface as the choice of each account."""
    monkeypatch.delenv("UI_INTERFACE_MODE", raising=False)
    monkeypatch.setattr(settings, "ui_interface_mode", "optional")
    monkeypatch.setattr(settings, "multi_user_enabled", True)
    monkeypatch.setattr(settings, "auth_enabled", True)
    monkeypatch.setattr(settings, "allow_local_signup", True)
    monkeypatch.setattr(settings, "email_host", "smtp.example.com")
    monkeypatch.setattr(settings, "home_mode", False)
    monkeypatch.setattr(settings, "public_base_url", "http://localhost")
    _open_login(monkeypatch)
    client.cookies.clear()
    return client


@pytest.fixture
def default_new(app, monkeypatch):
    monkeypatch.setattr(settings, "ui_interface_mode", "default_new")
    return app


@pytest.fixture(scope="module")
def browser():
    with launch_browser() as instance:
        yield instance


def _choose(db, user: str, interface: str | None) -> None:
    profile = db.query(UserProfile).filter_by(user_id=user).one_or_none()
    if profile is None:
        db.add(profile := UserProfile(user_id=user))
    profile.preferred_interface = interface
    db.commit()


def _answer_path(db, owner: str = "anna") -> str:
    record = db.get(FileRecord, make_letter(db, owner, "Water bill"))
    item = produce_review(db, record, _review(db, record))
    db.commit()
    return "/a/" + answer_links.issue_answer_link(db, item, owner).rsplit("/", 1)[1]


def _share_path(db, owner: str = "anna", **fields) -> str:
    letter = make_letter(db, owner, f"Contract {len(fields)}")
    db.add(SharedLink(token="t" * 32, file_id=letter, owner_id=owner, **fields))
    db.commit()
    return "/share/" + "t" * 32


@pytest.mark.parametrize("path", WITHOUT_ACCOUNT)
def test_visitors_get_the_new_pages_only_by_default(app, monkeypatch, path):
    assert NEW not in app.get(path).text
    monkeypatch.setattr(settings, "ui_interface_mode", "default_new")
    page = app.get(path)
    assert page.status_code == 200 and NEW in page.text
    assert NEW not in app.get(path + "?ui=classic").text
    with patch("app.views.base.original_template_response", side_effect=RuntimeError("broken")):
        broken = app.get(path)
    assert broken.status_code == 200 and NEW not in broken.text
    app.cookies.set("ui_interface", "classic")
    assert NEW not in app.get(path).text
    app.cookies.clear()
    monkeypatch.setenv("UI_INTERFACE_MODE", "off")
    assert NEW not in app.get(path).text


@pytest.mark.parametrize("make", [_answer_path, _share_path])
def test_a_link_looks_like_the_account_behind_it(app, db_session, monkeypatch, make):
    path = make(db_session)
    assert NEW not in app.get(path).text  # no choice, and classic is the default
    _choose(db_session, "anna", "next")
    assert NEW in app.get(path).text
    assert NEW not in app.get(path + "?ui=classic").text
    with signed_in(app, "ben", interface="classic"):
        assert NEW not in app.get(path).text  # the choice of the person who looks at it counts first
    app.cookies.clear()
    monkeypatch.setattr(settings, "ui_interface_mode", "default_new")
    _choose(db_session, "anna", "classic")
    assert NEW not in app.get(path).text
    monkeypatch.setattr(settings, "ui_interface_mode", "off")
    _choose(db_session, "anna", "next")
    assert NEW not in app.get(path).text


def test_a_closed_link_does_not_say_whose_it_was(app, db_session):
    answer, share = _answer_path(db_session), _share_path(db_session, is_active=False)
    _choose(db_session, "anna", "next")
    db_session.query(AttentionAnswerLink).one().expires_at = dt.datetime.now(dt.timezone.utc) - dt.timedelta(minutes=1)
    db_session.commit()
    assert app.get(answer).text == app.get("/a/" + "x" * 43).text
    assert NEW not in app.get(share).text


def test_answering_works_without_scripts_and_without_a_session(app, db_session):
    path = _answer_path(db_session)
    _choose(db_session, "anna", "next")
    page = app.get(path)
    assert "<script src" not in page.text and "ui-rescue" not in page.text and "noscript" not in page.text
    assert page.headers["cache-control"] == "no-store" and page.headers["referrer-policy"] == "no-referrer"
    proof = re.search(r'name="csrf_token" value="([^"]+)"', page.text).group(1)
    done = app.post(path, data={"answer_key": "ok", "csrf_token": proof})
    assert NEW in done.text and ENGLISH["answer_link.done_title"] in done.text
    undone = app.post(path + "/undo", data={"csrf_token": proof})
    assert NEW in undone.text and "Your answer was taken back" in undone.text
    for answer in (page, done, undone):
        assert "set-cookie" not in answer.headers


def test_sign_in_form_works_without_scripts(default_new, db_session):
    """With the CSRF check, which the app of the other tests has only when it was started with accounts."""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from starlette.middleware.sessions import SessionMiddleware

    from app.auth import auth, login
    from app.database import get_db
    from app.middleware.csrf import CSRFMiddleware

    small = FastAPI()
    small.add_api_route("/login", login, methods=["GET"])
    small.add_api_route("/auth", auth, methods=["POST"])
    small.dependency_overrides[get_db] = lambda: db_session
    small.add_middleware(CSRFMiddleware, config=settings)
    small.add_middleware(SessionMiddleware, secret_key="a-secret-only-for-this-test")
    with TestClient(small, follow_redirects=False) as visitor:
        page = visitor.get("/login?error=Wrong+password%3Cb%3E").text
        assert NEW in page and "<script src" not in page and "ui-rescue" not in page
        assert "Wrong password&lt;b&gt;" in page
        assert 'href="/forgot-password"' in page and 'href="/signup"' in page
        assert 'method="post" action="/auth"' in page
        token = re.search(r'name="csrf_token" value="(\w{64})"', page).group(1)
        wrong = {"username": "nobody", "password": "wrong"}
        assert visitor.post("/auth", data=wrong).headers["location"] == "/login?error=Invalid+request"
        answer = visitor.post("/auth", data={**wrong, "csrf_token": token})
        assert answer.status_code == 302 and answer.headers["location"].startswith("/login?error=")
        assert "Invalid+request" not in answer.headers["location"]


def test_the_header_shows_the_folder_logo(default_new, db_session):
    """The new interface has the same mark as the favicon, the iPhone app and the website."""
    mark = re.search(r' d="([^"]+)"', Path("frontend/static/logo.svg").read_text(encoding="utf-8")).group(1)
    assert mark in default_new.get("/login").text
    with signed_in(default_new, "anna", name="Anna"):
        assert mark in default_new.get("/").text


def test_sign_up_is_not_offered_when_no_mail_can_be_sent(default_new, monkeypatch):
    monkeypatch.setattr(settings, "email_host", None)
    page = default_new.get("/signup").text
    assert ENGLISH["auth.signup_unavailable"] in page and "data-send" not in page


def test_shared_letter_page_tells_only_what_the_link_may_tell(default_new, db_session):
    soon = dt.datetime(2030, 5, 4, 12, 30)
    path = _share_path(db_session, label="<b>For Ben</b>", max_views=3, view_count=2, expires_at=soon)
    page = default_new.get(path).text
    assert "&lt;b&gt;For Ben&lt;/b&gt;" in page and "Contract 4.pdf" in page
    assert ENGLISH["next.shared.left_one"] in page and '<time datetime="2030-05-04T12:30:00Z">' in page
    assert f'href="/api{path}/download"' in page and "anna" not in page
    assert db_session.query(SharedLink).one().view_count == 2  # looking is not a download
    closed = default_new.get("/share/unknown").text
    assert NEW in closed and ENGLISH["next.shared.closed_title"] in closed


def test_share_page_opens_classic_when_the_database_does_not_answer(app, db_session):
    from sqlalchemy.exc import OperationalError

    path = _share_path(db_session)
    with patch.object(db_session, "query", side_effect=OperationalError("x", {}, Exception())):
        page = app.get(path)
    assert page.status_code == 200 and NEW not in page.text


def test_invitation(app, db_session):
    make_tribe(db_session, "sonntag", {"anna": "Anna", "julia@example.com": "Julia"}, admin="anna")
    invited = db_session.query(TribeMembership).filter_by(user_id="julia@example.com").one()
    token = "invitation-token"
    db_session.add(
        TribeInvitation(
            tenant_id=invited.tenant_id,
            tribe_id="sonntag",
            invitee_id="julia@example.com",
            invited_by="anna",
            role="member",
            token_hash=hash_token(token),
            expires_at=dt.datetime.now(dt.timezone.utc) + dt.timedelta(days=3),
        )
    )
    db_session.commit()
    assert NEW not in app.get(f"/invite/{token}").text
    _choose(db_session, "julia@example.com", "next")
    page = app.get("/invite").text
    assert NEW in page and "Anna invites you to the Tribe “Sonntag”." in page and "<script src" not in page


# ── First setup ──


def _tab(browser):
    page = browser.new_context(viewport={"width": 1280, "height": 900}).new_page()
    page.set_default_timeout(15000)
    return page


def test_first_steps(app, db_session, browser):
    db_session.add(UserProfile(user_id="anna"))
    db_session.commit()
    with signed_in(app, "anna", name="Anna"), live_app(app) as address:
        page = _tab(browser)
        problems = []
        page.on("pageerror", lambda error: problems.append(str(error)))
        page.goto(address + "/onboarding")
        assert page.locator("#display_name").input_value() == "Anna"
        page.locator("[name=space_mode][value=shared]").check()
        page.locator("#tribe_name").fill("Sonntag")
        page.get_by_role("button", name="Continue").click()
        page.get_by_role("heading", name="Choose your plan").wait_for()
        page.locator("[name=subscription_tier]").first.check()
        page.get_by_label("Pay once a year", exact=False).check()
        page.get_by_role("button", name="Continue").click()
        page.get_by_role("heading", name="How does your post get here?").wait_for()
        page.reload()  # goes on where it was
        page.get_by_role("button", name="Back").click()
        page.get_by_role("heading", name="Choose your plan").wait_for()
        assert page.locator("[name=yearly]").is_checked()
        for heading in ("How does your post get here?", "Where should letters be filed?", "That is all"):
            page.get_by_role("button", name="Continue").click()
            page.get_by_role("heading", name=heading).wait_for()
        if page.locator("[name=accepted]").count():
            page.locator("[name=accepted]").check()
        with page.expect_response(lambda answer: answer.url.endswith("/complete")) as done:
            page.get_by_role("button", name="Get started").click()
        assert done.value.status == 200 and problems == []
    db_session.expire_all()
    profile = db_session.query(UserProfile).filter_by(user_id="anna").one()
    journey = json.loads(profile.onboarding_journey_state)
    assert (profile.display_name, profile.onboarding_completed) == ("Anna", True)
    assert (profile.subscription_tier, profile.subscription_billing_cycle) == ("solo", "yearly")
    assert journey["skipped"] == ["destinations", "sources"]
    tribe = db_session.query(Tribe).filter_by(name="Sonntag").one()
    assert db_session.query(TribeMembership).filter_by(tribe_id=tribe.id, user_id="anna").one().role == "admin"


@pytest.mark.parametrize("query", ["", "?ui=classic"])
def test_plans_have_names(app, db_session, query):
    db_session.add(UserProfile(user_id="anna"))
    db_session.commit()
    with signed_in(app, "anna"):
        page = app.get("/onboarding" + query).text
    assert "Solo" in page and "onboarding.tier_" not in page


def test_going_on_without_a_plan_changes_nothing(app, db_session, browser):
    db_session.add(UserProfile(user_id="anna", onboarding_current_step=3, subscription_tier="free"))
    db_session.commit()
    with signed_in(app, "anna", name="Anna"), live_app(app) as address:
        page = _tab(browser)
        page.goto(address + "/onboarding")
        page.get_by_role("button", name="Continue").click()
        page.get_by_role("heading", name="How does your post get here?").wait_for()
    db_session.expire_all()
    assert db_session.query(UserProfile).filter_by(user_id="anna").one().subscription_tier == "free"


def test_taken_tribe_name_is_said_in_plain_words(app, db_session, browser):
    make_tribe(db_session, "sonntag", {"zoe": "Zoe"}, admin="zoe")
    with signed_in(app, "anna", name="Anna"), live_app(app) as address:
        page = _tab(browser)
        page.goto(address + "/onboarding")
        page.locator("[name=space_mode][value=shared]").check()
        page.locator("#tribe_name").fill("Sonntag")
        page.get_by_role("button", name="Continue").click()
        page.get_by_text(ENGLISH["next.first.name_taken"]).wait_for()
    assert db_session.query(TribeMembership).filter_by(tribe_id="sonntag", user_id="anna").count() == 0


@pytest.mark.parametrize("saved, shown", [(1, 2), (4, 5), (7, 8), (8, 8)])
def test_steps_of_the_classic_wizard_go_on_in_the_new_one(app, db_session, saved, shown):
    db_session.add(UserProfile(user_id="anna", onboarding_current_step=saved, is_complimentary=True))
    db_session.add(
        UserIntegration(owner_id="anna", name="Scanner", direction="SOURCE", integration_type="IMAP", is_active=True)
    )
    db_session.add(
        UserIntegration(owner_id="zoe", name="Zoes Box", direction="SOURCE", integration_type="IMAP", is_active=True)
    )
    db_session.commit()
    with signed_in(app, "anna"):
        page = app.get("/onboarding").text
        classic = app.get("/onboarding?ui=classic").text
    assert f'data-start="{shown}"' in page and 'data-step="3"' not in page  # nothing to pay
    assert "Connected: Scanner" in page and "Zoes Box" not in page
    assert "onboardingWizard" in classic


@pytest.mark.parametrize(("button", "sent"), [("next.first.to_post", None), ("welcome.own_action", "guided")])
def test_welcome_of_an_invited_member(app, db_session, browser, button, sent):
    make_tribe(db_session, "sonntag", {"anna": "Anna", "ben": "Ben"}, admin="anna")
    with (
        signed_in(app, "ben"),
        patch("app.views.onboarding.tribe_joined_as_guest", return_value=db_session.get(Tribe, "sonntag")),
        live_app(app) as address,
    ):
        page = _tab(browser)
        page.goto(address + "/onboarding")
        page.get_by_role("heading", name="Welcome, Ben!").wait_for()
        if page.locator("[name=accepted]").count():
            page.locator("[name=accepted]").check()
        with page.expect_response(lambda answer: answer.url.endswith("/complete")) as done:
            page.get_by_role("button", name=ENGLISH[button]).click()
        assert done.value.status == 200
        assert done.value.request.post_data_json["next_step"] == sent


def test_setup_at_home(app, db_session, browser, monkeypatch):
    monkeypatch.setattr(settings, "home_mode", True)
    with (
        signed_in(app, "admin", is_admin=True),
        patch("app.views.onboarding.is_ai_provider_configured", return_value=False),
        live_app(app) as address,
    ):
        page = _tab(browser)
        page.goto(address + "/onboarding")
        page.get_by_role("heading", name="Do you want to use AI?").wait_for()
        provider = page.locator("#provider")
        provider.select_option(index=1)
        assert page.locator("#model option:checked").get_attribute("data-provider") == provider.input_value()
        page.get_by_label("With a model in my own network", exact=False).check()
        assert page.locator("#base_url").is_visible() and not page.locator("#api_key").is_visible()
        page.get_by_label("Without AI", exact=False).check()
        page.get_by_role("button", name="Continue").click()
        page.get_by_role("heading", name="How does your post get here?").wait_for()
        page.get_by_role("button", name="Continue").click()
        page.get_by_role("heading", name="Your first letter").wait_for()
    db_session.expire_all()
    journey = json.loads(db_session.query(UserProfile).filter_by(user_id="admin").one().onboarding_journey_state)
    assert journey["skipped"] == ["ai", "intake"]


# ── In the browser ──


def test_forms_send_and_say_what_happened(default_new, db_session, browser):
    with live_app(default_new) as address:
        page = _tab(browser)
        page.goto(address + "/forgot-password")
        page.locator("#email").fill("nobody@example.com")
        page.get_by_role("button", name="Send reset link").click()
        page.get_by_text("Check your inbox").wait_for()
        assert not page.locator("form").is_visible()

        page.goto(address + "/reset-password?token=wrong")
        page.locator("#new_password").fill("one-password")
        page.locator("#new_password_confirm").fill("another-one")
        page.get_by_role("button", name="Update password").click()
        page.get_by_text("Passwords do not match.").wait_for()
        page.locator("#new_password_confirm").fill("one-password")
        page.get_by_role("button", name="Update password").click()
        page.get_by_text(ENGLISH["password_help.reset_failed"]).wait_for()


def test_shared_letter_with_a_password(default_new, db_session, browser, tmp_path):
    from app.api.shared_links import _hash_password

    path = _share_path(db_session, password_hash=_hash_password("open"))
    file = tmp_path / "letter.pdf"
    file.write_bytes(b"%PDF-1.4 letter")
    with live_app(default_new) as address, patch("app.api.shared_links._resolve_file_path", return_value=str(file)):
        page = _tab(browser)
        page.goto(address + path)
        page.locator("#password").fill("wrong")
        page.get_by_role("button", name="Download").click()
        page.get_by_text("This password is not right. Please try again.").wait_for()
        page.locator("#password").fill("open")
        with page.expect_download() as download:
            page.get_by_role("button", name="Download").click()
        assert download.value.suggested_filename == "Contract 1.pdf"
        assert "open" not in page.url.split("/share/")[1]


@pytest.mark.parametrize("scheme", ["light", "dark"])
@pytest.mark.parametrize("width", [360, 390, 768, 1280])
def test_pages_fit_and_can_be_tapped(default_new, db_session, browser, monkeypatch, width, scheme):
    monkeypatch.setattr("app.auth.OAUTH_CONFIGURED", True)
    paths = [*WITHOUT_ACCOUNT, _answer_path(db_session), _share_path(db_session, label="Donaudampfschifffahrt" * 4)]
    with live_app(default_new) as address:
        page = browser.new_context(viewport={"width": width, "height": 800}, color_scheme=scheme).new_page()
        for path in paths:
            page.goto(address + path)
            _fits(page, path, scheme)
    with signed_in(default_new, "anna", name="Anna"):
        for step in (2, 3, 5, 6, 8):
            profile = db_session.query(UserProfile).filter_by(user_id="anna").one_or_none() or UserProfile(
                user_id="anna"
            )
            profile.onboarding_current_step = step
            db_session.add(profile)
            db_session.commit()
            # One server per step: the last page may still be loading, and it shares the connection with this commit.
            with live_app(default_new) as address:
                page.goto(address + "/onboarding")
                _fits(page, f"step {step}", scheme)


def _fits(page, name: str, scheme: str) -> None:
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth"), name
    assert page.evaluate("document.documentElement.classList.contains('dark')") == (scheme == "dark"), name
    small = page.evaluate(
        """() => [...document.querySelectorAll('main a, main button, main input:not([type=hidden]), main summary, .foot a')]
          .map((one) => one.closest('label.tick, label.option') || one)
          .filter((one) => one.offsetParent && !one.closest('p:not(.links) , .tick span'))
          .filter((one) => { const box = one.getBoundingClientRect(); return box.height < 43.5 || box.width < 43.5; })
          .map((one) => one.outerHTML.slice(0, 90))"""
    )
    assert small == [], name
