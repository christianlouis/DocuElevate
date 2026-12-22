"""The guided setup through the user's own assistant or a script (#1611). Invented data."""

import json

import pytest

from tests.test_agent_questions import SCOPES, api_token, connect, data  # noqa: F401 - fixture
from tests.test_mcp_remote import MEMBER, OWNER, call, documents, enabled  # noqa: F401 - fixtures
from tests.test_setup_interview import ANSWERS, URL, _config, _destination, _profile


def test_answers_through_mcp_give_the_same_steps(client, db_session):
    target = _destination(db_session, "/Post", owner=OWNER)
    tokens = connect(client, db_session, scope=SCOPES)
    before = call(client, tokens, "get_onboarding_questions")
    assert len(before["questions"]) == 4 and before["answers"] is None and before["next_steps"] == []
    saved = call(client, tokens, "save_onboarding_answers", **ANSWERS)
    assert saved["answers"] == ANSWERS
    assert json.loads(_profile(db_session, OWNER).onboarding_journey_state)["interview"] == ANSWERS

    headers = api_token(db_session, "profile:read")
    form = client.get(URL, headers=headers).json()
    assert [step["key"] for step in saved["next_steps"]] == [step["key"] for step in form["steps"]]
    assert saved["next_steps"][0]["href"].startswith("http")
    # The folders wait for the person.
    assert saved["confirm_folders_at"].endswith("/setup/guided")
    assert _config(db_session, target)["folder"] == "/Post" and "Ziel" not in json.dumps(saved)

    other = connect(client, db_session, MEMBER)
    assert call(client, other, "get_onboarding_questions")["answers"] is None


@pytest.mark.security
def test_needs_the_permission_for_the_profile(client, db_session):
    tokens = connect(client, db_session, extra=("ask", "tasks"))
    assert "did not allow" in call(client, tokens, "get_onboarding_questions")
    assert "did not allow" in call(client, tokens, "save_onboarding_answers", **ANSWERS)


@pytest.mark.security
def test_token_scopes(client, db_session):
    read = api_token(db_session, "profile:read")
    write = api_token(db_session, "profile:write")
    assert client.put(URL, json=ANSWERS, headers=read).status_code == 403
    assert client.put(URL, json=ANSWERS, headers=write).status_code == 200
    assert client.post(f"{URL}/filing", json={}, headers=write).status_code == 403
