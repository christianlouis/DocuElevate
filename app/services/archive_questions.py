"""Find the documents that answer a question about the whole archive (#478).

One small AI request turns the question into a plan: words to search for, and a period, sender or amount when the
question names one.  A question about what is due uses the deadlines DocuElevate already recognised.  The search itself runs without AI: full text and, unless a filter narrows the list, meaning.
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
from sqlalchemy.orm import Query, Session

from app.config import settings
from app.models import DocumentFact, FileRecord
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
DEADLINES = "deadlines"

#: Documents that go to the AI for a question with a period, a sender or an amount.
LIST_LIMIT = 100
#: The same when the user does not want a list but one answer.
LOOKUP_LIMIT = 20
_MAX_QUERIES = 3
_RANK_CONSTANT = 60
#: How much the age of a document counts next to one search.
_NEWNESS_WEIGHT = 0.5


@dataclass(frozen=True)
class QuestionPlan:
    """What to search for. For ``DEADLINES`` the period is when something is due, not when a document was written."""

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
    '"deadlines" when the user asks in general what is due, to be paid or to be done in a period, not about one named '
    'letter, contract, insurance, company or subject (when can I cancel my insurance: "lookup"); "list" when the user wants to see the documents that fit; otherwise "lookup".\n'
    "queries: 1 to 3 short full-text queries of one to four words each. Use only words that stand in the documents, "
    "such as names, subjects and document types, in the language the documents are probably written in; add a second "
    "query with a synonym or the other language when it helps. For one contract or subject the first query names only the thing itself in the words official letters use (Kfz-Versicherung for Autoversicherung), not what "
    "is asked about it. No filler words, no periods, no amounts.\n"
    'subject: the contract, company or thing the question is about, such as "car insurance"; null when it asks about '
    "everything.\n"
    "sender: name of the sender, only when the question asks for post from that sender, else null.\n"
    "date_from, date_to: YYYY-MM-DD, only when the question limits when the document was written, or for "
    '"deadlines" when things are due, else null.\n'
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
    sender, subject = data.get("sender"), data.get("subject")
    first, last = _day(data.get("date_from")), _day(data.get("date_to"))
    low, high = _amount(data.get("min_amount")), _amount(data.get("max_amount"))
    if data.get("kind") == DEADLINES and any(isinstance(name, str) and name.strip() for name in (sender, subject)):
        # The list of all deadlines would hide the one contract that is meant. Its period says when something is due,
        # not when the document was written, so it is no filter for the search.
        return QuestionPlan(
            LOOKUP, tuple(dict.fromkeys(text for text in words if text))[:_MAX_QUERIES] or fallback.queries
        )
    return QuestionPlan(
        kind=data["kind"] if data.get("kind") in (LOOKUP, LIST, ANALYSIS, DEADLINES) else fallback.kind,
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


def _deadline_line(fact: DocumentFact) -> str:
    amount = f"{fact.amount_cents / 100:.2f} {fact.currency or ''}".strip() if fact.amount_cents is not None else ""
    return ", ".join(str(part) for part in (fact.due_date, fact.label, fact.payee, amount) if part)


def _open_facts(caller: Caller) -> Query:
    """Return the open deadlines with a day, from the user's own documents, soonest first."""
    from app.utils.upcoming import facts_query

    facts = facts_query(caller.db, caller.request, caller.owner_id or None).filter(DocumentFact.due_date.isnot(None))
    return facts.order_by(DocumentFact.due_date, DocumentFact.id)


def _add_deadlines(caller: Caller, results: list[dict[str, Any]]) -> None:
    """Add what is known to be due to the found documents, such as the last day to cancel a contract."""
    if not results:
        return
    by_id = {result["document_id"]: result for result in results}
    for fact, _record in _open_facts(caller).filter(DocumentFact.file_id.in_(by_id)):
        by_id[fact.file_id].setdefault("deadlines", []).append(_deadline_line(fact))


def _deadlines(caller: Caller, plan: QuestionPlan, query: str) -> Evidence | None:
    """Return the documents with an open deadline in the period, soonest first; None when there is none.

    Without a period everything from today on counts.
    """
    facts = _open_facts(caller)
    first = plan.date_from or (None if plan.date_to else date.today())
    if first:
        facts = facts.filter(DocumentFact.due_date >= first)
    if plan.date_to:
        facts = facts.filter(DocumentFact.due_date <= plan.date_to)
    lines: dict[int, list[str]] = {}
    for fact, _record in facts:
        lines.setdefault(fact.file_id, []).append(_deadline_line(fact))
    allowed = visible_documents(caller, list(lines)) if lines else {}
    ids = [file_id for file_id in lines if file_id in allowed and allowed[file_id].content_allowed]
    if not ids:
        return None
    results = _results(caller, ids[:LIST_LIMIT], {}, query, "deadline")
    for result in results:
        result["deadlines"] = lines[result["document_id"]]
    return Evidence(results, len(ids), "known_deadlines")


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
    if plan.kind == DEADLINES:
        known = _deadlines(caller, plan, query)
        if known:
            return known
        # Nothing recognised as due: look in the texts, and tell the AI so.
        found = find_evidence(request, db, replace(without_filters(plan), kind=LOOKUP), query, limit, score_threshold)
        return replace(found, strategy="no_known_deadline_in_period")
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
    # Of documents that fit equally well the newer one counts: last year's contract is seldom the question.
    candidates = visible_documents(caller, list(ranks)) if ranks else {}
    newest = sorted(candidates, key=lambda file_id: (candidates[file_id].day or date.min, file_id), reverse=True)
    for rank, file_id in enumerate(newest):
        ranks[file_id] += _NEWNESS_WEIGHT / (_RANK_CONSTANT + rank)
    ids = sorted(ranks, key=lambda file_id: (-ranks[file_id], -file_id))
    results = _results(caller, ids, passages, query, "keyword")[:limit]
    _add_deadlines(caller, results)
    return Evidence(results, len(results), "focused_answer")


def without_filters(plan: QuestionPlan) -> QuestionPlan:
    """Return *plan* with its words only."""
    return replace(plan, sender=None, date_from=None, date_to=None, min_amount=None, max_amount=None)
