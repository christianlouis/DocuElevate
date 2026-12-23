"""Deleting an account ends its Stripe payments first (#1845)."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest
import stripe
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session
from starlette.middleware.sessions import SessionMiddleware

from app.api.admin_users import _require_admin
from app.api.admin_users import router as admin_users_router
from app.api.billing import _handle_stripe_event
from app.config import settings
from app.database import get_db
from app.models import (
    AccountDeletionTombstone,
    LocalUser,
    Tenant,
    Tribe,
    TribeMembership,
    TribeSubscription,
    UserProfile,
)
from app.services.account_deletion import (
    CONFIRMATION,
    AccountDeletionError,
    SubscriptionStillRunning,
    delete_account,
)

ANNA, BEN, CARL = "anna@example.com", "ben@example.com", "carl@example.com"


class FakeStripe:
    """Customers with subscriptions and open checkout pages, as far as the deletion looks at them."""

    def __init__(self) -> None:
        self.states = {"sub_fam": "active", "sub_anna": "past_due", "sub_old": "incomplete_expired"}
        self.owners = {"sub_fam": "cus_fam", "sub_anna": "cus_anna", "sub_old": "cus_anna"}
        self.pages = {"cs_1": "cus_fam"}
        self.emails: dict[str, str] = {}
        self.calls: list[str] = []
        self.down_for: set[str] = set()
        self.subscriptions = SimpleNamespace(list=self._list, retrieve=self._get, cancel=self._cancel)
        self.checkout = SimpleNamespace(sessions=SimpleNamespace(list=self._pages, expire=self.pages.pop))
        self.customers = SimpleNamespace(update=self._update)

    def _answer(self, about: str) -> None:
        self.calls.append(about)
        if about in self.down_for:
            raise stripe.APIConnectionError("no answer")

    def _list(self, params: dict[str, Any]) -> Any:
        self._answer(params["customer"])
        ids = [key for key, owner in self.owners.items() if owner == params["customer"]]
        rows = [self._get(key) for key in ids if self.states[key] != "canceled"]
        return SimpleNamespace(auto_paging_iter=lambda: iter(rows))

    def _pages(self, params: dict[str, Any]) -> Any:
        assert params["status"] == "open"
        rows = [SimpleNamespace(id=key) for key, owner in self.pages.items() if owner == params["customer"]]
        return SimpleNamespace(auto_paging_iter=lambda: iter(rows))

    def _get(self, key: str) -> Any:
        return SimpleNamespace(id=key, status=self.states[key])

    def _cancel(self, key: str) -> None:
        self._answer(key)
        assert self.states[key] not in ("canceled", "incomplete_expired")
        self.states[key] = "canceled"

    def _update(self, customer: str, params: dict[str, str]) -> None:
        self._answer(customer)
        self.emails[customer] = params["email"]


@pytest.fixture
def db(db_session: Session, monkeypatch: pytest.MonkeyPatch) -> Session:
    """Tribe "fam" (admin anna, member ben) with a paid package; anna also has an old plan of her own."""
    monkeypatch.setattr(settings, "multi_user_enabled", True)
    db_session.add(Tenant(id="default", name="Default"))
    db_session.flush()
    db_session.add(Tribe(id="fam", tenant_id="default", name="Fam"))
    db_session.flush()
    db_session.add_all(
        [
            UserProfile(user_id=ANNA, stripe_customer_id="cus_anna"),
            UserProfile(user_id=BEN, contact_email="ben@home.example"),
            TribeMembership(tenant_id="default", tribe_id="fam", user_id=ANNA, role="admin"),
            TribeMembership(tenant_id="default", tribe_id="fam", user_id=BEN, role="member"),
            TribeSubscription(
                tribe_id="fam",
                plan_id="family",
                status="active",
                contact_id=ANNA,
                stripe_customer_id="cus_fam",
                stripe_subscription_id="sub_fam",
            ),
        ]
    )
    db_session.commit()
    return db_session


@pytest.fixture
def fake(db: Session, monkeypatch: pytest.MonkeyPatch) -> FakeStripe:
    client = FakeStripe()
    monkeypatch.setattr("app.api.billing._get_stripe", lambda: client)
    return client


@pytest.fixture
def notes(monkeypatch: pytest.MonkeyPatch) -> MagicMock:
    note = MagicMock()
    monkeypatch.setattr("app.utils.user_notification.create_in_app_notification", note)
    return note


def _delete(db: Session, owner: str, workdir: Path) -> dict[str, Any]:
    return delete_account(db, owner, confirmation=CONFIRMATION, workdir=workdir)


def _package(db: Session) -> TribeSubscription:
    db.expire_all()
    return db.get(TribeSubscription, "fam")


def _make_admin(db: Session, user: str) -> None:
    db.query(TribeMembership).filter_by(user_id=user).update({"role": "admin"})
    db.commit()


def test_last_admin_ends_the_tribe_and_the_own_subscription(db: Session, fake: FakeStripe, tmp_path: Path):
    assert _delete(db, ANNA, tmp_path)["status"] == "deleted"

    assert fake.states == {"sub_fam": "canceled", "sub_anna": "canceled", "sub_old": "incomplete_expired"}
    assert fake.pages == {}  # nobody can pay an open checkout page later
    row = _package(db)
    assert (row.status, row.stripe_subscription_id, row.contact_id) == ("ended", None, None)


def test_subscription_without_a_known_customer_is_ended_too(db: Session, fake: FakeStripe, tmp_path: Path):
    db.query(TribeSubscription).update({"stripe_customer_id": None})
    db.commit()
    _delete(db, ANNA, tmp_path)
    assert fake.states["sub_fam"] == "canceled"


def test_other_admin_takes_the_package_over(db: Session, fake: FakeStripe, notes: MagicMock, tmp_path: Path):
    _make_admin(db, BEN)
    _delete(db, ANNA, tmp_path)

    assert (fake.states["sub_fam"], fake.states["sub_anna"]) == ("active", "canceled")
    row = _package(db)
    assert (row.status, row.stripe_subscription_id, row.contact_id) == ("active", "sub_fam", BEN)
    assert fake.emails == {"cus_fam": "ben@home.example"}
    assert [call.kwargs["owner_id"] for call in notes.call_args_list] == [BEN]
    assert "Fam" in notes.call_args.kwargs["title"]


def test_admin_without_an_account_does_not_keep_the_package_alive(db: Session, fake: FakeStripe, tmp_path: Path):
    """An administrator who deletes a user leaves the membership behind."""
    _make_admin(db, BEN)
    db.query(UserProfile).filter_by(user_id=BEN).delete()
    db.commit()
    _delete(db, ANNA, tmp_path)
    assert fake.states["sub_fam"] == "canceled"


def test_member_who_leaves_changes_nothing(db: Session, fake: FakeStripe, tmp_path: Path):
    _delete(db, BEN, tmp_path)
    assert fake.calls == []
    assert _package(db).contact_id == ANNA


@pytest.mark.parametrize("silent", ["cus_fam", "sub_fam", "cus_anna", "sub_anna"])
def test_no_answer_deletes_nothing_and_can_be_repeated(
    db: Session, fake: FakeStripe, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, silent: str
):
    fake.down_for = {silent}
    with pytest.raises(SubscriptionStillRunning) as stopped:
        _delete(db, ANNA, tmp_path)
    assert stopped.value.status_code == 503
    db.rollback()
    assert db.query(AccountDeletionTombstone).count() == 0  # the account is still usable
    assert db.query(UserProfile).filter_by(user_id=ANNA).count() == 1
    assert _package(db).stripe_subscription_id == "sub_fam"

    fake.down_for = set()
    assert _delete(db, ANNA, tmp_path)["status"] == "deleted"
    assert (fake.states["sub_fam"], fake.states["sub_anna"]) == ("canceled", "canceled")


def test_failed_cleanup_can_be_repeated_after_the_cancellation(
    db: Session, fake: FakeStripe, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    with monkeypatch.context() as broken:
        broken.setattr("app.services.account_deletion._delete_external_indexes", MagicMock(side_effect=RuntimeError))
        with pytest.raises(AccountDeletionError):
            _delete(db, ANNA, tmp_path)
    assert fake.states["sub_fam"] == "canceled"

    fake.down_for = {"cus_anna"}  # Stripe is asked again, and its silence is named also on a closed account
    with pytest.raises(SubscriptionStillRunning):
        _delete(db, ANNA, tmp_path)
    fake.down_for = set()
    assert _delete(db, ANNA, tmp_path)["status"] == "deleted"


def test_without_a_stripe_key_deletion_works_as_before(db: Session, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(settings, "stripe_secret_key", None)
    assert _delete(db, ANNA, tmp_path)["status"] == "deleted"
    row = _package(db)
    assert (row.status, row.stripe_subscription_id, row.contact_id) == ("active", "sub_fam", None)


def test_whoever_pays_becomes_the_contact(db: Session):
    meta = {"docuelevate_tribe_id": "fam", "docuelevate_user_id": BEN, "plan_id": "family"}
    data = {"subscription": "sub_new", "customer": "cus_fam", "metadata": meta}
    _handle_stripe_event(db, {"type": "checkout.session.completed", "data": {"object": data}})
    assert _package(db).contact_id == BEN


def test_api_says_why_in_the_language_of_the_person(
    client: TestClient, db: Session, fake: FakeStripe, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setattr("app.api.account.get_current_owner_id", lambda request: ANNA)
    fake.down_for = {"cus_fam"}
    answer = client.request("DELETE", "/api/account", json={"confirmation": CONFIRMATION})
    assert answer.status_code == 503
    assert "payment provider" in answer.json()["detail"]


@pytest.mark.parametrize("key", [None, "sk_test_x"])
def test_page_explains_the_subscription_only_with_payments(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, key: str | None
):
    monkeypatch.setattr(settings, "stripe_secret_key", key)
    assert ("without a refund" in client.get("/account/delete").text) is bool(key)


# ---------------------------------------------------------------------------
# Deletion by an administrator
# ---------------------------------------------------------------------------


@pytest.fixture
def operator(db: Session) -> TestClient:
    app = FastAPI()
    app.add_middleware(SessionMiddleware, secret_key="test")
    app.include_router(admin_users_router, prefix="/api")
    app.dependency_overrides[get_db] = lambda: db
    app.dependency_overrides[_require_admin] = lambda: {"email": CARL, "is_admin": True}
    return TestClient(app)


def test_administrator_deletes_a_local_user(db: Session, fake: FakeStripe, operator: TestClient):
    user = LocalUser(email=ANNA, username="anna", hashed_password="x", is_active=True)
    db.add(user)
    db.commit()
    url = f"/api/admin/users/local/{user.id}"

    fake.down_for = {"sub_fam"}
    assert operator.delete(url).status_code == 503
    assert db.query(LocalUser).filter_by(email=ANNA).count() == 1

    fake.down_for = set()
    assert operator.delete(url).status_code == 204
    assert (fake.states["sub_fam"], fake.states["sub_anna"]) == ("canceled", "canceled")
    assert _package(db).status == "ended"


def test_administrator_deletes_a_profile(db: Session, fake: FakeStripe, operator: TestClient):
    """Only the person's own subscription hangs on the profile, the Tribe goes on."""
    fake.down_for = {"cus_anna"}
    assert operator.delete(f"/api/admin/users/{ANNA}").status_code == 503
    assert db.query(UserProfile).filter_by(user_id=ANNA).count() == 1

    fake.down_for = set()
    assert operator.delete(f"/api/admin/users/{ANNA}").status_code == 204
    assert (fake.states["sub_fam"], fake.states["sub_anna"]) == ("active", "canceled")
