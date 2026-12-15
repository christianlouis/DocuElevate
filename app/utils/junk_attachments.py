"""Recognise machine-generated mail attachments that are not documents.

Some mailboxes carry thousands of attachments that a mail server or appliance generated, such as Sophos UTM
``u2d-desc-*.txt`` update notes or SpamAssassin reports. They pass the file-type filter (plain text is allowed)
but are never documents the user wants to file. IMAP intake skips attachments whose name matches
``settings.imap_attachment_exclude_patterns``; :mod:`app.utils.junk_cleanup` removes the ones already imported.
"""

from __future__ import annotations

import fnmatch
import os

#: Named groups of filename patterns, used by the cleanup command (``--group``).
JUNK_GROUPS: dict[str, tuple[str, ...]] = {
    # Sophos UTM "Up2Date package description" notes, one per firmware/pattern update mail.
    "sophos-up2date": ("u2d-desc-*.txt",),
    # Notes that mail servers attach when they flag spam or strip an attachment.
    "mail-system": (
        "SpamAssassinReport.txt",
        "mailscanner-information.txt",
        "warning.txt",
        "warning[0-9]*.txt",
        "deliverystatus.txt",
        "deliveryproblems.txt",
    ),
}


def parse_patterns(raw: str | None) -> tuple[str, ...]:
    """Split a comma- or newline-separated pattern setting into clean glob patterns."""
    if not raw:
        return ()
    parts = raw.replace("\n", ",").split(",")
    return tuple(part.strip() for part in parts if part.strip())


def matches_any(filename: str | None, patterns: tuple[str, ...] | list[str]) -> bool:
    """Return True when the attachment's base name matches one of the glob patterns (case-insensitive)."""
    if not filename or not patterns:
        return False
    name = os.path.basename(filename.replace("\\", "/")).lower()
    return any(fnmatch.fnmatchcase(name, pattern.lower()) for pattern in patterns)


def is_excluded_attachment(filename: str | None, raw_patterns: str | None = None) -> bool:
    """Return True when IMAP intake should skip this attachment by name.

    ``raw_patterns`` defaults to ``settings.imap_attachment_exclude_patterns``.
    """
    if raw_patterns is None:
        from app.config import settings

        raw_patterns = getattr(settings, "imap_attachment_exclude_patterns", "")
    return matches_any(filename, parse_patterns(raw_patterns))
