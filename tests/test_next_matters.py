"""Pages of the matters in the new interface (#1937): what they show, to whom, and what a person can change."""

import datetime as dt
import json
import os

import pytest

from app.config import settings
from app.models import DocumentFact, FileRecord, Matter, MatterDocument, SentLetter
from app.services import matters
from tests.browser import launch_browser
from tests.live_app import live_app
from tests.next_pages import make_letter, make_tribe, signed_in

TODAY = dt.date.today()

pytestmark = pytest.mark.integration


@pytest.fixture
def tribe(client, db_session, monkeypatch):
    # A run that crosses midnight must not take the day of its start for today.
    monkeypatch.setitem(globals(), "TODAY", dt.date.today())
    monkeypatch.delenv("UI_INTERFACE_MODE", raising=False)
    monkeypatch.setattr(settings, "ui_interface_mode", "optional")
    monkeypatch.setattr(settings, "multi_user_enabled", True)
    monkeypatch.setattr(settings, "auth_enabled", True)
    make_tribe(db_session, "sonntag", {"anna": "Anna", "ben": "Ben"}, admin="anna")
    make_tribe(db_session, "other", {"zoe": "Zoe"}, admin="zoe")


@pytest.fixture(scope="module")
def browser():
    with launch_browser() as instance:
        yield instance


def _letter(db, title: str, days: int = 0, owner: str = "anna", private: bool = False, sender="Muster GmbH") -> int:
    day = (TODAY - dt.timedelta(days=days)).isoformat()
    return make_letter(
        db,
        owner,
        title,
        "sonntag",
        is_private=private,
        ai_metadata=json.dumps({"title": title, "absender": sender, "date": day}),
    )


def _matter(db, title: str, *letters: int, owner: str = "anna", state: str = "open", **fields) -> int:
    matter = Matter(owner_id=owner, title=title, counterparty="Muster GmbH", state=state, **fields)
    db.add(matter)
    db.flush()
    for letter in letters:
        reason = json.dumps({"rule": "number", "numbers": ["RE-471"]})
        db.add(MatterDocument(matter_id=matter.id, file_id=letter, source="rule", reason=reason, direction="in"))
    db.commit()
    return int(matter.id)


def _payment(db, letter: int, label: str, days: int | None = 5, cents: int = 8420, **fields) -> None:
    due = None if days is None else TODAY + dt.timedelta(days=days)
    db.add(
        DocumentFact(
            file_id=letter,
            owner_id="anna",
            kind="payment_due",
            label=label,
            due_date=due,
            amount_cents=cents,
            currency="EUR",
            source="ai",
            **fields,
        )
    )
    db.commit()


def _open(client, path: str, user: str = "anna", status: int = 200, **options) -> str:
    with signed_in(client, user, **options):
        answer = client.get(path)
    assert answer.status_code == status
    return " ".join(answer.text.split())


def _inside(db, matter_id: int) -> set[int]:
    db.expire_all()
    rows = db.query(MatterDocument.file_id).filter_by(matter_id=matter_id, status="linked")
    return {int(file_id) for (file_id,) in rows}


def _state(db, matter_id: int) -> Matter:
    db.expire_all()
    return db.get(Matter, matter_id)


# ── What the pages show ──


def test_a_matter_shows_its_letters_in_order_and_the_next_step(client, db_session, tribe):
    reminder, invoice = _letter(db_session, "The reminder", 2), _letter(db_session, "The invoice", 40)
    _payment(db_session, invoice, "Old bill", 30)
    _payment(db_session, reminder, "Reminder fee", 5)
    _payment(db_session, reminder, "No date", None)
    _payment(db_session, reminder, "Dropped", 1, status="dismissed")
    html = _open(client, f"/matters/{_matter(db_session, 'Bill 471', reminder, invoice)}")
    timeline = html[html.index('class="timeline"') :]
    assert timeline.index("The invoice") < timeline.index("The reminder")
    step = html[html.index("Next step") : html.index('id="matter-letters"')]
    assert "Reminder fee" in step and "84.20" in step and f'href="/files/{reminder}"' in html
    assert "Old bill" not in step and "Dropped" not in html
    assert "Shared number: RE-471" in html and "from Muster GmbH" in html


def test_the_list_sorts_by_the_next_date_and_keeps_done_matters_apart(client, db_session, tribe):
    first, second, third, fourth = (_letter(db_session, f"Letter {n}") for n in range(4))
    _payment(db_session, first, "Later", 20)
    _payment(db_session, second, "Overdue", -3)
    _matter(db_session, "Matter later", first)
    _matter(db_session, "Matter overdue", second)
    _matter(db_session, "Matter waiting", third, state="waiting", waiting_until=TODAY + dt.timedelta(days=9))
    _matter(db_session, "Matter done", fourth, state="done", done_reason="quiet")
    html = _open(client, "/matters")
    order = [html.index(name) for name in ("Matter overdue", "Matter later", "Matter waiting")]
    assert order == sorted(order) and "Matter done" not in html and "was due on" in html
    done = _open(client, "/matters?status=done")
    assert "Matter done" in done and "Matter later" not in done


def test_done_matters_come_in_pages(client, db_session, tribe, monkeypatch):
    monkeypatch.setattr("app.views.next_matters.PAGE_SIZE", 2)
    for number in range(3):
        _matter(db_session, f"Done {number}", _letter(db_session, f"Letter {number}"), state="done")
    first, second = _open(client, "/matters?status=done"), _open(client, "/matters?status=done&offset=2")
    assert "offset=2" in first and "offset=" not in second.split("<main")[1].split("</main")[0]
    assert sum(f"Done {n}" in first for n in range(3)) == 2 and sum(f"Done {n}" in second for n in range(3)) == 1


def test_without_matters_the_page_explains_them(client, db_session, tribe):
    assert "No open matters." in _open(client, "/matters")
    german = _open(client, "/matters", language="de")
    assert "Keine offenen Vorgänge." in german and "Du kannst auch selbst" in german
    assert 'href="/matters"' in _open(client, "/")


def test_letters_in_the_trash_disappear(client, db_session, tribe):
    letter = _letter(db_session, "Thrown away")
    matter = _matter(db_session, "Bill 471", letter)
    db_session.get(FileRecord, letter).deleted_at = dt.datetime.now(dt.UTC)
    db_session.commit()
    assert "Bill 471" not in _open(client, "/matters")
    html = _open(client, f"/matters/{matter}")
    assert "Thrown away" not in html and "in the trash" in html


# ── Who sees what ──


def test_one_hidden_letter_hides_the_matter_from_the_tribe(client, db_session, tribe):
    """Neither title, state nor count may leak."""
    open_letter, secret = _letter(db_session, "Open letter"), _letter(db_session, "Second letter")
    _payment(db_session, open_letter, "Bill", status="done")
    db_session.query(DocumentFact).update({DocumentFact.paid_on: TODAY})
    db_session.commit()
    matter = _matter(db_session, "Bill 471", open_letter, secret)
    shown = _open(client, f"/matters/{matter}", "ben")
    assert "Second letter" in shown and "Bill 471" in _open(client, "/matters", "ben")
    # Another member of the Tribe reads only, and never learns when the bank account paid.
    assert "data-move" not in shown and "data-state=" in shown and 'data-open="wait"' not in shown
    assert "matter.js" not in shown and "Paid on" not in shown and "done" in shown
    assert "Paid on" in _open(client, f"/matters/{matter}")
    assert f'href="/matters/{matter}"' in _open(client, f"/files/{open_letter}", "ben")

    db_session.get(FileRecord, secret).is_private = True
    db_session.commit()
    for user in ("ben", "zoe"):
        assert "Bill 471" not in _open(client, "/matters", user)
        hidden = _open(client, f"/matters/{matter}", user, status=404)
        assert "Bill 471" not in hidden and "Open letter" not in hidden
    letter = _open(client, f"/files/{open_letter}", "ben")
    assert "Bill 471" not in letter and "/matters/" not in letter and 'data-open="letters"' not in letter
    assert "Bill 471" in _open(client, f"/files/{open_letter}")


def test_other_matters_are_only_the_own_ones(client, db_session, tribe):
    matter = _matter(db_session, "Mine", _letter(db_session, "A"))
    _matter(db_session, "Mine too", _letter(db_session, "B"))
    _matter(db_session, "Of Ben", _letter(db_session, "C", owner="ben"), owner="ben")
    html = _open(client, f"/matters/{matter}")
    assert "Mine too" in html and "Of Ben" not in html


def test_the_search_finds_only_own_letters(client, db_session, tribe):
    mine, linked = _letter(db_session, "Roof bill"), _letter(db_session, "Roof offer")
    _letter(db_session, "Roof of Ben", owner="ben")
    copy = _letter(db_session, "Roof copy")
    db_session.get(FileRecord, copy).is_duplicate = True
    matter = _matter(db_session, "Roof", linked)
    with signed_in(client, "anna"):
        found = client.get("/api/matters/letters?search=roof").json()["letters"]
        assert client.get("/api/matters/letters?search=" + "x" * 201).status_code == 422
    assert {one["file_id"]: one["matter"] for one in found} == {mine: None, linked: {"id": matter, "title": "Roof"}}
    assert found[0]["counterparty"] == "Muster GmbH" and found[0]["date"] == TODAY.isoformat()


def test_matters_open_from_the_classic_interface(client, db_session, tribe):
    matter = _matter(db_session, "Bill 471", _letter(db_session, "A"))
    with signed_in(client, "anna", interface="classic"):
        for path in ("/matters", f"/matters/{matter}"):
            answer = client.get(path, follow_redirects=False)
            assert answer.status_code == 200 and "Bill 471" in answer.text
        assert client.get("/matters/999", follow_redirects=False).status_code == 404
        # The rest of the app stays classic, and its account menu leads there.
        classic = client.get("/files").text
        assert "/static/next/app.css" not in classic and 'href="/matters"' in classic


@pytest.mark.parametrize("way", ["off", "rescue", "one request"])
def test_the_ways_back_to_the_classic_interface_still_win(client, db_session, tribe, monkeypatch, way):
    matter = _matter(db_session, "Bill 471", _letter(db_session, "A"))
    with signed_in(client, "anna"):
        if way == "off":
            monkeypatch.setattr("app.utils.ui_interface.interface_mode", lambda: "off")
            monkeypatch.setattr("app.views.main_nav.interface_mode", lambda: "off")
        cookies = {"ui_interface": "classic"} if way == "rescue" else {}
        client.cookies.update(cookies)
        query = "?ui=classic" if way == "one request" else ""
        for path in ("/matters", f"/matters/{matter}", "/matters/999"):
            answer = client.get(path + query, follow_redirects=False)
            assert (answer.status_code, answer.headers["location"]) == (302, "/files?ui=classic")


# ── Changing a matter, in a real browser ──


def test_name_state_and_waiting_can_be_undone(client, db_session, tribe, browser):
    matter = _matter(db_session, "Bill 471", _letter(db_session, "A"))
    with signed_in(client, "anna"), live_app(client) as address:
        page = browser.new_context(viewport={"width": 390, "height": 844}).new_page()
        page.goto(f"{address}/matters/{matter}")
        page.locator(".rename").click()
        page.locator("#name-value").fill("Broken window")
        page.locator("#name-form button").click()
        page.get_by_role("heading", name="Broken window").wait_for()
        assert _state(db_session, matter).title == "Broken window"
        page.get_by_role("button", name="Undo").click()
        page.get_by_role("heading", name="Bill 471").wait_for()

        page.get_by_role("button", name="Wait for a reply").click()
        page.locator("#wait-form button").click()
        page.get_by_text("You are waiting for a reply until").wait_for()
        assert _state(db_session, matter).waiting_until == TODAY + dt.timedelta(days=14)
        page.get_by_role("button", name="Done", exact=True).click()
        page.get_by_text("Done since").wait_for()
        page.get_by_role("button", name="Undo").click()
        page.get_by_text("You are waiting for a reply until").wait_for()
        assert _state(db_session, matter).state == "waiting"


def test_letters_come_go_and_move(client, db_session, tribe, browser):
    first, second, loose = (_letter(db_session, name) for name in ("Alpha", "Beta", "Gamma"))
    matter, other = (
        _matter(db_session, "Bill 471", first, second),
        _matter(db_session, "Other", _letter(db_session, "D")),
    )
    with signed_in(client, "anna"), live_app(client) as address:
        page = browser.new_context(viewport={"width": 390, "height": 844}).new_page()
        page.goto(f"{address}/matters/{matter}")
        # Out, and back: nothing was sent.
        page.get_by_role("button", name="Move: Beta").click()
        page.get_by_role("button", name="Take out of this matter").click()
        page.get_by_text("“Beta” leaves the matter").wait_for()
        page.get_by_role("button", name="Undo").click()
        assert page.locator(f'[data-letter="{second}"]').is_visible()
        assert _inside(db_session, matter) == {first, second}

        # Another matter, then a letter from the search. Following a link sends the last step.
        page.get_by_role("button", name="Move: Beta").click()
        page.locator(f'#move [data-target="{other}"]').click()
        page.get_by_role("button", name="Add a letter").click()
        page.locator("#letters [data-pick-search]").fill("Gamma")
        page.locator(".picker").get_by_role("button", name="Gamma").click()
        page.locator("a.back").click()
        page.wait_for_url("**/matters")
        assert _inside(db_session, matter) == {first, loose} and second in _inside(db_session, other)


def test_merging_keeps_the_open_page(client, db_session, tribe, browser):
    first, second = _letter(db_session, "Alpha"), _letter(db_session, "Beta")
    matter, other = _matter(db_session, "Bill 471", first), _matter(db_session, "Other", second)
    with signed_in(client, "anna"), live_app(client) as address:
        page = browser.new_context().new_page()
        page.goto(f"{address}/matters/{matter}")
        page.get_by_role("button", name="Merge with another matter").click()
        page.locator("#merge").get_by_role("button", name="Other").click()
        assert _inside(db_session, other) == {second}  # can still be undone
        page.locator("a.back").click()
        page.wait_for_url("**/matters")
    assert _inside(db_session, matter) == {first, second} and _state(db_session, other) is None


def test_a_letter_is_linked_from_its_own_page(client, db_session, tribe, browser):
    first, second = _letter(db_session, "Alpha"), _letter(db_session, "Beta")
    with signed_in(client, "anna"), live_app(client) as address:
        page = browser.new_context().new_page()
        page.goto(f"{address}/files/{first}")
        page.get_by_role("button", name="Link with another letter").click()
        page.locator(".picker").get_by_role("button", name="Beta").click()
        page.wait_for_url("**/matters/*")
        assert page.locator("[data-letter]").count() == 2
    found = matters.linked_matter(db_session, first)
    assert found is not None and _inside(db_session, found.id) == {first, second}


def test_a_hint_at_a_matter_of_the_same_sender(client, db_session, tribe, browser):
    matter = _matter(db_session, "Bill 471", _letter(db_session, "Alpha", 10))
    db_session.get(Matter, matter).counterparty_key = matters.provider_key("Muster GmbH")
    db_session.commit()
    letter = _letter(db_session, "Beta")
    with signed_in(client, "anna"), live_app(client) as address:
        page = browser.new_context().new_page()
        page.goto(f"{address}/files/{letter}")
        page.get_by_role("button", name="Link with another letter").click()
        page.get_by_role("button", name="Yes, put it there").click()
        page.wait_for_url(f"**/matters/{matter}")
    assert letter in _inside(db_session, matter)


@pytest.mark.parametrize("width", [360, 390, 768, 1280])
def test_fits_and_can_be_hit(client, db_session, tribe, browser, width):
    long = "Donaudampfschifffahrtsgesellschaftskapitänsrente of the year and a half"
    letter = _letter(db_session, long, sender=long)
    _payment(db_session, letter, long, -1, 123456789)
    matter = _matter(db_session, long, letter)
    _matter(db_session, long, _letter(db_session, "Second"))
    with signed_in(client, "anna"), live_app(client) as address:
        page = browser.new_context(viewport={"width": width, "height": 800}).new_page()
        for path in ("/matters", f"/matters/{matter}"):
            page.goto(address + path)
            assert page.evaluate("document.documentElement.scrollWidth") <= width
            small = page.locator("main a, main button").evaluate_all(
                """all => all.filter((one) => one.offsetParent).map((one) => [one.outerHTML.slice(0, 90),
                    one.getBoundingClientRect()]).filter(([, box]) => box.height < 43.5 || box.width < 43.5)
                    .map(([html]) => html)"""
            )
            assert small == []


# ── What went out (#1945) ──


def _sent(db, file_id: int, status: str = "sent", owner: str = "anna", **fields) -> None:
    db.add(
        SentLetter(
            owner_id=owner,
            file_id=file_id,
            title="Objection",
            provider="letterxpress",
            reference=f"DE-{file_id}-{status}-{len(fields)}",
            status=status,
            is_test=False,
            options=json.dumps({"recipient": {"name": "A", "street": "B 1", "zip": "12345", "city": "C"}}),
            pages=1,
            sha256="0" * 64,
            created_at=dt.datetime.now(dt.UTC),
            confirmed_at=dt.datetime.now(dt.UTC),
            **fields,
        )
    )
    db.commit()


def _timeline(client, matter: int, **options) -> str:
    html = _open(client, f"/matters/{matter}", **options)
    return html[html.index('class="timeline"') : html.index("</ol>")]


def test_a_sent_letter_is_on_the_timeline_and_not_called_delivered(client, db_session, tribe):
    notice, objection = _letter(db_session, "The notice", 9), _letter(db_session, "The objection")
    matter = _matter(db_session, "Tax 2025", notice, objection)
    _sent(db_session, objection, tracking_code="RT123456789DE", tracking_status="In Zustellung")
    shown = _timeline(client, matter)
    assert "Sent on" in shown and "Whether it arrived is not known." in shown and "piececode=RT123456789DE" in shown
    assert "delivered" not in shown
    page = _open(client, f"/matters/{matter}")
    assert "No answer yet" in page
    assert f'value="{(TODAY + dt.timedelta(days=matters.WAIT_DAYS)).isoformat()}"' in page


@pytest.mark.parametrize(
    ("status", "fields", "says", "not_says"),
    [
        ("failed", {"error": "refused"}, "Not sent, tried on", "Sent on"),
        ("accepted", {}, "not posted yet", "Sent on"),
        ("held", {}, "not posted yet", "Sent on"),
        ("unclear", {}, "Not known yet whether", "Sent on"),
        ("sent", {"tracking_status": "Zugestellt am 2.1."}, "Registered letter delivered", "is not known"),
        ("sent", {"tracking_status": "Rücksendung"}, "Registered letter comes back", "is not known"),
    ],
)
def test_each_state_of_a_sent_letter_has_its_own_words(client, db_session, tribe, status, fields, says, not_says):
    letter = _letter(db_session, "The objection")
    matter = _matter(db_session, "Tax 2025", letter)
    _sent(db_session, letter, status, **fields)
    shown = _timeline(client, matter)
    assert says in shown and not_says not in shown
    if status == "failed":
        assert "LetterXpress did not accept this." in shown
        assert "No answer yet" not in _open(client, f"/matters/{matter}")


def test_a_posting_noted_by_hand_shows_its_receipt(client, db_session, tribe):
    letter, receipt = _letter(db_session, "The objection"), _letter(db_session, "Receipt of the post office")
    matter = _matter(db_session, "Tax 2025", letter)
    day = TODAY - dt.timedelta(days=2)
    body = {"sent_on": day.isoformat(), "way": "drop", "tracking_code": "RT 1234 5678 9DE", "receipt_id": receipt}
    with signed_in(client, "anna"):
        saved = client.post(f"/api/files/{letter}/proofs", json=body)
        assert saved.status_code == 201, saved.text
        assert client.post(f"/api/files/{letter}/proofs", json=body).json()["id"] == saved.json()["id"]
    shown = _timeline(client, matter)
    assert "Posted by you on" in shown and f'href="/files/{receipt}"' in shown and "RT123456789DE" in shown
    assert "Whether it arrived is not known." in shown and "From you" in shown
    wait = (day + dt.timedelta(days=matters.WAIT_DAYS)).isoformat()
    assert f'value="{wait}"' in _open(client, f"/matters/{matter}")
    assert "Posted by you on" in _open(client, f"/files/{letter}")
    # Others who see the letter do not see what its owner noted.
    assert "Posted by you on" not in _open(client, f"/matters/{matter}", "ben")
    with signed_in(client, "anna"):
        assert client.delete(f"/api/letter-proofs/{saved.json()['id']}").status_code == 204
    shown = _timeline(client, matter)
    assert "Posted by you on" not in shown and "From you" not in shown


def test_only_the_owner_notes_a_posting(client, db_session, tribe):
    letter, hidden = _letter(db_session, "The objection"), _letter(db_session, "Private", private=True)
    bens = _letter(db_session, "Of Ben", owner="ben", private=True)
    body = {"sent_on": TODAY.isoformat()}
    for user, file_id, status in (("ben", letter, 403), ("ben", hidden, 404), ("zoe", letter, 404)):
        with signed_in(client, user):
            assert client.post(f"/api/files/{file_id}/proofs", json=body).status_code == status
    with signed_in(client, "anna"):
        path = f"/api/files/{letter}/proofs"
        assert client.post(path, json={**body, "receipt_id": bens}).status_code == 404
        assert client.post(path, json={**body, "receipt_id": letter}).status_code == 422
        tomorrow = (TODAY + dt.timedelta(days=1)).isoformat()
        assert client.post(path, json={"sent_on": tomorrow}).status_code == 422
        assert client.post(path, json={**body, "tracking_code": "<b>"}).status_code == 422
        note = client.post(path, json=body).json()["id"]
    with signed_in(client, "ben"):
        assert client.delete(f"/api/letter-proofs/{note}").status_code == 404


def test_a_posting_is_noted_in_the_browser(client, db_session, tribe, browser):
    letter, _ = _letter(db_session, "The objection"), _letter(db_session, "Receipt")
    matter = _matter(db_session, "Tax 2025", letter)
    with signed_in(client, "anna"), live_app(client) as address:
        page = browser.new_context(viewport={"width": 390, "height": 844}).new_page()
        page.goto(f"{address}/matters/{matter}")
        page.get_by_role("button", name="Note a posting").click()
        form = page.locator("#posted-form")
        form.locator("summary").click()
        form.locator("[data-pick-search]").fill("Receipt")
        form.locator("[data-pick-list] button", has_text="Receipt").click()
        form.get_by_text("Receipt: Receipt").wait_for()
        if os.environ.get("SHOT"):
            page.screenshot(path=os.environ["SHOT"] + "f.png")
        form.get_by_role("button", name="Save").click()
        page.locator("[data-posted]").wait_for()
        if os.environ.get("SHOT"):
            page.screenshot(path=os.environ["SHOT"], full_page=True)
        assert page.locator(".timeline a", has_text="Receipt: Receipt").count() == 1
