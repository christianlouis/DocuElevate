"""Time stamps for edited versions: a document that was changed is sealed again, with the date of that day (#2084).

A stamp never moves to changed bytes. The original keeps the stamp of its arrival, and a version gets one of its own. It
covers a small record in JSON: the checksum of the version, of the version it was made from and of the received file, and
what was done. So nobody can change the file, or the story of how it came about, without the stamp noticing.

Only the checksum of the record leaves the server. The service, the check of its answer and the turns are those of
``app.utils.arrival_stamp``.
"""

from __future__ import annotations

import hashlib
import json
import logging
import tempfile
import zipfile
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from sqlalchemy import and_, delete, exists, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, aliased

from app import database
from app.config import settings
from app.models import ArrivalStamp, DocumentSource, DocumentVersion, FileRecord, VersionStamp
from app.utils import arrival_stamp, document_versions
from app.utils.file_operations import hash_file
from app.utils.stamp_renewal import BrokenChain, record_of

logger = logging.getLogger(__name__)

FORMAT = "docuelevate-version-record/1"
RECORD_NAME = "record.json"
STAMP_NAME = "record.json.tst"
EVIDENCE_NAME = "record.json.ers"
#: Versions whose file is not the noted one. They are reported once per worker, not in every sweep.
_damaged: set[int] = set()


# --- the record -----------------------------------------------------------------------------------------------------


def _stamp_facts(stamp: ArrivalStamp | None) -> dict[str, str] | None:
    if stamp is None:
        return None
    # SQLite gives the time back without its zone. It is always UTC.
    return {
        "sha256": str(stamp.sha256),
        "time": stamp.stamped_at.replace(tzinfo=UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "token_sha256": hashlib.sha256(bytes(stamp.token)).hexdigest(),
    }


def arrival_of(db: Session, file_id: Any) -> ArrivalStamp | None:
    """The first time stamp of a document's original. *file_id* may be None: the document is gone."""
    if file_id is None:
        return None
    # Not the stamp of the file it was made from. On the table, because the document can be in the trash.
    files = FileRecord.__table__
    sent = exists().where(files.c.id == ArrivalStamp.file_id, files.c.sent_file_path == ArrivalStamp.source_path)
    return db.query(ArrivalStamp).filter_by(file_id=file_id).filter(~sent).order_by(ArrivalStamp.id).first()


def _facts(rows: list[DocumentVersion], row: DocumentVersion) -> dict[str, Any]:
    """What the database says about a version and must never change. No names, no titles, no ids of people."""
    by_number = {int(one.number): one for one in rows}
    basis = by_number.get(int(row.made_from)) if row.made_from is not None else None
    received = by_number.get(0)
    return {
        "format": FORMAT,
        "version": int(row.number),
        "sha256": str(row.sha256),
        "made_from": {"version": int(basis.number), "sha256": str(basis.sha256)} if basis is not None else None,
        "received_sha256": str(received.sha256) if received is not None else None,
        "steps": json.loads(str(row.steps)),
        "program": str(row.program),
    }


def _source_facts(source: DocumentSource) -> dict[str, Any]:
    turns = {"turns": json.loads(str(source.turns))} if source.turns else {}
    return {"sha256": str(source.sha256), "pages": json.loads(str(source.pages)), **turns}


def _sources(db: Session, file_id: int) -> list[DocumentSource]:
    return db.query(DocumentSource).filter_by(file_id=file_id).order_by(DocumentSource.position).all()


def write_record(db: Session, row: DocumentVersion) -> str:
    """Return the text that gets stamped for a version."""
    file_id = int(row.file_id)
    record = _facts(document_versions.versions_of(db, file_id), row)
    record["received_stamp"] = _stamp_facts(arrival_of(db, file_id))
    record["sources"] = [
        {**_source_facts(source), "received_stamp": _stamp_facts(arrival_of(db, source.source_file_id))}
        for source in _sources(db, file_id)
    ]
    return json.dumps(record, ensure_ascii=False, indent=2, sort_keys=True) + "\n"


def problem_with(db: Session, row: DocumentVersion, stamp: VersionStamp) -> str | None:
    """Check a version against its stamp. Return what does not fit, or None when everything does."""
    from asn1crypto import cms

    path = document_versions.stored_file(str(row.path)) if row.path else None
    if path is None:
        return "no file"
    if hash_file(str(path)) != row.sha256:
        return "file changed"
    text = str(stamp.record).encode()
    try:
        status = arrival_stamp._check(cms.ContentInfo.load(stamp.token), hashlib.sha256(text).digest())
        record = json.loads(text)
    except Exception as exc:  # noqa: BLE001 - whatever is wrong with it, it proves nothing
        return type(exc).__name__
    if not (status.intact and status.valid):
        return "record changed"
    facts = _facts(document_versions.versions_of(db, int(row.file_id)), row)
    if any(record.get(name) != value for name, value in facts.items()):
        return "history changed"
    noted = [{name: value for name, value in one.items() if name != "received_stamp"} for one in record["sources"]]
    if noted != [_source_facts(source) for source in _sources(db, int(row.file_id))]:
        return "sources changed"
    return None


# --- getting the stamps ---------------------------------------------------------------------------------------------


def _unstamped() -> Any:
    return ~exists().where(
        VersionStamp.file_id == DocumentVersion.file_id, VersionStamp.number == DocumentVersion.number
    )


def _by_people(since: datetime) -> Any:
    """Changes that a person made, however long the service was away, and new letters cut from a stack."""
    letter = and_(
        DocumentVersion.number == 0,
        DocumentVersion.created_at >= since,
        exists().where(DocumentSource.file_id == DocumentVersion.file_id),
    )
    return or_(DocumentVersion.kind == document_versions.EDITED, letter)


def _by_machine(since: datetime) -> Any:
    """Files that a later run changed. The first run of a document is no change, and neither is noting an old file."""
    earlier = aliased(DocumentVersion)
    return and_(
        DocumentVersion.kind == document_versions.PROCESSED,
        DocumentVersion.created_at >= since,
        DocumentVersion.steps.notlike('%"unrecorded"%'),
        exists().where(
            earlier.file_id == DocumentVersion.file_id,
            earlier.number < DocumentVersion.number,
            earlier.kind != document_versions.RECEIVED,
        ),
    )


def _stamp_one(row_id: int, lane: str) -> bool:
    """Stamp one version. Return False when its file is not the noted one, so there is nothing to prove."""
    with database.SessionLocal() as db:
        row = db.get(DocumentVersion, row_id)
        path = document_versions.stored_file(str(row.path)) if row is not None else None
        if row is None or path is None:
            return False
        if hash_file(str(path)) != row.sha256:
            _damaged.add(row_id)
            logger.error("Version %s of document %s is no longer the file that was noted", row.number, row.file_id)
            return False
        file_id, number, record = int(row.file_id), int(row.number), write_record(db, row)
    # The connection is free again while the service is asked.
    values = arrival_stamp.stamp_digest(hashlib.sha256(record.encode()).hexdigest(), lane)
    del values["sha256"]
    with database.SessionLocal() as db:
        if db.query(DocumentVersion.id).filter_by(id=row_id).first() is None:
            return False  # deleted for good meanwhile
        db.add(VersionStamp(file_id=file_id, number=number, record=record, **values))
        try:
            db.commit()
        except IntegrityError:
            db.rollback()  # a second run was faster
    return True


def stamp_versions(result: dict[str, int], *, by_machine: bool = False) -> None:
    """Stamp versions that wait for it, newest first, until the run has used its requests.

    What people changed is as urgent as a new original. What a later run changed can be a whole archive, so it only
    gets the turns that nothing new needs.
    """
    since = datetime.now(UTC) - arrival_stamp.LOOKBACK
    lane = arrival_stamp.ARCHIVE if by_machine else arrival_stamp.ORIGINAL
    with database.SessionLocal() as db:
        rows = db.execute(
            select(DocumentVersion.id)
            .where(_by_machine(since) if by_machine else _by_people(since))
            .where(_unstamped(), DocumentVersion.path.isnot(None), DocumentVersion.id.notin_(_damaged))
            .order_by(DocumentVersion.id.desc())
            .limit(arrival_stamp.BATCH)
        ).all()
    for (row_id,) in rows:
        if result["stamped"] + result["archive"] >= settings.arrival_stamp_per_run or arrival_stamp._busy(lane):
            return
        try:
            done = _stamp_one(int(row_id), lane)
            result[("archive" if by_machine else "stamped") if done else "missing"] += 1
        except OSError as exc:
            result["failed"] += 1
            logger.warning("Version with the row %s cannot be read: %s", row_id, type(exc).__name__)
        except arrival_stamp.NotYet:
            return
        except arrival_stamp.StampError as exc:
            result["failed"] += 1
            logger.warning("Version with the row %s got no time stamp: %s", row_id, exc)
            return


def overdue(before: datetime) -> bool:
    """Whether an edited version from before *before* still waits for its stamp."""
    query = select(DocumentVersion.id).where(
        DocumentVersion.kind == document_versions.EDITED,
        DocumentVersion.created_at < before,
        DocumentVersion.path.isnot(None),
        DocumentVersion.id.notin_(_damaged),
        _unstamped(),
    )
    with database.SessionLocal() as db:
        return db.execute(query.limit(1)).first() is not None


# --- for the person -------------------------------------------------------------------------------------------------


def stamps_of(db: Session, file_id: int) -> dict[int, VersionStamp]:
    """The stamps of a document's versions by number. The caller has checked who may see the document."""
    return {int(stamp.number): stamp for stamp in db.query(VersionStamp).filter_by(file_id=file_id)}


def write_package(db: Session, row: DocumentVersion, filename: str) -> Path | None:
    """Pack a version, its record and the stamp into a ZIP file, which others can check without DocuElevate.

    Returns the temporary file, which the caller deletes, or None when there is no stamp or something was changed.
    """
    stamp = stamps_of(db, int(row.file_id)).get(int(row.number))
    if stamp is None:
        return None
    problem = problem_with(db, row, stamp)
    if problem is not None:
        logger.error("Version %s of document %s does not fit its time stamp: %s", row.number, row.file_id, problem)
        return None
    try:
        evidence = record_of(stamp, hashlib.sha256(str(stamp.record).encode()).hexdigest())
    except BrokenChain as exc:
        logger.error("The renewed time stamp of version %s of document %s: %s", row.number, row.file_id, exc)
        return None
    folder = Path(settings.workdir) / "tmp"
    folder.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=folder, prefix="stamp-", suffix=".zip", delete=False) as handle:
        target = Path(handle.name)
    try:
        with zipfile.ZipFile(target, "w") as package:
            package.write(str(row.path), filename)
            package.writestr(RECORD_NAME, str(stamp.record).encode())
            package.writestr(STAMP_NAME, bytes(stamp.token))
            if evidence is not None:
                package.writestr(EVIDENCE_NAME, evidence)
    except BaseException:
        target.unlink(missing_ok=True)
        raise
    return target


def forget_removed(db: Session, file_id: int) -> None:
    """Drop the stamps of versions that are gone. The caller commits."""
    db.execute(
        delete(VersionStamp)
        .where(
            VersionStamp.file_id == file_id,
            VersionStamp.number.notin_(select(DocumentVersion.number).where(DocumentVersion.file_id == file_id)),
        )
        .execution_options(synchronize_session=False)
    )
