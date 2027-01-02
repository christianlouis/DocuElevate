"""Start an installed Chrome or Chromium for tests that need a real browser."""

import logging
import os
import shutil
import subprocess
import threading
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
def log_network_changes() -> Iterator[None]:
    """Log every change of an address, link or route of the machine while a browser runs in CI.

    Chrome aborts all requests, also those to 127.0.0.1, with ``net::ERR_NETWORK_CHANGED`` when one happens (#2047).
    """
    command = shutil.which("ip")
    if not os.environ.get("CI") or not command:
        yield
        return
    monitor = subprocess.Popen(  # noqa: S603 - fixed arguments, no shell
        [command, "-o", "monitor", "link", "address", "route"],
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
    )

    def read() -> None:
        for line in monitor.stdout:
            logger.warning("Network of this machine changed: %s", line.strip())

    reader = threading.Thread(target=read, daemon=True)
    reader.start()
    try:
        yield
    finally:
        monitor.terminate()
        monitor.wait(timeout=5)
        reader.join(timeout=5)
        monitor.stdout.close()


@contextmanager
def launch_browser() -> Iterator:
    """Yield a browser. Without one the test is skipped, except in CI, where it must run."""
    sync_api = pytest.importorskip("playwright.sync_api")
    with log_network_changes(), sync_api.sync_playwright() as playwright:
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
