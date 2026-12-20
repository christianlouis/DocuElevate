"""Duplicates per person (#1567): own documents, and every document of a Tribe the user administers."""

import pytest
from sqlalchemy.orm import Session

from app.config import settings
from app.models import FileRecord, TribeMembership
from app.utils import duplicate_scope
from app.utils.tribe_scope import ensure_document_scope, ensure_tribe_membership


def _doc(db: Session, owner: str, name: str, tribe_id: str | None = None) -> FileRecord:
    tenant, tribe = ensure_document_scope(db, owner)
    record = FileRecord(
        filehash=name,
        original_filename=name,
        local_filename=name,
        owner_id=owner,
        tenant_id=tenant,
        tribe_id=tribe_id or tribe,
        file_size=1,
        is_duplicate=True,
    )
    db.add(record)
    db.commit()
    return record


def _visible(db: Session, monkeypatch: pytest.MonkeyPatch, who: str) -> set[str]:
    monkeypatch.setattr(duplicate_scope, "apply_owner_filter", lambda query, request: query)
    monkeypatch.setattr(duplicate_scope, "get_current_owner_id", lambda request: who)
    rows = duplicate_scope.apply_duplicate_scope(db.query(FileRecord), object()).all()  # type: ignore[arg-type]
    return {row.original_filename for row in rows}


def test_each_user_sees_only_their_own_duplicates(db_session: Session, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "multi_user_enabled", True)
    _doc(db_session, "anna", "anna.pdf")
    _doc(db_session, "ben", "ben.pdf")
    assert _visible(db_session, monkeypatch, "anna") == {"anna.pdf"}
    assert _visible(db_session, monkeypatch, "ben") == {"ben.pdf"}


def test_tribe_admin_sees_all_duplicates_of_the_tribe_members_do_not(
    db_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "multi_user_enabled", True)
    _, family = ensure_document_scope(db_session, "anna")
    ensure_tribe_membership(db_session, tenant_id="default", tribe_id=family, user_id="ben", role="member")
    db_session.commit()
    _doc(db_session, "anna", "anna-family.pdf", tribe_id=family)
    _doc(db_session, "ben", "ben-family.pdf", tribe_id=family)
    _doc(db_session, "ben", "ben-private-tribe.pdf")
    assert _visible(db_session, monkeypatch, "anna") == {"anna-family.pdf", "ben-family.pdf"}
    assert _visible(db_session, monkeypatch, "ben") == {"ben-family.pdf", "ben-private-tribe.pdf"}
    assert db_session.query(TribeMembership).filter_by(user_id="ben", role="member").count() == 1


def test_single_user_mode_is_unchanged(db_session: Session, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "multi_user_enabled", False)
    _doc(db_session, "anna", "a.pdf")
    _doc(db_session, "ben", "b.pdf")
    assert _visible(db_session, monkeypatch, "anna") == {"a.pdf", "b.pdf"}
