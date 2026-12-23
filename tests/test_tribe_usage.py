"""Usage and AI cost per Tribe (#1506)."""

from __future__ import annotations

import datetime as dt
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient
from pypdf import PdfWriter
from sqlalchemy import event
from sqlalchemy.orm import Session, sessionmaker

from app.config import settings
from app.models import (
    QUARANTINE_TRIBE_ID,
    FileRecord,
    Tenant,
    Tribe,
    TribeMembership,
    TribeSubscription,
    TribeUsageDaily,
    UserProfile,
)
from app.utils import tribe_usage as usage
from app.utils.ai_consent import ai_owner_scope
from app.utils.ai_training import ai_file_scope
from app.utils.subscription import seed_default_plans
from app.utils.tribe_scope import personal_tribe_id
from app.utils.user_ai import build_user_provider
from tests.test_admin_area import _session_cookie

TODAY = dt.datetime(2027, 3, 15, 12, 0, tzinfo=dt.timezone.utc)
TOKENS = SimpleNamespace(prompt_tokens=1_000_000, completion_tokens=500_000, total_tokens=1_500_000)


@pytest.fixture
def db(db_session: Session, monkeypatch: pytest.MonkeyPatch) -> Session:
    """Tribes "a" (admin anna) and "b" (admin bob), and a price for one model and one OCR provider."""
    monkeypatch.setattr("app.database.SessionLocal", sessionmaker(bind=db_session.get_bind()))
    monkeypatch.setattr(usage, "instance_now", lambda now=None: now or TODAY)
    monkeypatch.setattr(settings, "multi_user_enabled", True)
    monkeypatch.setattr(settings, "tribe_billing_enabled", True)
    monkeypatch.setattr(settings, "usage_ai_prices", '{"gpt-x": {"input": 0.1, "output": 0.4}}')
    monkeypatch.setattr(settings, "usage_ocr_prices", '{"azure": 1.5}')
    seed_default_plans(db_session)
    db_session.add(Tenant(id="default", name="Default"))
    db_session.flush()
    for tribe, user in (("a", "anna"), ("b", "bob")):
        db_session.add(Tribe(id=tribe, tenant_id="default", name=f"Tribe {tribe.upper()}"))
        db_session.add(UserProfile(user_id=user))
        db_session.flush()
        db_session.add(TribeMembership(tenant_id="default", tribe_id=tribe, user_id=user, role="admin"))
    db_session.commit()
    return db_session


def _file(db: Session, tribe: str = "a", owner: str | None = "anna", **values) -> int:
    row = FileRecord(filehash="h", local_filename="x.pdf", file_size=1, owner_id=owner, tribe_id=tribe, **values)
    db.add(row)
    db.commit()
    return int(row.id)


def _rows(db: Session) -> dict[tuple[str, str, bool], TribeUsageDaily]:
    db.expire_all()
    return {(row.tribe_id or row.owner_id, row.service, row.own_key): row for row in db.query(TribeUsageDaily)}


def _pdf(path: Path, pages: int) -> str:
    writer = PdfWriter()
    for _ in range(pages):
        writer.add_blank_page(width=100, height=100)
    with path.open("wb") as handle:
        writer.write(handle)
    return str(path)


# ---------------------------------------------------------------------------
# Booking
# ---------------------------------------------------------------------------


def test_reprocessing_adds_the_ai_call_but_not_the_document(db: Session):
    file_id = _file(db)
    for _ in range(2):
        usage.book_document(file_id, 3)
        with ai_file_scope(file_id), ai_owner_scope("anna"):
            usage.book_ai_call("gpt-x", TOKENS)
    rows = _rows(db)
    assert (rows["a", "documents", False].documents, rows["a", "documents", False].pages) == (1, 3)
    call = rows["a", "ai:gpt-x", False]
    assert (call.calls, call.input_tokens, call.output_tokens, call.unpriced) == (2, 2_000_000, 1_000_000, 0)
    assert call.cost_cents == pytest.approx(2 * (10 + 20))


def test_parts_of_a_split_scan_bring_no_new_pages(db: Session):
    parent = _file(db)
    usage.book_document(parent, 5)
    usage.book_document(_file(db, split_parent_id=parent), 2)
    row = _rows(db)["a", "documents", False]
    assert (row.documents, row.pages) == (2, 5)


@pytest.mark.parametrize(
    ("model", "tokens"),
    [("unknown-model", TOKENS), ("gpt-x", None), ("gpt-x", SimpleNamespace(prompt_tokens=5))],
)
def test_without_price_or_tokens_the_cost_is_unknown_not_zero(db: Session, model: str, tokens):
    with ai_owner_scope("anna"):
        usage.book_ai_call(model, tokens)
    (row,) = _rows(db).values()
    assert (row.calls, row.unpriced, row.cost_cents) == (1, 1, 0)


@pytest.mark.parametrize("raw", ["not json", "[1]", '{"gpt-x": 3}', '{"gpt-x": {"input": -1, "output": true}}'])
def test_a_broken_price_table_means_unknown(db: Session, monkeypatch: pytest.MonkeyPatch, raw: str):
    monkeypatch.setattr(settings, "usage_ai_prices", raw)
    assert usage.ai_cost_cents("gpt-x", 1, 1) is None


def _answer(provider, model: str) -> None:
    completion = SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content="ok"))],
        usage=TOKENS,
    )
    create = lambda **_: completion  # noqa: E731
    provider._client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
    with ai_owner_scope("anna"):
        assert provider.chat_completion([{"role": "user", "content": "hi"}], model=model) == "ok"


def test_own_key_is_usage_without_cost_and_a_second_instance_key_is_not(db: Session, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(settings, "ai_provider", "openai")
    _answer(build_user_provider({"provider": "openai", "model": "gpt-x", "api_key": "k"}), "ignored")
    _answer(build_user_provider({"provider": "instance", "model": "", "api_key": "k"}), "gpt-x")
    rows = _rows(db)
    own, operator = rows["a", "ai:gpt-x", True], rows["a", "ai:gpt-x", False]
    assert (own.calls, own.input_tokens, own.cost_cents, own.unpriced) == (1, 1_000_000, 0, 0)
    assert (operator.calls, operator.cost_cents) == (1, pytest.approx(30))


def test_ollama_counters_are_free_local_usage(db: Session):
    with ai_owner_scope("anna"):
        usage.book_ai_call("qwen", {"prompt_eval_count": 7, "eval_count": 3}, local=True)
    row = _rows(db)["a", "ai:qwen", False]
    assert (row.input_tokens, row.output_tokens, row.cost_cents, row.unpriced) == (7, 3, 0, 0)


def test_ocr_pages_per_provider(db: Session, tmp_path: Path):
    path, file_id = _pdf(tmp_path / "scan.pdf", 4), _file(db)
    usage.book_ocr("azure", path, file_id=file_id)
    usage.book_ocr("azure", path, own_key=True, file_id=file_id)
    usage.book_ocr("mistral", path, file_id=file_id)
    usage.book_ocr("tesseract", path, file_id=file_id)
    rows = _rows(db)
    assert rows["a", "ocr:azure", False].pages == 4
    assert rows["a", "ocr:azure", False].cost_cents == pytest.approx(0.6)
    assert rows["a", "ocr:azure", True].cost_cents == 0
    assert (rows["a", "ocr:mistral", False].unpriced, rows["a", "ocr:tesseract", False].unpriced) == (1, 0)


def test_without_a_tribe_the_owner_is_booked(db: Session):
    usage.book_document(_file(db, tribe=QUARANTINE_TRIBE_ID, owner="loner"), 1)
    usage.book_document(_file(db, tribe=QUARANTINE_TRIBE_ID, owner=None), 1)
    solo = personal_tribe_id("solo")
    db.add(Tribe(id=solo, tenant_id="default", name="Solo"))
    db.flush()
    for tribe in ("a", solo):
        db.add(TribeMembership(tenant_id="default", tribe_id=tribe, user_id="solo", role="member"))
    db.commit()
    with ai_owner_scope("solo"):
        usage.book_ai_call("gpt-x", TOKENS)
    assert set(_rows(db)) == {
        ("loner", "documents", False),
        ("", "documents", False),
        (solo, "ai:gpt-x", False),
    }


def test_the_billed_tribe_wins_over_the_tribe_of_the_document(db: Session):
    usage.book_document(_file(db, tribe="a", billing_tribe_id="b"), 1)
    assert set(_rows(db)) == {("b", "documents", False)}


def test_a_failure_never_reaches_the_pipeline(db: Session):
    with patch("app.database.SessionLocal", side_effect=RuntimeError("no database")):
        usage.book_document(1, 1)
        usage.book_ai_call("gpt-x", TOKENS)


# ---------------------------------------------------------------------------
# Reading
# ---------------------------------------------------------------------------


def _add(db: Session, tribe: str, day: dt.date, service: str = "documents", **numbers) -> None:
    db.add(TribeUsageDaily(day=day, tribe_id=tribe, service=service, **numbers))
    db.commit()


def _subscribe(db: Session, tribe: str, **values) -> None:
    defaults = {"plan_id": "family", "status": "active", "period_start": dt.datetime(2027, 1, 1)}
    db.add(TribeSubscription(tribe_id=tribe, **{**defaults, **values}))
    db.commit()


@pytest.mark.parametrize(
    ("day", "back", "expected"),
    [
        (dt.date(2027, 3, 31), 0, (dt.date(2027, 3, 1), dt.date(2027, 4, 1))),
        (dt.date(2027, 1, 5), 1, (dt.date(2026, 12, 1), dt.date(2027, 1, 1))),
        (dt.date(2026, 12, 31), 0, (dt.date(2026, 12, 1), dt.date(2027, 1, 1))),
    ],
)
def test_month_bounds(day: dt.date, back: int, expected: tuple[dt.date, dt.date]):
    assert usage.month_of(day, back) == expected


def test_overview_has_margin_fair_use_and_order(db: Session):
    _subscribe(db, "a")
    _subscribe(db, "b", status="trial")
    _add(db, "a", dt.date(2027, 3, 1), documents=201, pages=300)
    _add(db, "a", dt.date(2027, 3, 2), "ai:gpt-x", calls=9, cost_cents=103.0)
    _add(db, "a", dt.date(2027, 2, 28), documents=7)
    _add(db, "b", dt.date(2027, 3, 1), "ocr:azure", pages=10, cost_cents=500.0, unpriced=1)
    _add(db, "gone", dt.date(2027, 3, 1), documents=1)
    first, second, third = usage.monthly_overview(db)
    assert (first.name, first.cost, first.revenue, first.unpriced, first.ocr_pages) == (
        "Tribe B",
        5,
        0,
        1,
        {"azure": 10},
    )
    assert (second.documents, second.above_limit, second.limit) == (201, True, 200)
    assert second.revenue == pytest.approx(5.99 / 1.19)
    assert second.margin == pytest.approx(5.99 / 1.19 - 1.03)
    assert third.kind == "deleted"
    assert [row.name for row in usage.monthly_overview(db, sort="documents")][0] == "Tribe A"
    assert {row.name: row.documents for row in usage.monthly_overview(db, back=1)} == {"Tribe A": 7, "Tribe B": 0}


def test_yearly_and_free_plans(db: Session):
    _subscribe(db, "a", billing_cycle="yearly")
    _subscribe(db, "b", free_of_charge=True)
    revenue = {row.name: row.revenue for row in usage.monthly_overview(db)}
    assert revenue == {"Tribe A": pytest.approx(59 / 12 / 1.19), "Tribe B": 0}


@pytest.fixture
def as_operator(client: TestClient) -> TestClient:
    client.cookies.set("session", _session_cookie({"sub": "op", "preferred_username": "op", "is_admin": True}))
    return client


def test_operator_page_reads_the_daily_table_only(as_operator: TestClient, db: Session):
    _add(db, "a", TODAY.date(), "ai:gpt-x", calls=2, input_tokens=1234, cost_cents=250.0, unpriced=1)
    statements: list[str] = []

    def listen(_conn, _cursor, statement, *_):
        statements.append(statement)

    engine = db.get_bind()
    event.listen(engine, "before_cursor_execute", listen)
    try:
        page = as_operator.get("/admin/usage?sort=documents&order=asc&month=this")
    finally:
        event.remove(engine, "before_cursor_execute", listen)
    assert page.status_code == 200
    assert "Tribe A" in page.text and "2.50 €" in page.text
    assert 'aria-sort="ascending"' in page.text
    assert any("tribe_usage_daily" in statement for statement in statements)
    assert not [statement for statement in statements if "FROM files" in statement]


def test_operator_page_ignores_wrong_parameters(as_operator: TestClient, db: Session):
    page = as_operator.get("/admin/usage?sort=__class__&order=x&month=<b>")
    assert page.status_code == 200
    assert "<b>" not in page.text


def test_operator_page_is_closed_to_everyone_else(client: TestClient, db: Session):
    client.cookies.set("session", _session_cookie({"sub": "anna", "preferred_username": "anna"}))
    page = client.get("/admin/usage", follow_redirects=False)
    assert page.status_code == 302
    assert page.headers["location"] == "/"


def test_tribe_admin_sees_own_documents_but_no_other_tribe_and_no_cost(
    client: TestClient, db: Session, monkeypatch: pytest.MonkeyPatch
):
    _subscribe(db, "a")
    _add(db, "a", TODAY.date(), documents=41)
    _add(db, "a", TODAY.date(), "ai:gpt-x", calls=2, cost_cents=77700.0)
    _add(db, "b", TODAY.date(), documents=99)
    monkeypatch.setattr("app.views.tribe_manage.get_current_owner_id", lambda request: "anna")
    own = client.get("/tribe/a")
    assert own.status_code == 200
    assert "41 documents this month, your plan is made for about 200." in own.text
    assert "777" not in own.text
    other = client.get("/tribe/b", follow_redirects=False)
    assert other.status_code == 302
    assert "99 documents" not in other.text
