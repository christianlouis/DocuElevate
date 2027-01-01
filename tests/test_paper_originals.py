"""The number on a paper original (#1949): unique per Tribe, found again, handed to Paperless-ngx. Letters are invented."""

import json
import threading
from unittest.mock import MagicMock, patch

import pytest
import requests
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.config import settings
from app.database import Base
from app.models import (
    FileDestinationLink,
    FileRecord,
    IntegrationType,
    PaperOriginal,
    PaperSeries,
    Tribe,
    UserIntegration,
)
from app.services import paper_originals as service
from app.tasks import paper_number as tasks
from app.utils import trash
from app.utils.active_tribe import file_into_tribe
from app.utils.document_transfer import transfer
from app.utils.encryption import encrypt_value
from app.utils.page_completeness import mark_superseded, restore_superseded
from app.utils.paperless_fields import set_archive_number
from tests.browser import launch_browser
from tests.live_app import live_app
from tests.next_pages import make_letter, make_tribe, signed_in


@pytest.fixture(autouse=True)
def people(db_session, monkeypatch):
    """Anna and Ben share a Tribe, Carl is in another one, Dora is in none."""
    monkeypatch.setattr(settings, "multi_user_enabled", True)
    monkeypatch.setattr(settings, "ui_interface_mode", "optional")
    from app import database

    monkeypatch.setattr(tasks, "SessionLocal", database.SessionLocal)
    make_tribe(db_session, "oaks", {"anna": "Anna", "ben": "Ben"}, admin="anna")
    make_tribe(db_session, "pines", {"carl": "Carl"}, admin="carl")


@pytest.fixture(autouse=True)
def queued():
    with patch.object(tasks.send_paper_number, "delay") as delay:
        yield delay


def record_of(db, file_id) -> FileRecord:
    return db.query(FileRecord).filter_by(id=file_id).one()


def give(db, file_id, number=None, place=None) -> int:
    paper = service.assign(db, record_of(db, file_id), number, place)
    db.commit()
    return int(paper.number)


# ── Counting ─────────────────────────────────────────────────────────────


def test_a_tribe_counts_together_and_others_for_themselves(db_session):
    """A letter in the personal space of a member is kept in the same folders as those of the Tribe."""
    shared = make_letter(db_session, "anna", "Gas", tribe_id="oaks")
    personal = make_letter(db_session, "anna", "Doctor", is_private=True)
    of_ben = make_letter(db_session, "ben", "Car")
    of_carl = make_letter(db_session, "carl", "Phone", tribe_id="pines")
    of_dora = make_letter(db_session, "dora", "Water")
    assert [give(db_session, one) for one in (shared, personal, of_ben)] == [1, 2, 3]
    assert [give(db_session, one) for one in (of_carl, of_dora)] == [1, 1]
    assert give(db_session, shared) == 1  # asking again changes nothing


def test_a_number_is_never_given_twice(db_session):
    """It may still be written on a sheet after the number was removed or the letter deleted."""
    first, second, third = (make_letter(db_session, "anna", name) for name in ("A", "B", "C"))
    assert give(db_session, first) == 1
    assert service.remove(db_session, record_of(db_session, first)) == 1
    db_session.commit()
    assert give(db_session, second) == 2
    record = record_of(db_session, second)
    trash.move_to_trash(db_session, [record], "anna")
    trash.delete_permanently(db_session, [record])
    assert db_session.query(PaperOriginal).filter_by(file_id=second).count() == 0
    assert give(db_session, third) == 3


def test_a_number_that_is_on_the_paper_already(db_session):
    """It is taken as it is, counting goes on behind it, and a second paper cannot have it."""
    old, new, other = (make_letter(db_session, "anna", name) for name in ("A", "B", "C"))
    assert give(db_session, old, 120, " Blue   folder ") == 120
    assert service.paper_of(db_session, old).place == "Blue folder"
    assert give(db_session, new) == 121
    with pytest.raises(service.NumberTaken):
        give(db_session, other, 120)


def test_no_number_twice_for_a_person_who_changes_tribes(db_session):
    """Two Tribes: the personal letters count alone from then on, but behind every number the person has."""
    before = make_letter(db_session, "anna", "Before")
    assert give(db_session, before, 40) == 40
    make_tribe(db_session, "elms", {"anna": "Anna"})
    after = make_letter(db_session, "anna", "After")
    assert give(db_session, after) == 41
    with pytest.raises(service.NumberTaken):
        give(db_session, make_letter(db_session, "anna", "Third"), 40)


def test_the_highest_number_is_the_end(db_session):
    give(db_session, make_letter(db_session, "anna", "A"), service.MAX_NUMBER)
    with pytest.raises(service.SeriesFull):
        service.assign(db_session, record_of(db_session, make_letter(db_session, "anna", "B")))


def test_at_the_same_time_nobody_gets_the_same_number(tmp_path, monkeypatch):
    """Real connections to a real file: the first numbers of a new series, asked for at once."""
    monkeypatch.setattr(settings, "multi_user_enabled", False)
    engine = create_engine(
        f"sqlite:///{tmp_path / 'same.db'}", connect_args={"timeout": 30, "check_same_thread": False}
    )
    Base.metadata.create_all(engine)
    sessions = sessionmaker(bind=engine)
    with sessions() as db:
        ids = [make_letter(db, None, f"Letter {number}") for number in range(12)]
    start = threading.Barrier(len(ids))
    problems: list[Exception] = []

    def ask(file_id: int) -> None:
        try:
            start.wait()
            with sessions() as db:
                service.assign(db, db.get(FileRecord, file_id))
                db.commit()
        except Exception as exc:  # shown by the assertion below
            problems.append(exc)

    threads = [threading.Thread(target=ask, args=(one,)) for one in ids]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert not problems
    with sessions() as db:
        assert sorted(number for (number,) in db.query(PaperOriginal.number)) == list(range(1, 13))
        assert db.query(PaperSeries.last_number).scalar() == 12
    engine.dispose()


# ── Moving ───────────────────────────────────────────────────────────────


def _hand_over(db, file_id, actor, tribe, target):
    transfer(
        db,
        [record_of(db, file_id)],
        actor_id=actor,
        tribe=db.get(Tribe, tribe),
        target_id=target,
        visibility="private",
    )
    db.commit()


def test_given_to_somebody_else(db_session):
    """Inside the Tribe the paper stays in its folder. In another Tribe the number means nothing and is forgotten."""
    letter = make_letter(db_session, "anna", "School")
    give(db_session, letter, place="Box")
    _hand_over(db_session, letter, "anna", "oaks", "ben")
    assert service.paper_of(db_session, letter).place == "Box"
    make_tribe(db_session, "elms", {"ben": "Ben", "emma": "Emma"})
    _hand_over(db_session, letter, "ben", "elms", "emma")
    assert service.paper_of(db_session, letter) is None


def test_filed_into_the_tribe_later(db_session):
    """The number counts in the Tribe from the start, although the letter is still on its way."""
    make_tribe(db_session, "elms", {"anna": "Anna"})
    letter = make_letter(db_session, "anna", "Club", filing_tribe_id="elms")
    give(db_session, letter)
    assert service.paper_of(db_session, letter).series == "elms"
    file_into_tribe(db_session, record_of(db_session, letter))
    assert service.paper_of(db_session, letter).series == "elms"


def test_a_complete_scan_takes_the_number_over(db_session):
    old, new = make_letter(db_session, "anna", "Half"), make_letter(db_session, "anna", "Whole")
    give(db_session, old, 7, "Box")
    mark_superseded(db_session, record_of(db_session, old), record_of(db_session, new), {})
    db_session.commit()
    assert service.paper_of(db_session, old) is None
    assert (service.paper_of(db_session, new).number, service.paper_of(db_session, new).place) == (7, "Box")
    restore_superseded(db_session, record_of(db_session, old))
    db_session.commit()
    assert service.paper_of(db_session, old).number == 7
    assert service.paper_of(db_session, new) is None


# ── API and search ───────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("typed", "number"),
    [("143", 143), ("#143", 143), ("Nr. 143", 143), ("papier nr. 0143", 143), ("No 7", 7), ("0", None)]
    + [(other, None) for other in ("143 Euro", "12.50", "Nr", "", None, "1234567", "R143", "12 3", "0" * 9000 + "1")],
)
def test_what_counts_as_a_paper_number(typed, number):
    assert service.typed_number(typed) == number


def test_from_the_paper_to_its_folder(client, db_session, queued):
    letter = make_letter(db_session, "anna", "Tax office", tribe_id="oaks")
    private = make_letter(db_session, "anna", "Secret", is_private=True)
    url = f"/api/files/{letter}/paper"
    with signed_in(client, "anna"):
        assert client.get(url).json()["number"] is None
        assert client.put(url, json={"place": "Tax 2026"}).json()["number"] == 1
        assert client.put(url, json={"place": "Attic"}).json() | {"keep": None} == client.get(url).json()
        assert client.put(f"/api/files/{private}/paper", json={}).json()["number"] == 2
        assert client.put(f"/api/files/{private}/paper", json={"number": 1}).status_code == 409
        for wrong in ({"number": 0}, {"number": 1_000_000}, {"place": "x" * 201}, {"other": 1}):
            assert client.put(url, json=wrong).status_code == 422
    assert [call.args for call in queued.call_args_list] == [(letter, None), (private, None)]
    with signed_in(client, "ben"):
        assert client.get("/api/paper?number=1").json()["letters"] == [
            {"file_id": letter, "title": "Tax office", "place": "Attic"}
        ]
        assert client.get("/api/paper?number=2").json()["letters"] == []
        assert client.put(url, json={"place": "Mine"}).status_code == 404  # he may read it, not change it
        assert client.delete(url).status_code == 404
        page = client.get("/files?search=Nr.+1").text
        assert "Paper no. 1" in page and "Attic" in page and f'href="/files/{letter}"' in page
        page = client.get("/files?search=2").text
        assert "Secret" not in page and "Paper no. 2" not in page


def test_another_tribe_cannot_find_the_number(client, db_session):
    letter = make_letter(db_session, "anna", "Tax office", tribe_id="oaks")
    give(db_session, letter, 55, "Attic")
    with signed_in(client, "carl"):
        assert client.get("/api/paper?number=55").json() == {"letters": []}
        assert client.get(f"/api/files/{letter}/paper").status_code == 404
        assert client.put(f"/api/files/{letter}/paper", json={}).status_code == 404
        assert client.delete(f"/api/files/{letter}/paper").status_code == 404
        for path in ("/files?search=55", "/files?search=55&ui=classic", "/api/files?search=55"):
            answer = client.get(path).text
            assert "Tax office" not in answer and "Attic" not in answer
        own = make_letter(db_session, "carl", "Phone", tribe_id="pines")
        # That the number exists somewhere else is not given away either.
        assert client.put(f"/api/files/{own}/paper", json={"number": 55}).json()["number"] == 55


def test_the_lists_find_it_too(client, db_session):
    letter = make_letter(db_session, "anna", "Tax office")
    give(db_session, letter, 55)
    with signed_in(client, "anna", interface="classic"):
        assert "Tax office" in client.get("/files?search=55").text
        assert [one["id"] for one in client.get("/api/files?search=55").json()["files"]] == [letter]


def test_signed_out_nobody_gets_a_number(client, db_session):
    letter = make_letter(db_session, "anna", "Tax office")
    client.cookies.clear()
    with patch.object(settings, "auth_enabled", True):
        answer = client.get(f"/api/files/{letter}/paper", follow_redirects=False)
    assert answer.status_code in (302, 401, 404)


def test_remove_and_pages_of_both_interfaces(client, db_session, queued):
    letter = make_letter(db_session, "anna", "Tax office", tribe_id="oaks")
    give(db_session, letter, 9, "Attic <b>")
    for interface in ("next", "classic"):
        with signed_in(client, "anna", interface=interface):
            page = client.get(f"/files/{letter}").text
            assert "No. 9 · Attic &lt;b&gt;" in page and "data-paper-open" in page
        with signed_in(client, "ben", interface=interface):
            page = client.get(f"/files/{letter}").text
            assert "No. 9 · Attic" in page and "data-paper-open" not in page
    with signed_in(client, "anna"):
        assert client.delete(f"/api/files/{letter}/paper").json()["number"] is None
        assert client.delete(f"/api/files/{letter}/paper").status_code == 200
    assert [call.args for call in queued.call_args_list] == [(letter, 9)]


# ── Paperless-ngx ────────────────────────────────────────────────────────


class Paperless:
    """One document in a pretended Paperless."""

    def __init__(self, number=None, refuse=None):
        self.number, self.refuse, self.sent = number, refuse, []

    def _answer(self, status, body=None):
        answer = MagicMock(status_code=status)
        answer.json.return_value = body
        answer.raise_for_status.side_effect = requests.HTTPError(str(status)) if status >= 400 else None
        return answer

    def get(self, url, **_):
        assert url == "https://paper.test/api/documents/8/"
        return self._answer(200, {"id": 8, "archive_serial_number": self.number})

    def patch(self, url, json, **_):
        if self.refuse:
            return self._answer(self.refuse)
        self.sent.append(json)
        self.number = json["archive_serial_number"]
        return self._answer(200, {})

    def __enter__(self):
        self._patches = [
            patch("requests.get", self.get),
            patch("requests.patch", self.patch),
            patch("app.utils.trashed_copies.find_blocked_integration_host", return_value=None),
        ]
        for one in self._patches:
            one.start()
        return self

    def __exit__(self, *_):
        for one in self._patches:
            one.stop()


@pytest.mark.parametrize(
    ("there", "number", "previous", "refuse", "state", "after"),
    [
        (None, 12, None, None, "sent", 12),
        (12, 12, None, None, "sent", 12),
        (12, 15, 12, None, "sent", 15),
        (12, None, 12, None, "sent", None),
        (99, 12, None, None, "taken", 99),
        (99, None, 12, None, "taken", 99),
        (None, 12, None, 400, "taken", None),
    ],
)
def test_the_number_in_paperless(there, number, previous, refuse, state, after):
    """A number that somebody gave the document there is never replaced."""
    with Paperless(there, refuse) as paperless:
        assert set_archive_number("https://paper.test/", {}, 8, number, previous) == state
    assert paperless.number == after


def _delivered(db, letter, owner="anna"):
    integration = UserIntegration(
        owner_id=owner,
        direction="DESTINATION",
        integration_type=IntegrationType.PAPERLESS,
        name="Paperless",
        config=json.dumps({"host": "https://paper.test"}),
        credentials=encrypt_value(json.dumps({"api_token": "t"})),
        is_active=True,
    )
    db.add(integration)
    db.flush()
    link = "https://paper.test/documents/8/details"
    db.add(FileDestinationLink(file_id=letter, destination=f"user_integration_{integration.id}", url=link))
    db.commit()
    return int(integration.id)


def test_a_number_given_after_the_delivery_reaches_paperless(db_session):
    letter = make_letter(db_session, "anna", "Gas")
    _delivered(db_session, letter)
    give(db_session, letter, 31)
    with Paperless() as paperless:
        assert tasks.send_paper_number.run(letter) == "sent"
        assert tasks.send_paper_number.run(letter) == "sent"  # a second run sends nothing
        assert paperless.sent == [{"archive_serial_number": 31}]
        give(db_session, letter, 32)
        tasks.send_paper_number.run(letter, 31)
        service.remove(db_session, record_of(db_session, letter))
        db_session.commit()
        tasks.send_paper_number.run(letter, 32)
    assert paperless.sent[1:] == [{"archive_serial_number": 32}, {"archive_serial_number": None}]


def test_a_blocked_address_is_never_asked(db_session):
    letter = make_letter(db_session, "anna", "Gas")
    _delivered(db_session, letter)
    give(db_session, letter, 31)
    blocked = patch("app.utils.trashed_copies.find_blocked_integration_host", return_value="paper.test")
    with Paperless() as one, blocked:
        assert tasks.send_paper_number.run(letter) is None
    assert one.sent == []


def test_the_page_says_when_paperless_has_the_number_already(client, db_session):
    letter = make_letter(db_session, "anna", "Gas")
    _delivered(db_session, letter)
    give(db_session, letter, 31)
    with Paperless(refuse=400):
        assert tasks.send_paper_number.run(letter) == "taken"
    db_session.expire_all()
    with signed_in(client, "anna"):
        assert client.get(f"/api/files/{letter}/paper").json()["paperless"] == "taken"
        assert "Paperless-ngx did not take the number over" in client.get(f"/files/{letter}").text


def test_a_number_that_was_there_before_the_delivery(db_session):
    """The upload sends it along. Somebody in another Tribe who gets a copy does not get the number."""
    letter = make_letter(db_session, "anna", "Gas")
    of_anna, of_ben, of_carl = (_delivered(db_session, letter, owner) for owner in ("anna", "ben", "carl"))
    args = (letter, "https://paper.test", {}, 8)
    with Paperless() as paperless:
        assert tasks.send_number_of(*args, of_anna) is None  # no number yet
        give(db_session, letter, 31)
        assert tasks.send_number_of(*args, of_carl) is None
        assert paperless.sent == []
        assert tasks.send_number_of(*args, of_ben) == "sent"
    with patch("requests.get", side_effect=requests.ConnectionError):
        assert tasks.send_number_of(*args, of_anna) == "failed"  # and the delivery goes on


# ── In a browser ─────────────────────────────────────────────────────────


@pytest.mark.parametrize("interface", ["next", "classic"])
def test_give_a_number_in_the_browser(client, db_session, interface):
    give(db_session, make_letter(db_session, "anna", "Older"), 11, "Blue folder")
    letter = make_letter(db_session, "anna", "Gas")
    with signed_in(client, "anna", interface=interface), live_app(client) as address, launch_browser() as browser:
        page = browser.new_page()
        page.goto(f"{address}/files/{letter}")
        page.click("[data-paper-open]")
        assert page.input_value("#paper-place") == "Blue folder"  # the place used last
        page.fill("#paper-number", "eleven")
        page.click("#paper-original .turn-save")
        assert "1 to 999999" in page.inner_text("[data-paper-error]")
        page.fill("#paper-number", "11")
        page.click("#paper-original .turn-save")
        page.wait_for_function("document.querySelector('[data-paper-error]').textContent.includes('Another paper')")
        page.fill("#paper-number", "")
        page.click("#paper-original .turn-save")
        page.wait_for_selector("[data-paper-number]")
        assert page.inner_text("[data-paper-number]") == "12"
        with page.expect_navigation():
            page.click("[data-paper-done] .turn-save")
        page.get_by_text("No. 12 · Blue folder").wait_for()
        page.goto("about:blank")
