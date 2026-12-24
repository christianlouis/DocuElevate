"""The start password gives way to an own admin account, and nothing stored under it is lost (#1723)."""

import json
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest
from sqlalchemy import String, Text
from starlette.middleware import Middleware
from starlette.middleware.sessions import SessionMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route
from starlette.testclient import TestClient

from app.auth import auth
from app.config import settings
from app.database import Base, get_db
from app.models import (
    ApplicationSettings,
    DocumentFact,
    FileProcessingStep,
    FileRecord,
    LocalUser,
    LoginIdentity,
    RecipientProfile,
    SavedSearch,
    Tribe,
    TribeMembership,
    TribeSettings,
    UserIntegration,
    UserProfile,
    UserSession,
)
from app.services.bootstrap_admin import (
    KEPT_TABLES,
    OWNER_COLUMNS,
    OWNER_LIST_COLUMNS,
    BootstrapAdminError,
    move_owner,
    needs_own_admin_account,
    replace_bootstrap_admin,
)
from app.tasks.bootstrap_admin import move_late_arrivals
from app.utils.session_manager import create_session
from app.utils.tribe_scope import ensure_personal_scope, personal_tribe_id

NEW = "chris@example.com"
PASSWORD = "a-long-own-password"
START_PASSWORD = "generated-start-password"
BOOTSTRAP = {
    "id": "admin",
    "name": "Administrator",
    "email": "admin@local.docuelevate",
    "preferred_username": "admin",
    "is_admin": True,
}
#: Columns whose name looks like an owner id although they hold something else or stay as history.
NOT_MOVED = {
    ("audit_logs", "user"),
    ("documents", "recipient"),
    ("local_user_passkeys", "user_handle"),  # random WebAuthn handle, not an owner id
    ("local_users", "username"),
    ("settings_audit_log", "changed_by"),
    ("login_identities", "username"),  # Cleared instead, see test_everything_moves_to_the_new_account.
    ("sftp_credentials", "username"),
    ("user_imap_accounts", "username"),
    ("user_sessions", "user_agent"),
    ("metadata_corrections", "user_value"),
}


@pytest.fixture(autouse=True)
def home(monkeypatch):
    """A fresh installation at home, without a task queue."""
    monkeypatch.setattr(settings, "home_mode", True)
    monkeypatch.setattr(settings, "multi_user_enabled", True)
    monkeypatch.setattr(settings, "auth_enabled", True)
    monkeypatch.setattr(settings, "admin_username", "admin")
    monkeypatch.setattr(settings, "admin_password", START_PASSWORD)
    monkeypatch.setattr(settings, "vector_index_enabled", False)
    with (
        patch("app.services.bootstrap_admin.refresh_search") as refresh,
        patch("app.tasks.bootstrap_admin.move_late_arrivals.apply_async"),
        patch("app.utils.settings_sync.notify_settings_updated"),
    ):
        yield refresh


def _file(db, owner="admin", name="letter.pdf"):
    _tenant, tribe_id = ensure_personal_scope(db, owner)
    record = FileRecord(
        owner_id=owner,
        tribe_id=tribe_id,
        filehash=f"{owner}-{name}",
        original_filename=name,
        local_filename=f"/tmp/{name}",
        file_size=1,
        mime_type="application/pdf",
    )
    db.add(record)
    db.flush()
    return record


def _replace(db, **values):
    data = {"old_owner": "admin", "email": NEW, "display_name": "Chris", "password": PASSWORD} | values
    return replace_bootstrap_admin(db, **data)


@pytest.mark.unit
def test_every_owner_column_is_moved_or_listed():
    """A new column with an owner id must be moved, or listed here with its reason."""
    parts = ("owner", "user", "member", "principal", "recipient", "invitee", "answerable")
    unknown = [
        (table.name, column.name)
        for table in Base.metadata.sorted_tables
        if table.name not in KEPT_TABLES
        for column in table.columns
        if isinstance(column.type, (String, Text))
        and (column.name.endswith("_by") or any(part in column.name for part in parts))
        and column.name not in OWNER_COLUMNS | OWNER_LIST_COLUMNS
        and (table.name, column.name) not in NOT_MOVED
    ]
    assert unknown == []


@pytest.mark.integration
def test_everything_moves_to_the_new_account(db_session, home):
    db = db_session
    record = _file(db)
    old_tribe = personal_tribe_id("admin")
    foreign = _file(db, owner="julia@example.com", name="other.pdf")
    shared = Tribe(id="shared", tenant_id=record.tenant_id, name="Krakau")
    db.add_all(
        [
            shared,
            TribeMembership(tenant_id=record.tenant_id, tribe_id="shared", user_id="admin", role="admin"),
            TribeSettings(tribe_id=old_tribe, updated_by="admin"),
            UserProfile(
                user_id="admin",
                onboarding_completed=True,
                onboarding_journey_state=json.dumps({"completed": ["sources"], "selected_tribe_id": old_tribe}),
            ),
            UserIntegration(
                owner_id="admin",
                direction="SOURCE",
                integration_type="WATCH_FOLDER",
                name="Scans",
                config=json.dumps({"folder_path": "/scans", "tribe_id": old_tribe}),
            ),
            SavedSearch(user_id="admin", name="Taxes", filters="{}"),
            LoginIdentity(provider="google", subject="g-1", owner_id="admin", username="admin"),
            DocumentFact(file_id=record.id, owner_id="admin", kind="deadline", label="Pay"),
            RecipientProfile(
                tribe_id=old_tribe,
                label="Us",
                member_ids=json.dumps(["admin", "julia@example.com", "administrator"]),
            ),
        ]
    )
    db.commit()

    _replace(db)

    new_tribe = personal_tribe_id(NEW)
    db.refresh(record)
    assert (record.owner_id, record.tribe_id) == (NEW, new_tribe)
    home.assert_called_once_with([record.id])
    db.refresh(foreign)
    assert foreign.owner_id == "julia@example.com"
    for model, column in ((UserIntegration, "owner_id"), (SavedSearch, "user_id"), (DocumentFact, "owner_id")):
        assert [getattr(row, column) for row in db.query(model)] == [NEW], model
    assert json.loads(db.query(UserIntegration).one().config)["tribe_id"] == new_tribe
    login = db.query(LoginIdentity).one()
    assert (login.owner_id, login.username) == (NEW, None)
    people = db.query(RecipientProfile).one()
    assert people.tribe_id == new_tribe
    assert json.loads(people.member_ids) == [NEW, "julia@example.com", "administrator"]
    assert db.query(TribeSettings).one().tribe_id == new_tribe
    assert db.get(Tribe, old_tribe) is None
    memberships = {(m.tribe_id, m.role) for m in db.query(TribeMembership).filter(TribeMembership.user_id == NEW)}
    assert memberships == {("shared", "admin"), (new_tribe, "admin")}

    profile = db.query(UserProfile).filter(UserProfile.user_id == NEW).one()
    journey = json.loads(profile.onboarding_journey_state)
    assert journey["completed"] == ["account", "sources"]
    assert journey["selected_tribe_id"] == new_tribe
    assert (profile.onboarding_completed, profile.onboarding_current_step) == (False, 2)

    for table in Base.metadata.sorted_tables:
        for column in table.columns:
            if column.name in OWNER_COLUMNS and table.name not in KEPT_TABLES:
                assert db.query(table).filter(column == "admin").count() == 0, (table.name, column.name)


@pytest.mark.integration
def test_default_owner_setting_follows(db_session, monkeypatch):
    monkeypatch.setattr(settings, "default_owner_id", "admin")
    _replace(db_session)
    row = db_session.query(ApplicationSettings).filter(ApplicationSettings.key == "default_owner_id").one()
    assert row.value == NEW


@pytest.mark.integration
def test_refuses_a_known_address_and_changes_nothing(db_session):
    db_session.add(LocalUser(email="Chris@Example.com", username="c", hashed_password="x", is_active=True))
    record = _file(db_session)
    db_session.commit()
    with pytest.raises(BootstrapAdminError, match="email_taken"):
        _replace(db_session)
    db_session.refresh(record)
    assert record.owner_id == "admin"


@pytest.mark.integration
def test_waits_for_documents_in_progress_but_not_for_stuck_ones(db_session):
    record = _file(db_session)
    now = datetime.now(timezone.utc)
    step = FileProcessingStep(file_id=record.id, step_name="ocr", status="in_progress", updated_at=now)
    db_session.add(step)
    db_session.commit()
    with pytest.raises(BootstrapAdminError, match="documents_processing"):
        _replace(db_session)
    step.updated_at = now - timedelta(hours=2)
    db_session.commit()
    assert _replace(db_session).is_admin


@pytest.mark.integration
def test_username_is_derived_and_unique(db_session):
    db_session.add(LocalUser(email="x@example.com", username="Chris", hashed_password="x"))
    db_session.commit()
    assert _replace(db_session).username == "chris-2"


@pytest.mark.integration
def test_colliding_rows_stay_instead_of_failing(db_session):
    db_session.add_all(
        [
            SavedSearch(user_id="admin", name="Taxes", filters="{}"),
            SavedSearch(user_id="admin", name="Car", filters="{}"),
            SavedSearch(user_id=NEW, name="Taxes", filters="{}"),
        ]
    )
    db_session.commit()
    move_owner(db_session, "admin", NEW)
    db_session.commit()
    assert {(s.user_id, s.name) for s in db_session.query(SavedSearch)} == {
        ("admin", "Taxes"),
        (NEW, "Taxes"),
        (NEW, "Car"),
    }


@pytest.mark.integration
def test_late_documents_follow(db_session):
    _replace(db_session)
    late_id = _file(db_session, name="late.pdf").id
    db_session.commit()
    with (
        patch("app.tasks.bootstrap_admin.SessionLocal", return_value=db_session),
        patch("app.tasks.bootstrap_admin.refresh_search"),
    ):
        assert move_late_arrivals.run("admin", NEW) == 1
        assert move_late_arrivals.run("admin", "nobody@example.com") == 0
    assert db_session.get(FileRecord, late_id).owner_id == NEW


@pytest.mark.unit
def test_only_the_bootstrap_admin_at_home_needs_an_account(db_session, monkeypatch):
    assert needs_own_admin_account(db_session, BOOTSTRAP) is True
    assert needs_own_admin_account(db_session, BOOTSTRAP | {"id": NEW, "email": NEW}) is False
    assert needs_own_admin_account(db_session, None) is False
    monkeypatch.setattr(settings, "home_mode", False)
    assert needs_own_admin_account(db_session, BOOTSTRAP) is False


# ---------------------------------------------------------------------------
# Over HTTP: real sign-in, real session checks
# ---------------------------------------------------------------------------


@pytest.fixture
def web(db_session, monkeypatch):
    """The sign-in route and the first-run API behind real session cookies."""
    from fastapi import FastAPI

    from app.api.onboarding_home import router
    from app.auth import get_current_user

    monkeypatch.setattr(db_session, "close", lambda: None)

    async def whoami(request: Request):
        user = get_current_user(request)
        return JSONResponse({"id": user and user["id"]})

    async def sign_in(request: Request):
        return await auth(request, db_session)

    async def become(request: Request):
        """Sign in as an ordinary member."""
        email = "julia@example.com"
        request.session["user"] = {"sub": email, "id": email, "email": email, "is_admin": False}
        session = create_session(db_session, user_id=email, ip_address="1.1.1.1", user_agent="x")
        request.session["_session_token"] = session.session_token
        return JSONResponse({})

    app = FastAPI(
        routes=[
            Route("/auth", sign_in, methods=["POST"]),
            Route("/whoami", whoami),
            Route("/member", become),
        ],
        middleware=[Middleware(SessionMiddleware, secret_key="x" * 32)],
    )
    app.include_router(router, prefix="/api")
    app.dependency_overrides[get_db] = lambda: db_session
    with patch("app.database.SessionLocal", return_value=db_session):
        yield app


def _sign_in(app, username, password):
    client = TestClient(app)
    response = client.post("/auth", data={"username": username, "password": password}, follow_redirects=False)
    return client, response.headers["location"]


def _account(**values):
    return {"display_name": "Chris", "email": NEW, "password": PASSWORD, "password_confirm": PASSWORD} | values


@pytest.mark.integration
def test_start_password_ends_with_the_own_account(web, db_session):
    other_browser, _ = _sign_in(web, "admin", START_PASSWORD)
    client, location = _sign_in(web, "admin", START_PASSWORD)
    assert location == "/onboarding"
    record = _file(db_session)
    db_session.commit()

    response = client.post("/api/onboarding/admin-account", json=_account())
    assert response.json() == {"success": True, "redirect_url": "/onboarding"}

    # This browser continues with the new account, every other session of the start password is over.
    assert client.get("/whoami").json() == {"id": NEW}
    assert other_browser.get("/whoami").json() == {"id": None}
    assert db_session.query(UserSession).filter_by(user_id="admin", is_revoked=False).count() == 0
    assert "Invalid" in _sign_in(web, "admin", START_PASSWORD)[1]
    assert _sign_in(web, NEW, PASSWORD)[1] == "/onboarding"
    assert db_session.get(FileRecord, record.id).owner_id == NEW

    # The step works once.
    again = client.post("/api/onboarding/admin-account", json=_account(email="second@example.com"))
    assert (again.status_code, again.json()["detail"]) == (409, "not_needed")


@pytest.mark.integration
def test_start_password_leads_to_the_wizard_even_after_the_older_one(web, db_session):
    db_session.add(UserProfile(user_id="admin", onboarding_completed=True))
    db_session.commit()
    assert _sign_in(web, "admin", START_PASSWORD)[1] == "/onboarding"


@pytest.mark.integration
@pytest.mark.parametrize("path", ["admin-account", "ai"])
def test_first_run_api_is_for_the_admin_at_home(web, monkeypatch, path):
    body = _account() if path == "admin-account" else {"kind": "local", "model": "m", "base_url": "http://nas"}
    assert TestClient(web).post(f"/api/onboarding/{path}", json=body).status_code == 403
    member = TestClient(web)
    member.get("/member")
    assert member.post(f"/api/onboarding/{path}", json=body).status_code == 403
    monkeypatch.setattr(settings, "home_mode", False)
    assert member.post(f"/api/onboarding/{path}", json=body).status_code == 404


@pytest.mark.integration
@pytest.mark.parametrize(
    ("values", "status_code"),
    [({"password_confirm": "different-one"}, 422), ({"email": "no address"}, 422), ({"password": "short"}, 422)],
)
def test_account_input_is_checked(web, db_session, values, status_code):
    client, _ = _sign_in(web, "admin", START_PASSWORD)
    assert client.post("/api/onboarding/admin-account", json=_account(**values)).status_code == status_code
    assert db_session.query(LocalUser).count() == 0


# ---------------------------------------------------------------------------
# AI step
# ---------------------------------------------------------------------------


def _stored(db):
    return {row.key: row.value for row in db.query(ApplicationSettings)}


@pytest.mark.integration
def test_own_key_is_checked_then_stored_encrypted(web, db_session):
    client, _ = _sign_in(web, "admin", START_PASSWORD)
    body = {"kind": "key", "provider": "anthropic", "model": "claude-haiku-5-5", "api_key": "sk-secret-value"}
    with patch("app.api.onboarding_home.build_user_provider") as provider:
        provider.return_value.chat_completion.side_effect = RuntimeError("sk-secret-value rejected")
        response = client.post("/api/onboarding/ai", json=body)
        assert (response.status_code, response.json()) == (502, {"detail": "key_rejected"})
        assert _stored(db_session) == {}

        provider.return_value.chat_completion.side_effect = None
        response = client.post("/api/onboarding/ai", json=body)
    assert response.status_code == 200
    assert "sk-secret-value" not in response.text
    stored = _stored(db_session)
    assert (stored["ai_provider"], stored["ai_model"]) == ("anthropic", "claude-haiku-5-5")
    assert stored["anthropic_api_key"].startswith("enc:")


@pytest.mark.integration
@pytest.mark.parametrize(
    ("base_url", "model", "detail"),
    [
        ("file:///etc/passwd", "qwen2.5", "local_address"),
        ("http://someone@nas:11434", "qwen2.5", "local_address"),
        ("http://nas:11434", "missing", "local_model_missing"),
        ("http://nas:11434/v1/", "qwen2.5", None),
    ],
)
def test_local_model_is_checked(web, db_session, base_url, model, detail):
    client, _ = _sign_in(web, "admin", START_PASSWORD)
    with (
        patch("app.api.onboarding_home.httpx.get") as get,
        patch("app.api.onboarding_home.importlib.util.find_spec", return_value=object()),
    ):
        get.return_value.json.return_value = {"models": [{"name": "qwen2.5:latest"}]}
        response = client.post("/api/onboarding/ai", json={"kind": "local", "base_url": base_url, "model": model})
    assert response.json().get("detail") == detail
    if detail:
        assert _stored(db_session) == {}
    else:
        assert _stored(db_session) == {
            "ollama_base_url": "http://nas:11434",
            "ai_model": "qwen2.5",
            "embedding_provider": "local",
            "ai_provider": "ollama",
        }


@pytest.mark.integration
def test_unreachable_local_model(web, db_session):
    client, _ = _sign_in(web, "admin", START_PASSWORD)
    with patch("app.api.onboarding_home.httpx.get", side_effect=OSError("refused")):
        response = client.post(
            "/api/onboarding/ai", json={"kind": "local", "base_url": "http://nas:11434", "model": "qwen2.5"}
        )
    assert (response.status_code, response.json()["detail"]) == (502, "local_unreachable")
    assert _stored(db_session) == {}
