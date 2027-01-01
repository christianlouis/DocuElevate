"""Somebody who is removed from a Tribe keeps the documents they own (#2113)."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from click.testing import CliRunner

from app.config import settings
from app.models import AttentionItem, FileRecord, FileShare, ReadingGrant, Tribe, TribeDeparture, TribeMembership
from app.utils import tribe_departure
from app.utils.tribe_scope import ensure_personal_scope, ensure_tribe_membership, personal_tribe_id


@pytest.fixture(autouse=True)
def queued(monkeypatch):
    """Multi-user mode without a task queue; yields the ids whose search entries are refreshed."""
    monkeypatch.setattr(settings, "multi_user_enabled", True)
    with patch("app.utils.file_privacy.queue_privacy_reconciliation") as refresh:
        yield refresh


def _tribe(db, tribe_id: str, **roles: str) -> Tribe:
    for user_id in roles:
        ensure_personal_scope(db, user_id)
    tribe = Tribe(id=tribe_id, tenant_id="default", name=tribe_id)
    db.add(tribe)
    db.flush()
    for user_id, role in roles.items():
        ensure_tribe_membership(db, tenant_id="default", tribe_id=tribe_id, user_id=user_id, role=role)
    db.commit()
    return tribe


def _file(db, owner: str, tribe_id: str, name: str, **fields) -> int:
    record = FileRecord(
        owner_id=owner,
        tenant_id="default",
        tribe_id=tribe_id,
        filehash=name,
        original_filename=f"{name}.pdf",
        local_filename=f"/tmp/{name}.pdf",
        file_size=10,
        mime_type="application/pdf",
        **fields,
    )
    db.add(record)
    db.commit()
    return int(record.id)


@pytest.fixture
def home(db_session):
    """Two Tribes. Ben is a member of both and owns documents in each."""
    db = db_session
    _tribe(db, "home", anna="admin", ben="member", cleo="member")
    _tribe(db, "club", dora="admin", ben="member")
    return SimpleNamespace(
        db=db,
        open=_file(db, "ben", "home", "open"),
        private=_file(db, "ben", "home", "private", is_private=True),
        trashed=_file(db, "ben", "home", "trashed", deleted_at=datetime.now(timezone.utc)),
        waiting=_file(db, "ben", "home", "waiting", tribe_intake=True, assignment_pending=True, is_private=True),
        anna=_file(db, "anna", "home", "annas"),
        club=_file(db, "ben", "club", "club"),
    )


def _as(user_id: str):
    return patch(
        "starlette.requests.Request.session", new_callable=lambda: property(lambda self: {"user": {"sub": user_id}})
    )


def _sees(client, user_id: str) -> set[int]:
    with _as(user_id):
        response = client.get("/api/files?per_page=100")
        assert response.status_code == 200
        listed = {row["id"] for row in response.json()["files"]}
        for file_id in listed:
            assert client.get(f"/api/files/{file_id}").status_code == 200
    return listed


def _member(db, tribe_id: str, user_id: str) -> TribeMembership | None:
    return db.query(TribeMembership).filter_by(tribe_id=tribe_id, user_id=user_id).first()


def _place(db, file_id: int) -> tuple[str, str, bool]:
    table = FileRecord.__table__
    return tuple(
        db.execute(table.select().where(table.c.id == file_id)).mappings().one()[k]
        for k in ("owner_id", "tribe_id", "is_private")
    )


@pytest.mark.integration
def test_own_documents_go_along_and_the_others_lose_sight_of_them(client, home, queued):
    db = home.db
    assert _sees(client, "ben") == {home.open, home.private, home.waiting, home.anna, home.club}
    assert _sees(client, "cleo") == {home.open, home.anna}
    url = f"/api/tribes/home/members/{_member(db, 'home', 'ben').id}"

    with _as("anna"):
        # Only what the others can see now: the number of private documents is Ben's business.
        assert client.get(f"{url}/departure").json() == {"documents": 1}
        assert client.delete(url).status_code == 204

    assert _sees(client, "ben") == {home.open, home.private, home.club}
    assert _sees(client, "anna") == {home.anna}
    assert _sees(client, "cleo") == {home.anna}
    assert _sees(client, "dora") == {home.club}
    own = personal_tribe_id("ben")
    assert _place(db, home.open) == ("ben", own, False)
    assert _place(db, home.private) == ("ben", own, True)
    assert _place(db, home.trashed) == ("ben", own, False)
    assert _place(db, home.club) == ("ben", "club", False)
    departure = db.query(TribeDeparture).one()
    moved = [home.open, home.private, home.trashed]
    assert (departure.tribe_id, departure.user_id, departure.role, departure.removed_by) == (
        "home",
        "ben",
        "member",
        "anna",
    )
    assert json.loads(departure.file_ids) == moved
    queued.assert_called_once_with(moved)


@pytest.mark.integration
def test_post_that_waits_for_a_person_stays_in_the_inbox(client, home):
    with _as("anna"):
        client.delete(f"/api/tribes/home/members/{_member(home.db, 'home', 'ben').id}")
        waiting = client.get("/api/tribes/home/inbox").json()
    assert [item["file_id"] for item in waiting["items"]] == [home.waiting]


@pytest.mark.integration
def test_named_shares_stay_and_reading_grants_end(client, home):
    db = home.db
    db.add(FileShare(file_id=home.open, owner_id="ben", shared_with_user_id="cleo", role="viewer"))
    db.add(ReadingGrant(giver_id="ben", reader_id="anna"))
    db.commit()
    with _as("anna"):
        client.delete(f"/api/tribes/home/members/{_member(db, 'home', 'ben').id}")
    assert _sees(client, "cleo") == {home.open, home.anna}
    assert _sees(client, "anna") == {home.anna}
    assert db.query(ReadingGrant).count() == 0


@pytest.mark.integration
def test_open_questions_and_uploads_on_their_way_leave_the_tribe(client, home):
    db = home.db
    on_its_way = _file(db, "ben", personal_tribe_id("ben"), "upload", filing_tribe_id="home")
    db.add(AttentionItem(kind="split", owner_id="ben", tribe_id="home", file_id=home.open, question="?", options="[]"))
    db.commit()
    with _as("anna"):
        client.delete(f"/api/tribes/home/members/{_member(db, 'home', 'ben').id}")
    db.expire_all()
    assert db.query(AttentionItem).one().tribe_id == personal_tribe_id("ben")
    assert db.get(FileRecord, on_its_way).filing_tribe_id is None


@pytest.mark.integration
@pytest.mark.parametrize(("user_id", "status"), [("ben", 403), ("cleo", 403), ("dora", 404)])
def test_only_admins_of_this_tribe_may_look_or_remove(client, home, user_id, status):
    url = f"/api/tribes/home/members/{_member(home.db, 'home', 'ben').id}"
    with _as(user_id):
        assert client.get(f"{url}/departure").status_code == status
        assert client.delete(url).status_code == status
    with _as("dora"):  # an admin, and Ben is a member there, but this membership belongs to the other Tribe
        assert client.delete(url.replace("home", "club")).status_code == 404
    assert _member(home.db, "home", "ben") is not None
    assert home.db.query(TribeDeparture).count() == 0


@pytest.mark.integration
def test_the_last_admin_stays_with_all_documents(client, home):
    with _as("anna"):
        response = client.delete(f"/api/tribes/home/members/{_member(home.db, 'home', 'anna').id}")
    assert response.status_code == 409
    assert _place(home.db, home.anna) == ("anna", "home", False)


@pytest.mark.integration
def test_a_failure_leaves_membership_and_documents_alone(client, home):
    with _as("anna"), patch.object(tribe_departure, "end_without_shared_tribe", side_effect=RuntimeError("database")):
        with pytest.raises(RuntimeError):
            client.delete(f"/api/tribes/home/members/{_member(home.db, 'home', 'ben').id}")
    home.db.rollback()
    assert _member(home.db, "home", "ben") is not None
    assert _place(home.db, home.open) == ("ben", "home", False)


@pytest.mark.integration
def test_the_operator_removes_the_same_way(home, queued):
    from unittest.mock import MagicMock

    from app.api.admin_tribes import preview_tribe_departure, remove_tribe_member

    admin = {"is_admin": True, "preferred_username": "operator"}
    assert preview_tribe_departure("home", "ben", admin, home.db) == {"documents": 1}
    with patch("app.api.admin_tribes.get_current_owner_id", return_value="operator"):
        request = MagicMock()
        request.client = MagicMock(host="127.0.0.1")
        remove_tribe_member(request, "home", "ben", admin, home.db)
    assert _place(home.db, home.open)[1] == personal_tribe_id("ben")
    assert home.db.query(TribeDeparture).one().removed_by == "operator"
    queued.assert_called_once()


@pytest.mark.integration
class TestTakeBack:
    @pytest.fixture
    def departure(self, home):
        departure = tribe_departure.end_membership(home.db, _member(home.db, "home", "ben"), removed_by="anna")
        home.db.commit()
        return departure

    def _run(self, db, *args):
        from app.cli import cli

        with patch("app.database.SessionLocal") as factory:
            factory.return_value.__enter__.return_value = db
            return CliRunner().invoke(cli, ["--format", "json", "tribe-departures", *args])

    def test_needs_the_membership_again(self, home, departure):
        result = self._run(home.db, "--undo", str(departure.id), "--apply")
        assert result.exit_code == 1
        assert _place(home.db, home.open)[1] == personal_tribe_id("ben")

    def test_dry_run_then_back(self, home, departure, queued):
        db = home.db
        ensure_tribe_membership(db, tenant_id="default", tribe_id="home", user_id="ben")
        # Given away in the meantime: no longer Ben's, so it stays where it is.
        db.query(FileRecord).filter(FileRecord.id == home.private).update({FileRecord.owner_id: "dora"})
        db.commit()
        expected = [home.open, home.trashed]

        dry = self._run(db, "--undo", str(departure.id))
        assert json.loads(dry.output) == {"applied": False, "file_ids": expected}
        assert _place(db, home.open)[1] == personal_tribe_id("ben")
        queued.assert_not_called()

        done = self._run(db, "--undo", str(departure.id), "--apply")
        assert json.loads(done.output) == {"applied": True, "file_ids": expected}
        assert [_place(db, i)[1] for i in (home.open, home.trashed)] == ["home", "home"]
        queued.assert_called_once_with(expected)
        assert json.loads(self._run(db).output)[0]["undone_at"]
        assert self._run(db, "--undo", str(departure.id)).exit_code == 1

    def test_unknown_entry(self, home):
        assert self._run(home.db, "--undo", "99").exit_code == 1


@pytest.mark.unit
def test_an_index_job_that_ran_meanwhile_corrects_the_tribe(home):
    """Indexing takes minutes. A document that changed its Tribe meanwhile must not stay findable for the old one."""
    from contextlib import nullcontext

    from app.tasks import vector_index
    from app.utils.vector_index import IndexSource

    record = home.db.get(FileRecord, home.open)
    record.ocr_text = "text"
    home.db.commit()
    source = IndexSource.from_record(record)
    record.tribe_id = personal_tribe_id("ben")
    home.db.commit()
    with (
        patch.object(vector_index, "SessionLocal", return_value=nullcontext(home.db)),
        patch("app.utils.vector_index.QdrantVectorIndex") as index,
    ):
        vector_index.index_source(source, started_at=0)
    index.return_value.set_document_access.assert_called_once_with(
        home.open, owner_id="ben", tenant_id="default", tribe_id=personal_tribe_id("ben"), is_private=False
    )
