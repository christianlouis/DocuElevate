"""Senders of own letters (#2058): chosen per letter, copied into it, and private to one person."""

import importlib.util
from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations

from app.config import settings
from app.models import LetterSender
from app.services import letter_senders
from tests.browser import launch_browser
from tests.live_app import live_app
from tests.next_pages import make_tribe, signed_in

pytestmark = pytest.mark.integration

URL = "/api/letters/senders"
HOME = {"name": "Karla Beispiel", "street": "Lindenweg 4", "zip": "50667", "city": "Köln"}
OFFICE = {
    **HOME,
    "label": "Haus Ahornweg",
    "extra": "Hausverwaltung Ahornweg 12",
    "phone": "0221 123456",
    "email": "haus@example.org",
    "closing": "Freundliche Grüße",
    "under_name": "Verwalterin",
    "signature": "space",
    "look": {"template": "garden"},
}
TO = {"name": "FitWerk Studio GmbH", "street": "Ringstr. 12", "zip": "50672", "city": "Köln"}


@pytest.fixture(autouse=True)
def people(client, db_session, monkeypatch, tmp_path):
    for name, value in {
        "ui_interface_mode": "optional",
        "multi_user_enabled": True,
        "auth_enabled": True,
        "workdir": str(tmp_path),
    }.items():
        monkeypatch.setattr(settings, name, value)
    monkeypatch.setattr("app.tasks.embed_metadata_into_pdf.embed_metadata_into_pdf.delay", lambda *_, **__: None)
    make_tribe(db_session, "sonntag", {"anna": "Anna", "ben": "Ben"}, admin="ben")


def _add(client, values: dict) -> dict:
    answer = client.post(URL, json=values)
    assert answer.status_code == 201, answer.text
    return max(answer.json(), key=lambda one: one["id"])


def _letter(client) -> tuple[str, dict]:
    draft = client.post("/api/reply-drafts", json={"kind": "letter"}).json()
    return f"/api/reply-drafts/{draft['id']}", draft


def _text(client, path: str) -> str:
    import io

    from pypdf import PdfReader

    return "".join(PdfReader(io.BytesIO(client.get(f"{path}/pdf").content)).pages[0].extract_text().split())


def test_a_person_picks_one_of_two_senders_for_each_letter(client) -> None:
    with signed_in(client, "anna"):
        home, office = _add(client, HOME), _add(client, OFFICE)
        assert home["is_default"] and not office["is_default"]
        path, draft = _letter(client)
        assert draft["sender_id"] == home["id"] and draft["closing"] == "Mit freundlichen Grüßen"
        assert "HausverwaltungAhornweg12" not in _text(client, path)
        changed = client.patch(path, json={"sender_id": office["id"]}).json()
        assert changed["sender"]["extra"] == OFFICE["extra"] and changed["closing"] == "Freundliche Grüße"
        assert changed["signature"] == "space" and changed["look"]["template"] == "garden"
        text = _text(client, path)
        for part in ("HausverwaltungAhornweg12", "0221123456", "Verwalterin", "FreundlicheGrüße"):
            assert part in text
        # Going back takes nothing of the office along, except for the look, which the other one does not name.
        back = client.patch(path, json={"sender_id": home["id"]}).json()
        assert (back["contact"], back["under_name"], back["sender"]["extra"]) == ({}, "", "")
        assert client.patch(path, json={"sender_id": 999}).status_code == 409


def test_a_changed_sender_leaves_written_letters_alone(client) -> None:
    with signed_in(client, "anna"):
        home = _add(client, HOME)
        path, _ = _letter(client)
        client.patch(path, json={"recipient": TO, "subject": "Schlüssel", "body": "Guten Tag,\n\ndanke."})
        assert client.post(f"{path}/file").status_code == 200
        before = client.get(f"{path}/pdf").content
        client.patch(f"{URL}/{home['id']}", json={"street": "Neuer Weg 9", "under_name": "Neu"})
        assert client.get(f"{path}/pdf").content == before
        assert _letter(client)[1]["sender"]["street"] == "Neuer Weg 9"
        assert client.delete(f"{URL}/{home['id']}").json() == []
        assert client.get(f"{path}/pdf").content == before


def test_nobody_else_reads_or_uses_a_sender(client) -> None:
    with signed_in(client, "anna"):
        home = _add(client, HOME)
    with signed_in(client, "ben"):
        assert client.get(URL).json() == [] and client.get("/api/letters/address").json()["source"] == "none"
        assert client.patch(f"{URL}/{home['id']}", json={"name": "Ben"}).status_code == 404
        assert client.delete(f"{URL}/{home['id']}").status_code == 404
        path, _ = _letter(client)
        assert client.patch(path, json={"sender_id": home["id"]}).status_code == 409
        assert "Lindenweg" not in client.get(path).text


def test_an_address_changed_in_a_letter_belongs_to_its_sender(client) -> None:
    with signed_in(client, "anna"):
        _add(client, HOME)
        office = _add(client, OFFICE)
        path, _ = _letter(client)
        client.patch(path, json={"sender_id": office["id"]})
        client.patch(path, json={"sender": {**HOME, "street": "Postweg 1"}})
        streets = {one["label"]: (one["street"], one["extra"]) for one in client.get(URL).json()}
        assert streets == {"": ("Lindenweg 4", ""), "Haus Ahornweg": ("Postweg 1", OFFICE["extra"])}


def test_there_is_always_one_default(client, monkeypatch) -> None:
    def defaults(answer) -> list[str]:
        return [one["name"] for one in answer.json() if one["is_default"]]

    with signed_in(client, "anna"):
        first = _add(client, {**HOME, "name": "Eins"})
        second = _add(client, {**HOME, "name": "Zwei", "is_default": True})
        assert defaults(client.get(URL)) == ["Zwei"]
        assert defaults(client.patch(f"{URL}/{second['id']}", json={"is_default": False})) == ["Zwei"]
        assert defaults(client.delete(f"{URL}/{second['id']}")) == ["Eins"]
        monkeypatch.setattr(letter_senders, "MAX_SENDERS", 1)
        assert client.post(URL, json=HOME).status_code == 409
        assert first["signature"] == "none"


@pytest.mark.parametrize(
    "wrong", [{"zip": "1"}, {"name": ""}, {"email": "keine"}, {"phone": "1\n2"}, {"look": {"template": "no"}}, {"x": 1}]
)
def test_wrong_details_are_refused(client, wrong) -> None:
    with signed_in(client, "anna"):
        assert client.post(URL, json={**HOME, **wrong}).status_code == 422
        assert client.post(URL, json={**HOME, "look": {"font": "own:7"}}).status_code == 409


def test_a_picture_that_is_gone_is_not_asked_for(client) -> None:
    with signed_in(client, "anna"):
        _add(client, {**HOME, "signature": "picture"})
        assert _letter(client)[1]["signature"] == "none"


@pytest.mark.parametrize("width", [390, 1280])
def test_add_and_choose_in_the_browser(client, width) -> None:
    with signed_in(client, "anna"), live_app(client) as address, launch_browser() as browser:
        page = browser.new_context(viewport={"width": width, "height": 900}).new_page()
        problems: list[str] = []
        page.on("pageerror", lambda error: problems.append(str(error)))
        page.goto(f"{address}/account/letters")
        box = page.locator("#senders")
        for values in (HOME, OFFICE):
            for name in ("name", "street", "zip", "city"):
                box.locator(f'[name="{name}"]').fill(values[name])
            if values is OFFICE:
                box.locator('[name="extra"]').fill(OFFICE["extra"])
                box.locator("summary").first.click()
                for name in ("closing", "label", "email"):
                    box.locator(f'[name="{name}"]').fill(OFFICE[name])
                box.locator('[name="look"]').select_option(label="Garden")
                assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
            box.get_by_role("button", name="Save").click()
            box.get_by_text("The sender is saved.").wait_for()
            if values is HOME:
                box.get_by_role("button", name="Add a sender").click()
        box.get_by_role("button", name="Edit: Haus Ahornweg").click()
        box.locator("summary").first.click()
        page.wait_for_function("document.querySelector('#senders [name=look]').selectedOptions[0].text === 'Garden'")
        page.wait_for_load_state("networkidle")  # page and test share one database connection
        path, _ = _letter(client)
        page.goto(address + path.removeprefix("/api"))
        page.locator('[name="subject"]').fill("Schlüssel")
        page.locator('[data-open="sender"]').click()
        with page.expect_navigation():
            page.locator("#sender").get_by_role("button", name="Haus Ahornweg").click()
        assert page.locator('[name="closing"]').input_value() == "Freundliche Grüße"
        assert page.locator('[name="subject"]').input_value() == "Schlüssel"
        assert page.locator("#write-sender").get_by_text(OFFICE["extra"]).is_visible()
        assert problems == []


def test_the_empty_form_takes_nobody_out_of_another_field(client) -> None:
    """It opens by itself once the senders are loaded; by then somebody may be typing further down."""
    waiting = []
    with signed_in(client, "anna"), live_app(client) as address, launch_browser() as browser:
        page = browser.new_page()
        page.route("**/api/letters/senders", waiting.append)
        page.goto(f"{address}/account/letters")
        field = page.locator("form:not(#senders form) input[type=text]").first
        field.fill("karla")
        while not waiting:
            page.wait_for_timeout(20)
        waiting.pop().continue_()
        page.wait_for_selector("#senders form [name=name]")
        page.wait_for_timeout(200)
        page.keyboard.type("@lx")
        assert field.input_value() == "karla@lx"


def _migration(name: str):
    path = Path(__file__).parents[1] / "migrations" / "versions" / f"{name}.py"
    spec = importlib.util.spec_from_file_location(f"migration_{name}", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_migration_takes_over_the_own_addresses() -> None:
    module, proxy = _migration("189_letter_senders"), _migration("190_letter_proxy")
    engine = sa.create_engine("sqlite://")
    with engine.begin() as connection, Operations.context(MigrationContext.configure(connection)):
        connection.execute(sa.text("CREATE TABLE files (id INTEGER PRIMARY KEY)"))
        connection.execute(
            sa.text("CREATE TABLE letter_addresses (owner_id, party_key, name, extra, street, zip, city)")
        )
        connection.execute(
            sa.text(
                "INSERT INTO letter_addresses VALUES ('anna', '', 'Karla', '', 'Weg 4', '50667', 'Köln'),"
                " ('anna', 'fitwerk', 'FitWerk', '', 'Ring 1', '50672', 'Köln')"
            )
        )
        for _ in range(2):
            module.upgrade()
            proxy.upgrade()
        rows = connection.execute(sa.text("SELECT owner_id, name, street, is_default, signature FROM letter_senders"))
        assert [tuple(row) for row in rows] == [("anna", "Karla", "Weg 4", 1, "none")]
        columns = {column["name"] for column in sa.inspect(connection).get_columns("letter_senders")}
        assert columns == {column.name for column in LetterSender.__table__.columns}
        proxy.downgrade()
        proxy.downgrade()
        assert "on_behalf_of" not in {one["name"] for one in sa.inspect(connection).get_columns("letter_senders")}
        module.downgrade()
        module.downgrade()
        assert connection.execute(sa.text("SELECT count(*) FROM letter_addresses")).scalar() == 2
    engine.dispose()
