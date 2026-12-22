"""Answers of local models, recorded with Ollama 0.40.22 on 2026-12-22 from invented letters (#1541)."""

from pathlib import Path
from unittest.mock import patch

import httpx
import pytest

from app.utils.ai_provider import OllamaProvider
from app.utils.metadata_prompt import parse_metadata_json
from app.utils.split_ai import parse_response

ANSWERS = Path(__file__).parent / "fixtures" / "local_ai"


def _recorded(name: str) -> str:
    return (ANSWERS / name).read_text(encoding="utf-8")


@pytest.mark.unit
def test_answer_in_a_code_fence_is_read() -> None:
    """gemma4 puts every answer into a Markdown code fence."""
    metadata = parse_metadata_json(_recorded("gemma4-12b-letter.txt"))

    assert metadata is not None
    assert metadata["filename"] == "2026-11-03_Stromrechnung_Max_Beispiel.pdf"
    assert metadata["facts"][0]["due_date"] == "2026-11-17"


@pytest.mark.unit
@pytest.mark.parametrize("answer", [_recorded("gemma4-e4b-letter-cut-off.txt"), ""])
def test_cut_off_or_empty_answer_is_not_taken_for_metadata(answer: str) -> None:
    """Half an answer must lead to a second question, never to half the metadata."""
    assert parse_metadata_json(answer) is None


@pytest.mark.unit
@pytest.mark.parametrize(
    ("name", "pages"), [("qwen3.5-4b-stack-15-pages.txt", 15), ("granite4.2-3b-stack-6-pages.txt", 6)]
)
def test_contradictory_split_is_refused(name: str, pages: int) -> None:
    """Valid JSON that puts a page into two places must not cut a stack; a person decides."""
    with pytest.raises(ValueError, match="pages_not_covered"):
        parse_response(_recorded(name), pages)


@pytest.mark.unit
def test_long_letter_gets_room_for_text_and_answer() -> None:
    """The answers above were cut off or empty in a 4096-token window. The request must ask for a larger one."""
    # The recorded case: a prompt of 2,596 tokens, about 7,800 characters.
    messages = [{"role": "user", "content": "x" * 7800}]
    reply = httpx.Response(
        200, json={"message": {"content": "{}"}, "done_reason": "stop"}, request=httpx.Request("POST", "http://o")
    )
    with patch("httpx.post", return_value=reply) as post:
        OllamaProvider("http://ollama:11434").chat_completion(messages, "gemma4:12b")

    sent = post.call_args.kwargs["json"]
    assert post.call_args.args[0] == "http://ollama:11434/api/chat"
    assert sent["think"] is False
    assert sent["options"]["num_ctx"] >= 2596 + sent["options"]["num_predict"]
    assert sent["options"]["num_predict"] >= 4096
