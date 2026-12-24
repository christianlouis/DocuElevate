"""Stored times for answers of the API."""

from datetime import datetime, timezone


def as_utc(value: datetime | None) -> datetime | None:
    """Return a stored time with its zone, so that JSON says it is UTC.

    SQLite, and databases once moved from it, return times without a zone. A browser reads those as local time.
    """
    return value.replace(tzinfo=timezone.utc) if value is not None and value.tzinfo is None else value
