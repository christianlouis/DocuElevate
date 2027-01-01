"""Everything that is missing in one list (#1948), and fetching it from a portal (#1951)."""

import datetime as dt
import importlib.util
import json
from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations

from app.config import settings
from app.models import (
    BankLine,
    FileRecord,
    FinancialAccount,
    FinancialAccountDocument,
    FinancialAccountMonth,
    MissingDocumentNote,
    PaymentLink,
    RegularMailHint,
    SenderPortal,
    TaxItem,
)
from app.services import missing_documents as service
from app.tasks.bank_statements import link_statement_or_payment
from app.utils.fact_reminders import instance_now
from app.utils.projects import create_project
from app.utils.token_scopes import check_request
from tests.browser import launch_browser
from tests.live_app import live_app
from tests.next_pages import make_letter, make_tribe, signed_in
from tests.test_agent_questions import api_token

TODAY = dt.date(2027, 4, 20)
NOW = instance_now().date()
API = "/api/missing"
HASH = "a" * 64

pytestmark = pytest.mark.integration


@pytest.fixture
def tribe(client, db_session, monkeypatch):
    monkeypatch.delenv("UI_INTERFACE_MODE", raising=False)
    monkeypatch.setattr(settings, "ui_interface_mode", "optional")
    monkeypatch.setattr(settings, "multi_user_enabled", True)
    monkeypatch.setattr(settings, "auth_enabled", True)
    counts: dict[str, int] = {}
    monkeypatch.setattr(service, "cache_get", counts.get)
    monkeypatch.setattr(service, "cache_set", lambda key, value, ttl: counts.update({key: value}))
    make_tribe(db_session, "sonntag", {"anna": "Anna", "ben": "Ben"}, admin="ben")
    make_tribe(db_session, "other", {"zoe": "Zoe"}, admin="zoe")


@pytest.fixture(scope="module")
def browser():
    with launch_browser() as instance:
        yield instance


def _save(db, row):
    db.add(row)
    db.commit()
    return row


def _hint(db, owner="anna", sender="Stadtwerke Musterstadt", title="Rechnung Strom") -> RegularMailHint:
    last = NOW - dt.timedelta(days=60)
    values = {"sender_key": sender.lower(), "kind_key": title.lower()[:40], "rhythm": "monthly", "last_day": last}
    file_id = make_letter(db, owner, title, "sonntag", is_private=False)
    expected = NOW - dt.timedelta(days=30)
    return _save(
        db,
        RegularMailHint(owner_id=owner, sender=sender, title=title, file_id=file_id, expected_on=expected, **values),
    )


def _account(db, filed: list[str], owner="anna", **values) -> FinancialAccount:
    fields = {"institution": "Musterbank", "kind": "current", "rhythm": "monthly", "status": "confirmed", **values}
    account = _save(db, FinancialAccount(owner_id=owner, **fields))
    for month in filed:
        file_id = make_letter(db, owner, f"Auszug {account.id} {month}")
        _save(
            db,
            FinancialAccountDocument(file_id=file_id, owner_id=owner, account_id=account.id, statement_month=month),
        )
    return account


def _tax(db, year: int, category: str, sender: str, owner="anna", person: str | None = "anna") -> TaxItem:
    title = f"{category} {sender} {year} {owner}"
    file_id = make_letter(db, owner, title, "sonntag", ai_metadata=json.dumps({"correspondent": sender}))
    values = {"category": category, "status": "confirmed", "source": "user", "person_owner_id": person}
    return _save(db, TaxItem(file_id=file_id, owner_id=owner, tax_year=year, **values))


def _property(db, years: tuple[int, ...], owner="anna") -> None:
    create_project(db, owner, "Gartenweg", kind="rental")
    db.commit()
    for year in years:
        place = {"sphere": "property", "property": "Gartenweg", "file_kind": "year", "area": "property_tax"}
        metadata = {
            "title": "Grundsteuer",
            "filename": f"{year}-02-01_Grundsteuer",
            service.property_year.default_tree.METADATA_KEY: place,
        }
        make_letter(db, owner, f"Grundsteuer {year}", ai_metadata=json.dumps(metadata))


def _payment(db, account: FinancialAccount, day: dt.date, payee="Büromarkt Muster") -> BankLine:
    values = {"amount_cents": -4990, "currency": "EUR", "line_hash": f"{payee}{day}"[:64]}
    return _save(
        db,
        BankLine(owner_id=account.owner_id, account_id=account.id, booking_date=day, counterparty=payee, **values),
    )


def _collect(db, owner="anna", today=TODAY, **options) -> list[service.Entry]:
    db.expire_all()
    return service.collect(db, owner, service._own_files(db, owner), "en", today=today, **options)


def _keys(entries, source: str) -> list[str]:
    return [one.key for one in entries if one.source == source]


# ── The sources ──


def test_regular_mail(db_session, tribe) -> None:
    hint = _hint(db_session)
    (entry,) = _collect(db_session)
    assert (entry.source, entry.title, entry.sender) == ("mail", "Rechnung Strom", "Stadtwerke Musterstadt")
    assert entry.since == hint.expected_on and entry.page == f"/files/{hint.file_id}"
    service.answer(db_session, "anna", entry.key, "not_needed")
    assert hint.state == "skipped" and not _collect(db_session)
    service.answer(db_session, "anna", entry.key, "open")
    assert _keys(_collect(db_session), "mail") == [entry.key]


def test_statements_with_a_month_that_is_not_needed(client, db_session, tribe) -> None:
    account = _account(db_session, ["2026-12", "2027-02"], statement_url="https://bank.example/post")
    found = _collect(db_session)
    assert [one.period for one in found] == ["2027-03", "2027-01"]
    assert found[0].url == "https://bank.example/post" and found[0].since == dt.date(2027, 4, 1)
    # The bank needs some days after the end of the month.
    assert [one.period for one in _collect(db_session, today=dt.date(2027, 4, 5))] == ["2027-01"]

    service.answer(db_session, "anna", f"statement:{account.id}:2027-01", "not_needed")
    db_session.commit()
    assert [one.period for one in _collect(db_session)] == ["2027-03"]
    later = [one.period for one in _collect(db_session, today=dt.date(2027, 5, 20))]
    assert later == ["2027-04", "2027-03"]  # only the named month was not needed
    with signed_in(client, "anna"):  # the page of the accounts reads the same
        (shown,) = client.get("/api/financial-accounts").json()["accounts"]
    assert "2027-01" not in shown["missing_months"] and "2027-03" in service.missing_statement_months(
        db_session, account, TODAY
    )


def test_an_uploaded_statement_is_on_its_way(db_session, tribe) -> None:
    account = _account(db_session, ["2027-02"])
    note = FinancialAccountMonth(account_id=account.id, owner_id="anna", month="2027-03", upload_hash=HASH)
    _save(db_session, note)
    (entry,) = _collect(db_session)
    assert entry.uploaded and service.remember_count("anna", [entry]) == 0


def test_tax_papers_count_once_the_time_for_them_is_over(client, db_session, tribe) -> None:
    _tax(db_session, 2025, "wage_statement", "Muster GmbH")
    _tax(db_session, 2025, "donations", "Tierheim")
    _tax(db_session, 2025, "donations", "Seenotretter")
    _tax(db_session, 2026, "donations", "Seenotretter")
    _tax(db_session, 2025, "donations", "Bens Verein", owner="ben", person="ben")
    found = {one.sender: one for one in _collect(db_session)}
    assert set(found) == {"", "Tierheim"} and found[""].title == "Wage tax statement"
    assert not [one for one in _collect(db_session, today=dt.date(2027, 2, 20)) if one.period == "2026"]

    service.answer(db_session, "anna", found["Tierheim"].key, "there")
    db_session.commit()
    assert [one.sender for one in _collect(db_session)] == [""]
    with signed_in(client, "anna"):  # the tax folder reads the same
        hints = client.get("/api/tax-folder?year=2026&person=anna").json()["hints"]
    assert [hint["kind"] for hint in hints] == ["wage_statement"]
    service.answer(db_session, "anna", found["Tierheim"].key, "open")
    assert len(_collect(db_session)) == 2


def test_a_letter_that_regular_mail_misses_is_not_listed_twice(db_session, tribe) -> None:
    _tax(db_session, 2025, "donations", "Tierheim e.V.")
    _tax(db_session, 2025, "wage_statement", "Muster GmbH")
    _tax(db_session, 2026, "other", "Muster GmbH")
    assert len(_keys(_collect(db_session), "tax")) == 2
    _hint(db_session, sender="Tierheim e.V.", title="Spendenbescheinigung")
    _hint(db_session, sender="Muster GmbH", title="Lohnsteuerbescheinigung")
    found = _collect(db_session)
    assert len(_keys(found, "mail")) == 2 and not _keys(found, "tax")


def test_property_papers(db_session, tribe) -> None:
    _property(db_session, (2025, 2026))
    found = {(one.period, one.key.rsplit(":", 1)[1]): one for one in _collect(db_session)}
    # The service charge statement may take a year longer.
    assert ("2025", "service_charge_statement") in found and ("2026", "service_charge_statement") not in found
    assert ("2026", "tenancy_agreement") in found and ("2026", "property_tax") not in found
    assert ("2025", "tenancy_agreement") not in found
    entry = found[("2026", "tenancy_agreement")]
    service.answer(db_session, "anna", entry.key, "not_needed")
    assert entry.key not in _keys(_collect(db_session), "property")
    service.answer(db_session, "anna", entry.key, "open")
    assert entry.key in _keys(_collect(db_session), "property")


def test_a_property_without_any_paper_of_the_year_is_silent(db_session, tribe) -> None:
    _property(db_session, ())
    assert not _collect(db_session)


def test_payments_without_a_receipt(db_session, tribe) -> None:
    account = _account(db_session, [], purpose="business")
    line = _payment(db_session, account, dt.date(2027, 4, 2))
    (entry,) = _collect(db_session)
    assert entry.sender == "Büromarkt Muster" and entry.since == dt.date(2027, 4, 2)
    assert "4990" not in json.dumps(entry.as_dict()) and "49.90" not in json.dumps(entry.as_dict())
    assert not _collect(db_session, with_payments=False)
    with pytest.raises(ValueError):
        service.answer(db_session, "anna", entry.key, "there")
    service.answer(db_session, "anna", entry.key, "not_needed")
    assert line.no_receipt_needed and not _collect(db_session)


# ── Everybody sees and answers only their own ──


def test_nobody_else_sees_or_answers_an_entry(client, db_session, tribe) -> None:
    hint = _hint(db_session)
    _property(db_session, (NOW.year - 1, NOW.year - 2))
    account = _account(db_session, ["2026-06", "2026-08"], purpose="business")
    line = _payment(db_session, account, NOW - dt.timedelta(days=3))
    _tax(db_session, NOW.year - 3, "donations", "Tierheim")
    with signed_in(client, "anna"):
        keys = [one["key"] for one in client.get(API).json()["entries"]]
    assert {key.split(":")[0] for key in keys} >= {"mail", "statement", "property", "payment"}
    strangers = [key for key in keys if not key.startswith("tax:")]  # a tax note is stored under the caller's own id
    for other in ("ben", "zoe"):
        with signed_in(client, other):
            assert client.get(API).json() == {"entries": []}
            for key in strangers:
                answer = client.post(f"{API}/answer", json={"keys": [key], "answer": "not_needed"})
                assert answer.status_code == 404, key
                assert client.put(f"{API}/portal", json={"key": key, "url": "https://x.example"}).status_code == 404
            for key in (f"mail:{hint.id}:{hint.expected_on}", f"payment:{line.id}"):
                assert client.put(f"{API}/file", json={"key": key, "upload_hash": HASH}).status_code == 404
    with signed_in(client, "anna"):
        assert [one["key"] for one in client.get(API).json()["entries"]] == keys


def test_bad_keys_are_refused_and_change_nothing(client, db_session, tribe) -> None:
    hint = _hint(db_session)
    good = f"mail:{hint.id}:{hint.expected_on}"
    bad = ("mail:1", "mail:x:2026-01-01", f"mail:{hint.id}:2020-01-01", "tax:2026:other:abcdefabcdef", "statement:1:2026-13",
           "payment:99999999999999", "property:abcdef:2026:", "nothing:1:2")  # fmt: skip
    with signed_in(client, "anna"):
        for key in bad:
            assert client.post(f"{API}/answer", json={"keys": [good, key], "answer": "there"}).status_code == 404, key
    db_session.expire_all()
    assert hint.state == "open" and not db_session.query(MissingDocumentNote).count()


def test_tokens_see_payments_only_with_their_own_scope(client, db_session, tribe) -> None:
    account = _account(db_session, [], purpose="business")
    _payment(db_session, account, NOW - dt.timedelta(days=3))
    for scopes, seen in ((("read",), 0), (("read", "payments:read"), 1), (("*",), 1)):
        headers = api_token(db_session, *scopes, owner="anna")
        assert len(client.get(API, headers=headers).json()["entries"]) == seen


@pytest.mark.parametrize(
    ("method", "path", "scope"),
    [("GET", API, "read"), ("PUT", f"{API}/file", "upload"), ("PUT", f"{API}/portal", None), ("POST", f"{API}/answer", None)],
)  # fmt: skip
def test_what_a_limited_token_may_call(method, path, scope) -> None:
    from starlette.requests import Request

    request = Request({"type": "http", "method": method, "path": path, "headers": [], "query_string": b""})
    limited = {"read", "upload", "profile:read"}
    with pytest.raises(Exception, match="403"):
        check_request(tuple(limited - {scope}), request)
    if scope:
        check_request((scope,), request)


# ── Where to fetch it ──


def test_the_address_of_a_sender_is_kept_for_all_its_letters(client, db_session, tribe) -> None:
    first, second = _hint(db_session), _hint(db_session, title="Jahresabrechnung")
    key = f"mail:{first.id}:{first.expected_on}"
    with signed_in(client, "anna"):
        for bad in ("http://portal.example", "javascript:alert(1)", "https://user:pw@portal.example", "portal.example"):
            assert client.put(f"{API}/portal", json={"key": key, "url": bad}).status_code == 422, bad
        assert client.put(f"{API}/portal", json={"key": key, "url": "https://portal.example/post"}).status_code == 200
        assert {one["url"] for one in client.get(API).json()["entries"]} == {"https://portal.example/post"}
        assert client.put(f"{API}/portal", json={"key": key, "url": None}).json() == {"url": ""}
        assert {one["url"] for one in client.get(API).json()["entries"]} == {""}
    assert second.id and not db_session.query(SenderPortal).count()


def test_the_address_of_a_bank_is_kept_with_the_account(client, db_session, tribe) -> None:
    account = _account(db_session, ["2026-06", "2026-08"])
    with signed_in(client, "anna"):
        body = {"key": f"statement:{account.id}:2026-07", "url": "https://bank.example"}
        assert client.put(f"{API}/portal", json=body).status_code == 200
        assert client.put(f"{API}/file", json={"key": body["key"], "upload_hash": HASH}).status_code == 409
    db_session.expire_all()
    assert account.statement_url == "https://bank.example" and not db_session.query(SenderPortal).count()


def test_a_fetched_letter_ticks_its_entry_off_once_it_is_processed(client, db_session, tribe) -> None:
    hint = _hint(db_session)
    key = f"mail:{hint.id}:{hint.expected_on}"
    with signed_in(client, "anna"):
        assert client.put(f"{API}/file", json={"key": key, "upload_hash": HASH}).json() == {"state": "uploaded"}
        (entry,) = client.get(API).json()["entries"]
    assert entry["uploaded"]
    file_id = make_letter(db_session, "anna", "Neu", ai_metadata=json.dumps({"title": "Neu"}))
    db_session.get(FileRecord, file_id).filehash = HASH
    db_session.commit()
    assert service.arrived(db_session, db_session.get(FileRecord, file_id)) == 1
    db_session.commit()
    assert hint.state == "arrived" and not _collect(db_session)
    assert service.arrived(db_session, db_session.get(FileRecord, file_id)) == 0


def test_the_pipeline_reports_an_arrived_file(monkeypatch) -> None:
    from unittest.mock import MagicMock

    seen = MagicMock()
    session = MagicMock()
    monkeypatch.setattr("app.tasks.bank_statements.SessionLocal", session)
    monkeypatch.setattr("app.tasks.bank_statements.arrived", seen)
    monkeypatch.setattr("app.tasks.bank_statements.link_statement", lambda db, record: None)
    session.return_value.__enter__.return_value.query.return_value.filter.return_value.first.return_value = None
    link_statement_or_payment(7)
    seen.assert_called_once()


def test_a_fetched_receipt_is_linked_with_its_payment(client, db_session, tribe) -> None:
    line = _payment(db_session, _account(db_session, [], purpose="business"), NOW - dt.timedelta(days=3))
    file_id = make_letter(db_session, "anna", "Rechnung", ai_metadata=json.dumps({"title": "Rechnung"}))
    db_session.get(FileRecord, file_id).filehash = HASH
    db_session.commit()
    with signed_in(client, "anna"):  # the file was there already
        body = {"key": f"payment:{line.id}", "upload_hash": HASH}
        assert client.put(f"{API}/file", json=body).json() == {"state": "there"}
        assert client.get(API).json() == {"entries": []}
    link = db_session.query(PaymentLink).one()
    assert (link.file_id, link.status) == (file_id, "linked")


def test_a_file_of_somebody_else_ticks_nothing_off(client, db_session, tribe) -> None:
    hint = _hint(db_session)
    file_id = make_letter(db_session, "ben", "Fremd", "sonntag", ai_metadata="{}", is_private=False)
    record = db_session.get(FileRecord, file_id)
    record.filehash = HASH
    db_session.commit()
    with signed_in(client, "anna"):
        body = {"key": f"mail:{hint.id}:{hint.expected_on}", "upload_hash": HASH}
        assert client.put(f"{API}/file", json=body).json() == {"state": "uploaded"}
    assert service.arrived(db_session, record) == 0


def test_an_upload_that_got_lost_is_missing_again(db_session, tribe) -> None:
    hint = _hint(db_session)
    service.announce_file(db_session, "anna", f"mail:{hint.id}:{hint.expected_on}", HASH)
    db_session.commit()
    assert _collect(db_session)[0].uploaded
    old = dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=service.UPLOAD_DAYS + 1)
    db_session.query(MissingDocumentNote).update({"updated_at": old})
    db_session.commit()
    assert not _collect(db_session)[0].uploaded


# ── Start page and list ──


def test_the_start_page_names_it_only_when_something_is_missing(client, db_session, tribe) -> None:
    with signed_in(client, "anna"):
        assert "/missing" not in client.get("/").text
        hint = _hint(db_session)
        assert service.count_everyone(db_session) >= 1
        page = client.get("/").text
        assert 'href="/missing"' in page and "Some documents have not arrived" in page
        client.post(f"{API}/answer", json={"keys": [f"mail:{hint.id}:{hint.expected_on}"], "answer": "there"})
        assert "nothing is missing" in client.get("/missing").text.lower()
        assert 'href="/missing"' not in client.get("/").text
    with signed_in(client, "ben"):
        assert 'href="/missing"' not in client.get("/").text


def test_switched_off_there_is_no_list(client, db_session, tribe, monkeypatch) -> None:
    monkeypatch.setattr(settings, "feature_tax_and_deadlines", False)
    with signed_in(client, "anna"):
        assert client.get("/missing").status_code == 404 and client.get(API).status_code == 404


def test_the_classic_interface_keeps_its_pages(client, db_session, tribe) -> None:
    with signed_in(client, "anna", interface="classic"):
        answer = client.get("/missing", follow_redirects=False)
    assert (answer.status_code, answer.headers["location"]) == (302, "/upcoming")


def test_the_list_in_a_browser(client, db_session, tribe, browser, tmp_path) -> None:
    hint = _hint(db_session)
    hint.sender = '<img src=x onerror="alert(1)">'
    account = _account(db_session, ["2026-06", "2026-10"])
    with signed_in(client, "anna", language="de"), live_app(client) as address:
        page = browser.new_context(viewport={"width": 360, "height": 800}).new_page()
        page.goto(address + "/missing")
        assert page.evaluate("document.documentElement.scrollWidth") <= 360
        assert not page.locator("#missing img").count()
        line = page.locator('[data-source="statement"] .gap')
        assert line.count() == 1 and "September 2026, August 2026, Juli 2026" in line.inner_text()
        line.get_by_text("Merken, wo du es herunterlädst").click()
        line.locator("input[name=url]").fill("https://bank.example/post")
        line.get_by_role("button", name="Speichern").click()
        fetch = page.locator('[data-source="statement"]').get_by_role("link", name="Holen")
        fetch.wait_for()
        assert fetch.get_attribute("href") == "https://bank.example/post"

        line.get_by_role("button", name="Brauche ich nicht").click()
        assert not line.is_visible()
        page.get_by_role("button", name="Rückgängig").click()
        assert line.is_visible()
        line.get_by_role("button", name="Brauche ich nicht").click()
        page.locator('[data-source="mail"]').get_by_role("button", name="Schon da").click()
        assert page.get_by_text("Es fehlt nichts").is_visible()
        page.goto("about:blank")  # leaving sends the last answer
    db_session.expire_all()
    assert db_session.query(FinancialAccountMonth).filter_by(account_id=account.id, not_needed=True).count() >= 3


# ── The migration ──


def test_migration_both_ways(tmp_path) -> None:
    path = Path(__file__).parent.parent / "migrations" / "versions" / "214_missing_documents.py"
    spec = importlib.util.spec_from_file_location("missing_documents_migration", path)
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    engine = sa.create_engine(f"sqlite:///{tmp_path / 'm.db'}")
    with engine.begin() as connection:
        connection.execute(sa.text("CREATE TABLE files (id INTEGER PRIMARY KEY)"))
        migration.op = Operations(MigrationContext.configure(connection))
        migration.upgrade()
        migration.upgrade()
        for model in (MissingDocumentNote, SenderPortal):
            columns = {column["name"] for column in sa.inspect(connection).get_columns(model.__tablename__)}
            assert columns == set(model.__table__.columns.keys())
        migration.downgrade()
        assert sa.inspect(connection).get_table_names() == ["files"]
