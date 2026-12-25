"""Tests for the count of used features and the switch for own notification channels (#1933)."""

import datetime as dt
import importlib
import json
from collections.abc import Iterator
from unittest.mock import Mock, patch

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session, sessionmaker

from app.config import Settings, settings
from app.models import (
    ApiToken,
    AttentionItem,
    Contract,
    FeatureUsage,
    FileRecord,
    UserNotificationPreference,
    UserNotificationTarget,
)
from app.utils import feature_usage, user_notification
from app.utils.feature_usage import COUNTED, COUNTING, FEATURES, feature_overview, record_use

TODAY = dt.date(2027, 6, 1)
_ADMIN = {"sub": "alice", "is_admin": True}


@pytest.fixture(autouse=True)
def setup(db_session: Session, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Count in the test database, on a fixed day, without Redis."""
    monkeypatch.setattr("app.database.SessionLocal", sessionmaker(bind=db_session.get_bind()))
    monkeypatch.setattr(feature_usage, "_today", lambda: TODAY)
    monkeypatch.setattr("app.utils.cache._get_redis", lambda: None)
    yield


def _at(days_ago: int) -> dt.datetime:
    return dt.datetime.combine(TODAY, dt.time(12), dt.timezone.utc) - dt.timedelta(days=days_ago)


def _installed(db: Session, days_ago: int, counting: bool = True) -> None:
    db.add(FileRecord(filehash="h", local_filename="/tmp/x.pdf", file_size=1, created_at=_at(days_ago)))
    if counting:
        day = _at(days_ago).date()
        db.add(FeatureUsage(feature=COUNTING, month="start", uses=0, last_used_on=day))
    db.commit()


def _rows(db: Session) -> dict[str, dict]:
    return {row["key"]: row for row in feature_overview(db)}


@pytest.mark.unit
def test_every_switch_and_name_is_registered() -> None:
    """A new optional feature cannot be forgotten, and every entry has a setting and a name in both languages."""
    switches = {feature.switch for feature in FEATURES}
    assert {name for name in Settings.model_fields if name.startswith("feature_")} <= switches
    assert all(name is None or name in Settings.model_fields for name in switches)
    keys = [feature.key for feature in FEATURES]
    assert len(keys) == len(set(keys))
    for language in ("en", "de"):
        with open(f"frontend/translations/{language}.json", encoding="utf-8") as handle:
            texts = json.load(handle)
        assert all(texts.get(f"admin.feature_usage.name.{key}") for key in keys)


@pytest.mark.unit
def test_counter_adds_up_per_month_and_never_raises(db_session: Session, monkeypatch: pytest.MonkeyPatch) -> None:
    record_use("search")
    record_use("search")
    record_use("contracts")  # has its own table, so no counter
    monkeypatch.setattr(feature_usage, "_today", lambda: dt.date(2027, 7, 2))
    record_use("search")
    rows = db_session.query(FeatureUsage).filter_by(feature="search").order_by(FeatureUsage.month).all()
    assert [(row.feature, row.month, row.uses, row.last_used_on) for row in rows] == [
        ("search", "2027-06", 2, TODAY),
        ("search", "2027-07", 1, dt.date(2027, 7, 2)),
    ]
    with patch("app.database.SessionLocal", side_effect=RuntimeError("no database")):
        record_use("search")


@pytest.mark.unit
def test_counter_stores_nothing_about_a_person() -> None:
    assert set(FeatureUsage.__table__.columns.keys()) == {"feature", "month", "uses", "last_used_on"}


@pytest.mark.unit
def test_only_human_actions_count(db_session: Session) -> None:
    """Contracts the AI found do not count until a person decides; accounts are counted once each."""
    _installed(db_session, 200)
    db_session.add_all([Contract(owner_id="alice", provider="P", provider_key="p", kind="contract", source="ai")])
    db_session.commit()
    row = _rows(db_session)["contracts"]
    assert (row["last_used"], row["accounts"], row["status"]) == (None, 0, "candidate")

    for owner, days in (("alice", 3), ("alice", 5), ("bob", 9)):
        db_session.add(
            AttentionItem(kind="review", owner_id=owner, question="q", options="[]", state="answered", answered_by=owner,
                          answered_via="web", answered_at=_at(days))
        )  # fmt: skip
    db_session.commit()
    row = _rows(db_session)["questions"]
    assert (row["last_used"], row["accounts"], row["status"]) == (_at(3).date(), 2, "used")


@pytest.mark.unit
def test_phone_and_scan_app_tokens_are_not_api_tokens(db_session: Session) -> None:
    for number, (name, scopes) in enumerate((("Mobile App – iPhone", None), ("Scanner", '["scan"]'))):
        db_session.add(
            ApiToken(owner_id="alice", name=name, token_hash=str(number), token_prefix="de_", scopes=scopes,
                     last_used_at=_at(1))
        )  # fmt: skip
    db_session.commit()
    rows = _rows(db_session)
    assert rows["api_tokens"]["last_used"] is None
    assert rows["scan_apps"]["accounts"] == 1


@pytest.mark.unit
@pytest.mark.parametrize(("days", "status"), [(89, "early"), (90, "candidate")])
def test_new_installations_are_not_judged(db_session: Session, days: int, status: str) -> None:
    _installed(db_session, days)
    rows = _rows(db_session)
    assert rows["letters"]["status"] == rows["duplicates"]["status"] == status
    assert rows["emergency_folder"]["status"] == rows["qr_login"]["status"] == "keep"


@pytest.mark.unit
def test_counted_feature_waits_for_its_counter(db_session: Session) -> None:
    """After an update the counters are new, although the feature and the installation are old."""
    _installed(db_session, 400, counting=False)
    assert _rows(db_session)["duplicates"]["status"] == "early"
    start = db_session.query(FeatureUsage).filter_by(feature=COUNTING).one()
    assert start.last_used_on == TODAY  # looking at the page starts the count
    day = _at(120).date()
    start.last_used_on = day
    db_session.add(FeatureUsage(feature="duplicates", month=f"{day:%Y-%m}", uses=4, last_used_on=day))
    db_session.commit()
    row = _rows(db_session)["duplicates"]
    assert (row["last_used"], row["accounts"], row["status"]) == (day, None, "candidate")
    assert "duplicates" in COUNTED


@pytest.mark.unit
def test_switched_off_and_standing_features(db_session: Session, features_off) -> None:
    """Something set up long ago still works, so it is in use; a switched-off feature is no candidate."""
    _installed(db_session, 400)
    db_session.add(
        UserNotificationTarget(owner_id="alice", channel_type="email", name="n", config="{}", is_active=True,
                               created_at=_at(300), updated_at=_at(300))
    )  # fmt: skip
    db_session.commit()
    assert _rows(db_session)["notification_channels"]["status"] == "used"
    features_off("notification_channels")
    rows = feature_overview(db_session)
    assert next(row for row in rows if row["key"] == "notification_channels")["status"] == "off"
    order = [row["status"] for row in rows]
    assert order == sorted(order, key=("candidate", "used", "early", "keep", "off").index)


@pytest.mark.unit
def test_overview_survives_the_cache(db_session: Session, monkeypatch: pytest.MonkeyPatch) -> None:
    data: dict[str, str] = {}
    redis = Mock()
    redis.get.side_effect = data.get
    redis.setex.side_effect = lambda key, ttl, value: data.update({key: value})
    monkeypatch.setattr("app.utils.cache._get_redis", lambda: redis)
    record_use("search")
    first = feature_overview(db_session)
    assert feature_overview(db_session) == first
    assert len(data) == 1


@pytest.mark.unit
def test_page_shows_the_table_without_accounts_names(client: TestClient, db_session: Session) -> None:
    db_session.add(
        AttentionItem(kind="review", owner_id="secret-owner", question="q", options="[]", state="answered",
                      answered_by="secret-owner", answered_via="web", answered_at=_at(1))
    )  # fmt: skip
    db_session.commit()
    with patch("app.auth.get_current_user", return_value=_ADMIN):
        page = client.get("/admin/statistics")
    assert page.status_code == 200
    assert page.text.count("data-feature=") == len(FEATURES)
    assert "admin.feature_usage" not in page.text
    assert "secret-owner" not in page.text


@pytest.mark.security
def test_page_is_for_administrators_only(client: TestClient) -> None:
    with (
        patch("app.auth.get_current_user", return_value={"sub": "bob", "is_admin": False}),
        patch("app.views.admin.feature_overview") as overview,
    ):
        assert client.get("/admin/statistics", follow_redirects=False).status_code == 302
    overview.assert_not_called()


@pytest.mark.unit
def test_pages_count_their_use(client: TestClient, db_session: Session) -> None:
    assert client.get("/duplicates").status_code == 200
    assert client.get("/duplicates?page=2").status_code == 200
    assert client.get("/api/similarity/pairs").status_code == 200
    with patch("app.api.search.search_documents", return_value={"results": [], "total": 0, "page": 1, "pages": 0}):
        client.get("/api/search?q=secret-text")
    assert client.post("/graphql", json={"query": "{ __typename }"}).status_code == 200
    uses = {row.feature: row.uses for row in db_session.query(FeatureUsage)}
    assert uses["duplicates"] == uses["similar"] == uses["search"] == 1


@pytest.mark.unit
def test_own_channels_are_off_on_a_fresh_install_and_stay_stored(
    client: TestClient, db_session: Session, features_off, monkeypatch: pytest.MonkeyPatch
) -> None:
    """While the switch is off nothing is sent to stored channels, and the inbox still works."""
    from app.utils import fact_reminders, receipt_session

    target = UserNotificationTarget(owner_id="alice", channel_type="email", name="n", config='{"to": "a@example.org"}')
    db_session.add(target)
    db_session.flush()
    db_session.add(
        UserNotificationPreference(
            owner_id="alice", event_type="document.failed", channel_type="email", target_id=target.id, is_enabled=True
        )
    )
    db_session.commit()
    send = Mock(return_value=True)
    inbox = Mock()
    monkeypatch.setattr(user_notification, "_send_email_notification", send)
    monkeypatch.setattr(user_notification, "create_in_app_notification", inbox)
    monkeypatch.setattr(user_notification, "SessionLocal", sessionmaker(bind=db_session.get_bind()))
    notify = user_notification.dispatch_user_notification

    notify("alice", "document.failed", "t", "m")
    assert send.call_count == 1
    assert fact_reminders._email_targets(db_session, "alice") and receipt_session._email_targets(db_session, "alice")
    with patch("app.auth.get_current_user", return_value={"sub": "alice"}):
        assert 'id="targets-heading"' in client.get("/notifications").text

    features_off("notification_channels")
    notify("alice", "document.failed", "t", "m")
    assert send.call_count == 1 and inbox.call_count == 2
    assert fact_reminders._email_targets(db_session, "alice") == []
    assert receipt_session._email_targets(db_session, "alice") == []
    with patch("app.auth.get_current_user", return_value={"sub": "alice"}):
        page = client.get("/notifications").text
    assert 'id="targets-heading"' not in page and "loadTargets(), " not in page
    assert "'fact.due', 'push'" in page
    for method, path in (("GET", ""), ("POST", ""), ("PUT", "/1"), ("DELETE", "/1"), ("POST", "/1/test")):
        assert client.request(method, f"/api/user-notifications/targets{path}", json={}).status_code == 404
    assert db_session.query(UserNotificationTarget).count() == 1


@pytest.mark.unit
def test_migration_creates_an_empty_table_and_can_be_undone() -> None:
    migration = importlib.import_module("migrations.versions.177_feature_usage")
    engine = sa.create_engine("sqlite://")
    with engine.begin() as connection, Operations.context(MigrationContext.configure(connection)):
        migration.upgrade()
        migration.upgrade()
        assert connection.scalar(sa.text("SELECT count(*) FROM feature_usage")) == 0
        migration.downgrade()
        assert sa.inspect(connection).get_table_names() == []


@pytest.mark.unit
def test_all_switches_are_on_in_the_suite() -> None:
    """The fixture that switches optional features on knows the new one too."""
    assert settings.feature_notification_channels is True
