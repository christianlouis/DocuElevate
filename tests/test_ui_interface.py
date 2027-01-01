"""The switch between the classic and the new interface, and the ways back (#1748, #1749)."""

import base64
import json
import logging
from unittest.mock import MagicMock, patch

import itsdangerous
import pytest
from fastapi import HTTPException
from jinja2 import ChoiceLoader, DictLoader
from starlette.requests import Request

from app.config import settings
from app.models import UserProfile
from app.utils.settings_service import SETTING_METADATA
from app.utils.ui_interface import INTERFACE_MODES, interface_mode, resolve_interface, way_to_new
from app.views import base

NEXT_ABOUT = "<h1>NEW ABOUT</h1>"


def _request(session: dict | None = None, cookie: str = "", query: str = "") -> Request:
    return Request(
        {
            "type": "http",
            "method": "GET",
            "path": "/",
            "query_string": query.encode(),
            "headers": [(b"cookie", cookie.encode())] if cookie else [],
            "session": session if session is not None else {},
        }
    )


def _sign_in(client, session: dict) -> None:
    data = base64.b64encode(json.dumps(session).encode())
    client.cookies.set("session", itsdangerous.TimestampSigner(settings.session_secret).sign(data).decode())


@pytest.fixture
def mode(monkeypatch):
    monkeypatch.delenv("UI_INTERFACE_MODE", raising=False)
    return lambda value: monkeypatch.setattr(settings, "ui_interface_mode", value)


@pytest.fixture
def next_pages(monkeypatch):
    """Add templates of the new interface for one test."""
    env = base.templates.env

    def add(**pages: str) -> None:
        extra = DictLoader({f"next/{name}.html": html for name, html in pages.items()})
        monkeypatch.setattr(env, "loader", ChoiceLoader([extra, env.loader]))
        env.cache.clear()

    yield add
    env.cache.clear()


@pytest.mark.unit
class TestResolve:
    def test_new_interface_is_the_default_and_documented(self):
        assert type(settings).model_fields["ui_interface_mode"].default == "default_new"
        assert SETTING_METADATA["ui_interface_mode"]["options"] == list(INTERFACE_MODES)

    @pytest.mark.parametrize(
        ("value", "choice", "expected"),
        [
            ("off", "next", "classic"),
            ("optional", "", "classic"),
            ("optional", "next", "next"),
            ("optional", "classic", "classic"),
            ("default_new", "", "next"),
            ("default_new", "classic", "classic"),
            ("default_new", "neon", "classic"),
            ("neon", "next", "classic"),
            (None, "next", "classic"),
        ],
    )
    def test_mode_and_choice(self, mode, value, choice, expected):
        mode(value)
        assert resolve_interface(_request({"user": {"sub": "a"}, "ui_interface": choice})) == expected

    def test_cookie_and_query_win_over_the_choice(self, mode):
        mode("default_new")
        session = {"ui_interface": "next"}
        assert resolve_interface(_request(session, cookie="ui_interface=classic")) == "classic"
        assert resolve_interface(_request(session, query="ui=classic")) == "classic"
        assert resolve_interface(_request(session, cookie="ui_interface=x", query="ui=x")) == "next"

    def test_cookie_and_query_cannot_open_the_new_interface(self, mode):
        for value in ("off", "optional"):
            mode(value)
            assert resolve_interface(_request(cookie="ui_interface=next", query="ui=next")) == "classic"

    def test_off_in_the_environment_wins(self, mode, monkeypatch):
        mode("default_new")
        monkeypatch.setenv("UI_INTERFACE_MODE", " OFF ")
        assert interface_mode() == "off"

    def test_failing_lookup_and_errors_give_classic(self, mode, monkeypatch):
        mode("default_new")
        monkeypatch.setattr(
            base, "SessionLocal", MagicMock(return_value=MagicMock(query=MagicMock(side_effect=OSError)))
        )
        request = _request({"user": {"sub": "a"}})
        base._hydrate_ui_prefs_from_db(request, {"sub": "a"})
        assert "ui_interface" not in request.session
        assert resolve_interface(request) == "classic"
        assert resolve_interface(None) == "classic"


@pytest.mark.integration
class TestRendering:
    def test_off_never_renders_a_new_page(self, client, mode, next_pages):
        mode("off")
        next_pages(about=NEXT_ABOUT)
        _sign_in(
            client, {"user": {"sub": "a"}, "ui_design": "", "ui_upload_diagnostics": False, "ui_interface": "next"}
        )
        client.cookies.set("ui_interface", "next")
        assert "NEW ABOUT" not in client.get("/about?ui=next").text

    def test_new_page_is_rendered_and_one_request_can_be_classic(self, client, mode, next_pages):
        mode("default_new")
        next_pages(about=NEXT_ABOUT)
        assert "NEW ABOUT" in client.get("/about").text
        assert "NEW ABOUT" not in client.get("/about?ui=classic").text
        assert "NEW ABOUT" in client.get("/about").text

    def test_page_without_a_new_version_is_classic(self, client, mode, next_pages):
        classic = client.get("/about")
        mode("default_new")
        response = client.get("/about")
        assert response.status_code == classic.status_code == 200
        assert 'id="main-content"' in response.text

    @pytest.mark.parametrize("broken", ["{{ 1 / 0 }}", "{% if %}", '{% include "next/no_such_page.html" %}'])
    def test_broken_new_page_shows_the_classic_one(self, client, mode, next_pages, caplog, broken):
        mode("default_new")
        next_pages(about=broken)
        with caplog.at_level(logging.ERROR):
            response = client.get("/about")
        assert response.status_code == 200
        assert 'id="main-content"' in response.text
        records = [r for r in caplog.records if "next/about.html" in r.getMessage()]
        assert len(records) == 1
        assert records[0].exc_info

    def test_new_style_call_picks_the_new_page(self, mode, next_pages):
        mode("default_new")
        next_pages(about=NEXT_ABOUT)
        response = base.templates.TemplateResponse(_request(), "about.html", {"a": 1}, 418)
        assert response.status_code == 418
        assert b"NEW ABOUT" in response.body


@pytest.mark.integration
class TestClassicRoute:
    def test_sets_a_temporary_cookie_and_ends_it(self, client, mode, next_pages):
        mode("default_new")
        next_pages(about=NEXT_ABOUT)
        response = client.get("/classic", follow_redirects=False)
        cookie = response.headers["set-cookie"]
        assert (response.status_code, response.headers["location"]) == (303, "/")
        assert "ui_interface=classic" in cookie
        for part in ("HttpOnly", "SameSite=lax", "Max-Age=2592000"):
            assert part in cookie
        assert "NEW ABOUT" not in client.get("/about").text
        client.get("/classic?off=1", follow_redirects=False)
        assert "NEW ABOUT" in client.get("/about").text

    def test_cookie_is_secure_over_https(self, client):
        response = client.get("https://localhost/classic", follow_redirects=False)
        assert "Secure" in response.headers["set-cookie"]

    @pytest.mark.parametrize("query", ["next=https://evil.example", "url=//evil.example", "off=1&next=//evil.example"])
    def test_takes_no_target_from_the_request(self, client, query):
        assert client.get(f"/classic?{query}", follow_redirects=False).headers["location"] == "/"

    def test_works_without_the_database(self, client, monkeypatch):
        def stopped(*_args, **_kwargs):
            raise OSError("database stopped")

        monkeypatch.setattr("app.database.SessionLocal", stopped)
        monkeypatch.setattr(base, "SessionLocal", stopped)
        monkeypatch.setattr(base.templates, "TemplateResponse", stopped)
        _sign_in(client, {"user": {"sub": "a"}})
        assert client.get("/classic", follow_redirects=False).status_code == 303


@pytest.mark.unit
class TestWayToNew:
    """The button on every classic page that leads to the new interface."""

    @pytest.mark.parametrize(
        ("value", "session", "cookie", "query", "expected"),
        [
            ("off", {"user": {"sub": "a"}, "ui_interface": "next"}, "", "ui=classic", None),
            ("default_new", {}, "", "", None),
            ("default_new", {}, "ui_interface=classic", "", {"link": ""}),
            ("default_new", {}, "", "a=1&ui=classic", {"link": "?a=1"}),
            ("default_new", {}, "ui_interface=classic", "ui=classic", {"link": ""}),
            ("default_new", {"user": {"sub": "a"}, "ui_interface": "classic"}, "", "", {"link": ""}),
            ("default_new", {"user": {"sub": "a"}, "ui_interface": "classic"}, "", "ui=classic", {"link": ""}),
            ("optional", {"user": {"sub": "a"}, "ui_interface": ""}, "", "", {"link": ""}),
            ("optional", {"user": {"sub": "a"}, "ui_interface": "next"}, "", "ui=classic", {"link": "?"}),
            ("optional", {}, "ui_interface=classic", "", None),
        ],
    )
    def test_when_and_how_it_is_offered(self, mode, value, session, cookie, query, expected):
        mode(value)
        assert way_to_new(_request(session, cookie, query)) == expected

    @pytest.mark.asyncio
    async def test_sign_in_page_has_it_too(self, mode):
        from app.auth import login

        mode("default_new")
        assert b'action="/interface/new"' in (await login(_request(cookie="ui_interface=classic"))).body
        assert b'action="/interface/new"' not in (await login(_request())).body

    def test_button_brings_a_visitor_back(self, client, mode):
        mode("default_new")
        path = "/about"
        button = 'action="/interface/new"'
        assert button not in client.get(path).text
        client.get("/classic", follow_redirects=False)
        assert button in client.get(path).text
        response = client.post("/interface/new?next=//evil.example", follow_redirects=False)
        assert (response.status_code, response.headers["location"]) == (303, "/")
        page = client.get(path).text
        assert button not in page
        assert "/static/next/frame.css" in page

    def test_one_classic_page_links_to_itself_without_a_path(self, client, mode):
        mode("default_new")
        page = client.get("/about?ui=classic&x=%22%3E%3Cb%3E").text
        assert 'href="?x=%22%3E%3Cb%3E"' in page

    @pytest.mark.parametrize(
        ("value", "before", "after"),
        [
            ("default_new", "classic", "next"),
            ("default_new", None, None),
            ("optional", None, "next"),
            ("off", "classic", "classic"),
        ],
    )
    def test_saves_the_choice_only_for_the_own_account_and_only_when_needed(
        self, mode, db_session, value, before, after
    ):
        from app.views.next_components import open_new_interface

        mode(value)
        db_session.add_all(
            [
                UserProfile(user_id="anna", preferred_interface=before),
                UserProfile(user_id="ben", preferred_interface="classic"),
            ]
        )
        db_session.commit()
        request = _request({"user": {"sub": "anna"}, "ui_interface": before or ""})
        with (
            patch("app.views.next_components.get_current_user", return_value={"sub": "anna"}),
            patch("app.views.next_components.get_current_owner_id", return_value="anna"),
        ):
            open_new_interface(request, db_session)
        saved = {p.user_id: p.preferred_interface for p in db_session.query(UserProfile)}
        assert saved == {"anna": after, "ben": "classic"}
        assert request.session["ui_interface"] == (after or "")

    def test_revoked_session_saves_nothing(self, mode, db_session):
        from app.views.next_components import open_new_interface

        mode("optional")
        with patch("app.views.next_components.get_current_user", return_value=None):
            response = open_new_interface(_request({"user": {"sub": "anna"}}), db_session)
        assert response.status_code == 303
        assert db_session.query(UserProfile).count() == 0


@pytest.mark.unit
class TestErrorPage:
    def test_offers_the_classic_interface_only_from_the_new_one(self, mode):
        from app.main import _error_page_context, _error_templates

        html = {}
        for value in ("optional", "default_new"):
            mode(value)
            request = _request()
            html[value] = _error_templates.TemplateResponse(request, "500.html", _error_page_context(request)).body
        assert b'href="/classic"' in html["default_new"]
        assert b'href="/classic"' not in html["optional"]

    @pytest.mark.parametrize("name", ["404.html", "500.html"])
    def test_comes_in_the_frame_of_the_interface(self, mode, name):
        from app.main import _error_page

        mode("default_new")
        assert b'data-theme="next"' in _error_page(_request(), name, 404).body
        mode("optional")
        assert b'data-theme="next"' not in _error_page(_request(), name, 404).body

    def test_appears_even_when_the_new_frame_is_broken(self, mode):
        from app.main import _error_page

        mode("default_new")
        with patch("app.views.main_nav.NEXT_PUBLIC_NAV", None), patch("app.views.main_nav.NEXT_NAV", None):
            answer = _error_page(_request(), "500.html", 500)
        assert answer.status_code == 500
        assert b'data-theme="next"' not in answer.body
        assert b'href="/classic"' in answer.body


@pytest.mark.unit
class TestProfile:
    @staticmethod
    def _as(name: str) -> MagicMock:
        request = MagicMock()
        request.session = {"user": {"preferred_username": name, "email": f"{name}@example.com"}}
        return request

    @pytest.mark.asyncio
    async def test_choice_works_both_ways_and_only_for_the_own_account(self, db_session):
        from app.api.profile import ProfileUpdateRequest, get_profile, update_profile

        anna, ben, response = self._as("anna"), self._as("ben"), MagicMock()
        result = await update_profile(ProfileUpdateRequest(preferred_interface="next"), anna, response, db_session)
        assert result.preferred_interface == anna.session["ui_interface"] == "next"
        response.delete_cookie.assert_called_once_with(key="ui_interface")
        assert (await get_profile(ben, db_session)).preferred_interface is None
        assert "ui_interface" not in ben.session

        await update_profile(ProfileUpdateRequest(preferred_interface="classic"), anna, MagicMock(), db_session)
        assert db_session.query(UserProfile).filter_by(user_id="anna").one().preferred_interface == "classic"
        result = await update_profile(ProfileUpdateRequest(preferred_interface=""), anna, MagicMock(), db_session)
        assert result.preferred_interface is None

    @pytest.mark.asyncio
    async def test_unknown_interface_is_refused(self, db_session):
        from app.api.profile import ProfileUpdateRequest, update_profile

        with pytest.raises(HTTPException) as exc:
            await update_profile(
                ProfileUpdateRequest(preferred_interface="neon"), self._as("anna"), MagicMock(), db_session
            )
        assert exc.value.status_code == 422

    def test_choice_is_shown_only_while_the_new_interface_is_offered(self, mode):
        request = _request({"user": {"sub": "a"}, "ui_design": "", "ui_upload_diagnostics": False, "ui_interface": ""})
        pages = {}
        for value in INTERFACE_MODES:
            mode(value)
            pages[value] = base.templates.TemplateResponse(
                "profile.html", {"request": request, "profile": None, "supported_languages": []}
            ).body
        assert b'id="interface"' not in pages["off"]
        assert b'id="interface"' in pages["optional"]
        assert b'id="interface"' in pages["default_new"]
