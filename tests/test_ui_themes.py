"""Tests for UI themes (UI_THEME setting, data-theme attribute, theme stylesheet)."""

import re
from pathlib import Path

import pytest

from app.config import settings
from app.utils.settings_service import SETTING_METADATA
from app.views.base import DEFAULT_UI_THEME, UI_THEMES, resolve_ui_theme

FRONTEND = Path(__file__).resolve().parent.parent / "frontend"


@pytest.mark.unit
class TestThemeSetting:
    def test_default_is_docuelevate(self):
        assert settings.ui_theme == "docuelevate"
        assert DEFAULT_UI_THEME == "docuelevate"

    def test_metadata_options_match_known_themes(self):
        meta = SETTING_METADATA["ui_theme"]
        assert meta["category"] == "UI"
        assert meta["sensitive"] is False
        assert meta["restart_required"] is False
        assert tuple(meta["options"]) == UI_THEMES

    @pytest.mark.parametrize("value", ["docuelevate", "calm", "paper", "precision", "classic", " Paper "])
    def test_resolve_known_theme(self, value):
        assert resolve_ui_theme(value) == value.strip().lower()

    @pytest.mark.parametrize("value", [None, "", "neon", '"><script>alert(1)</script>', 42])
    def test_resolve_unknown_falls_back_to_default(self, value):
        assert resolve_ui_theme(value) == DEFAULT_UI_THEME


@pytest.mark.unit
class TestThemeStylesheet:
    def test_every_theme_except_classic_has_a_block(self):
        css = (FRONTEND / "themes.css").read_text(encoding="utf-8")
        for name in UI_THEMES:
            if name == "classic":
                assert f'data-theme="{name}"' not in css
            else:
                assert f'html[data-theme="{name}"] {{' in css

    def test_input_css_imports_themes(self):
        assert '@import "./themes.css";' in (FRONTEND / "input.css").read_text(encoding="utf-8")

    def test_fonts_are_self_hosted(self):
        css = (FRONTEND / "themes.css").read_text(encoding="utf-8")
        assert "fonts.googleapis" not in css
        for line in css.splitlines():
            if "url(" in line:
                font = line.split('url("/static/fonts/')[1].split('"')[0]
                assert (FRONTEND / "static" / "fonts" / font).is_file(), font

    def test_theme_lists_agree(self):
        """JS, anti-flash scripts and Python must know the same theme names."""
        pattern = "|".join(UI_THEMES)
        assert f"/^({pattern})$/" in (FRONTEND / "templates" / "base.html").read_text(encoding="utf-8")
        js = (FRONTEND / "static" / "js" / "common.js").read_text(encoding="utf-8")
        assert "var UI_THEMES = [" + ", ".join(f"'{t}'" for t in UI_THEMES) + "];" in js


@pytest.mark.unit
class TestBrandArt:
    def test_every_used_picture_exists(self):
        used: set[str] = set()
        for template in (FRONTEND / "templates").rglob("*.html"):
            html = template.read_text(encoding="utf-8")
            used.update(re.findall(r"/static/images/art/([\w-]+)\.webp", html))
            used.update(re.findall(r'empty_state\(.*image="([\w-]+)"', html))
        assert {"hero", "404", "empty", "done", "error"} <= used
        for name in used:
            assert (FRONTEND / "static" / "images" / "art" / f"{name}.webp").is_file(), name

    def test_pictures_show_only_in_the_brand_theme(self):
        css = (FRONTEND / "themes.css").read_text(encoding="utf-8")
        assert ".brand-art {\n  display: none;" in css
        assert 'html[data-theme="docuelevate"] .brand-art {\n  display: block;' in css

    def test_sign_in_pages_load_no_stylesheet_from_a_cdn(self):
        for name in ("login", "forgot_password", "forgot_username", "password_reset_form", "verify_email_sent"):
            html = (FRONTEND / "templates" / f"{name}.html").read_text(encoding="utf-8")
            assert "tailwindcss@" not in html, name
            assert "/static/styles.css" in html, name


@pytest.mark.integration
class TestThemeHtml:
    def test_base_template_carries_theme(self, client):
        response = client.get("/about")
        assert response.status_code == 200
        assert b'data-theme="docuelevate"' in response.content
        assert b'data-theme-default="docuelevate"' in response.content
        assert b"uiTheme" in response.content

    def test_unknown_setting_value_is_not_rendered(self, client, monkeypatch):
        monkeypatch.setattr(settings, "ui_theme", '"><b>x</b>')
        response = client.get("/about")
        assert response.status_code == 200
        assert b"<b>x</b>" not in response.content
        assert b'data-theme="docuelevate"' in response.content

    def test_configured_theme_is_rendered(self, client, monkeypatch):
        monkeypatch.setattr(settings, "ui_theme", "paper")
        response = client.get("/about")
        assert b'data-theme="paper"' in response.content


@pytest.mark.unit
@pytest.mark.parametrize(
    "template",
    [
        "login.html",
        "signup.html",
        "forgot_password.html",
        "forgot_username.html",
        "password_reset_form.html",
        "verify_email_sent.html",
        "billing_success.html",
        "shared_link_view.html",
    ],
)
def test_standalone_pages_carry_theme(template):
    """Pages that do not extend base.html set the theme themselves."""
    html = (FRONTEND / "templates" / template).read_text(encoding="utf-8")
    assert "data-theme=\"{{ ui_theme | default('docuelevate') }}\"" in html
    assert "localStorage.getItem('uiTheme')" in html


@pytest.mark.unit
class TestAccountPreferences:
    def test_hydrate_reads_profile(self, db_session, monkeypatch):
        from unittest.mock import MagicMock

        from app.models import UserProfile
        from app.views import base

        db_session.add(UserProfile(user_id="ui-user", preferred_design="paper", preferred_theme="dark"))
        db_session.commit()
        monkeypatch.setattr(base, "SessionLocal", lambda: db_session)
        monkeypatch.setattr(db_session, "close", lambda: None)
        req = MagicMock()
        req.session = {}
        base._hydrate_ui_prefs_from_db(req, {"sub": "ui-user"})
        assert req.session == {
            "ui_design": "paper",
            "ui_color_scheme": "dark",
            "ui_interface": "",
            "ui_upload_diagnostics": False,
        }

    def test_hydrate_without_profile_marks_defaults(self, db_session, monkeypatch):
        from unittest.mock import MagicMock

        from app.views import base

        monkeypatch.setattr(base, "SessionLocal", lambda: db_session)
        monkeypatch.setattr(db_session, "close", lambda: None)
        req = MagicMock()
        req.session = {}
        base._hydrate_ui_prefs_from_db(req, "nobody")
        assert req.session == {
            "ui_design": "",
            "ui_color_scheme": "",
            "ui_interface": "",
            "ui_upload_diagnostics": False,
        }

    def test_hydrate_ignores_missing_user(self):
        from unittest.mock import MagicMock

        from app.views import base

        req = MagicMock()
        req.session = {}
        base._hydrate_ui_prefs_from_db(req, {})
        assert req.session == {}

    def test_base_template_reads_account_attributes_first(self):
        html = (FRONTEND / "templates" / "base.html").read_text(encoding="utf-8")
        assert "data-theme-account=" in html
        assert "data-color-scheme-account=" in html
        assert "var scheme = accountScheme || (signedIn ? '' : stored) || serverDefault;" in html
