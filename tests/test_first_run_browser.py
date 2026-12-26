"""The first person on a new installation at home, in a real browser: from an empty folder to the first result (#1151)."""

import json
import time
from pathlib import Path
from unittest.mock import patch

import pytest
from fpdf import FPDF

from app.config import settings
from app.models import ApplicationSettings, UserIntegration, UserProfile
from tests.browser import launch_browser
from tests.fresh_installation import START_PASSWORD, fresh_installation
from tests.live_app import live_app
from tests.next_pages import signed_in

ENGLISH = json.loads(Path("frontend/translations/en.json").read_text(encoding="utf-8"))
CHRIS, JULIA = "chris@example.com", "julia@example.com"
PASSWORD = "a-long-own-password"

pytestmark = pytest.mark.integration


@pytest.fixture(scope="module")
def browser():
    with launch_browser() as instance:
        yield instance


def _text(key: str) -> str:
    return ENGLISH[f"onboarding.{key}"]


def _pdf(line: str) -> bytes:
    """Return a one-page PDF with a text layer, so that no text recognition is needed."""
    pdf = FPDF()
    pdf.add_page()
    pdf.set_font("Helvetica", size=12)
    pdf.cell(text=line, new_x="LMARGIN", new_y="NEXT")
    pdf.cell(text="Dear customer, please pay 42.00 EUR by the end of the month.")
    return bytes(pdf.output())


# ── From an empty folder ──


class Person:
    """Somebody with a browser of their own."""

    def __init__(self, browser, address: str, locale: str = "en-US") -> None:
        self.address = address
        self.page = browser.new_context(locale=locale).new_page()
        self.page.set_default_timeout(20000)
        self.problems: list[str] = []
        self.page.on("pageerror", lambda error: self.problems.append(str(error)))

    def sign_in(self, name: str, password: str) -> None:
        self.page.goto(self.address + "/login")
        self.page.locator("input[name=username]").fill(name)
        self.page.locator("input[name=password]").fill(password)
        with self.page.expect_navigation():
            self.page.locator("input[name=password]").press("Enter")
        assert "/login" not in self.page.url

    def heading(self, key: str) -> None:
        self.page.get_by_role("heading", name=_text(key)).wait_for()

    def click(self, key: str) -> None:
        self.page.get_by_role("button", name=_text(key)).locator("visible=true").click()

    def call(self, method: str, path: str, body: dict | None = None) -> tuple[int, dict]:
        """Send a request with the session of the browser, a change also with the page's protection against forgery."""
        if method == "GET":
            # Not from inside the page: the upload page moves on by itself, which would break the request off.
            answer = self.page.context.request.get(self.address + path)
            return answer.status, answer.json() if "json" in answer.headers.get("content-type", "") else {}
        return tuple(
            self.page.evaluate(
                """async ([method, path, body]) => {
                  const answer = await fetch(path, {
                    method, headers: { 'Content-Type': 'application/json' }, body: body && JSON.stringify(body),
                  });
                  return [answer.status, await answer.json().catch(() => ({}))];
                }""",
                [method, path, body],
            )
        )

    def files(self) -> dict[str, int]:
        status, answer = self.call("GET", "/api/files?per_page=50")
        assert status == 200
        return {file["original_filename"]: file["id"] for file in answer["files"]}

    def upload(self, name: str, line: str) -> int:
        """Upload a document on the upload page and wait for its text."""
        self.page.locator("input[type=file][multiple]").first.set_input_files(
            [{"name": name, "mimeType": "application/pdf", "buffer": _pdf(line)}]
        )
        deadline = time.monotonic() + 90
        detail: dict = {}
        while time.monotonic() < deadline:
            if (file_id := self.files().get(name)) is not None:
                detail = self.call("GET", f"/api/files/{file_id}")[1]
                state = detail.get("processing_status") or {}
                assert not state.get("has_errors"), state
                if state.get("status") == "completed" and line in (detail.get("text_excerpt") or ""):
                    return file_id
            self.page.wait_for_timeout(500)
        pytest.fail(f"{name} was not processed in time: {detail}")


@pytest.mark.timeout(300)
@pytest.mark.parametrize("interface", ["classic", "next"])
def test_from_an_empty_folder_to_the_first_result(browser, tmp_path, interface):
    """The new interface is what a new installation shows without a setting of its own."""
    classic = interface == "classic"
    heading, button = {
        "classic": (
            {"intake": _text("home_intake_heading"), "document": _text("home_document_heading")},
            {"skip": _text("skip_for_now"), "upload": _text("start_uploading")},
        ),
        "next": (
            {"intake": ENGLISH["next.first.in_heading"], "document": ENGLISH["next.first.letter_heading"]},
            {"skip": _text("continue"), "upload": ENGLISH["next.first.add_letter"]},
        ),
    }[interface]
    fields = {
        "classic": ("#ownName", "#ownEmail", "#ownPassword", "#ownPasswordConfirm"),
        "next": ("#display_name", "#email", "#password", "#password_confirm"),
    }[interface]
    with fresh_installation(tmp_path, **({"UI_INTERFACE_MODE": "off"} if classic else {})) as address:
        chris = Person(browser, address)
        page = chris.page

        def shows(step: str) -> None:
            page.get_by_role("heading", name=heading[step]).wait_for()

        def press(name: str) -> None:
            page.get_by_role("button", name=button[name]).locator("visible=true").click()

        # The start password leads to the setup, and the first thing there is an own account.
        chris.sign_in("admin", START_PASSWORD)
        page.goto(address + "/onboarding")
        assert (page.locator("#header").count() == 0) is classic
        chris.heading("home_account_heading")
        for field, value in zip(fields, ("Chris", CHRIS, PASSWORD, PASSWORD), strict=True):
            page.locator(field).fill(value)
        chris.click("home_account_submit")

        chris.heading("home_ai_heading")
        page.get_by_role("radio", name=_text("home_ai_none_title")).check()
        chris.click("continue")
        shows("intake")

        # Signing out half way: the own account comes back to the same step.
        page.goto(address + "/logout")
        chris.sign_in(CHRIS, PASSWORD)
        page.goto(address + "/onboarding")
        shows("intake")
        press("skip")

        # "Later" is chosen already, and nothing but the document is needed.
        shows("document")
        assert page.get_by_role("radio", name=_text("home_destination_later_title"), exact=False).is_checked()
        press("upload")
        page.wait_for_url("**/upload?onboarding=first-document")
        letter = chris.upload("water-bill.pdf", "Water bill number 4711")
        page.goto(f"{address}/files/{letter}/detail")
        page.get_by_text("water-bill.pdf").first.wait_for()

        # A second person with an own Tribe on the same installation.
        account = {"email": JULIA, "username": "julia", "display_name": "Julia", "password": PASSWORD}
        assert chris.call("POST", "/api/admin/users/local", account)[0] == 201
        status, tribe = chris.call("POST", "/api/admin/tribes", {"name": "Garden", "admin_user_id": JULIA})
        assert status == 201
        julia = Person(browser, address)
        julia.sign_in(JULIA, PASSWORD)
        julia.page.goto(address + "/upload")
        assert julia.files() == {}
        rent = julia.upload("rent.pdf", "Rent contract number 0815")

        assert (set(chris.files()), set(julia.files())) == ({"water-bill.pdf"}, {"rent.pdf"})
        for person, foreign, name in ((chris, rent, "rent.pdf"), (julia, letter, "water-bill.pdf")):
            assert person.call("GET", f"/api/files/{foreign}")[0] in (403, 404)
            for path in ("/files", f"/files/{foreign}/detail"):
                person.page.goto(address + path)
                assert name not in person.page.content(), path
        assert chris.problems == julia.problems == []


# ── When something is wrong ──


@pytest.fixture
def at_home(client, db_session, monkeypatch):
    """An installation at home whose administrator has an own account and goes on with the setup."""
    monkeypatch.delenv("UI_INTERFACE_MODE", raising=False)
    monkeypatch.setenv("DOCUELEVATE_EDITION", "lite")
    for name, value in {
        "ui_interface_mode": "optional",
        "multi_user_enabled": True,
        "auth_enabled": True,
        "home_mode": True,
        "allow_local_signup": True,  # the default of docker-compose.yaml
    }.items():
        monkeypatch.setattr(settings, name, value)

    def saved(step: int) -> None:
        journey = json.dumps({"completed": ["account"]})
        db_session.add(UserProfile(user_id=CHRIS, onboarding_current_step=step, onboarding_journey_state=journey))
        db_session.commit()

    client.saved = saved
    return client


@pytest.mark.parametrize("interface", ["classic", "next"])
def test_wrong_ai_key(at_home, db_session, browser, interface):
    """The person reads what is wrong, nothing is stored, and the setup goes on without AI up to its end."""
    at_home.saved(2)
    key = "#aiKey" if interface == "classic" else "#api_key"
    with (
        signed_in(at_home, CHRIS, interface=interface, is_admin=True),
        patch("app.views.onboarding.is_ai_provider_configured", return_value=False),
        patch("app.api.onboarding_home.build_user_provider") as provider,
        live_app(at_home) as address,
    ):
        provider.return_value.chat_completion.side_effect = RuntimeError("401 invalid api key")
        page = browser.new_context(locale="en-US").new_page()
        page.set_default_timeout(15000)
        page.goto(address + "/onboarding")
        page.locator(key).fill("sk-not-a-real-key")
        page.get_by_role("button", name=_text("continue")).locator("visible=true").click()
        page.get_by_text(_text("home_error_key_rejected")).wait_for()
        assert db_session.query(ApplicationSettings).count() == 0

        page.get_by_text(_text("home_ai_none_title")).click()
        page.get_by_role("button", name=_text("continue")).locator("visible=true").click()
        page.get_by_text(_text("home_intake_scanner"), exact=True).locator("visible=true").wait_for()
        skip = _text("skip_for_now" if interface == "classic" else "continue")
        page.get_by_role("button", name=skip).locator("visible=true").click()
        page.get_by_role("heading", name=_text("home_destination_heading")).wait_for()
        last = _text("start_uploading") if interface == "classic" else ENGLISH["next.first.add_letter"]
        with page.expect_response(lambda answer: answer.url.endswith("/api/onboarding/complete")) as done:
            page.get_by_role("button", name=last).click()
        assert done.value.status == 200


def test_unreadable_folder(at_home, db_session, browser, tmp_path):
    """The person reads that the folder cannot be read, repairs it and comes back to the setup with a source."""
    at_home.saved(3)
    scans = tmp_path / "scans"
    scans.mkdir()
    with signed_in(at_home, CHRIS, interface="classic", is_admin=True), live_app(at_home) as address:
        page = browser.new_context(locale="en-US").new_page()
        page.set_default_timeout(15000)
        loads: list[str] = []
        page.on(
            "request", lambda request: loads.append(request.url) if request.url.endswith("/integrations/") else None
        )
        page.goto(address + "/onboarding")
        page.get_by_text(_text("home_intake_folder"), exact=True).click()
        path = page.locator("#wf-path")
        path.wait_for()
        page.wait_for_function("document.getElementById('wf-path').value === '/scans'")  # the form is filled in
        page.locator("#intg-name").fill("Scans")
        test = page.get_by_role("button", name=ENGLISH["common.test_connection"], exact=True)
        path.fill(str(tmp_path / "typo"))
        test.click()
        page.get_by_text(ENGLISH["integrations.watch_test_local_not_found"]).wait_for()
        path.fill(str(scans))
        # Tests may run as root, who can read everything, so the answer of the system is replaced.
        with patch("app.services.watch_folder_connection.os.access", return_value=False):
            test.click()
            page.get_by_text(ENGLISH["integrations.watch_test_local_unreadable"]).wait_for()
        test.click()
        page.get_by_text(ENGLISH["integrations.watch_test_local_ok"]).wait_for()
        assert len(loads) == 1  # a second load opened the form again and emptied what the person had typed
        page.get_by_role("button", name=ENGLISH["common.save"], exact=True).click()
        page.wait_for_url("**/onboarding")
        page.get_by_text(_text("home_intake_ready")).wait_for()
    assert db_session.query(UserIntegration).filter_by(owner_id=CHRIS, direction="SOURCE").count() == 1


@pytest.mark.parametrize("interface", ["classic", "next"])
def test_destination_in_the_last_step(at_home, db_session, browser, interface):
    """Connecting a storage is a choice next to "later", and a connected one is shown."""
    at_home.saved(4)
    with signed_in(at_home, CHRIS, interface=interface, is_admin=True), live_app(at_home) as address:
        page = browser.new_context(locale="en-US").new_page()
        page.set_default_timeout(15000)
        page.goto(address + "/onboarding")
        page.get_by_text(_text("home_destination_now_title")).click()
        if interface == "classic":
            page.get_by_role("link", name=_text("home_destination_connect")).click()
        else:
            page.get_by_role("button", name=ENGLISH["next.first.add_letter"]).click()
        page.wait_for_url("**/integrations?onboarding=destination")
        page.wait_for_load_state("networkidle")
        db_session.add(
            UserIntegration(owner_id=CHRIS, direction="DESTINATION", integration_type="WEBDAV", name="NAS", config="{}")
        )
        db_session.commit()
        page.goto(address + "/onboarding")
        page.get_by_text(_text("home_destination_ready")).wait_for()
        assert not page.get_by_text(_text("home_destination_now_title")).is_visible()
