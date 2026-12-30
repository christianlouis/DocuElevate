"""Tools of the remote MCP server that ask, answer and suggest (#1560, #1563).

Reading is in :mod:`app.services.mcp_tools`. Each tool here needs its own permission from the consent page, which
connections allowed before these tools existed do not have. No tool here deletes, sends or changes settings, a tax
entry is only ever suggested, and an assistant cannot answer a question an assistant asked.
"""

from __future__ import annotations

import datetime as dt
from collections.abc import Callable
from typing import Annotated, Any, Literal

from mcp.server.mcpserver.exceptions import ToolError
from pydantic import Field, ValidationError

from app.models import FILE_SHARE_ROLE_EDITOR, AttentionItem, DocumentFact, FileRecord, McpOAuthGrant, UserProfile
from app.services.mcp_oauth import (
    SCOPE_PROFILE_READ,
    SCOPE_PROFILE_WRITE,
    SCOPE_QUESTIONS,
    SCOPE_TASKS,
    SCOPE_TAX_WRITE,
    assistant_name,
)
from app.services.mcp_tools import MAX_PAGE, Caller, Document, open_caller, tax_entry, visible_documents
from app.utils import agent_questions, attention_items
from app.utils.agent_questions import AgentQuestionError, QuestionBody, QuestionOption
from app.utils.user_scope import has_file_role


def _require(caller: Caller, scope: str, what: str) -> None:
    if scope not in caller.scopes:
        raise ToolError(f"The user did not allow {what}. They can connect DocuElevate again and allow it.")


# ---------------------------------------------------------------------------
# Questions to the user
# ---------------------------------------------------------------------------


def ask_user(
    key: Annotated[
        str,
        Field(
            min_length=1,
            max_length=200,
            description="Your own stable key, e.g. 'travel-2026-11-14'. The same key never asks twice: you get the "
            "existing question with its answer.",
        ),
    ],
    question: Annotated[
        str, Field(min_length=1, max_length=attention_items.MAX_QUESTION, description="In the user's language")
    ],
    options: Annotated[list[QuestionOption], Field(min_length=2, max_length=4)],
    document_ids: Annotated[
        list[Annotated[int, Field(ge=1)]] | None, Field(max_length=10, description="Documents it is about")
    ] = None,
    tax_item_id: Annotated[
        int | None, Field(ge=1, description="Tax entry it is about; options may then carry a tax decision")
    ] = None,
    amount_cents: Annotated[int | None, Field(description="Amount in cents")] = None,
    currency: Annotated[str, Field(pattern=r"^[A-Z]{3}$")] = "EUR",
    date: Annotated[dt.date | None, Field(description="Day it is about (YYYY-MM-DD)")] = None,
    person: Annotated[str | None, Field(max_length=100, description="Person it is about")] = None,
    reason: Annotated[
        str | None, Field(max_length=200, description="Why you recommend the answer marked as recommended")
    ] = None,
) -> dict[str, Any]:
    """Ask the user something you cannot find out, e.g. a missing receipt or whether a trip was for work.

    The question waits in DocuElevate under the user's tasks; read the answer later with list_answers. The user can
    also answer in their own words or dismiss it. The question appears as a card: give each answer a consequence, and
    mark one as recommended with a reason if you have good grounds. Ask only what matters, one thing per question. Send no lists of
    bank transactions or calendar entries, and never ask for passwords or PINs.
    """
    with open_caller("ask_user") as caller:
        _require(caller, SCOPE_QUESTIONS, "asking questions")
        try:
            body = QuestionBody(
                key=key,
                question=question,
                options=options,
                document_ids=document_ids or [],
                tax_item_id=tax_item_id,
                amount_cents=amount_cents,
                currency=currency,
                date=date,
                person=person,
                reason=reason,
            )
            grant = caller.db.get(McpOAuthGrant, caller.grant_id) if caller.grant_id else None
            item, created = agent_questions.ask(
                caller.db,
                caller.owner_id,
                assistant_name(grant) if grant is not None else None,
                body,
                lambda file_id: file_id in visible_documents(caller, [file_id]),
            )
        except ValidationError as exc:
            raise ToolError("Invalid question: " + "; ".join(error["msg"] for error in exc.errors())) from None
        except AgentQuestionError as exc:
            raise ToolError(str(exc)) from None
        return {"created": created, **agent_questions.answer_view(item)}


def list_answers(
    state: Annotated[
        Literal["open", "answered", "dismissed"] | None, Field(description="Only questions in this state")
    ] = None,
    keys: Annotated[
        list[Annotated[str, Field(max_length=200)]] | None, Field(max_length=100, description="Only these keys")
    ] = None,
    limit: Annotated[int, Field(ge=1, le=MAX_PAGE)] = 50,
    offset: Annotated[int, Field(ge=0)] = 0,
) -> dict[str, Any]:
    """Read the questions assistants asked the user and the answers so far, newest first.

    Look here before you ask. "dismissed" means the user does not want to answer: do not ask again. answer_text
    holds the user's own words.
    """
    with open_caller("list_answers") as caller:
        _require(caller, SCOPE_QUESTIONS, "asking questions")
        return agent_questions.list_answers(
            caller.db, caller.owner_id, state=state, keys=keys, limit=limit, offset=offset
        )


# ---------------------------------------------------------------------------
# Tasks of the user
# ---------------------------------------------------------------------------


def _task_documents(caller: Caller, items: list[AttentionItem]) -> dict[int, Document]:
    ids = [int(item.file_id) for item in items if item.file_id]
    return visible_documents(caller, ids) if ids else {}


def _task(item: AttentionItem, document: Document) -> dict[str, Any]:
    question = item.question
    if item.kind == attention_items.KIND_FACT_DUE and not document.content_allowed:
        question = "A date or payment of this document is due"  # its label repeats what the document says
    return {
        "task_id": item.id,
        "kind": item.kind,
        "question": question,
        # Opening the web page is something only the user can do.
        "options": [
            *(
                option
                for option in attention_items.without_later(attention_items.options_of(item))
                if option["key"] != attention_items.OPEN_WEB
            ),
            *attention_items.later_options(),
        ],
        "due": item.due_at.date().isoformat() if item.due_at else None,
        "document": document.header(details=False),
    }


def list_tasks(
    limit: Annotated[int, Field(ge=1, le=MAX_PAGE)] = 50, offset: Annotated[int, Field(ge=0)] = 0
) -> dict[str, Any]:
    """List what waits for a decision of the user: checks, split proposals, assignments, failed deliveries, dates."""
    with open_caller("list_tasks") as caller:
        items = [i for i in attention_items.visible_items(caller.db, caller.owner_id) if i.agent_may_answer]
        documents = _task_documents(caller, items)
        tasks = [_task(item, documents[item.file_id]) for item in items if item.file_id in documents]
        end = offset + len(tasks[offset : offset + limit])
        return {
            "total": len(tasks),
            "next_offset": end if end < len(tasks) else None,
            "tasks": tasks[offset:end],
        }


def answer_task(
    task_id: Annotated[int, Field(ge=1)],
    option: Annotated[str, Field(min_length=1, max_length=100, description="Key of one of the task's options")],
) -> dict[str, Any]:
    """Answer a task from list_tasks for the user. This takes effect at once: decide only what the user told you."""
    with open_caller("answer_task") as caller:
        _require(caller, SCOPE_TASKS, "doing tasks")
        item = caller.db.get(AttentionItem, task_id)
        if item is None or option == attention_items.OPEN_WEB or item.file_id not in _task_documents(caller, [item]):
            raise ToolError("Task or option not found")
        try:
            item, _result = attention_items.answer_question(caller.db, task_id, option, caller.owner_id, "mcp")
        except attention_items.AlreadyAnswered:
            raise ToolError("This task was already done") from None
        except attention_items.AttentionError:
            # The same words for "missing" and "not yours": do not tell which tasks others have.
            raise ToolError("Task or option not found") from None
        return {"task_id": item.id, "state": item.state, "answer": item.answer_key}


def list_upcoming(
    until: Annotated[dt.date | None, Field(description="Only due up to this day; overdue ones stay in")] = None,
    limit: Annotated[int, Field(ge=1, le=MAX_PAGE)] = 50,
    offset: Annotated[int, Field(ge=0)] = 0,
) -> dict[str, Any]:
    """List open deadlines and payments from the user's own documents, soonest first."""
    from app.utils.upcoming import upcoming_list

    with open_caller("list_upcoming") as caller:
        page = upcoming_list(caller.db, caller.request, caller.owner_id, "open", until, limit, offset)
        documents = visible_documents(caller, [fact["file_id"] for fact in page["items"]]) if page["items"] else {}
        facts = []
        for fact in page["items"]:
            document = documents.get(fact["file_id"])
            if document is None:
                continue
            entry = {"deadline_id": fact["id"], "kind": fact["kind"], "due": fact["due_date"]}
            entry |= {"amount_cents": fact["amount_cents"], "currency": fact["currency"], "group": fact["group"]}
            if document.content_allowed:
                entry |= {"label": fact["label"], "payee": fact["payee"]}
            facts.append({**entry, "document": document.header(details=False)})
        end = offset + len(page["items"])
        return {
            "total": page["total"],
            "next_offset": end if end < page["total"] else None,
            "deadlines": facts,
        }


def mark_deadline_done(deadline_id: Annotated[int, Field(ge=1)]) -> dict[str, Any]:
    """Mark a deadline or payment from list_upcoming as done, after the user told you so. They can reopen it."""
    from app.services.same_tasks import follow, may_change_twins, twins
    from app.utils.upcoming import invalidate_upcoming_counts

    with open_caller("mark_deadline_done") as caller:
        _require(caller, SCOPE_TASKS, "doing tasks")
        fact = caller.db.get(DocumentFact, deadline_id)
        record = caller.db.get(FileRecord, fact.file_id) if fact is not None else None
        if (
            record is None
            or record.id not in visible_documents(caller, [record.id])
            or not has_file_role(record, caller.owner_id, caller.db, minimum_role=FILE_SHARE_ROLE_EDITOR)
        ):
            raise ToolError("Deadline not found")
        if fact.status == "open":
            others = twins(caller.db, fact) if may_change_twins(fact, caller.owner_id) else []
            fact.status = "done"
            fact.resolved_at = dt.datetime.now(dt.timezone.utc)
            follow(caller.db, fact, others, caller.owner_id, "mcp")
            attention_items.close_for_file(
                caller.db,
                attention_items.KIND_FACT_DUE,
                int(record.id),
                actor=caller.owner_id,
                channel="mcp",
                match={"fact_id": fact.id},
            )
            caller.db.commit()
            invalidate_upcoming_counts(record.owner_id)
        return {"deadline_id": fact.id, "status": fact.status}


# ---------------------------------------------------------------------------
# Tax entries and context profile
# ---------------------------------------------------------------------------


def suggest_tax_entry(
    document_id: Annotated[int, Field(ge=1)],
    category: Annotated[str, Field(max_length=60, description="As in list_tax_items, e.g. travel, donations")],
    year: Annotated[int, Field(ge=1990, le=2100, description="Tax year")],
    tax_item_id: Annotated[
        int | None, Field(ge=1, description="Change this suggestion instead of adding a new one")
    ] = None,
    amount_cents: Annotated[int | None, Field(ge=0, le=10**10)] = None,
    purpose: agent_questions.Purpose | None = None,
    project: Annotated[str | None, Field(max_length=120, description="Object or project")] = None,
    share_percent: Annotated[int | None, Field(ge=0, le=100, description="Share that counts")] = None,
    travel_kind: Annotated[
        Literal["lodging", "transport", "meals_allowance"] | None, Field(description="Only for category travel")
    ] = None,
    reason: Annotated[str | None, Field(max_length=300, description="Why, in one sentence for the user")] = None,
) -> dict[str, Any]:
    """Suggest that a document belongs in the tax return. The user confirms or rejects it; you cannot.

    Check list_tax_items first, so that nothing is suggested twice.
    """
    from app.api.tax_items import TaxItemBody, add_item, change_item

    with open_caller("suggest_tax_entry") as caller:
        _require(caller, SCOPE_TAX_WRITE, "suggesting tax entries")
        document = visible_documents(caller, [document_id]).get(document_id)
        if document is None:
            raise ToolError("Document not found")
        values: dict[str, Any] = {
            "category": category,
            "tax_year": year,
            "amount_cents": amount_cents,
            "purpose": purpose,
            "project_label": project,
            "share_percent": share_percent,
            "travel_kind": travel_kind,
            "reason": reason,
        }
        try:
            body = TaxItemBody(**{name: value for name, value in values.items() if value is not None})
        except ValidationError as exc:
            raise ToolError("Invalid entry: " + "; ".join(error["msg"] for error in exc.errors())) from None
        if tax_item_id is None:
            item = add_item(caller.request, document_id, body, caller.db)
        else:
            current = agent_questions.editable_tax_item(caller.db, caller.owner_id, tax_item_id)
            if current is None or current.file_id != document_id:
                raise ToolError("Tax entry not found")
            item = change_item(caller.request, tax_item_id, body, caller.db)
        return tax_entry(item, content_allowed=document.content_allowed)


def get_context_profile() -> dict[str, Any]:
    """Read what the user noted for assistants: employer and what it pays back, business, properties, notes."""
    from app.utils.context_profile import context_view

    with open_caller("get_context_profile") as caller:
        _require(caller, SCOPE_PROFILE_READ, "reading the context profile")
        return context_view(caller.db, caller.owner_id)


def update_context_profile(
    employer: Annotated[str | None, Field(max_length=200)] = None,
    employer_reimburses: Annotated[
        list[Literal["travel", "overnight", "meals"]] | None, Field(description="What the employer pays back")
    ] = None,
    has_business: bool | None = None,
    business_profit_method: Literal["euer", "balance", "none"] | None = None,
    objects: Annotated[
        list[dict[str, Any]] | None,
        Field(
            max_length=20,
            description="Properties with name, address and kind (rental, own_use, or association for a whole building "
            "that belongs to several owners); replaces the list, so keep id and tax_person_id of the ones you read",
        ),
    ] = None,
    notes_for_agents: Annotated[str | None, Field(max_length=2000, description="Replaces the notes")] = None,
) -> dict[str, Any]:
    """Store what the user told you about themselves in the context profile. Fields you leave out stay as they are.

    Only facts the user stated or confirmed, never something read in a document. Read the profile first.
    """
    from app.api.account_context import ContextProfileBody, save_context

    with open_caller("update_context_profile") as caller:
        _require(caller, SCOPE_PROFILE_WRITE, "filling in the context profile")
        # The calendar address is a secret of the user and stays out of reach here.
        values = {
            "employer": employer,
            "employer_reimburses": employer_reimburses,
            "has_business": has_business,
            "business_profit_method": business_profit_method,
            "objects": objects,
            "notes_for_agents": notes_for_agents,
        }
        try:
            body = ContextProfileBody(**{name: value for name, value in values.items() if value is not None})
        except ValidationError as exc:
            raise ToolError("Invalid profile: " + "; ".join(error["msg"] for error in exc.errors())) from None
        return save_context(caller.db, caller.owner_id, body)


def get_onboarding_questions() -> dict[str, Any]:
    """Read the four questions of the guided setup, the user's answers so far and the next steps.

    Ask them one at a time in a conversation, in your own words. The value of an option is what you store.
    """
    from app.services.setup_interview import overview

    with open_caller("get_onboarding_questions") as caller:
        _require(caller, SCOPE_PROFILE_READ, "reading the context profile")
        return _setup_view(caller, overview(caller.db, caller.request, caller.owner_id, _language(caller)))


def save_onboarding_answers(
    places: Annotated[
        list[Literal["paper", "mail", "cloud", "photos"]],
        Field(max_length=4, description="Where the documents are today; empty when none of these fits"),
    ],
    intake: Annotated[
        Literal["scanner_mail", "scanner_folder", "phone"], Field(description="How new paper comes in from now on")
    ],
    self_employed: Annotated[bool, Field(description="Self-employed, also as a sideline")],
    filing: Annotated[
        Literal["simple", "recommended"],
        Field(description="simple: one folder per year. recommended: contracts stay together, the rest goes by year"),
    ],
) -> dict[str, Any]:
    """Store the user's answers to the guided setup and return their next steps, which also wait on the start page.

    Only what the user told you; read the answers back and wait for a yes first. Folders do not change: the user
    confirms them on the page in confirm_folders_at.
    """
    from app.services.setup_interview import InterviewAnswers, overview, save_answers

    with open_caller("save_onboarding_answers") as caller:
        _require(caller, SCOPE_PROFILE_WRITE, "filling in the context profile")
        answers = InterviewAnswers(places=places, intake=intake, self_employed=self_employed, filing=filing)
        save_answers(caller.db, caller.owner_id, answers)
        return _setup_view(caller, overview(caller.db, caller.request, caller.owner_id, _language(caller)))


def _language(caller: Caller) -> str | None:
    row = caller.db.query(UserProfile.preferred_language).filter(UserProfile.user_id == caller.owner_id).first()
    return row[0] if row else None


def _setup_view(caller: Caller, view: dict[str, Any]) -> dict[str, Any]:
    """Return the guided setup for an assistant: full addresses, and no names of destinations."""
    from app.mcp_remote import public_base_url
    from app.services.setup_interview import GUIDED_SETUP_PATH

    base = public_base_url() or ""
    steps = [
        {**step, "href": f"{base}{step['href']}" if step["href"][0] == "/" else step["href"]} for step in view["steps"]
    ]
    open_folders = view["filing"] is not None and not view["filing"]["confirmed"]
    return {
        "questions": view["questions"],
        "answers": view["answers"],
        "next_steps": steps,
        "confirm_folders_at": f"{base}{GUIDED_SETUP_PATH}" if open_folders else None,
    }


#: Tools that change nothing, and tools that do.
READ_TOOLS: tuple[Callable[..., dict[str, Any]], ...] = (
    list_answers,
    list_tasks,
    list_upcoming,
    get_context_profile,
    get_onboarding_questions,
)
WRITE_TOOLS: tuple[Callable[..., dict[str, Any]], ...] = (
    ask_user,
    answer_task,
    mark_deadline_done,
    suggest_tax_entry,
    update_context_profile,
    save_onboarding_answers,
)
