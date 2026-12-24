"""Keep secret URL parts out of log lines (#1526)."""

from __future__ import annotations

import logging
import re

FEED_PATH_RE = re.compile(r"/calendar/[^/\s?\"]+\.ics")
MASK = "/calendar/[REDACTED].ics"
EXPORT_PATH_RE = re.compile(r"/tax-export/[^/\s?\"]+")
EXPORT_MASK = "/tax-export/[REDACTED]"
INVITE_PATH_RE = re.compile(r"/invite/(?!with/|accept\b)[^/\s\"]+")
INVITE_MASK = "/invite/[REDACTED]"
APP_LINK_RE = re.compile(r"(/go/app|/app-login/disconnect/\d+)/[^/\s?\"]+")
APP_LINK_MASK = r"\1/[REDACTED]"
ANSWER_LINK_RE = re.compile(r"(?<![^\s\"/])/a/[^/\s?\"]+")
ANSWER_LINK_MASK = "/a/[REDACTED]"
EMERGENCY_RE = re.compile(r"(?<![^\s\"/])/emergency/[^/\s?\"]+")
EMERGENCY_MASK = "/emergency/[REDACTED]"


def mask_feed_path(text: str) -> str:
    """Replace the secret in any calendar, tax export, invitation, answer or emergency path inside ``text``."""
    text = EXPORT_PATH_RE.sub(EXPORT_MASK, FEED_PATH_RE.sub(MASK, text))
    text = EMERGENCY_RE.sub(EMERGENCY_MASK, ANSWER_LINK_RE.sub(ANSWER_LINK_MASK, text))
    return APP_LINK_RE.sub(APP_LINK_MASK, INVITE_PATH_RE.sub(INVITE_MASK, text))


class MaskFeedTokenFilter(logging.Filter):
    """Logging filter for the server's access log: masks the calendar token in the request line."""

    def filter(self, record: logging.LogRecord) -> bool:
        """Mask the path argument (and the message) before the record is written."""
        if isinstance(record.args, tuple):
            record.args = tuple(mask_feed_path(a) if isinstance(a, str) else a for a in record.args)
        if isinstance(record.msg, str):
            record.msg = mask_feed_path(record.msg)
        return True


def install_access_log_filter() -> None:
    """Attach the filter to the uvicorn access log once."""
    target = logging.getLogger("uvicorn.access")
    if not any(isinstance(f, MaskFeedTokenFilter) for f in target.filters):
        target.addFilter(MaskFeedTokenFilter())
