"""Learning from a user's own metadata corrections (#1709)."""

from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.config import settings
from app.models import FileRecord, MetadataCorrection, TribeMembership
from app.utils import metadata_learning
from app.utils.metadata_prompt import build_metadata_messages

pytestmark = pytest.mark.integration


@pytest.fixture
def learning(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "metadata_learn_from_corrections", True)
    monkeypatch.setattr(settings, "multi_user_enabled", True)
    monkeypatch.setattr(settings, "workdir", str(tmp_path))


def _doc(db: Session, owner: str, metadata: dict) -> FileRecord:
    record = FileRecord(
        owner_id=owner,
        filehash=f"h-{owner}-{metadata.get('title')}",
        file_size=1,
        local_filename="x.pdf",
        original_filename="x.pdf",
        ai_metadata=json.dumps(metadata),
        tenant_id="t",
        tribe_id=f"tribe-{owner}",
    )
    db.add(record)
    db.add(TribeMembership(tenant_id="t", tribe_id=f"tribe-{owner}", user_id=owner))
    db.commit()
    return record


def _as(monkeypatch, user: str) -> None:
    monkeypatch.setattr("app.auth.get_current_user", lambda request: {"sub": user})


AI = {"title": "Rechnung", "correspondent": "Stadtwerke München", "absender": "Stadtwerke München", "tags": ["Strom"]}


def test_corrections_are_recorded_per_field(client: TestClient, db_session: Session, learning, monkeypatch):
    record = _doc(db_session, "alice", AI)
    _as(monkeypatch, "alice")
    resp = client.patch(f"/api/files/{record.id}/metadata", json={"title": "Stromrechnung 2024", "tags": ["Strom"]})
    assert resp.status_code == 200
    rows = db_session.query(MetadataCorrection).all()
    assert [(r.field, r.ai_value, r.user_value, r.correspondent_key) for r in rows] == [
        ("title", "Rechnung", "Stromrechnung 2024", "stadtwerkemunchen")
    ]
    # Correcting the same field again is the user's own value, not the AI's: nothing new is learned.
    client.patch(f"/api/files/{record.id}/metadata", json={"title": "Strom 2024"})
    assert db_session.query(MetadataCorrection).count() == 1


def test_switched_off_corrections_are_stored_but_never_reach_the_prompt(
    client: TestClient, db_session: Session, monkeypatch, tmp_path
):
    monkeypatch.setattr(settings, "metadata_learn_from_corrections", False)
    monkeypatch.setattr(settings, "workdir", str(tmp_path))
    record = _doc(db_session, "alice", AI)
    _as(monkeypatch, "alice")
    client.patch(f"/api/files/{record.id}/metadata", json={"title": "Stromrechnung"})
    assert [(c.owner_id, c.field) for c in db_session.query(MetadataCorrection)] == [("alice", "title")]
    assert metadata_learning.examples_for(db_session, "alice", "Stadtwerke München") == []
    assert metadata_learning.prompt_section_for_file_id(record.id, "Stadtwerke München") == ""


def test_prompt_only_gets_the_same_owners_corrections_for_that_sender(db_session: Session, learning):
    for owner, value in (("alice", "Stromrechnung Alice"), ("bob", "Stromrechnung Bob")):
        db_session.add(
            MetadataCorrection(
                owner_id=owner,
                field="title",
                ai_value="Rechnung",
                user_value=value,
                correspondent="Stadtwerke München",
                correspondent_key="stadtwerkemunchen",
            )
        )
    db_session.add(
        MetadataCorrection(
            owner_id="alice",
            field="document_type",
            ai_value="Letter",
            user_value="Insurance policy",
            correspondent="Allianz",
            correspondent_key="allianz",
        )
    )
    db_session.commit()

    text = "STADTWERKE MÜNCHEN GmbH · Ihre Jahresabrechnung"
    examples = metadata_learning.examples_for(db_session, "alice", text)
    assert [e.user_value for e in examples] == ["Stromrechnung Alice"]
    section = metadata_learning.prompt_section(examples)
    assert "Stromrechnung Alice" in section
    assert "Bob" not in section
    assert "Allianz" not in section

    prompt = build_metadata_messages(text, corrections=section)[1]["content"]
    assert "Corrections by this user" in prompt
    assert prompt.index("Corrections by this user") < prompt.index("Extracted text:")
    assert metadata_learning.examples_for(db_session, "carol", text) == []


def test_prompt_is_unchanged_without_examples():
    assert "Corrections by this user" not in build_metadata_messages("text")[1]["content"]
