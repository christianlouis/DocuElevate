"""Stored UTC times are rendered for the reader's time zone."""

from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from app.views.base import local_time


@pytest.mark.unit
def test_naive_and_aware_times_are_utc() -> None:
    expected = '<time datetime="2026-12-22T10:19:05+00:00" data-local-time="minutes">2026-12-22 10:19 UTC</time>'
    assert local_time(datetime(2026, 12, 22, 10, 19, 5)) == expected
    assert local_time(datetime(2026, 12, 22, 11, 19, 5, tzinfo=timezone(timedelta(hours=1)))) == expected


@pytest.mark.unit
def test_seconds_and_missing_value() -> None:
    assert ">2026-12-22 10:19:05 UTC<" in local_time(datetime(2026, 12, 22, 10, 19, 5), seconds=True)
    assert local_time(None) == ""


@pytest.mark.unit
def test_live_progress_converts_the_times_it_loads() -> None:
    """The processing page replaces its steps while a document runs; the new times are UTC again."""
    page = Path("frontend/templates/file_detail.html").read_text(encoding="utf-8")
    assert "window.showLocalTimes?.(next)" in page
    assert "window.showLocalTimes = function" in Path("frontend/static/js/common.js").read_text(encoding="utf-8")
