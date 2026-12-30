"""Rules of the start page task cards (#1623)."""

import pytest

from app.views.start_tasks import START_TASKS, StartContext, build_start_tasks

CHECKLIST_OPEN = {
    "show": True,
    "steps": [
        {"key": "source", "done": True, "href": "/integrations"},
        {"key": "destination", "done": False, "href": "/integrations#dest"},
    ],
}


def _keys(ctx: StartContext) -> list[str]:
    return [card["key"] for card in build_start_tasks(ctx)]


def _card(ctx: StartContext, key: str) -> dict:
    return next(card for card in build_start_tasks(ctx) if card["key"] == key)


@pytest.mark.unit
def test_registry_order_and_unique_keys() -> None:
    keys = [task.key for task in START_TASKS]
    assert keys == [
        "emergency",
        "scan",
        "review",
        "questions",
        "mails",
        "mail_copies",
        "payments",
        "fixed_year",
        "storage_copy",
        "upload",
        "find",
        "places",
        "tribe",
        "tax",
        "deadlines",
        "setup",
        "admin",
    ]
    assert len(set(keys)) == len(keys)


@pytest.mark.unit
def test_minimal_user_sees_scan_upload_and_find() -> None:
    assert _keys(StartContext()) == ["scan", "upload", "find", "places"]


@pytest.mark.unit
def test_every_card_visible_when_every_rule_holds() -> None:
    ctx = StartContext(
        is_admin=True,
        failed=1,
        questions=1,
        upcoming=2,
        tax_year=2026,
        tax_enabled=True,
        tribes=[{"id": "t1", "name": "Familie Krakau", "inbox": 0}],
        checklist=CHECKLIST_OPEN,
        fixed_years=1,
        storage_copies=1,
        mails=1,
        copies_paused=1,
        payments={2026: 3},
        emergency=1,
    )
    assert _keys(ctx) == [task.key for task in START_TASKS]
    assert _card(ctx, "tax")["path"] == "/tax/2026" and _card(ctx, "tax")["year"] == 2026
    assert _card(ctx, "deadlines")["count"] == 2
    assert _card(ctx, "setup")["path"] == "/integrations#dest"
    assert _card(ctx, "scan")["secondary"] == ("start.task.scan_guide", "/setup/scanner")
    assert _card(ctx, "find")["search"] is True


@pytest.mark.unit
@pytest.mark.parametrize(
    ("counts", "path"),
    [
        ({"review": 3, "failed": 1}, "/attention/review"),
        ({"review": 1, "failed": 4, "undelivered": 2}, "/attention/failed"),
        ({"undelivered": 5, "failed": 1}, "/attention/delivery"),
        ({"review": 2, "failed": 2}, "/attention/review"),
        ({"paused": 1}, "/integrations"),
    ],
)
def test_review_card_leads_to_the_longest_list(counts: dict, path: str) -> None:
    ctx = StartContext(**counts)
    card = _card(ctx, "review")
    assert card["path"] == path
    assert card["count"] == sum(counts.values())


@pytest.mark.unit
def test_open_suggestions_are_one_card_per_year() -> None:
    cards = [c for c in build_start_tasks(StartContext(payments={2026: 3, 2025: 1})) if c["key"] == "payments"]
    assert [(c["path"], c["count"], c["year"]) for c in cards] == [
        ("/payments/2026", 3, 2026),
        ("/payments/2025", 1, 2025),
    ]


@pytest.mark.unit
def test_review_card_hidden_at_zero() -> None:
    assert "review" not in _keys(StartContext())


@pytest.mark.unit
def test_tribe_card_paths_and_count() -> None:
    one = StartContext(tribes=[{"id": "t1", "name": "Familie Krakau", "inbox": 4}])
    card = _card(one, "tribe")
    assert card["path"] == "/tribe/t1/inbox" and card["count"] == 4 and card["name"] == "Familie Krakau"

    quiet = StartContext(tribes=[{"id": "t1", "name": "Familie Krakau", "inbox": 0}])
    assert _card(quiet, "tribe")["path"] == "/tribe/t1"

    several = StartContext(tribes=[{"id": "a", "name": "A", "inbox": 1}, {"id": "b", "name": "B", "inbox": 2}])
    card = _card(several, "tribe")
    assert card["path"] == "/tribe" and card["count"] == 3 and card["name"] is None


@pytest.mark.unit
def test_tax_and_deadlines_need_the_feature() -> None:
    ctx = StartContext(tax_year=2026, upcoming=3, tax_enabled=False)
    assert "tax" not in _keys(ctx) and "deadlines" not in _keys(ctx)
    assert "deadlines" not in _keys(StartContext(tax_enabled=True, upcoming=0))


@pytest.mark.unit
def test_setup_card_hidden_when_checklist_is_done() -> None:
    assert "setup" not in _keys(StartContext(checklist={"show": False, "steps": []}))


@pytest.mark.unit
def test_setup_card_returns_to_the_unfinished_wizard() -> None:
    """Whoever leaves the wizard before creating an account gets back to it, not to the sources."""
    assert _card(StartContext(checklist=CHECKLIST_OPEN, setup_wizard_open=True), "setup")["path"] == "/onboarding"
    assert _card(StartContext(setup_wizard_open=True), "setup")["path"] == "/onboarding"
