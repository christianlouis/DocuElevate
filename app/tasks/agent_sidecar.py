"""Deliver agent-readable companion files (#1578) next to delivered PDFs and keep the month index current.

The companion file is a second, small artefact. Its failure never fails the PDF delivery: the PDF task queues
:func:`deliver_agent_sidecar` only after the PDF arrived, and this task logs its own step.
"""

from __future__ import annotations

import json
import logging
import os
import tempfile
from datetime import datetime, timedelta, timezone
from typing import Any

from celery.exceptions import SoftTimeLimitExceeded
from sqlalchemy import func
from sqlalchemy.orm import Session

from app.celery_app import celery
from app.config import settings
from app.database import SessionLocal
from app.models import FileProcessingStep, FileRecord, IntegrationDirection, TaxItem, UserIntegration
from app.utils.agent_sidecar import (
    INDEX_FOLDER,
    SIDECAR_TYPES,
    TaxSummary,
    index_month,
    index_root,
    render_month_index,
    render_sidecar,
    sidecar_enabled,
    sidecar_name,
    withdrawn_sidecar,
)
from app.utils.box_client import bound_credentials
from app.utils.destination_rules import blocking_rule, tribe_blocked
from app.utils.encryption import decrypt_value
from app.utils.folder_template import FOLDER_KEYS, resolve_destination_config
from app.utils.logging import log_task_progress
from app.utils.network import find_blocked_integration_host
from app.utils.project_delivery import is_project_destination
from app.utils.projects import names_for_file
from app.utils.protection import LEVEL_E

logger = logging.getLogger(__name__)

#: Most documents listed in one month index. A month with more is cut, and the cut is noted in the file.
MAX_INDEX_ROWS = 2000
#: Seconds to wait before a correction is written, so several edits in a row cause one upload.
REFRESH_DELAY_SECONDS = 60


#: Status of the companion file step once the file was replaced by an empty note (level E, #1577).
WITHDRAWN = "skipped"


def _step(integration_id: int) -> str:
    return f"agent_sidecar_{integration_id}"


def _base_url() -> str:
    return (settings.public_base_url or f"https://{settings.external_hostname}").rstrip("/")


def _tax_summary(db: Session, file_id: int) -> TaxSummary | None:
    item = (
        db.query(TaxItem)
        .filter(TaxItem.file_id == file_id, TaxItem.status != "rejected")
        .order_by(TaxItem.tax_year.desc(), TaxItem.id)
        .first()
    )
    return TaxSummary(int(item.tax_year), str(item.category), str(item.status)) if item else None


def _was_written(db: Session, file_id: int, step: str) -> bool:
    """Return whether a companion file of this document may still be at the destination."""
    return (
        db.query(FileProcessingStep.id)
        .filter(
            FileProcessingStep.file_id == file_id,
            FileProcessingStep.step_name == step,
            FileProcessingStep.status != WITHDRAWN,
        )
        .first()
        is not None
    )


def _load_destination(db: Session, integration_id: int) -> tuple[UserIntegration, dict[str, Any]] | None:
    """Return the destination and its config when it is active, takes companion files and has them on."""
    integration = db.query(UserIntegration).filter(UserIntegration.id == integration_id).first()
    if integration is None or not integration.is_active:
        return None
    if integration.direction != IntegrationDirection.DESTINATION or integration.integration_type not in SIDECAR_TYPES:
        return None
    try:
        cfg = json.loads(integration.config) if integration.config else {}
    except (TypeError, ValueError):
        return None
    if not isinstance(cfg, dict) or not sidecar_enabled(cfg) or is_project_destination(cfg):
        return None
    return integration, cfg


def _credentials(integration: UserIntegration) -> dict[str, Any]:
    raw = decrypt_value(integration.credentials) if integration.credentials else None
    creds = json.loads(raw) if raw else {}
    return bound_credentials(integration.integration_type, integration.id, creds if isinstance(creds, dict) else {})


def _delivered_files(
    db: Session, integration_id: int, since: datetime | None = None, newest_first: bool = False
) -> list[FileRecord]:
    """Return the documents this destination received successfully, oldest first unless *newest_first*."""
    query = (
        db.query(FileRecord)
        .join(FileProcessingStep, FileProcessingStep.file_id == FileRecord.id)
        .filter(
            FileProcessingStep.step_name == f"upload_to_user_integration_{integration_id}",
            FileProcessingStep.status == "success",
        )
    )
    if since is not None:
        query = query.filter(FileRecord.created_at >= since)
    order = FileRecord.id.desc() if newest_first else FileRecord.id
    return query.order_by(order).limit(MAX_INDEX_ROWS * 10).all()


def delivered_name(record: FileRecord) -> str:
    """Return the file name the PDF has in destinations (the processed file's name)."""
    path = record.processed_file_path or record.local_filename or f"{record.id}.pdf"
    return os.path.basename(str(path))


def _upload_text(
    itype: str, cfg: dict[str, Any], creds: dict[str, Any], name: str, text: str, task_id: str
) -> dict[str, Any]:
    """Write *text* to a temporary file called *name* and send it with the destination's own upload handler."""
    from app.tasks.upload_to_user_integration import _UPLOAD_HANDLERS

    handler = _UPLOAD_HANDLERS[itype]
    with tempfile.TemporaryDirectory(prefix="sidecar-") as folder:
        path = os.path.join(folder, name)
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(text)
        return handler(path, cfg, creds, task_id)


def _index_config(itype: str, raw_cfg: dict[str, Any]) -> dict[str, Any] | None:
    """Return a config whose folder is ``<root>/_index``, or None when the type has no folder setting."""
    key = FOLDER_KEYS.get(itype)
    if not key:
        return None
    configured = raw_cfg.get(key)
    if configured is None and itype == "DROPBOX":
        configured = "/DocuElevate"  # the Dropbox handler's own default
    root = index_root(configured)
    cfg = dict(raw_cfg)
    cfg[key] = f"{root}/{INDEX_FOLDER}" if root else INDEX_FOLDER
    return cfg


def build_month_index(
    db: Session, integration_id: int, year: int, month: int, cfg: dict[str, Any] | None = None
) -> str:
    """Return the month index text for one destination: every document it received that belongs to the month.

    Documents the destination's own rule in *cfg* keeps out (#1605) are left out, also when they arrived earlier.
    """
    since = datetime(year, month, 1, tzinfo=timezone.utc) - timedelta(days=1)
    rows = []
    for record in _delivered_files(db, integration_id, since):
        if index_month(record) == (year, month) and blocking_rule(cfg, record) is None:
            rows.append((record, delivered_name(record), _tax_summary(db, int(record.id))))
    text = render_month_index(year, month, rows[:MAX_INDEX_ROWS])
    if len(rows) > MAX_INDEX_ROWS:
        text += f"\n_{len(rows) - MAX_INDEX_ROWS} weitere Dokumente sind nicht aufgeführt._\n"
    return text


@celery.task(bind=True, soft_time_limit=120, time_limit=150)
def deliver_agent_sidecar(
    self: Any, file_id: int, integration_id: int, name: str | None = None, index: bool = True
) -> dict[str, Any]:
    """Write ``<name>.md`` next to the delivered PDF and rewrite the destination's month index.

    Idempotent: the same document always produces the same file names, and uploads overwrite.
    """
    task_id = self.request.id or "sidecar"
    step = _step(integration_id)
    with SessionLocal() as db:
        loaded = _load_destination(db, integration_id)
        record = db.query(FileRecord).filter(FileRecord.id == file_id).first()
        if loaded is None or record is None:
            return {"status": "Skipped", "reason": "destination off or document gone"}
        integration, raw_cfg = loaded
        hidden = record.protection_level == LEVEL_E
        if record.owner_id != integration.owner_id and not hidden:  # E has no recipients left, but is taken back
            from app.utils.document_recipients import is_delivery_recipient

            if not is_delivery_recipient(db, int(record.id), str(integration.owner_id)):
                return {"status": "Skipped", "reason": "document does not belong to the destination owner"}
        if not hidden and (
            blocking_rule(raw_cfg, record) is not None or tribe_blocked(raw_cfg, record, str(integration.owner_id))
        ):
            return {"status": "Skipped", "reason": "rule"}
        itype = str(integration.integration_type)
        creds = _credentials(integration)
        cfg = resolve_destination_config(itype, raw_cfg, record)
        text = render_sidecar(
            record, base_url=_base_url(), tax=_tax_summary(db, file_id), projects=names_for_file(db, record)
        )
        withdraw = text is None and _was_written(db, file_id, step)
        if withdraw:
            text = withdrawn_sidecar(record)  # level E (#1577): take back what an earlier delivery wrote
        file_name = sidecar_name(name or delivered_name(record))
        year, month = index_month(record)
        index_text = build_month_index(db, integration_id, year, month, raw_cfg) if index else None
        if index:
            # The property year file (#1621) lists this document too.
            queue_property_index(str(integration.owner_id), property_memberships(db, file_id))

    blocked = find_blocked_integration_host(itype, cfg)
    if blocked:
        log_task_progress(task_id, step, "failure", f"Destination host {blocked} is not allowed", file_id=file_id)
        return {"status": "Blocked"}
    try:
        if text is not None:
            _upload_text(itype, cfg, creds, file_name, text, task_id)
        index_cfg = _index_config(itype, raw_cfg) if index_text is not None else None
        if index_cfg is not None and index_text is not None:
            _upload_text(itype, index_cfg, creds, f"{year:04d}-{month:02d}.md", index_text, task_id)
    except SoftTimeLimitExceeded:
        log_task_progress(task_id, step, "failure", "Companion file upload took too long", file_id=file_id)
        raise
    except Exception as exc:  # noqa: BLE001 - the PDF is delivered; only the companion file failed
        logger.warning(
            "[%s] Companion file for file %s to destination %s failed: %s", task_id, file_id, integration_id, exc
        )
        log_task_progress(task_id, step, "failure", f"Companion file failed: {str(exc)[:300]}", file_id=file_id)
        return {"status": "Failed"}
    if text is None:
        return {"status": "Skipped", "reason": "protection level E"}
    if withdraw:
        log_task_progress(task_id, step, WITHDRAWN, f"Companion file emptied: {file_name}", file_id=file_id)
        return {"status": "Withdrawn", "file": file_name}
    log_task_progress(task_id, step, "success", f"Companion file written: {file_name}", file_id=file_id)
    return {"status": "Completed", "file": file_name}


@celery.task(soft_time_limit=120, time_limit=150)
def withdraw_agent_sidecars() -> dict[str, int]:
    """Try again to empty companion files of level E documents that are still at a destination (#1577).

    Normally the change of the level does that at once. This catches a queue or a destination that was down then.
    """
    prefix = "agent_sidecar_"
    with SessionLocal() as db:
        rows = (
            db.query(FileProcessingStep.file_id, FileProcessingStep.step_name)
            .join(FileRecord, FileRecord.id == FileProcessingStep.file_id)
            .filter(
                FileRecord.protection_level == LEVEL_E,
                FileProcessingStep.step_name.startswith(prefix, autoescape=True),
                FileProcessingStep.status != WITHDRAWN,
            )
            .order_by(FileProcessingStep.id)
            .limit(200)
            .all()
        )
        jobs = [(int(file_id), name.removeprefix(prefix)) for file_id, name in rows]
        jobs = [(f, int(i)) for f, i in jobs if i.isdigit() and _load_destination(db, int(i)) is not None]
    for file_id, integration_id in jobs:
        deliver_agent_sidecar.delay(file_id, integration_id)
    return {"queued": len(jobs)}


def rewrite_month_index(record: FileRecord, integration_id: int) -> None:
    """Write the month index of *record* again after its copy left the destination, so it is not listed any more."""
    with SessionLocal() as db:
        loaded = _load_destination(db, integration_id)
        if loaded is None:
            return
        integration, raw_cfg = loaded
        itype = str(integration.integration_type)
        year, month = index_month(record)
        cfg, creds = _index_config(itype, raw_cfg), _credentials(integration)
        text = build_month_index(db, integration_id, year, month, raw_cfg)
    if cfg is not None and not find_blocked_integration_host(itype, cfg):
        _upload_text(itype, cfg, creds, f"{year:04d}-{month:02d}.md", text, "copy-removal")


def queue_sidecar_refresh(file_id: int, db: Session | None = None, *, index: bool = True) -> int:
    """Queue a rewrite of the companion files of *file_id* after a correction; return how many were queued.

    Only destinations that already received the document and have the switch on are refreshed. Never raises:
    a correction is saved even when the queue is unreachable. A bulk run passes ``index=False`` for all but one
    document per month, so that the month index is not written again for each of them.
    """
    try:
        if db is not None:
            return _queue_refresh(db, file_id, index)
        with SessionLocal() as own:
            return _queue_refresh(own, file_id, index)
    except Exception as exc:  # noqa: BLE001
        logger.warning("Could not queue companion file refresh for file %s: %s", file_id, exc)
        return 0


def _queue_refresh(db: Session, file_id: int, index: bool) -> int:
    steps = (
        db.query(FileProcessingStep.step_name)
        .filter(
            FileProcessingStep.file_id == file_id,
            FileProcessingStep.status == "success",
            FileProcessingStep.step_name.startswith("upload_to_user_integration_", autoescape=True),
        )
        .all()
    )
    ids = {int(suffix) for (name,) in steps if (suffix := str(name).rsplit("_", 1)[-1]).isdigit()}
    queued = 0
    for integration_id in sorted(ids):
        if _load_destination(db, integration_id) is not None:
            extra: dict[str, Any] = {} if index else {"kwargs": {"index": False}}
            deliver_agent_sidecar.apply_async((file_id, integration_id), countdown=REFRESH_DELAY_SECONDS, **extra)
            queued += 1
    return queued


def backfill_candidates(db: Session, integration_id: int, days: int) -> list[int]:
    """Return the ids of documents the destination received in the last *days* days (intake date), newest first."""
    since = datetime.now(timezone.utc) - timedelta(days=max(1, days))
    return [int(r.id) for r in _delivered_files(db, integration_id, since, newest_first=True)]


@celery.task(soft_time_limit=300, time_limit=360)
def backfill_agent_sidecars(integration_id: int, file_ids: list[int]) -> dict[str, Any]:
    """Write companion files for existing documents in a slice, one month index per month at the end."""
    months: dict[tuple[int, int], int] = {}
    for position, file_id in enumerate(file_ids):
        # One upload per document; the month index is rewritten once per month below.
        deliver_agent_sidecar.apply_async((file_id, integration_id), {"index": False}, countdown=position // 10)
    with SessionLocal() as db:
        for record in db.query(FileRecord).filter(FileRecord.id.in_(file_ids)).all():
            months.setdefault(index_month(record), int(record.id))
    for position, file_id in enumerate(months.values()):
        # One document per month writes the month index again, after the companion files are out.
        deliver_agent_sidecar.apply_async((file_id, integration_id), countdown=len(file_ids) // 10 + 30 + position)
    return {"queued": len(file_ids), "months": len(months)}


@celery.task(bind=True, soft_time_limit=120, time_limit=150)
def deliver_context_file(self: Any, owner_id: str) -> dict[str, Any]:
    """Write ``Kontext.md`` (#1579) into ``<root>/_index`` of every destination of *owner_id* with companion files.

    The calendar address is never part of the file. Idempotent: uploads overwrite.
    """
    from app.utils.context_profile import CONTEXT_FILE, context_view, render_context_markdown

    task_id = self.request.id or "context"
    with SessionLocal() as db:
        text = render_context_markdown(context_view(db, owner_id))
        ids = [
            int(row.id)
            for row in db.query(UserIntegration.id)
            .filter(
                UserIntegration.owner_id == owner_id,
                UserIntegration.direction == IntegrationDirection.DESTINATION,
            )
            .all()
        ]
        targets = []
        for integration_id in ids:
            loaded = _load_destination(db, integration_id)
            if loaded is None:
                continue
            integration, raw_cfg = loaded
            itype = str(integration.integration_type)
            cfg = _index_config(itype, raw_cfg)
            if cfg is not None:
                targets.append((integration_id, itype, cfg, _credentials(integration)))
    written = 0
    for integration_id, itype, cfg, creds in targets:
        if find_blocked_integration_host(itype, cfg):
            continue
        try:
            _upload_text(itype, cfg, creds, CONTEXT_FILE, text, task_id)
            written += 1
        except SoftTimeLimitExceeded:
            raise
        except Exception as exc:  # noqa: BLE001 - one destination failing must not stop the others
            logger.warning("[%s] Kontext.md to destination %s failed: %s", task_id, integration_id, type(exc).__name__)
    return {"status": "Completed", "written": written}


def queue_context_mirror(owner_id: str) -> bool:
    """Queue the ``Kontext.md`` refresh for *owner_id*; never raises."""
    try:
        deliver_context_file.delay(owner_id)
        return True
    except Exception as exc:  # noqa: BLE001 - the profile is saved even when the queue is unreachable
        logger.warning("Could not queue Kontext.md refresh (%s)", type(exc).__name__)
        return False


# --------------------------------------------------------------------------- property year file (#1621)


def _property_targets(db: Session, owner_id: str) -> list[tuple[int, str, dict[str, Any], dict[str, Any]]]:
    """Destinations of *owner_id* with companion files on: ``(id, type, raw config, credentials)``."""
    targets = []
    for (integration_id,) in (
        db.query(UserIntegration.id)
        .filter(UserIntegration.owner_id == owner_id, UserIntegration.direction == IntegrationDirection.DESTINATION)
        .all()
    ):
        loaded = _load_destination(db, int(integration_id))
        if loaded is None:
            continue
        integration, raw_cfg = loaded
        targets.append((int(integration_id), str(integration.integration_type), raw_cfg, _credentials(integration)))
    return targets


def _received(db: Session, integration_id: int, file_ids: list[int]) -> set[int]:
    if not file_ids:
        return set()
    rows = (
        db.query(FileProcessingStep.file_id)
        .filter(
            FileProcessingStep.file_id.in_(file_ids),
            FileProcessingStep.step_name == f"upload_to_user_integration_{integration_id}",
            FileProcessingStep.status == "success",
        )
        .all()
    )
    return {int(row[0]) for row in rows}


@celery.task(bind=True, soft_time_limit=120, time_limit=150)
def write_property_index(self: Any, owner_id: str, name: str, year: int) -> dict[str, Any]:
    """Rewrite ``_index/<property folder>/<year>.md`` in every destination of the owner with companion files.

    Idempotent: the same data gives the same file, and uploads overwrite.  The property must still be in the
    owner's context profile.
    """
    from app.utils.default_tree import _owner_locale
    from app.utils.property_year import build_report, folder_name, properties_of, render_index

    task_id = self.request.id or "property-index"
    jobs = []
    with SessionLocal() as db:
        prop = next((p for p in properties_of(db, owner_id) if p["name"] == name), None)
        targets = _property_targets(db, owner_id) if prop is not None else []
        if prop is None or not targets:
            return {"status": "Skipped"}
        locale = _owner_locale(owner_id)
        # Level E (#1577) never appears in a file for agents.
        query = db.query(FileRecord).filter(func.coalesce(FileRecord.protection_level, "") != LEVEL_E)
        if settings.multi_user_enabled:
            query = query.filter(FileRecord.owner_id == owner_id)
        report = build_report(db, query, owner_id, prop, int(year), locale)
        entries = [e for group in report.groups.values() for e in group]
        ids = [e.file_id for e in entries]
        for integration_id, itype, raw_cfg, creds in targets:
            key = FOLDER_KEYS.get(itype)
            index_cfg = _index_config(itype, raw_cfg)
            if key is None or index_cfg is None:
                continue
            index_cfg[key] = f"{index_cfg[key]}/{folder_name(name, locale)}"
            received = _received(db, integration_id, ids)
            # Documents this destination does not take (#1605) are not named there either.
            kept_out = [e.file_id for e in entries if e.record is not None and blocking_rule(raw_cfg, e.record)]
            own_report = (
                build_report(db, query.filter(FileRecord.id.notin_(kept_out)), owner_id, prop, int(year), locale)
                if kept_out
                else report
            )

            def path_of(
                entry: Any, _itype: str = itype, _cfg: dict[str, Any] = raw_cfg, _got: set[int] = received
            ) -> str:
                if entry.file_id not in _got or entry.record is None:
                    return ""
                folder = str(resolve_destination_config(_itype, _cfg, entry.record).get(FOLDER_KEYS[_itype]) or "")
                return (
                    f"{folder.rstrip('/')}/{delivered_name(entry.record)}" if folder else delivered_name(entry.record)
                )

            jobs.append((itype, index_cfg, creds, render_index(own_report, locale, path_of)))
    written = 0
    for itype, cfg, creds, text in jobs:
        if find_blocked_integration_host(itype, cfg):
            continue
        try:
            _upload_text(itype, cfg, creds, f"{int(year):04d}.md", text, task_id)
            written += 1
        except SoftTimeLimitExceeded:
            raise
        except Exception as exc:  # noqa: BLE001 - one destination failing must not stop the others
            logger.warning("[%s] Property index upload failed: %s", task_id, type(exc).__name__)
    return {"status": "Completed", "written": written}


def queue_property_index(owner_id: str | None, pairs: set[tuple[str, int]]) -> int:
    """Queue a rewrite of the property year files in *pairs*; never raises.  Returns how many were queued."""
    if not owner_id or not pairs:
        return 0
    queued = 0
    for name, year in sorted(pairs):
        try:
            write_property_index.apply_async((owner_id, name, int(year)), countdown=REFRESH_DELAY_SECONDS)
            queued += 1
        except Exception as exc:  # noqa: BLE001 - a correction is saved even when the queue is unreachable
            logger.warning("Could not queue the property index: %s", type(exc).__name__)
    return queued


def property_memberships(db: Session, file_id: int) -> set[tuple[str, int]]:
    """Property years a stored document belongs to now; empty on any error."""
    try:
        from app.utils.property_year import record_memberships

        record = db.get(FileRecord, file_id)
        return record_memberships(db, record) if record is not None else set()
    except Exception as exc:  # noqa: BLE001 - only the index refresh depends on it
        logger.debug("Property membership check failed: %s", type(exc).__name__)
        return set()
