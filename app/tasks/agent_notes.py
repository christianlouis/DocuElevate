"""Keep the Markdown notes of a destination up to date (#1775).

Once an hour every destination with notes gets what changed since the last run. A note is compared by the hash of
its text, so a run without changes uploads nothing, and repeating a run is safe.
"""

from __future__ import annotations

import json
import logging
from datetime import datetime, timedelta, timezone
from typing import Any

from celery.exceptions import SoftTimeLimitExceeded
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.celery_app import celery
from app.database import SessionLocal
from app.models import AgentNote, IntegrationDirection, UserIntegration
from app.tasks.agent_sidecar import _credentials, _upload_text
from app.utils.agent_notes import (
    AI_SAMPLE,
    Note,
    NotesConfig,
    ai_messages,
    ai_sources,
    ai_text_usable,
    build_notes,
    clean_ai_text,
    notes_config,
    text_hash,
    upload_config,
    withdrawn_note,
)
from app.utils.ai_consent import ai_enabled_for_file
from app.utils.ai_quality import default_level
from app.utils.network import find_blocked_integration_host
from app.utils.project_delivery import is_project_destination
from app.utils.summary_ai import ask_model

logger = logging.getLogger(__name__)

#: Most notes one run writes; the next run goes on.
SLICE = 100
#: Most AI texts one run asks for, and how long a text stays although its facts changed.
MAX_AI_CALLS = 20
AI_REFRESH_DAYS = 7
#: A destination that refuses this many notes in a row is left alone until the next run.
MAX_FAILURES = 3


def load_destination(db: Session, integration_id: int) -> tuple[UserIntegration, dict[str, Any], NotesConfig] | None:
    """Return the destination, its config and its notes settings when it is active and has notes on."""
    integration = db.query(UserIntegration).filter(UserIntegration.id == integration_id).first()
    if integration is None or not integration.is_active or integration.direction != IntegrationDirection.DESTINATION:
        return None
    try:
        cfg = json.loads(integration.config) if integration.config else {}
    except (TypeError, ValueError):
        return None
    notes = notes_config(cfg) if isinstance(cfg, dict) and not is_project_destination(cfg) else None
    return (integration, cfg, notes) if notes else None


def _stored(db: Session, integration_id: int) -> dict[str, AgentNote]:
    return {str(row.note_key): row for row in db.query(AgentNote).filter(AgentNote.integration_id == integration_id)}


def _enabled(key: str, notes: NotesConfig) -> bool:
    return notes.actions if key.startswith("action:") else notes.summaries


def _shown_ai_text(note: Note, row: AgentNote | None, notes: NotesConfig) -> str | None:
    """The stored AI text, as long as it is wanted and rests only on documents that may still be shown."""
    if row is None or not row.ai_text or notes.ai_text == "off":
        return None
    return str(row.ai_text) if ai_text_usable(row.ai_sources, ai_sources(note, ai_enabled_for_file)) else None


def _wants_ai(note: Note, row: AgentNote | None, notes: NotesConfig, with_text: set[str]) -> bool:
    if notes.ai_text == "off" or not note.ai_lines or not ai_sources(note, ai_enabled_for_file):
        return False
    if notes.ai_text == "sample" and note.key not in with_text and len(with_text) >= AI_SAMPLE:
        return False
    if _shown_ai_text(note, row, notes) is None:
        return True
    if row is None or row.ai_hash == text_hash("\n".join(note.ai_lines)):
        return False
    made = row.ai_created_at
    if made is not None and made.tzinfo is None:
        made = made.replace(tzinfo=timezone.utc)
    return made is None or made < datetime.now(timezone.utc) - timedelta(days=AI_REFRESH_DAYS)


def plan(db: Session, integration_id: int, since_days: int | None = None) -> dict[str, int] | None:
    """Count what a run would write, without writing or asking the AI. None when notes are off.

    *since_days* counts as if documents of the last so many days took part.
    """
    from app.utils.default_tree import _owner_locale

    loaded = load_destination(db, integration_id)
    if loaded is None:
        return None
    integration, cfg, notes = loaded
    if since_days is not None:
        notes.since = min(notes.since, (datetime.now(timezone.utc) - timedelta(days=since_days)).date())
    owner_id = str(integration.owner_id)
    locale = _owner_locale(owner_id) or notes.language
    stored = _stored(db, integration_id)
    counts = {"actions": 0, "contracts": 0, "projects": 0, "new_or_changed": 0, "ai_texts": 0}
    names = {"action": "actions", "contract": "contracts", "project": "projects"}
    with_text = {key for key, row in stored.items() if row.ai_text}
    for note in build_notes(db, owner_id, cfg, notes, set(stored), locale):
        counts[names[note.key.split(":")[0]]] += 1
        row = stored.get(note.key)
        text = note.render(_shown_ai_text(note, row, notes))
        if row is None or row.content_hash != _hash(cfg, integration, notes, note.key, locale, text):
            counts["new_or_changed"] += 1
        if _wants_ai(note, row, notes, with_text):
            counts["ai_texts"] += 1
            with_text.add(note.key)
    return counts


def _hash(
    cfg: dict[str, Any], integration: UserIntegration, notes: NotesConfig, key: str, locale: str | None, text: str
) -> str:
    """Hash of text and folder: a new folder gets every note again."""
    from app.utils.folder_template import FOLDER_KEYS

    itype = str(integration.integration_type)
    target = upload_config(itype, cfg, notes, key, locale) or {}
    return text_hash(f"{target.get(FOLDER_KEYS.get(itype, ''), '')}\n{text}")


def _save(db: Session, row: AgentNote) -> bool:
    """Commit *row*; False when another run stored the same note meanwhile."""
    db.add(row)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        return False
    return True


def _ask(note: Note, row: AgentNote, locale: str | None) -> None:
    """Store a new AI text for *note*; a failure keeps the note without one."""
    sources = ai_sources(note, ai_enabled_for_file)
    record = max(note.records, key=lambda r: int(r.id))
    answer, model = ask_model(record, ai_messages(note, locale), default_level())
    text = clean_ai_text(answer)
    if text:
        row.ai_text = text
        row.ai_model = str(model)[:120]
        row.ai_hash = text_hash("\n".join(note.ai_lines))
        row.ai_sources = json.dumps(sources)
        row.ai_created_at = datetime.now(timezone.utc)


@celery.task(bind=True, name="app.tasks.agent_notes.write_notes", soft_time_limit=840, time_limit=900)
def write_notes(self: Any, integration_id: int) -> dict[str, Any]:
    """Write new and changed notes to one destination, at most ``SLICE`` per run."""
    from app.utils.default_tree import _owner_locale

    task_id = self.request.id or "agent-notes"
    result = {"written": 0, "withdrawn": 0, "failed": 0, "ai_texts": 0, "left": 0}
    failures_in_a_row = 0
    with SessionLocal() as db:
        loaded = load_destination(db, integration_id)
        if loaded is None:
            return {"status": "Skipped"}
        integration, cfg, notes = loaded
        itype = str(integration.integration_type)
        if upload_config(itype, cfg, notes, "action:0", None) is None or find_blocked_integration_host(itype, cfg):
            return {"status": "Skipped"}
        creds = _credentials(integration)
        owner_id = str(integration.owner_id)
        locale = _owner_locale(owner_id) or notes.language
        stored = _stored(db, integration_id)
        wanted = {note.key: note for note in build_notes(db, owner_id, cfg, notes, set(stored), locale)}
        with_text = {key for key, row in stored.items() if row.ai_text}
        db.expire_on_commit = False  # every note is committed on its own; the documents need no second read
        # First the notes that must go, so that a slice never delays them.
        gone = [key for key, row in stored.items() if key not in wanted and row.written_at and _enabled(key, notes)]
        for key in [*gone, *wanted]:
            note = wanted.get(key)
            row = stored.get(key) or AgentNote(
                integration_id=integration_id, note_key=key, file_name=note.file_name if note else ""
            )
            if note is None:
                text = withdrawn_note(key, locale)
            else:
                if _wants_ai(note, row, notes, with_text) and result["ai_texts"] < MAX_AI_CALLS:
                    if result["written"] >= SLICE:
                        result["left"] += 1
                        continue
                    result["ai_texts"] += 1
                    try:
                        _ask(note, row, locale)
                        with_text.add(key)
                        # Kept before the upload: a destination that is down must not cost the same call again.
                        if not _save(db, row):
                            return {"status": "Stopped", **result}
                    except SoftTimeLimitExceeded:
                        raise
                    except Exception as exc:  # noqa: BLE001 - the note is useful without the AI text
                        logger.warning("[%s] AI text for a note failed: %s", task_id, type(exc).__name__)
                text = note.render(_shown_ai_text(note, row, notes))
            digest = _hash(cfg, integration, notes, key, locale, text)
            if row.content_hash == digest:
                continue
            if result["written"] >= SLICE:
                result["left"] += 1
                continue
            try:
                target = upload_config(itype, cfg, notes, key, locale)
                _upload_text(itype, target, creds, str(row.file_name), text, task_id)
            except SoftTimeLimitExceeded:
                raise
            except Exception as exc:  # noqa: BLE001 - one note failing must not stop the others
                logger.warning("[%s] Note to destination %s failed: %s", task_id, integration_id, type(exc).__name__)
                result["failed"] += 1
                failures_in_a_row += 1
                if failures_in_a_row >= MAX_FAILURES:
                    break
                continue
            failures_in_a_row = 0
            if note is None:
                row.ai_text = row.ai_sources = row.ai_hash = None
                result["withdrawn"] += 1
            row.content_hash = digest
            row.written_at = datetime.now(timezone.utc)
            result["written"] += 1
            if not _save(db, row):
                return {"status": "Stopped", **result}
    return {"status": "Completed", **result}


@celery.task(name="app.tasks.agent_notes.write_all_notes", soft_time_limit=60, time_limit=90)
def write_all_notes() -> int:
    """Queue one run for every destination with notes switched on."""
    with SessionLocal() as db:
        ids = [
            int(row.id)
            for row in db.query(UserIntegration.id).filter(
                UserIntegration.direction == IntegrationDirection.DESTINATION,
                UserIntegration.is_active.is_(True),
                UserIntegration.config.contains('"notes"'),
            )
        ]
        ids = [i for i in ids if load_destination(db, i) is not None]
    for integration_id in ids:
        write_notes.delay(integration_id)
    return len(ids)


def queue_notes(integration_id: int) -> bool:
    """Queue a run for one destination; never raises."""
    try:
        write_notes.delay(integration_id)
        return True
    except Exception as exc:  # noqa: BLE001 - the settings stay saved; the hourly run catches up
        logger.warning("Could not queue the notes (%s)", type(exc).__name__)
        return False
