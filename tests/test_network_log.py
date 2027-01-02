"""The log beside browser tests says what changed the network of the CI machine (#2047)."""

import logging
import time
from pathlib import Path

import pytest

from tests.browser import log_network_changes

pytestmark = pytest.mark.unit


@pytest.mark.parametrize("ci", [True, False])
def test_a_change_of_the_network_is_logged_in_ci(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, ci: bool
) -> None:
    command = tmp_path / "ip"
    command.write_text("#!/bin/sh\necho '3: docker0 state DOWN'\nexec sleep 30\n")
    command.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path), prepend=":")
    monkeypatch.setenv("CI", "true") if ci else monkeypatch.delenv("CI", raising=False)
    started = time.monotonic()
    with caplog.at_level(logging.WARNING), log_network_changes():
        while ci and not caplog.messages and time.monotonic() - started < 10:
            time.sleep(0.01)
    assert caplog.messages == (["Network of this machine changed: 3: docker0 state DOWN"] if ci else [])
    assert time.monotonic() - started < 10  # the monitor ends with the browser
