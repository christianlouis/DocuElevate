"""Logging safeguards for providers that may include sensitive data in output."""

import logging
from collections.abc import Iterator
from contextlib import contextmanager

SENSITIVE_PROVIDER_LOGGERS = (
    "openai",
    "openai._base_client",
    # Apprise DEBUG messages can contain complete provider request payloads,
    # including API tokens and recipient identifiers.
    "apprise",
)

# Bank messages contain account data, names and the product registration number at every level.
SILENT_LOGGERS = ("fints", "mt940")


def restrict_sensitive_provider_logging(*_args: object, **_kwargs: object) -> None:
    """Prevent third-party SDKs from logging prompts, documents, or credentials."""
    for logger_name in SENSITIVE_PROVIDER_LOGGERS:
        logging.getLogger(logger_name).setLevel(logging.WARNING)
    for logger_name in SILENT_LOGGERS:
        logging.getLogger(logger_name).setLevel(logging.CRITICAL)


@contextmanager
def silent_apprise_setup() -> Iterator[None]:
    """Mute Apprise while it reads service addresses: its warnings and errors quote tokens and whole addresses."""
    apprise_logger = logging.getLogger("apprise")
    previous = apprise_logger.level
    apprise_logger.setLevel(logging.CRITICAL + 1)
    try:
        yield
    finally:
        apprise_logger.setLevel(previous)
