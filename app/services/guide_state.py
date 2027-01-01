"""What a person answered on the guided pages, one JSON object per account (#2140)."""

from __future__ import annotations

import json
from typing import Any

from sqlalchemy.orm import Session

from app.models import GuideState


def load(db: Session, owner_id: str, part: str) -> dict[str, Any]:
    """Return the answers of one page, such as ``move``; empty when there are none."""
    return _all(db.get(GuideState, owner_id)).get(part, {})


def save(db: Session, owner_id: str, part: str, values: dict[str, Any]) -> None:
    """Replace the answers of one page and leave the others alone. The caller commits."""
    row = db.query(GuideState).filter_by(owner_id=owner_id).with_for_update().one_or_none()
    if row is None:
        row = GuideState(owner_id=owner_id, content="{}")
        db.add(row)
    content = {**_all(row), part: values}
    row.content = json.dumps({key: value for key, value in content.items() if value}, ensure_ascii=False)
    db.flush()


def _all(row: GuideState | None) -> dict[str, dict[str, Any]]:
    try:
        content = json.loads(str(row.content)) if row is not None else {}
    except ValueError:
        return {}
    return (
        {key: value for key, value in content.items() if isinstance(value, dict)} if isinstance(content, dict) else {}
    )
