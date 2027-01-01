"""The texts for the App Store (mobile/fastlane/metadata) fit Apple's limits and say who can use the app."""

from pathlib import Path

import pytest

METADATA = Path(__file__).parent.parent / "mobile" / "fastlane" / "metadata"
LIMITS = {"name": 30, "subtitle": 30, "promotional_text": 170, "keywords": 100, "description": 4000}


def read(locale: str, name: str) -> str:
    """Return one text of the listing."""
    return (METADATA / locale / f"{name}.txt").read_text(encoding="utf-8").strip()


@pytest.mark.unit
@pytest.mark.parametrize("locale", ["de-DE", "en-US"])
def test_texts_fit_apples_limits(locale: str) -> None:
    """App Store Connect refuses texts that are too long or missing."""
    for name, limit in LIMITS.items():
        assert 0 < len(read(locale, name)) <= limit, name
    for name in ("support_url", "marketing_url", "privacy_url"):
        assert read(locale, name).startswith("https://")


@pytest.mark.unit
@pytest.mark.parametrize(("locale", "word"), [("de-DE", "auf Einladung"), ("en-US", "by invitation")])
def test_description_says_that_accounts_need_an_invitation(locale: str, word: str) -> None:
    """Sign-up is closed, so nobody should install the app expecting a free account."""
    assert word in read(locale, "description")
    assert not {"dropbox", "onedrive", "google"} & set(read(locale, "keywords").split(","))
