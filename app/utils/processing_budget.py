"""Shared elapsed-time allowance for scan clean-up and unreadable text repair."""

import math
import signal
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any


@dataclass
class ProcessingBudget:
    """Track seconds actually spent across tasks, excluding time waiting in queues."""

    pages: int
    spent_seconds: float = field(default=0.0, init=False)

    def remaining(self) -> float:
        """Return the document's unspent allowance in seconds."""
        limit = min(300, max(60, self.pages * 15))
        return max(0.0, limit - self.spent_seconds)

    def spend(self, seconds: float) -> None:
        """Debit elapsed time without allowing negative usage to renew the budget."""
        if not math.isfinite(seconds) or seconds < 0:
            raise ValueError("Elapsed time must be finite and nonnegative")
        self.spent_seconds += min(seconds, self.remaining())

    @classmethod
    def from_metadata(cls, pages: int, metadata: dict[str, Any]) -> "ProcessingBudget":
        """Restore elapsed time from a document's parsed ai_metadata."""
        budget = cls(pages)
        saved = metadata.get("processing_budget")
        if isinstance(saved, dict):
            budget.spend(saved.get("spent_seconds", 0.0))
        return budget

    def save(self, metadata: dict[str, Any]) -> None:
        """Update only the budget entry in a document's parsed ai_metadata."""
        metadata["processing_budget"] = {"pages": self.pages, "spent_seconds": self.spent_seconds}


def remaining_time(deadline: float) -> float:
    """Stop before starting another operation after expiry."""
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError
    return remaining


@contextmanager
def time_limit(deadline: float) -> Iterator[None]:
    """Interrupt even a long Pillow or PDF operation in a prefork worker."""

    def expired(*_: Any) -> None:
        raise TimeoutError

    # Keep the cooperative deadline checks for threads and non-POSIX platforms.
    if (
        threading.current_thread() is not threading.main_thread()
        or not hasattr(signal, "setitimer")
        or signal.getitimer(signal.ITIMER_REAL)[0]
    ):
        yield
        return
    previous = signal.signal(signal.SIGALRM, expired)
    try:
        signal.setitimer(signal.ITIMER_REAL, remaining_time(deadline))
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous)
