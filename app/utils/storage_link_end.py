"""Let the links at storage services end when a document may no longer be shared."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime, timezone

from sqlalchemy.orm import Session

from app.models import StorageLink


def end_soon(db: Session, file_ids: Sequence[int]) -> int:
    """Mark the links of these documents as over; the worker ends them within minutes. The caller commits."""
    return (
        db.query(StorageLink)
        .filter(StorageLink.file_id.in_(file_ids), StorageLink.ended_at.is_(None))
        .update({StorageLink.expires_at: datetime.now(timezone.utc)}, synchronize_session="fetch")
    )
