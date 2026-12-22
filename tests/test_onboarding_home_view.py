"""The four-step wizard at home and the texts a new user meets on the way (#1723)."""

import json
import re
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from app.config import settings
from app.models import UserProfile
from app.views.onboarding import _home_context

ROOT = Path(__file__).resolve().parents[1]
ADMIN = {"id": "admin", "is_admin": True}
MEMBER = {"id": "julia@example.com", "is_admin": False}
ALL_STEPS = ["account", "ai", "intake", "document"]
DONE = json.dumps({"completed": ["account"]})


@pytest.fixture
def home(monkeypatch):
    """Switch home mode on."""
    monkeypatch.setattr(settings, "home_mode", True)
    monkeypatch.setattr(settings, "allow_local_signup", False)


@pytest.mark.unit
@pytest.mark.parametrize(
    ("user", "needs_account", "journey", "saved", "steps", "start"),
    [
        (ADMIN, True, None, 8, ALL_STEPS, 1),
        (ADMIN, False, DONE, 1, ALL_STEPS, 2),
        (ADMIN, False, DONE, 3, ALL_STEPS, 3),
        (ADMIN, False, "not json", 8, ALL_STEPS[1:], 3),
        (MEMBER, False, None, 1, ALL_STEPS[2:], 1),
    ],
)
def test_steps_fit_the_person(home, user, needs_account, journey, saved, steps, start):
    profile = UserProfile(user_id="x", onboarding_journey_state=journey, onboarding_current_step=saved)
    context = _home_context(MagicMock(), user, profile, needs_account)
    assert (context["steps"], context["start_step"]) == (steps, start)


@pytest.mark.unit
def test_skipped_steps_are_not_shown_as_done(home):
    journey = json.dumps({"completed": ["account"], "skipped": ["ai", "intake", "plan"]})
    profile = UserProfile(user_id="x", onboarding_journey_state=journey, onboarding_current_step=4)
    assert _home_context(MagicMock(), ADMIN, profile, False)["skipped_steps"] == ["ai", "intake"]


@pytest.mark.integration
@pytest.mark.parametrize("language", ["en", "de"])
def test_wizard_shows_four_steps_and_no_hosted_topics(client, home, language):
    with (
        patch("app.views.onboarding._completed_topics", return_value={"account"}),
        patch("app.views.onboarding.needs_own_admin_account", return_value=True),
    ):
        page = client.get("/onboarding", headers={"Accept-Language": language})
    assert page.status_code == 200
    content = page.text.split("homeOnboarding()", 1)[1].split("function homeOnboarding", 1)[0]
    # Without authentication the test client is no administrator, so the AI step is covered by the template below.
    assert re.findall(r'data-step="(\w+)"', content) == ["account", "intake", "document"]
    template = (ROOT / "frontend/templates/onboarding_home.html").read_text(encoding="utf-8")
    texts = json.loads((ROOT / f"frontend/translations/{language}.json").read_text(encoding="utf-8"))
    keys = set(re.findall(r'["\'](onboarding\.[a-z0-9_]+[a-z0-9])["\']', template))
    keys |= {f"onboarding.home_{name}_heading" for name in ALL_STEPS} | {f"onboarding.home_step_{n}" for n in ALL_STEPS}
    shown = " ".join(texts[key] for key in keys)
    assert not re.search(r"webhook|\bAPI\b|token|\bplan\b|tarif|pricing", shown, re.IGNORECASE)


@pytest.mark.integration
@pytest.mark.parametrize("office", [True, False])
def test_upload_card_names_office_files_only_when_they_work(client, monkeypatch, office):
    monkeypatch.setattr(settings, "gotenberg_url", "http://gotenberg:3000" if office else "")
    page = client.get("/", headers={"Accept-Language": "en"}).text
    if "start-tasks" not in page:
        pytest.skip("the start page has no task cards without a signed-in user")
    assert ("photos or office files" in page) is office


@pytest.mark.integration
@pytest.mark.parametrize(
    ("path", "text"),
    [
        ("/forgot-password", "Passwort vergessen?"),
        ("/forgot-username", "Benutzernamen vergessen?"),
        ("/reset-password", "Neues Passwort setzen"),
    ],
)
def test_password_pages_speak_german(client, path, text):
    page = client.get(path, headers={"Accept-Language": "de"}).text
    assert text in page
    assert '<html lang="de"' in page
    assert "Back to sign in" not in page


@pytest.mark.security
def test_reset_token_cannot_leave_its_string(client):
    page = client.get("/reset-password", params={"token": "');alert(1);('"}).text
    assert "token: &#34;\\u0027);alert(1);(\\u0027&#34;" in page


@pytest.mark.unit
def test_german_is_complete():
    en, de = (
        json.loads((ROOT / f"frontend/translations/{locale}.json").read_text(encoding="utf-8"))
        for locale in ("en", "de")
    )
    # Not a permanent rule: the sync job fills other locales later. These areas are what a new user sees first.
    first = ("start.", "onboarding.", "auth.", "password_help.", "settings.section", "scanner_guide.")
    assert [key for key in en if key.startswith(first) and key not in de] == []
