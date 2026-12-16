"""Shared elapsed-time allowance for scan clean-up and unreadable text repair."""

import math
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
