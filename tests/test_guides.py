"""Own dates, the move, the new address, tips and the first tax return (#2139 to #2143)."""

import datetime as dt
import json

import pytest

from app.config import settings
from app.models import Contract, GuideState, LetterAddress, LetterDraft, LetterSender, OwnDate, TaxItem
from app.services import contract_dates, first_tax, move_plan, own_dates, tips
from app.utils.calendar_feed import build_ics
from tests.next_pages import make_letter, make_tribe, signed_in

TODAY = dt.date.today()


def _in(days: int) -> dt.date:
    return TODAY + dt.timedelta(days=days)


@pytest.fixture
def people(client, db_session, monkeypatch):
    """Two people of one Tribe."""
    monkeypatch.setattr(settings, "ui_interface_mode", "optional")
    monkeypatch.setattr(settings, "multi_user_enabled", True)
    monkeypatch.setattr(settings, "auth_enabled", True)
    make_tribe(db_session, "sonntag", {"anna": "Anna", "ben": "Ben"}, admin="ben")
    return client


TERMS = {"term_months": 12, "notice_count": 3, "notice_unit": "month", "renewal_months": 12}


def _add(c, **more):
    answer = c.post("/api/contracts", json={"provider": "Musterstrom", "category": "energy", **more})
    assert answer.status_code == 201, answer.text
    return answer.json()


@pytest.mark.integration
def test_a_contract_by_hand_has_a_date_to_cancel_by(people, db_session):
    with signed_in(people, "anna", language="de") as c:
        made = _add(c, start_date=_in(-200).isoformat(), price_cents=4500, period="month", **TERMS)
        assert made["status"] == "active" and made["cancel_by"] and made["currency"] == "EUR"
        row = db_session.query(OwnDate).one()
        assert (row.kind, row.due_date.isoformat(), row.title) == ("contract", made["cancel_by"], "Musterstrom")
        page = c.get("/upcoming").text
        assert "Musterstrom kündigen, falls du willst" in page and f'href="/contracts/{made["id"]}/terms"' in page
        assert c.get("/upcoming", params={"view": "calendar", "day": made["cancel_by"]}).text.count("Musterstrom") >= 1
        # Cancelled: the date goes. Running again: it is back.
        url = f"/api/contracts/{made['id']}"
        assert c.patch(url, json={"cancelled_on": TODAY.isoformat()}).status_code == 200
        assert db_session.query(OwnDate).count() == 0
        c.patch(url, json={"cancelled_on": None})
        assert db_session.query(OwnDate).count() == 1
        # A day the person sets by hand replaces the computed one.
        by_hand = c.patch(url, json={"cancel_by": _in(50).isoformat()}).json()
        assert by_hand["notice_count"] is None and by_hand["cancel_by"] == _in(50).isoformat()


@pytest.mark.integration
def test_contracts_are_private_and_checked(people, db_session):
    with signed_in(people, "anna") as c:
        made = _add(c)
        for wrong in (
            {"provider": " "},
            {"provider": "X1", "category": "nonsense"},
            {"provider": "X1", "notice_count": 1},
            {"provider": "X1", "term_months": 9999},
            {"provider": "X1", "project_id": 5},
        ):
            assert c.post("/api/contracts", json=wrong).status_code == 422, wrong
        answer = c.post("/api/contracts/terms", json={**TERMS, "start_date": _in(-10).isoformat()}).json()
        assert answer["known"] and answer["cancel_by"]
        assert c.post("/api/contracts/terms", json={}).json() == {"known": False}
        assert c.get("/contracts/new?category=telecom").status_code == 200
        assert c.get(f"/contracts/{made['id']}/terms").status_code == 200
    with signed_in(people, "ben") as c:
        assert c.get(f"/contracts/{made['id']}/terms").status_code == 404
        assert c.patch(f"/api/contracts/{made['id']}", json={"name": "x"}).status_code == 404


@pytest.mark.integration
def test_a_passed_date_moves_on_and_a_done_one_opens_again(people, db_session):
    contract = Contract(
        owner_id="anna",
        provider="Verein",
        provider_key="verein",
        status="active",
        start_date=dt.date(2026, 1, 1),
        **TERMS,
    )
    db_session.add(contract)
    db_session.flush()
    contract_dates.sync(db_session, contract, dt.date(2026, 5, 1))
    row = db_session.query(OwnDate).one()
    assert row.due_date == dt.date(2026, 9, 30)
    own_dates.set_status(row, "done")
    contract_dates.sync(db_session, contract, dt.date(2026, 9, 1))
    assert row.status == "done"
    assert contract_dates.refresh_all(db_session, dt.date(2026, 10, 1)) == 1
    assert (row.due_date, row.status) == (dt.date(2027, 9, 30), "open")
    assert contract.renews_on == dt.date(2028, 1, 1)


@pytest.mark.integration
def test_withdrawal_ends_by_itself(people, db_session):
    with signed_in(people, "anna") as c:
        _add(c, withdraw_until=_in(3).isoformat())
        assert [row.kind for row in own_dates.dates_of(db_session, "anna")] == ["withdraw"]
        assert own_dates.dates_of(db_session, "anna", today=_in(4)) == []


@pytest.mark.integration
def test_own_dates(people, db_session):
    with signed_in(people, "anna", language="de") as c:
        body = {"title": "Termin <b>Bürgeramt</b>", "due_date": _in(2).isoformat()}
        made = c.post("/api/own-dates", json=body).json()
        page = c.get("/upcoming").text
        assert "Termin &lt;b&gt;Bürgeramt" in page and "<b>Bürgeramt" not in page
        assert "1 in den nächsten 7 Tagen" in c.get("/").text
        assert c.post("/api/own-dates", json={**body, "due_date": "0001-01-01"}).status_code == 422
        assert c.post("/api/own-dates", json={**body, "title": " "}).status_code == 422
        ics = build_ics(db_session, "anna", "https://x.test")
        assert f"UID:own-{made['id']}@docuelevate" in ics and "Bürgeramt" in ics
        assert "Bürgeramt" not in build_ics(db_session, "ben", "https://x.test")
    url = f"/api/own-dates/{made['id']}"
    with signed_in(people, "ben") as c:
        assert c.patch(url, json={"status": "done"}).status_code == 404
        assert c.delete(url).status_code == 404
        assert "Bürgeramt" not in c.get("/upcoming").text
    with signed_in(people, "anna") as c:
        assert c.patch(url, json={"status": "done"}).json()["status"] == "done"
        assert "Bürgeramt" not in c.get("/upcoming").text
        assert "Bürgeramt" in c.get("/upcoming?status=done").text
        assert c.delete(url).status_code == 204
    assert db_session.query(OwnDate).count() == 0


@pytest.mark.integration
def test_each_date_is_named_once(people, db_session, monkeypatch):
    told = []
    monkeypatch.setattr(own_dates, "notify_owner", lambda db, owner, **more: told.append((owner, more)))
    monkeypatch.setattr(own_dates, "instance_now", lambda now=None: now)
    for owner, kind, days in (("anna", "own", 1), ("anna", "contract", 28), ("anna", "own", 2), ("ben", "tax", 30)):
        db_session.add(OwnDate(owner_id=owner, kind=kind, title="Sache", due_date=_in(days)))
    db_session.commit()
    early = dt.datetime.combine(TODAY, dt.time(5))
    assert own_dates.send_reminders(db_session, early) == 0
    assert own_dates.send_reminders(db_session, early.replace(hour=9)) == 3
    assert [(owner, more["count"]) for owner, more in told] == [("anna", 2), ("ben", 1)]
    assert own_dates.send_reminders(db_session, early.replace(hour=10)) == 0


@pytest.mark.integration
def test_the_move_shows_three_steps(people, db_session):
    with signed_in(people, "anna", language="de") as c:
        assert "Wann ziehst du ein?" in c.get("/move").text
        answer = c.put("/api/move", json={"day": _in(60).isoformat()}).json()
        assert len(answer["steps"]) == 9
        page = c.get("/move").text
        assert page.count('class="check"') == 3 and "Später (6)" in page
        days = {step["key"]: step["day"] for step in answer["steps"]}
        assert days["register"] == _in(74).isoformat() and days["internet"] == _in(32).isoformat()
        first = next(step for step in answer["steps"] if step["key"] == "insurance")
        assert c.patch(f"/api/own-dates/{first['id']}", json={"status": "dismissed"}).status_code == 200
        # Another day moves what is open and leaves the rest alone.
        again = c.put("/api/move", json={"day": _in(5).isoformat()}).json()["steps"]
        moved = {step["key"]: step for step in again}
        assert moved[first["key"]]["status"] == "dismissed"
        assert moved["forwarding"]["day"] == _in(move_plan.CATCH_UP_DAYS).isoformat()
        assert c.put("/api/move", json={"day": "1000-01-01"}).status_code == 422
        assert c.delete(f"/api/own-dates/{first['id']}").status_code == 409
    with signed_in(people, "ben", language="de") as c:
        assert "Wann ziehst du ein?" in c.get("/move").text
        assert c.patch(f"/api/own-dates/{first['id']}", json={"status": "done"}).status_code == 404
    with signed_in(people, "anna") as c:
        _add(c, category="telecom")  # entering the contract is what the step asked for
        assert own_dates.find(db_session, "anna", "move:internet").status == "done"
        assert c.delete("/api/move").status_code == 204
    assert db_session.query(OwnDate).count() == 0


@pytest.mark.integration
def test_the_new_address_reaches_the_letter(people, db_session):
    meta = json.dumps({"absender": "Muster Versicherung AG"})
    make_letter(db_session, "anna", "Police", ai_metadata=meta)
    make_letter(db_session, "ben", "Geheim", tribe_id="sonntag", ai_metadata=json.dumps({"absender": "Bens Arzt"}))
    db_session.add(
        LetterAddress(
            owner_id="anna",
            party_key="musterversicherung",
            name="Muster Versicherung AG",
            street="Weg 1",
            zip="12345",
            city="Musterstadt",
        )
    )
    db_session.commit()
    with signed_in(people, "anna", language="de") as c:
        _add(c, provider="Stadtwerke", reference="K-77")
        address = {
            "old": "Alte Gasse 2\n11111 Altstadt",
            "name": "Anna",
            "street": "Neue Gasse 3",
            "zip": "22222",
            "city": "Neustadt",
        }
        assert c.put("/api/move/address", json=address).status_code == 200
        assert db_session.query(LetterSender).one().street == "Neue Gasse 3"
        page = c.get("/move/address").text
        assert "Muster Versicherung AG" in page and "Stadtwerke" in page and "Krankenkasse" in page
        assert "Bens Arzt" not in page
        made = c.post("/api/move/letters", json={"key": "musterversicherung"})
        assert made.status_code == 201, made.text
        content = json.loads(db_session.get(LetterDraft, made.json()["id"]).content)
        assert content["recipient"]["city"] == "Musterstadt"
        assert "Alte Gasse 2" in content["body"] and "Neue Gasse 3\n22222 Neustadt" in content["body"]
        other = c.post("/api/move/letters", json={"key": "stadtwerke"}).json()
        assert "K-77" in json.loads(db_session.get(LetterDraft, other["id"]).content)["subject"]
        assert c.post("/api/move/letters", json={"key": "fixed:bank"}).status_code == 409
        assert c.post("/api/move/letters", json={"key": "bensarzt"}).status_code == 404
        assert c.patch("/api/move/senders", json={"key": "fixed:bank", "status": "done"}).status_code == 200
        assert "Erledigt (1)" in c.get("/move/address").text
    with signed_in(people, "ben") as c:
        assert c.patch("/api/move/senders", json={"key": "stadtwerke", "status": "done"}).status_code == 404


@pytest.mark.integration
def test_one_tip_at_a_time(people, db_session):
    with signed_in(people, "anna", language="de") as c:
        assert 'id="tip"' not in c.get("/").text
        make_letter(db_session, "anna", "Mietvertrag Musterweg")
        _add(c)
        assert 'data-tip="move"' in c.get("/").text
        assert c.post("/api/tips/nonsense/close").status_code == 404
        assert c.post("/api/tips/move/close").status_code == 204
        assert 'id="tip"' not in c.get("/").text  # a few quiet days
        state = db_session.get(GuideState, "anna")
        db_session.refresh(state)
        state.content = state.content.replace(TODAY.isoformat(), _in(-tips.PAUSE_DAYS).isoformat())
        db_session.commit()
        assert 'data-tip="contracts"' in c.get("/").text
        # Something to do comes before any tip.
        c.post("/api/own-dates", json={"title": "Termin", "due_date": TODAY.isoformat()})
        assert 'id="tip"' not in c.get("/").text
        db_session.query(OwnDate).delete()
        db_session.commit()
        assert c.put("/api/tips", json={"on": False}).status_code == 200
        assert 'id="tip"' not in c.get("/").text
        assert "Du bekommst keine Tipps" in c.get("/account").text
    with signed_in(people, "ben") as c:
        assert 'id="tip"' not in c.get("/").text


@pytest.mark.integration
def test_no_tips_for_a_full_archive(people, db_session, monkeypatch):
    monkeypatch.setattr(tips, "MAX_LETTERS", 1)
    make_letter(db_session, "anna", "Mietvertrag")
    make_letter(db_session, "anna", "Rechnung")
    with signed_in(people, "anna") as c:
        assert 'id="tip"' not in c.get("/").text


@pytest.mark.unit
def test_days_of_the_tax_return():
    assert first_tax.deadline(2025, first_tax.REQUIRED) == dt.date(2026, 7, 31)
    assert first_tax.deadline(2026, first_tax.REQUIRED) == dt.date(2027, 8, 2)  # 31 July is a Saturday
    assert first_tax.deadline(2026, first_tax.VOLUNTARY) == dt.date(2030, 12, 31)


@pytest.mark.integration
def test_the_first_tax_return(people, db_session):
    year = TODAY.year - 1
    for owner, name in (("anna", "Lohn"), ("ben", "Bens Lohn")):
        letter = make_letter(db_session, owner, name)
        db_session.add(
            TaxItem(file_id=letter, tax_year=year, category="wage_statement", status="confirmed", person_owner_id=owner)
        )
    db_session.commit()
    with signed_in(people, "anna", language="de") as c:
        assert c.get("/tax/first", follow_redirects=False).headers["location"] == f"/tax/first/{year}"
        page = c.get(f"/tax/first/{year}").text
        assert "1 Beleg<" in page and "2 Belege" not in page
        assert f'href="/tax/first/{year}"' in c.get(f"/tax/{year}").text
        assert c.get(f"/tax/first/{year - 9}").status_code == 404
        made = c.put(f"/api/first-tax/{year}", json={"kind": "voluntary"}).json()
        assert made["due_date"] == f"{year + 4}-12-31"
        assert "Nicht mehr erinnern" in c.get(f"/tax/first/{year}").text
        assert f"Steuererklärung {year} abgeben" in c.get("/upcoming").text
        c.put(f"/api/first-tax/{year}", json={"kind": None})
    assert db_session.query(OwnDate).count() == 0
