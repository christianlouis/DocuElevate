"""The block of ten questions a person works through, with what is done of it.

A block stays the same until every question of it is settled, also when the person leaves the page and comes back, so
that "7 of 10 done" is something to finish. It is kept in the browser session, one for each kind of question that can be
chosen on the cards, and only until the end of the day: by tomorrow something else may be more urgent.

The session only names questions. What a person may see is decided anew on every request, so a question that was settled
elsewhere, or that is not theirs any more, simply counts as done.
"""

from __future__ import annotations

import datetime as dt
from collections.abc import Sequence
from typing import Any

from fastapi import Request

from app.utils.question_levels import ROUND_SIZE

SESSION_KEY = "question_blocks"
_ALL = "all"


def _today() -> str:
    return dt.datetime.now(dt.timezone.utc).date().isoformat()


def _stored(request: Request) -> dict[str, list[int]]:
    """Return the blocks of today."""
    session: dict[str, Any] = request.scope.get("session") or {}
    kept = session.get(SESSION_KEY)
    return dict(kept["ids"]) if kept and kept["day"] == _today() else {}


def current_block(
    request: Request, open_ids: Sequence[int], kind: str | None = None, first: int | None = None
) -> tuple[list[int], int]:
    """Return the questions that are left of the block and how many of it are done; start a new block if none is left.

    *open_ids* are all questions the person may answer, in the order they are asked. The question *first*, which was
    tapped in a notification, always belongs to the block and comes before the others.
    """
    blocks = _stored(request)
    known = set(open_ids)
    first = first if first in known else None
    block = blocks.get(kind or _ALL, [])
    if not known.intersection(block):
        block = []
    if first is not None and first not in block:
        if len(block) >= ROUND_SIZE:  # the last open one makes room and comes back in the next block
            dropped = [number for number in block if number in known][-1]
            block = [number for number in block if number != dropped]
        block = [first, *block]
    block = [*block, *(number for number in open_ids if number not in block)][:ROUND_SIZE]
    if block != blocks.get(kind or _ALL):
        request.session[SESSION_KEY] = {"day": _today(), "ids": {**blocks, kind or _ALL: block}}
    left = sorted((number for number in block if number in known), key=lambda number: number != first)
    return left, len(block) - len(left)


def unfinished_block(request: Request, open_ids: Sequence[int]) -> tuple[int, int] | None:
    """Return how many questions are done and left of a block that was begun, or ``None``."""
    block = _stored(request).get(_ALL, [])
    left = len(set(open_ids).intersection(block))
    return (len(block) - left, left) if 0 < left < len(block) else None
