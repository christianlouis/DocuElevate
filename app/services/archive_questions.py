"""Find the documents that answer a question about the whole archive (#478).

One small AI request turns the question into a plan: words to search for, and a period, sender or amount when the
question names one.  The search itself runs without AI: full text and, unless a filter narrows the list, meaning.
Only documents the user may open are searched, and only those that may go to an AI: the owner (or the recipients of
shared post) did not object, and the protection level is not ``E``.  :mod:`app.services.mcp_tools` applies the same
rules for connected assistants, so its search is used here.
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import date
from typing import Any

from fastapi import HTTPException, Request
from mcp.server.mcpserver.exceptions import ToolError
from sqlalchemy.orm import Session

from app.config import settings
from app.models import FileRecord
from app.services.mcp_oauth import SCOPE_FULLTEXT, SCOPE_SENSITIVE
from app.services.mcp_tools import (
    Caller,
    Document,
    Hit,
    _contains,
    _in_period,
    _in_range,
    _scan_slot,
    _text_hits,
    _visible,
    visible_documents,
)
from app.utils.protection import agent_view
from app.utils.user_scope import get_current_owner_id

logger = logging.getLogger(__name__)

LOOKUP = "lookup"
LIST = "list"
ANALYSIS = "analysis"

#: Documents that go to the AI for a question with a period, a sender or an amount.
LIST_LIMIT = 50
#: The same when the user does not want a list but one answer.
LOOKUP_LIMIT = 20
_MAX_QUERIES = 3
_RANK_CONSTANT = 60


@dataclass(frozen=True)
class QuestionPlan:
    """What to search for."""

    kind: str
    queries: tuple[str, ...] = ()
    sender: str | None = None
    date_from: date | None = None
    date_to: date | None = None
    min_amount: float | None = None
    max_amount: float | None = None

    @property
    def filtered(self) -> bool:
        """Whether the question names a period, a sender or an amount."""
        return any(
            value is not None for value in (self.sender, self.date_from, self.date_to, self.min_amount, self.max_amount)
        )

    def matches(self, document: Document) -> bool:
        """Return whether the header data of *document* fits the filters."""
        return (
            _in_period(document.day, self.date_from, self.date_to)
            and _in_range(document.amounts, self.min_amount, self.max_amount)
            and _contains(self.sender, document.senders)
        )


@dataclass
class Evidence:
    """The documents for the answer, best first, and how many fit in total."""

    results: list[dict[str, Any]]
    total: int
    strategy: str

    @property
    def coverage(self) -> dict[str, Any]:
        """What the AI and the user are told about how complete the evidence is."""
        return {
            "strategy": self.strategy,
            "evidence_documents": len(self.results),
            "matching_documents": self.total,
            "truncated": self.total > len(self.results),
        }


# ---------------------------------------------------------------------------
# Plan
# ---------------------------------------------------------------------------

_PLAN_PROMPT = (
    "Plan how to search a private document archive (letters, invoices, contracts, statements) for the question below. "
    "Do not answer it. Return one JSON object only with these keys:\n"
    'kind: "analysis" when the answer needs counting, adding up, comparing or a trend over many documents; '
    '"list" when the user wants to see the documents that fit; otherwise "lookup".\n'
    "queries: 1 to 3 short full-text queries of one to four words each. Use only words that stand in the documents, "
    "such as names, subjects and document types, in the language the documents are probably written in; add a second "
    "query with a synonym or the other language when it helps. No filler words, no periods, no amounts.\n"
    "sender: name of the sender, only when the question asks for post from that sender, else null.\n"
    "date_from, date_to: YYYY-MM-DD, only when the question limits when the document was written, else null.\n"
    "min_amount, max_amount: numbers, only when the question limits the amount, else null."
)


def _day(value: Any) -> date | None:
    try:
        return date.fromisoformat(str(value or "")[:10])
    except ValueError:
        return None


def _amount(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def read_plan(answer: str, fallback: QuestionPlan) -> QuestionPlan:
    """Turn the AI's answer into a plan. Whatever it got wrong is left out; without JSON the *fallback* is used."""
    match = re.search(r"\{.*\}", answer, re.DOTALL)
    try:
        data = json.loads(match[0]) if match else None
    except ValueError:
        data = None
    if not isinstance(data, dict):
        return fallback
    raw = data.get("queries")
    words = [" ".join(text.split())[:120] for text in raw if isinstance(text, str)] if isinstance(raw, list) else []
    sender = data.get("sender")
    first, last = _day(data.get("date_from")), _day(data.get("date_to"))
    low, high = _amount(data.get("min_amount")), _amount(data.get("max_amount"))
    return QuestionPlan(
        kind=data["kind"] if data.get("kind") in (LOOKUP, LIST, ANALYSIS) else fallback.kind,
        queries=tuple(dict.fromkeys(text for text in words if text))[:_MAX_QUERIES] or fallback.queries,
        sender=" ".join(sender.split())[:200] or None if isinstance(sender, str) else None,
        date_from=None if first and last and first > last else first,
        date_to=None if first and last and first > last else last,
        min_amount=None if low is not None and high is not None and low > high else low,
        max_amount=None if low is not None and high is not None and low > high else high,
    )


def plan_question(
    question: str,
    earlier: list[str],
    fallback: QuestionPlan,
    complete: Callable[[list[dict[str, str]]], str],
) -> QuestionPlan:
    """Plan the search with one short AI request; without a usable answer the *fallback* is used.

    Args:
        question: What the user asks now.
        earlier: Earlier questions of the same conversation, so that "and in 2025?" is understood.
        fallback: Plan made without AI.
        complete: Sends chat messages to the AI and returns its answer.
    """
    context = "".join(f"EARLIER QUESTION: {text[:1000]}\n" for text in earlier[-2:])
    messages = [
        {"role": "system", "content": _PLAN_PROMPT},
        {"role": "user", "content": f"TODAY: {date.today().isoformat()}\n{context}QUESTION: {question}"},
    ]
    try:
        return read_plan(complete(messages), fallback)
    except Exception as exc:  # noqa: BLE001 - the answer itself reports an AI that does not work
        logger.info("Question could not be planned, searching its words: %s", type(exc).__name__)
        return fallback


# ---------------------------------------------------------------------------
# Search
# ---------------------------------------------------------------------------


def _caller(request: Request, db: Session) -> Caller:
    """The asking user. Their own question may use everything up to level D2, as reading the document did."""
    return Caller(get_current_owner_id(request) or "", [SCOPE_FULLTEXT, SCOPE_SENSITIVE], None, request, db)


def header_fields(record: Any) -> dict[str, Any]:
    """Return date and sender of a document for the list of sources."""
    view = agent_view(record)
    return {"date": view.get("date") or view.get("received"), "sender": view.get("sender")}


def _full_text(caller: Caller, plan: QuestionPlan) -> tuple[list[int], dict[int, Hit]]:
    """Return the documents that fit the filters of *plan* (newest first) and those of them its words are found in."""
    with _scan_slot():
        days = {
            document.row.id: document.day or date.min
            for document in _visible(caller, metadata=plan.filtered)
            if document.content_allowed and (not plan.filtered or plan.matches(document))
        }
        hits: dict[int, Hit] = {}
        if plan.queries and settings.enable_search and days:
            hits, _ = _text_hits(caller, list(plan.queries), list(days), "auto", set())
    return sorted(days, key=lambda file_id: (days[file_id], file_id), reverse=True), hits


def _results(
    caller: Caller, ids: list[int], passages: dict[int, dict[str, Any]], question: str, source: str
) -> list[dict[str, Any]]:
    """Describe *ids* for the AI: header data, and the found passage or the parts of the text around the words."""
    from app.api.knowledge import _focused_research_excerpt

    documents = visible_documents(caller, ids)
    allowed = [file_id for file_id in ids if file_id in documents and documents[file_id].content_allowed]
    without = [file_id for file_id in allowed if file_id not in passages]
    rows = caller.db.query(FileRecord.id, FileRecord.ocr_text).filter(FileRecord.id.in_(without))
    texts = {row.id: _focused_research_excerpt(row.ocr_text, question) for row in rows.yield_per(10)} if without else {}
    results = []
    for file_id in allowed:
        header = documents[file_id].header(details=True)
        passage = passages.get(file_id)
        results.append(
            {
                "document_id": file_id,
                "title": header["title"],
                "filename": documents[file_id].row.original_filename,
                "source_url": f"/files/{file_id}",
                "date": header["date"] or header["received"],
                "sender": header["sender"],
                "recipient": header["recipient"],
                "type": header["type"],
                "amounts": header["amounts"],
                "summary": header.get("summary"),
                "text": passage["text"] if passage else texts.get(file_id, ""),
                "score": passage.get("score") if passage else None,
                "match_source": passage.get("match_source") if passage else source,
            }
        )
    return results


def _by_meaning(
    request: Request, db: Session, query: str, limit: int, score_threshold: float | None
) -> dict[int, dict[str, Any]]:
    from app.api.knowledge import KnowledgeSearchRequest, _search_knowledge

    # More than needed, because documents that must not go to the AI are taken out afterwards.
    body = KnowledgeSearchRequest(query=query[:4000], limit=min(50, limit * 3), score_threshold=score_threshold)
    return {hit["document_id"]: hit for hit in _search_knowledge(request, body, db)["results"]}


def find_evidence(
    request: Request, db: Session, plan: QuestionPlan, query: str, limit: int, score_threshold: float | None
) -> Evidence:
    """Return the documents to answer from.

    Args:
        request: Request of the asking user.
        db: Database session.
        plan: What to search for.
        query: The question with its context, for the search by meaning.
        limit: Most documents for a question without filters.
        score_threshold: Least similarity for the search by meaning.
    """
    caller = _caller(request, db)
    try:
        fitting, hits = _full_text(caller, plan)
        text_failed = not settings.enable_search
    except ToolError as exc:
        logger.warning("Full-text search for a question failed: %s", exc)
        fitting, hits, text_failed = [], {}, True

    if plan.filtered and fitting:
        # Words that stand nowhere must not hide documents that fit the filters.
        found = list(hits) or fitting
        ids = found[: LIST_LIMIT if plan.kind == LIST else max(limit, LOOKUP_LIMIT)]
        return Evidence(_results(caller, ids, {}, query, "filter"), len(found), "filtered_list")
    if plan.filtered and not text_failed:
        # Nothing fits: look without the filters, and tell the AI so.
        found = find_evidence(request, db, without_filters(plan), query, limit, score_threshold)
        return replace(found, strategy="nothing_fits_period_sender_or_amount")

    passages: dict[int, dict[str, Any]] = {}
    if settings.vector_index_enabled:
        try:
            passages = _by_meaning(request, db, query, limit, score_threshold)
        except HTTPException:
            if text_failed:
                raise
    ranks: dict[int, float] = {}
    for ordered in (list(passages), list(hits)[: limit * 3]):
        for rank, file_id in enumerate(ordered):
            ranks[file_id] = ranks.get(file_id, 0.0) + 1 / (_RANK_CONSTANT + rank)
    ids = sorted(ranks, key=lambda file_id: (-ranks[file_id], -file_id))
    results = _results(caller, ids, passages, query, "keyword")[:limit]
    return Evidence(results, len(results), "focused_answer")


def without_filters(plan: QuestionPlan) -> QuestionPlan:
    """Return *plan* with its words only."""
    return replace(plan, sender=None, date_from=None, date_to=None, min_amount=None, max_amount=None)
