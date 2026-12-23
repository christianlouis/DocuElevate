"""Start an installed Chrome or Chromium for tests that need a real browser."""

import os
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import pytest

CHROMIUM = Path(os.environ.get("TEST_CHROMIUM", "/opt/pw-browsers/chromium"))


@contextmanager
def launch_browser() -> Iterator:
    """Yield a browser. Without one the test is skipped, except in CI, where it must run."""
    sync_api = pytest.importorskip("playwright.sync_api")
    with sync_api.sync_playwright() as playwright:
        options = {"executable_path": str(CHROMIUM)} if CHROMIUM.exists() else {"channel": "chrome"}
        try:
            browser = playwright.chromium.launch(**options)
        except sync_api.Error as exc:
            if os.environ.get("CI"):
                raise
            pytest.skip(f"No browser for Playwright: {type(exc).__name__}")
        try:
            yield browser
        finally:
            browser.close()
