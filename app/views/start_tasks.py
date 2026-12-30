"""Task cards of the start page (#1623): "What do you want to do today?".

The signed-in start page shows only cards that lead to one thing to do.  Each
card is one entry in :data:`START_TASKS`, in the same style as the menus in
``app/views/main_nav.py``: a stable ``key``, an icon, a ``visible`` rule and a
function that returns the link.  The template renders whatever
:func:`build_start_tasks` returns, in registry order.

Translation keys:

* card title: ``start.task.<key>``
* one line below the title: ``start.task.<key>_desc``

The rules only read the :class:`StartContext` the view built; they never run
queries of their own, so the number of SQL statements of the start page does
not depend on how many cards there are.
"""

from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from app.views.main_nav import ADMIN_HOME_PATH, UPLOAD_PATH

DECISIONS_PATH = "/attention/cards"
SEPARATOR_SHEETS_PATH = "/account/separator-sheets"
MAIL_ADDRESS_PATH = "/account/mail-address"
PAYMENTS_PATH = "/payments"
PLACES_PATH = "/account/places"
SCANNER_GUIDE_PATH = "/setup/scanner"
SEARCH_PATH = "/search"
ONBOARDING_PATH = "/onboarding"
TRIBE_PATH = "/tribe"


@dataclass(frozen=True)
class StartContext:
    """Everything the card rules need, collected once by the start page view.

    Attributes:
        is_admin: The user is an administrator of the instance.
        failed: Own documents whose processing failed.
        undelivered: Own documents that were not filed in every destination.
        review: Own documents waiting for review.
        questions: Open questions of connected assistants (#1563).
        mails: Mails from unknown senders that wait for a decision (#1557).
        emergency: Requests of trusted people for the emergency folder that are waiting (#1543).
        copies_paused: Own mail addresses whose copies stopped after failures (#1634).
        payments: Year to number of payments whose suggested receipt waits for a yes (#1806).
        paused: Own destinations that are paused.
        upcoming: Open dates and payments that are overdue or due soon.
        tax_year: Year of the tax folder to prepare, or ``None`` outside tax season.
        tax_enabled: The optional feature "tax and deadlines" is on.
        tribes: Shared Tribes the user administers, each ``{"id", "name", "inbox"}``.
        checklist: The first-run checklist from ``app.utils.start_page``.
        fixed_years: Own destinations that file under a year that ends or is over (#1601).
        storage_copies: New storages that wait for the answer whether existing documents go there too.
        setup_wizard_open: The user still signs in with the start password and has no own account.
    """

    is_admin: bool = False
    failed: int = 0
    undelivered: int = 0
    review: int = 0
    questions: int = 0
    mails: int = 0
    emergency: int = 0
    copies_paused: int = 0
    payments: dict[int, int] = field(default_factory=dict)
    paused: int = 0
    upcoming: int = 0
    tax_year: int | None = None
    tax_enabled: bool = False
    tribes: list[dict[str, Any]] = field(default_factory=list)
    checklist: dict[str, Any] = field(default_factory=dict)
    setup_wizard_open: bool = False
    fixed_years: int = 0
    storage_copies: int = 0

    @property
    def attention_total(self) -> int:
        """Everything that waits for the user on one of the work lists."""
        return self.failed + self.undelivered + self.review + self.paused


@dataclass(frozen=True)
class StartTask:
    """One card of the start page.

    Attributes:
        key: Stable identifier and suffix of the translation keys.
        icon: Font Awesome classes for the icon.
        visible: Returns whether the card is shown.
        path: Returns where the whole card leads.
        count: Optional; returns the number shown as a badge (``0`` shows none).
        secondary: Optional ``(translation key, path)`` of a second, smaller link.
        per_year: Optional; returns year to number. The card is shown once per year, and the year ends its path.
        search: ``True`` for the card that holds the search field instead of being a link.
    """

    key: str
    icon: str
    visible: Callable[[StartContext], bool]
    path: Callable[[StartContext], str]
    count: Callable[[StartContext], int] | None = None
    secondary: tuple[str, str] | None = None
    search: bool = False
    per_year: Callable[[StartContext], dict[int, int]] | None = None


def _always(_ctx: StartContext) -> bool:
    return True


def _review_path(ctx: StartContext) -> str:
    """Lead to the work list with the most documents; reviews win a tie."""
    lists = [
        (ctx.review, "/attention/review"),
        (ctx.failed, "/attention/failed"),
        (ctx.undelivered, "/attention/delivery"),
    ]
    count, path = max(lists, key=lambda item: item[0])
    # Only paused destinations: they are reconnected on the integrations page.
    return path if count > 0 else "/integrations"


def _tribe_inbox(ctx: StartContext) -> int:
    return sum(int(tribe.get("inbox") or 0) for tribe in ctx.tribes)


def _tribe_path(ctx: StartContext) -> str:
    """The only managed Tribe directly (its inbox when documents wait), else the list."""
    if len(ctx.tribes) != 1:
        return TRIBE_PATH
    tribe = ctx.tribes[0]
    base = f"{TRIBE_PATH}/{tribe['id']}"
    return f"{base}/inbox" if tribe.get("inbox") else base


def _setup_path(ctx: StartContext) -> str:
    """The unfinished first-run setup, else the first checklist step that is not done yet."""
    if ctx.setup_wizard_open:
        return ONBOARDING_PATH
    for step in ctx.checklist.get("steps") or []:
        if not step.get("done"):
            return str(step.get("href") or UPLOAD_PATH)
    return UPLOAD_PATH


START_TASKS: tuple[StartTask, ...] = (
    StartTask(
        "emergency",
        "fas fa-life-ring",
        lambda ctx: ctx.emergency > 0,
        lambda _ctx: "/account/emergency-folder",
        count=lambda ctx: ctx.emergency,
    ),
    StartTask(
        "scan",
        "fas fa-print",
        _always,
        lambda _ctx: SEPARATOR_SHEETS_PATH,
        secondary=("start.task.scan_guide", SCANNER_GUIDE_PATH),
    ),
    StartTask(
        "review",
        "fas fa-list-check",
        lambda ctx: ctx.attention_total > 0,
        _review_path,
        count=lambda ctx: ctx.attention_total,
        secondary=("start.task.review_cards", DECISIONS_PATH),
    ),
    StartTask(
        "questions",
        "fas fa-comment-dots",
        lambda ctx: ctx.questions > 0,
        lambda _ctx: f"{DECISIONS_PATH}?kind=agent_question",
        count=lambda ctx: ctx.questions,
    ),
    StartTask(
        "mails",
        "fas fa-envelope-open-text",
        lambda ctx: ctx.mails > 0,
        lambda _ctx: f"{DECISIONS_PATH}?kind=mail",
        count=lambda ctx: ctx.mails,
    ),
    StartTask(
        "mail_copies",
        "fas fa-share-from-square",
        lambda ctx: ctx.copies_paused > 0,
        lambda _ctx: MAIL_ADDRESS_PATH,
    ),
    StartTask(
        "payments",
        "fas fa-receipt",
        lambda ctx: bool(ctx.payments),
        lambda _ctx: PAYMENTS_PATH,
        per_year=lambda ctx: ctx.payments,
    ),
    StartTask(
        "fixed_year",
        "fas fa-calendar-day",
        lambda ctx: ctx.fixed_years > 0,
        lambda _ctx: PLACES_PATH,
        count=lambda ctx: ctx.fixed_years,
    ),
    StartTask(
        "storage_copy",
        "fas fa-copy",
        lambda ctx: ctx.storage_copies > 0,
        lambda _ctx: PLACES_PATH,
        count=lambda ctx: ctx.storage_copies,
    ),
    StartTask("upload", "fas fa-upload", _always, lambda _ctx: UPLOAD_PATH),
    StartTask("find", "fas fa-magnifying-glass", _always, lambda _ctx: SEARCH_PATH, search=True),
    StartTask("places", "fas fa-location-dot", _always, lambda _ctx: PLACES_PATH),
    StartTask("tribe", "fas fa-people-roof", lambda ctx: bool(ctx.tribes), _tribe_path, count=_tribe_inbox),
    StartTask(
        "tax",
        "fas fa-folder-open",
        lambda ctx: ctx.tax_enabled and ctx.tax_year is not None,
        lambda ctx: f"/tax/{ctx.tax_year}",
    ),
    StartTask(
        "deadlines",
        "fas fa-calendar-check",
        lambda ctx: ctx.tax_enabled and ctx.upcoming > 0,
        lambda _ctx: "/upcoming",
        count=lambda ctx: ctx.upcoming,
    ),
    StartTask(
        "setup", "fas fa-route", lambda ctx: ctx.setup_wizard_open or bool(ctx.checklist.get("show")), _setup_path
    ),
    StartTask("admin", "fas fa-shield-halved", lambda ctx: ctx.is_admin, lambda _ctx: ADMIN_HOME_PATH),
)


def build_start_tasks(ctx: StartContext) -> list[dict[str, Any]]:
    """Return the visible cards for ``index.html``, in registry order.

    Args:
        ctx: What the start page view collected for the current user.

    Returns:
        A list of ``{"key", "icon", "path", "count", "secondary", "search", "name", "year"}``.
        ``name`` is the Tribe's name on the ``tribe`` card when the user manages
        exactly one Tribe, ``year`` the tax year on the ``tax`` card and the year
        of a card that is shown once per year; both are ``None`` elsewhere.
    """
    cards: list[dict[str, Any]] = []
    for task in START_TASKS:
        if not task.visible(ctx):
            continue
        card = {
            "key": task.key,
            "icon": task.icon,
            "path": task.path(ctx),
            "count": task.count(ctx) if task.count else 0,
            "secondary": task.secondary,
            "search": task.search,
            "name": ctx.tribes[0]["name"] if task.key == "tribe" and len(ctx.tribes) == 1 else None,
            "year": ctx.tax_year if task.key == "tax" else None,
        }
        if task.per_year:
            cards += [
                {**card, "path": f"{card['path']}/{year}", "count": count, "year": year}
                for year, count in task.per_year(ctx).items()
            ]
        else:
            cards.append(card)
    return cards
