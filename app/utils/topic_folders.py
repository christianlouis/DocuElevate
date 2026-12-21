"""Own topic folders (#1609): a short list of topic names per person, with a Tribe default.

When a list is set, the metadata prompt asks the AI to pick exactly one name from it, or "Sonstiges". The choice
is stored as ``bereich`` in the document's metadata and fills the ``{Bereich}`` placeholder of folder templates.
Changing a document's topic later moves nothing; it only matters for deliveries after the change.
"""

from __future__ import annotations

import json
import logging
from typing import Any

from sqlalchemy.orm import Session

from app.utils.filename_utils import sanitize_filename

logger = logging.getLogger(__name__)

#: Most topics in one list.
MAX_TOPICS = 30
#: Longest topic name.
MAX_TOPIC_LENGTH = 60
#: The answer when no topic fits, and the folder name when a document has no topic.
FALLBACK_TOPIC = "Sonstiges"
#: Key of the chosen topic in the stored metadata.
METADATA_KEY = "bereich"


class TopicListError(ValueError):
    """A topic list breaks a limit (too many names, a name too long or unusable as a folder name)."""


def clean_topics(raw: list[Any] | None) -> list[str]:
    """Return the trimmed, de-duplicated list in its given order; raise :class:`TopicListError` when it is invalid.

    Each name must survive ``sanitize_filename`` unchanged, so it can be a folder name as it is.
    """
    topics: list[str] = []
    seen: set[str] = set()
    for item in raw or []:
        name = " ".join(str(item or "").split())
        if not name:
            continue
        if len(name) > MAX_TOPIC_LENGTH:
            raise TopicListError(f"Topic name longer than {MAX_TOPIC_LENGTH} characters: {name[:20]}…")
        if sanitize_filename(name) != name or name in {".", ".."}:
            raise TopicListError(f"Topic name cannot be a folder name: {name}")
        if name.casefold() in seen:
            continue
        seen.add(name.casefold())
        topics.append(name)
    if len(topics) > MAX_TOPICS:
        raise TopicListError(f"At most {MAX_TOPICS} topics")
    return topics


def parse_stored(value: str | None) -> list[str]:
    """Return a stored list; anything unreadable counts as no list."""
    if not value:
        return []
    try:
        data = json.loads(value)
    except (TypeError, ValueError):
        return []
    if not isinstance(data, list):
        return []
    try:
        return clean_topics(data)
    except TopicListError:
        return []


def dump(topics: list[str]) -> str | None:
    """Return the stored form of *topics*; an empty list is stored as NULL."""
    return json.dumps(topics, ensure_ascii=False) if topics else None


def user_topics(db: Session, user_id: str | None) -> list[str]:
    """Return the person's own list (empty when none is set)."""
    from app.models import UserProfile

    if not user_id:
        return []
    profile = db.query(UserProfile).filter(UserProfile.user_id == user_id).first()
    return parse_stored(getattr(profile, "topic_folders", None)) if profile else []


def tribe_topics(db: Session, tribe_id: str | None) -> list[str]:
    """Return the Tribe default list (empty when none is set)."""
    from app.models import TribeSettings

    if not tribe_id:
        return []
    row = db.query(TribeSettings).filter(TribeSettings.tribe_id == tribe_id).first()
    return parse_stored(getattr(row, "topic_folders", None)) if row else []


def topics_for_file(db: Session, record: Any) -> list[str]:
    """Return the list that applies to *record*: the owner's own list, else its Tribe's default."""
    if record is None:
        return []
    # Single-user mode stores files without an owner; their list is kept under the user id "default".
    owner = getattr(record, "owner_id", None) or "default"
    return user_topics(db, owner) or tribe_topics(db, getattr(record, "tribe_id", None))


def topics_for_file_id(file_id: int | None) -> list[str]:
    """Return the list for a document id; never raises (no list on any error)."""
    if file_id is None:
        return []
    try:
        from app.database import SessionLocal
        from app.models import FileRecord

        with SessionLocal() as db:
            return topics_for_file(db, db.get(FileRecord, file_id))
    except Exception as exc:  # noqa: BLE001 - topics are optional; extraction goes on without them
        logger.warning("Could not read topic folders for file %s (%s)", file_id, type(exc).__name__)
        return []


def prompt_rule(topics: list[str]) -> str:
    """Return the extra prompt field asking the model to choose one topic, or "" without a list."""
    if not topics:
        return ""
    choices = ", ".join(json.dumps(t, ensure_ascii=False) for t in topics + [FALLBACK_TOPIC])
    return (
        f"17. **{METADATA_KEY}**: The topic folder this document belongs in. Answer exactly one value from this "
        f"list, written exactly as given: [{choices}]. Use {json.dumps(FALLBACK_TOPIC)} when none fits.\n"
    )


def normalize_topic(metadata: dict[str, Any], topics: list[str]) -> None:
    """Constrain ``metadata["bereich"]`` to *topics* or the fallback; drop it when there is no list."""
    if not topics:
        metadata.pop(METADATA_KEY, None)
        return
    answer = " ".join(str(metadata.get(METADATA_KEY) or "").split()).casefold()
    match = next((t for t in topics if t.casefold() == answer), None)
    metadata[METADATA_KEY] = match or FALLBACK_TOPIC


def topic_of(record: Any) -> str:
    """Return the stored topic of *record*, or the fallback when it has none."""
    try:
        metadata = json.loads(getattr(record, "ai_metadata", None) or "{}")
    except (TypeError, ValueError):
        metadata = {}
    value = metadata.get(METADATA_KEY) if isinstance(metadata, dict) else None
    name = " ".join(str(value or "").split())
    return name or FALLBACK_TOPIC
