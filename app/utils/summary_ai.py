"""Short plain-language description ("What is this?") of one document, made by a separate small AI call.

New documents get the description from the metadata call. This module serves the backfill of older
documents and the quality comparison between two quality levels. It only ever writes ``summary`` and
``summary_model`` into the stored metadata and never touches other fields.
"""

from __future__ import annotations

import json
import logging
import re
from typing import Any

from app.utils.ai_consent import ai_enabled_for_file, ai_owner_scope
from app.utils.ai_quality import levels, model_for
from app.utils.ai_training import ai_file_scope
from app.utils.user_ai import build_user_provider, effective_ai_config

logger = logging.getLogger(__name__)

#: Text sent to the model. Long documents are cut: the start of a document says what it is.
MAX_INPUT_CHARS = 6000

SUMMARY_SYSTEM_PROMPT = "You describe documents briefly and accurately. You never invent facts."


LANGUAGE_NAMES = {"de": "German", "en": "English", "fr": "French", "es": "Spanish", "it": "Italian", "nl": "Dutch"}

_DE_WORDS = frozenset("der die das und ist ein eine für mit von zu den dem des auf im über nicht sich bei".split())
_EN_WORDS = frozenset("the and is for with of to this that it its are was by from".split())


def guess_language(text: str) -> str | None:
    """Return ``"de"`` or ``"en"`` when a text clearly is one of them, else ``None`` (stop-word count)."""
    words = [w.strip(".,;:!?()\"'").lower() for w in (text or "").split()]
    german = sum(w in _DE_WORDS for w in words)
    english = sum(w in _EN_WORDS for w in words)
    if german >= 2 and german >= 2 * english:
        return "de"
    if english >= 2 and english >= 2 * german:
        return "en"
    return None


def document_language(record: Any) -> str | None:
    """Return the language code recognised for the document (``language`` in the stored metadata)."""
    try:
        metadata = json.loads(record.ai_metadata or "{}")
    except ValueError:
        return None
    code = str(metadata.get("language") or "").strip().lower()[:2] if isinstance(metadata, dict) else ""
    return code or None


def summary_language_mismatch(record: Any) -> bool:
    """Return whether the stored description is clearly German or English but the document is the other."""
    try:
        metadata = json.loads(record.ai_metadata or "{}")
    except ValueError:
        return False
    if not isinstance(metadata, dict):
        return False
    wanted = document_language(record)
    found = guess_language(str(metadata.get("summary") or ""))
    return wanted in ("de", "en") and found is not None and found != wanted


def build_summary_messages(text: str, language: str | None = None) -> list[dict[str, str]]:
    """Return the chat messages for one description request, naming the document language when it is known."""
    where = f"in {LANGUAGE_NAMES[language]}" if language in LANGUAGE_NAMES else "in the document's own language"
    prompt = (
        f"Describe the document below in two to three plain sentences, {where}. "
        "Say what kind of document it is, who it is from and what it is about or asks for. "
        "Use only what the text states. No addresses, account numbers or other personal identifiers. "
        "Return only the sentences, no heading, no list.\n\n"
        f"Document text:\n{text[:MAX_INPUT_CHARS]}"
    )
    return [{"role": "system", "content": SUMMARY_SYSTEM_PROMPT}, {"role": "user", "content": prompt}]


_REFUSAL_RE = re.compile(
    r"^(i('m| am)? (sorry|unable)|i can(no|')t|sorry|as an ai|entschuldigung|es tut mir leid|ich kann (das |diese |dieses )?nicht)",
    re.IGNORECASE,
)


def clean_summary(raw: str | None) -> str:
    """Trim an answer to plain sentences without quotes or markdown markers; a refusal gives an empty text."""
    text = " ".join((raw or "").strip().strip('"').strip().split())[:700]
    return "" if _REFUSAL_RE.match(text) else text


def generate_summary(record: Any, level: str, model_override: str | None = None) -> tuple[str, str] | None:
    """Return ``(summary, model)`` for *record* at quality *level*, or ``None`` if AI may not be used.

    An account's own key (or its Tribe's) is used as configured; *level* then does not matter.
    *model_override* names another model of the instance gateway. It is only for the admin comparison, which
    stores nothing, and is ignored for accounts with their own key.
    """
    if level not in levels():
        raise ValueError(f"Unknown quality level: {level}")
    if not (record.ocr_text or "").strip() or not ai_enabled_for_file(record.id):
        return None
    messages = build_summary_messages(record.ocr_text, document_language(record))
    answer, model = ask_model(record, messages, level, model_override)
    summary = clean_summary(answer)
    return (summary, model) if summary else None


def ask_model(
    record: Any,
    messages: list[dict[str, str]],
    level: str,
    model_override: str | None = None,
    *,
    several: bool = False,
) -> tuple[str, str]:
    """Send one small request about *record* and return ``(answer, model)``. The caller checks the AI switch.

    With *several* the request also holds the text of other documents, so it never uses the key that allows training.
    """
    own = effective_ai_config(record.owner_id, tribe_id=record.tribe_id)
    with ai_owner_scope(record.owner_id), ai_file_scope(None if several else record.id):
        if own:
            provider, model = build_user_provider(own), own["model"]
        else:
            from app.utils.ai_provider import instance_provider

            provider, model = instance_provider(), model_override or model_for(level)
        answer = provider.chat_completion(messages=messages, model=model, temperature=0)
    return answer, model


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


def summary_fits_language(record: Any, summary: str) -> bool:
    """Return False when *summary* is clearly German or English but the other language than the document."""
    wanted = document_language(record)
    found = guess_language(summary)
    return not (wanted in ("de", "en") and found is not None and found != wanted)


def mark_language_failed(record: Any) -> None:
    """Remember that a rewrite in the document language failed, so later runs do not pay for it again."""
    try:
        metadata = json.loads(record.ai_metadata or "{}")
    except ValueError:
        metadata = {}
    if isinstance(metadata, dict):
        metadata["summary_language_failed"] = True
        record.ai_metadata = json.dumps(metadata, ensure_ascii=False)


def language_failed(record: Any) -> bool:
    """Return whether a rewrite in the document language was already tried without success."""
    try:
        metadata = json.loads(record.ai_metadata or "{}")
    except ValueError:
        return False
    return isinstance(metadata, dict) and bool(metadata.get("summary_language_failed"))
