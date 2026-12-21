"""Own topic folders and the {Bereich} placeholder (#1609)."""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from fastapi.testclient import TestClient

from app.models import FileRecord, Tribe, TribeMembership, TribeSettings, UserProfile
from app.utils.folder_template import resolve_folder_template, validate_folder_template
from app.utils.metadata_prompt import build_metadata_prompt
from app.utils.topic_folders import (
    FALLBACK_TOPIC,
    TopicListError,
    clean_topics,
    dump,
    normalize_topic,
    prompt_rule,
    topics_for_file,
)

TOPICS = ["Wohnen", "Gesundheit", "Auto", "Steuer"]


@pytest.mark.unit
class TestList:
    def test_clean_keeps_order_trims_and_dedups(self):
        assert clean_topics([" Wohnen ", "Auto", "wohnen", "", "Steuer  Bund"]) == ["Wohnen", "Auto", "Steuer Bund"]

    @pytest.mark.parametrize("bad", [["a/b"], [".."], ["x" * 61], [f"T{i}" for i in range(31)]])
    def test_invalid_lists_are_refused(self, bad):
        with pytest.raises(TopicListError):
            clean_topics(bad)

    def test_empty_list_is_stored_as_null(self):
        assert dump([]) is None


@pytest.mark.unit
class TestPrompt:
    def test_list_is_offered_with_fallback(self):
        prompt = build_metadata_prompt("text", TOPICS)
        assert "**bereich**" in prompt
        assert '["Wohnen", "Gesundheit", "Auto", "Steuer", "Sonstiges"]' in prompt

    def test_empty_list_keeps_todays_prompt(self):
        assert build_metadata_prompt("text", []) == build_metadata_prompt("text")
        assert "bereich" not in build_metadata_prompt("text")
        assert prompt_rule([]) == ""

    @pytest.mark.parametrize(
        ("answer", "stored"),
        [
            ("Auto", "Auto"),
            ("  auto ", "Auto"),
            ("Urlaub", FALLBACK_TOPIC),
            (None, FALLBACK_TOPIC),
            (["Auto"], FALLBACK_TOPIC),
        ],
    )
    def test_answer_is_constrained_to_the_list(self, answer, stored):
        metadata = {"bereich": answer}
        normalize_topic(metadata, TOPICS)
        assert metadata["bereich"] == stored

    def test_no_list_drops_the_field(self):
        metadata = {"bereich": "Auto"}
        normalize_topic(metadata, [])
        assert "bereich" not in metadata


@pytest.mark.unit
@patch("app.tasks.extract_metadata_with_gpt.embed_metadata_into_pdf")
@patch("app.tasks.extract_metadata_with_gpt.log_task_progress")
@patch("app.tasks.extract_metadata_with_gpt.get_ai_provider")
def test_task_constrains_model_output(mock_get_provider, _log, mock_embed):
    from app.tasks.extract_metadata_with_gpt import extract_metadata_with_gpt

    provider = MagicMock()
    provider.chat_completion.return_value = json.dumps({"filename": "2026-01-01_Brief", "bereich": "Urlaub"})
    mock_get_provider.return_value = provider
    extract_metadata_with_gpt.request.id = "task-topics"
    with patch("app.tasks.extract_metadata_with_gpt.topics_for_file_id", return_value=TOPICS):
        result = extract_metadata_with_gpt.__wrapped__("doc.pdf", "Brief", 11)
    prompt = provider.chat_completion.call_args.kwargs["messages"][1]["content"]
    assert '"Gesundheit"' in prompt
    assert result["metadata"]["bereich"] == FALLBACK_TOPIC


@pytest.mark.unit
class TestPlaceholder:
    def test_bereich_resolves_to_stored_topic(self):
        record = SimpleNamespace(ai_metadata=json.dumps({"bereich": "Gesundheit"}), created_at=None)
        assert resolve_folder_template("/Julia/{Bereich}", record) == "/Julia/Gesundheit"
        assert resolve_folder_template("/Julia/{area}", record) == "/Julia/Gesundheit"

    def test_missing_topic_falls_back(self):
        record = SimpleNamespace(ai_metadata="{}", created_at=None)
        assert resolve_folder_template("/Julia/{Bereich}", record) == "/Julia/Sonstiges"

    def test_topic_segment_is_sanitised(self):
        record = SimpleNamespace(ai_metadata=json.dumps({"bereich": "../etc"}), created_at=None)
        resolved = resolve_folder_template("/Julia/{Bereich}", record)
        assert ".." not in resolved.split("/")
        assert resolved.startswith("/Julia/")

    def test_placeholder_is_known(self):
        validate_folder_template("/X/{Bereich}/{Eingangsjahr}")


# ---------------------------------------------------------------------------
# Storage and APIs
# ---------------------------------------------------------------------------


def test_own_list_wins_over_tribe_default(db_session):
    db_session.add(Tribe(id="t1", tenant_id="default", name="Krakau"))
    db_session.add(TribeSettings(tribe_id="t1", topic_folders=dump(["Haus"])))
    db_session.add(UserProfile(user_id="julia", topic_folders=dump(["Auto"])))
    db_session.commit()
    assert topics_for_file(db_session, SimpleNamespace(owner_id="julia", tribe_id="t1")) == ["Auto"]
    assert topics_for_file(db_session, SimpleNamespace(owner_id="emma", tribe_id="t1")) == ["Haus"]
    assert topics_for_file(db_session, SimpleNamespace(owner_id="emma", tribe_id=None)) == []


def _login(monkeypatch, user: str) -> None:
    monkeypatch.setattr("app.auth.get_current_user", lambda request: {"sub": user, "preferred_username": user})
    monkeypatch.setattr("app.api.tribes.get_current_owner_id", lambda request: user)


def test_account_api_roundtrip(client: TestClient, monkeypatch):
    _login(monkeypatch, "julia")
    assert client.get("/api/account/topic-folders").json()["topics"] == []
    saved = client.put("/api/account/topic-folders", json={"topics": ["Wohnen", " Auto ", "wohnen"]})
    assert saved.status_code == 200
    assert saved.json()["topics"] == ["Wohnen", "Auto"]
    assert client.put("/api/account/topic-folders", json={"topics": ["a/b"]}).status_code == 422
    assert client.put("/api/account/topic-folders", json={"topics": []}).json()["topics"] == []


def test_account_list_is_per_user(client: TestClient, monkeypatch):
    _login(monkeypatch, "julia")
    client.put("/api/account/topic-folders", json={"topics": ["Auto"]})
    _login(monkeypatch, "emma")
    assert client.get("/api/account/topic-folders").json()["topics"] == []


@pytest.fixture
def tribe(db_session):
    db_session.add(Tribe(id="t1", tenant_id="default", name="Krakau"))
    db_session.add(Tribe(id="t2", tenant_id="default", name="Andere"))
    db_session.add(TribeMembership(tenant_id="default", tribe_id="t1", user_id="christian", role="admin"))
    db_session.add(TribeMembership(tenant_id="default", tribe_id="t1", user_id="emma", role="member"))
    db_session.add(TribeMembership(tenant_id="default", tribe_id="t2", user_id="other", role="admin"))
    db_session.commit()
    return db_session


def test_tribe_admin_sets_default(client: TestClient, tribe, monkeypatch):
    _login(monkeypatch, "christian")
    response = client.put("/api/tribes/t1/topic-folders", json={"topics": ["Haus", "Kinder"]})
    assert response.status_code == 200
    _login(monkeypatch, "emma")
    assert client.get("/api/tribes/t1/topic-folders").json()["topics"] == ["Haus", "Kinder"]


def test_member_and_other_tribe_admin_cannot_set_default(client: TestClient, tribe, monkeypatch):
    _login(monkeypatch, "emma")
    assert client.put("/api/tribes/t1/topic-folders", json={"topics": ["X"]}).status_code == 403
    _login(monkeypatch, "other")
    assert client.put("/api/tribes/t1/topic-folders", json={"topics": ["X"]}).status_code == 404
    assert client.get("/api/tribes/t1/topic-folders").status_code == 404


def test_account_page_renders(client: TestClient, monkeypatch):
    _login(monkeypatch, "julia")
    response = client.get("/account/topic-folders")
    assert response.status_code == 200
    assert "own-topics" in response.text


def test_record_without_list_keeps_metadata_unchanged(db_session):
    record = FileRecord(owner_id="nobody", filehash="h", local_filename="/x.pdf", file_size=1)
    db_session.add(record)
    db_session.commit()
    assert topics_for_file(db_session, record) == []
