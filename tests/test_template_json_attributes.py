"""JSON inside double-quoted HTML attributes must be escaped (#1721).

``tojson`` leaves the double quotes of strings, lists and objects as they are.  Inside ``x-data="..."`` the first one
ends the attribute, so Alpine gets half an expression and the whole page stays empty.  ``tojson | forceescape`` writes
them as ``&#34;``, which the browser turns back into quotes.
"""

import re
from html.parser import HTMLParser
from pathlib import Path

import pytest
from jinja2 import Environment

TEMPLATES = Path(__file__).resolve().parents[1] / "frontend" / "templates"

_SCRIPT = re.compile(r"<script\b.*?</script>", re.DOTALL | re.IGNORECASE)
# A double-quoted attribute value; Jinja expressions, statements and comments in it may contain quotes of their own.
_ATTRIBUTE = re.compile(r'[\w:@.-]+="((?:\{\{.*?\}\}|\{%.*?%\}|\{#.*?#\}|[^"])*)"', re.DOTALL)
# An attribute handed to a component macro: ``attrs={"x-data": "page(" ~ (value | tojson) ~ ")"}``.
_MACRO_ATTRIBUTE = re.compile(r"""^\s*["'](?:x-|:|@|on|data-)[\w:.-]*["']\s*:.*$""", re.MULTILINE)
_UNESCAPED = re.compile(r"\|\s*tojson\b(?!\s*\|\s*forceescape\b)")


def _unescaped_attributes(source: str) -> list[str]:
    """Return the double-quoted attributes of *source* that contain ``tojson`` without ``forceescape``."""
    markup = _SCRIPT.sub("", source)
    found = [match.group(0) for match in _ATTRIBUTE.finditer(markup) if _UNESCAPED.search(match.group(1))]
    return found + [match.group(0) for match in _MACRO_ATTRIBUTE.finditer(markup) if _UNESCAPED.search(match.group(0))]


@pytest.mark.unit
def test_no_template_puts_raw_json_into_a_double_quoted_attribute():
    found = {
        str(path.relative_to(TEMPLATES)): attributes
        for path in sorted(TEMPLATES.rglob("*.html"))
        if (attributes := _unescaped_attributes(path.read_text(encoding="utf-8")))
    }
    assert not found, f"Use 'tojson | forceescape' in these attributes: {found}"


@pytest.mark.unit
def test_the_check_finds_the_broken_pattern_and_accepts_the_escaped_one():
    assert _unescaped_attributes("""<div x-data="page({{ (lang | default('en')) | tojson }})">""")
    assert _unescaped_attributes('<p x-text="a ? {{ _("x")|tojson }} : 1"></p>')
    assert _unescaped_attributes("""  "x-data": "page(" ~ (lang | tojson) ~ ")",""")
    assert not _unescaped_attributes('<div x-data="page({{ lang | tojson | forceescape }})">')
    assert not _unescaped_attributes('<script>const a = "x=" + {{ lang | tojson }};</script>')


@pytest.mark.unit
def test_escaped_json_reaches_the_browser_unchanged():
    values: list[str | None] = []

    class Parser(HTMLParser):
        def handle_starttag(self, tag, attrs):
            values.append(dict(attrs)["x-data"])

    template = Environment(autoescape=True).from_string('<div x-data="page({{ value | tojson | forceescape }})">')
    Parser().feed(template.render(value={"title": 'Anna\'s "tax" folder'}))
    assert values == ['page({"title": "Anna\\u0027s \\"tax\\" folder"})']
