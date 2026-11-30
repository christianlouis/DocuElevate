"""Tests for the one-time re-ask when the AI provider returns no valid JSON metadata."""

import json
from unittest.mock import MagicMock, patch

import pytest

from app.tasks.extract_metadata_with_gpt import (
    AI_JSON_MAX_ATTEMPTS,
    extract_metadata_with_gpt,
    parse_metadata_json,
)

VALID = json.dumps({"filename": "2026-01-01_Rechnung", "document_type": "Invoice", "tags": []})


@pytest.mark.unit
@pytest.mark.parametrize(
    "content",
    [None, "", "no json here", "{not: valid}", "[1, 2, 3]", '```json\n{"a": 1,}\n```'],
)
def test_parse_metadata_json_rejects_invalid(content):
    assert parse_metadata_json(content) is None


@pytest.mark.unit
def test_parse_metadata_json_accepts_fenced_object():
    assert parse_metadata_json(f"Here you go:\n```json\n{VALID}\n```") == json.loads(VALID)


@pytest.mark.unit
@patch("app.tasks.extract_metadata_with_gpt.embed_metadata_into_pdf")
@patch("app.tasks.extract_metadata_with_gpt.log_task_progress")
@patch("app.tasks.extract_metadata_with_gpt.get_ai_provider")
def test_invalid_json_is_asked_again_once(mock_get_provider, _mock_log, mock_embed):
    provider = MagicMock()
    provider.chat_completion.side_effect = ["Sorry, I cannot comply {broken", VALID]
    mock_get_provider.return_value = provider
    extract_metadata_with_gpt.request.id = "task-json-retry"

    result = extract_metadata_with_gpt.__wrapped__("doc.pdf", "Rechnung Nr. 1", 7)

    assert provider.chat_completion.call_count == 2
    second_messages = provider.chat_completion.call_args_list[1].kwargs["messages"]
    assert [m["role"] for m in second_messages] == ["system", "user", "assistant", "user"]
    assert second_messages[2]["content"] == "Sorry, I cannot comply {broken"
    assert result["metadata"]["document_type"] == "Invoice"
    mock_embed.delay.assert_called_once()


@pytest.mark.unit
@patch("app.tasks.extract_metadata_with_gpt.embed_metadata_into_pdf")
@patch("app.tasks.extract_metadata_with_gpt.log_task_progress")
@patch("app.tasks.extract_metadata_with_gpt.get_ai_provider")
def test_invalid_json_twice_fails_without_embedding(mock_get_provider, mock_log, mock_embed):
    provider = MagicMock()
    provider.chat_completion.return_value = '{"filename": "x",}'
    mock_get_provider.return_value = provider
    extract_metadata_with_gpt.request.id = "task-json-fail"

    result = extract_metadata_with_gpt.__wrapped__("doc.pdf", "text", 8)

    assert result == {}
    assert provider.chat_completion.call_count == AI_JSON_MAX_ATTEMPTS
    mock_embed.delay.assert_not_called()
    failures = [c for c in mock_log.call_args_list if c.args[1:3] == ("extract_metadata_with_gpt", "failure")]
    assert failures and failures[0].args[3] == "Invalid JSON in response"


@pytest.mark.unit
@patch("app.tasks.extract_metadata_with_gpt.embed_metadata_into_pdf")
@patch("app.tasks.extract_metadata_with_gpt.log_task_progress")
@patch("app.tasks.extract_metadata_with_gpt.get_ai_provider")
def test_valid_json_needs_one_call(mock_get_provider, _mock_log, mock_embed):
    provider = MagicMock()
    provider.chat_completion.return_value = VALID
    mock_get_provider.return_value = provider
    extract_metadata_with_gpt.request.id = "task-json-ok"

    extract_metadata_with_gpt.__wrapped__("doc.pdf", "text", 9)

    provider.chat_completion.assert_called_once()
    mock_embed.delay.assert_called_once()
