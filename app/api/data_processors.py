"""Public list of the external services (data processors) this instance uses.

Routes:
  GET /api/data-processors — services, purposes, data categories; for a signed-in
  account also whether each AI service is used for its documents.
"""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Depends, Request
from sqlalchemy.orm import Session

from app.database import get_db
from app.utils.ai_consent import ai_enabled_for_owner
from app.utils.data_processors import own_key_entry, own_ocr_entry, processors_for_display
from app.utils.i18n import detect_language, translate
from app.utils.user_scope import get_current_owner_id

router = APIRouter(tags=["privacy"])

DbSession = Annotated[Session, Depends(get_db)]


@router.get("/data-processors")
def get_data_processors(request: Request, db: DbSession) -> dict[str, Any]:
    """Return the services that receive user data on this instance."""
    owner_id = get_current_owner_id(request)
    owner_ai = ai_enabled_for_owner(owner_id, db=db) if owner_id else None
    locale = detect_language(request)
    own = own_key_entry(owner_id, db=db) if owner_id else None
    own_ocr = own_ocr_entry(owner_id, db=db) if owner_id else None
    processors = processors_for_display(lambda key: translate(key, locale), owner_ai, own, own_ocr)
    for row in processors:
        row.pop("purpose_key", None)
        row.pop("data_key", None)
    return {"ai_processing_enabled": owner_ai, "processors": processors}
