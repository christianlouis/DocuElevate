"""Cancellations until their confirmation is there (#2067): every state, one reminder, only the own ones, no AI."""

import datetime as dt
import importlib.util
import json
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations

from app.config import settings
from app.models import Contract, ContractDocument, LetterDraft, SentLetter
from app.services import cancellations, matters
from tests.browser import launch_browser
from tests.live_app import live_app
from tests.next_pages import make_letter, make_tribe, signed_in

NOW = dt.datetime.now(ZoneInfo("Europe/Berlin")).replace(hour=12)
TODAY = dt.date.today()
GYM = {"name": "FitWerk Studio GmbH", "street": "Ringstr. 12", "zip": "50672", "city": "Köln"}
OWN = {"name": "Karla Beispiel", "street": "Lindenweg 4", "zip": "50667", "city": "Köln"}

pytestmark = pytest.mark.integration


@pytest.fixture(autouse=True)
def people(client, db_session, monkeypatch, tmp_path):
    """Anna and Ben share a Tribe, Zoe has another one."""
    monkeypatch.delenv("UI_INTERFACE_MODE", raising=False)
    for name, value in {
        "ui_interface_mode": "optional",
        "multi_user_enabled": True,
        "auth_enabled": True,
        "workdir": str(tmp_path),
    }.items():
        monkeypatch.setattr(settings, name, value)
    make_tribe(db_session, "sonntag", {"anna": "Anna", "ben": "Ben"}, admin="anna")
    make_tribe(db_session, "other", {"zoe": "Zoe"}, admin="zoe")


def _cancellation(db, days_ago: int = 0, owner: str = "anna") -> LetterDraft:
    """A filed cancellation of a contract."""
    contract = Contract(owner_id=owner, provider=GYM["name"], provider_key="fitwerkstudio", status="active", cancel_by=TODAY)  # fmt: skip
    db.add(contract)
    db.flush()
    file_id = make_letter(db, owner, f"Kündigung {owner} {days_ago}", "sonntag")
    content = {"recipient": {**GYM, "extra": "", "country": ""}, "sender": {**OWN, "extra": "", "country": ""}, "number": "40-11", "number_label": "Vertragsnummer", "subject": "Kündigung", "body": "x"}  # fmt: skip
    draft = LetterDraft(
        owner_id=owner,
        kind="cancellation",
        contract_id=contract.id,
        content=json.dumps(content),
        filed_file_id=file_id,
        filed_at=dt.datetime.now(dt.UTC) - dt.timedelta(days=days_ago),
    )
    db.add(draft)
    db.commit()
    return draft


def _post(db, draft: LetterDraft, days_ago: int = 0, **fields) -> SentLetter:
    day = dt.datetime.now(dt.UTC) - dt.timedelta(days=days_ago)
    values = {"status": "sent", "is_test": False, "reference": f"R{draft.id}{days_ago}{len(fields)}", **fields}
    letter = SentLetter(owner_id=draft.owner_id, file_id=draft.filed_file_id, title="K", provider="letterxpress", options="{}", pages=1, sha256="0" * 64, created_at=day, confirmed_at=day, **values)  # fmt: skip
    db.add(letter)
    db.commit()
    return letter


def _answer(db, draft: LetterDraft, title: str = "Bestätigung", day: dt.date = TODAY, owner: str = "anna") -> int:
    file_id = make_letter(db, owner, title, "sonntag", ai_metadata=json.dumps({"date": day.isoformat()}))
    db.add(ContractDocument(contract_id=draft.contract_id, file_id=file_id))
    db.commit()
    return file_id


def _state(client) -> str:
    return client.get("/api/cancellations").json()[0]["state"]


def test_every_state(client, db_session) -> None:
    draft = _cancellation(db_session, days_ago=20)
    path = f"/api/cancellations/{draft.id}"
    with signed_in(client, "anna"):
        assert _state(client) == "written"
        for number, fields in enumerate(({"is_test": True}, {"status": "failed"}, {"status": "prepared"})):
            _post(db_session, draft, reference=f"no{number}", **fields)
        assert _state(client) == "written"
        letter = _post(db_session, draft, days_ago=2)
        one = client.get("/api/cancellations").json()[0]
        assert one["state"] == "sent" and one["confirm_by"] == (TODAY + dt.timedelta(days=12)).isoformat()
        for text, state in (("Zugestellt am 02.03.", "delivered"), ("Rücksendung an den Absender", "returned")):
            letter.tracking_status = text
            db_session.commit()
            assert _state(client) == state
        letter.tracking_status = "Zugestellt"
        letter.confirmed_at = dt.datetime.now(dt.UTC) - dt.timedelta(days=15)
        db_session.commit()
        assert _state(client) == "missing"
        # The person may change the time.
        until = (TODAY + dt.timedelta(days=30)).isoformat()
        assert client.post(f"{path}/wait", json={"until": until}).json()["state"] == "delivered"
        for wrong in (TODAY - dt.timedelta(days=1), TODAY + dt.timedelta(days=400)):
            assert client.post(f"{path}/wait", json={"until": wrong.isoformat()}).status_code == 422
        assert client.post(f"{path}/confirm", json={}).json()["state"] == "confirmed"


def test_sent_without_the_service(client, db_session) -> None:
    draft = _cancellation(db_session)
    with signed_in(client, "anna"):
        until = (TODAY + dt.timedelta(days=14)).isoformat()
        assert client.post(f"/api/cancellations/{draft.id}/wait", json={"until": until}).json()["state"] == "sent"


def test_a_letter_is_suggested_and_closes_it(client, db_session) -> None:
    draft = _cancellation(db_session, days_ago=5)
    path = f"/api/cancellations/{draft.id}"
    _answer(db_session, draft, "Alt", TODAY - dt.timedelta(days=30))
    advert = _answer(db_session, draft, "Werbung")
    answer = _answer(db_session, draft)
    with signed_in(client, "anna"):
        assert [one["file_id"] for one in client.get("/api/cancellations").json()[0]["answers"]] == [answer, advert]
        assert [one["file_id"] for one in client.post(f"{path}/refuse", json={"file_id": advert}).json()["answers"]] == [answer]  # fmt: skip
        assert "Is this the confirmation?" in client.get("/cancellations").text
        done = client.post(f"{path}/confirm", json={"file_id": answer}).json()
        assert done["state"] == "confirmed" and done["confirmed_file_id"] == answer and done["answers"] == []
        db_session.expire_all()
        assert db_session.get(Contract, draft.contract_id).status == "ended"
        matter = matters.linked_matter(db_session, answer)
        assert matter.id == matters.linked_matter(db_session, draft.filed_file_id).id and matter.state == "done"
        # And the way back.
        assert client.delete(f"{path}/confirm").json()["state"] == "written"
        db_session.expire_all()
        assert db_session.get(Contract, draft.contract_id).status == "active"
        assert matters.linked_matter(db_session, answer).state == "open"


def test_one_reminder_and_none_once_confirmed(client, db_session, monkeypatch) -> None:
    told: list[tuple[str, str]] = []
    monkeypatch.setattr(cancellations, "notify_owner", lambda _db, owner, *, detail, **_: told.append((owner, detail)))
    waits, confirmed, unsent = (_cancellation(db_session, days_ago=days) for days in (3, 4, 5))
    for draft in (waits, confirmed):
        _post(db_session, draft, days_ago=1)
    with signed_in(client, "anna"):
        client.post(f"/api/cancellations/{confirmed.id}/confirm", json={})
    assert cancellations.send_reminders(db_session, NOW) == 0
    late = NOW + dt.timedelta(days=15)
    assert cancellations.send_reminders(db_session, late.replace(hour=2)) == 0
    assert [cancellations.send_reminders(db_session, late) for _ in range(2)] == [1, 0]
    [(owner, detail)] = told
    assert owner == "anna" and GYM["name"] in detail and "/cancellations" in detail
    # Another day is reminded of again.
    cancellations.wait(db_session, waits, late.date())
    db_session.commit()
    assert cancellations.send_reminders(db_session, late + dt.timedelta(days=1)) == 1
    assert unsent.confirm_reminded is None


def test_a_letter_that_asks_for_it(client, db_session) -> None:
    draft = _cancellation(db_session, days_ago=30)
    with signed_in(client, "anna"):
        new = client.post(f"/api/cancellations/{draft.id}/ask").json()["draft_id"]
        letter = client.get(f"/api/reply-drafts/{new}").json()
        assert letter["kind"] == "letter" and letter["gaps"] == [] and letter["number"] == "40-11"
        assert letter["recipient"]["name"] == GYM["name"] and letter["sender"]["name"] == OWN["name"]
        day = (dt.datetime.now(dt.UTC) - dt.timedelta(days=30)).strftime("%d.%m.%Y")
        assert day in letter["subject"] and day in letter["body"]
        assert client.get(f"/reply-drafts/{new}").status_code == 200


def test_nobody_else_sees_or_changes_them(client, db_session) -> None:
    draft = _cancellation(db_session, days_ago=20)
    mine = _cancellation(db_session, owner="zoe")
    path = f"/api/cancellations/{draft.id}"
    for user in ("ben", "zoe"):
        with signed_in(client, user):
            assert [one["id"] for one in client.get("/api/cancellations").json()] == [mine.id] * (user == "zoe")
            calls = [client.post(f"{path}/{step}", json=body) for step, body in (("confirm", {}), ("refuse", {"file_id": 1}), ("wait", {"until": TODAY.isoformat()}), ("ask", None))]  # fmt: skip
            assert {one.status_code for one in (*calls, client.delete(f"{path}/confirm"))} == {404}
    # Somebody else's letter is no confirmation, even of an own cancellation.
    strange = make_letter(db_session, "anna", "Geheim", "sonntag", is_private=True)
    with signed_in(client, "zoe"):
        assert client.post(f"/api/cancellations/{mine.id}/confirm", json={"file_id": strange}).status_code == 404


@pytest.mark.parametrize("width", [390, 1280])
def test_in_the_browser(client, db_session, tmp_path, width) -> None:
    late, answered = _cancellation(db_session, days_ago=20), _cancellation(db_session, days_ago=3)
    _post(db_session, late, days_ago=20)
    _post(db_session, answered, days_ago=3, tracking_status="Zugestellt", tracking_code="RT123456785DE")
    _answer(db_session, answered)
    _cancellation(db_session)
    with signed_in(client, "anna"), live_app(client) as address, launch_browser() as browser:
        page = browser.new_page(viewport={"width": width, "height": 900})
        problems: list[str] = []
        page.on("pageerror", lambda error: problems.append(str(error)))
        page.goto(f"{address}/reply-drafts")
        page.click("text=Your cancellations")
        cards = page.locator("[data-cancellation]")
        assert [one.get_attribute("data-state") for one in cards.all()] == ["delivered", "missing", "written"]
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        page.screenshot(path=f"/tmp/cancellations-{width}.png", full_page=True)
        page.get_by_role("button", name="Yes, confirmed").click()
        page.locator('[data-state="confirmed"]').wait_for()
        page.locator('[data-state="missing"] summary').click()
        page.locator('[data-state="missing"] form button').click()
        page.locator('[data-state="sent"]').wait_for()
        page.get_by_role("button", name="I sent it myself").click()
        page.wait_for_function("document.querySelectorAll('[data-state=sent]').length === 2")
        assert problems == []


def test_migration_up_and_down() -> None:
    path = Path(__file__).parents[1] / "migrations" / "versions" / "192_cancellations.py"
    spec = importlib.util.spec_from_file_location("migration_192", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    engine = sa.create_engine("sqlite://")
    with engine.begin() as connection, Operations.context(MigrationContext.configure(connection)):
        connection.execute(sa.text("CREATE TABLE files (id INTEGER PRIMARY KEY)"))
        connection.execute(sa.text("CREATE TABLE letter_drafts (id INTEGER PRIMARY KEY)"))
        for step, there in ((module.upgrade, True), (module.downgrade, False)):
            step()
            step()
            names = {column["name"] for column in sa.inspect(connection).get_columns("letter_drafts")}
            assert ({"confirm_by", "confirm_reminded", "confirmed_at", "confirmed_file_id"} <= names) is there
    engine.dispose()
