"""From "create account" to the first document in the own Dropbox, in a real browser and in German (#1507)."""

import json
import os
import re
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest

from app.config import settings
from app.models import DEFAULT_TENANT_ID, Tenant, UserProfile
from app.utils.subscription import seed_default_plans
from app.utils.tribe_subscriptions import start_solo
from tests.browser import launch_browser
from tests.fresh_installation import ROOT, fresh_installation
from tests.live_app import live_app
from tests.mail_catcher import mail_catcher
from tests.next_pages import make_letter, signed_in
from tests.test_first_run_browser import Person

GERMAN = json.loads(Path("frontend/translations/de.json").read_text(encoding="utf-8"))
MIA, PASSWORD = "mia@example.com", "a-long-own-password"

pytestmark = pytest.mark.integration


@pytest.fixture(scope="module")
def browser():
    with launch_browser() as instance:
        yield instance


class Visitor(Person):
    """Somebody who reads German and signs in at a Dropbox that always says yes."""

    def __init__(self, browser, address: str) -> None:
        super().__init__(browser, address, locale="de-DE")
        self.page.context.route("https://www.dropbox.com/**", self._agree)

    def _agree(self, route) -> None:
        query = parse_qs(urlsplit(route.request.url).query)
        target = f"{query['redirect_uri'][0]}?code=the-code&state={query['state'][0]}"
        route.fulfill(status=302, headers={"Location": target})

    def see(self, name: str) -> None:
        """Keep a picture of the page when ``JOURNEY_PICTURES`` names a folder."""
        if folder := os.environ.get("JOURNEY_PICTURES"):
            self.page.screenshot(path=f"{folder}/{name}.png", full_page=True)

    def button(self, key: str, **values: str) -> None:
        self.page.get_by_role("button", name=GERMAN[key].format(**values)).locator("visible=true").click()

    def title(self, key: str) -> None:
        self.page.get_by_role("heading", name=GERMAN[key]).wait_for()


@pytest.mark.timeout(300)
def test_from_sign_up_to_the_first_document(browser, tmp_path):
    dropbox = tmp_path / "dropbox"
    dropbox.mkdir()
    home = tmp_path / "installation"
    home.mkdir()
    with (
        mail_catcher() as post,
        fresh_installation(
            home,
            HOME_MODE="false",
            UI_INTERFACE_MODE="default_new",
            ALLOW_LOCAL_SIGNUP="true",
            SIGNUP_INVITE_CODES="winter-2026",
            TRIBE_BILLING_ENABLED="true",
            EMAIL_HOST="127.0.0.1",
            EMAIL_PORT=str(post.port),
            EMAIL_USE_TLS="false",
            EMAIL_SENDER="post@example.com",
            DROPBOX_APP_KEY="app-key",
            DROPBOX_APP_SECRET="app-secret",
            DROPBOX_ALLOW_GLOBAL_CREDENTIALS_FOR_INTEGRATIONS="true",
            PYTHONPATH=f"{ROOT}/tests/fake_dropbox:{ROOT}",
            FAKE_DROPBOX=str(dropbox),
        ) as address,
    ):
        mia = Visitor(browser, address)
        page = mia.page

        # 1. The account: code, form, link in the mail.
        page.goto(address + "/signup")
        mia.title("auth.signup_code_title")
        page.locator("input[name=code]").fill("summer")
        mia.button("onboarding.continue")
        page.get_by_text(GERMAN["auth.signup_code_wrong"]).wait_for()
        mia.see("1-code")
        page.locator("input[name=code]").fill("winter-2026")
        mia.button("onboarding.continue")
        mia.title("auth.signup_heading")
        page.locator("input[name=email]").fill(MIA)
        page.locator("input[name=username]").fill("mia")
        page.locator("input[name=password]").fill(PASSWORD)
        page.locator("input[name=password_confirm]").fill(PASSWORD)
        for box in page.locator("input[type=checkbox]").all():
            box.check()
        mia.see("2-konto")
        page.locator("form button[type=submit]").click()
        mia.title("auth.verify_email_heading")
        mail = post.wait_for(MIA)
        assert mail["Subject"] == GERMAN["mail_verify.subject"]
        link = re.search(r"http\S+/verify-email\S+", mail.get_body(("plain",)).get_content())
        assert link is not None
        page.goto(link[0])

        # 2. Alone or with others. Leaving and coming back goes on at the same place.
        page.wait_for_url("**/onboarding")
        mia.title("onboarding.space_heading")
        assert page.locator("input[name=accepted]").count() == 0  # agreed when signing up
        page.get_by_role("radio", name=re.compile(GERMAN["next.first.tribe"])).check()
        page.locator("input[name=tribe_name]").fill("Ahornweg")
        mia.see("3-tribe")
        mia.button("onboarding.continue")

        # 3. The plan.
        mia.title("onboarding.plan_heading")
        page.goto(address + "/logout")
        mia.sign_in(MIA, PASSWORD)
        page.goto(address + "/onboarding")
        mia.title("onboarding.plan_heading")
        mia.see("4-tarif")
        page.locator("input[name=subscription_tier]").nth(1).check()
        mia.button("onboarding.continue")

        # 4. The storage, with one click.
        mia.title("next.first.out_heading")
        mia.see("5-speicher")
        mia.button("next.trial.connect", name="Dropbox")
        page.wait_for_url("**/onboarding")
        page.get_by_text(GERMAN["next.first.connected"].format(names="Dropbox")).wait_for()
        mia.see("6-verbunden")
        mia.button("onboarding.continue")

        # 5. The first document, processed while Mia looks on, and filed in the Dropbox.
        mia.title("next.first.letter_heading")
        mia.see("7-dokument")
        mia.button("onboarding.continue")
        page.wait_for_url("**/upload?onboarding=first-document")
        mia.upload("wasser.pdf", "Wasserrechnung 4711")
        page.wait_for_url("**/files/*/process**")
        mia.see("8-verarbeitung")
        for _ in range(60):
            if any(file.suffix == ".pdf" for file in dropbox.iterdir()):
                break
            page.wait_for_timeout(500)
        assert [file.read_bytes()[:4] for file in dropbox.glob("*.pdf")] == [b"%PDF"]

        # 6. The start page.
        page.goto(address + "/")
        page.wait_for_load_state("networkidle")
        mia.see("9-start")
        assert "/onboarding" not in page.url
        page.get_by_role("heading", name=GERMAN["index.checklist_title"]).wait_for()
        assert page.locator("#setup-checklist .finished").count() == 2  # storage and first document
        assert mia.problems == []


def test_first_document_by_mail(client, db_session, browser, monkeypatch):
    """The page shows the own address and goes on by itself when the letter arrives."""
    for name, value in {
        "ui_interface_mode": "optional",
        "multi_user_enabled": True,
        "tribe_billing_enabled": True,
        "home_mode": False,
        "inbound_mail_address_pattern": "{name}@in.example.com",
        "inbound_mail_secret": "a-secret-that-is-long-enough",
    }.items():
        monkeypatch.setattr(settings, name, value)
    monkeypatch.delenv("UI_INTERFACE_MODE", raising=False)
    seed_default_plans(db_session)
    if db_session.get(Tenant, DEFAULT_TENANT_ID) is None:
        db_session.add(Tenant(id=DEFAULT_TENANT_ID, name="Default"))
    db_session.add(UserProfile(user_id=MIA, display_name="Mia Müller", onboarding_current_step=8))
    db_session.commit()
    assert start_solo(db_session, MIA) is not None
    db_session.commit()

    with signed_in(client, MIA, language="de"), live_app(client) as address:
        page = browser.new_context(locale="de-DE").new_page()
        page.set_default_timeout(15000)
        held: list = []
        page.route("**/static/next/onboarding.js*", held.append)
        page.goto(address + "/onboarding", wait_until="commit")
        go_on = page.get_by_role("button", name=GERMAN["onboarding.continue"]).locator("visible=true")
        go_on.wait_for()
        while not held:
            page.wait_for_timeout(50)
        assert go_on.is_disabled()  # without the script a click would send the form nowhere
        held[0].continue_()
        page.get_by_role("radio", name=re.compile(GERMAN["next.trial.mail"])).check()
        if (box := page.locator("form:not([hidden]) input[name=accepted]")).count():
            box.check()
        go_on.click()
        page.get_by_text(re.compile(r"^mia-muller\S*@in\.example\.com$")).wait_for()
        letter = make_letter(db_session, MIA, "Stromrechnung")
        page.wait_for_url(f"**/files/{letter}/process?onboarding=first-document")
    db_session.expire_all()
    assert db_session.query(UserProfile).filter_by(user_id=MIA).one().onboarding_completed is True
