"""Learn from a user's own metadata corrections (#1709).

When a user corrects a field the AI filled in, the pair (AI value → user value) is stored with the sender the AI
named. When a later document of the same owner mentions that sender, up to a few recent corrections are added to
the extraction prompt as short examples. No document text is stored or reused, corrections never cross accounts,
and the whole feature is off unless ``METADATA_LEARN_FROM_CORRECTIONS`` is on.
"""

from __future__ import annotations

import json
import logging
import re
import unicodedata
from typing import Any

from sqlalchemy.orm import Session

from app.config import settings
from app.models import FileRecord, MetadataCorrection

logger = logging.getLogger(__name__)

LEARNED_FIELDS = ("title", "document_type", "absender", "empfaenger", "kommunikationsart", "date", "tags", "filename")
MAX_EXAMPLES = 6
_CANDIDATE_SENDERS = 300
_MIN_KEY_LENGTH = 3
_VALUE_LIMIT = 160


def normalise(name: str | None) -> str:
    """Lower-case letters and digits only, accents removed: 'Stadtwerke München GmbH' -> 'stadtwerkemunchengmbh'."""
    if not name:
        return ""
    text = unicodedata.normalize("NFKD", str(name)).encode("ascii", "ignore").decode()
    return re.sub(r"[^a-z0-9]", "", text.lower())


def _value(value: Any) -> str:
    if isinstance(value, list):
        value = ", ".join(str(v) for v in value)
    return str(value or "")[:_VALUE_LIMIT]


def _sender(metadata: dict[str, Any]) -> str:
    for key in ("correspondent", "absender"):
        value = str(metadata.get(key) or "").strip()
        if value and value.lower() != "unknown":
            return value[:300]
    return ""


def record_corrections(
    db: Session, record: FileRecord, before: dict[str, Any], changed: dict[str, Any], owner_id: str | None
) -> int:
    """Store one row per field the user changed whose previous value came from the AI. The caller commits."""
    if not settings.metadata_learn_from_corrections or not owner_id:
        return 0
    already_edited = set(before.get("edited_fields") or [])
    sender = _sender(before)
    count = 0
    for field, new in changed.items():
        if field not in LEARNED_FIELDS or field not in before:
            continue
        if field in already_edited:
            # Back to what the AI had said: the correction was taken back, so nothing may be learned from it.
            db.query(MetadataCorrection).filter_by(file_id=record.id, field=field, ai_value=_value(new)).delete()
            continue
        old = before.get(field)
        if _value(old) == _value(new):
            continue
        db.add(
            MetadataCorrection(
                owner_id=owner_id,
                file_id=record.id,
                field=field,
                ai_value=_value(old),
                user_value=_value(new),
                correspondent=sender or None,
                correspondent_key=normalise(sender) or None,
            )
        )
        count += 1
    return count


def examples_for(db: Session, owner_id: str | None, text: str) -> list[MetadataCorrection]:
    """Recent corrections of *owner_id* for senders whose name occurs in *text*."""
    if not settings.metadata_learn_from_corrections or not owner_id or not text:
        return []
    haystack = normalise(text)
    rows = (
        db.query(MetadataCorrection.correspondent_key)
        .filter(MetadataCorrection.owner_id == owner_id, MetadataCorrection.correspondent_key.isnot(None))
        .group_by(MetadataCorrection.correspondent_key)
        .limit(_CANDIDATE_SENDERS)
        .all()
    )
    keys = [key for (key,) in rows if key and len(key) >= _MIN_KEY_LENGTH and key in haystack]
    if not keys:
        return []
    return (
        db.query(MetadataCorrection)
        .filter(MetadataCorrection.owner_id == owner_id, MetadataCorrection.correspondent_key.in_(keys))
        .order_by(MetadataCorrection.created_at.desc(), MetadataCorrection.id.desc())
        .limit(MAX_EXAMPLES)
        .all()
    )


def prompt_section(examples: list[MetadataCorrection]) -> str:
    """The prompt text for *examples*, or "" when there are none."""
    if not examples:
        return ""
    lines = [
        "- **Corrections by this user**: For documents from these senders the user corrected earlier answers. "
        "Follow the corrected style when the new document is of the same kind; do not copy values that do not fit."
    ]
    for item in examples:
        lines.append(
            f"  - Sender {json.dumps(item.correspondent or '', ensure_ascii=False)}: {item.field} "
            f"{json.dumps(item.ai_value or '', ensure_ascii=False)} → "
            f"{json.dumps(item.user_value or '', ensure_ascii=False)}"
        )
    return "\n".join(lines) + "\n"


def prompt_section_for_file_id(file_id: int | None, text: str) -> str:
    """Prompt text for a document id; never raises."""
    if file_id is None or not settings.metadata_learn_from_corrections:
        return ""
    try:
        from app.database import SessionLocal

        with SessionLocal() as db:
            record = db.get(FileRecord, file_id)
            return prompt_section(examples_for(db, record.owner_id if record else None, text))
    except Exception as exc:  # noqa: BLE001 - examples are optional; extraction goes on without them
        logger.warning("Could not read metadata corrections for file %s (%s)", file_id, type(exc).__name__)
        return ""
