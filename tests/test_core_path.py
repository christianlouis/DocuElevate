"""The core path in both interfaces, in a real browser: one failure here means that people cannot work (#1760).

Add post, separate a stack, say who a letter is for, find it, open it and give it to somebody. Both interfaces run
against the same app and database, so each must leave the same result behind.
"""

import json
from pathlib import Path
from unittest.mock import patch

import pytest

from app.config import settings
from app.models import AttentionItem, DocumentSplitProposal, FileRecord, FileShare, SharedLink
from tests.browser import launch_browser
from tests.live_app import live_app
from tests.next_pages import make_letter, make_tribe, signed_in

NEW_PAGE = 'id="ui-rescue"'
"""Every page of the new interface has it, no classic page does."""

ENGLISH = json.loads(Path("frontend/translations/en.json").read_text(encoding="utf-8"))

pytestmark = pytest.mark.integration


@pytest.fixture
def tribe(client, db_session, monkeypatch):
    """Switch accounts on after ``client`` has started the app: it reads ``auth_enabled`` once, for every later test."""
    monkeypatch.delenv("UI_INTERFACE_MODE", raising=False)
    monkeypatch.setattr(settings, "ui_interface_mode", "optional")
    monkeypatch.setattr(settings, "multi_user_enabled", True)
    monkeypatch.setattr(settings, "auth_enabled", True)
    make_tribe(db_session, "sonntag", {"anna": "Anna", "ben": "Ben"}, admin="anna")


@pytest.fixture(scope="module")
def browser():
    with launch_browser() as instance:
        yield instance


class Walk:
    """One person in one interface: the same steps, with the controls of that interface."""

    def __init__(self, page, address: str, new: bool) -> None:
        self.page, self.address, self.new = page, address, new
        self.problems: list[str] = []
        page.on("pageerror", lambda error: self.problems.append(str(error)))
        page.set_default_timeout(15000)

    def open(self, path: str) -> None:
        self.page.goto(self.address + path)
        assert (self.page.locator("#ui-rescue").count() == 1) == self.new
        assert not self.page.locator("#ui-rescue").is_visible()

    def add(self, name: str) -> None:
        self.open("/upload")
        file = {"name": name, "mimeType": "application/pdf", "buffer": b"%PDF-1.4 " + name.encode()}
        self.page.locator("input[type=file][multiple]").first.set_input_files([file])
        self.page.locator("#globalUploadQueueRows > div", has_text=name).filter(has_text="accepted").wait_for()

    def separate(self, scan: int) -> None:
        self.open(f"/files/splits?scan={scan}")
        if self.new:
            self.page.locator("#stack-done").click()
            self.page.locator("#confirm-yes").click()
            self.page.locator("h1", has_text="being separated").wait_for()
        else:
            self.page.get_by_role("button", name=ENGLISH["splits.btn_apply"].replace("{n}", "2")).click()
            with self.page.expect_response(lambda answer: answer.url.endswith("/apply")):
                self.page.get_by_role("button", name=ENGLISH["splits.apply_yes"]).click()

    def assign(self, letter: int) -> None:
        self.open("/attention/ask" if self.new else "/tribe/sonntag/inbox")
        if self.new:
            self.page.locator(".word", has_text="Ben").click()
        else:
            self.page.locator(f"#assign-{letter}").select_option("ben")
        with self.page.expect_response(lambda answer: answer.url.endswith(f"/{letter}/assign")):
            if self.new:
                self.page.evaluate("window.ui.notice('')")  # the time for "Undo" is over
            else:
                self.page.get_by_role("button", name=ENGLISH["tribe_inbox.assign"], exact=True).click()

    def find_and_open(self, title: str, letter: int) -> None:
        self.open("/files")
        search = self.page.locator("main input[type=search]").first
        search.fill(title)
        search.press("Enter")
        if self.new:
            self.page.locator(f'main a[href^="/files/{letter}"]:visible').first.click()
        else:
            self.page.wait_for_url("**search=*")
            self.page.locator(f'button[onclick^="viewFileDetail({letter},"]:visible').first.click()
        self.page.wait_for_url(f"**/files/{letter}*")
        self.page.get_by_text(title).first.wait_for()

    def give_away(self, letter: int) -> None:
        """Give the open letter to somebody: to a member in the new interface, with a link in the classic one."""
        if self.new:
            self.page.locator('[data-field="copy"]').click()
            self.page.get_by_role("button", name="Give it to Ben").click()
            self.page.get_by_text("Ben now also has the letter.").wait_for()
        else:
            self.open(f"/account/shared-links?file_id={letter}")
            with self.page.expect_response(lambda answer: answer.status == 201 and "/shared-links" in answer.url):
                self.page.get_by_role("button", name=ENGLISH["shared.create_btn"]).click()


@pytest.mark.parametrize("interface", ["next", "classic"])
def test_core_path(client, db_session, tribe, browser, interface):
    scan = make_letter(db_session, "anna", "scan", "sonntag")
    parts = [{"start_page": 0, "end_page": 1}, {"start_page": 2, "end_page": 3}]
    db_session.add(
        DocumentSplitProposal(
            file_id=scan,
            status="proposed",
            page_count=4,
            part_count=2,
            detector_version=2,
            parts=json.dumps({"parts": parts, "decided_by": "ai"}),
        )
    )
    waiting = make_letter(
        db_session, "anna", "waiting", "sonntag", tribe_intake=True, assignment_pending=True, is_private=True
    )
    db_session.add(
        AttentionItem(
            kind="assign_person",
            owner_id="anna",
            tribe_id="sonntag",
            file_id=waiting,
            question="?",
            options="[]",
            answerable_by='"tribe_admin"',
        )
    )
    db_session.commit()
    power = make_letter(db_session, "anna", "Electricity bill")

    with (
        signed_in(client, "anna", interface=interface),
        patch("app.tasks.split_on_ingest.split_incoming_document.delay") as split,
        live_app(client) as address,
    ):
        walk = Walk(
            browser.new_context(viewport={"width": 1280, "height": 900}).new_page(), address, interface == "next"
        )
        walk.open("/")
        walk.add("invoice.pdf")
        walk.separate(scan)
        walk.assign(waiting)
        walk.find_and_open("Electricity bill", power)
        walk.give_away(power)
        assert walk.problems == []

    db_session.expire_all()
    assert db_session.query(FileRecord).filter_by(original_filename="invoice.pdf").one().owner_id == "anna"
    split.assert_called_once_with(scan)
    assert db_session.get(FileRecord, waiting).owner_id == "ben"
    given = FileShare if interface == "next" else SharedLink
    assert [row.file_id for row in db_session.query(given)] == [power]


@pytest.mark.parametrize(
    "path",
    [
        "/",
        "/upload",
        "/files",
        "/files/splits",
        "/files/{letter}",
        "/account/tribes",
        "/tax/2025",
        "/upcoming",
        "/matters",
        "/attention/failed",
        "/attention/delivery",
        "/attention/cards",
        "/onboarding",
    ],
)
def test_every_way_back_from_every_page(client, db_session, tribe, monkeypatch, path):
    path = path.format(letter=make_letter(db_session, "anna", "Electricity bill"))

    def page(query: str = "", **options) -> str:
        with signed_in(client, "anna", **options):
            if "cookie" in query:
                client.cookies.set("ui_interface", "classic")
            answer = client.get(path + (query if query.startswith("?") else ""))
        assert answer.status_code == 200
        return answer.text

    assert NEW_PAGE in page()
    assert NEW_PAGE not in page("?ui=classic")
    assert NEW_PAGE not in page("cookie")
    # Matters have no classic version, so they open in the new look for everybody.
    assert (NEW_PAGE in page(interface="classic")) == (path == "/matters")
    with (
        patch("app.views.base.original_template_response", side_effect=_only_classic),
        patch("app.views.base.count_fallback") as count,
    ):
        assert NEW_PAGE not in page()
    count.assert_called_once()
    monkeypatch.setenv("UI_INTERFACE_MODE", "off")
    assert NEW_PAGE not in page()


def _only_classic(request, name, *args, **kwargs):
    from app.views.base import templates

    if name.startswith("next/"):
        raise RuntimeError("broken")
    return type(templates).TemplateResponse(templates, request, name, *args, **kwargs)
