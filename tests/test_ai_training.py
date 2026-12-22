"""Which instance AI key a document uses: with or without training (#1555)."""

import json
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from app.config import settings
from app.models import DocumentRecipient, FileRecord, RecipientClassification, UserIntegration, UserProfile
from app.utils import ai_consent
from app.utils.ai_provider import get_ai_provider
from app.utils.ai_training import ai_file_scope, training_allowed_for_file
from app.utils.similarity import _get_embedding_client, compute_and_store_embedding

WITH, WITHOUT = "key-with-training", "key-without-training"


@pytest.fixture(autouse=True)
def two_keys(monkeypatch):
    monkeypatch.setattr(settings, "ai_provider", "openai")
    monkeypatch.setattr(settings, "openai_api_key", WITH)
    monkeypatch.setattr(settings, "openai_no_training_api_key", WITHOUT)


@pytest.fixture
def make_file(db_session):
    """Accounts christian (allowed training), julia (said nothing), emma (said no), and a file factory."""
    for user, allowed in (("christian", True), ("julia", None), ("emma", False)):
        db_session.add(UserProfile(user_id=user, ai_training_allowed=allowed))

    def make(owner="christian", source=None, **values):
        if source is not None:
            integration = UserIntegration(
                owner_id=owner or "christian",
                direction="SOURCE",
                integration_type="IMAP",
                name="in",
                config=json.dumps(source),
            )
            db_session.add(integration)
            db_session.flush()
            values["source_integration_id"] = integration.id
        record = FileRecord(filehash="h", local_filename="/tmp/a.pdf", file_size=1, owner_id=owner, **values)
        db_session.add(record)
        db_session.commit()
        return record

    return make


def keys(record) -> set[str]:
    """The keys used for the chat model and for embeddings while working on *record*."""
    with ai_file_scope(record.id):
        return {get_ai_provider()._api_key, _get_embedding_client().api_key}


@pytest.mark.unit
class TestDecisionTable:
    def test_own_document_of_an_account_that_allowed_training(self, make_file):
        assert keys(make_file()) == {WITH}
        assert keys(make_file(source={"host": "imap.example.com"})) == {WITH}

    @pytest.mark.parametrize("owner", ["julia", "emma", "no-profile", None])
    def test_everyone_else(self, make_file, owner):
        assert keys(make_file(owner=owner)) == {WITHOUT}

    def test_person_unclear(self, make_file):
        assert keys(make_file(assignment_pending=True)) == {WITHOUT}

    def test_source_that_several_people_use(self, make_file):
        assert keys(make_file(source={"ai_training": False})) == {WITHOUT}

    def test_document_of_several_people(self, make_file, db_session):
        record = make_file()
        db_session.add(DocumentRecipient(file_id=record.id, user_id="julia", tribe_id="t", reason="sheet"))
        db_session.commit()
        assert keys(record) == {WITHOUT}

    @pytest.mark.parametrize(
        ("decision", "found", "confirmed", "expected"),
        [
            ("auto", ["christian"], None, WITH),
            ("unmatched", [], None, WITH),
            ("shared", ["christian", "julia"], None, WITHOUT),
            ("review", [], None, WITHOUT),
            ("review", ["julia"], [], WITH),
            ("auto", ["christian"], ["emma"], WITHOUT),
        ],
    )
    def test_result_of_the_recipient_check(self, make_file, db_session, decision, found, confirmed, expected):
        record = make_file()
        db_session.add(
            RecipientClassification(
                file_id=record.id,
                tribe_id="t",
                run_by="christian",
                decision=decision,
                category="other",
                confidence=1.0,
                recipients=json.dumps(found),
                confirmed_recipients=None if confirmed is None else json.dumps(confirmed),
                classifier_version=1,
            )
        )
        db_session.commit()
        assert keys(record) == {expected}

    def test_later_assignment_to_another_person(self, make_file, db_session):
        record = make_file()
        assert keys(record) == {WITH}
        record.owner_id = "julia"
        db_session.commit()
        assert keys(record) == {WITHOUT}


@pytest.mark.unit
class TestDefaults:
    def test_without_a_known_document(self):
        assert get_ai_provider()._api_key == WITHOUT
        assert _get_embedding_client().api_key == WITHOUT

    def test_without_second_key_nothing_changes(self, make_file, monkeypatch):
        monkeypatch.setattr(settings, "openai_no_training_api_key", None)
        assert keys(make_file(owner="julia")) == {WITH}
        assert get_ai_provider()._api_key == WITH

    def test_unreadable_answer_means_no(self, make_file):
        record = make_file(source=["not an object"])
        assert training_allowed_for_file(record.id) is False
        with patch("app.database.SessionLocal", side_effect=RuntimeError):
            assert training_allowed_for_file(record.id) is False

    def test_embedding_names_its_document(self, make_file, db_session):
        used = []

        def client():
            used.append(_get_embedding_client().api_key)
            answer = SimpleNamespace(data=[SimpleNamespace(embedding=[0.1])])
            return MagicMock(embeddings=MagicMock(create=MagicMock(return_value=answer)))

        with patch("app.utils.similarity._get_embedding_client", side_effect=client):
            for owner in ("christian", "julia"):
                compute_and_store_embedding(db_session, make_file(owner=owner, ocr_text="text"))
        assert used == [WITH, WITHOUT]

    def test_celery_task_names_its_document_and_forgets_it(self, make_file):
        def run(file_id: int) -> None:
            """A task body."""

        task = SimpleNamespace(name="t", run=run)
        ai_consent._on_task_prerun(task_id="1", task=task, args=(make_file().id,), kwargs={})
        assert get_ai_provider()._api_key == WITH
        ai_consent._on_task_postrun(task_id="1")
        assert get_ai_provider()._api_key == WITHOUT


@pytest.mark.integration
def test_choice_in_the_profile(client, db_session, monkeypatch):
    monkeypatch.setattr("app.api.profile._get_user_id", lambda request: "christian")
    before = client.get("/api/profile").json()
    assert before["ai_training_choice_available"] is True and before["ai_training_allowed"] is False
    assert client.patch("/api/profile", json={"ai_training_allowed": True}).json()["ai_training_allowed"] is True
    assert db_session.query(UserProfile).filter_by(user_id="christian").one().ai_training_allowed is True
    monkeypatch.setattr(settings, "openai_no_training_api_key", None)
    assert client.get("/api/profile").json()["ai_training_choice_available"] is False
