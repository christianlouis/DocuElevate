"""Hints about regular mail that did not arrive (#1947): the daily check, the answers, the pages and the daily mail."""

import datetime as dt
import importlib.util
import json
from pathlib import Path
from unittest.mock import MagicMock

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations

from app.config import settings
from app.models import Contract, FileRecord, RegularMailHint, UserProfile, UserSession
from app.services import regular_mail as service
from app.services.account_deletion import _delete_mapped_owner_rows
from app.tasks.regular_mail import find_missing_mail
from app.utils.attention_digest import run_rounds
from app.utils.fact_reminders import instance_now
from tests.browser import launch_browser
from tests.live_app import live_app
from tests.next_pages import make_letter, make_tribe, signed_in

TODAY = instance_now().date()
#: Today at 07:15 where the instance is, the hour of the daily mail.
NOW = instance_now().replace(hour=7, minute=15, second=0, microsecond=0).astimezone(dt.timezone.utc)
API = "/api/regular-mail"

pytestmark = pytest.mark.integration


@pytest.fixture
def tribe(client, db_session, monkeypatch):
    monkeypatch.delenv("UI_INTERFACE_MODE", raising=False)
    monkeypatch.setattr(settings, "ui_interface_mode", "optional")
    monkeypatch.setattr(settings, "multi_user_enabled", True)
    monkeypatch.setattr(settings, "auth_enabled", True)
    monkeypatch.setattr("app.utils.upcoming.cache_get", lambda key: None)
    make_tribe(db_session, "sonntag", {"anna": "Anna", "ben": "Ben"}, admin="ben")
    make_tribe(db_session, "other", {"zoe": "Zoe"}, admin="zoe")


@pytest.fixture(scope="module")
def browser():
    with launch_browser() as instance:
        yield instance


def _letter(db, days_ago: int, title="Rechnung Strom", owner="anna", sender="Stadtwerke Musterstadt", **fields) -> int:
    day = TODAY - dt.timedelta(days=days_ago)
    details = {"title": title, "correspondent": sender, "filename": f"{day}_{title}"}
    values = {"is_private": False, "protection_level": "B", **fields}
    created = dt.datetime.combine(day, dt.time(12), dt.timezone.utc)
    return make_letter(db, owner, title, "sonntag", ai_metadata=json.dumps(details), created_at=created, **values)


def _series(db, title="Rechnung Strom", owner="anna", last=55, **fields) -> list[int]:
    """Five monthly letters whose next one is missing, and one other letter from today."""
    ids = [_letter(db, last + 30 * number, title, owner, **fields) for number in range(5)]
    _letter(db, 0, "Arztbrief", owner, "Praxis Beispiel")
    return ids


def _contract(db, status: str) -> None:
    values = {"provider": "Stadtwerke Musterstadt", "provider_key": "stadtwerkemusterstadt", "status": status}
    db.add(Contract(owner_id="anna", reference=status, reference_key=status, **values))
    db.commit()


def _check(db, owner: str | None = "anna", days: int = 0) -> int:
    new = service.check_owner(db, owner, TODAY + dt.timedelta(days=days))
    db.commit()
    return new


def _hint(db) -> RegularMailHint:
    db.expire_all()
    return db.query(RegularMailHint).one()


def _say(db, said: str) -> None:
    service.answer(_hint(db), said, TODAY)
    db.commit()


# ── The daily check ──


def test_a_gap_is_stored_once(db_session) -> None:
    ids = _series(db_session)
    assert (_check(db_session), _check(db_session), _check(db_session, days=1)) == (1, 0, 0)
    hint = _hint(db_session)
    assert (hint.file_id, hint.owner_id, hint.state, hint.rhythm) == (ids[0], "anna", "open", "monthly")
    assert (hint.sender, hint.title) == ("Stadtwerke Musterstadt", "Rechnung Strom")


def test_the_hint_goes_away_when_the_letter_arrives(db_session) -> None:
    _series(db_session)
    _check(db_session)
    _letter(db_session, 20)
    assert _check(db_session) == 0
    assert _hint(db_session).state == "arrived"


def test_a_series_with_an_ended_contract_is_quiet(db_session) -> None:
    _series(db_session)
    _check(db_session)
    _contract(db_session, "ended")
    _check(db_session)
    assert _hint(db_session).state == "arrived"
    _contract(db_session, "active")
    assert service._ended_senders(db_session, "anna") == set()


def test_still_coming_asks_once_more_and_then_never_again(db_session) -> None:
    _series(db_session)
    _check(db_session)
    _hint(db_session).mailed_on = TODAY
    _say(db_session, "later")
    _check(db_session, days=service.ASK_AGAIN_DAYS - 1)
    assert _hint(db_session).state == "later"
    _check(db_session, days=service.ASK_AGAIN_DAYS)
    hint = _hint(db_session)
    assert (hint.state, hint.asked, hint.mailed_on) == ("open", 2, None)
    _say(db_session, "later")
    _check(db_session, days=300)
    assert _hint(db_session).state == "later"


def _next_gap(db) -> int:
    """The missing letter turns up late, further ones follow, and then the series breaks off again."""
    for days in (-5, -35, -65):
        _letter(db, days)
    _letter(db, -130, "Arztbrief", sender="Praxis Beispiel")
    return _check(db, days=130)


def test_not_this_time_is_quiet_until_the_next_gap(db_session) -> None:
    _series(db_session)
    _check(db_session)
    _say(db_session, "skip")
    assert _check(db_session, days=5) == 0 and _hint(db_session).state == "skipped"
    _letter(db_session, 25)
    assert _next_gap(db_session) == 1
    assert _hint(db_session).state == "open"


def test_an_ended_series_gives_no_further_hint(db_session) -> None:
    _series(db_session)
    _check(db_session)
    _say(db_session, "end")
    _letter(db_session, 25)
    assert _next_gap(db_session) == 0
    assert _hint(db_session).state == "ended"
    _say(db_session, "watch")  # a mistake is taken back: the same gap is asked about now
    assert _check(db_session, days=130) == 1


def test_a_deleted_letter_takes_its_hint_along(db_session) -> None:
    ids = _series(db_session)
    _check(db_session)
    db_session.get(FileRecord, ids[0]).deleted_at = dt.datetime.now(dt.timezone.utc)
    db_session.commit()
    assert service.page_hints(db_session, "anna")["open"] == []  # at once, not only after the next check
    _check(db_session)
    assert db_session.query(RegularMailHint).count() == 0


def test_an_ended_series_survives_its_letter_without_the_title(db_session) -> None:
    ids = _series(db_session)
    _check(db_session)
    _say(db_session, "end")
    db_session.get(FileRecord, ids[0]).deleted_at = dt.datetime.now(dt.timezone.utc)
    db_session.commit()
    _check(db_session)
    hint = _hint(db_session)
    assert (hint.state, hint.file_id, hint.title) == ("ended", None, "")


def test_mail_of_other_people_never_causes_a_hint(db_session, tribe) -> None:
    """Three letters are Anna's and two are Ben's, who shares them with her: no series for either of them."""
    for number in range(5):
        _letter(db_session, 55 + 30 * number, owner="anna" if number % 2 else "ben")
    _letter(db_session, 0, "Arztbrief", "anna", "Praxis Beispiel")
    _letter(db_session, 0, "Arztbrief", "ben", "Praxis Beispiel")
    assert service.check_everyone(db_session)["new"] == 0
    _series(db_session, "Rechnung Gas", owner="ben")
    assert service.check_everyone(db_session)["new"] == 1
    assert _hint(db_session).owner_id == "ben"


def test_one_failure_does_not_stop_the_others(db_session, monkeypatch) -> None:
    _series(db_session)
    _series(db_session, owner="ben")
    real = service.check_owner

    def check(db, owner_id, today):
        if owner_id == "anna":
            raise RuntimeError("broken")
        return real(db, owner_id, today)

    monkeypatch.setattr(service, "check_owner", check)
    assert service.check_everyone(db_session) == {"owners": 2, "new": 1, "failed": 1}


def test_the_task_does_nothing_when_the_feature_is_off(db_session, monkeypatch) -> None:
    monkeypatch.setattr(settings, "feature_tax_and_deadlines", False)
    monkeypatch.setattr("app.tasks.regular_mail.check_everyone", lambda db: pytest.fail("must not run"))
    assert find_missing_mail() == {"owners": 0, "new": 0, "failed": 0}


def test_without_sign_in(db_session) -> None:
    _series(db_session, owner=None)
    assert _check(db_session, None) == 1
    assert len(service.page_hints(db_session, None)["open"]) == 1
    assert service.page_hints(db_session, "anna")["open"] == []


def test_the_hints_go_with_the_account(db_session) -> None:
    _series(db_session)
    _check(db_session)
    _delete_mapped_owner_rows(db_session, "anna")
    assert db_session.query(RegularMailHint).count() == 0


# ── The API ──


def _post(client, hint_id: int, answer: str, user: str = "anna"):
    with signed_in(client, user):
        return client.post(f"{API}/{hint_id}/answer", json={"answer": answer})


def test_answers_can_be_taken_back(client, db_session, tribe) -> None:
    _series(db_session)
    _check(db_session)
    hint_id = _hint(db_session).id
    for said, state in (("later", "later"), ("skip", "skipped"), ("end", "ended")):
        assert _post(client, hint_id, said).json()["state"] == state
        assert _post(client, hint_id, "undo").json()["state"] == "open"
    assert _hint(db_session).asked == 1
    assert _post(client, hint_id, "watch").status_code == 409
    _post(client, hint_id, "end")
    assert _post(client, hint_id, "later").status_code == 409
    with signed_in(client, "anna"):
        shown = client.get(API).json()
    assert shown["open"] == [] and [one["id"] for one in shown["ended"]] == [hint_id]
    assert _post(client, hint_id, "watch").json()["state"] == "skipped"
    assert _post(client, hint_id, "nonsense").status_code == 422


def test_only_the_owner_sees_and_answers(client, db_session, tribe) -> None:
    """Ben is the admin of Anna's Tribe and may read these letters; Zoe is in another Tribe."""
    _series(db_session)
    _check(db_session)
    hint_id = _hint(db_session).id
    for user in ("ben", "zoe"):
        with signed_in(client, user):
            assert client.get(API).json() == {"open": [], "ended": []}
        assert _post(client, hint_id, "end", user).status_code == 404
        with signed_in(client, user):
            assert "data-hint" not in client.get("/upcoming").text
    assert _hint(db_session).state == "open"


def test_a_token_with_limited_scopes_is_refused() -> None:
    from app.utils.token_scopes import required_scope

    assert required_scope("GET", API) is None and required_scope("POST", f"{API}/1/answer") is None


def test_the_feature_switch_hides_the_api(client, db_session, tribe, monkeypatch) -> None:
    monkeypatch.setattr(settings, "feature_tax_and_deadlines", False)
    with signed_in(client, "anna"):
        assert client.get(API).status_code == 404


# ── The pages ──


def test_answering_in_the_new_interface(client, db_session, tribe, browser) -> None:
    _series(db_session)
    _check(db_session)
    with signed_in(client, "anna"), live_app(client) as address:
        page = browser.new_context(viewport={"width": 360, "height": 800}).new_page()
        page.goto(address + "/upcoming")
        assert page.get_by_text("Usually comes every month").is_visible()
        assert not page.locator("#nothing").is_visible()
        assert page.evaluate("document.documentElement.scrollWidth") <= 360
        page.get_by_role("button", name="No longer coming: Rechnung Strom").click()
        assert not page.locator("#regular").is_visible() and page.locator("#nothing").is_visible()
        page.get_by_role("button", name="Undo").click()
        assert page.locator("#regular").is_visible() and _hint(db_session).state == "open"
        page.get_by_role("button", name="No longer coming: Rechnung Strom").click()
        page.locator('main a[href="/contracts"]').click()
        page.wait_for_url("**/contracts")
        assert _hint(db_session).state == "ended"

        page.goto(address + "/upcoming")
        page.get_by_text("Regular mail that no longer comes").click()
        page.get_by_role("button", name="Watch again: Rechnung Strom").click()
        page.locator('main a[href="/contracts"]').click()
        page.wait_for_url("**/contracts")
        assert _hint(db_session).state == "skipped"


def test_answering_in_the_classic_interface(client, db_session, tribe, browser) -> None:
    _series(db_session)
    _check(db_session)
    with signed_in(client, "anna", interface="classic"), live_app(client) as address:
        page = browser.new_context().new_page()
        page.goto(address + "/upcoming")
        block = page.locator("#regular-mail")
        block.get_by_text("Usually comes every month").wait_for()
        block.get_by_role("button", name="Still coming").click()
        block.get_by_text("ask once more in a month").wait_for()
        assert _hint(db_session).state == "later"
        block.get_by_role("button", name="Undo").click()
        block.get_by_role("button", name="No longer coming").click()
        block.get_by_text("no longer waits for Rechnung Strom").wait_for()
        assert _hint(db_session).state == "ended"
        page.reload()
        page.get_by_text("Regular mail that no longer comes").click()
        page.get_by_role("button", name="Watch again").click()
        page.get_by_role("button", name="Watch again").wait_for(state="hidden")
        assert _hint(db_session).state == "skipped"


# ── The daily mail ──


@pytest.fixture
def mailbox(db_session, monkeypatch) -> MagicMock:
    """Anna gets the daily mail; nothing is really sent, and a push would fail the test."""
    monkeypatch.setattr(settings, "public_base_url", "http://localhost")
    monkeypatch.setattr(settings, "email_host", "smtp.example.org")
    db_session.add(UserProfile(user_id="anna", contact_email="anna@example.org"))
    db_session.add(UserSession(user_id="anna", session_token="s-anna", expires_at=NOW + dt.timedelta(days=1)))  # noqa: S106
    db_session.commit()
    send = MagicMock()
    monkeypatch.setattr("app.utils.local_auth._smtp_send", send)
    monkeypatch.setattr("app.utils.push_notification.send_push_to_owner", lambda **_: pytest.fail("no push"))
    return send


def _mails(mailbox: MagicMock) -> list[tuple[str, str, str, str]]:
    return [call.args[:4] for call in mailbox.call_args_list]


def test_the_daily_mail_names_a_hint_once(db_session, mailbox) -> None:
    _series(db_session)
    _check(db_session)
    assert run_rounds(db_session, NOW) == {"mails": 1, "pushes": 0}
    assert run_rounds(db_session, NOW + dt.timedelta(days=1)) == {"mails": 0, "pushes": 0}
    ((subject, page, plain, address),) = _mails(mailbox)
    assert (subject, address) == ("Is this mail still coming?", "anna@example.org")
    for text in (page, plain):
        assert "Stadtwerke Musterstadt: Rechnung Strom. Usually comes every month" in text
        assert "http://localhost/upcoming" in text


def test_the_daily_mail_does_not_name_a_private_letter(db_session, mailbox) -> None:
    _series(db_session, is_private=True)
    _check(db_session)
    run_rounds(db_session, NOW)
    ((_, page, plain, _),) = _mails(mailbox)
    assert "Stadtwerke" not in page + plain and "A private letter" in plain


def test_a_mail_that_fails_is_tried_again(db_session, mailbox) -> None:
    _series(db_session)
    _check(db_session)
    mailbox.side_effect = OSError("down")
    run_rounds(db_session, NOW)
    assert _hint(db_session).mailed_on is None
    mailbox.side_effect = None
    assert run_rounds(db_session, NOW + dt.timedelta(hours=1))["mails"] == 1


# ── The migration ──


def test_migration_both_ways(tmp_path) -> None:
    path = Path(__file__).parent.parent / "migrations" / "versions" / "179_regular_mail_hints.py"
    spec = importlib.util.spec_from_file_location("regular_mail_migration", path)
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    engine = sa.create_engine(f"sqlite:///{tmp_path / 'm.db'}")
    with engine.begin() as connection:
        connection.execute(sa.text("CREATE TABLE files (id INTEGER PRIMARY KEY)"))
        migration.op = Operations(MigrationContext.configure(connection))
        migration.upgrade()
        migration.upgrade()
        columns = {column["name"] for column in sa.inspect(connection).get_columns("regular_mail_hints")}
        assert columns == set(RegularMailHint.__table__.columns.keys())
        migration.downgrade()
        assert sa.inspect(connection).get_table_names() == ["files"]
