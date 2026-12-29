"""The gallery of looks for own letters (#2072): choosing, adjusting, and templates under an own name."""

import importlib.util
import json
from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations

from app.config import settings
from app.models import LetterDraft, LetterLook
from app.services import letter_looks
from tests.browser import launch_browser
from tests.live_app import live_app
from tests.next_pages import make_letter, make_tribe, signed_in

pytestmark = pytest.mark.integration

URL = "/api/letters/looks"


@pytest.fixture(autouse=True)
def people(client, db_session, monkeypatch, tmp_path):
    for name, value in {
        "ui_interface_mode": "optional",
        "multi_user_enabled": True,
        "auth_enabled": True,
        "workdir": str(tmp_path),
    }.items():
        monkeypatch.setattr(settings, name, value)
    make_tribe(db_session, "sonntag", {"anna": "Anna", "ben": "Ben"}, admin="ben")


def _letter(client) -> str:
    return f"/api/reply-drafts/{client.post('/api/reply-drafts', json={'kind': 'letter'}).json()['id']}"


def test_a_letter_takes_a_look_and_the_next_one_starts_with_it(client) -> None:
    with signed_in(client, "anna"):
        path = _letter(client)
        assert client.get(path).json()["look"]["template"] == "modern"
        before = client.get(f"{path}/pdf").content
        look = client.patch(
            path, json={"look": {"template": "garden", "colour": "#7A3300"}, "subject": "Hallo"}
        ).json()["look"]
        assert (look["template"], look["layout"], look["colour"]) == ("garden", "monogram", "#7a3300")
        assert client.get(f"{path}/pdf").content != before
        assert "Garden, adjusted" in client.get(path.removeprefix("/api")).text
        assert client.get(_letter(client)).json()["look"] == look


@pytest.mark.parametrize(
    "look",
    [
        {"template": "nope"},
        {"layout": "nope"},
        {"font": "../secret"},
        {"colour": "red"},
        {"colour": '#000000"); panic('},
        {"info": "x"},
        {"name": "zwei\nZeilen"},
        {"size": 3},
    ],
)
def test_unknown_choices_are_refused(client, look) -> None:
    with signed_in(client, "anna"):
        assert client.patch(_letter(client), json={"look": look}).status_code == 422


def test_a_draft_from_before_the_gallery_keeps_its_design(client, db_session) -> None:
    with signed_in(client, "anna"):
        path = _letter(client)
        draft = db_session.query(LetterDraft).one()
        content = json.loads(draft.content)
        del content["look"]
        draft.content = json.dumps(content | {"design": "classic"})
        db_session.commit()
        assert "<b>Classic</b>" in client.get(path.removeprefix("/api")).text


def test_own_templates_belong_to_one_person(client, db_session) -> None:
    with signed_in(client, "anna"):
        body = {"name": " Verein ", "look": {"template": "office", "colour": "wine"}}
        kept = client.post(URL, json=body).json()["id"]
        assert client.post(URL, json=body).json()["id"] == kept  # the same name is replaced
        own = client.get(URL).json()["own"]
        assert [(one["name"], one["look"]["colour"], one["look"]["layout"]) for one in own] == [
            ("Verein", "wine", "foot")
        ]
        path = _letter(client)
        client.patch(path, json={"look": own[0]["look"]})
        assert "<b>Verein</b>" in client.get(path.removeprefix("/api")).text
    with signed_in(client, "ben"):  # the admin of the same Tribe
        assert client.get(URL).json()["own"] == []
        assert client.delete(f"{URL}/{kept}").status_code == 404
        assert "Verein" not in client.get(_letter(client).removeprefix("/api")).text
    with signed_in(client, "anna"):
        assert client.delete(f"{URL}/{kept}").status_code == 204
        assert client.get(path).json()["look"]["name"] == "Verein"  # the letter keeps its look
    assert db_session.query(LetterLook).count() == 0


def test_there_is_a_limit_for_own_templates(client, monkeypatch) -> None:
    monkeypatch.setattr(letter_looks, "MAX_OWN", 1)
    with signed_in(client, "anna"):
        assert client.post(URL, json={"name": "A", "look": {}}).status_code == 201
        assert client.post(URL, json={"name": "B", "look": {}}).status_code == 409


def test_pictures_need_valid_choices(client) -> None:
    with signed_in(client, "anna"):
        first = client.get(f"{URL}/picture?layout=band&colour=copper")
        assert first.content.startswith(b"\x89PNG") and first.headers["Cache-Control"].startswith("private")
        assert client.get(f"{URL}/picture?layout=band&colour=navy").content != first.content
        assert client.get(f"{URL}/picture?layout=nope").status_code == 422


@pytest.fixture(scope="module")
def browser():
    with launch_browser() as instance:
        yield instance


@pytest.mark.parametrize("width", [390, 1280])
def test_the_gallery_in_the_browser(client, db_session, browser, width) -> None:
    letter = make_letter(db_session, "anna", "Rechnung", "sonntag")
    with signed_in(client, "anna"), live_app(client) as address:
        page = browser.new_context(viewport={"width": width, "height": 900}).new_page()
        problems: list[str] = []
        page.on("pageerror", lambda error: problems.append(str(error)))
        path = _letter(client)
        page.goto(address + path.removeprefix("/api"))
        page.locator('[data-open="look"]').click()
        look = page.locator("#look")
        assert look.locator(".look-card").count() == 20
        look.get_by_role("button", name="Business").click()
        assert look.locator(".look-card:visible").count() == 5
        look.get_by_role("button", name="All", exact=True).click()
        # With the keyboard: the arrow goes from Modern to Classic.
        look.get_by_role("radio", name="Modern").focus()
        page.keyboard.press("ArrowRight")
        assert look.locator('[name="font"]').input_value() == "source_serif"
        # An own colour that is too pale gets a hint.
        look.locator('[name="colour"]').select_option("own")
        assert not page.locator("#look-pale").is_visible()
        look.locator('[name="own_colour"]').fill("#ffcc66")
        page.locator("#look-pale").wait_for()
        look.locator('[name="own_colour"]').fill("#3a2f6b")
        page.locator("#look-pale").wait_for(state="hidden")
        page.wait_for_function("document.getElementById('look-preview').src.includes('3a2f6b')")
        page.wait_for_function("document.getElementById('look-preview').naturalWidth > 0")
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        assert look.evaluate("one => one.scrollWidth <= one.clientWidth")
        look.get_by_label("Name of the template").fill("Mein Brief")
        look.get_by_role("button", name="Save as my template").click()
        page.locator('[data-open="look"]').get_by_text("Mein Brief").wait_for()
        page.wait_for_load_state("networkidle")  # page and test share one database connection
        assert client.get(path).json()["look"]["colour"] == "#3a2f6b"
        page.locator('[data-open="look"]').click()
        assert look.get_by_role("radio", name="Mein Brief").is_checked()
        page.once("dialog", lambda box: box.accept())
        look.get_by_role("button", name="Remove my template Mein Brief").click()
        look.get_by_role("radio", name="Mein Brief").wait_for(state="detached")
        # A reply has the same gallery.
        page.wait_for_load_state("networkidle")  # page and test share one database connection
        reply = client.post("/api/reply-drafts", json={"kind": "reply", "file_id": letter}).json()["id"]
        page.goto(f"{address}/reply-drafts/{reply}")
        page.locator('[data-open="look"]').click()
        look.get_by_text("Manor").click()
        look.get_by_role("button", name="Use this look").click()
        page.locator('[data-open="look"]').get_by_text("Manor").wait_for()
        page.wait_for_load_state("networkidle")  # page and test share one database connection
        assert client.get(f"/api/reply-drafts/{reply}").json()["look"]["layout"] == "monogram" and problems == []


def test_migration_up_and_down() -> None:
    path = Path(__file__).parents[1] / "migrations" / "versions" / "187_letter_looks.py"
    spec = importlib.util.spec_from_file_location("migration_187", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    engine = sa.create_engine("sqlite://")
    with engine.begin() as connection, Operations.context(MigrationContext.configure(connection)):
        module.upgrade()
        module.upgrade()
        columns = {column["name"] for column in sa.inspect(connection).get_columns("letter_looks")}
        assert columns == {column.name for column in LetterLook.__table__.columns}
        module.downgrade()
        module.downgrade()
        assert sa.inspect(connection).get_table_names() == []
    engine.dispose()
