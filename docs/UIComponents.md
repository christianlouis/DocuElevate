# UI Components

Shared Jinja macros for the web UI live in `frontend/templates/components/ui.html`.
Use them for new pages and when you touch an existing page, so that headers, cards and buttons look the same everywhere.
The admin area (`admin/_layout.html`, `admin/overview.html`) and the account area (`account/_layout.html`) use them.

```jinja
{% import "components/ui.html" as ui %}
```

Put the import inside the block that uses it (for example at the top of `{% block content %}`).

## Colours

| Purpose | Classes |
|---|---|
| Primary action (the one primary blue) | `bg-blue-600`, hover `bg-blue-700`, focus ring `ring-blue-500` |
| Text link | `text-blue-600 dark:text-blue-400 hover:underline` |
| Accent for navigation, active entries and icon chips | `text-indigo-600`, `bg-indigo-50`, active text `text-indigo-700` |
| Destructive action | `bg-red-600`, hover `bg-red-700`, focus ring `ring-red-500` |
| Success / warning / danger / info tints | `green` / `yellow` / `red` / `blue`, as `-50` (alert) or `-100` (badge) background with `-800` text |
| Surface | `bg-white` card on the grey page background, `shadow`, `rounded-lg` |
| Text | title `text-gray-900`, body `text-gray-700`, secondary `text-gray-500`, meta `text-gray-400` |

Do not use `bg-blue-500` or `bg-indigo-600` for a primary button.

Dark mode: `frontend/input.css` switches the grey surfaces, grey text and the `-50`/`-100` tints when `<html>` has the class `dark`. Stay with the classes above and dark mode works without extra code. Add a `dark:` variant only for a colour those rules do not cover.

## Headings and spacing

| Element | Classes |
|---|---|
| Page title (`h1`, one per page) | `text-2xl font-bold text-gray-900` |
| Card or section title (`h2`) | `text-lg font-semibold text-gray-900` |
| Group label above a grid | `text-sm font-semibold uppercase tracking-wider text-gray-500` |
| Body text | `text-sm` |

| Spacing | Value |
|---|---|
| Below the page header | `mb-6` |
| Between sections | `mb-8` |
| Grid gap | `gap-4` |
| Card padding | `p-6` (`md`, default), `p-4` (`sm`, tiles), `p-3` (`xs`, menus) |
| Button padding | `px-4 py-2` (`md`), `px-3 py-1.5` (`sm`) |

## Rules

- Macro arguments are autoescaped. Pass plain strings, and never add `|safe` to data that comes from a user, the database or an API.
- `href` values are escaped but not checked. Pass only paths or URLs you built yourself.
- Icons are Font Awesome classes (`"fas fa-users"`). They are rendered with `aria-hidden="true"`, so the text must carry the meaning.
- All user-visible text goes through `_()` before it reaches a macro.
- Tailwind finds classes by scanning the templates. Inside a macro, write full class names in a mapping. Do not build them from parts (`"bg-" ~ colour ~ "-600"` is not found).

## Macros

### Page header

`page_header(title, subtitle=None, icon=None, meta=None)`; the optional `{% call %}` body holds the actions on the right.

```jinja
{% call ui.page_header(_("users.heading"), subtitle=_("users.intro")) %}
  {{ ui.button(_("users.add"), icon="fas fa-plus", attrs={"id": "addUserBtn"}) }}
{% endcall %}

{{ ui.page_header(_("admin.overview.heading")) }}
```

### Card

`card(title=None, padding="md", tag="section", extra_class="", attrs={})`; the body comes from the `{% call %}` block.
`padding` is `none`, `xs`, `sm` or `md`. `tag` is `section`, `div`, `nav`, `article` or `aside`. `attrs` adds HTML attributes (`id`, `aria-label`, Alpine attributes).

```jinja
{% call ui.card(title=_("backup.schedule")) %}
  <p class="text-sm text-gray-700">{{ _("backup.schedule_hint") }}</p>
{% endcall %}
```

### Link card

`link_card(href, title, description=None, icon=None, tone="default")`: a card that is one link, as on the admin overview. `tone` is `default` or `danger`.

```jinja
{{ ui.link_card("/admin/users", _("admin.nav.users"), description=_("admin.desc.users"), icon="fas fa-users") }}
```

### Stat tile

`stat_tile(label, value, icon=None, tone="info", hint=None, href=None)`. `tone` is `neutral`, `info`, `success`, `warning` or `danger`. With `href` the whole tile is a link.

```jinja
<div class="grid grid-cols-2 lg:grid-cols-4 gap-4">
  {{ ui.stat_tile(_("index.stat_total_files"), stats.processed_files, icon="fas fa-file-alt") }}
  {{ ui.stat_tile(_("common.failed"), stats.failed, icon="fas fa-triangle-exclamation", tone="danger", href="/queue") }}
</div>
```

### Button

`button(label, variant="primary", href=None, type="button", icon=None, size="md", disabled=False, attrs={})`.
`variant` is `primary`, `secondary` or `danger`. With `href` it renders `<a>`, otherwise `<button>`. Use one primary button per view.

```jinja
{{ ui.button(_("common.save"), type="submit") }}
{{ ui.button(_("common.cancel"), variant="secondary", href="/admin") }}
{{ ui.button(_("common.delete"), variant="danger", icon="fas fa-trash", attrs={"@click": "confirmDelete()"}) }}
```

### Badge

`badge(label, tone="neutral", icon=None)`. `tone` is `neutral`, `success`, `warning`, `danger` or `info`.

```jinja
{{ ui.badge(_("common.active"), tone="success") }}
```

### Empty state

`empty_state(title, description=None, icon="fas fa-inbox", image=None)`; the optional `{% call %}` body holds the action.
`image` is `"empty"` (nothing there yet) or `"done"` (nothing left to do). The DocuElevate theme shows that paper-cut
picture from `static/images/art`, every other theme shows the icon. Leave it out where an icon says more, for example for a filter without hits.

```jinja
{% call ui.empty_state(_("webhooks.empty_title"), description=_("webhooks.empty_hint"), icon="fas fa-plug") %}
  {{ ui.button(_("webhooks.add"), icon="fas fa-plus") }}
{% endcall %}
```

### Alert

`alert(message=None, tone="info", title=None, role=None)`. `tone` is `info`, `success`, `warning` or `danger`.
The text is `message` or the `{% call %}` body. `role` is `alert` for `warning` and `danger`, and `status` for the others, unless you set it.

```jinja
{{ ui.alert(_("backup.restore_warning"), tone="warning", title=_("common.warning")) }}

{% call ui.alert(tone="info") %}
  <p>{{ _("settings.restart_hint") }}</p>
{% endcall %}
```

## Footer

The footer in `base.html` holds the copyright line, the legal links (Privacy, Imprint, Terms, Cookies, License, Attributions), Support and the version. Account deletion is reached from the account area (`/account/delete`) and from the support page. Do not add feature links to the footer; they belong in the navigation.

## Tests

`tests/test_ui_components.py` renders every macro through the application's Jinja environment and checks escaping, roles and variants. Extend it when you add a macro or a variant.

## Themes

The interface has five themes: `docuelevate` (default, brand colours from the logo), `calm`, `paper`, `precision` and `classic` (the look before themes).
A theme is a block of CSS variables in `frontend/themes.css` on `<html data-theme="…">`. It remaps Tailwind's
`blue-*` and `indigo-*` (accent), `gray-*` (neutrals), `--font-sans` and the radii, plus `--dk-*` for dark mode.
Templates therefore keep using plain Tailwind classes such as `bg-blue-600` or `text-gray-500`; do not hard-code
hex colours in new templates, or the page will not follow the theme. Status colours (green, red, yellow, orange)
are not remapped.

The server default comes from `UI_THEME`. Users can pick another theme under Account > Profile > Appearance;
signed in, the choice is saved to their profile (`preferred_design`), otherwise in `localStorage` (`uiTheme`). Fonts are self-hosted in `frontend/static/fonts/`.
