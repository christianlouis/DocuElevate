"""Short plain-language description ("What is this?") of one document, made by a separate small AI call.

New documents get the description from the metadata call. This module serves the backfill of older
documents and the quality comparison between two quality levels. It only ever writes ``summary`` and
``summary_model`` into the stored metadata and never touches other fields.
"""

from __future__ import annotations

import json
import logging
from typing import Any

from app.utils.ai_consent import ai_enabled_for_file, ai_owner_scope
from app.utils.ai_quality import levels, model_for
from app.utils.user_ai import build_user_provider, effective_ai_config

logger = logging.getLogger(__name__)

#: Text sent to the model. Long documents are cut: the start of a document says what it is.
MAX_INPUT_CHARS = 6000

SUMMARY_SYSTEM_PROMPT = "You describe documents briefly and accurately. You never invent facts."


def build_summary_messages(text: str) -> list[dict[str, str]]:
    """Return the chat messages for one description request."""
    prompt = (
        "Describe the document below in two to three plain sentences, in the document's own language. "
        "Say what kind of document it is, who it is from and what it is about or asks for. "
        "Use only what the text states. No addresses, account numbers or other personal identifiers. "
        "Return only the sentences, no heading, no list.\n\n"
        f"Document text:\n{text[:MAX_INPUT_CHARS]}"
    )
    return [{"role": "system", "content": SUMMARY_SYSTEM_PROMPT}, {"role": "user", "content": prompt}]


def clean_summary(raw: str | None) -> str:
    """Trim an answer to plain sentences without quotes or markdown markers."""
    text = (raw or "").strip().strip('"').strip()
    return " ".join(text.split())[:700]


def generate_summary(record: Any, level: str, model_override: str | None = None) -> tuple[str, str] | None:
    """Return ``(summary, model)`` for *record* at quality *level*, or ``None`` if AI may not be used.

    An account's own key (or its Tribe's) is used as configured; *level* then does not matter.
    *model_override* names another model of the instance gateway. It is only for the admin comparison, which
    stores nothing, and is ignored for accounts with their own key.
    """
    if level not in levels():
        raise ValueError(f"Unknown quality level: {level}")
    if not record.ocr_text or not ai_enabled_for_file(record.id):
        return None
    own = effective_ai_config(record.owner_id, tribe_id=record.tribe_id)
    with ai_owner_scope(record.owner_id):
        if own:
            provider, model = build_user_provider(own), own["model"]
        else:
            from app.utils.ai_provider import instance_provider

            provider, model = instance_provider(), model_override or model_for(level)
        answer = provider.chat_completion(messages=build_summary_messages(record.ocr_text), model=model, temperature=0)
    summary = clean_summary(answer)
    return (summary, model) if summary else None


def store_summary(record: Any, summary: str, model: str) -> None:
    """Merge the description into the stored metadata; other fields stay untouched."""
    try:
        metadata = json.loads(record.ai_metadata or "{}")
    except ValueError:
        metadata = {}
    if not isinstance(metadata, dict):
        metadata = {}
    metadata["summary"] = summary
    metadata["summary_model"] = model
    record.ai_metadata = json.dumps(metadata, ensure_ascii=False)


def has_summary(record: Any) -> bool:
    """Return whether the stored metadata already holds a description."""
    try:
        metadata = json.loads(record.ai_metadata or "{}")
    except ValueError:
        return False
    return isinstance(metadata, dict) and bool(str(metadata.get("summary") or "").strip())
