"""Settings page in six sections, common settings first, the rest behind "Advanced" (#1415)."""

import base64
import json
import re
from collections import Counter

import pytest
from itsdangerous import TimestampSigner

from app.utils.settings_sections import COMMON_KEYS, MAX_COMMON, SECTIONS, section_of_category
from app.utils.settings_service import SETTING_METADATA, get_settings_by_category

_SESSION_SECRET = "test_secret_key_for_testing_must_be_at_least_32_characters_long"
_ADMIN = {"id": "admin", "sub": "admin", "email": "admin@example.com", "is_admin": True}


def _cookie(user: dict) -> str:
    data = base64.b64encode(json.dumps({"user": user}).encode()).decode("utf-8")
    return TimestampSigner(_SESSION_SECRET).sign(data).decode("utf-8")


@pytest.mark.unit
def test_every_category_belongs_to_exactly_one_section():
    counts = Counter(category for section in SECTIONS for category in section.categories)
    assert all(n == 1 for n in counts.values()), counts
    categories = {meta["category"] for meta in SETTING_METADATA.values()}
    assert categories <= set(counts), categories - set(counts)


@pytest.mark.unit
def test_no_section_shows_more_than_a_screenful_of_common_settings():
    for section in SECTIONS:
        assert 0 < len(section.common) <= MAX_COMMON, section.key


@pytest.mark.unit
def test_common_settings_exist_and_sit_in_their_own_section():
    for section in SECTIONS:
        for key in section.common:
            assert key in SETTING_METADATA, key
            assert section_of_category(SETTING_METADATA[key]["category"]) == section.key, key


@pytest.mark.unit
def test_section_page_renders_and_search_still_covers_every_setting(client):
    client.cookies.set("session", _cookie(_ADMIN))
    response = client.get("/admin/settings/ai")
    assert response.status_code == 200
    text = response.text
    assert 'aria-current="page"' in text
    # Every setting is still on the page for the search, advanced ones carry a marker.
    shown = {key for keys in get_settings_by_category().values() for key in keys}
    keys = set(re.findall(r'data-setting-key="([^"]+)"', text))
    assert keys == shown
    advanced = set(re.findall(r'data-setting-key="([^"]+)"\s+data-advanced="true"', text))
    assert advanced == shown - COMMON_KEYS
    for section in SECTIONS:
        assert f'href="/admin/settings/{section.key}"' in text


@pytest.mark.unit
def test_default_page_and_old_address_still_work(client):
    client.cookies.set("session", _cookie(_ADMIN))
    assert client.get("/admin/settings").status_code == 200
    assert client.get("/admin/settings/audit-log").status_code == 200
    assert client.get("/admin/settings/nope").status_code == 404


@pytest.mark.unit
def test_section_page_is_for_admins_only(client):
    client.cookies.set("session", _cookie({"id": "u", "sub": "u", "email": "u@example.com", "is_admin": False}))
    response = client.get("/admin/settings/ai", follow_redirects=False)
    assert response.status_code in (302, 303, 403)
