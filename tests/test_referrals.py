"""Recommend DocuElevate: who counts as recommended, when the free month comes, and that it comes once."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

import pytest
import stripe

from app.api.billing import _handle_stripe_event
from app.config import settings
from app.models import (
    Referral,
    ReferralCode,
    SubscriptionPlan,
    Tenant,
    Tribe,
    TribeMembership,
    TribeSubscription,
    UserProfile,
)
from app.services import referrals
from app.utils.tribe_scope import personal_tribe_id
from tests.test_trial_signup import GERMAN, MIA, _confirmed, _sign_up, hosted  # noqa: F401 - fixtures
from tests.test_tribe_invite_page import _google_sign_in, session, tribe  # noqa: F401 - fixtures

pytestmark = pytest.mark.integration

NOW = datetime(2027, 1, 31, 8, 0, tzinfo=timezone.utc)
DUE = NOW + timedelta(days=referrals.HOLD_DAYS)
PERIOD_END = datetime(2027, 2, 28, 9, 0, tzinfo=timezone.utc)
ANNA = "anna@example.org"


@pytest.fixture
def program(hosted, db_session, monkeypatch):  # noqa: F811
    """The programme is on, and anna with the paid Tribe "fam" has a link."""
    monkeypatch.setattr(settings, "referral_program_enabled", True)
    monkeypatch.setattr(settings, "stripe_secret_key", "sk_test_x")
    if db_session.get(Tenant, "default") is None:
        db_session.add(Tenant(id="default", name="Default"))
        db_session.flush()
    db_session.add(Tribe(id="fam", tenant_id="default", name="Muster"))
    db_session.add(UserProfile(user_id=ANNA, preferred_language="de"))
    db_session.add(ReferralCode(owner_id=ANNA, code="annacode"))
    db_session.flush()
    db_session.add(TribeMembership(tenant_id="default", tribe_id="fam", user_id=ANNA, role="admin"))
    db_session.add(
        TribeSubscription(
            tribe_id="fam", plan_id="family", status="active", contact_id=ANNA, stripe_subscription_id="sub_anna"
        )
    )
    db_session.commit()
    return hosted


def _subscription(**values) -> stripe.Subscription:
    """A real object of the Stripe library, so reading its fields is tested as well."""
    item = {"id": "si_1", "object": "subscription_item", "current_period_end": int(PERIOD_END.timestamp())}
    data = {
        "id": "sub_anna",
        "object": "subscription",
        "status": "active",
        "cancel_at": None,
        "cancel_at_period_end": False,
        "metadata": {},
        "items": {"object": "list", "data": [item]},
    }
    return stripe.Subscription.construct_from({**data, **values}, "sk_test_x")


@pytest.fixture
def provider(program, monkeypatch) -> MagicMock:
    """A Stripe client whose subscription changes when it is updated."""
    fake = MagicMock()
    fake.subscriptions.retrieve.return_value = _subscription()
    monkeypatch.setattr("app.api.billing._get_stripe", lambda: fake)
    return fake


def _join(client, email: str = MIA) -> None:
    client.get("/r/annacode", follow_redirects=False)
    _confirmed(client, email)


def _pay(db, who: str = MIA, amount: int = 299, tribe_id: str | None = None) -> Referral | None:
    """The person has a paid plan, and Stripe reports an invoice."""
    package = db.get(TribeSubscription, tribe_id or personal_tribe_id(who))
    package.status, package.stripe_customer_id, package.stripe_subscription_id = "active", "cus_mia", "sub_mia"
    db.commit()
    invoice = {"customer": "cus_mia", "amount_paid": amount}
    _handle_stripe_event(db, {"type": "invoice.paid", "data": {"object": invoice}})
    db.expire_all()
    row = db.query(Referral).one_or_none()
    if row is not None and row.paid_at is not None:
        row.paid_at = NOW
        db.commit()
    return row


def _state(db) -> str:
    db.expire_all()
    return db.query(Referral).one().state


# ── The link and the new account ──


@pytest.mark.parametrize("interface", ["off", "default_new"])
def test_link_leads_to_the_sign_up_and_says_who_benefits(program, db_session, monkeypatch, interface):
    monkeypatch.setattr(settings, "ui_interface_mode", interface)
    assert "persönliche Empfehlung" not in program.get("/signup", headers=GERMAN).text
    answer = program.get("/r/annacode", follow_redirects=False)
    assert (answer.status_code, answer.headers["location"]) == (303, "/signup")
    page = program.get("/signup", headers=GERMAN).text
    assert "persönliche Empfehlung" in page and ANNA not in page


def test_account_through_the_link_is_noted_once(program, db_session):
    _join(program)
    row = db_session.query(Referral).one()
    assert (row.owner_id, row.referred_id, row.state) == (ANNA, MIA, "joined")


def test_google_account_through_the_link_is_noted(program, db_session, session):  # noqa: F811
    program.get("/r/annacode", follow_redirects=False)
    _google_sign_in(db_session, session, "google-7", MIA)
    assert (row := db_session.query(Referral).one()) and (row.owner_id, row.referred_id) == (ANNA, "google-7")
    _google_sign_in(db_session, session, "google-7", MIA)
    assert db_session.query(Referral).count() == 1


@pytest.mark.parametrize("code", ["wrong", "x" * 200])
def test_wrong_code_looks_the_same_and_notes_nothing(program, db_session, code):
    answer = program.get(f"/r/{code}", follow_redirects=False)
    assert (answer.status_code, answer.headers["location"]) == (303, "/signup")
    _confirmed(program)
    assert db_session.query(Referral).count() == 0


def test_second_address_of_the_same_mailbox_does_not_count(program, db_session):
    program.get("/r/annacode", follow_redirects=False)
    assert _sign_up(program, "anna+two@example.org", username="anna2")[0].status_code == 201
    assert db_session.query(Referral).count() == 0


def test_link_is_no_invitation_code(program, monkeypatch):
    monkeypatch.setattr(settings, "signup_invite_codes", "winter")
    program.get("/r/annacode", follow_redirects=False)
    assert _sign_up(program)[0].status_code == 403


@pytest.mark.parametrize("name", ["referral_program_enabled", "tribe_billing_enabled"])
def test_switched_off_there_is_no_page_and_no_link(program, db_session, session, monkeypatch, name):  # noqa: F811
    monkeypatch.setattr(settings, name, False)
    session["user"] = {"sub": ANNA, "email": ANNA}
    assert program.get("/account/recommend").status_code == 404
    session.pop("user")
    program.get("/r/annacode", follow_redirects=False)
    assert referrals.SESSION_KEY not in session


# ── The first payment ──


def test_trial_invoice_over_nothing_does_not_count(program, db_session):
    _join(program)
    assert _pay(db_session, amount=0).state == "joined"
    assert _pay(db_session).state == "paid"


def test_plan_for_a_tribe_of_the_same_people_does_not_count(program, db_session):
    _join(program)
    db_session.add(TribeMembership(tenant_id="default", tribe_id=personal_tribe_id(MIA), user_id=ANNA, role="member"))
    assert _pay(db_session).state == "void"


def test_tribe_that_existed_before_does_not_count(program, db_session):
    _join(program)
    package = db_session.get(TribeSubscription, personal_tribe_id(MIA))
    package.created_at = datetime.now(timezone.utc) - timedelta(days=40)
    assert _pay(db_session).state == "void"


# ── What the new person gets ──


def _trial_days(db, who: str) -> int:
    db.expire_all()
    package = db.get(TribeSubscription, personal_tribe_id(who))
    return round((package.trial_ends_at - package.period_start) / timedelta(days=1))


def test_trial_through_the_link_lasts_45_days(program, db_session, session):  # noqa: F811
    _confirmed(program, "ben@example.com")
    assert _trial_days(db_session, "ben@example.com") == 30
    _join(program)
    assert _trial_days(db_session, MIA) == 45
    program.get("/r/annacode", follow_redirects=False)
    assert "45 Tage kostenlos" in program.get("/signup", headers=GERMAN).text
    _google_sign_in(db_session, session, "google-7", "lea@example.com")
    assert _trial_days(db_session, "google-7") == 45


def test_longer_trial_of_a_plan_stays(program, db_session):
    db_session.query(SubscriptionPlan).filter_by(plan_id="solo").update({"trial_days": 60})
    db_session.commit()
    _join(program)
    assert _trial_days(db_session, MIA) == 60


@pytest.fixture
def checkout(program, db_session, provider, session):  # noqa: F811
    """Return what a yearly or monthly checkout of a person sends to Stripe."""
    prices = {"stripe_price_id_monthly": "price_m", "stripe_price_id_yearly": "price_y"}
    db_session.query(SubscriptionPlan).filter_by(plan_id="solo").update(prices)
    db_session.commit()
    provider.customers.create.return_value = MagicMock(id="cus_new")
    provider.checkout.sessions.create.return_value = MagicMock(id="cs_1", url="https://checkout.example")

    def send(cycle: str, who: str = MIA) -> dict:
        session["user"] = {"sub": who, "email": who}
        answer = program.post("/api/billing/create-checkout-session", json={"plan_id": "solo", "billing_cycle": cycle})
        assert answer.status_code == 200, answer.text
        return provider.checkout.sessions.create.call_args.kwargs["params"]

    return send


def test_first_yearly_payment_costs_eleven_months(program, db_session, provider, checkout):
    _join(program)
    missing = stripe.InvalidRequestError("No such coupon", "id", code="resource_missing")
    provider.coupons.retrieve.side_effect = missing
    params = checkout("yearly")
    coupon = provider.coupons.create.call_args.kwargs["params"]
    assert params["discounts"] == [{"coupon": coupon["id"]}] and "allow_promotion_codes" not in params
    # "once" would be used up by the invoice over 0 of the trial; 12 months could reach the renewal.
    assert (coupon["percent_off"], coupon["duration"], coupon["duration_in_months"]) == (8.34, "repeating", 11)
    assert "trial_end" in params["subscription_data"]
    page = program.get("/account/plan", headers=GERMAN).text
    assert "26.58" in page and "29.00" not in page and "12 Monate zum Preis von 11" in page

    provider.coupons.retrieve.side_effect = None
    checkout("yearly")
    provider.coupons.create.assert_called_once()


def test_monthly_payment_has_no_discount(program, checkout):
    _join(program)
    params = checkout("monthly")
    assert "discounts" not in params and params["allow_promotion_codes"] is True


def test_no_discount_without_a_recommendation_or_after_the_first_payment(program, db_session, checkout):
    _confirmed(program, "ben@example.com")
    assert "discounts" not in checkout("yearly", "ben@example.com")
    assert "29.00" in program.get("/account/plan").text
    _join(program)
    _pay(db_session)
    package = db_session.get(TribeSubscription, personal_tribe_id(MIA))
    package.status, package.stripe_subscription_id = "ended", None
    db_session.commit()
    assert "discounts" not in checkout("yearly")


def test_no_discount_for_a_tribe_of_the_person_who_recommended(program, db_session):
    _join(program)
    package = db_session.get(TribeSubscription, personal_tribe_id(MIA))
    assert referrals.yearly_discount(db_session, package)
    db_session.add(TribeMembership(tenant_id="default", tribe_id=personal_tribe_id(MIA), user_id=ANNA, role="member"))
    db_session.commit()
    assert not referrals.yearly_discount(db_session, package)


def test_promise_stays_after_the_programme_is_closed(program, checkout, monkeypatch):
    _join(program)
    monkeypatch.setattr(settings, "referral_program_enabled", False)
    assert "discounts" in checkout("yearly")


@pytest.mark.parametrize("price", [29, 59, 99, 28.99, 57.99, 76.99])
def test_first_year_never_costs_more_than_eleven_months(price):
    assert 0 <= price * 11 / 12 - referrals.first_year_price(price) + 0.005 < 0.02


# ── The free month ──


def test_paying_referrer_pays_a_month_later(program, db_session, provider):
    _join(program)
    _pay(db_session)
    assert referrals.give_months(db_session, DUE - timedelta(hours=1)) == {"given": 0, "void": 0, "waiting": 0}
    with patch("app.utils.user_notification.create_in_app_notification") as note:
        assert referrals.give_months(db_session, DUE)["given"] == 1
        assert referrals.give_months(db_session, DUE + timedelta(days=1))["given"] == 0
    provider.subscriptions.update.assert_called_once()
    assert provider.subscriptions.update.call_args.args == ("sub_anna",)
    params = provider.subscriptions.update.call_args.kwargs["params"]
    assert params["trial_end"] == int(datetime(2027, 3, 28, 9, 0, tzinfo=timezone.utc).timestamp())
    assert params["proration_behavior"] == "none"
    note.assert_called_once()
    assert (note.call_args.kwargs["owner_id"], note.call_args.kwargs["title"]) == (ANNA, "Du hast einen Monat gratis")
    assert MIA not in str(note.call_args)


def test_crash_after_stripe_gives_no_second_month(program, db_session, provider):
    _join(program)
    row = _pay(db_session)
    provider.subscriptions.retrieve.return_value = _subscription(metadata={"docuelevate_referral": str(row.id)})
    assert referrals.give_months(db_session, DUE)["given"] == 1
    provider.subscriptions.update.assert_not_called()


@pytest.mark.parametrize("values", [{"status": "past_due"}, {"cancel_at_period_end": True}, {"cancel_at": 1893456000}])
def test_month_waits_while_the_plan_of_the_referrer_cannot_take_it(program, db_session, provider, values):
    _join(program)
    _pay(db_session)
    provider.subscriptions.retrieve.return_value = _subscription(**values)
    assert referrals.give_months(db_session, DUE)["waiting"] == 1
    # The new customer leaves in the meantime: the month was earned already.
    db_session.get(TribeSubscription, personal_tribe_id(MIA)).status = "ended"
    db_session.commit()
    provider.subscriptions.retrieve.return_value = _subscription()
    assert referrals.give_months(db_session, DUE + timedelta(days=9))["given"] == 1


def test_stripe_failure_is_tried_again(program, db_session, provider):
    _join(program)
    _pay(db_session)
    provider.subscriptions.update.side_effect = stripe.APIConnectionError("down")
    assert referrals.give_months(db_session, DUE)["waiting"] == 1
    assert _state(db_session) == "paid"
    provider.subscriptions.update.side_effect = None
    assert referrals.give_months(db_session, DUE + timedelta(days=1))["given"] == 1


def test_trial_of_the_referrer_lasts_a_month_longer(program, db_session, provider):
    package = db_session.get(TribeSubscription, "fam")
    package.status, package.stripe_subscription_id, package.reminder_stage = "trial", None, 2
    package.trial_ends_at = DUE + timedelta(days=1)  # 15 February
    _join(program)
    _pay(db_session)
    assert referrals.give_months(db_session, DUE)["given"] == 1
    db_session.expire_all()
    package = db_session.get(TribeSubscription, "fam")
    assert package.trial_ends_at.replace(tzinfo=timezone.utc) == datetime(2027, 3, 15, 8, 0, tzinfo=timezone.utc)
    assert package.reminder_stage == 0
    provider.subscriptions.update.assert_not_called()


def test_no_month_when_the_new_customer_left(program, db_session, provider):
    _join(program)
    _pay(db_session)
    db_session.get(TribeSubscription, personal_tribe_id(MIA)).status = "ended"
    db_session.commit()
    assert referrals.give_months(db_session, DUE)["void"] == 1
    provider.subscriptions.update.assert_not_called()


def test_free_of_charge_and_the_yearly_limit_wait(program, db_session, provider):
    _join(program)
    _pay(db_session)
    package = db_session.get(TribeSubscription, "fam")
    package.free_of_charge = True
    db_session.commit()
    assert referrals.give_months(db_session, DUE)["waiting"] == 1
    package.free_of_charge = False
    for _ in range(referrals.MAX_PER_YEAR):
        db_session.add(Referral(owner_id=ANNA, state="rewarded", rewarded_at=DUE - timedelta(days=300)))
    db_session.commit()
    assert referrals.give_months(db_session, DUE)["waiting"] == 1
    assert referrals.give_months(db_session, DUE + timedelta(days=66))["given"] == 1


def test_month_that_was_earned_comes_after_the_programme_is_closed(program, db_session, provider, monkeypatch):
    _join(program)
    _pay(db_session)
    monkeypatch.setattr(settings, "referral_program_enabled", False)
    assert referrals.give_months(db_session, DUE)["given"] == 1


# ── The page and deletion ──


def test_page_shows_only_the_own_recommendations_and_no_names(program, db_session, session):  # noqa: F811
    _join(program)
    session.clear()
    session["user"] = {"sub": ANNA, "email": ANNA}
    page = program.get("/account/recommend", headers=GERMAN)
    assert page.status_code == 200
    assert "https://app.example.com/r/annacode" in page.text
    assert "Noch kein bezahlter Tarif" in page.text and MIA not in page.text
    assert "/account/recommend" in program.get("/account/plan", headers=GERMAN).text

    session["user"] = {"sub": "ben", "email": "ben@example.com"}
    other = program.get("/account/recommend", headers=GERMAN).text
    assert "annacode" not in other and "Bisher hat niemand" in other
    code = db_session.query(ReferralCode.code).filter(ReferralCode.owner_id == "ben").scalar()
    assert f"/r/{code}" in other and code in program.get("/account/recommend").text


def test_page_needs_a_sign_in(program, session):  # noqa: F811
    session.clear()
    page = program.get("/account/recommend", follow_redirects=False)
    assert page.status_code != 200 and "/r/" not in page.text


def test_deleted_people_are_forgotten(program, db_session):
    _join(program)
    referrals.forget_person(db_session, MIA)
    db_session.commit()
    assert db_session.query(Referral).one().referred_id is None


def test_a_month_later_stays_within_the_month():
    assert referrals._month_later(datetime(2027, 1, 31)) == datetime(2027, 2, 28)
    assert referrals._month_later(datetime(2027, 12, 5)) == datetime(2028, 1, 5)
