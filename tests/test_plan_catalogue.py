"""The plan catalogue per Tribe in EUR (#1502): seeding, former plans and the public plans API."""

import pytest
from sqlalchemy.orm import Session

from app.models import SubscriptionPlan, UserProfile
from app.utils.subscription import LEGACY_TIER_DEFAULTS, TIER_DEFAULTS, get_all_tiers, get_tier, seed_default_plans


def _legacy_plan(plan_id: str) -> SubscriptionPlan:
    tier = LEGACY_TIER_DEFAULTS[plan_id]
    return SubscriptionPlan(
        plan_id=plan_id,
        name=tier["name"],
        price_monthly=tier["price_monthly"],
        price_yearly=tier["price_yearly"],
        currency="USD",
        monthly_upload_limit=tier["monthly_upload_limit"],
        is_active=True,
    )


def test_fresh_database_has_exactly_three_active_plans(db_session: Session) -> None:
    assert seed_default_plans(db_session) == 3
    active = db_session.query(SubscriptionPlan).filter(SubscriptionPlan.is_active.is_(True)).all()
    assert sorted(p.plan_id for p in active) == ["family", "friends", "solo"]
    assert [t["id"] for t in get_all_tiers(db_session)] == ["solo", "family", "friends"]
    family = get_tier("family", db_session)
    assert (family["max_seats"], family["currency"], family["trial_days"]) == (5, "EUR", 30)
    # A second start changes nothing.
    assert seed_default_plans(db_session) == 0


def test_existing_accounts_keep_their_former_plan(db_session: Session) -> None:
    for plan_id in ("free", "starter", "professional", "business"):
        db_session.add(_legacy_plan(plan_id) if plan_id != "free" else SubscriptionPlan(plan_id="free", name="Free"))
    db_session.add_all(
        [
            UserProfile(user_id="old-starter", subscription_tier="starter"),
            UserProfile(user_id="no-plan", subscription_tier="free"),
        ]
    )
    db_session.commit()
    seed_default_plans(db_session)
    state = {p.plan_id: p.is_active for p in db_session.query(SubscriptionPlan).all()}
    assert state["starter"] and state["free"], "plans that accounts still use stay active"
    assert not state["professional"] and not state["business"], "unused former plans are retired"
    assert state["solo"] and state["family"] and state["friends"]
    # Nobody loses their plan and the pricing page lists only the three new plans.
    assert get_tier("starter", db_session)["monthly_upload_limit"] == 50
    assert [t["id"] for t in get_all_tiers(db_session)] == ["solo", "family", "friends"]


def test_operator_edits_survive_seeding(db_session: Session) -> None:
    edited = SubscriptionPlan(plan_id="solo", name="Mein Solo", price_monthly=3.5, monthly_upload_limit=99)
    db_session.add(edited)
    db_session.commit()
    seed_default_plans(db_session)
    solo = db_session.query(SubscriptionPlan).filter_by(plan_id="solo").one()
    assert (solo.name, solo.price_monthly, solo.monthly_upload_limit) == ("Mein Solo", 3.5, 99)


def test_internal_free_plan_is_unchanged_and_unlisted() -> None:
    free = TIER_DEFAULTS["free"]
    assert free["lifetime_file_limit"] == 50 and free["price_monthly"] == 0
    assert "free" not in [t["id"] for t in get_all_tiers()]


@pytest.mark.integration
def test_plans_api_returns_seats_and_currency(client, db_session: Session) -> None:
    seed_default_plans(db_session)
    plans = client.get("/api/plans/").json()["plans"]
    assert [(p["plan_id"], p["max_seats"], p["currency"]) for p in plans] == [
        ("solo", 1, "EUR"),
        ("family", 5, "EUR"),
        ("friends", 10, "EUR"),
    ]
