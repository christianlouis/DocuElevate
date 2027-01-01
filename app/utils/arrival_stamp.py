"""Time stamps for new originals: proof that a file existed at a moment and was not changed since.

A sweep looks for documents whose original has no stamp yet, like the external copies do (#1829), so every way a
document can arrive is covered and an outage is caught up. Only the SHA-256 checksum leaves the server. The file itself
is never touched, so a PDF that is already signed keeps its signature.

Everything that is new comes first: new and replaced originals, and the filed copies of documents that are being
processed (``app.utils.archive_pdf``). The archive from before the switch only gets the turns that nobody else needs.

The answer of the service (RFC 3161) is checked before it is stored. Whether the service is qualified is read from the
trusted lists of the European Union, not from what the service says about itself.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import tempfile
import time
import zipfile
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, cast
from urllib.parse import urlparse

import redis
import requests
from sqlalchemy import exists, func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app import database
from app.config import settings
from app.models import ArrivalStamp, FileRecord, InboundMail, InboundMailFile, MailStamp, StampRenewal, VersionStamp
from app.utils import original_copy
from app.utils.evidence_record import expiry_of

logger = logging.getLogger(__name__)
# The library writes a traceback for every certificate that it cannot trace back to a list.
for _library in ("pyhanko", "pyhanko_certvalidator"):
    logging.getLogger(_library).setLevel(logging.CRITICAL)

#: Older documents belong to the archive that was there before the switch. Two days also bridge an outage.
LOOKBACK = timedelta(days=2)
BATCH = 200
#: From this age on, a document without a stamp means that something is wrong.
OVERDUE = timedelta(hours=6)
#: Seconds between two requests that the free default service asks for.
DISTANCE = 15
#: Who asks for a turn at the service. Originals and filed copies alternate, the archive stands back for both.
ORIGINAL, COPY, ARCHIVE = "original", "copy", "archive"
_KEY = "arrival-stamp:"
PENDING, QUALIFIED, OTHER = "pending", "qualified", "other"
#: A list that cannot be loaded is tried again after this many seconds.
_RETRY_LISTS = 900
_MAX_ANSWER = 1024 * 1024
_ASIC_TYPE = "application/vnd.etsi.asic-s+zip"

# Plain tables on purpose: ORM queries hide documents in the trash, which can still be restored.
_files = FileRecord.__table__
_stamps = ArrivalStamp.__table__
_lists: dict[str, tuple[float, Any]] = {}


class StampError(Exception):
    """The service gave no usable time stamp."""


def provider_name() -> str | None:
    """Name the service that receives the checksums, or None while the switches are off."""
    if not (settings.arrival_stamp_enabled or settings.arrival_stamp_renewal_enabled):
        return None
    return urlparse(settings.arrival_stamp_url).hostname


def _check(token: Any, digest: bytes, trust: Any = None) -> Any:
    """Check the signature and the checksum of a token; with *trust* its issuer, too."""
    from pyhanko.sign.validation.generic_cms import validate_tst_signed_data
    from pyhanko.sign.validation.status import TimestampSignatureStatus
    from pyhanko_certvalidator import ValidationContext

    context = ValidationContext(trust_manager=trust, trust_roots=None if trust else [], allow_fetching=False)

    def imprint(algorithm: str) -> bytes:
        return digest if algorithm == "sha256" else b""

    values = asyncio.run(validate_tst_signed_data(token["content"], context, imprint))
    return TimestampSignatureStatus(**values)


class NotYet(StampError):
    """Another request was sent a moment ago."""


def _connect() -> Any:
    return redis.Redis.from_url(settings.redis_url, socket_connect_timeout=2, socket_timeout=2)


def _try_turn(client: Any, lane: str) -> bool:
    """Take the turn, unless it is taken or somebody goes first."""
    if lane != ARCHIVE:
        client.set(f"{_KEY}waits:{lane}", "1", px=8000)  # longer than the pause between two sweeps
    last = client.get(f"{_KEY}last")
    for other in (ORIGINAL, COPY):
        goes_first = lane == ARCHIVE or last == lane.encode()
        if other != lane and goes_first and client.exists(f"{_KEY}waits:{other}"):
            return False
    if not client.set(f"{_KEY}turn", "1", nx=True, px=DISTANCE * 1000):
        return False
    if lane != ARCHIVE:
        client.set(f"{_KEY}last", lane)
        client.delete(f"{_KEY}waits:{lane}")
    return True


def _busy(lane: str) -> bool:
    """Whether the service was asked a moment ago, so that reading a file now would be for nothing."""
    if settings.arrival_stamp_per_run > 1:
        return False
    try:
        client = _connect()
        if not client.exists(f"{_KEY}turn"):
            return False
        if lane != ARCHIVE:
            client.set(f"{_KEY}waits:{lane}", "1", px=8000)
        return True
    except redis.RedisError:
        return False


def _take_turn(wait: float, lane: str) -> None:
    """Keep the distance between two requests that a free service asks for, across all workers.

    Without Redis the request is sent: a service that is asked too often refuses, and that is noticed.
    """
    if settings.arrival_stamp_per_run > 1:
        return  # the operator uses a service without this limit
    until = time.monotonic() + wait
    try:
        client = _connect()
        while not _try_turn(client, lane):
            if time.monotonic() >= until:
                raise NotYet("the service was asked a moment ago")
            time.sleep(1)
    except redis.RedisError as exc:
        logger.warning("Cannot space out the requests for time stamps (%s)", type(exc).__name__)


def token_time(token: Any) -> datetime:
    """Return the time in a stamp."""
    return cast(datetime, token["content"]["encap_content_info"]["content"].parsed["gen_time"].native)


def request_token(digest: bytes, *, wait: float = 0, lane: str = COPY) -> Any:
    """Ask the service for a stamp on a SHA-256 checksum and check the answer.

    Raises:
        NotYet: It was not our turn within *wait* seconds.
        StampError: No answer, a refusal, or a stamp that does not hold.
    """
    from asn1crypto import tsp
    from pyhanko.sign.timestamps import TimeStamper
    from pyhanko.sign.timestamps.common_utils import handle_tsp_response

    _take_turn(wait, lane)
    nonce, query = TimeStamper().request_cms(digest, "sha256")
    try:
        answer = requests.post(
            settings.arrival_stamp_url,
            data=query.dump(),
            headers={"Content-Type": "application/timestamp-query", "Accept": "application/timestamp-reply"},
            timeout=(10, 20),
        )
        answer.raise_for_status()
        if len(answer.content) > _MAX_ANSWER:
            raise StampError("answer too large")
        token = handle_tsp_response(tsp.TimeStampResp.load(answer.content), nonce)
        status = _check(token, digest)
    except StampError:
        raise
    except Exception as exc:  # noqa: BLE001 - whatever the answer is, it must never be stored as proof
        raise StampError(type(exc).__name__) from exc
    if not (status.intact and status.valid):
        raise StampError("the stamp does not match the checksum")
    return token


def _authority(certificate: Any) -> str:
    names = certificate.subject.native
    value = names.get("organization_name") or names.get("common_name") or ""
    return str(value[0] if isinstance(value, list) else value)[:255]


def _unstamped(path: Any = _files.c.original_file_path) -> Any:
    return (
        func.coalesce(path, "") != "",
        # The path, not only the document: an original that was replaced later gets a stamp of its own.
        ~exists().where(_stamps.c.file_id == _files.c.id, _stamps.c.source_path == path),
    )


def _waiting(since: datetime, path: Any = _files.c.original_file_path) -> Any:
    return (
        *_unstamped(path),
        # An original that was replaced later is new again, however old the document is.
        or_(_files.c.created_at >= since, exists().where(_stamps.c.file_id == _files.c.id)),
    )


def _new_originals(db: Session, since: datetime) -> list[tuple[int, str]]:
    """New originals and the files they were made from, newest first."""
    rows = [
        (int(file_id), str(source))
        for path in (_files.c.sent_file_path, _files.c.original_file_path)
        for file_id, source in db.execute(
            select(_files.c.id, path).where(*_waiting(since, path)).order_by(_files.c.id.desc()).limit(BATCH)
        )
    ]
    return sorted(rows, key=lambda row: -row[0])[:BATCH]


def stamp_file(path: Path, lane: str = ORIGINAL) -> dict[str, Any]:
    """Get a checked stamp for any file, as the values of the columns of ``ArrivalStamp``.

    Raises:
        StampError: The service gave no usable stamp.
        OSError: The file cannot be read.
    """
    return stamp_digest(original_copy.sha256_of(path), lane)


def stamp_digest(digest: str, lane: str, *, wait: float = 0) -> dict[str, Any]:
    """Like ``stamp_file``, for a SHA-256 checksum in hexadecimal."""
    token = request_token(bytes.fromhex(digest), wait=wait, lane=lane)
    status = _check(token, bytes.fromhex(digest))
    return {
        "sha256": digest,
        "token": token.dump(),
        "stamped_at": status.timestamp,
        "authority": _authority(status.signing_cert),
        "issuer_state": PENDING,
        "expires_at": expiry_of(token),
    }


def _stamp_one(file_id: int, source: str, relative: Path, lane: str) -> None:
    values = stamp_file(Path(settings.workdir).resolve() / relative, lane)
    with database.SessionLocal() as db:
        db.add(ArrivalStamp(file_id=file_id, source_path=source, **values))
        try:
            db.commit()
        except IntegrityError:
            db.rollback()  # a second run was faster, or the document was deleted meanwhile


def _stamp_rows(rows: Any, lane: str, result: dict[str, int]) -> tuple[int | None, bool]:
    """Stamp *rows* until the run has used its requests. Return the last settled document, and if all rows are."""
    settled, done = None, 0
    for file_id, source in rows:
        if result["stamped"] + result["archive"] >= settings.arrival_stamp_per_run:
            break
        relative = original_copy.inside_workdir(source)
        if relative is None or not (Path(settings.workdir) / relative).is_file():
            result["missing"] += 1
            settled, done = int(file_id), done + 1
            continue
        if _busy(lane):
            break
        try:
            _stamp_one(int(file_id), source, relative, lane)
            result["archive" if lane == ARCHIVE else "stamped"] += 1
        except OSError as exc:  # this file only, the others go on
            result["failed"] += 1
            logger.warning("Original of document %s cannot be read: %s", file_id, type(exc).__name__)
        except NotYet:
            break
        except StampError as exc:
            # The service is asked again in the next run, not by the next document.
            result["failed"] += 1
            logger.warning("Original of document %s got no time stamp: %s", file_id, exc)
            break
        settled, done = int(file_id), done + 1
    return settled, done == len(rows)


def _stamp_archive(client: Any, result: dict[str, int]) -> None:
    """Go through the documents from before the switch, newest first, and once a day again for what was left out."""
    if client.exists(f"{_KEY}archive-done"):
        return
    below = int(client.get(f"{_KEY}archive-below") or 0)
    with database.SessionLocal() as db:
        rows = db.execute(
            select(_files.c.id, _files.c.original_file_path)
            .where(*_unstamped(), _files.c.created_at < datetime.now(UTC) - LOOKBACK)
            .where(or_(_files.c.deleted_at.is_(None), _files.c.kept_as_proof_at.isnot(None)))
            .where(*([_files.c.id < below] if below else []))
            .order_by(_files.c.id.desc())
            .limit(BATCH)
        ).all()
    if not rows:
        client.delete(f"{_KEY}archive-below")
        client.set(f"{_KEY}archive-done", "1", ex=86400)
        return
    settled, _ = _stamp_rows(rows, ARCHIVE, result)
    if settled is not None:
        client.set(f"{_KEY}archive-below", settled)


def _mails_waiting(since: datetime | None) -> Any:
    """Received mails without a stamp that brought a document and are still stored."""
    query = select(InboundMail.id).where(
        InboundMail.raw_path.isnot(None),
        exists().where(InboundMailFile.mail_id == InboundMail.id),
        ~exists().where(MailStamp.mail_id == InboundMail.id),
    )
    return query if since is None else query.where(InboundMail.received_at >= since)


def _stamp_mails(result: dict[str, int], since: datetime | None, lane: str) -> bool:
    """Stamp received mails, newest first. Return whether none is left waiting."""
    from app.services.inbound_mail import raw_file

    with database.SessionLocal() as db:
        mails = db.query(InboundMail).filter(InboundMail.id.in_(_mails_waiting(since)))
        rows = [(int(mail.id), raw_file(mail)) for mail in mails.order_by(InboundMail.id.desc()).limit(BATCH)]
    for mail_id, path in rows:
        if path is None:
            result["missing"] += 1
            continue
        if result["stamped"] + result["archive"] >= settings.arrival_stamp_per_run or _busy(lane):
            return False
        try:
            values = stamp_file(path, lane)
        except OSError as exc:  # this file only, the others go on
            result["failed"] += 1
            logger.warning("Mail %s cannot be read: %s", mail_id, type(exc).__name__)
            continue
        except NotYet:
            return False
        except StampError as exc:
            result["failed"] += 1
            logger.warning("Mail %s got no time stamp: %s", mail_id, exc)
            return False
        result["archive" if lane == ARCHIVE else "stamped"] += 1
        with database.SessionLocal() as db:
            db.add(MailStamp(mail_id=mail_id, **values))
            try:
                db.commit()
            except IntegrityError:
                db.rollback()  # a second run was faster, or the mail was deleted meanwhile
    return True


def _stamp_versions(result: dict[str, int]) -> None:
    from app.utils.version_stamp import stamp_versions

    for by_machine in (False, True):
        if not result["failed"]:
            stamp_versions(result, by_machine=by_machine)


def stamp_new_originals() -> dict[str, int]:
    """Stamp what has no stamp yet, newest first, at most ``arrival_stamp_per_run``.

    Originals come first, then what people changed, then what the machine changed again, and the archive last.
    """
    result = {"stamped": 0, "archive": 0, "failed": 0, "missing": 0}
    if not settings.arrival_stamp_enabled:
        return result
    with database.SessionLocal() as db:
        rows = _new_originals(db, datetime.now(UTC) - LOOKBACK)
    # Only when no original is waiting: the record of a letter names the stamp of the stack it was cut from.
    if _stamp_rows(rows, ORIGINAL, result)[1]:
        if _stamp_mails(result, datetime.now(UTC) - LOOKBACK, ORIGINAL):
            _stamp_versions(result)
    left = settings.arrival_stamp_per_run - result["stamped"] - result["archive"]
    if settings.arrival_stamp_archive_enabled and left > 0 and not result["failed"]:
        try:
            if _stamp_mails(result, None, ARCHIVE):
                _stamp_archive(_connect(), result)
        except redis.RedisError as exc:
            logger.warning("The archive waits for its time stamps (%s)", type(exc).__name__)
    return result


def overdue() -> bool:
    """Whether a document or a change to one has been waiting for its stamp for hours."""
    from app.utils.version_stamp import overdue as version_overdue

    now = datetime.now(UTC)
    with database.SessionLocal() as db:
        late = [
            select(_files.c.id).where(*_waiting(now - LOOKBACK, path), _files.c.created_at < now - OVERDUE).limit(1)
            for path in (_files.c.original_file_path, _files.c.sent_file_path)
        ]
        mails = _mails_waiting(now - LOOKBACK).where(InboundMail.received_at < now - OVERDUE).limit(1)
        if any(db.execute(query).first() is not None for query in (*late, mails)):
            return True
    return version_overdue(now - OVERDUE)


# ---------------------------------------------------------------------------
# The trusted lists of the European Union
# ---------------------------------------------------------------------------


def _registry(country: str) -> Any:
    """Return the trust services of a country, or None while its list cannot be loaded."""
    from app.services.signed_letter import trusted_lists

    until, registry = _lists.get(country, (0.0, None))
    if time.monotonic() < until:
        return registry
    try:
        registry = trusted_lists({country})
        if not any(True for _ in registry.known_timestamp_authorities):
            registry = None
    except Exception as exc:  # noqa: BLE001 - an unreachable list is no verdict on the stamp
        logger.warning("The trusted list of %s could not be read (%s)", country, type(exc).__name__)
        registry = None
    _lists[country] = (time.monotonic() + (86400 if registry else _RETRY_LISTS), registry)
    return registry


def _is_qualified(token: Any, digest: bytes, registry: Any) -> bool:
    from pyhanko.sign.validation.qualified.tsp import QTSTServiceInformation, TSPTrustManager

    class Trust(TSPTrustManager):
        """pyHanko looks for issuers among the listed certificate authorities only. A list may also name the
        authority behind the certificates of a time stamping service, as Spain does for Sectigo."""

        def find_potential_issuers(self, cert: Any) -> Any:
            for authority in registry.known_timestamp_authorities:
                if authority.is_potential_issuer_of(cert) and (anchor := self.as_trust_anchor(authority)):
                    yield anchor
            yield from super().find_potential_issuers(cert)

    status = _check(token, digest, Trust(registry))
    if not status.trusted or status.validation_path is None:
        return False
    services = registry.applicable_tsps_on_path(status.validation_path, status.timestamp)
    return any(isinstance(service, QTSTServiceInformation) for service in services)


def look_up_issuers() -> int:
    """Look up whether the services behind new stamps are qualified. Unreachable lists leave the stamp open."""
    from asn1crypto import cms

    from app.services.signed_letter import COUNTRIES, country_of

    done = 0
    with database.SessionLocal() as db:
        waiting: list[tuple[Any, bytes]] = []
        for original in (
            db.query(ArrivalStamp).filter_by(issuer_state=PENDING).order_by(ArrivalStamp.id.desc()).limit(20)
        ):
            waiting.append((original, bytes.fromhex(str(original.sha256))))
        for version in (
            db.query(VersionStamp).filter_by(issuer_state=PENDING).order_by(VersionStamp.id.desc()).limit(20)
        ):
            waiting.append((version, hashlib.sha256(str(version.record).encode()).digest()))
        for mail in db.query(MailStamp).filter_by(issuer_state=PENDING).order_by(MailStamp.id.desc()).limit(20):
            waiting.append((mail, bytes.fromhex(str(mail.sha256))))
        for renewal in db.query(StampRenewal).filter_by(issuer_state=PENDING).order_by(StampRenewal.id).limit(20):
            waiting.append((renewal, bytes.fromhex(str(renewal.sha256))))
        for stamp, digest in waiting:
            token = cms.ContentInfo.load(stamp.token)
            country = country_of(_check(token, digest).signing_cert)
            state = OTHER
            if country in COUNTRIES:
                registry = _registry(country)
                if registry is None:
                    continue
                state = QUALIFIED if _is_qualified(token, digest, registry) else OTHER
            stamp.issuer_state = state
            done += 1
        db.commit()
    return done


# ---------------------------------------------------------------------------
# For the person
# ---------------------------------------------------------------------------


def stamp_of(db: Session, record: FileRecord, *, sent: bool = False) -> ArrivalStamp | None:
    """Return the stamp of the original as it is stored now, or of the file that was *sent* and became a PDF."""
    path = record.sent_file_path if sent else record.original_file_path
    return db.query(ArrivalStamp).filter_by(file_id=record.id, source_path=path).order_by(ArrivalStamp.id).first()


def write_container(stamp: ArrivalStamp, filename: str) -> Path | None:
    """Pack the original and its stamp into an ASiC-S container (ETSI EN 319 162-1), which other programs can check.

    Returns the temporary file, which the caller deletes, or None when the original is gone or was changed.
    """
    relative = original_copy.inside_workdir(str(stamp.source_path))
    source = Path(settings.workdir).resolve() / relative if relative else None
    if source is None or not source.is_file():
        return None
    return pack(source, filename, str(stamp.sha256), stamp)


def pack(source: Path, filename: str, sha256: str, stamp: Any) -> Path | None:
    """Like ``write_container``, for any stamped file. None when *source* no longer has the checksum *sha256*.

    A stamp that was renewed goes in as an evidence record, which holds the first stamp and all later ones.
    """
    from app.utils.stamp_renewal import BrokenChain, record_of

    try:
        evidence = record_of(stamp, sha256)
    except BrokenChain as exc:
        logger.error("The renewed time stamp of %s does not hold: %s", source, exc)
        return None
    folder = Path(settings.workdir) / "tmp"
    folder.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=folder, prefix="stamp-", suffix=".asics", delete=False) as handle:
        target = Path(handle.name)
    try:
        digest = hashlib.sha256()
        with zipfile.ZipFile(target, "w") as package:
            package.writestr("mimetype", _ASIC_TYPE)  # first and uncompressed, as the standard asks
            with source.open("rb") as original, package.open(filename, "w", force_zip64=True) as entry:
                while chunk := original.read(1024 * 1024):
                    digest.update(chunk)
                    entry.write(chunk)
            if evidence is None:
                package.writestr("META-INF/timestamp.tst", bytes(stamp.token))
            else:
                package.writestr("META-INF/evidencerecord.ers", evidence)
        if digest.hexdigest() == sha256:
            return target
        logger.error("%s is no longer the file that was stamped", source)
    except BaseException:
        target.unlink(missing_ok=True)
        raise
    target.unlink(missing_ok=True)
    return None
