"""Packages per Tribe (#1503): one shared count, seats, who may pay, and nothing changes while it is off."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session, sessionmaker

from app.api.billing import _handle_stripe_event
from app.config import settings
from app.models import (
    FileRecord,
    InAppNotification,
    IntegrationDirection,
    SubscriptionPlan,
    Tenant,
    Tribe,
    TribeInvitation,
    TribeMembership,
    TribeSubscription,
    UserIntegration,
    UserProfile,
)
from app.utils import tribe_subscriptions as packages
from app.utils.subscription import (
    QuotaExceeded,
    check_upload_allowed,
    get_effective_plan,
    get_user_tier_id,
    seed_default_plans,
)
from app.utils.tribe_inbox import document_scope
from app.utils.tribe_scope import ensure_personal_scope, personal_tribe_id

NOW = datetime.now(timezone.utc)


@pytest.fixture
def on(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "multi_user_enabled", True)
    monkeypatch.setattr(settings, "tribe_billing_enabled", True)
    monkeypatch.setattr(settings, "fair_use_months", 3)


@pytest.fixture
def tribes(db_session: Session, on: None) -> Session:
    """Tribe "fam" (admin anna, member ben) with the family plan; Tribe "other" (admin carl) without one."""
    seed_default_plans(db_session)
    db_session.add(Tenant(id="default", name="Default"))
    db_session.flush()
    for tribe_id, people in (("fam", ("anna", "ben")), ("other", ("carl",))):
        db_session.add(Tribe(id=tribe_id, tenant_id="default", name=tribe_id.title()))
        db_session.flush()
        for index, user in enumerate(people):
            db_session.add(UserProfile(user_id=user))
            role = "member" if index else "admin"
            db_session.add(TribeMembership(tenant_id="default", tribe_id=tribe_id, user_id=user, role=role))
    db_session.add(TribeSubscription(tribe_id="fam", plan_id="family", status="active"))
    db_session.commit()
    return db_session


def _files(db: Session, owner: str, count: int, months_ago: int = 0, **values: Any) -> None:
    created = NOW - timedelta(days=30 * months_ago + 5)
    values = {"billing_tribe_id": "fam", **values}
    for index in range(count):
        name = f"{owner}-{months_ago}-{index}-{len(values)}"
        db.add(
            FileRecord(
                owner_id=owner,
                filehash=name,
                original_filename=f"{name}.pdf",
                local_filename=f"/tmp/{name}.pdf",
                file_size=1,
                created_at=created,
                **values,
            )
        )
    db.commit()


def _login(monkeypatch: pytest.MonkeyPatch, user: str) -> None:
    monkeypatch.setattr("app.auth.get_current_user", lambda request: {"sub": user, "preferred_username": user})


def _use(db: Session) -> packages.FairUse:
    subscription = packages.get_subscription(db, "fam")
    assert subscription is not None
    return packages.fair_use(db, subscription)


# ---------------------------------------------------------------------------
# Off, or no package: as before
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("name", ["tribe_billing_enabled", "multi_user_enabled"])
def test_switched_off_the_plan_of_the_account_counts(tribes: Session, monkeypatch: pytest.MonkeyPatch, name: str):
    monkeypatch.setattr(settings, name, False)
    assert get_user_tier_id(tribes, "anna") == "free"
    assert document_scope(tribes, "anna", None)["billing_tribe_id"] is None
    assert packages.free_seat_missing(tribes, "fam", "x@example.com") is None
    assert packages.start_solo(tribes, "new") is None
    assert packages.send_fair_use_notes(tribes) == 0


def test_without_a_package_the_plan_of_the_account_counts(tribes: Session):
    tribes.query(UserProfile).filter_by(user_id="carl").update({"subscription_tier": "business"})
    assert get_user_tier_id(tribes, "carl") == "business"
    assert get_user_tier_id(tribes, "nobody") == "free"
    assert document_scope(tribes, "carl", None)["billing_tribe_id"] is None


# ---------------------------------------------------------------------------
# One count for the Tribe
# ---------------------------------------------------------------------------


def test_two_members_share_one_count(tribes: Session):
    _files(tribes, "anna", 3)
    _files(tribes, "ben", 4)
    _files(tribes, "ben", 1, is_duplicate=True)
    assert _use(tribes).months == (7, 0, 0)
    assert get_effective_plan(tribes, "ben")["id"] == "family"
    assert document_scope(tribes, "ben", None)["billing_tribe_id"] == "fam"


def test_accounts_without_limit_do_not_use_up_the_package(tribes: Session):
    tribes.query(UserProfile).filter_by(user_id="anna").update({"allow_overage": True})
    _files(tribes, "anna", 5)
    _files(tribes, "ben", 2)
    assert _use(tribes).months[0] == 2


@pytest.mark.parametrize(
    ("months", "note", "paused"),
    [
        ((5000, 0, 0), False, False),  # one drawer full of old paper
        ((5000, 199, 199), False, False),
        ((201, 201, 190), False, False),  # average below 200
        ((210, 210, 200), True, False),
        ((300, 300, 300), True, True),
    ],
)
def test_a_single_burst_never_counts(months: tuple[int, ...], note: bool, paused: bool):
    use = packages.FairUse(limit=200, months=months)
    assert (use.above_limit, use.paused) == (note, paused)


def test_no_limit_is_never_above():
    assert not packages.FairUse(limit=0, months=(900, 900, 900)).above_limit


def test_paused_uploads_say_why_in_the_language_of_the_person(tribes: Session):
    tribes.query(SubscriptionPlan).filter_by(plan_id="family").update({"monthly_upload_limit": 2})
    tribes.query(UserProfile).filter_by(user_id="ben").update({"preferred_language": "de"})
    for month in range(3):
        _files(tribes, "anna", 3, month)
    with pytest.raises(QuotaExceeded, match="Neue Dokumente warten") as error:
        check_upload_allowed(tribes, "ben", "family")
    assert error.value.limit_type == "tribe_fair_use"
    tribes.query(UserProfile).filter_by(user_id="ben").update({"allow_overage": True})
    check_upload_allowed(tribes, "ben", "family")


def test_ended_package_takes_no_new_documents_unless_free_of_charge(tribes: Session):
    row = packages.get_subscription(tribes, "fam")
    row.status = "ended"
    with pytest.raises(QuotaExceeded, match="no active plan"):
        check_upload_allowed(tribes, "ben", "family")
    row.free_of_charge = True
    check_upload_allowed(tribes, "ben", "family")


def test_admins_get_one_note_until_the_count_is_down_again(tribes: Session):
    tribes.query(SubscriptionPlan).filter_by(plan_id="family").update({"monthly_upload_limit": 2})
    for month in range(3):
        _files(tribes, "ben", 3, month)
    with patch("app.utils.user_notification.create_in_app_notification") as note:
        assert packages.send_fair_use_notes(tribes) == 1
        assert packages.send_fair_use_notes(tribes) == 0
    assert [call.kwargs["owner_id"] for call in note.call_args_list] == ["anna"]
    assert "Fam" in note.call_args.kwargs["title"]
    tribes.query(FileRecord).delete()
    packages.send_fair_use_notes(tribes)
    assert packages.get_subscription(tribes, "fam").fair_use_noticed_at is None
    assert tribes.query(InAppNotification).count() == 0


# ---------------------------------------------------------------------------
# Several Tribes
# ---------------------------------------------------------------------------


def _second_package(db: Session, plan_id: str = "friends", status: str = "active") -> None:
    db.add(TribeMembership(tenant_id="default", tribe_id="other", user_id="ben", role="member"))
    db.add(TribeSubscription(tribe_id="other", plan_id=plan_id, status=status))
    db.commit()


def test_larger_package_counts_until_the_person_chooses(tribes: Session):
    _second_package(tribes)
    assert packages.billing_tribe_id(tribes, "ben") == "other"
    tribes.query(UserProfile).filter_by(user_id="ben").update({"active_tribe_id": "fam"})
    assert packages.billing_tribe_id(tribes, "ben") == "fam"
    tribes.query(TribeMembership).filter_by(user_id="ben", tribe_id="fam").delete()
    assert packages.billing_tribe_id(tribes, "ben") == "other"


def test_running_package_beats_a_larger_one_that_ended(tribes: Session):
    _second_package(tribes, status="ended")
    assert packages.billing_tribe_id(tribes, "ben") == "fam"


def test_document_of_a_tribe_source_counts_for_that_tribe(tribes: Session):
    tribes.add(TribeMembership(tenant_id="default", tribe_id="other", user_id="anna", role="admin"))
    tribes.add(TribeSubscription(tribe_id="other", plan_id="friends", status="active"))
    source = UserIntegration(
        owner_id="anna",
        direction=IntegrationDirection.SOURCE,
        integration_type="IMAP",
        name="Scanner",
        config='{"source_type": "tribe", "tribe_id": "fam"}',
    )
    tribes.add(source)
    tribes.commit()
    with patch("app.utils.tribe_inbox.tribe_of_source", return_value=tribes.get(Tribe, "fam")):
        assert packages.billing_tribe_id(tribes, "anna", source.id) == "fam"
    assert packages.billing_tribe_id(tribes, "anna") == "other"


# ---------------------------------------------------------------------------
# Solo Tribe
# ---------------------------------------------------------------------------


def test_new_account_starts_solo_and_takes_the_trial_into_its_own_tribe(tribes: Session):
    first = packages.start_solo(tribes, "dora")
    assert (first.plan_id, first.status, first.tribe_id) == ("solo", "trial", personal_tribe_id("dora"))
    assert packages.start_solo(tribes, "dora") is first
    ends = first.trial_ends_at
    _files(tribes, "dora", 2, billing_tribe_id=first.tribe_id)

    tribes.add(Tribe(id="dora-tribe", tenant_id="default", name="Dora"))
    tribes.add(TribeMembership(tenant_id="default", tribe_id="dora-tribe", user_id="dora", role="admin"))
    tribes.flush()
    packages.move_solo_package(tribes, "dora", "dora-tribe")
    tribes.commit()
    moved = packages.get_subscription(tribes, "dora-tribe")
    assert (moved.plan_id, moved.status) == ("family", "trial")
    assert moved.trial_ends_at.replace(tzinfo=None) == ends.replace(tzinfo=None)
    assert packages.get_subscription(tribes, personal_tribe_id("dora")) is None
    assert packages.fair_use(tribes, moved).months[0] == 2


def test_sign_up_creates_the_solo_package(tribes: Session):
    from app.auth import _ensure_user_profile

    _ensure_user_profile(tribes, {"sub": "emil", "email": "emil@example.com"})
    assert get_user_tier_id(tribes, "emil") == "solo"


def test_sign_up_survives_a_broken_package(tribes: Session):
    from app.auth import _ensure_user_profile

    with patch("app.utils.tribe_subscriptions.start_solo", side_effect=RuntimeError("boom")):
        _ensure_user_profile(tribes, {"sub": "emil", "email": "emil@example.com"})
    assert tribes.query(UserProfile).filter_by(user_id="emil").count() == 1


def test_onboarding_plan_step_changes_the_tribe_not_the_account(
    client: TestClient, tribes: Session, monkeypatch: pytest.MonkeyPatch
):
    tribes.query(TribeSubscription).update({"status": "trial"})
    tribes.commit()
    body = {"subscription_tier": "friends", "billing_cycle": "yearly"}
    _login(monkeypatch, "ben")
    assert client.post("/api/onboarding/plan", json=body).status_code == 200
    assert packages.get_subscription(tribes, "fam").plan_id == "family"
    _login(monkeypatch, "anna")
    assert client.post("/api/onboarding/plan", json=body).status_code == 200
    tribes.expire_all()
    row = packages.get_subscription(tribes, "fam")
    assert (row.plan_id, row.billing_cycle) == ("friends", "yearly")
    assert tribes.query(UserProfile).filter_by(user_id="anna").one().subscription_tier in (None, "free")


# ---------------------------------------------------------------------------
# Seats
# ---------------------------------------------------------------------------


def test_family_refuses_the_sixth_person(client: TestClient, tribes: Session, monkeypatch: pytest.MonkeyPatch):
    _login(monkeypatch, "anna")
    for number in (3, 4, 5):
        sent = client.post("/api/tribes/fam/invitations", json={"invitee_id": f"p{number}@example.com"})
        assert sent.status_code == 201
    refused = client.post("/api/tribes/fam/invitations", json={"invitee_id": "p6@example.com"})
    assert refused.status_code == 409
    assert "5" in refused.json()["detail"]
    # A new link for somebody already invited needs no further seat.
    assert client.post("/api/tribes/fam/invitations", json={"invitee_id": "p5@example.com"}).status_code == 201
    # An invitation that ran out frees its seat.
    tribes.query(TribeInvitation).filter_by(invitee_id="p4@example.com").update({"expires_at": NOW - timedelta(days=1)})
    tribes.commit()
    assert client.post("/api/tribes/fam/invitations", json={"invitee_id": "p6@example.com"}).status_code == 201


# ---------------------------------------------------------------------------
# API: who may see and change what
# ---------------------------------------------------------------------------


def test_plan_is_for_members_and_changes_are_for_admins(
    client: TestClient, tribes: Session, monkeypatch: pytest.MonkeyPatch
):
    tribes.query(TribeSubscription).update({"status": "trial"})
    tribes.commit()
    _login(monkeypatch, "carl")
    assert client.get("/api/tribes/fam/plan").status_code == 404
    assert client.put("/api/tribes/fam/plan", json={"plan_id": "friends"}).status_code == 404
    assert client.put("/api/tribes/active", json={"tribe_id": "fam"}).status_code == 404
    _login(monkeypatch, "ben")
    shown = client.get("/api/tribes/fam/plan").json()
    assert (shown["plan_id"], shown["seats"], shown["can_manage"]) == ("family", {"used": 2, "max": 5}, False)
    assert not any("stripe" in key for key in shown)
    assert client.put("/api/tribes/fam/plan", json={"plan_id": "friends"}).status_code == 403
    _login(monkeypatch, "anna")
    assert client.put("/api/tribes/fam/plan", json={"plan_id": "friends"}).json()["plan_id"] == "friends"
    assert client.put("/api/tribes/fam/plan", json={"plan_id": "solo"}).status_code == 409  # two people, one seat
    assert client.put("/api/tribes/fam/plan", json={"plan_id": "business"}).status_code == 409  # not on offer


def test_paid_or_free_plan_is_not_changed_here(tribes: Session):
    row = packages.get_subscription(tribes, "fam")
    row.stripe_subscription_id = "sub_1"
    with pytest.raises(packages.PlanChangeError, match="error_paid"):
        packages.change_plan(tribes, row, "friends")
    row.free_of_charge = True
    with pytest.raises(packages.PlanChangeError, match="error_free_of_charge"):
        packages.change_plan(tribes, row, "friends")


def test_old_plan_change_is_refused_for_tribe_members(
    client: TestClient, tribes: Session, monkeypatch: pytest.MonkeyPatch
):
    _login(monkeypatch, "ben")
    with patch("app.api.subscriptions._get_owner_id", return_value="ben"):
        assert client.post("/api/subscriptions/change", json={"plan_id": "friends"}).status_code == 409


def test_working_tribe_is_remembered(client: TestClient, tribes: Session, monkeypatch: pytest.MonkeyPatch):
    _second_package(tribes)
    _login(monkeypatch, "ben")
    listed = client.get("/api/tribes/active").json()["tribes"]
    # Nothing chosen: all Tribes, and the larger package counts (see above).
    assert {t["tribe_id"] for t in listed} == {"fam", "other", personal_tribe_id("ben")}
    assert not any(t["active"] for t in listed)
    chosen = client.put("/api/tribes/active", json={"tribe_id": "fam"}).json()["tribes"]
    assert [t["tribe_id"] for t in chosen if t["active"]] == ["fam"]
    assert packages.billing_tribe_id(tribes, "ben") == "fam"
    with patch("app.views.base.SessionLocal", sessionmaker(bind=tribes.get_bind())):
        page = client.get("/account/plan")
    assert page.status_code == 200
    assert "data-working-tribe" in page.text
    assert "Family" in page.text


@pytest.mark.parametrize(("user", "buttons"), [("anna", True), ("ben", False)])
def test_plan_page(client: TestClient, tribes: Session, monkeypatch: pytest.MonkeyPatch, user: str, buttons: bool):
    tribes.query(TribeSubscription).update({"status": "trial", "trial_ends_at": NOW + timedelta(days=9)})
    tribes.commit()
    _login(monkeypatch, user)
    monkeypatch.setattr(settings, "stripe_secret_key", "sk_test_x")
    page = client.get("/account/plan")
    assert page.status_code == 200
    assert ('data-plan-action="pay"' in page.text) is buttons


# ---------------------------------------------------------------------------
# Operator
# ---------------------------------------------------------------------------


def test_operator_sets_plan_and_free_of_charge(tribes: Session):
    from fastapi import HTTPException

    from app.api.admin_tribes import TribePackageUpdate, list_shared_tribes, set_tribe_package

    request, admin = MagicMock(), {"is_admin": True, "preferred_username": "operator"}
    with patch("app.api.admin_tribes.get_current_owner_id", return_value="operator"):
        body = TribePackageUpdate(plan_id="family", free_of_charge=True)
        result = set_tribe_package(request, "other", body, admin, tribes)
        assert result["package"]["free_of_charge"] is True
        assert result["package"]["status"] == "active"
        assert result["package"]["trial_ends_at"] is None
        body = TribePackageUpdate(plan_id="solo")
        result = set_tribe_package(request, "other", body, admin, tribes)
        assert result["package"]["status"] == "trial"
        assert result["package"]["trial_ends_at"] is not None
        packages.get_subscription(tribes, "fam").stripe_subscription_id = "sub_1"
        with pytest.raises(HTTPException) as error:
            set_tribe_package(request, "fam", body, admin, tribes)
        assert error.value.status_code == 409
        assert list_shared_tribes(request, admin, tribes)["plans"] == ["solo", "family", "friends"]


def test_operator_route_is_for_the_operator(client: TestClient, tribes: Session, monkeypatch: pytest.MonkeyPatch):
    _login(monkeypatch, "anna")
    response = client.put("/api/admin/tribes/fam/package", json={"plan_id": "friends", "free_of_charge": True})
    assert response.status_code == 403
    assert packages.get_subscription(tribes, "fam").free_of_charge is False


# ---------------------------------------------------------------------------
# Stripe
# ---------------------------------------------------------------------------


@pytest.fixture
def stripe_client(tribes: Session, monkeypatch: pytest.MonkeyPatch) -> MagicMock:
    tribes.query(SubscriptionPlan).filter_by(plan_id="family").update(
        {"stripe_price_id_monthly": "price_fam", "stripe_price_id_yearly": "price_fam_year"}
    )
    tribes.query(SubscriptionPlan).filter_by(plan_id="friends").update({"stripe_price_id_monthly": "price_friends"})
    tribes.query(TribeSubscription).update({"status": "trial", "trial_ends_at": NOW + timedelta(days=9)})
    tribes.commit()
    fake = MagicMock()
    fake.customers.create.return_value = MagicMock(id="cus_fam")
    fake.checkout.sessions.create.return_value = MagicMock(id="cs_1", url="https://checkout.example")
    fake.billing_portal.sessions.create.return_value = MagicMock(url="https://portal.example")
    monkeypatch.setattr("app.api.billing._get_stripe", lambda: fake)
    return fake


def test_only_tribe_admins_open_checkout_and_portal(
    client: TestClient, tribes: Session, stripe_client: MagicMock, monkeypatch: pytest.MonkeyPatch
):
    checkout = {"plan_id": "family", "billing_cycle": "yearly", "tribe_id": "fam"}
    for user, expected in (("ben", 403), ("carl", 404)):
        _login(monkeypatch, user)
        assert client.post("/api/billing/create-checkout-session", json=checkout).status_code == expected
        assert client.post("/api/billing/create-portal-session", json={"tribe_id": "fam"}).status_code == expected
    _login(monkeypatch, "ben")
    # Leaving the Tribe out does not get a member around the check.
    assert client.post("/api/billing/create-checkout-session", json={"plan_id": "family"}).status_code == 403
    assert client.post("/api/billing/create-portal-session", json={}).status_code == 403
    stripe_client.checkout.sessions.create.assert_not_called()
    stripe_client.billing_portal.sessions.create.assert_not_called()

    _login(monkeypatch, "anna")
    assert client.post("/api/billing/create-checkout-session", json=checkout).status_code == 200
    params = stripe_client.checkout.sessions.create.call_args.kwargs["params"]
    assert params["metadata"]["docuelevate_tribe_id"] == "fam"
    assert params["metadata"]["billing_cycle"] == "yearly"
    assert params["subscription_data"]["metadata"]["docuelevate_tribe_id"] == "fam"
    assert params["subscription_data"]["trial_end"] == int((NOW + timedelta(days=9)).timestamp())
    assert "trial_period_days" not in params["subscription_data"]
    assert client.post("/api/billing/create-portal-session", json={}).status_code == 200


def test_no_second_payment_and_no_second_trial(
    client: TestClient, tribes: Session, stripe_client: MagicMock, monkeypatch: pytest.MonkeyPatch
):
    _login(monkeypatch, "anna")
    tribes.query(TribeSubscription).update({"trial_ends_at": NOW - timedelta(days=1)})
    tribes.commit()
    assert client.post("/api/billing/create-checkout-session", json={"plan_id": "family"}).status_code == 200
    sent = stripe_client.checkout.sessions.create.call_args.kwargs["params"]["subscription_data"]
    assert not {"trial_end", "trial_period_days"} & set(sent)
    tribes.query(TribeSubscription).update({"status": "active", "stripe_subscription_id": "sub_1"})
    tribes.commit()
    assert client.post("/api/billing/create-checkout-session", json={"plan_id": "family"}).status_code == 409


def _event(kind: str, **data: Any) -> dict[str, Any]:
    return {"type": kind, "data": {"object": data}}


def _changed(sub_id: str, price: str = "price_friends", **data: Any) -> dict[str, Any]:
    items = {"data": [{"price": {"id": price, "recurring": {"interval": "month"}}}]}
    return _event("customer.subscription.updated", id=sub_id, customer="cus_fam", items=items, **data)


def test_webhook_updates_the_tribe(tribes: Session, stripe_client: MagicMock):
    meta = {
        "docuelevate_tribe_id": "fam",
        "docuelevate_user_id": "anna",
        "plan_id": "family",
        "billing_cycle": "yearly",
    }
    _handle_stripe_event(
        tribes, _event("checkout.session.completed", subscription="sub_1", customer="cus_fam", metadata=meta)
    )
    row = packages.get_subscription(tribes, "fam")
    assert (row.status, row.plan_id, row.billing_cycle) == ("active", "family", "yearly")
    assert tribes.query(UserProfile).filter_by(user_id="anna").one().stripe_customer_id is None

    _handle_stripe_event(tribes, _changed("sub_1", status="active"))
    assert (row.plan_id, row.billing_cycle) == ("friends", "monthly")
    _handle_stripe_event(tribes, _changed("sub_1", status="past_due"))
    assert row.status == "active"

    # An older subscription of the same Tribe changes nothing.
    old = {"id": "sub_0", "customer": "cus_fam", "metadata": meta}
    _handle_stripe_event(tribes, _event("customer.subscription.deleted", **old))
    assert (row.status, row.stripe_subscription_id) == ("active", "sub_1")

    _handle_stripe_event(tribes, _changed("sub_1", status="unpaid"))
    assert (row.status, row.stripe_subscription_id) == ("ended", "sub_1")
    _handle_stripe_event(tribes, _changed("sub_1", status="active"))
    assert row.status == "active"
    _handle_stripe_event(tribes, _event("customer.subscription.deleted", id="sub_1", customer="cus_fam"))
    assert (row.status, row.stripe_subscription_id) == ("ended", None)


def test_abandoned_checkout_does_not_end_the_trial(tribes: Session, stripe_client: MagicMock):
    meta = {"docuelevate_tribe_id": "fam"}
    _handle_stripe_event(tribes, _changed("sub_7", metadata=meta, status="incomplete_expired"))
    _handle_stripe_event(tribes, _event("customer.subscription.deleted", id="sub_7", customer="c", metadata=meta))
    assert packages.get_subscription(tribes, "fam").status == "trial"


def test_webhook_creates_the_package_of_a_tribe_without_one(tribes: Session, stripe_client: MagicMock):
    meta = {"docuelevate_tribe_id": "other", "docuelevate_user_id": "carl"}
    _handle_stripe_event(tribes, _changed("sub_9", metadata=meta, status="incomplete"))
    assert packages.get_subscription(tribes, "other") is None
    _handle_stripe_event(tribes, _changed("sub_9", metadata=meta, status="trialing"))
    row = packages.get_subscription(tribes, "other")
    assert (row.plan_id, row.status, row.contact_id) == ("friends", "active", "carl")
    _handle_stripe_event(tribes, _changed("sub_8", metadata={"docuelevate_tribe_id": "gone"}, status="active"))
    assert tribes.query(TribeSubscription).count() == 2


def test_personal_scope_is_not_changed_by_the_package(tribes: Session):
    """The package never decides where a document is filed or who sees it."""
    _tenant, own = ensure_personal_scope(tribes, "ben")
    assert document_scope(tribes, "ben", None) == {"tenant_id": "default", "tribe_id": own, "billing_tribe_id": "fam"}
