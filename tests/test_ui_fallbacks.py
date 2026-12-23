"""Counting how often the new interface gave way to the classic one (#1760)."""

from types import SimpleNamespace
from unittest.mock import patch

import pytest

from app.config import settings
from app.utils import ui_fallbacks
from app.utils.ui_fallbacks import RENDER, RESCUE, count_fallback, recent_fallbacks
from tests.next_pages import signed_in


class FakeRedis:
    def __init__(self) -> None:
        self.values: dict[str, int] = {}

    def hincrby(self, key: str, name: str, amount: int) -> None:
        self.values[name] = self.values.get(name, 0) + amount

    def expire(self, key: str, seconds: int) -> None:
        assert seconds == ui_fallbacks.KEEP_SECONDS

    def hgetall(self, key: str) -> dict[str, str]:
        return {name: str(count) for name, count in self.values.items()}


@pytest.fixture
def store(monkeypatch):
    fake = FakeRedis()
    monkeypatch.setattr(ui_fallbacks, "_client", lambda: fake)
    monkeypatch.setattr(ui_fallbacks, "settings", SimpleNamespace(version="1.2.10"))
    return fake


@pytest.mark.unit
class TestCounting:
    def test_per_release_newest_first(self, store, monkeypatch):
        for version in ("1.2.9", "1.2.11", "1.2.10"):
            monkeypatch.setattr(ui_fallbacks.settings, "version", version)
            count_fallback(RENDER, "start.html")
        count_fallback(RESCUE)
        count_fallback(RENDER, "start.html")
        found = recent_fallbacks(2)
        assert [(one.version, one.rescues, one.pages) for one in found] == [
            ("1.2.10", 1, {"start.html": 2}),
            ("1.2.11", 0, {"start.html": 1}),
        ]

    def test_nothing_happened(self, store):
        assert [(one.version, one.rescues, one.pages) for one in recent_fallbacks()] == [("1.2.10", 0, {})]

    def test_without_redis(self):
        with patch.object(ui_fallbacks, "_client", side_effect=OSError):
            count_fallback(RESCUE)
            assert recent_fallbacks() is None


@pytest.mark.integration
class TestPages:
    @pytest.mark.parametrize(("mode", "expected"), [("optional", {"1.2.10|rescue|": 1}), ("off", {})])
    def test_report_keeps_nothing_about_the_visitor(self, client, store, monkeypatch, mode, expected):
        monkeypatch.delenv("UI_INTERFACE_MODE", raising=False)
        monkeypatch.setattr(settings, "ui_interface_mode", mode)
        with signed_in(client, "anna"):
            assert client.post("/interface/rescued").status_code == 204
        assert store.values == expected

    def test_status_page_shows_them_only_while_the_interface_is_offered(self, client, store, monkeypatch):
        monkeypatch.delenv("UI_INTERFACE_MODE", raising=False)
        store.values = {"1.2.10|render|start.html": 3, "1.2.10|rescue|": 2}
        with patch("app.views.status._require_admin", return_value={"id": "admin", "is_admin": True}):
            for mode, shown in (("optional", True), ("off", False)):
                monkeypatch.setattr(settings, "ui_interface_mode", mode)
                html = client.get("/admin/status").text
                assert ("start.html 3" in html) == shown
                assert ("2 times “Something is stuck here”" in html) == shown
