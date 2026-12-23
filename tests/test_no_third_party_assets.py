"""Pages load scripts, styles, fonts and pictures from the installation itself, not from a CDN (#1542)."""

import os
import re
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.tasks import upload_to_user_integration as delivery
from app.utils.i18n import SUPPORTED_LANGUAGES

_FRONTEND = Path(__file__).resolve().parents[1] / "frontend"
_LOADED = re.compile(r"""<(?:script|img|iframe|link)\b[^>]*?(?:src|href)\s*=\s*["'](https?://[^"'/]+)[^>]*>""", re.S)

# Loaded only after the operator or the user switched the service on.
_OPTIONAL = {("sentry.html", "https://browser.sentry-cdn.com")}


def test_templates_load_nothing_from_other_hosts() -> None:
    found = set()
    for template in (_FRONTEND / "templates").rglob("*.html"):
        for match in _LOADED.finditer(template.read_text("utf-8")):
            if 'rel="canonical"' not in match.group(0):
                found.add((template.name, match.group(1)))
    assert found == _OPTIONAL


def test_every_vendored_file_named_in_a_template_exists() -> None:
    for template in (_FRONTEND / "templates").rglob("*.html"):
        for path in re.findall(r"""["'](/static/vendor/[^"'{]+)["']""", template.read_text("utf-8")):
            assert (_FRONTEND / path.lstrip("/")).is_file(), f"{template.name}: {path}"


def test_every_language_has_its_flag() -> None:
    folder = _FRONTEND / "static/vendor/flag-icons/7.3.2"
    css = (folder / "css/flag-icons.min.css").read_text("utf-8")
    for language in SUPPORTED_LANGUAGES:
        assert f".fi-{language['flag']}{{" in css
        assert (folder / f"flags/4x3/{language['flag']}.svg").is_file()


def test_litellm_keeps_its_own_price_list() -> None:
    """Importing LiteLLM would otherwise download a list from GitHub."""
    code = "import app.utils.ai_provider, os; print(os.environ['LITELLM_LOCAL_MODEL_COST_MAP'])"
    env = {k: v for k, v in os.environ.items() if k != "LITELLM_LOCAL_MODEL_COST_MAP"}
    result = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, env=env, check=True)  # noqa: S603
    assert result.stdout.splitlines()[-1] == "True"


@pytest.mark.parametrize(
    ("base", "host", "expected"),
    [
        ("https://docs.example.org/", "localhost", "https://docs.example.org"),
        (None, "docs.example.org", "https://docs.example.org"),
        (None, "localhost", None),
        (None, "localhost:8000", None),
    ],
)
def test_mails_link_to_this_installation(
    monkeypatch: pytest.MonkeyPatch, base: str | None, host: str, expected: str | None
) -> None:
    monkeypatch.setattr(delivery, "settings", SimpleNamespace(public_base_url=base, external_hostname=host))
    assert delivery._own_address() == expected
