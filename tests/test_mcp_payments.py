"""Payments without a receipt for assistants and limited API tokens (#1805). Invented data."""

import json
from datetime import date

import pytest

from app.models import BankLine, FinancialAccount, McpOAuthGrant, PaymentLink
from app.services.mcp_oauth import EXTRAS
from tests.test_agent_questions import SCOPES, api_token, connect
from tests.test_mcp_remote import (
    MEMBER,
    OWNER,
    STRANGER,
    call,
    consent_value,
    documents,  # noqa: F401 - fixture
    enabled,  # noqa: F401 - fixture
    register,
    sign_in,
    start,
)

TOOL = "list_payments_without_receipt"
MISSING = "/api/payments/2026/missing"


def line(db, account, day, cents, name, text="Kunde 4711"):
    row = BankLine(
        account_id=account.id,
        owner_id=account.owner_id,
        booking_date=date.fromisoformat(day),
        amount_cents=cents,
        counterparty=name,
        reference=text,
        line_hash=f"{account.id}-{day}-{cents}",
    )
    db.add(row)
    db.flush()
    return row


@pytest.fixture(autouse=True)
def payments(db_session, documents):  # noqa: F811
    """A business and a private account of the owner, and a business account of everybody else."""

    def account(owner, purpose):
        row = FinancialAccount(
            owner_id=owner, label=f"Konto {purpose}", purpose=purpose, status="confirmed", number_last4="3000"
        )
        db_session.add(row)
        db_session.flush()
        return row

    shop, home = account(OWNER, "business"), account(OWNER, "private")
    line(db_session, shop, "2026-06-01", -7700, "Laden ohne Beleg")
    line(db_session, shop, "2026-03-05", -1250, "Kiosk")
    line(db_session, shop, "2025-12-30", -900, "Vorjahr")
    line(db_session, shop, "2026-06-03", 50000, "Kundin")
    line(db_session, home, "2026-06-04", -6600, "Arztpraxis")
    taxi = line(db_session, shop, "2026-05-04", -2500, "Taxi Blitz")
    db_session.add(PaymentLink(owner_id=OWNER, line_id=taxi.id, file_id=1, status="suggested", rule="similar"))
    line(db_session, account(MEMBER, "business"), "2026-06-01", -1100, "Laden des Mitglieds")
    line(db_session, account(STRANGER, "business"), "2026-06-01", -2200, "Laden des Fremden")
    db_session.commit()


def payees(result):
    return [row["payee"] for row in result["payments"]]


# -- Assistants ----------------------------------------------------------------


def test_box_is_offered_and_not_ticked(client, db_session):
    client_id = register(client).json()["client_id"]
    sign_in(client, db_session, OWNER)
    page = client.get(f"/oauth/consent?request={consent_value(start(client, client_id, scope=SCOPES))}").text
    box = next(part for part in page.split("<input")[1:] if 'value="payments"' in part).split(">")[0]
    assert 'type="checkbox"' in box and "checked" not in box
    assert "See which payments lack a receipt" in page


@pytest.mark.parametrize("extra", [(), tuple(key for key in EXTRAS if key != "payments")])
def test_refused_without_the_permission(client, db_session, extra):
    tokens = connect(client, db_session, access="sensitive", extra=extra)
    result = call(client, tokens, TOOL, year=2026)
    assert "did not allow reading payments" in result and "Laden" not in result
    assert "payments:read" not in db_session.query(McpOAuthGrant).one().scopes


def test_only_date_amount_and_payee(client, db_session):
    tokens = connect(client, db_session, access="overview", extra=("payments",))
    result = call(client, tokens, TOOL, year=2026)
    assert result["payments"] == [
        {"date": "2026-06-01", "amount_cents": -7700, "currency": "EUR", "payee": "Laden ohne Beleg"},
        {"date": "2026-03-05", "amount_cents": -1250, "currency": "EUR", "payee": "Kiosk"},
    ]
    assert (result["total"], result["next_offset"], result["waiting_for_user"]) == (2, None, 1)
    assert result["has_bank_lines"] and result["has_business_account"]
    assert result["open_page"].endswith("/payments/2026")
    for hidden in ("4711", "3000", "Konto", "Arztpraxis", "Kundin", "Taxi"):
        assert hidden not in json.dumps(result)


def test_months_and_pages(client, db_session):
    tokens = connect(client, db_session, extra=("payments",))
    assert payees(call(client, tokens, TOOL, year=2026, month=3)) == ["Kiosk"]
    assert payees(call(client, tokens, TOOL, year=2025)) == ["Vorjahr"]
    first = call(client, tokens, TOOL, year=2026, limit=1)
    assert (payees(first), first["next_offset"]) == (["Laden ohne Beleg"], 1)
    second = call(client, tokens, TOOL, year=2026, limit=1, offset=1)
    assert (payees(second), second["next_offset"]) == (["Kiosk"], None)


@pytest.mark.parametrize(("user", "own"), [(MEMBER, "Laden des Mitglieds"), (STRANGER, "Laden des Fremden")])
def test_others_see_only_their_own_payments(client, db_session, user, own):
    """MEMBER shares a Tribe with OWNER, STRANGER belongs to another one."""
    tokens = connect(client, db_session, user=user, extra=("payments",))
    assert payees(call(client, tokens, TOOL, year=2026)) == [own]


# -- API tokens ----------------------------------------------------------------


def test_api_token_needs_the_scope(client, db_session):
    without = api_token(db_session, "read", "read_fulltext", "tax:read", "profile:read")
    assert client.get(MISSING, headers=without).status_code == 403
    allowed = api_token(db_session, "payments:read")
    assert payees(client.get(MISSING, headers=allowed).json()) == ["Laden ohne Beleg", "Kiosk"]
    # Nothing else about payments opens, and nothing can be changed.
    assert client.get("/api/payments/2026", headers=allowed).status_code == 403
    assert client.post("/api/payments/match", headers=allowed).status_code == 403
    row = db_session.query(BankLine).filter_by(counterparty="Taxi Blitz").one()
    assert client.post(f"/api/payments/lines/{row.id}/accept", headers=allowed).status_code == 403


@pytest.mark.parametrize(("user", "own"), [(MEMBER, "Laden des Mitglieds"), (STRANGER, "Laden des Fremden")])
def test_api_token_of_somebody_else(client, db_session, user, own):
    headers = api_token(db_session, "payments:read", owner=user)
    assert payees(client.get(MISSING, headers=headers).json()) == [own]


def test_api_needs_a_sign_in(client):
    assert client.get(MISSING).status_code in (302, 401)
