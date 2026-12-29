"""The address check with Google (#2071). Google is always faked here."""

import datetime as dt
import json

import pytest
import requests

from app.config import settings
from app.models import LetterAccount, LetterAddress, SentLetter
from app.services import address_check
from app.utils.data_processors import list_data_processors
from app.utils.feature_usage import counted
from tests.browser import launch_browser
from tests.live_app import live_app
from tests.next_pages import make_letter, make_tribe, signed_in

pytestmark = pytest.mark.integration

CHECK = "/api/letters/addresses/check"
TYPED = {"street": "Hafenstr. 1", "zip": "12354", "city": "Musterstadt"}
RIGHT = {"street": "Hafenstraße 1", "zip": "12345", "city": "Musterstadt"}


def _answer(place: dict[str, str] = RIGHT, granularity: str = "PREMISE", **address) -> dict:
    post = {
        "regionCode": "DE",
        "postalCode": place["zip"],
        "locality": place["city"],
        "addressLines": [place["street"]],
    }
    return {
        "result": {"verdict": {"validationGranularity": granularity}, "address": {"postalAddress": post, **address}}
    }


class Google:
    """Answers like the API and remembers what it was asked."""

    def __init__(self) -> None:
        self.asked: list[dict] = []
        self.status, self.answer = 200, _answer()
        self.error: Exception | None = None

    def __call__(self, url: str, *, headers: dict, json: dict, timeout: int):
        assert url == address_check.URL and headers == {"X-Goog-Api-Key": "geheim"}
        self.asked.append(json)
        if self.error:
            raise self.error
        response = requests.Response()
        response.status_code, response._content = self.status, _bytes(self.answer)
        return response


def _bytes(value) -> bytes:
    return json.dumps(value).encode()


@pytest.fixture(autouse=True)
def google(client, db_session, monkeypatch, tmp_path) -> Google:
    for name, value in {
        "ui_interface_mode": "optional",
        "multi_user_enabled": True,
        "auth_enabled": True,
        "workdir": str(tmp_path),
        "google_address_validation_api_key": "geheim",
        "address_check_monthly_limit": 100,
    }.items():
        monkeypatch.setattr(settings, name, value)
    make_tribe(db_session, "sonntag", {"anna": "Anna", "ben": "Ben"}, admin="anna")
    monkeypatch.setattr("app.tasks.embed_metadata_into_pdf.embed_metadata_into_pdf.delay", lambda *_, **__: None)
    fake = Google()
    monkeypatch.setattr(address_check.requests, "post", fake)
    return fake


def _ask(client, **changes) -> dict:
    response = client.post(CHECK, json={**TYPED, **changes})
    assert response.status_code == 200
    return response.json()


def test_a_wrong_postcode_is_corrected_and_nothing_is_stored(client, db_session, google) -> None:
    with signed_in(client, "anna"):
        assert _ask(client) == {"result": "corrected", "suggestion": RIGHT}
    assert google.asked == [{"address": {"regionCode": "DE", "addressLines": ["Hafenstr. 1", "12354 Musterstadt"]}}]
    assert db_session.query(LetterAddress).count() == 0


@pytest.mark.parametrize(
    "typed",
    [
        {"zip": "12345"},
        {"zip": "12345", "street": "HAFENSTRASSE 1"},
        {"zip": "12345", "city": "Musterstadt am See"},
        {"zip": "12345", "country": "Deutschland"},
    ],
)
def test_other_spellings_are_the_same_address(client, typed) -> None:
    with signed_in(client, "anna"):
        assert _ask(client, **typed) == {"result": "ok", "suggestion": None}


@pytest.mark.parametrize(
    "answer",
    [
        _answer(granularity="ROUTE"),
        _answer(granularity="OTHER"),
        _answer(unresolvedTokens=["x"]),
        _answer(missingComponentTypes=["street_number"]),
        _answer(
            addressComponents=[{"componentType": "postal_code", "confirmationLevel": "UNCONFIRMED_AND_SUSPICIOUS"}]
        ),
        _answer({**RIGHT, "city": ""}),
    ],
)
def test_what_google_does_not_find_is_a_hint_without_a_suggestion(client, google, answer) -> None:
    google.answer = answer
    with signed_in(client, "anna"):
        assert _ask(client) == {"result": "unknown", "suggestion": None}


def test_a_name_never_goes_to_google(client, google) -> None:
    with signed_in(client, "anna"):
        assert client.post(CHECK, json={**TYPED, "name": "Karla Beispiel"}).status_code == 422
    assert google.asked == []


def test_trouble_never_stops_a_letter(client, google, caplog) -> None:
    with signed_in(client, "anna"):
        google.status = 403
        assert _ask(client)["result"] == "skipped"
        google.status, google.answer = 200, ["strange"]
        assert _ask(client)["result"] == "skipped"
        google.error = requests.ConnectionError("Hafenstr. 1")
        assert _ask(client)["result"] == "skipped"
    assert "Hafenstr" not in caplog.text and "geheim" not in caplog.text


def test_the_monthly_limit(client, db_session, google, monkeypatch) -> None:
    monkeypatch.setattr(settings, "address_check_monthly_limit", 2)
    with signed_in(client, "anna"):
        assert [_ask(client)["result"] for _ in range(3)] == ["corrected", "corrected", "skipped"]
    assert len(google.asked) == 2 and counted(db_session, address_check.COUNTER) == 2


def _sent(recipient: dict[str, str]) -> SentLetter:
    now = dt.datetime.now(dt.timezone.utc)
    return SentLetter(
        owner_id="anna",
        title="Brief",
        provider="letterxpress",
        reference="DE-1",
        status="sent",
        is_test=False,
        options=json.dumps({"recipient": recipient}),
        pages=1,
        sha256="0" * 64,
        created_at=now,
        confirmed_at=now,
    )


def test_what_is_not_checked(client, db_session, google) -> None:
    with signed_in(client, "anna"):
        for typed in ({"street": "Postfach 12 34"}, {"country": "Österreich"}, {"city": " "}):
            assert _ask(client, **typed)["result"] == "skipped"
        db_session.add(_sent({**TYPED, "name": "Karla Beispiel"}))
        db_session.commit()
        assert _ask(client)["result"] == "skipped"  # a letter went to exactly this one before
    assert google.asked == []
    with signed_in(client, "ben"):
        assert _ask(client)["result"] == "corrected"


def test_without_a_key_nothing_is_there(client, google, monkeypatch) -> None:
    listed = [entry["key"] for entry in list_data_processors()]
    assert "google_addresses" in listed
    monkeypatch.setattr(settings, "google_address_validation_api_key", None)
    assert "google_addresses" not in [entry["key"] for entry in list_data_processors()]
    with signed_in(client, "anna"):
        assert _ask(client)["result"] == "skipped"
        assert 'id="check"' not in client.get("/account/addresses").text
        draft = client.post("/api/reply-drafts", json={"kind": "letter"}).json()["id"]
        assert "data-address-check" not in client.get(f"/reply-drafts/{draft}").text
    assert google.asked == []


def test_each_person_can_switch_it_off(client, google) -> None:
    with signed_in(client, "anna"):
        assert client.put(CHECK, json={"enabled": False}).json() == {"enabled": False}
        assert _ask(client)["result"] == "skipped" and google.asked == []
    with signed_in(client, "ben"):
        assert _ask(client)["result"] == "corrected"


@pytest.fixture(scope="module")
def browser():
    with launch_browser() as instance:
        yield instance


def test_the_person_decides_in_the_browser(client, db_session, browser, google, monkeypatch) -> None:
    letter = make_letter(db_session, "anna", "Rechnung", "sonntag")
    monkeypatch.setattr("app.views.letters.account_of", lambda *_: LetterAccount(live=False))
    with signed_in(client, "anna"), live_app(client) as address:
        client.put("/api/letters/address", json={"name": "Anna", "street": "Weg 1", "zip": "50667", "city": "Köln"})
        page = browser.new_context(viewport={"width": 390, "height": 844}).new_page()
        problems: list[str] = []
        page.on("pageerror", lambda error: problems.append(str(error)))
        panel = page.locator("[data-address-check]")

        # The form that sends a document: the suggestion goes into the form, and then the letter is prepared.
        prepared: list[dict] = []

        def refuse(route) -> None:
            prepared.append(route.request.post_data_json)
            route.fulfill(status=422, json={"detail": "Genug gesehen"})

        page.route(f"**/api/files/{letter}/letters", refuse)
        page.goto(f"{address}/files/{letter}/letter")
        for label, value in (("Name or company", "Karla"), ("Postcode", "12354"), ("Town", "Musterstadt")):
            page.get_by_label(label).fill(value)
        page.locator('[data-address="street"]').fill("Hafenstr. 1")
        page.locator("form button[type=submit]").first.click()
        panel.wait_for()
        assert "12354" in panel.inner_text() and "Hafenstraße 1, 12345" in panel.inner_text()
        assert "Google Maps" in panel.inner_text() and prepared == []
        page.get_by_role("button", name="Use the suggestion").click()
        page.get_by_text("Genug gesehen").first.wait_for()
        assert prepared[0]["recipient"]["zip"] == "12345" and prepared[0]["recipient"]["name"] == "Karla"
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")

        # The letter editor: not found, and the person keeps what they typed.
        google.answer = _answer(granularity="OTHER")
        draft = client.post("/api/reply-drafts", json={"kind": "letter"}).json()["id"]
        page.goto(f"{address}/reply-drafts/{draft}")
        for name, value in {**TYPED, "name": "Karla", "street": "Nirgendwo 9"}.items():
            page.locator(f'[name="recipient.{name}"]').fill(value)
        page.locator('[name="subject"]').fill("Hallo")
        page.locator('[name="body"]').fill("Alles Gute.")
        page.get_by_role("button", name="File as a PDF").click()
        panel.wait_for()
        assert page.get_by_role("button", name="Use the suggestion").count() == 0
        page.locator('[name="recipient.street"]').fill("Nirgendwo 8")
        panel.wait_for(state="hidden")  # the answer was about another address
        page.get_by_role("button", name="File as a PDF").click()
        panel.wait_for()
        page.get_by_role("button", name="Keep my address").click()
        page.get_by_role("link", name="Open the document").or_(page.locator("#reply-facts")).first.wait_for()
        assert "Nirgendwo 8" in page.locator("#reply-facts").inner_text()
        assert problems == []


def test_a_suggestion_changes_a_reply(client, db_session, browser) -> None:
    letter = make_letter(db_session, "anna", "Rechnung", "sonntag")
    with signed_in(client, "anna"), live_app(client) as address:
        client.put("/api/letters/address", json={"name": "Anna", "street": "Weg 1", "zip": "50667", "city": "Köln"})
        draft = client.post("/api/reply-drafts", json={"kind": "reply", "file_id": letter}).json()["id"]
        changes = {"recipient": {**TYPED, "name": "Karla"}, "number": "", "body": "Danke.", "notice_day": "2026-12-01"}
        assert client.patch(f"/api/reply-drafts/{draft}", json=changes).json()["gaps"] == []
        page = browser.new_page()
        page.goto(f"{address}/reply-drafts/{draft}")
        page.get_by_role("button", name="File as a PDF").click()
        page.get_by_role("button", name="Use the suggestion").click()
        page.locator('#reply-facts a[href*="/download"]').first.wait_for()
        assert "Hafenstraße 1, 12345 Musterstadt" in page.locator("#reply-facts").inner_text()


def test_the_switch_in_the_browser(client, browser) -> None:
    with signed_in(client, "anna"), live_app(client) as address:
        page = browser.new_page()
        page.goto(f"{address}/account/addresses")
        with page.expect_response(f"**{CHECK}"):
            page.get_by_label("Check addresses before a letter goes out").uncheck()
        page.reload()
        assert not page.get_by_label("Check addresses before a letter goes out").is_checked()
