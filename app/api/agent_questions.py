"""Questions an assistant or script asks the user and the answers it reads later (#1563)."""

from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from sqlalchemy.orm import Session

from app.auth import require_login
from app.database import get_db
from app.models import ApiToken, FileRecord
from app.utils.agent_questions import AgentQuestionError, QuestionBody, answer_view, ask, list_answers
from app.utils.user_scope import apply_owner_filter, get_current_owner_id

router = APIRouter(prefix="/agent-questions", tags=["agent-questions"])
DbSession = Annotated[Session, Depends(get_db)]


def _asker(request: Request, db: Session) -> str | None:
    """The name of the API token behind the request: the user gave it and recognises it."""
    user = getattr(request.state, "api_token_user", None) or {}
    token = db.get(ApiToken, user["_api_token_id"]) if user.get("_api_token_id") else None
    return str(token.name) if token is not None else None


@router.post("", status_code=201)
@require_login
def ask_user(request: Request, response: Response, body: QuestionBody, db: DbSession) -> dict[str, Any]:
    """Ask the user a question. The same ``key`` again returns the existing question with its answer (200)."""

    def readable(file_id: int) -> bool:
        query = db.query(FileRecord.id).filter(FileRecord.id == file_id, FileRecord.deleted_at.is_(None))
        return apply_owner_filter(query, request).first() is not None

    try:
        item, created = ask(db, get_current_owner_id(request), _asker(request, db), body, readable)
    except AgentQuestionError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None
    if not created:
        response.status_code = 200
    return {"created": created, **answer_view(item)}


@router.get("")
@require_login
def read_answers(
    request: Request,
    db: DbSession,
    state: Literal["open", "answered", "dismissed"] | None = None,
    key: Annotated[list[str] | None, Query(max_length=100)] = None,
    limit: int = Query(default=50, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
) -> dict[str, Any]:
    """List the questions assistants asked the caller, newest first, with the answers given so far."""
    return list_answers(db, get_current_owner_id(request), state=state, keys=key, limit=limit, offset=offset)
