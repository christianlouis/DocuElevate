"""A new document that is in the archive already waits for its owner's answer. All letters are invented."""

import base64
import json
import random
from datetime import timedelta
from unittest.mock import patch

import pytest
from PIL import Image, ImageDraw

from app.api.tribe_inbox import hand_over
from app.config import settings
from app.models import (
    AttentionItem,
    DuplicateCheck,
    DuplicateKey,
    DuplicateLook,
    FileRecord,
    Tribe,
    TribeMembership,
    UserProfile,
)
from app.services import duplicate_check as check
from app.tasks import duplicate_check as tasks
from app.tasks import extract_metadata_with_gpt as extract
from app.utils import attention_items as ai
from app.utils import trash
from app.utils.attention_feed import confirmation, feed_entry
from app.utils.duplicate_rules import Content, compare
from tests.browser import launch_browser
from tests.live_app import live_app
from tests.next_pages import make_letter, signed_in
from tests.test_duplicate_look import page, photo
from tests.test_duplicate_rules import invoice

DETAILS = {
    "title": "Heating service",
    "absender": "Waldhaus Heizungsbau GmbH",
    "reference_number": "R3301",
    "filename": "2025-04-24_Heating",
    "monetary_amounts": [{"amount_cents": 45577, "currency": "EUR"}],
}
OTHER = {
    **DETAILS,
    "reference_number": "R3302",
    "monetary_amounts": [{"amount": "99.37", "currency": "EUR"}],
}

PICTURE = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg=="
)


@pytest.fixture(autouse=True)
def switched_on(db_session, monkeypatch):
    monkeypatch.setattr(settings, "multi_user_enabled", True)
    monkeypatch.setattr(settings, "duplicate_check_enabled", True)
    monkeypatch.setattr(settings, "duplicate_check_percent", 80)
    monkeypatch.setattr(settings, "ui_interface_mode", "optional")
    from app import database

    for module in (check, tasks, extract):
        monkeypatch.setattr(module, "SessionLocal", database.SessionLocal)


@pytest.fixture
def queued():
    with patch.object(tasks.file_held_document, "delay") as delay:
        yield delay


@pytest.fixture
def embedded():
    with patch.object(extract.embed_metadata_into_pdf, "delay") as delay:
        yield delay


def invoice_terms() -> str:
    """The second page of the invented invoice."""
    return " ".join(
        f"Paragraph {n}: the work {word} by the company is paid within {n + 10} days after the {word} report."
        for n, word in enumerate(("planned", "finished", "checked", "repaired", "cleaned", "measured", "replaced"), 1)
    )


def filed(db, text=None, owner="anna", details=DETAILS, **fields) -> int:
    """A letter that is in the archive, with its keys."""
    text = text or invoice()
    fields = {"processed_file_path": "/x.pdf", "protection_level": "A", **fields}
    letter = make_letter(db, owner, "Old", ocr_text=text, ai_metadata=json.dumps(details), **fields)
    check.store_keys(db, letter, text)
    db.commit()
    return letter


def arrive(db, text=None, owner="anna", details=DETAILS, **fields) -> tuple[int, bool]:
    letter = make_letter(db, owner, "New", protection_level="A", **fields)
    text = text or invoice().replace("Filter", "Fi1ter")
    payload = {"filename": "a.pdf", "text": text, "metadata": details, "embed_options": {}, "found": {"facts": []}}
    held = check.hold_if_duplicate(letter, text, details, payload)
    db.expire_all()
    return letter, held


def question(db, file_id) -> AttentionItem:
    return db.query(AttentionItem).filter_by(kind=ai.KIND_DUPLICATE, file_id=file_id).one()


def state(db, file_id) -> str:
    db.expire_all()
    return check.check_of(db, file_id).state


# -- holding --------------------------------------------------------------------


def test_second_scan_waits_and_its_owner_is_asked(db_session):
    old = filed(db_session)
    new, held = arrive(db_session)
    assert held
    found = check.check_of(db_session, new)
    assert (found.state, found.other_id, found.percent >= 95) == (check.HELD, old, True)
    item = question(db_session, new)
    assert item.owner_id == "anna" and not item.agent_may_answer
    entry = feed_entry(db_session, item, "en")
    assert f"{found.percent}% in your archive already" in entry["question"] and "Heating service" in entry["question"]
    assert entry["recommended"] == check.DROP_NEW
    assert "Number: R3301 in both" in entry["lines"] and "Amount: 455.77 in both" in entry["lines"]
    assert db_session.get(FileRecord, new).ocr_text  # the card and a later comparison need it


def test_other_invoice_of_the_same_day_is_filed(db_session):
    filed(db_session)
    text = invoice("R3302", total="99,37", plant="00512", part="100234", net="83,50")
    new, held = arrive(db_session, text, details=OTHER)
    assert not held
    assert check.check_of(db_session, new) is None
    assert db_session.query(DuplicateKey).filter_by(file_id=new).count() > 10  # the next one is compared with it


@pytest.mark.parametrize(
    "fields",
    [
        {"owner": "ben"},
        {"superseded_by_id": 1},
        {"is_duplicate": True},
    ],
)
def test_what_is_not_in_the_own_archive_does_not_count(db_session, fields):
    filed(db_session, **fields)
    assert not arrive(db_session)[1]


def test_trash_does_not_count(db_session):
    old = filed(db_session)
    trash.move_to_trash(db_session, [db_session.get(FileRecord, old)], "anna")
    assert not arrive(db_session)[1]


def test_stack_is_not_compared_with_its_own_letters(db_session):
    stack = filed(db_session)
    _, held = arrive(db_session, split_parent_id=stack)
    assert not held
    # Two copies in one stack are another thing: the second one waits for the first.
    assert arrive(db_session, split_parent_id=stack)[1]


@pytest.mark.parametrize("fields", [{"processed_file_path": "/old.pdf"}, {"delivery_suppressed": True}])
def test_document_that_is_processed_again_does_not_wait(db_session, fields):
    filed(db_session)
    assert not arrive(db_session, **fields)[1]


def test_nothing_happens_while_it_is_switched_off(db_session, monkeypatch):
    monkeypatch.setattr(settings, "duplicate_check_enabled", False)
    filed(db_session)
    new, held = arrive(db_session)
    assert not held and not db_session.query(DuplicateKey).filter_by(file_id=new).count()


def test_failure_never_stops_a_document(db_session, monkeypatch):
    filed(db_session)
    monkeypatch.setattr(check, "_best", lambda *args: 1 / 0)
    assert arrive(db_session)[1] is False


def test_look_decides_where_the_text_is_not_enough(db_session, monkeypatch, tmp_path):
    for name, image in {"old": page(1), "new": photo(page(1)), "other": page(5)}.items():
        image.save(tmp_path / f"{name}.png")
    old = filed(db_session, original_file_path=str(tmp_path / "old.png"))
    blurred = " ".join(word if place % 3 else "xq" for place, word in enumerate(invoice().split()))
    by_text = compare(Content(blurred), check.content_of(db_session.get(FileRecord, old))).percent
    monkeypatch.setattr(settings, "duplicate_check_percent", by_text + 1)
    monkeypatch.setattr(check, "alike", lambda new, old: 0.3)
    details = {"title": "Heating"}
    assert not arrive(db_session, blurred, details=details, original_file_path=str(tmp_path / "other.png"))[1]
    db_session.query(DuplicateKey).filter(DuplicateKey.file_id != old).delete()
    db_session.commit()
    monkeypatch.setattr(check, "alike", lambda new, old: 1.0)
    assert arrive(db_session, blurred, details=details, original_file_path=str(tmp_path / "new.png"))[1]


def test_complete_copy_is_compared_and_not_the_photo_of_page_one(db_session):
    """A photo of page 1 is in every new scan as a whole, so each of them would seem to be the better version."""
    letter = invoice() + "\n" + invoice_terms()
    whole = filed(db_session, letter.replace("company", "cornpany"))  # read with a few mistakes
    filed(db_session, invoice())
    new, held = arrive(db_session, letter.replace("Filter", "Fi1ter"))
    assert held and check.check_of(db_session, new).other_id == whole


def test_better_copy_in_the_archive_counts(db_session, tmp_path):
    """The photo came first and has the same text. The new scan is better than it, but not than the scan after it."""
    page(1).save(tmp_path / "scan.png")
    photo(page(1)).save(tmp_path / "photo.png")
    filed(db_session, original_file_path=str(tmp_path / "photo.png"))
    scan = filed(db_session, original_file_path=str(tmp_path / "scan.png"))
    new, held = arrive(db_session, original_file_path=str(tmp_path / "scan.png"))
    found = check.check_of(db_session, new)
    assert held and found.other_id == scan
    assert check.recommendation(found) == check.DROP_NEW
    item = question(db_session, new)
    assert json.loads(item.context)["other"] == scan


def test_better_version_is_recommended(db_session, tmp_path):
    page(1).save(tmp_path / "scan.png")
    photo(page(1)).save(tmp_path / "photo.png")
    filed(db_session, original_file_path=str(tmp_path / "photo.png"))
    new, held = arrive(db_session, original_file_path=str(tmp_path / "scan.png"))
    assert held
    entry = feed_entry(db_session, question(db_session, new), "de")
    assert entry["recommended"] == check.REPLACE_OLD
    assert entry["reason"].startswith("Die neue Fassung ist die bessere:")
    details = check.details_of(check.check_of(db_session, new))
    assert details["quality"]["new"]["score"] > details["quality"]["old"]["score"] and details["look"] >= 70


def test_question_stands_without_its_pages(db_session, monkeypatch):
    monkeypatch.setattr(check, "read_look", lambda path: 1 / 0)
    filed(db_session)
    assert arrive(db_session)[1]


# -- answering -------------------------------------------------------------------


def answer(db, file_id, key, actor="anna", channel="web"):
    return ai.answer_question(db, question(db, file_id).id, key, actor, channel)


def test_dropped_document_goes_to_the_trash_and_can_come_back(db_session, queued):
    filed(db_session)
    new, _ = arrive(db_session)
    item, result = answer(db_session, new, check.DROP_NEW)
    assert "trash" in confirmation(db_session, item, check.DROP_NEW, result, "en")
    assert state(db_session, new) == check.DROPPED
    assert db_session.query(FileRecord).filter_by(id=new).first() is None
    queued.assert_not_called()
    assert ai.undo_answer(db_session, item, "anna")
    assert state(db_session, new) == check.HELD and db_session.query(FileRecord).filter_by(id=new).first()
    assert item.state == ai.STATE_OPEN


def test_taken_out_of_the_trash_it_is_filed_after_all(db_session, queued):
    filed(db_session)
    new, _ = arrive(db_session)
    answer(db_session, new, check.DROP_NEW)
    record = trash.trashed_only(db_session.query(FileRecord)).one()
    trash.restore(db_session, [record])
    queued.assert_called_once_with(new)
    assert state(db_session, new) == check.SEPARATE


def test_both_are_kept(db_session, queued, embedded):
    old = filed(db_session)
    new, _ = arrive(db_session)
    item, _result = answer(db_session, new, check.KEEP_BOTH)
    queued.assert_called_once_with(new)
    assert not ai.is_reversible(item)
    assert tasks.file_held_document(new) is True
    assert embedded.call_args.args[:1] == ("a.pdf",) and embedded.call_args.args[3] == new
    assert tasks.file_held_document(new) is False  # only once
    assert embedded.call_count == 1
    assert db_session.get(FileRecord, old).superseded_by_id is None
    # Processed again, it is not asked about a second time.
    assert check.hold_if_duplicate(new, invoice(), DETAILS, {}) is False


def test_new_version_takes_the_place_of_the_old_one(db_session, queued):
    old = filed(db_session)
    new, _ = arrive(db_session)
    answer(db_session, new, check.REPLACE_OLD)
    db_session.expire_all()
    assert db_session.get(FileRecord, old).superseded_by_id == new
    assert state(db_session, new) == check.REPLACED
    queued.assert_called_once_with(new)


def test_only_the_owner_may_answer_and_no_assistant(db_session, queued):
    filed(db_session)
    new, _ = arrive(db_session)
    for actor, channel in (("ben", "web"), ("anna", "mcp")):
        with pytest.raises(ai.NotAllowed):
            answer(db_session, new, check.DROP_NEW, actor, channel)
    assert state(db_session, new) == check.HELD


def test_legal_hold_is_not_thrown_away(db_session):
    filed(db_session)
    new, _ = arrive(db_session, legal_hold=True)
    with pytest.raises(ai.NotAllowed):
        answer(db_session, new, check.DROP_NEW)


def test_third_copy_is_compared_with_the_filed_one(db_session):
    old = filed(db_session)
    arrive(db_session)
    third, held = arrive(db_session)
    assert held and check.check_of(db_session, third).other_id == old


# -- upkeep ----------------------------------------------------------------------


def test_document_is_filed_when_the_other_one_is_gone(db_session, queued):
    old = filed(db_session)
    new, _ = arrive(db_session)
    assert check.release_lonely(db_session) == 0
    trash.move_to_trash(db_session, [db_session.get(FileRecord, old)], "anna")
    assert check.release_lonely(db_session) == 1
    queued.assert_called_once_with(new)
    assert question(db_session, new).state == ai.STATE_OBSOLETE


def test_question_moves_to_another_copy(db_session, queued):
    old, second = filed(db_session), filed(db_session)
    new, _ = arrive(db_session)
    assert check.check_of(db_session, new).other_id == old
    trash.move_to_trash(db_session, [db_session.get(FileRecord, old)], "anna")
    assert check.release_lonely(db_session) == 0
    db_session.expire_all()
    found = check.check_of(db_session, new)
    assert (found.state, found.other_id, bool(found.payload)) == (check.HELD, second, True)
    assert ai.context_of(question(db_session, new))["other"] == second
    queued.assert_not_called()


def test_lost_filing_is_started_again(db_session, queued):
    filed(db_session)
    new, _ = arrive(db_session)
    answer(db_session, new, check.KEEP_BOTH)
    assert check.undelivered(db_session) == []
    found = check.check_of(db_session, new)
    found.decided_at -= timedelta(hours=1)
    db_session.commit()
    assert check.undelivered(db_session) == [new]
    queued.reset_mock()
    assert tasks.tend_duplicates()["released"] == 0
    queued.assert_called_once_with(new)


def test_archive_is_read_once(db_session):
    first = make_letter(db_session, "anna", "A", ocr_text=invoice(), processed_file_path="/a.pdf")
    empty = make_letter(db_session, "anna", "B", ocr_text="short", processed_file_path="/b.pdf")
    make_letter(db_session, "anna", "C", ocr_text=invoice())  # on its way
    assert check.index_archive(db_session, 5) == 2
    assert db_session.query(DuplicateKey).filter_by(file_id=first).count() > 10
    assert [row.key for row in db_session.query(DuplicateKey).filter_by(file_id=empty)] == [check.NOTHING]
    assert check.index_archive(db_session, 5) == 0


# -- pages ------------------------------------------------------------------------


@pytest.mark.parametrize("interface", ["next", "classic"])
def test_card_shows_both_versions(db_session, client, interface):
    old = filed(db_session)
    new, _ = arrive(db_session)
    with signed_in(client, "anna", interface=interface):
        html = client.get("/attention/cards?kind=duplicate").text
    assert all(f"/api/files/{one}/pages/1/thumbnail?width=800" in html for one in (old, new))
    assert "Words in common" in html and "R3301" in html and "decisions-all" in html
    with signed_in(client, "ben", interface=interface):
        assert "R3301" not in client.get("/attention/cards?kind=duplicate").text


def test_waiting_document_is_not_on_the_shelf(db_session, client):
    old = filed(db_session)
    new, _ = arrive(db_session)
    from app.utils.shelf import letters

    with patch("app.utils.shelf.apply_owner_filter", lambda query, request: query):
        with patch("app.utils.shelf.apply_tribe_view", lambda query, request: query):
            assert [record.id for record in letters(db_session.query(FileRecord), None)] == [old]
    with signed_in(client, "anna", is_admin=True):
        assert "Waiting for your answer" in client.get("/admin/queue").text
    assert db_session.query(DuplicateCheck).filter_by(file_id=new).count() == 1


@pytest.fixture(scope="module")
def browser():
    with launch_browser() as started:
        yield started


def test_both_are_turned_together_and_all_follow_the_recommendation(db_session, client, browser, queued):
    """One version has two pages, the other one. What is recommended is chosen on every card with one tap."""
    from playwright.sync_api import expect

    filed(db_session)
    new = [arrive(db_session)[0] for _ in range(2)]
    with signed_in(client, "anna"), live_app(client) as address:
        tab = browser.new_context(viewport={"width": 1200, "height": 1500}).new_page()
        problems = []
        tab.on("pageerror", lambda error: problems.append(str(error)))

        def picture(route):
            file_id, number = (int(part) for part in route.request.url.split("/")[5:8:2])
            if number == 1 or (number == 2 and file_id in new):
                route.fulfill(body=PICTURE, content_type="image/png")
            else:
                route.fulfill(status=404)

        tab.route("**/thumbnail?*", picture)
        tab.goto(f"{address}/attention/cards?kind=duplicate")
        card = tab.locator(".decision").first
        card.locator('[data-turn="1"]:enabled').click()
        expect(card.locator(".versions-turn span")).to_have_text("Page 2")
        expect(card.locator(".version-none:visible")).to_have_count(1)
        expect(card.locator('[data-turn="1"]')).to_be_disabled()
        card.locator('[data-turn="-1"]').click()
        expect(card.locator(".version-none:visible")).to_have_count(0)
        tab.get_by_role("button", name="Follow the recommendation on all 2 cards").click()
        expect(tab.locator(".decision.is-settled")).to_have_count(2)
        expect(tab.locator("#decisions-all")).to_be_hidden()
        tab.goto(f"{address}/upcoming")  # leaving the page sends what was chosen
        assert problems == []
    assert {state(db_session, one) for one in new} == {check.DROPPED}


def app_entry(client, db, person: str, file_id: int) -> dict | None:
    """The question as the app of *person* gets it."""
    with signed_in(client, person):
        items = client.get("/api/attention/items?level=all").json()["items"]
    return next((item for item in items if item["file_id"] == file_id), None)


def test_app_gets_both_versions(db_session, client, tmp_path):
    page(1).save(tmp_path / "scan.png")
    photo(page(1)).save(tmp_path / "photo.png")
    old = filed(db_session, original_file_path=str(tmp_path / "scan.png"))
    new, _held = arrive(db_session, original_file_path=str(tmp_path / "photo.png"))
    sides = app_entry(client, db_session, "anna", new)["versions"]["sides"]
    assert [(side["key"], side["id"], side["title"]) for side in sides] == [
        ("new", new, "Heating service"),
        ("old", old, "Old"),
    ]
    assert [side["marks"]["better"] for side in sides] == [False, True]
    assert sides[1]["marks"]["pages"] == 1 and sides[1]["arrived"]


def test_app_names_no_document_the_reader_may_not_see(db_session, client):
    """The earlier document was given to somebody else since the question was asked."""
    old = filed(db_session)
    new, _held = arrive(db_session)
    other = db_session.get(FileRecord, old)
    other.owner_id, other.is_private, other.document_title = "ben", True, "Secret of Ben"
    db_session.commit()
    assert app_entry(client, db_session, "ben", new) is None
    entry = app_entry(client, db_session, "anna", new)
    assert entry["versions"] is None and "Secret of Ben" not in json.dumps(entry)


# -- documents without text ---------------------------------------------------------


def picture(path, seed: int, *, turned: float = 0.0, side: int = 900, quality: int = 90) -> str:
    """An invented photo: the same *seed* shows the same thing."""
    rng = random.Random(seed)  # noqa: S311
    image = Image.new("L", (900, 1200), 170)
    draw = ImageDraw.Draw(image)
    for _ in range(45):
        x, y, wide, high = rng.randrange(900), rng.randrange(1200), rng.randrange(40, 260), rng.randrange(40, 260)
        draw.ellipse((x - wide // 2, y - high // 2, x + wide // 2, y + high // 2), fill=rng.randrange(20, 250))
    image = image.rotate(turned, fillcolor=170)
    image.thumbnail((side, side))
    image.save(path, quality=quality)
    return str(path)


def filed_picture(db, path, owner="anna", **fields) -> int:
    fields = {"processed_file_path": "/x.pdf", "original_file_path": path, "protection_level": "A", **fields}
    return make_letter(db, owner, "Old photo", ocr_text="", ai_metadata="{}", **fields)


def arrive_picture(db, path, owner="anna", **fields) -> tuple[int, bool]:
    return arrive(db, text=" ", owner=owner, details={"title": "Photo"}, original_file_path=path, **fields)


def read_pictures(db) -> int:
    check.index_archive(db, 30)
    return check.index_looks(db, 30)


def test_second_photo_without_text_leads_to_a_question(db_session, tmp_path):
    old = filed_picture(db_session, picture(tmp_path / "a.jpg", 1))
    filed_picture(db_session, picture(tmp_path / "b.jpg", 2))
    assert read_pictures(db_session) == 2
    again = picture(tmp_path / "c.jpg", 1, turned=1, side=700, quality=50)
    new, held = arrive_picture(db_session, again)
    found = check.check_of(db_session, new)
    assert held and found.other_id == old and found.percent >= 80
    details = check.details_of(found)
    assert details["look"] >= 93 and details["words"] is None
    entry = feed_entry(db_session, question(db_session, new), "en")
    assert entry["lines"] and not any("0 %" in line.split(":")[-1].strip()[:4] for line in entry["lines"])


def test_photo_that_lies_upside_down_is_found(db_session, tmp_path):
    old = filed_picture(db_session, picture(tmp_path / "a.jpg", 1))
    read_pictures(db_session)
    new, held = arrive_picture(db_session, picture(tmp_path / "b.jpg", 1, turned=180))
    assert held and check.check_of(db_session, new).other_id == old


def test_different_photos_are_filed(db_session, tmp_path):
    for seed in range(2, 8):
        filed_picture(db_session, picture(tmp_path / f"{seed}.jpg", seed))
    read_pictures(db_session)
    assert not arrive_picture(db_session, picture(tmp_path / "new.jpg", 1))[1]


def test_photo_of_somebody_else_does_not_count(db_session, tmp_path):
    filed_picture(db_session, picture(tmp_path / "a.jpg", 1), owner="ben")
    read_pictures(db_session)
    assert not arrive_picture(db_session, picture(tmp_path / "b.jpg", 1))[1]


def test_icons_and_empty_sheets_say_nothing(db_session, tmp_path):
    empty = tmp_path / "empty.png"
    Image.new("L", (900, 1200), 250).save(empty)
    for number, path in enumerate((picture(tmp_path / "icon.jpg", 1, side=300), str(empty))):
        filed_picture(db_session, path)
        read_pictures(db_session)
        copy = tmp_path / f"copy{number}.png"
        Image.open(path).save(copy)
        assert not arrive_picture(db_session, str(copy))[1]
    assert db_session.query(DuplicateLook).filter(DuplicateLook.small.isnot(None)).count() == 0


def test_pictures_are_looked_at_once(db_session, tmp_path):
    filed_picture(db_session, picture(tmp_path / "a.jpg", 1))
    filed_picture(db_session, str(tmp_path / "gone.jpg"))
    never_read = filed_picture(db_session, picture(tmp_path / "b.jpg", 2))
    db_session.get(FileRecord, never_read).ocr_text = None
    db_session.commit()
    assert read_pictures(db_session) == 3
    assert read_pictures(db_session) == 0


def test_question_about_a_photo_moves_to_another_copy(db_session, queued, tmp_path):
    first = filed_picture(db_session, picture(tmp_path / "a.jpg", 1))
    second = filed_picture(db_session, picture(tmp_path / "b.jpg", 1, side=800))
    read_pictures(db_session)
    new, held = arrive_picture(db_session, picture(tmp_path / "c.jpg", 1, side=700))
    other = check.check_of(db_session, new).other_id
    assert held and other in (first, second)
    trash.move_to_trash(db_session, [db_session.get(FileRecord, other)], "anna")
    db_session.commit()
    assert check.release_lonely(db_session) == 0
    db_session.expire_all()
    assert check.check_of(db_session, new).other_id == ({first, second} - {other}).pop()
    assert state(db_session, new) == check.HELD


# -- post of a Tribe ----------------------------------------------------------------


@pytest.fixture
def tribes(db_session):
    """Tribe t1 with anna (admin) and ben, and another Tribe t2 of carl."""
    for tribe, people in (("t1", ("anna", "ben")), ("t2", ("carl",))):
        db_session.add(Tribe(id=tribe, tenant_id="default", name=tribe))
        db_session.add_all(
            TribeMembership(
                tenant_id="default", tribe_id=tribe, user_id=person, role="member" if person == "ben" else "admin"
            )
            for person in people
        )
    db_session.commit()


def tribe_post(db, tmp_path, **fields) -> int:
    """A filed letter in the inbox of Tribe t1."""
    path = tmp_path / "post.pdf"
    path.write_bytes(b"%PDF-1.4")
    fields = {"tribe_id": "t1", "tribe_intake": True, "assignment_pending": True, "is_private": True, **fields}
    return filed(db, processed_file_path=str(path), **fields)


@pytest.fixture
def delivered():
    with patch("app.api.tribe_inbox._deliver_now", return_value=1) as deliver:
        yield deliver


def give(db, file_id, person="ben"):
    """Choose *person* in the inbox and run the task that follows."""
    with patch.object(tasks.check_tribe_post, "delay") as delay:
        hand_over(db, db.get(FileRecord, file_id), [person], everyone=False, actor="anna", channel="web")
    return tasks.check_tribe_post(*delay.call_args.args)


def test_tribe_post_is_compared_once_its_person_is_known(db_session, tribes, tmp_path, delivered):
    old = filed(db_session, owner="ben")
    new = tribe_post(db_session, tmp_path)
    assert give(db_session, new)
    db_session.expire_all()
    assert check.check_of(db_session, new).other_id == old
    assert question(db_session, new).owner_id == "ben"
    delivered.assert_not_called()

    with patch.object(tasks.file_held_document, "delay") as queue:
        answer(db_session, new, check.KEEP_BOTH, actor="ben")
    tasks.file_held_document(*queue.call_args.args)
    assert delivered.call_args.args[1] == ["ben"]


@pytest.mark.parametrize("owner", ["anna", "carl"])
def test_tribe_post_is_not_compared_with_other_archives(db_session, tribes, tmp_path, delivered, owner):
    """Neither another member of the Tribe nor somebody from a second Tribe may shine through."""
    filed(db_session, owner=owner)
    assert not give(db_session, tribe_post(db_session, tmp_path))
    delivered.assert_called_once()


def test_post_for_the_whole_tribe_is_delivered_at_once(db_session, tribes, tmp_path, delivered):
    filed(db_session, owner="anna")
    letter = db_session.get(FileRecord, tribe_post(db_session, tmp_path))
    with patch.object(tasks.check_tribe_post, "delay") as delay:
        hand_over(db_session, letter, [], everyone=True, actor="anna", channel="web")
    delay.assert_not_called()
    delivered.assert_called_once()


def test_post_for_somebody_without_a_login_does_not_wait(db_session, tribes, tmp_path, delivered):
    """Nobody could answer the question."""
    db_session.add(UserProfile(user_id="ben"))
    filed(db_session, owner="ben")
    assert not give(db_session, tribe_post(db_session, tmp_path))
    assert not arrive(db_session, owner="ben")[1]


def test_post_that_finds_its_person_by_itself_waits_before_its_delivery(db_session, tribes, tmp_path, monkeypatch):
    from app import database
    from app.tasks import finalize_document_storage as finalize

    monkeypatch.setattr(finalize, "SessionLocal", database.SessionLocal)
    old = filed(db_session, owner="ben")
    new = tribe_post(db_session, tmp_path)

    def route(db, file_id):
        record = db.get(FileRecord, file_id)
        record.owner_id, record.assignment_pending = "ben", False
        db.commit()
        return "ben"

    with (
        patch.object(finalize, "route_or_learn", side_effect=route) as routed,
        patch.object(finalize, "dispatch_document_destinations") as dispatch,
        patch.object(finalize, "log_task_progress"),
    ):
        finalize.finalize_document_storage.run("a.pdf", str(tmp_path / "post.pdf"), {"title": "x"}, file_id=new)
        dispatch.assert_not_called()
        db_session.expire_all()
        assert check.check_of(db_session, new).other_id == old

        with patch.object(tasks.file_held_document, "delay") as queue:
            answer(db_session, new, check.KEEP_BOTH, actor="ben")
        with patch.object(finalize.finalize_document_storage, "delay") as again:
            tasks.file_held_document(*queue.call_args.args)
        assert again.call_args.kwargs["checked"] is True and again.call_args.kwargs["file_id"] == new
        assert routed.call_count == 1
