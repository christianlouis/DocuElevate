"""Start page of the new interface: one compartment per person and the open questions (#1751)."""

import json
import re
from datetime import datetime, timedelta, timezone
from unittest.mock import Mock, patch

import pytest

from app.config import settings
from app.models import (
    AttentionItem,
    DocumentRecipient,
    DocumentSplitProposal,
    FileProcessingStep,
    InboundAddress,
    UserIntegration,
)
from app.utils.start_page import invalidate_attention_counts
from tests.browser import launch_browser
from tests.next_pages import make_letter, make_tribe, open_page, signed_in
from tests.test_start_page_performance import _statements

NAMES = (
    "Anna",
    "Ben",
    "Mia",
    "Opa Karl",
    "Tine",
    "Maximiliane von Hohenstein",
    "Jo",
    "Ute",
    "Emil",
    "Fee",
    "Lars",
    "Kim",
)


@pytest.fixture(autouse=True)
def multi_user(client, monkeypatch):
    """Switch accounts on after ``client`` has started the app: it reads ``auth_enabled`` once, for every later test."""
    monkeypatch.delenv("UI_INTERFACE_MODE", raising=False)
    monkeypatch.setattr(settings, "ui_interface_mode", "optional")
    monkeypatch.setattr(settings, "multi_user_enabled", True)
    monkeypatch.setattr(settings, "auth_enabled", True)


def _home(client, user_id: str, **user) -> str:
    with signed_in(client, user_id, **user):
        response = client.get("/")
    assert response.status_code == 200
    return response.text


def _compartments(html: str) -> dict[str, tuple[str, list[int]]]:
    """Name to (label, letters from back to front)."""
    cells = re.findall(r'<a class="cell"(.*?)</a>', html, re.DOTALL)
    return {
        re.search(r"<b>(.*?)</b>", cell)[1]: (
            re.search(r"<small>(.*?)</small>", cell)[1],
            [int(number) for number in re.findall(r"/api/files/(\d+)/", cell)],
        )
        for cell in cells
    }


def _ask(db, kind: str, owner: str, file_id: int | None, **fields) -> None:
    fields = {"answerable_by": json.dumps("owner"), "options": "[]", "question": "Really?"} | fields
    db.add(AttentionItem(kind=kind, owner_id=owner, file_id=file_id, **fields))
    db.commit()


@pytest.mark.integration
class TestCompartments:
    def test_newest_letters_per_person_and_the_number_of_new_ones(self, client, db_session):
        make_tribe(db_session, "sonntag", {"anna": "Anna", "ben": "Ben", "mia": "Mia"})
        old = datetime.now(timezone.utc) - timedelta(days=30)
        make_letter(db_session, "anna", "Old", "sonntag", created_at=old - timedelta(days=1))
        second = make_letter(db_session, "anna", "Older", "sonntag", created_at=old)
        new = [make_letter(db_session, "anna", f"New {n}", "sonntag") for n in range(2)]
        ben = make_letter(db_session, "ben", "Ben's", "sonntag", created_at=old)
        assert _compartments(_home(client, "anna")) == {
            "Anna": ("2 new letters", [second, *new]),
            "Ben": ("Nothing new", [ben]),
            "Mia": ("Empty", []),
        }

    def test_private_letters_and_other_tribes_stay_hidden(self, client, db_session):
        make_tribe(db_session, "sonntag", {"anna": "Anna", "ben": "Ben"}, admin="anna")
        make_tribe(db_session, "fremd", {"ben": "Ben", "dora": "Dora"})
        shared = make_letter(db_session, "ben", "Shared", "sonntag")
        make_letter(db_session, "ben", "Secret", "sonntag", is_private=True)
        make_letter(db_session, "ben", "Other Tribe", "fremd")
        make_letter(db_session, "dora", "Stranger", "fremd")
        assert _compartments(_home(client, "anna")) == {"Anna": ("Empty", []), "Ben": ("1 new letter", [shared])}
        assert set(_compartments(_home(client, "dora"))) == {"Dora", "Ben"}

    def test_a_letter_lies_with_its_owner_and_everyone_who_got_it(self, client, db_session):
        make_tribe(db_session, "sonntag", {"anna": "Anna", "ben": "Ben"})
        letter = make_letter(db_session, "anna", "For both", "sonntag")
        for person in ("anna", "ben"):
            db_session.add(DocumentRecipient(file_id=letter, user_id=person, tribe_id="sonntag", reason="sheet"))
        db_session.commit()
        assert _compartments(_home(client, "anna")) == {
            "Anna": ("1 new letter", [letter]),
            "Ben": ("1 new letter", [letter]),
        }

    def test_what_is_not_filed_is_left_out(self, client, db_session):
        scan = make_letter(db_session, "anna", "Scan of three letters")
        db_session.add(DocumentSplitProposal(file_id=scan, status="applied", detector_version=1))
        make_letter(db_session, "anna", "Twice", is_duplicate=True)
        make_letter(db_session, "anna", "Waiting", assignment_pending=True, tribe_intake=True)
        kept = make_letter(db_session, "anna", "Letter")
        assert _compartments(_home(client, "anna", given_name="Anna")) == {"Anna": ("1 new letter", [kept])}

    def test_without_accounts_everything_is_in_one_compartment(self, client, db_session, monkeypatch):
        monkeypatch.setattr(settings, "multi_user_enabled", False)
        monkeypatch.setattr(settings, "auth_enabled", False)
        monkeypatch.setattr(settings, "ui_interface_mode", "default_new")
        letter = make_letter(db_session, None, "Letter")
        html = client.get("/").text
        assert [letters for _, letters in _compartments(html).values()] == [[letter]]


@pytest.mark.integration
class TestQuestions:
    def test_heading_and_one_card_per_kind(self, client, db_session):
        make_tribe(db_session, "sonntag", {"anna": "Anna", "ben": "Ben"}, admin="anna")
        letter = make_letter(db_session, "anna", "Letter", "sonntag")
        html = _home(client, "anna", given_name="Anna")
        assert "All filed, Anna!" in html
        _ask(db_session, "review", "anna", letter)
        assert "One question left, Anna." in _home(client, "anna", given_name="Anna")
        _ask(db_session, "review", "anna", make_letter(db_session, "anna", "Second", "sonntag"))
        waiting = make_letter(db_session, None, "Whose?", "sonntag", assignment_pending=True, is_private=True)
        _ask(db_session, "assign_person", None, waiting, tribe_id="sonntag", answerable_by='"tribe_admin"')
        html = _home(client, "anna", given_name="Anna")
        assert "3 questions left, Anna." in html
        assert 'class="primary" href="/attention/cards"' in html
        cards = re.findall(r'class="askcard" href="(.*?)"', html)
        assert cards == ["/attention/ask", "/attention/cards?kind=review"]
        assert "Second · 1 more" in html
        # Ben is no admin: neither the question nor the title is his to see.
        other = _home(client, "ben", given_name="Ben")
        assert "All filed, Ben!" in other
        assert "Whose?" not in other

    def test_unreadable_letters_and_paused_places_count(self, client, db_session):
        letter = make_letter(db_session, "anna", "Letter")
        db_session.add(FileProcessingStep(file_id=letter, step_name="check_text", status="failure"))
        db_session.add(
            UserIntegration(
                owner_id="anna",
                direction="DESTINATION",
                integration_type="DROPBOX",
                name="Dropbox",
                paused_at=datetime.now(timezone.utc),
            )
        )
        db_session.commit()
        invalidate_attention_counts("anna")  # the counts are cached for 30 seconds, in CI in a shared Redis
        html = _home(client, "anna")
        invalidate_attention_counts("anna")
        assert "2 questions left." in html
        assert re.findall(r'class="askcard" href="(.*?)"', html) == ["/attention/failed", "/integrations"]

    def test_paused_copies_of_mail_ask_only_on_the_web(self, client, db_session):
        address = {"local_part": "anna", "name": "anna", "kind": "shops", "copy_to": "a@example.net"}
        db_session.add(InboundAddress(owner_id="anna", copy_state="paused", **address))
        db_session.commit()
        assert 'class="askcard" href="/account/mail-address"' in _home(client, "anna")
        with signed_in(client, "anna"):
            assert client.get("/api/mobile/start").json()["open_total"] == 0

    def test_empty_account_leads_to_the_first_letter(self, client):
        html = _home(client, "anna", given_name="Anna")
        assert "Welcome, Anna!" in html
        assert 'class="primary" href="/upload"' in html

    def test_names_are_escaped(self, client, db_session):
        make_tribe(db_session, "sonntag", {"anna": "<img src=x>", "ben": "Ben"})
        assert "<img src=x>" not in _home(client, "anna", given_name="<b>A</b>")


@pytest.mark.integration
class TestFallback:
    def test_classic_choice_and_visitors_get_the_classic_page(self, client):
        with signed_in(client, "anna", interface="classic"):
            assert "ui-rescue" not in client.get("/").text
        client.cookies.clear()
        assert "ui-rescue" not in client.get("/").text

    @pytest.mark.parametrize("target", ["app.views.next_start.build_shelf", "app.views.base._render_next"])
    def test_a_failure_shows_the_complete_classic_page(self, client, target):
        broken = {"side_effect": RuntimeError("broken")} if "shelf" in target else {"return_value": None}
        with patch(target, **broken):
            html = _home(client, "anna")
        assert "ui-rescue" not in html
        assert 'id="start-task-upload"' in html

    def test_no_more_queries_than_the_classic_page(self, client, db_session, monkeypatch):
        from app.utils import cache

        monkeypatch.setattr(cache, "_get_redis", lambda: Mock(get=Mock(return_value=None)))
        make_tribe(db_session, "sonntag", dict(zip("abcdefghijkl", NAMES, strict=True)), admin="a")
        for person in "abcdefghijkl":
            for number in range(4):
                letter = make_letter(db_session, person, f"{person}{number}", "sonntag")
        _ask(db_session, "review", "a", letter)
        counts = {}
        for interface in ("classic", "next"):
            with signed_in(client, "a", interface=interface), _statements(db_session) as queries:
                assert client.get("/").status_code == 200
            counts[interface] = len(queries)
        assert counts["next"] <= counts["classic"], counts


@pytest.mark.integration
class TestLooks:
    @pytest.fixture(scope="class")
    def browser(self):
        with launch_browser() as instance:
            yield instance

    @pytest.mark.parametrize("people", [1, 2, 4, 7, 12])
    def test_fits_every_screen(self, client, db_session, browser, people):
        ids = [f"user{number}" for number in range(people)]
        if people > 1:
            make_tribe(db_session, "sonntag", dict(zip(ids, NAMES, strict=False)))
        for person in ids:
            for number in range(3):
                letter = make_letter(db_session, person, f"{person} {number}", "sonntag" if people > 1 else None)
        _ask(db_session, "review", "user0", letter)
        html = _home(client, "user0", given_name="Anna")
        for width in (360, 390, 900, 1280):
            page = open_page(browser, html, viewport={"width": width, "height": 800})
            assert not page.problems
            assert not page.locator("#ui-rescue").is_visible()
            assert page.evaluate("document.documentElement.scrollWidth") <= width
            assert page.locator(".cell").count() == people
            # The name is never cut off by its compartment, and the letters keep their drawn lines.
            hidden = "[...document.querySelectorAll('.lip b')].filter(e => e.scrollHeight > e.clientHeight + 1).length"
            assert page.evaluate(hidden) == 0
            # Also with a wider font, as on a device without the first choice.
            page.add_style_tag(content=":root { --font: 'DejaVu Sans', Verdana, sans-serif }")
            assert page.evaluate(hidden) == 0
            page.context.close()
