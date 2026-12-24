"""The start page for visitors who are not signed in (#1537): each block depends on the configuration."""

import json
import re
from pathlib import Path
from unittest.mock import patch

import pytest

from app.config import settings

TRANSLATIONS = Path(__file__).resolve().parent.parent / "frontend" / "translations"


@pytest.fixture
def hosted(monkeypatch):
    """A hosted instance with accounts, and everything optional switched off."""
    for name, value in {
        "auth_enabled": True,
        "multi_user_enabled": True,
        "home_mode": False,
        "allow_local_signup": False,
        "demo_mode": False,
        "stripe_secret_key": None,
        "tribe_billing_enabled": False,
        "ai_byok_enabled": False,
    }.items():
        monkeypatch.setattr(settings, name, value)
    return monkeypatch


def _visit(client, language: str = "en") -> str:
    with (
        patch("app.utils.setup_wizard.is_setup_required", return_value=False),
        patch("app.auth.get_current_user", return_value=None),
    ):
        response = client.get("/", headers={"Accept-Language": language}, follow_redirects=False)
    assert response.status_code == 200
    return response.text


def _main(html: str) -> str:
    return html.split("<main", 1)[1].split("</main>", 1)[0]


@pytest.mark.integration
def test_page_without_billing_demo_and_sign_up(client, hosted):
    html = _visit(client)
    assert "Get Started" not in html  # the header must not offer an account either
    page = _main(html)
    assert "Your mail, read, split and filed, where your files already are." in page
    assert 'id="front-login" href="/login"' in page
    assert 'id="front-closed"' in page
    assert 'href="/data-processors"' in page
    assert "docs/SelfHosting.md" in page
    for hidden in ("front-demo", "front-signup", "front-prices", "front-own-key", "/pricing", "One price"):
        assert hidden not in page, hidden


@pytest.mark.integration
def test_demo_button_needs_demo_mode(client, hosted):
    hosted.setattr(settings, "demo_mode", True)
    page = _main(_visit(client))
    assert 'id="front-demo" href="/demo"' in page
    assert "front-signup" not in page


@pytest.mark.integration
def test_open_sign_up_without_a_trial_promises_none(client, hosted):
    hosted.setattr(settings, "allow_local_signup", True)
    page = _main(_visit(client))
    assert re.search(r'id="front-signup"[^>]*>Create an account<', page)
    assert "front-closed" not in page
    assert "Start free" not in page


@pytest.mark.integration
def test_open_sign_up_names_the_trial_of_the_plan(client, hosted):
    hosted.setattr(settings, "allow_local_signup", True)
    hosted.setattr(settings, "tribe_billing_enabled", True)
    page = _main(_visit(client))
    assert re.search(r'id="front-signup"[^>]*>Start free for 30 days<', page)
    assert "front-prices" not in page  # nobody can pay yet


@pytest.mark.integration
def test_prices_come_from_the_catalogue(client, hosted):
    hosted.setattr(settings, "stripe_secret_key", "sk_test_x")
    page = _main(_visit(client))
    assert "€5.99" in page and 'href="/pricing"' in page
    assert "One price for your Tribe" not in page  # plans still belong to single accounts
    hosted.setattr(settings, "tribe_billing_enabled", True)
    page = _main(_visit(client, "de"))
    assert "5,99&nbsp;€" in page
    assert "Ein Preis für deinen Tribe" in page


@pytest.mark.integration
def test_own_ai_key_needs_its_switch(client, hosted):
    hosted.setattr(settings, "ai_byok_enabled", True)
    assert "front-own-key" in _visit(client)


@pytest.mark.integration
def test_german_page_has_no_english_text(client, hosted):
    for name in ("allow_local_signup", "demo_mode", "tribe_billing_enabled", "ai_byok_enabled"):
        hosted.setattr(settings, name, True)
    hosted.setattr(settings, "feature_tax_and_deadlines", True)
    hosted.setattr(settings, "stripe_secret_key", "sk_test_x")
    page = _main(_visit(client, "de")) + _main(client.get("/self-employed", headers={"Accept-Language": "de"}).text)
    english, german = (
        {
            key: value
            for key, value in json.loads((TRANSLATIONS / f"{locale}.json").read_text(encoding="utf-8")).items()
            if key.startswith(("front.", "self_employed."))
        }
        for locale in ("en", "de")
    )
    assert english.keys() == german.keys()
    assert "front." not in page and "self_employed." not in page  # no untranslated key
    for key, text in english.items():
        assert german[key] != text, key
        assert text.split("{")[0] not in page, key


@pytest.mark.integration
def test_signed_in_people_and_single_user_mode_get_the_task_cards(client, hosted):
    hosted.setattr(settings, "auth_enabled", False)
    with patch("app.utils.setup_wizard.is_setup_required", return_value=False):
        page = client.get("/").text
    assert 'id="start-tasks"' in page
    assert "front-heading" not in page


@pytest.mark.integration
def test_self_employed_page_exists_only_with_the_tax_pages(client, hosted):
    hosted.setattr(settings, "feature_tax_and_deadlines", False)
    assert client.get("/self-employed").status_code == 404
    assert "/self-employed" not in _visit(client)
    hosted.setattr(settings, "feature_tax_and_deadlines", True)
    assert 'href="/self-employed"' in _visit(client)
    page = client.get("/self-employed", headers={"Accept-Language": "en"})
    assert page.status_code == 200
    assert "It does no bookkeeping" in page.text
    assert "not yet checked with a real import" in page.text
    hosted.setattr(settings, "home_mode", True)
    assert client.get("/self-employed").status_code == 404
