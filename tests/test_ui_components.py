"""Tests for the shared Jinja macros in frontend/templates/components/ui.html and the slim footer."""

import json
import re
from pathlib import Path

import pytest
from markupsafe import Markup

from app.views.base import templates

_FRONTEND = Path(__file__).resolve().parent.parent / "frontend"
_XSS = "<script>alert(1)</script>"
_ESCAPED = "&lt;script&gt;alert(1)&lt;/script&gt;"


def render(source: str, **context: object) -> str:
    """Render a template snippet that has the component macros imported as ``ui``."""
    template = templates.env.from_string('{% import "components/ui.html" as ui %}' + source)
    return template.render(**context)


@pytest.mark.unit
def test_page_header_renders_title_subtitle_meta_and_icon():
    html = render('{{ ui.page_header("Users", subtitle="All accounts", icon="fas fa-users", meta="v1") }}')
    assert re.search(r'<h1 class="text-2xl font-bold text-gray-900">.*Users</h1>', html, re.S)
    assert "All accounts" in html
    assert "v1" in html
    assert '<i class="fas fa-users mr-2 text-indigo-600 dark:text-indigo-300" aria-hidden="true"></i>' in html
    # No action slot without a call block.
    assert "flex-shrink-0 flex-wrap" not in html


@pytest.mark.unit
def test_page_header_action_slot_comes_from_call_block():
    html = render('{% call ui.page_header("Users") %}<a href="/new" id="act">New</a>{% endcall %}')
    assert '<a href="/new" id="act">New</a>' in html
    assert html.index("<h1") < html.index('id="act"')


@pytest.mark.unit
def test_page_header_escapes_every_argument():
    html = render("{{ ui.page_header(x, subtitle=x, icon=x, meta=x) }}", x=_XSS)
    assert "<script>" not in html
    assert html.count(_ESCAPED) == 4


@pytest.mark.unit
def test_card_renders_body_title_padding_tag_and_attrs():
    html = render(
        '{% call ui.card(title="Plan", padding="sm", tag="nav", extra_class="mt-2", attrs={"id": "c1"}) %}'
        "<p>Body</p>{% endcall %}"
    )
    assert html.startswith('<nav class="rounded-lg bg-white shadow p-4 mt-2" id="c1">')
    assert '<h2 class="mb-4 text-lg font-semibold text-gray-900">Plan</h2>' in html
    assert "<p>Body</p>" in html
    assert html.rstrip().endswith("</nav>")


@pytest.mark.unit
def test_card_falls_back_for_unknown_tag_and_padding_and_escapes():
    html = render(
        '{% call ui.card(title=x, padding="huge", tag=x, extra_class=x, attrs={"data-x": x}) %}{{ x }}{% endcall %}',
        x=_XSS,
    )
    assert html.startswith('<section class="rounded-lg bg-white shadow p-6 ')
    assert "<script>" not in html


@pytest.mark.unit
def test_link_card_renders_link_and_tone():
    html = render('{{ ui.link_card("/admin/users", "Users", description="Accounts", icon="fas fa-users") }}')
    assert '<a href="/admin/users"' in html
    assert "focus-visible:ring-2" in html
    assert "bg-indigo-50" in html
    assert 'aria-hidden="true"' in html
    assert "Users" in html and "Accounts" in html

    danger = render('{{ ui.link_card("/x", "Reset", icon="fas fa-bomb", tone="danger") }}')
    assert "bg-red-50" in danger and "bg-indigo-50" not in danger


@pytest.mark.unit
def test_link_card_escapes_every_argument():
    html = render("{{ ui.link_card(x, x, description=x, icon=x, tone=x) }}", x=_XSS)
    assert "<script>" not in html
    assert _ESCAPED in html


@pytest.mark.unit
def test_stat_tile_renders_value_label_and_optional_link():
    html = render('{{ ui.stat_tile("Files", 42, icon="fas fa-file", tone="success", hint="today") }}')
    assert html.startswith("<div")
    assert ">42</span>" in html
    assert "Files" in html and "today" in html
    assert "bg-green-100" in html
    assert 'aria-hidden="true"' in html

    linked = render('{{ ui.stat_tile("Files", 0, href="/files") }}')
    assert linked.startswith('<a href="/files"')
    assert linked.rstrip().endswith("</a>")
    assert ">0</span>" in linked


@pytest.mark.unit
def test_stat_tile_escapes_every_argument():
    html = render("{{ ui.stat_tile(x, x, icon=x, tone=x, hint=x, href=x) }}", x=_XSS)
    assert "<script>" not in html
    assert _ESCAPED in html


@pytest.mark.unit
@pytest.mark.parametrize(
    ("variant", "expected"),
    [
        ("primary", "bg-blue-600"),
        ("secondary", "border-gray-300"),
        ("danger", "bg-red-600"),
        ("nonsense", "bg-blue-600"),
    ],
)
def test_button_variants(variant, expected):
    html = render("{{ ui.button('Save', variant=variant) }}", variant=variant)
    assert html.startswith('<button type="button"')
    assert expected in html
    assert "focus-visible:ring-2" in html
    assert html.endswith("Save</button>")


@pytest.mark.unit
def test_primary_button_uses_the_one_primary_blue():
    html = render("{{ ui.button('Save') }}")
    assert "bg-blue-600" in html and "hover:bg-blue-700" in html
    assert "bg-blue-500" not in html and "bg-indigo-600" not in html


@pytest.mark.unit
def test_button_as_link_submit_disabled_icon_and_attrs():
    link = render('{{ ui.button("Open", href="/files", icon="fas fa-folder", attrs={"id": "open"}) }}')
    assert link.startswith('<a href="/files"')
    assert 'id="open"' in link
    assert '<i class="fas fa-folder" aria-hidden="true"></i>Open</a>' in link
    assert "<button" not in link

    submit = render('{{ ui.button("Go", type="submit", disabled=true, size="sm") }}')
    assert '<button type="submit"' in submit
    assert " disabled" in submit
    assert "px-3 py-1.5" in submit

    # An unknown type must not reach the attribute.
    assert '<button type="button"' in render('{{ ui.button("Go", type="image") }}')


@pytest.mark.unit
def test_button_escapes_every_argument():
    html = render("{{ ui.button(x, variant=x, href=x, icon=x, attrs={'data-x': x}) }}", x=_XSS)
    assert "<script>" not in html
    assert _ESCAPED in html
    html = render("{{ ui.button(x, type=x, icon=x, size=x) }}", x=_XSS)
    assert "<script>" not in html


@pytest.mark.unit
@pytest.mark.parametrize(
    ("tone", "expected"),
    [
        ("neutral", "bg-gray-100 text-gray-800"),
        ("success", "bg-green-100 text-green-800"),
        ("warning", "bg-yellow-100 text-yellow-800"),
        ("danger", "bg-red-100 text-red-800"),
        ("info", "bg-blue-100 text-blue-800"),
        ("nonsense", "bg-gray-100 text-gray-800"),
    ],
)
def test_badge_tones(tone, expected):
    html = render("{{ ui.badge('Active', tone=tone) }}", tone=tone)
    assert expected in html
    assert html.endswith("Active</span>")


@pytest.mark.unit
def test_badge_escapes_every_argument():
    html = render("{{ ui.badge(x, tone=x, icon=x) }}", x=_XSS)
    assert "<script>" not in html
    assert _ESCAPED in html


@pytest.mark.unit
def test_empty_state_with_and_without_action():
    plain = render('{{ ui.empty_state("Nothing here", description="Upload a file") }}')
    assert "Nothing here" in plain and "Upload a file" in plain
    assert '<i class="fas fa-inbox text-3xl text-gray-400" aria-hidden="true"></i>' in plain
    assert "mt-4" not in plain

    with_action = render(
        '{% call ui.empty_state("Nothing here") %}{{ ui.button("Upload", href="/upload") }}{% endcall %}'
    )
    assert '<a href="/upload"' in with_action


@pytest.mark.unit
def test_empty_state_picture_keeps_icon_for_other_themes():
    html = render('{{ ui.empty_state("Nothing here", image="done") }}')
    assert 'src="/static/images/art/done.webp" alt=""' in html
    assert "brand-art-fallback" in html

    unknown = render("{{ ui.empty_state('Nothing here', image=x) }}", x="../secret")
    assert "<img" not in unknown and "brand-art-fallback" not in unknown


@pytest.mark.unit
def test_empty_state_escapes_every_argument():
    html = render("{{ ui.empty_state(x, description=x, icon=x) }}", x=_XSS)
    assert "<script>" not in html
    assert html.count(_ESCAPED) == 3


@pytest.mark.unit
@pytest.mark.parametrize(
    ("tone", "role", "colour"),
    [
        ("info", "status", "bg-blue-50"),
        ("success", "status", "bg-green-50"),
        ("warning", "alert", "bg-yellow-50"),
        ("danger", "alert", "bg-red-50"),
        ("nonsense", "status", "bg-blue-50"),
    ],
)
def test_alert_tones_and_roles(tone, role, colour):
    html = render("{{ ui.alert('Saved', tone=tone, title='Done') }}", tone=tone)
    assert f'role="{role}"' in html
    assert colour in html
    assert "<p>Saved</p>" in html
    assert '<p class="font-semibold">Done</p>' in html
    assert 'aria-hidden="true"' in html


@pytest.mark.unit
def test_alert_body_from_call_block_and_role_override():
    html = render('{% call ui.alert(tone="info", role="alert") %}<p id="b">Body</p>{% endcall %}')
    assert '<p id="b">Body</p>' in html
    assert 'role="alert"' in html
    # Only the two supported roles are accepted.
    assert 'role="status"' in render('{{ ui.alert("x", role="button") }}')


@pytest.mark.unit
def test_alert_escapes_every_argument():
    html = render("{{ ui.alert(x, tone=x, title=x, role=x) }}", x=_XSS)
    assert "<script>" not in html
    assert html.count(_ESCAPED) == 2


@pytest.mark.unit
def test_trusted_markup_is_only_passed_through_when_the_caller_marks_it():
    """A caller can hand over Markup on purpose; a plain string is always escaped."""
    assert "<b>x</b>" in render("{{ ui.badge(x) }}", x=Markup("<b>x</b>"))
    assert "<b>x</b>" not in render("{{ ui.badge(x) }}", x="<b>x</b>")


@pytest.mark.unit
def test_component_file_has_no_safe_filter_and_no_concatenated_class_names():
    source = (_FRONTEND / "templates" / "components" / "ui.html").read_text(encoding="utf-8")
    source = re.sub(r"\{#.*?#\}", "", source, flags=re.S)  # comments may mention the filter
    assert "|safe" not in source.replace(" ", "")
    # Tailwind cannot see class names such as "bg-" ~ colour ~ "-600".
    assert not re.search(r'-"\s*~|~\s*"-', source)


@pytest.mark.unit
def test_footer_has_legal_links_support_and_version_only(client):
    response = client.get("/privacy")
    assert response.status_code == 200
    footer = re.search(r"<footer.*?</footer>", response.text, re.S)
    assert footer is not None
    links = re.findall(r'href="([^"]+)"', footer.group(0))
    assert links == ["/privacy", "/imprint", "/terms", "/cookies", "/license", "/attribution", "/support"]
    assert "Version " in footer.group(0)
    # The links that left the footer are still reachable from the support page.
    assert 'href="/account/delete"' in client.get("/support").text


@pytest.mark.unit
@pytest.mark.parametrize("locale", ["en", "de"])
def test_footer_strings_are_translated(locale):
    translations = json.loads((_FRONTEND / "translations" / f"{locale}.json").read_text(encoding="utf-8"))
    assert translations["footer.support"]
    assert "{version}" in translations["footer.version"]
    base = (_FRONTEND / "templates" / "base.html").read_text(encoding="utf-8")
    footer = re.search(r"<footer.*?</footer>", base, re.S).group(0)
    # Every visible text in the footer comes from a translation call.
    text_only = re.sub(r"\{\{.*?\}\}|\{%.*?%\}|<[^>]+>", "", footer, flags=re.S)
    assert text_only.strip() == ""


@pytest.mark.unit
def test_admin_overview_is_built_from_the_components(client):
    from unittest.mock import patch

    with patch("app.views.admin.get_admin_user", return_value={"id": "admin", "is_admin": True}):
        response = client.get("/admin")
    assert response.status_code == 200
    assert '<h1 class="text-2xl font-bold text-gray-900">' in response.text
    assert 'id="adminSidebarNav"' in response.text
    assert "focus-visible:ring-blue-500" in response.text


@pytest.mark.unit
def test_no_button_sets_its_type_through_attrs():
    """``attrs={"type": "submit"}`` renders a second type attribute; browsers keep the first, so nothing is sent."""
    pattern = re.compile(r"""attrs=\{[^}]*["']type["']""")
    bad = [str(path) for path in (_FRONTEND / "templates").rglob("*.html") if pattern.search(path.read_text("utf-8"))]
    assert bad == []
