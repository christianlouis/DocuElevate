"""Page for new post in the new interface (#1754), with the real upload queue against the real app."""

import json
import re
from pathlib import Path

import pytest

from app.config import settings
from app.models import DocumentSplitProposal, FileRecord, InboundAddress, UserImapAccount
from tests.browser import launch_browser
from tests.live_app import live_app
from tests.next_pages import make_tribe, signed_in

PATH = "/upload"
ENGLISH = Path("frontend/translations/en.json")
ROWS = "#globalUploadQueueRows > div"


@pytest.fixture
def multi_user(client, monkeypatch):
    """Switch accounts on after ``client`` has started the app: it reads ``auth_enabled`` once, for every later test."""
    monkeypatch.delenv("UI_INTERFACE_MODE", raising=False)
    monkeypatch.setattr(settings, "ui_interface_mode", "optional")
    monkeypatch.setattr(settings, "multi_user_enabled", True)
    monkeypatch.setattr(settings, "auth_enabled", True)


@pytest.fixture
def tribe(db_session, multi_user):
    make_tribe(db_session, "sonntag", {"anna": "Anna Sonntag", "ben": "Ben Sonntag"}, admin="anna")


@pytest.fixture(scope="module")
def browser():
    with launch_browser() as instance:
        yield instance


def mailbox(db, address: str, owner: str = "anna", **fields) -> None:
    db.add(UserImapAccount(owner_id=owner, name="Post", host="imap.example.org", username=address, **fields))
    db.commit()


def pdf(name: str, content: str = "") -> dict:
    return {"name": name, "mimeType": "application/pdf", "buffer": f"%PDF-1.4 {content or name}".encode()}


def visit(browser, address: str, **options):
    page = browser.new_context(reduced_motion="reduce", **options).new_page()
    page.set_default_timeout(15000)
    page.problems = []
    page.on("pageerror", lambda error: page.problems.append(str(error)))
    page.goto(address)
    return page


def picker(page):
    """The field for files on either page."""
    return page.locator("#files, #fileInput")


class TestPage:
    def test_classic_stays_when_the_new_interface_is_off(self, client, tribe, monkeypatch):
        monkeypatch.setattr(settings, "ui_interface_mode", "off")
        with signed_in(client, "anna"):
            assert 'id="dropZone"' in client.get(PATH).text

    def test_first_document_of_the_guided_setup_stays_classic(self, client, tribe):
        with signed_in(client, "anna"):
            assert 'id="firstDocumentTracker"' in client.get(f"{PATH}?onboarding=first-document").text

    def test_classic_appears_when_the_new_page_fails(self, client, tribe, monkeypatch):
        monkeypatch.setattr("app.views.next_add.intake_addresses", lambda *_: 1 / 0)
        with signed_in(client, "anna"):
            assert 'id="dropZone"' in client.get(PATH).text

    def test_without_a_way_in_nothing_pretends_to_scan(self, client, db_session, tribe):
        mailbox(db_session, "ben@sonntag.example", owner="ben")
        mailbox(db_session, "old@sonntag.example", is_active=False)
        mailbox(db_session, "anna.sonntag")  # a login name, not an address
        with signed_in(client, "anna"):
            html = client.get(PATH).text
        assert "Set up a scanner" in html
        assert 'href="/setup/scanner"' in html
        assert "Connect a mailbox" in html
        for text in ("Scan a stack", "Forward an email", "ben@sonntag.example", "old@sonntag.example", "anna.sonntag"):
            assert text not in html

    def test_with_a_mailbox_the_page_says_where_to_send_the_scan(self, client, db_session, tribe):
        mailbox(db_session, "post@sonntag.example")
        with signed_in(client, "anna"):
            html = client.get(PATH).text
        assert "DocuElevate cannot start your scanner" in html
        assert html.count('<p class="address">post@sonntag.example</p>') == 2
        assert "Set up a scanner" not in html

    def test_own_addresses_come_first_and_those_of_others_stay_out(self, client, db_session, tribe, monkeypatch):
        monkeypatch.setattr(settings, "inbound_mail_address_pattern", "{name}@post.example")
        monkeypatch.setattr("app.services.inbound_addresses.shared_secret", lambda: "s" * 40)
        with signed_in(client, "anna"):
            html = client.get(PATH).text
        assert "Your own email address" in html
        assert 'href="/account/mail-address"' in html

        mailbox(db_session, "post@sonntag.example")
        for owner, name, tribe_id in (("anna", "anna", None), ("ben", "ben", None), ("ben", "sonntag", "sonntag")):
            db_session.add(InboundAddress(owner_id=owner, name=name, local_part=name, tribe_id=tribe_id))
        db_session.commit()
        shown = {}
        for user in ("anna", "ben"):
            with signed_in(client, user):
                shown[user] = re.findall(r'<p class="address">([^<]+)</p>', client.get(PATH).text)
        assert shown["anna"] == ["anna@post.example", "sonntag@post.example", "post@sonntag.example"] * 2
        assert shown["ben"] == ["ben@post.example"] * 2  # Ben is no admin of the Tribe


class TestUpload:
    def test_files_arrive_and_the_known_and_the_wrong_ones_are_named(self, client, db_session, tribe, browser):
        with signed_in(client, "anna"), live_app(client) as address:
            page = visit(browser, address + PATH)
            picker(page).set_input_files([pdf("invoice.pdf"), {**pdf("tool.exe"), "mimeType": "application/x-exe"}])
            page.get_by_role("heading", name="Everything is sent.").wait_for()
            assert "invoice.pdf" in page.locator(ROWS).inner_text()
            assert "tool.exe" in page.locator("#globalUploadQueueSkippedRows").inner_text()
            assert page.locator("#to-home").is_visible()

            picker(page).set_input_files([pdf("same-invoice.pdf", "invoice.pdf")])
            page.locator(ROWS, has_text="same-invoice.pdf").filter(has_text="already").wait_for()
            assert page.problems == []
        assert [row.original_filename for row in db_session.query(FileRecord)] == ["invoice.pdf"]
        assert db_session.query(FileRecord).one().owner_id == "anna"

    @pytest.mark.parametrize("interface", ["next", "classic"])
    def test_an_interrupted_upload_goes_on_after_a_reload(
        self, client, db_session, tribe, browser, interface, tmp_path
    ):
        letter = tmp_path / "invoice.pdf"  # a real file: the queue knows it again by its time of change
        letter.write_bytes(pdf("invoice.pdf")["buffer"])
        waiting = json.loads(ENGLISH.read_text(encoding="utf-8"))["upload_queue.state_needs_files"]
        with signed_in(client, "anna", interface=interface), live_app(client) as address:
            page = visit(browser, address + PATH)
            context = page.context
            context.route("**/api/uploads/preflight", lambda route: route.abort())
            picker(page).set_input_files(letter)
            page.locator(ROWS, has_text="invoice.pdf").wait_for()
            page.reload()
            page.locator(ROWS, has_text=waiting).wait_for()
            assert db_session.query(FileRecord).count() == 0

            context.unroute("**/api/uploads/preflight")
            picker(page).set_input_files(letter)
            page.locator(ROWS, has_text="accepted").wait_for()
            assert page.locator(ROWS).count() == 1
            assert page.problems == []
        assert db_session.query(FileRecord).count() == 1

    def test_dropped_files_are_taken_anywhere_on_the_page(self, client, db_session, tribe, browser):
        with signed_in(client, "anna"), live_app(client) as address:
            page = visit(browser, address + PATH)
            files = page.evaluate_handle(
                "() => { const data = new DataTransfer();"
                " data.items.add(new File(['%PDF-1.4 x'], 'letter.pdf', {type: 'application/pdf'})); return data; }"
            )
            page.locator("h1").first.dispatch_event("dragover", {"dataTransfer": files})
            assert page.locator("#table.over").count() == 1
            page.locator("h1").first.dispatch_event("drop", {"dataTransfer": files})
            page.get_by_role("heading", name="Everything is sent.").wait_for()
            assert page.locator("#table.over").count() == 0

    def test_a_stack_leads_to_its_page(self, client, db_session, tribe, browser):
        with signed_in(client, "anna"), live_app(client) as address:
            page = visit(browser, address + PATH)
            picker(page).set_input_files([pdf("scan.pdf")])
            page.get_by_role("heading", name="Everything is sent.").wait_for()
            file_id = db_session.query(FileRecord.id).scalar()
            db_session.add(
                DocumentSplitProposal(
                    file_id=file_id, status="proposed", page_count=2, part_count=2, detector_version=2, parts="{}"
                )
            )
            db_session.commit()
            page.wait_for_url(f"**/files/splits?scan={file_id}")

    def test_without_https_files_are_sent_directly(self, client, db_session, tribe, browser):
        with signed_in(client, "anna"), live_app(client) as address:
            page = browser.new_context().new_page()
            page.set_default_timeout(15000)
            page.add_init_script("Object.defineProperty(window, 'isSecureContext', {value: false})")
            page.route("**/api/ui-upload", lambda route: route.fulfill(json={"task_id": "t1", "status": "queued"}))
            page.goto(address + PATH)
            page.locator("#files").set_input_files([pdf("invoice.pdf")])
            page.get_by_role("heading", name="Everything is sent.").wait_for()
            assert "invoice.pdf" in page.locator("#plain-rows").inner_text()

    def test_clearing_the_list_brings_the_table_back(self, client, db_session, tribe, browser):
        with signed_in(client, "anna"), live_app(client) as address:
            page = visit(browser, address + PATH)
            page.on("dialog", lambda dialog: dialog.accept())
            picker(page).set_input_files([pdf("invoice.pdf")])
            page.get_by_role("heading", name="Everything is sent.").wait_for()
            page.locator("#tidy summary").click()
            page.locator("#globalUploadQueueClear").click()
            page.get_by_role("heading", name="Put it on the table.").wait_for()
        assert db_session.query(FileRecord).count() == 1


class TestLooks:
    @pytest.mark.parametrize("width", [360, 390, 768, 1280])
    def test_fits_and_can_be_touched(self, client, db_session, tribe, browser, width):
        mailbox(db_session, "eine.sehr.lange.adresse.fuer.die.ganze.post@posteingang.sonntag-krakau.example")
        with signed_in(client, "anna", "de"), live_app(client) as address:
            page = visit(browser, address + PATH, viewport={"width": width, "height": 800})
            self._check(page)
            assert page.locator("[data-pick=photo]").is_visible() == (width < 761)
            picker(page).set_input_files(
                [pdf("Ein-sehr-langer-Dateiname-ohne-Leerzeichen-" * 3 + ".pdf"), pdf("a.exe")]
            )
            page.locator("#to-home").wait_for()
            self._check(page)
            assert page.problems == []

    @staticmethod
    def _check(page) -> None:
        found = page.evaluate(
            """() => ({
                wide: document.documentElement.scrollWidth - document.documentElement.clientWidth,
                small: [...document.querySelectorAll('main button, main a, main summary')]
                    .filter((one) => one.checkVisibility())
                    .map((one) => [one.textContent.trim(), one.getBoundingClientRect()])
                    .filter(([, box]) => box.width < 44 || box.height < 43.9)
                    .map(([text]) => text),
            })"""
        )
        assert found == {"wide": 0, "small": []}


@pytest.mark.integration
@pytest.mark.parametrize("start", ["/", PATH])
def test_a_letter_is_begun_from_the_start_page_and_from_new_post(client, db_session, tribe, browser, start) -> None:
    with signed_in(client, "anna"), live_app(client) as address:
        page = browser.new_context(viewport={"width": 390, "height": 844}).new_page()
        problems: list[str] = []
        page.on("pageerror", lambda error: problems.append(str(error)))
        page.goto(f"{address}{start}")
        page.wait_for_load_state("networkidle")
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        page.get_by_role("button", name="Write a letter").click()
        page.wait_for_url("**/reply-drafts/*")
        page.locator("textarea[name=body]").wait_for()
        assert problems == []
