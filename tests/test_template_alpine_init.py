"""Alpine calls ``init()`` of a component by itself; a template must not call it a second time (#1896)."""

import re
from pathlib import Path

import pytest

TEMPLATES = Path(__file__).resolve().parent.parent / "frontend" / "templates"
CALLS_INIT = re.compile(r"""x-init\s*=\s*(["'])(?:(?!\1).)*?(?<![\w.$])(?:this\.)?init\(""", re.DOTALL)


@pytest.mark.unit
def test_no_template_calls_init_itself():
    """Every load in ``init()`` would run twice, and a late second answer can overwrite what the person typed."""
    found = [
        f"{path.relative_to(TEMPLATES)}:{html.count(chr(10), 0, match.start()) + 1}"
        for path in sorted(TEMPLATES.rglob("*.html"))
        for html in [path.read_text(encoding="utf-8")]
        for match in CALLS_INIT.finditer(html)
    ]
    assert not found, f"Remove init() from x-init, Alpine calls it by itself: {', '.join(found)}"


@pytest.mark.unit
@pytest.mark.parametrize(
    ("html", "matches"),
    [
        ('<div x-data="a()" x-init="init()">', True),
        ('<div x-data="a()" x-init="init(); load()">', True),
        ("<div x-data='a()' x-init='load(); init()'>", True),
        ('<div x-data="a()" x-init="load()">', False),
        ('<div x-data="a()" x-init="chart.init()">', False),
        ('<div x-data="a()" x-init="reinit()">', False),
    ],
)
def test_pattern(html, matches):
    assert bool(CALLS_INIT.search(html)) is matches
