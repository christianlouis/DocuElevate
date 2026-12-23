"""The chosen Tribe decides where own uploads go and what lists and search show (#1844)."""

from __future__ import annotations

import importlib.util
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session, sessionmaker

from app.api.api_tokens import hash_token
from app.config import settings
from app.models import (
    QUARANTINE_TRIBE_ID,
    ApiToken,
    DocumentMergeProposal,
    FileRecord,
    PrivacyRuleModel,
    Tenant,
    Tribe,
    TribeMembership,
    UserProfile,
)
from app.services.document_merge import protect_new_file
from app.tasks.finalize_document_storage import finalize_document_storage
from app.utils.active_tribe import apply_tribe_view, file_into_tribe, tribe_for_part, upload_target, working_tribes
from app.utils.document_transfer import transfer
from app.utils.tribe_inbox import document_scope
from app.utils.tribe_scope import ensure_personal_scope, personal_tribe_id
from app.utils.user_scope import apply_owner_filter

PDF = b"%PDF-1.4\n1 0 obj<<>>endobj\ntrailer<<>>\n%%EOF"


@pytest.fixture
def tribes(db_session: Session, monkeypatch: pytest.MonkeyPatch) -> Session:
    """Anna is in "fam" (with ben) and "club" (with carl). Dora is in neither. Billing is off."""
    monkeypatch.setattr(settings, "multi_user_enabled", True)
    monkeypatch.setattr(settings, "tribe_billing_enabled", False)
    db_session.add(Tenant(id="default", name="Default"))
    db_session.flush()
    for tribe_id, people in (("fam", ("anna", "ben")), ("club", ("anna", "carl"))):
        db_session.add(Tribe(id=tribe_id, tenant_id="default", name=tribe_id.title()))
        db_session.flush()
        for user in people:
            db_session.add(TribeMembership(tenant_id="default", tribe_id=tribe_id, user_id=user, role="member"))
    db_session.add_all(UserProfile(user_id=user) for user in ("anna", "ben", "carl", "dora"))
    for user in ("anna", "ben", "carl", "dora"):
        ensure_personal_scope(db_session, user)
    db_session.commit()
    return db_session


def _login(monkeypatch: pytest.MonkeyPatch, user: str) -> None:
    monkeypatch.setattr("app.auth.get_current_user", lambda request: {"sub": user, "preferred_username": user})


def _choose(db: Session, user: str, tribe_id: str | None) -> None:
    db.query(UserProfile).filter_by(user_id=user).update({"active_tribe_id": tribe_id})
    db.commit()


def _file(db: Session, name: str, owner: str = "anna", tribe_id: str | None = None, **values: Any) -> FileRecord:
    values = {"document_title": name, "ocr_text": name, "tenant_id": "default", **values}
    record = FileRecord(
        owner_id=owner,
        filehash=f"{owner}-{name}",
        original_filename=f"{name}.pdf",
        local_filename=f"/tmp/{name}.pdf",
        file_size=1,
        tribe_id=tribe_id or personal_tribe_id(owner),
        **values,
    )
    db.add(record)
    db.commit()
    return record


def _request(**state: Any) -> Any:
    return SimpleNamespace(state=SimpleNamespace(**state), headers={}, session={})


def _titles(client: TestClient, **headers: str) -> set[str]:
    listed = client.get("/api/files?per_page=100", headers=headers)
    assert listed.status_code == 200
    return {row["original_filename"].removesuffix(".pdf") for row in listed.json()["files"]}


def _finalize(db: Session, record: FileRecord) -> None:
    module = "app.tasks.finalize_document_storage"
    with (
        patch(f"{module}.SessionLocal", sessionmaker(bind=db.get_bind())),
        patch(f"{module}.log_task_progress"),
        patch(f"{module}.queue_privacy_reconciliation"),
        patch(f"{module}.get_configured_services_from_validator", return_value={}),
        patch(f"{module}.get_user_destination_count", return_value=0),
        patch(f"{module}.dispatch_document_destinations"),
        patch(f"{module}.notify_file_processed"),
        patch(f"{module}.notify_user_document_processed"),
        patch("app.tasks.compute_embedding.compute_document_embedding"),
        patch("app.tasks.page_completeness.check_page_completeness"),
        patch("app.tasks.document_bridge.deliver_document_bridge"),
    ):
        finalize_document_storage.__wrapped__("/tmp/in.pdf", "/tmp/out.pdf", {}, file_id=record.id)
    db.expire_all()


# ---------------------------------------------------------------------------
# Choosing
# ---------------------------------------------------------------------------


def test_choose_a_tribe_the_personal_space_and_all(client: TestClient, tribes: Session, monkeypatch):
    _login(monkeypatch, "anna")
    listed = client.get("/api/tribes/active").json()["tribes"]
    assert {t["tribe_id"] for t in listed} == {"fam", "club", personal_tribe_id("anna")}
    assert not any(t["active"] for t in listed)  # nothing chosen means all, as before
    for choice in ("fam", personal_tribe_id("anna"), None):
        answer = client.put("/api/tribes/active", json={"tribe_id": choice})
        assert answer.status_code == 200
        assert [t["tribe_id"] for t in answer.json()["tribes"] if t["active"]] == ([choice] if choice else [])


def test_only_own_tribes_can_be_chosen(client: TestClient, tribes: Session, monkeypatch):
    _login(monkeypatch, "ben")
    for foreign in ("club", personal_tribe_id("anna"), "default-quarantine", "nope"):
        assert client.put("/api/tribes/active", json={"tribe_id": foreign}).status_code == 404
    assert client.put("/api/tribes/active", json={}).status_code == 422
    assert client.put("/api/tribes/active", json={"tribe_id": ""}).status_code == 422


def test_nothing_to_choose_with_only_a_personal_space_or_a_single_user(tribes: Session, monkeypatch):
    assert working_tribes(tribes, "dora", "en") == []
    assert len(working_tribes(tribes, "ben", "en")) == 2
    monkeypatch.setattr(settings, "multi_user_enabled", False)
    assert working_tribes(tribes, "anna", "en") == []


# ---------------------------------------------------------------------------
# Lists and search
# ---------------------------------------------------------------------------


def test_lists_show_the_chosen_tribe(client: TestClient, tribes: Session, monkeypatch):
    _file(tribes, "own")
    _file(tribes, "fam-ben", "ben", "fam")
    _file(tribes, "fam-private", "ben", "fam", is_private=True)
    _file(tribes, "club-carl", "carl", "club")
    _file(tribes, "arriving", filing_tribe_id="fam")
    _file(tribes, "arriving-ben", "ben", filing_tribe_id="fam")
    _login(monkeypatch, "anna")
    assert _titles(client) == {"own", "fam-ben", "club-carl", "arriving"}
    _choose(tribes, "anna", "fam")
    # Another member's upload and private document stay hidden: the choice never shows more than "all".
    assert _titles(client) == {"fam-ben", "arriving"}
    assert client.get("/api/files").json()["pagination"]["total"] == 2
    _choose(tribes, "anna", personal_tribe_id("anna"))
    assert _titles(client) == {"own", "arriving"}
    _choose(tribes, "anna", None)
    assert _titles(client) == {"own", "fam-ben", "club-carl", "arriving"}


def test_pages_say_that_the_list_is_limited(client: TestClient, tribes: Session, monkeypatch):
    _file(tribes, "fam-ben", "ben", "fam")
    _file(tribes, "club-carl", "carl", "club")
    _login(monkeypatch, "anna")
    _choose(tribes, "anna", "fam")
    with patch("app.views.base.SessionLocal", sessionmaker(bind=tribes.get_bind())):
        page = client.get("/files").text
        assert "data-tribe-view" in page and "data-working-tribe" in page
        assert "fam-ben" in page and "club-carl" not in page
        assert "data-tribe-view" in client.get("/search").text
        _choose(tribes, "anna", None)
        page = client.get("/files").text
        assert "data-tribe-view" not in page and "club-carl" in page


def test_search_leaves_other_tribes_out(client: TestClient, tribes: Session, monkeypatch):
    mine = _file(tribes, "fam-ben", "ben", "fam")
    other = _file(tribes, "club-carl", "carl", "club")
    _login(monkeypatch, "anna")
    _choose(tribes, "anna", "fam")
    with patch("app.api.search.search_documents", return_value={"results": [], "total": 0}) as search:
        client.get("/api/search?q=letter")
    assert set(search.call_args.kwargs["file_ids"]) == {mine.id}
    assert other.id != mine.id


def test_a_tribe_somebody_left_no_longer_limits(client: TestClient, tribes: Session, monkeypatch):
    _file(tribes, "own")
    _file(tribes, "fam-ben", "ben", "fam")
    _login(monkeypatch, "anna")
    _choose(tribes, "anna", "fam")
    tribes.query(TribeMembership).filter_by(tribe_id="fam", user_id="anna").delete()
    tribes.commit()
    assert _titles(client) == {"own"}


def test_apps_with_a_token_see_everything_and_file_nothing(client: TestClient, tribes: Session, monkeypatch):
    _file(tribes, "own")
    _file(tribes, "fam-ben", "ben", "fam")
    _login(monkeypatch, "anna")
    _choose(tribes, "anna", "fam")
    assert _titles(client, Authorization="Bearer de_x") == {"own", "fam-ben"}
    with patch("app.utils.active_tribe.get_current_owner_id", return_value="anna"):
        assert upload_target(tribes, _request(), "anna") == {"filing_tribe_id": "fam"}
        assert upload_target(tribes, _request(api_token_user={"sub": "anna"}), "anna") == {}


def test_view_is_only_a_filter_on_top_of_the_owner_filter(tribes: Session):
    """Somebody whose stored choice is a foreign Tribe gets no view of it."""
    _file(tribes, "fam-ben", "ben", "fam")
    _choose(tribes, "dora", "fam")
    with (
        patch("app.utils.active_tribe.get_current_owner_id", return_value="dora"),
        patch("app.utils.user_scope.get_current_owner_id", return_value="dora"),
    ):
        query = apply_tribe_view(apply_owner_filter(tribes.query(FileRecord), _request()), _request())
        assert query.count() == 0


# ---------------------------------------------------------------------------
# Uploads
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(("choice", "sent"), [("fam", "fam"), (None, None), ("personal", None)])
def test_upload_takes_the_tribe_along(client: TestClient, tribes: Session, monkeypatch, tmp_path, choice, sent):
    monkeypatch.setattr(settings, "workdir", str(tmp_path))
    _login(monkeypatch, "anna")
    _choose(tribes, "anna", personal_tribe_id("anna") if choice == "personal" else choice)
    with patch("app.api.files.process_document.delay", return_value=SimpleNamespace(id="t")) as delay:
        answer = client.post("/api/ui-upload", files={"file": ("a.pdf", BytesIO(PDF), "application/pdf")})
    assert answer.status_code == 200
    assert delay.call_args.kwargs["owner_id"] == "anna"
    assert delay.call_args.kwargs.get("filing_tribe_id") == sent


def test_new_document_starts_in_the_personal_space(tribes: Session):
    scope = document_scope(tribes, "anna", None, "fam")
    assert (scope["tribe_id"], scope["filing_tribe_id"]) == (personal_tribe_id("anna"), "fam")
    assert "filing_tribe_id" not in document_scope(tribes, "anna", None)


def test_document_moves_when_processing_is_done(client: TestClient, tribes: Session, monkeypatch):
    record = _file(tribes, "letter", filing_tribe_id="fam")
    _login(monkeypatch, "ben")
    assert _titles(client) == set()
    _choose(tribes, "anna", "club")  # switching later does not redirect a document that is on its way
    _finalize(tribes, record)
    assert (record.tribe_id, record.filing_tribe_id, record.is_private) == ("fam", None, False)
    assert _titles(client) == {"letter"}
    for outsider in ("carl", "dora"):
        _login(monkeypatch, outsider)
        assert _titles(client) == set()


def test_privacy_rule_applies_before_members_can_see_it(client: TestClient, tribes: Session, monkeypatch):
    record = _file(tribes, "doctor", filing_tribe_id="fam")
    tribes.add(PrivacyRuleModel(owner_id="anna", name="Health", rule_type="keyword", pattern="doctor", enabled=True))
    tribes.commit()
    seen: list[bool] = []

    def spy(db: Session, row: FileRecord) -> bool:
        seen.append(bool(row.is_private))
        return file_into_tribe(db, row)

    with (
        patch("app.tasks.finalize_document_storage.file_into_tribe", spy),
        patch(
            "app.utils.file_privacy.match_rule_to_file",
            return_value=SimpleNamespace(matched=True, evidence="doctor", confidence=1.0),
        ),
    ):
        _finalize(tribes, record)
    assert seen == [True]
    assert (record.tribe_id, record.is_private) == ("fam", True)
    _login(monkeypatch, "ben")
    assert _titles(client) == set()


def test_without_membership_the_document_stays_personal(tribes: Session):
    record = _file(tribes, "letter", filing_tribe_id="fam")
    tribes.query(TribeMembership).filter_by(tribe_id="fam", user_id="anna").delete()
    tribes.commit()
    _finalize(tribes, record)
    assert (record.tribe_id, record.filing_tribe_id) == (personal_tribe_id("anna"), None)


def test_parts_follow_the_stack(tribes: Session):
    assert tribe_for_part(_file(tribes, "a", filing_tribe_id="fam"), "anna") == "fam"
    assert tribe_for_part(_file(tribes, "b", tribe_id="fam"), "anna") == "fam"
    assert tribe_for_part(_file(tribes, "c"), "anna") is None
    assert tribe_for_part(_file(tribes, "d", tribe_id="fam"), "ben") is None  # somebody else's part
    assert tribe_for_part(_file(tribes, "e", tribe_id="fam", tribe_intake=True), "anna") is None
    assert tribe_for_part(None, "anna") is None


@pytest.mark.parametrize(("second", "expected"), [("fam", "fam"), ("club", None), (None, None)])
def test_merged_document_goes_where_all_its_parts_are(tribes: Session, second: str | None, expected: str | None):
    parts = [_file(tribes, "p1", tribe_id="fam"), _file(tribes, "p2", tribe_id=second)]
    merged = FileRecord(owner_id="anna", filehash="merged", local_filename="/tmp/m.pdf", file_size=1)
    tribes.add(DocumentMergeProposal(owner_id="anna", merged_filehash="merged"))
    with patch("app.services.document_merge._sources", return_value=parts), tribes.no_autoflush:
        with patch.object(tribes, "query") as query:
            query.return_value.filter.return_value.all.return_value = [object()]
            protect_new_file(tribes, merged)
    assert merged.filing_tribe_id == expected


def test_handing_a_document_over_cancels_the_move(tribes: Session):
    record = _file(tribes, "letter", filing_tribe_id="fam")
    club = tribes.get(Tribe, "club")
    transfer(tribes, [record], actor_id="anna", tribe=club, target_id="carl", visibility="private")
    assert (record.owner_id, record.tribe_id, record.filing_tribe_id) == ("carl", "club", None)


@pytest.mark.parametrize("path", ["/upload", "/files"])
def test_upload_page_says_who_will_see_it(client: TestClient, tribes: Session, monkeypatch, path: str):
    _login(monkeypatch, "anna")
    with patch("app.views.base.SessionLocal", sessionmaker(bind=tribes.get_bind())):
        _choose(tribes, "anna", "fam")
        page = client.get(path).text
        assert ("Goes to Fam" in page) is (path == "/upload")
        _choose(tribes, "anna", personal_tribe_id("anna"))
        assert ("only you can see it" in client.get(path).text) is (path == "/upload")


# ---------------------------------------------------------------------------
# Apps with a token name the Tribe they show (#1843)
# ---------------------------------------------------------------------------

TRIBE_HEADER = "X-DocuElevate-Tribe"


def _token(db: Session, user: str, scopes: str = '["*"]') -> dict[str, str]:
    plain = f"de_test-{user}-{scopes}"
    db.add(ApiToken(owner_id=user, name="app", token_hash=hash_token(plain), token_prefix=plain[:12], scopes=scopes))
    db.commit()
    return {"Authorization": f"Bearer {plain}"}


def _upload(client: TestClient, headers: dict[str, str]) -> str | None:
    with patch("app.api.files.process_document.delay", return_value=SimpleNamespace(id="t")) as delay:
        answer = client.post(
            "/api/ui-upload", headers=headers, files={"file": ("a.pdf", BytesIO(PDF), "application/pdf")}
        )
    assert answer.status_code == 200
    return delay.call_args.kwargs.get("filing_tribe_id")


def test_app_works_in_the_tribe_it_shows(client: TestClient, tribes: Session, monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "workdir", str(tmp_path))
    _file(tribes, "mine")
    _file(tribes, "family", tribe_id="fam")
    _file(tribes, "bens", owner="ben", tribe_id="fam")
    _file(tribes, "sports", tribe_id="club")
    app = _token(tribes, "anna")
    _choose(tribes, "anna", "club")  # changed on the web a moment ago; the app still shows "fam"
    assert _titles(client, **app, **{TRIBE_HEADER: "fam"}) == {"family", "bens"}
    assert _upload(client, {**app, TRIBE_HEADER: "fam"}) == "fam"
    own = personal_tribe_id("anna")
    assert _titles(client, **app, **{TRIBE_HEADER: own}) == {"mine"}
    assert _upload(client, {**app, TRIBE_HEADER: own}) is None
    # Older versions of the app do not name a Tribe and stay left out.
    assert _titles(client, **app) == {"mine", "family", "bens", "sports"}
    assert _upload(client, app) is None


def test_header_does_not_open_other_tribes(client: TestClient, tribes: Session, monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "workdir", str(tmp_path))
    _file(tribes, "sports", tribe_id="club")
    _file(tribes, "bens", owner="ben")
    ben = _token(tribes, "ben")
    for foreign in ("club", personal_tribe_id("anna"), "unknown", QUARANTINE_TRIBE_ID):
        assert _titles(client, **ben, **{TRIBE_HEADER: foreign}) == {"bens"}
        assert _upload(client, {**ben, TRIBE_HEADER: foreign}) is None


def test_limited_token_cannot_share_with_a_tribe(client: TestClient, tribes: Session, monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "workdir", str(tmp_path))
    assert _upload(client, {**_token(tribes, "anna", '["upload"]'), TRIBE_HEADER: "fam"}) is None


def test_choice_of_the_app_and_the_web_is_the_same(client: TestClient, tribes: Session, monkeypatch):
    app = _token(tribes, "anna")
    assert client.put("/api/tribes/active", headers=app, json={"tribe_id": "fam"}).status_code == 200
    _login(monkeypatch, "anna")
    assert [t["tribe_id"] for t in client.get("/api/tribes/active").json()["tribes"] if t["active"]] == ["fam"]
    client.put("/api/tribes/active", json={"tribe_id": "club"})
    seen = client.get("/api/tribes/active", headers=app).json()["tribes"]
    assert [t["tribe_id"] for t in seen if t["active"]] == ["club"]


@pytest.mark.parametrize(("preferred", "expected"), [(None, "de"), ("en", "en")])
def test_refused_upload_says_why_in_the_language_of_the_person(
    client: TestClient, tribes: Session, monkeypatch, tmp_path, preferred: str | None, expected: str
):
    monkeypatch.setattr(settings, "workdir", str(tmp_path))
    monkeypatch.setattr("app.utils.subscription.get_lifetime_file_count", lambda db, owner: 10**9)
    monkeypatch.setattr("app.utils.i18n.translate", lambda key, locale=None, **kw: f"{locale}:{key}")
    tribes.query(UserProfile).filter_by(user_id="anna").update({"preferred_language": preferred})
    headers = {**_token(tribes, "anna"), "Accept-Language": "de"}
    answer = client.post("/api/ui-upload", headers=headers, files={"file": ("a.pdf", BytesIO(PDF), "application/pdf")})
    assert answer.status_code == 402
    assert answer.json()["detail"] == f"{expected}:subscription.lifetime_limit_reached"


# ---------------------------------------------------------------------------
# Migration
# ---------------------------------------------------------------------------


def test_migration_up_and_down():
    path = Path(__file__).parents[1] / "migrations" / "versions" / "158_filing_tribe.py"
    spec = importlib.util.spec_from_file_location("filing_tribe", path)
    assert spec and spec.loader
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    engine = sa.create_engine("sqlite://")
    with engine.begin() as connection:
        connection.execute(sa.text("CREATE TABLE files (id INTEGER PRIMARY KEY, tribe_id VARCHAR(64))"))
        connection.execute(sa.text("INSERT INTO files VALUES (1, 'fam')"))
        context = MigrationContext.configure(connection)
        with Operations.context(context):
            migration.upgrade()
            migration.upgrade()  # a second run changes nothing
            assert connection.execute(sa.text("SELECT tribe_id, filing_tribe_id FROM files")).one() == ("fam", None)
            migration.downgrade()
        assert [c["name"] for c in sa.inspect(connection).get_columns("files")] == ["id", "tribe_id"]
    engine.dispose()
