"""Cards that name what is wrong and let the person put it right there: details of a letter and failed deliveries."""

import json
from unittest.mock import patch

import pytest

from app.api.review_queue import enqueue_low_confidence_review
from app.models import AttentionItem, DocumentReviewItem, FileProcessingStep, FileRecord, UserIntegration
from app.utils import attention_items as ai
from app.utils.attention_feed import feed_entry
from app.utils.decision_cards import _TYPES, type_in_words
from app.utils.i18n import translate
from app.utils.protection import document_date
from tests.browser import launch_browser
from tests.next_pages import make_letter, make_tribe, signed_in
from tests.test_decision_cards import CARDS, _card, _open, _review, _state, accounts, visit  # noqa: F401

TEXT = "Stadtwerke Musterstadt, Kundenservice. Rechnung vom 03.11.2026 über Strom. " * 5
TOO_LARGE = "Upload to NOTION 'My Notion' failed: Notion PDF attachment exceeds the workspace upload limit (6.6 MB, limit 5.0 MB)"
GOOD = {"absender": "Stadtwerke", "date": "2026-11-03", "document_type": "Invoice"}
WRONG_DAY = {**GOOD, "date": "2025-01-09"}
UNCERTAIN = "Notion page creation outcome is unknown; inspect Notion before retrying"


@pytest.fixture(scope="module")
def browser():
    with launch_browser() as started:
        yield started


# -- details of a letter -------------------------------------------------------


@pytest.mark.parametrize(
    ("details", "text", "reason", "doubtful"),
    [
        ({"absender": "Stadtwerke AG", "date": "2026-11-03", "document_type": "Invoice"}, TEXT, "x", {}),
        ({"absender": "Telekom", "date": "2026-11-03", "document_type": "Invoice"}, TEXT, "x", {"absender": "text"}),
        ({"absender": "Stadtwerke", "date": "2025-01-09", "document_type": "Invoice"}, TEXT, "x", {"date": "text"}),
        ({"absender": "Telekom", "document_type": "Invoice"}, "short", "x", {"date": "Not found"}),
        (
            {"absender": "Unknown", "document_type": "Map"},
            "",
            "text_unreadable",
            {"absender": "Not found", "date": "Not found", "document_type": "hardly"},
        ),
    ],
)
def test_the_doubtful_details_are_named(db_session, details, text, reason, doubtful):
    card = _card(db_session, _review(db_session, details=details, reason=reason, ocr_text=text))
    found = {one["key"]: one["doubt"] for one in card["fields"] if one["doubt"]}
    assert set(found) == set(doubtful) and all(words in found[key] for key, words in doubtful.items())
    assert (card["recommended"] == "open_web") is bool(doubtful) and card["reason"]


@pytest.mark.parametrize(
    ("text", "recommended", "why"), [(TEXT, "ok", "stand in the text"), ("short", None, "hardly any")]
)
def test_without_a_doubtful_detail_the_card_says_what_to_do(client, db_session, text, recommended, why):
    """A percentage names no detail, so nobody can act on it. What was read is on the card either way."""
    item = _review(db_session, details=GOOD, ocr_text=text)
    db_session.query(DocumentReviewItem).update({"confidence_score": 0})
    db_session.commit()
    card = _card(db_session, item)
    assert why in card["reason"] and "%" not in card["reason"] and card["recommended"] == recommended
    with signed_in(client, "anna", "de"):
        html = client.get(CARDS).text
    assert "Stadtwerke" in html and "Rechnung" in html and "Invoice" not in html


@pytest.mark.parametrize(
    ("details", "text", "reason", "asked"),
    [
        (GOOD, TEXT, None, False),
        (GOOD, "short", None, True),
        ({**GOOD, "absender": "Telekom"}, TEXT, None, True),
        ({**GOOD, "date": "2025-01-09"}, TEXT, None, True),
        ({**GOOD, "document_type": "Unknown"}, TEXT, None, True),
        (GOOD, TEXT, "text_unreadable", True),
    ],
)
def test_a_new_document_is_only_asked_about_when_a_detail_is_doubtful(db_session, details, text, reason, asked):
    letter = make_letter(db_session, "anna", "Bill", ai_metadata=json.dumps(details), ocr_text=text)
    repair = {"text_repair": {"ran": True, "result": "failed"}} if reason else {}
    metadata = {**details, "confidence_score": 0, **repair}
    item = enqueue_low_confidence_review(db_session, db_session.get(FileRecord, letter), metadata, 70)
    assert (item is not None) is asked


@pytest.mark.parametrize(
    ("stored", "shown"),
    [
        ("Invoice", "Rechnung"),
        ("bank_statement", "Kontoauszug"),
        ("Rechnung", "Rechnung"),
        ("Laboratory Report", "Laborbefund"),
        ("Zebra", "Zebra"),
        (None, ""),
    ],
)
def test_the_type_is_in_the_language_of_the_reader(stored, shown):
    record = FileRecord(ai_metadata=json.dumps({"document_type": stored}))
    assert type_in_words(record, "de") == shown


def test_a_missing_detail_is_not_called_right(db_session):
    options = {
        o["key"]: o for o in feed_entry(db_session, _review(db_session, details=GOOD, ocr_text=TEXT), "en")["options"]
    }
    assert "like this" not in options["ok"]["label"]
    item = _review(db_session, details={"absender": "Stadtwerke", "document_type": "Invoice"}, ocr_text=TEXT)
    left = next(o for o in feed_entry(db_session, item, "en")["options"] if o["key"] == "ok")
    assert left["label"] == "Leave it like this" and "stays empty" in left["consequence"]


FOUND = [
    {"value": "2026-11-05", "shown": "Nov 5, 2026", "meaning": "Printed", "evidence": "Printed <b>05.11.2026</b>"},
    {"value": "2026-11-03", "shown": "Nov 3, 2026", "meaning": "Received", "evidence": "Received: 03.11.2026"},
]


@pytest.mark.parametrize(
    ("details", "doubt"), [({"absender": "Stadtwerke"}, "one of these"), (WRONG_DAY, "not in the text")]
)
def test_a_doubtful_date_comes_with_suggestions(db_session, monkeypatch, details, doubt):
    monkeypatch.setattr("app.utils.decision_cards.date_suggestions", lambda record, locale: FOUND)
    fields = feed_entry(db_session, _review(db_session, details=details, ocr_text=TEXT), "en")["fields"]
    day = next(one for one in fields if one["key"] == "date")
    assert day["suggestions"] == FOUND and day["value"] == details.get("date", "")
    assert all("suggestions" not in one for one in fields if one is not day)


def test_a_good_date_needs_no_suggestions(db_session, monkeypatch):
    monkeypatch.setattr("app.utils.decision_cards.date_suggestions", lambda record, locale: FOUND)
    fields = feed_entry(db_session, _review(db_session, details=GOOD, ocr_text=TEXT), "en")["fields"]
    assert not any("suggestions" in one for one in fields)


def test_a_suggested_date_is_saved_after_a_tap_and_save(visit, db_session, monkeypatch):  # noqa: F811
    monkeypatch.setattr("app.utils.decision_cards.date_suggestions", lambda record, locale: FOUND)
    item = _review(db_session, details={"absender": "Stadtwerke", "document_type": "Invoice"}, ocr_text=TEXT)
    page = visit()
    first, second = page.locator("[data-suggest]").all()
    assert "<b>05.11.2026</b>" in first.inner_text()
    save = page.locator(".decision-fields [type=submit]")
    first.click()
    assert first.get_attribute("aria-pressed") == "true" and save.is_visible()
    first.click()
    assert page.locator("input[name=date]").input_value() == "" and not save.is_visible()
    second.click()
    save.click()
    page.mouse.move(0, 0)
    with page.expect_response("**/metadata"):
        page.clock.run_for(15000)
    db_session.expire_all()
    assert str(document_date(db_session.get(FileRecord, item.file_id))) == "2026-11-03"


def test_every_known_type_has_a_name():
    assert all(translate(f"document_type.{key}", "de") != f"document_type.{key}" for key in _TYPES.values())


def test_a_missing_date_is_filled_in_on_the_card(visit, db_session):  # noqa: F811
    item = _review(db_session, details={"absender": "Stadtwerke", "filename": "Bill.pdf", "document_type": "Invoice"})
    page = visit()
    save = page.locator(".decision-fields [type=submit]")
    assert not save.is_visible() and page.locator("[data-answer=ok]").is_visible()
    assert page.locator(".decision-field.is-doubtful input").evaluate_all("all => all.map(one => one.name)") == ["date"]
    page.locator("input[name=date]").fill("2026-11-03")
    assert save.is_visible() and not page.locator("[data-answer=ok]").is_visible()
    save.click()
    assert "Nov 3, 2026" in page.locator(".decision-choice").inner_text()
    page.locator(".decision [data-undo]").click()
    assert _state(db_session, item.id)[0] == "open"
    save.click()
    page.mouse.move(0, 0)
    with page.expect_response("**/metadata"):
        page.clock.run_for(15000)
    page.get_by_text("Saved, the details count as checked.").wait_for()
    assert _state(db_session, item.id)[0] == "answered"
    record = db_session.get(FileRecord, item.file_id)
    assert document_date(record).isoformat() == "2026-11-03"
    assert json.loads(record.ai_metadata)["edited_fields"] == ["date"]


def test_a_refused_correction_opens_the_card_again(visit, db_session):  # noqa: F811
    _review(db_session, details={"absender": "Stadtwerke"})
    page = visit()
    page.route("**/metadata", lambda route: route.fulfill(status=404, body="{}", content_type="application/json"))
    page.locator("input[name=date]").fill("2026-11-03")
    page.locator(".decision-fields [type=submit]").click()
    page.mouse.move(0, 0)
    page.clock.run_for(15000)
    page.get_by_text("Your answer was not saved.").wait_for()
    assert page.locator("input[name=date]").input_value() == "2026-11-03"


def test_somebody_else_can_neither_see_nor_correct_the_details(client, db_session):
    item = _review(db_session, details={"absender": "Stadtwerke"})
    make_tribe(db_session, "other", {"ben": "Ben Sonntag"}, admin="ben")
    assert "Stadtwerke" not in _open(client, user="ben")
    with signed_in(client, "ben"):
        answer = client.patch(f"/api/files/{item.file_id}/metadata", json={"date": "2026-11-03"})
    assert answer.status_code == 404 and _state(db_session, item.id)[0] == "open"


def test_a_date_set_by_hand_counts_more_than_the_file_name(db_session):
    def day(**metadata):
        found = document_date(FileRecord(ai_metadata=json.dumps({"filename": "2023-10-01_Bill.pdf", **metadata})))
        return found and found.isoformat()

    assert day() == day(date="2026-11-03") == "2023-10-01"
    assert day(date="2026-11-03", edited_fields=["date"]) == "2026-11-03"
    assert day(date="", edited_fields=["date"]) is None


# -- a letter that did not reach a storage -------------------------------------


def test_the_app_gets_the_same_ways_out_as_the_card(client, db_session):
    item = _failed(db_session, TOO_LARGE)
    with signed_in(client, "anna"):
        [entry] = client.get("/api/attention/items").json()["items"]
    ways = {option["key"]: option for option in entry["ways"]["options"]}
    assert "retry" not in ways and "6.6" in entry["reason"]
    assert ways["link"]["send"]["path"] == f"/api/files/{item.file_id}/redeliver"
    assert ways["skip"]["send"]["path"] == "/api/files/skip-delivery"
    with signed_in(client, "ben"):
        assert client.get("/api/attention/items").json()["items"] == []


def _failed(db, error, *, kind="NOTION", name="My Notion", override=None, owner="anna", config=None) -> AttentionItem:
    base = {"attach_pdf": True, "document_url_base": "https://docs.example.com"}
    place = UserIntegration(
        owner_id=owner,
        direction="DESTINATION",
        integration_type=kind,
        name=name,
        config=json.dumps({**base, **(config or {})}),
    )
    db.add(place)
    db.flush()
    letter = make_letter(db, owner, "Letter")
    step = f"upload_to_user_integration_{place.id}"
    db.add(
        FileProcessingStep(
            file_id=letter, step_name=step, status="failure", error_message=error, delivery_override=override
        )
    )
    db.commit()
    item = ai.produce_delivery(db, letter, step)
    db.commit()
    return item


@pytest.mark.parametrize("interface", ["next", "classic"])
def test_a_card_says_what_went_wrong_and_offers_what_can_help(client, db_session, interface):
    _failed(db_session, TOO_LARGE)
    html = _open(client, interface=interface)
    assert "was not filed in My Notion" in html and "it has 6.6 MB, My Notion takes 5.0 MB at most" in html
    assert "Error message: “Notion PDF attachment exceeds" in html
    assert all(f">{words}" in html for words in ("Make it smaller", "Split it", "Send only a link", "Leave it out"))
    assert 'data-answer="retry"' not in html and html.count(">Recommended<") == 1


@pytest.mark.parametrize(
    ("override", "config", "offered", "best"),
    [
        (None, {}, ["shrink", "split", "link", "skip"], "shrink"),
        ("shrink", {}, ["split", "link", "skip"], "split"),
        ("split", {}, ["link", "skip"], "link"),
        (None, {"shrink_pdf": True, "size_policy": "split"}, ["shrink", "split", "link", "skip"], "link"),
    ],
)
def test_a_way_that_failed_is_not_offered_again(client, db_session, override, config, offered, best):
    from starlette.requests import Request

    from app.views.decision_delivery import ways_out

    item = _failed(db_session, TOO_LARGE, override=override, config=config)
    request = Request({"type": "http", "headers": [], "session": {"user": {"id": "anna"}}})
    with (
        patch("app.api.files.get_current_owner_id", return_value="anna"),
        patch("app.api.files.apply_owner_filter", side_effect=lambda query, _: query),
    ):
        found = ways_out(db_session, request, item, _card(db_session, item)["problems"], "en")
    assert [one["key"] for one in found["options"]] == offered and found["recommended"] == best
    assert bool(found["tried"]) is bool(override)


@pytest.mark.parametrize(
    ("error", "words", "offered"),
    [
        (UNCERTAIN, "did not confirm", ["It is missing there: send again", "It is there already"]),
        ("401 Unauthorized", "refuses the sign-in", ["Connect again", "Try again", "Leave it out"]),
        ("Paperless processing failed", "did not keep the exact reason", ["Try again", "Leave it out"]),
        ("Paperless processing failed: broken <b>file</b>", "broken &lt;b&gt;file", ["Try again", "Leave it out"]),
    ],
)
def test_every_cause_has_its_words_and_answers(client, db_session, error, words, offered):
    _failed(db_session, error)
    html = _open(client)
    assert words in html and all(f">{one}" in html for one in offered)
    assert "Make it smaller" not in html


def test_a_storage_of_somebody_else_is_never_named(db_session):
    item = _failed(db_session, "Upload to DROPBOX 'Private of Ben' failed: odd", owner="ben")
    item.owner_id = "anna"
    db_session.query(FileRecord).filter_by(id=item.file_id).update({"owner_id": "anna"})
    db_session.commit()
    card = _card(db_session, item)
    assert "Ben" not in json.dumps(card["problems"]) + card["reason"] and card["problems"][0]["cause"] == "gone"


def test_splitting_starts_from_the_card_and_settles_the_question(visit, db_session):  # noqa: F811
    item = _failed(db_session, TOO_LARGE, override="shrink")
    page = visit()
    with patch("app.api.files._queue_upload_retry", return_value={"task_id": "t"}) as queued:
        page.get_by_role("button", name="Split it").click()
        page.mouse.move(0, 0)
        with page.expect_response("**/redeliver"):
            page.clock.run_for(15000)
        page.get_by_text("Done.").wait_for()
    assert queued.call_count == 1 and _state(db_session, item.id)[0] == "answered"
    step = db_session.query(FileProcessingStep).filter_by(file_id=item.file_id).one()
    assert (step.status, step.delivery_override) == ("pending", "split")


def test_leaving_a_storage_out_settles_the_question(client, db_session):
    item = _failed(db_session, TOO_LARGE)
    body = {"destination": ai.context_of(item)["steps"][0], "file_ids": [item.file_id]}
    with signed_in(client, "ben"):
        assert client.post("/api/files/skip-delivery", json=body).status_code == 404
    assert _state(db_session, item.id)[0] == "open"
    with signed_in(client, "anna"):
        assert client.post("/api/files/skip-delivery", json=body).status_code == 200
    assert _state(db_session, item.id)[0] == "answered"


# -- the way back --------------------------------------------------------------


def test_the_letter_leads_back_to_its_question(visit, db_session):  # noqa: F811
    _review(db_session, "First")
    second = _review(db_session, "Second", details={"absender": "Somebody else"})
    page = visit()
    page.locator(f'[data-item="{second.id}"] a.decision-link').click()
    back = page.get_by_role("link", name="Back to your questions")
    back.wait_for()
    back.click()
    page.wait_for_url(f"**{CARDS}?first={second.id}")
    assert page.locator(".decision").first.get_attribute("data-item") == str(second.id)
