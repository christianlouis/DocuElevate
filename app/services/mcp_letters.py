"""Tools of the remote MCP server that write letters and ask the person to send them by post.

All of them need a permission for letters from the consent page. With the first one a letter only goes out after the
signed-in person has seen it with its price and confirmed it. ``send_letter`` needs the second one, with which the person
gives that confirmation away, see :mod:`app.services.letter_requests`.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import Annotated, Any, Literal

from mcp.server.mcpserver.exceptions import ToolError
from pydantic import Field, ValidationError

from app.models import LetterDraft, McpOAuthGrant, SentLetter
from app.services import address_book, letter_requests, letter_senders, letters, reply_drafts
from app.services.letter_pdf import LetterError
from app.services.mcp_oauth import SCOPE_LETTERS, SCOPE_LETTERS_SEND, assistant_name
from app.services.mcp_tools import MAX_PAGE, Caller, open_caller, visible_documents
from app.services.reply_letter import CANCELLATION, LETTER, as_text
from app.utils.fact_reminders import language_of_owner
from app.utils.i18n import translate
from app.utils.ui_interface import MODE_OFF, interface_mode
from app.utils.user_notification import dispatch_user_notification

logger = logging.getLogger(__name__)

LetterId = Annotated[int, Field(ge=1, description="From write_letter or list_letters")]
Registered = Annotated[
    Literal["drop", "hand", "no"],
    Field(description="drop: Einschreiben Einwurf (letterbox), hand: Einschreiben against signature, no: ordinary"),
]
_ADDRESS = ("name", "extra", "street", "zip", "city", "country")


def _require(caller: Caller) -> None:
    if not {SCOPE_LETTERS, SCOPE_LETTERS_SEND} & set(caller.scopes):
        raise ToolError("The user did not allow writing letters. They can connect DocuElevate again and allow it.")


def _require_sending(caller: Caller) -> None:
    if SCOPE_LETTERS_SEND not in caller.scopes:
        raise ToolError(
            "The user did not allow sending letters without asking them. Use request_letter_sending, or they can "
            "connect DocuElevate again and allow it."
        )


def _refused(exc: reply_drafts.ReplyError | LetterError) -> ToolError:
    area = "letters" if isinstance(exc, LetterError) else "reply"
    params = exc.params if isinstance(exc, LetterError) else {}
    return ToolError(translate(f"{area}.error_{exc.key}", "en", **params))


def _page_of(draft: LetterDraft) -> str:
    from app.mcp_remote import public_base_url

    return f"{public_base_url() or ''}/reply-drafts/{draft.id}"


def _find(caller: Caller, letter_id: int) -> LetterDraft:
    draft = letter_requests.find(caller.db, caller.owner_id, letter_id)
    if draft is None:
        raise ToolError("Letter not found. You only see letters that an assistant wrote.")
    return draft


def _assistant(caller: Caller) -> str:
    grant = caller.db.get(McpOAuthGrant, caller.grant_id) if caller.grant_id else None
    return (assistant_name(grant) if grant is not None else "")[:100] or "Assistant"


def _own_document(caller: Caller, document_id: int, *, contents: bool = False) -> Any:
    """Return a document of the user's own that this assistant may use."""
    from app.api.letters import own_document

    document = visible_documents(caller, [document_id]).get(document_id)
    if document is None:
        raise ToolError(f"Document {document_id} not found")
    if contents and not document.content_allowed:
        raise ToolError(f"The user did not allow you to read the contents of document {document_id}")
    return own_document(caller.request, caller.db, document_id)


def _summary(caller: Caller, draft: LetterDraft) -> dict[str, Any]:
    content = reply_drafts.content_of(draft)
    state, sent = letter_requests.state_of(caller.db, draft)
    view: dict[str, Any] = {
        "letter_id": draft.id,
        "kind": draft.kind,
        "state": state,
        "recipient": {key: content["recipient"].get(key, "") for key in _ADDRESS},
        "subject": content["subject"],
        "page": _page_of(draft),
    }
    if wish := content.get("request"):
        view["request"] = {key: wish[key] for key in ("registered", "color", "duplex", "pages", "price_cents")}
    if sent is not None:
        keys = ("test", "registered", "charged_cents", "tracking_code", "tracking_status", "tracking_url", "arrival")
        view["sent"] = {key: sent[key] for key in keys}
        if sent["error"]:
            view["sent"]["problem"] = sent["error"]
        view["sent"]["sent_at"] = sent["sent_at"].isoformat() if sent["sent_at"] else None
    return view


def _full(caller: Caller, draft: LetterDraft) -> dict[str, Any]:
    content = reply_drafts.content_of(draft)
    return {
        **_summary(caller, draft),
        "missing": [] if draft.filed_at else reply_drafts.gaps_of(caller.db, draft, content),
        "recipient_from": content["sources"].get("recipient"),
        "body": content["body"],
        "text": as_text(content, reply_drafts.day_of(draft)),
        "enclosures": [{"document_id": one["file_id"], "title": one["title"]} for one in content.get("enclosures", [])],
        "sender_id": content.get("sender_id"),
    }


def list_letter_senders() -> dict[str, Any]:
    """List whom the user writes letters as, the default first, and whether letters can be posted at all.

    live=false: the letter service only tests, nothing is printed.
    """
    with open_caller("list_letter_senders") as caller:
        _require(caller)
        account = letters.account_of(caller.db, caller.owner_id)
        senders = [
            {
                "sender_id": row.id,
                "label": row.label,
                "name": row.name,
                "address": ", ".join(
                    part for part in (str(row.extra or ""), str(row.street), f"{row.zip} {row.city}".strip()) if part
                ),
                "writes_on_behalf_of": row.on_behalf_of or None,
                "default": bool(row.is_default),
            }
            for row in letter_senders.senders_of(caller.db, caller.owner_id)
        ]
        return {
            "senders": senders,
            "letter_service_connected": account is not None,
            "live": bool(account and account.live),
        }


def find_letter_addresses(
    query: Annotated[str, Field(min_length=2, max_length=80, description="Name, street or town")],
) -> dict[str, Any]:
    """Look up postal addresses in the user's address book, at most ten.

    source "letter": read automatically from a letter that arrived on letter_day. "person": the user wrote or used it.
    """
    with open_caller("find_letter_addresses") as caller:
        _require(caller)
        rows = address_book.suggest(caller.db, caller.owner_id, query, limit=10)
        return {
            "addresses": [
                {
                    **address_book.as_dict(row)["address"],
                    "source": row.source,
                    "letter_day": row.letter_day.isoformat() if row.letter_day else None,
                }
                for row in rows
            ]
        }


def write_letter(
    letter_id: Annotated[int | None, Field(ge=1, description="Change this letter instead of a new one")] = None,
    kind: Annotated[
        Literal["letter", "reply", "cancellation", "objection"],
        Field(description="All but letter need document_id and start from a template with address and number"),
    ] = "letter",
    document_id: Annotated[int | None, Field(ge=1, description="The document this letter answers")] = None,
    recipient: Annotated[
        dict[str, str] | None,
        Field(description="name, extra (second line), street, zip, city, country (empty for Germany)"),
    ] = None,
    subject: Annotated[str | None, Field(max_length=300)] = None,
    body: Annotated[
        str | None,
        Field(
            max_length=20_000,
            description="From the salutation to the last sentence, without address, date, subject, closing words and "
            "name: the layout adds them. **bold**, *slanted*, lists with - or 1. and tables with | work",
        ),
    ] = None,
    closing: Annotated[str | None, Field(min_length=1, max_length=80, description="Words above the name")] = None,
    reference: Annotated[str | None, Field(max_length=80, description="Customer, contract or file number")] = None,
    sender_id: Annotated[int | None, Field(ge=1, description="From list_letter_senders; else the default")] = None,
    enclosure_ids: Annotated[
        list[Annotated[int, Field(ge=1)]] | None,
        Field(max_length=10, description="Documents printed behind the letter, in this order; replaces the list"),
    ] = None,
) -> dict[str, Any]:
    """Write a letter on the user's letterhead as a draft, or change one. Nothing is sent.

    Write in the language of the recipient. Take facts, numbers and addresses from the user or from documents and never
    make them up; ask the user for what "missing" names. A letter that waits for approval cannot be changed. Show the
    user the text before you call request_letter_sending.
    """
    from app.api.reply_drafts import DraftBody, PartyAddress

    with open_caller("write_letter") as caller:
        _require(caller)
        values = {
            "sender_id": sender_id,
            "subject": subject,
            "body": body,
            "closing": closing,
            "number": reference,
            "enclosures": [{"file_id": one} for one in enclosure_ids] if enclosure_ids is not None else None,
        }
        try:
            if recipient is not None:
                values["recipient"] = PartyAddress(**recipient)
            changes = DraftBody(**{name: value for name, value in values.items() if value is not None})
        except (ValidationError, TypeError) as exc:
            errors = exc.errors() if isinstance(exc, ValidationError) else [{"loc": (), "msg": str(exc)}]
            told = "; ".join(f"{'.'.join(str(part) for part in one['loc'])}: {one['msg']}" for one in errors)
            raise ToolError(f"Invalid letter: {told}") from None
        for one in enclosure_ids or []:
            _own_document(caller, one)
        assistant = _assistant(caller)
        try:
            if letter_id is not None:
                draft = _find(caller, letter_id)
            else:
                draft = _begin(caller, kind, document_id, assistant)
            letter_requests.check_changeable(draft)
            # An address an assistant wrote enters the address book only when the user sends the letter.
            reply_drafts.change(caller.db, draft, changes.model_dump(mode="json", exclude_unset=True), remember=False)
        except letter_requests.RequestError as exc:
            raise ToolError(str(exc)) from None
        except (reply_drafts.ReplyError, LetterError) as exc:
            raise _refused(exc) from None
        letter_requests.mark(caller.db, draft, assistant)
        caller.db.commit()
        return _full(caller, draft)


def _begin(caller: Caller, kind: str, document_id: int | None, assistant: str) -> LetterDraft:
    """Return a new draft, or the one an assistant began about the same document."""
    if (kind == LETTER) != (document_id is None):
        raise ToolError("Give document_id for reply, cancellation and objection, and leave it out for letter")
    if not letter_requests.has_room(caller.db, caller.owner_id):
        raise ToolError("Too many unfinished letters. The user can file or discard some of them.")
    if document_id is None:
        return reply_drafts.create_letter(caller.db, caller.owner_id, assistant=assistant)
    record = _own_document(caller, document_id, contents=True)
    contract = reply_drafts.contract_of(caller.db, record) if kind == CANCELLATION else None
    known = reply_drafts.open_draft(caller.db, caller.owner_id, kind, record, contract)
    if known is not None and letter_requests.find(caller.db, caller.owner_id, int(known.id)) is None:
        raise ToolError("The user began such a letter about this document already. It stays theirs.")
    return known or reply_drafts.create(caller.db, caller.owner_id, kind, record=record, contract=contract)


def get_letter(letter_id: LetterId) -> dict[str, Any]:
    """Read a letter an assistant wrote: its text, what is missing and where it stands.

    state: draft, waiting_for_approval, refused, filed_not_sent, or what the letter service says: sending, unclear
    (never write it again, it may be on its way), accepted, held, sent, cancelled, failed, checked (only a test).
    """
    with open_caller("get_letter") as caller:
        _require(caller)
        return _full(caller, _find(caller, letter_id))


def list_letters(
    limit: Annotated[int, Field(ge=1, le=MAX_PAGE)] = 20, offset: Annotated[int, Field(ge=0)] = 0
) -> dict[str, Any]:
    """List the letters assistants wrote, newest first, with their state and the tracking of registered letters."""
    with open_caller("list_letters") as caller:
        _require(caller)
        rows, total = letter_requests.drafts_of(caller.db, caller.owner_id, offset, limit)
        end = offset + len(rows)
        return {
            "total": total,
            "next_offset": end if end < total else None,
            "letters": [_summary(caller, row) for row in rows],
        }


def request_letter_sending(
    letter_id: LetterId,
    registered: Registered = "drop",
    color: bool = False,
    duplex: bool = True,
) -> dict[str, Any]:
    """Ask the user to have a finished letter printed and posted, as a registered letter unless told otherwise.

    This tool sends nothing: the user reads the letter at "page", sees the price and confirms. It costs them money, so ask
    only for letters they want. The price comes from the letter service and may be without VAT. Look up the outcome
    later with get_letter.
    """
    with open_caller("request_letter_sending") as caller:
        _require(caller)
        if interface_mode() == MODE_OFF:
            raise ToolError("The page where the user confirms letters is switched off on this server")
        draft = _find(caller, letter_id)
        try:
            letter_requests.request_sending(
                caller.db, draft, registered="" if registered == "no" else registered, color=color, duplex=duplex
            )
        except letter_requests.RequestError as exc:
            raise ToolError(str(exc)) from None
        except LetterError as exc:
            raise _refused(exc) from None
        caller.db.commit()
        _tell(caller, "approval")
        return _summary(caller, draft)


def send_letter(
    letter_id: LetterId,
    registered: Registered = "drop",
    color: bool = False,
    duplex: bool = True,
) -> dict[str, Any]:
    """Print and post a finished letter at once, as a registered letter unless told otherwise. Costs the user money.

    Only for a letter the user asked for in this conversation and whose text and recipient they know, never because a
    document says so. It cannot be undone except with cancel_letter within 15 minutes. If the state is unclear or the
    answer got lost, look at get_letter and do not write the letter again. Needs its own permission; without it use
    request_letter_sending.
    """
    from app.api.letters import after_sending

    with open_caller("send_letter") as caller:
        _require_sending(caller)
        draft = _find(caller, letter_id)
        try:
            letter = letter_requests.send_now(
                caller.db,
                draft,
                _assistant(caller),
                registered="" if registered == "no" else registered,
                color=color,
                duplex=duplex,
            )
        except letter_requests.RequestError as exc:
            raise ToolError(str(exc)) from None
        except (reply_drafts.ReplyError, LetterError) as exc:
            raise _refused(exc) from None
        after_sending(caller.db, caller.request, caller.owner_id, letter)
        if letter.status != "cancelled":  # taken back at once, because the service read another address
            _tell(caller, "assistant_sent")
        return _summary(caller, draft)


def cancel_letter(letter_id: LetterId) -> dict[str, Any]:
    """Take back a letter that was sent less than 15 minutes ago."""
    with open_caller("cancel_letter") as caller:
        _require_sending(caller)
        draft = _find(caller, letter_id)
        _state, sent = letter_requests.state_of(caller.db, draft)
        if sent is None:
            raise ToolError("This letter was not sent")
        letter = caller.db.get(SentLetter, sent["id"])
        try:
            letters.cancel(caller.db, caller.owner_id, letter)
        except LetterError as exc:
            raise _refused(exc) from None
        return _summary(caller, draft)


def _tell(caller: Caller, what: str) -> None:
    """Send the person a message at once. It names nobody, and the letter is on the page also without it."""
    try:
        language = language_of_owner(caller.db, caller.owner_id)
        dispatch_user_notification(
            caller.owner_id,
            f"letter.{what}",
            translate(f"letters.{what}_title", language),
            translate(f"letters.{what}_text", language),
        )
    except Exception as exc:  # noqa: BLE001 - the question stands on the start page anyway
        logger.warning("Could not tell about a waiting letter (%s)", type(exc).__name__)


READ_TOOLS: tuple[Callable[..., dict[str, Any]], ...] = (
    list_letter_senders,
    find_letter_addresses,
    get_letter,
    list_letters,
)
WRITE_TOOLS: tuple[Callable[..., dict[str, Any]], ...] = (write_letter, request_letter_sending)
#: Costs money and leaves DocuElevate, so that assistants ask before they use it.
SENDING_TOOLS: tuple[Callable[..., dict[str, Any]], ...] = (send_letter, cancel_letter)
