"""The whole way in a real browser: save, sign in, choose a folder, sign in again, pick up documents (#1040).

The person's own provider pages are replaced by one that agrees at once. Everything else is the real app.
"""

import json
import os
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit

import pytest

from app.config import settings
from app.models import UserIntegration
from app.utils import oauth_transactions
from app.utils.encryption import decrypt_value
from tests.browser import launch_browser
from tests.cloud_accounts import CloudAccounts
from tests.live_app import live_app
from tests.next_pages import signed_in
from tests.test_integration_folders import cloud  # noqa: F401 - fixture

pytestmark = pytest.mark.integration

LABELS = {"dropbox": "Dropbox", "google_drive": "Google Drive", "onedrive": "OneDrive"}
PROVIDER_HOSTS = ("www.dropbox.com", "accounts.google.com", "login.microsoftonline.com")


class _FakeRedis:
    def __init__(self) -> None:
        self.data: dict[str, str] = {}

    def set(self, key: str, value: str, ex: int, nx: bool) -> bool:
        self.data[key] = value
        return True

    def eval(self, _script: str, _count: int, key: str) -> str | None:
        return self.data.pop(key, None)


@pytest.fixture(scope="module")
def browser():
    with launch_browser() as started:
        yield started


@pytest.fixture
def page(client, db_session, browser, cloud: CloudAccounts, monkeypatch):  # noqa: F811
    """A page of Alice in the running app. The provider agrees to every sign-in."""
    redis = _FakeRedis()
    monkeypatch.setattr(oauth_transactions, "_client", lambda provider: redis)
    monkeypatch.setattr(settings, "multi_user_enabled", True)
    with signed_in(client, "alice", interface="classic"), live_app(client) as address:
        monkeypatch.setattr(settings, "public_base_url", address)
        context = browser.new_context(base_url=address, locale="en-US", device_scale_factor=2)
        opened = context.new_page()
        opened.set_default_timeout(15_000)
        problems: list[str] = []
        opened.on("pageerror", lambda error: problems.append(str(error)))

        def agree(route) -> None:
            url = route.request.url
            if url.startswith(address):
                # Playwright does not hand out the target of a redirect, so it is read here.
                url = route.fetch(max_redirects=0).headers["location"]
            assert urlsplit(url).hostname in PROVIDER_HOSTS
            query = parse_qs(urlsplit(url).query)
            assert query["redirect_uri"][0].startswith(address)
            back = f"{query['redirect_uri'][0]}?{urlencode({'code': 'agreed', 'state': query['state'][0]})}"
            script = f"<script>location.replace({json.dumps(back)})</script>"
            route.fulfill(status=200, content_type="text/html", body=script)

        opened.route(lambda url: not url.startswith(address), lambda route: route.abort())
        for host in PROVIDER_HOSTS:
            opened.route(f"https://{host}/**", agree)
        opened.route("**/google-drive-auth-start*", agree)
        yield opened
        context.close()
    assert problems == []


def picture(page, name: str) -> None:
    """Keep a screenshot when a folder for it is given."""
    if folder := os.environ.get("TEST_SCREENSHOTS"):
        page.screenshot(path=Path(folder) / f"{name}.png", full_page=True)


def add(page, direction: str, kind: str, name: str, source: str = "") -> None:
    """Fill in the form and start the sign-in."""
    page.goto("/integrations")
    if page.locator("#cookieNoticeAccept").is_visible():
        page.locator("#cookieNoticeAccept").click()
    service = "Watched folder" if direction == "SOURCE" else LABELS[kind.lower()]
    page.get_by_role("button", name=f"Set up {service}", exact=True).click()
    dialog = page.get_by_role("dialog")
    dialog.locator("#intg-name").fill(name)
    if source:
        dialog.locator("#wf-source-type").select_option(source)
    # Nothing can be tested before the sign-in.
    dialog.get_by_role("button", name="Test Connection", exact=True).wait_for(state="hidden")
    picture(page, f"form-{direction}-{source or kind}".lower())
    provider = LABELS[source or kind.lower()]
    dialog.get_by_role("button", name=f"Save and connect {provider}").click()
    start_sign_in(page)


def start_sign_in(page) -> None:
    button = page.locator("#start-auth-flow-global, #start-auth-flow, #start-oauth-flow-user").first
    button.wait_for()
    # The button is drawn before the script behind it is ready. A click in between does nothing.
    page.wait_for_load_state("load")
    button.click()
    page.wait_for_url("**/integrations/*/folder")
    page.get_by_role("button", name="Top level").wait_for()


def stored(db_session) -> tuple[UserIntegration, dict]:
    db_session.expire_all()
    row = db_session.query(UserIntegration).one()
    return row, json.loads(row.config)


@pytest.mark.parametrize("provider", list(LABELS))
def test_source_from_sign_in_to_picked_up_documents(page, client, db_session, cloud, provider, monkeypatch, tmp_path):  # noqa: F811
    add(page, "SOURCE", "WATCH_FOLDER", "Scans", provider)
    page.get_by_role("button", name="Post & Papers").click()
    page.get_by_role("button", name="2026").click()
    page.get_by_text("There are no folders in here.").wait_for()
    assert page.locator("#folder-selected").inner_text() == "/Post & Papers/2026"
    picture(page, f"picker-source-{provider}")
    if provider == "google_drive":
        assert page.get_by_role("button", name="Create", exact=True).is_hidden()
    page.get_by_role("button", name="Use this folder").click()
    page.wait_for_url("**/integrations")
    page.get_by_role("button", name="More actions for Scans").wait_for()
    picture(page, f"list-{provider}")
    row, config = stored(db_session)
    assert config["folder_path"] == "/Post & Papers/2026"
    grant = json.loads(decrypt_value(row.credentials))
    assert "operator-secret" not in grant.values()

    # The person withdraws the access at the provider: the page says so and leads back to the sign-in.
    cloud.revoked.add(provider)
    page.get_by_role("button", name="More actions for Scans").click()
    page.get_by_role("link", name="Choose a folder for Scans").click()
    page.get_by_text(f"The sign-in to {LABELS[provider]} has expired or was withdrawn.").wait_for()
    assert page.locator("#folder-retry").is_hidden()
    picture(page, f"expired-{provider}")
    page.get_by_role("link", name=f"Sign in to {LABELS[provider]} again").click()
    start_sign_in(page)
    # The folder is still the chosen one.
    page.get_by_role("button", name="2026").wait_for()
    assert page.locator("#folder-selected").inner_text() == "/Post & Papers/2026"

    if provider == "onedrive":
        # The next scan of the running worker takes folder and sign-in from the database.
        from app.tasks import watch_folder_tasks

        found: list[str] = []
        monkeypatch.setattr(settings, "workdir", str(tmp_path))
        monkeypatch.setattr(
            watch_folder_tasks, "_enqueue_file", lambda path, filename, **kwargs: found.append(filename)
        )
        row, config = stored(db_session)
        creds = json.loads(decrypt_value(row.credentials))
        watch_folder_tasks._scan_user_onedrive_folder(config, creds, {}, False, "alice")
        assert found == ["january.pdf"]


@pytest.mark.parametrize("provider", list(LABELS))
def test_destination_with_a_new_folder(page, db_session, cloud, provider):  # noqa: F811
    cloud.narrow = True  # Google shows a destination only what DocuElevate created.
    add(page, "DESTINATION", provider.upper(), "Archive copy")
    if provider == "google_drive":
        page.get_by_text("Google only shows DocuElevate the folders it created itself.").wait_for()
    else:
        page.get_by_role("button", name="Archive", exact=True).click()
        page.get_by_text("There are no folders in here.").wait_for()
    # A name is text, whatever it looks like.
    name = "<img src=x onerror=alert(1)>" if provider != "onedrive" else "Taxes & more"
    page.get_by_label("New folder here").fill(name)
    page.get_by_role("button", name="Create", exact=True).click()
    path = f"/{name}" if provider == "google_drive" else f"/Archive/{name}"
    page.locator("#folder-selected", has_text=name).wait_for()
    assert page.locator("#folder-selected").inner_text() == path
    assert page.locator("#folder-picker img").count() == 0

    page.locator("#folder-trail button").nth(-2).click()
    page.locator("#folder-list").get_by_role("button", name=name).wait_for()
    page.get_by_label("New folder here").fill(name)
    page.get_by_role("button", name="Create", exact=True).click()
    page.get_by_text("There is already a folder with this name here.").wait_for()
    # Signing in again would not help here.
    assert page.locator("#folder-sign-in").is_hidden() and page.locator("#folder-retry").is_hidden()
    picture(page, f"picker-destination-{provider}")
    page.locator("#folder-list").get_by_role("button", name=name).click()
    page.get_by_text("There are no folders in here.").wait_for()
    page.get_by_role("button", name="Use this folder").click()
    page.wait_for_url("**/integrations")
    _, config = stored(db_session)
    key = {"dropbox": "folder", "google_drive": "folder_path", "onedrive": "folder_path"}[provider]
    assert config[key] == path


def test_provider_out_of_reach_can_be_tried_again(page, db_session, cloud):  # noqa: F811
    add(page, "SOURCE", "WATCH_FOLDER", "Scans", "dropbox")
    cloud.down = True
    page.reload()
    page.get_by_text("Dropbox cannot be reached right now.").wait_for()
    cloud.down = False
    page.get_by_role("button", name="Try again").click()
    page.get_by_role("button", name="Archive", exact=True).wait_for()


@pytest.mark.parametrize("scheme", ["light", "dark"])
def test_fits_on_a_phone_and_works_with_the_keyboard(page, scheme):
    page.set_viewport_size({"width": 360, "height": 740})
    page.emulate_media(color_scheme=scheme)
    add(page, "SOURCE", "WATCH_FOLDER", "Scans", "dropbox")
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    picture(page, f"phone-{scheme}")
    folder = page.get_by_role("button", name="Post & Papers")
    folder.focus()
    page.keyboard.press("Enter")
    page.locator("#folder-selected", has_text="/Post & Papers").wait_for()
