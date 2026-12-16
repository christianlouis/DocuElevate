"""Manually dispatched, one-document-at-a-time repair for existing files."""

import os
from pathlib import Path

from app.celery_app import celery
from app.config import settings
from app.database import SessionLocal
from app.models import FileRecord
from app.utils.ai_consent import ai_owner_scope
from app.utils.text_repair import repair_text
from app.utils.user_scope import has_file_role


@celery.task(bind=True, soft_time_limit=330, time_limit=360, max_retries=0, acks_late=True)
def repair_backlog_document(self, file_id: int, owner_id: str) -> str:
    """Replace an existing processed copy only after a successful isolated repair."""
    with SessionLocal() as db:
        record = db.query(FileRecord).filter_by(id=file_id, owner_id=owner_id).first()
        if not record or not has_file_role(record, owner_id, db, minimum_role="owner"):
            return "skipped"
        if not record.processed_file_path or not record.ocr_text:
            return "skipped"
        path = Path(record.processed_file_path).resolve()
        if not path.is_relative_to((Path(settings.workdir) / "processed").resolve()):
            return "skipped"
        if record.original_file_path and path == Path(record.original_file_path).resolve():
            return "skipped"
        text = record.ocr_text
    with ai_owner_scope(owner_id):
        output, _ = repair_text(str(path), text, file_id, self.request.id)
    if output == str(path):
        return "unchanged"
    with SessionLocal() as db:
        record = db.query(FileRecord).filter_by(id=file_id, owner_id=owner_id).with_for_update().first()
        if (
            not record
            or not has_file_role(record, owner_id, db, minimum_role="owner")
            or record.processed_file_path != str(path)
        ):
            return "skipped"
        os.replace(output, path)
    return "replaced"
