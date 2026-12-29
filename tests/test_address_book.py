"""The address book (#2063): read from the own letters by rules, corrected by hand, suggested while typing."""

import datetime as dt
import importlib.util
import json
from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations

from app.config import settings
from app.models import FileRecord, LetterAccount, LetterAddress
from app.services import address_book
from app.utils.letter_reading import find_address
from tests.browser import launch_browser
from tests.live_app import live_app
from tests.next_pages import make_letter, make_tribe, signed_in

pytestmark = pytest.mark.integration

BOOK = "/api/letters/addresses"
WORKS = "Stadtwerke Musterstadt GmbH"
OLD = "Stadtwerke Musterstadt GmbH\nHafenstr. 1\n12345 Musterstadt\n\nRechnung"
NEW = "Stadtwerke Musterstadt GmbH\nRingstr. 9\n12347 Musterstadt\n\nRechnung"
MINE = {"name": "Stadtwerke Musterstadt", "street": "Postfach 12 34", "zip": "12340", "city": "Musterstadt"}


@pytest.fixture(autouse=True)
def people(client, db_session, monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "ui_interface_mode", "optional")
    monkeypatch.setattr(settings, "multi_user_enabled", True)
    monkeypatch.setattr(settings, "auth_enabled", True)
    monkeypatch.setattr(settings, "workdir", str(tmp_path))
    make_tribe(db_session, "sonntag", {"anna": "Anna", "ben": "Ben"}, admin="anna")


def _letter(db, text: str, day: str, sender: str = WORKS, owner: str = "anna", **fields) -> FileRecord:
    metadata = json.dumps({"title": "Rechnung", "absender": sender, "date": day})
    return db.get(
        FileRecord, make_letter(db, owner, "Rechnung", "sonntag", ai_metadata=metadata, ocr_text=text, **fields)
    )


def _names(client, text: str) -> list[str]:
    return [one["address"]["name"] for one in client.get(f"{BOOK}/suggest", params={"q": text}).json()]


def test_the_newest_letter_wins_and_an_own_correction_stays(client, db_session) -> None:
    newest = _letter(db_session, NEW, "2026-11-02")
    assert address_book.read_letter(db_session, newest) and not address_book.read_letter(db_session, newest)
    assert not address_book.read_letter(db_session, _letter(db_session, OLD, "2024-01-10"))
    db_session.commit()
    with signed_in(client, "anna"):
        (entry,) = client.get(f"{BOOK}/suggest?q=stadtw").json()
        assert entry["address"]["street"] == "Ringstr. 9" and entry["source"] == "letter"
        assert entry["file_id"] == newest.id and entry["letter_day"] == "2026-11-02"
        changed = client.put(f"{BOOK}/{entry['id']}", json=MINE)
        assert changed.status_code == 200 and changed.json()["source"] == "person"
        assert not address_book.read_letter(db_session, _letter(db_session, OLD, "2026-12-01"))
        (entry,) = client.get(f"{BOOK}/suggest?q=musterst 12340").json()
        assert entry["address"]["street"] == "Postfach 12 34"


def test_what_was_removed_does_not_come_back(client, db_session) -> None:
    address_book.read_letter(db_session, _letter(db_session, OLD, "2026-10-01"))
    db_session.commit()
    with signed_in(client, "anna"):
        (entry,) = client.get(BOOK).json()["entries"]
        assert client.delete(f"{BOOK}/{entry['id']}").status_code == 204
        assert client.delete(f"{BOOK}/{entry['id']}").status_code == 404
        assert not address_book.read_letter(db_session, _letter(db_session, NEW, "2026-12-01"))
        assert client.get(BOOK).json() == {"entries": [], "total": 0}
        assert db_session.query(LetterAddress).one().street == ""
        assert client.post(BOOK, json=MINE).status_code == 201  # adding it by hand works again
        assert _names(client, "stadtwerke") == [MINE["name"]]


def test_a_new_name_leaves_no_second_entry(client) -> None:
    with signed_in(client, "anna"):
        first = client.post(BOOK, json=MINE).json()
        client.put(f"{BOOK}/{first['id']}", json={**MINE, "name": "Energie Musterstadt"})
        assert [one["address"]["name"] for one in client.get(BOOK).json()["entries"]] == ["Energie Musterstadt"]


def test_own_entries_come_first(client, db_session) -> None:
    address_book.read_letter(db_session, _letter(db_session, OLD, "2026-10-01"))
    db_session.commit()
    with signed_in(client, "anna"):
        client.post(BOOK, json={**MINE, "name": "Zahnarzt Beispiel", "street": "Am Markt 3"})
        assert _names(client, "musterstadt") == ["Zahnarzt Beispiel", WORKS]
        assert _names(client, "m") == [] and _names(client, "%%") == [] and _names(client, "nichts") == []


def test_what_never_feeds_it(db_session) -> None:
    for fields in (
        {"protection_level": "E"},
        {"is_duplicate": True},
        {"deleted_at": dt.datetime.now(dt.timezone.utc)},
    ):
        record = _letter(db_session, OLD, "2026-10-01")
        for name, value in fields.items():
            setattr(record, name, value)
        assert not address_book.read_letter(db_session, record)
    # The own address in the window is not the sender's.
    assert not address_book.read_letter(
        db_session, _letter(db_session, f"{WORKS}\n\nAnna Beispiel\nLindenweg 4\n50667 Köln", "2026-10-01")
    )
    assert db_session.query(LetterAddress).count() == 0


def test_nobody_else_sees_it(client, db_session) -> None:
    address_book.read_letter(db_session, _letter(db_session, OLD, "2026-10-01"))
    db_session.commit()
    entry = db_session.query(LetterAddress).one().id
    with signed_in(client, "ben"):
        assert _names(client, "stadtwerke") == [] and client.get(BOOK).json()["total"] == 0
        assert client.put(f"{BOOK}/{entry}", json=MINE).status_code == 404
        assert client.delete(f"{BOOK}/{entry}").status_code == 404


def test_the_own_address_is_no_entry(client) -> None:
    with signed_in(client, "anna"):
        client.put("/api/letters/address", json={"name": "Anna", "street": "Weg 1", "zip": "50667", "city": "Köln"})
        assert client.get(BOOK).json()["total"] == 0 and _names(client, "anna") == []
        for wrong in ({**MINE, "name": ""}, {**MINE, "name": "???"}, {**MINE, "street": "a\nb"}):
            assert client.post(BOOK, json=wrong).status_code == 422


def test_older_letters_first_as_a_trial(db_session) -> None:
    _letter(db_session, NEW, "2026-11-02")
    _letter(db_session, OLD, "2024-01-10")
    _letter(db_session, OLD, "2026-11-03", owner="ben")
    db_session.commit()
    since = dt.date.today() - dt.timedelta(days=5)
    trial = address_book.read_older(db_session, "anna", since=since, apply=False)
    assert trial["letters"] == 2 and trial["new_addresses"] == 1 and db_session.query(LetterAddress).count() == 0
    address_book.read_older(db_session, "anna", since=since, apply=True)
    row = db_session.query(LetterAddress).one()
    assert (row.owner_id, row.street) == ("anna", "Ringstr. 9")
    assert address_book.read_older(db_session, "anna", since=since, apply=True)["new_addresses"] == 0


def test_a_new_letter_feeds_it_while_it_is_processed(db_session, monkeypatch) -> None:
    from app.tasks import extract_metadata_with_gpt as task

    record = _letter(db_session, "", "2026-11-02")
    db_session.commit()

    class Same:
        def __enter__(self):
            return db_session

        def __exit__(self, *_):
            return False

    monkeypatch.setattr(task, "SessionLocal", Same)
    task._attach_matter(record.id, {"absender": WORKS, "date": "2026-11-02"}, NEW)
    assert db_session.query(LetterAddress).one().street == "Ringstr. 9"


@pytest.fixture(scope="module")
def browser():
    with launch_browser() as instance:
        yield instance


def test_suggestions_with_the_keyboard_in_the_browser(client, db_session, browser, monkeypatch) -> None:
    letter = _letter(db_session, OLD.replace("GmbH", "<b>GmbH"), "2026-10-01")
    address_book.read_letter(db_session, letter)
    address_book.read_letter(db_session, _letter(db_session, OLD, "2026-10-01"))
    db_session.commit()
    monkeypatch.setattr("app.views.letters.account_of", lambda *_: LetterAccount(live=False))
    with signed_in(client, "anna"), live_app(client) as address:
        page = browser.new_context(viewport={"width": 390, "height": 844}).new_page()
        problems: list[str] = []
        page.on("pageerror", lambda error: problems.append(str(error)))

        # The form that sends a document
        page.goto(f"{address}/files/{letter.id}/letter")
        name = page.get_by_label("Name or company")
        name.press_sequentially("Stadtw")
        page.locator(".address-list [role=option]").wait_for()
        assert "From the letter of" in page.locator(".address-list [role=option]").inner_text()
        assert name.get_attribute("aria-expanded") == "true"
        name.press("ArrowDown")
        assert name.get_attribute("aria-activedescendant") == page.locator(".address-list [role=option]").get_attribute(
            "id"
        )
        name.press("Enter")
        page.locator(".address-list [role=option]").wait_for(state="hidden")
        form = "Alpine.$data(document.querySelector('[data-recipient]')).form.recipient"
        assert page.evaluate(f"{form}.street") == "Hafenstr. 1" and page.evaluate(f"{form}.zip") == "12345"
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")

        # The letter editor
        draft = client.post("/api/reply-drafts", json={"kind": "letter"}).json()["id"]
        page.goto(f"{address}/reply-drafts/{draft}")
        page.locator('[name="recipient.name"]').press_sequentially("muster")
        page.locator(".address-list [role=option]").click()
        assert page.locator('[name="recipient.street"]').input_value() == "Hafenstr. 1"
        page.locator(".sheet").get_by_text("Hafenstr. 1").wait_for(state="attached")

        # The page of the address book
        page.goto(f"{address}/account/addresses")
        page.get_by_role("button", name="Change").click()
        page.get_by_label("Street and number, or P.O. box").fill("Neue Str. 2")
        page.get_by_role("button", name="Save").click()
        page.get_by_text("Entered or used by you").wait_for()
        page.get_by_role("button", name="Remove").click()
        page.get_by_text("Your address book is still empty").wait_for()
        assert problems == []


def test_migration_up_and_down() -> None:
    def load(name: str):
        path = Path(__file__).parents[1] / "migrations" / "versions" / f"{name}.py"
        spec = importlib.util.spec_from_file_location(name, path)
        assert spec and spec.loader
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    engine = sa.create_engine("sqlite://")
    drafts, book = load("178_letter_drafts"), load("184_address_book")
    with engine.begin() as connection:
        connection.execute(sa.text("CREATE TABLE files (id INTEGER PRIMARY KEY)"))
        connection.execute(sa.text("CREATE TABLE contracts (id INTEGER PRIMARY KEY)"))
        with Operations.context(MigrationContext.configure(connection)):
            drafts.upgrade()
            connection.execute(sa.text("INSERT INTO letter_addresses (owner_id, party_key) VALUES ('anna', 'x')"))
            book.upgrade()
            book.upgrade()
            columns = {column["name"] for column in sa.inspect(connection).get_columns("letter_addresses")}
            assert columns == {column.name for column in LetterAddress.__table__.columns}
            assert connection.execute(sa.text("SELECT source, hidden FROM letter_addresses")).one() == ("person", 0)
            book.downgrade()
            assert connection.execute(sa.text("SELECT count(*) FROM letter_addresses")).scalar() == 1
            assert "source" not in {c["name"] for c in sa.inspect(connection).get_columns("letter_addresses")}
    engine.dispose()


def test_the_switch_of_the_address_check_comes_and_goes() -> None:
    path = Path(__file__).parents[1] / "migrations" / "versions" / "185_address_check.py"
    spec = importlib.util.spec_from_file_location("migration_185", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    engine = sa.create_engine("sqlite://")
    with engine.begin() as connection:
        connection.execute(sa.text("CREATE TABLE user_profiles (id INTEGER PRIMARY KEY)"))
        connection.execute(sa.text("INSERT INTO user_profiles (id) VALUES (1)"))
        with Operations.context(MigrationContext.configure(connection)):
            module.upgrade()
            module.upgrade()
            assert connection.execute(sa.text("SELECT address_check_enabled FROM user_profiles")).scalar() == 1
            module.downgrade()
            assert len(sa.inspect(connection).get_columns("user_profiles")) == 1
    engine.dispose()


def test_a_line_drawn_behind_the_town_is_no_part_of_it() -> None:
    found = find_address("Muster GmbH\nLindenweg 4\n50667 Nidda---------", "Muster GmbH")
    assert found is not None and found.city == "Nidda"
