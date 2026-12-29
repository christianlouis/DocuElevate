"""Start an installed Chrome or Chromium for tests that need a real browser."""

import logging
import os
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import pytest

logger = logging.getLogger(__name__)

CHROMIUM = Path(os.environ.get("TEST_CHROMIUM", "/opt/pw-browsers/chromium"))


def _address(request) -> str:
    """Return the address without its query, which may hold a sign-in code."""
    return f"{request.method} {request.url.partition('?')[0]}"


def report_requests(context) -> None:
    """Log the failed requests of *context* at once and the unanswered ones when it closes."""
    waiting: dict = {}

    def failed(request) -> None:
        waiting.pop(request, None)
        logger.info("Browser request failed: %s (%s)", _address(request), request.failure)

    def closed(_context) -> None:
        for request, since in waiting.items():
            logger.warning("Browser request unanswered for %.1f s: %s", time.monotonic() - since, _address(request))

    context.on("request", lambda request: waiting.__setitem__(request, time.monotonic()))
    context.on("requestfinished", lambda request: waiting.pop(request, None))
    context.on("requestfailed", failed)
    context.on("close", closed)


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
        browser.on("context", report_requests)
        try:
            yield browser
        finally:
            browser.close()
