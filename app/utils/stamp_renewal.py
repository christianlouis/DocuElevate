"""Renewal of time stamps before their certificates run out (#2108).

A time stamp proves something as long as the certificates behind it are valid. Before that ends, a newer time stamp has to
confirm it. One new stamp does that for thousands of old ones: it covers the root of a hash tree, and each old stamp keeps
its own way to the root (RFC 4998, time-stamp renewal). So the proof for one document says nothing about the others.

Before the tree is built, the revocation lists of the old certificates are fetched and kept, because nobody publishes them
for ever. A renewal is a time stamp like the others and is renewed in the same way.

Only the root, a checksum, leaves the server.
"""

from __future__ import annotations

import hashlib
import logging
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import urlparse

import requests
from asn1crypto import cms, crl
from sqlalchemy import bindparam, func, select, update
from sqlalchemy.orm import Session, object_session

from app import database
from app.models import ArrivalStamp, MailStamp, StampRenewal, VersionStamp
from app.utils import evidence_record
from app.utils.network import is_private_ip

logger = logging.getLogger(__name__)

#: A stamp is renewed this long before its first certificate runs out.
HORIZON = timedelta(days=365)
#: From here on it is renewed without the revocation lists too, if they still cannot be fetched.
URGENT = timedelta(days=180)
#: A new stamp has to last at least this much longer than the old ones.
GAIN = timedelta(days=180)
#: Old stamps under one new one.
MAX_LEAVES = 20_000
#: Trees per run of the daily task.
MAX_TREES = 5
_CHUNK = 500
_MAX_LIST = 1024 * 1024

_TABLES: dict[str, Any] = {
    "originals": ArrivalStamp.__table__,
    "versions": VersionStamp.__table__,
    "mails": MailStamp.__table__,
    "renewals": StampRenewal.__table__,
}


class NotRenewed(Exception):
    """The stamps stay as they are for now."""


class BrokenChain(Exception):
    """A time stamp and its renewals do not fit together."""


def _utc(moment: datetime) -> datetime:
    # SQLite gives the time back without its zone. It is always UTC.
    return moment if moment.tzinfo else moment.replace(tzinfo=UTC)


# --- when the stamps run out ----------------------------------------------------------------------------------------


def note_expiry() -> int:
    """Note for stamps from before the renewal was built when they run out. Changes nothing else."""
    done = 0
    for table in _TABLES.values():
        while True:
            with database.SessionLocal() as db:
                rows = db.execute(select(table.c.id, table.c.token).where(table.c.expires_at.is_(None)).limit(_CHUNK))
                found = []
                for row_id, token in rows:
                    try:
                        expires = evidence_record.expiry_of(cms.ContentInfo.load(bytes(token)))
                    except Exception as exc:  # noqa: BLE001 - one damaged stamp must not hold up the others
                        logger.error("The time stamp %s in %s cannot be read (%s)", row_id, table, type(exc).__name__)
                        expires = datetime(1970, 1, 1, tzinfo=UTC)
                    found.append({"row": row_id, "expires": expires})
                if not found:
                    break
                db.execute(
                    update(table).where(table.c.id == bindparam("row")).values(expires_at=bindparam("expires")), found
                )
                db.commit()
            done += len(found)
    return done


def _due(table: Any, now: datetime) -> Any:
    # What has run out already cannot be saved any more.
    return (table.c.renewal_id.is_(None), table.c.expires_at > now, table.c.expires_at <= now + HORIZON)


def status(db: Session) -> dict[str, Any]:
    """Numbers for the operator. Reads only."""
    now = datetime.now(UTC)
    result: dict[str, Any] = {"stamps": 0, "due": 0, "lost": 0, "unread": 0, "renewed": 0, "first_expiry": None}
    for name, table in _TABLES.items():
        waits = table.c.renewal_id.is_(None)

        def count(*conditions: Any, source: Any = table) -> int:
            return int(db.execute(select(func.count()).select_from(source).where(*conditions)).scalar_one())

        if name != "renewals":
            result["stamps"] += count()
            result["renewed"] += count(table.c.renewal_id.isnot(None))
        result["unread"] += count(table.c.expires_at.is_(None))
        result["lost"] += count(waits, table.c.expires_at <= now)
        result["due"] += count(*_due(table, now))
        first = db.execute(select(func.min(table.c.expires_at)).where(waits, table.c.expires_at > now)).scalar()
        if first is not None and (result["first_expiry"] is None or _utc(first) < result["first_expiry"]):
            result["first_expiry"] = _utc(first)
    result["requests"] = -(-result["due"] // MAX_LEAVES)
    result["urgent"] = bool(result["due"] and result["first_expiry"] <= now + URGENT)
    return result


# --- renewing -------------------------------------------------------------------------------------------------------


def _fetch_list(certificate: Any) -> bytes | None:
    """Fetch the revocation list for *certificate*. None when it names none.

    Raises:
        NotRenewed: The list cannot be fetched or is not a current one from the issuer.
    """
    points = [point.url for point in certificate.crl_distribution_points if point.url]
    if certificate.self_issued or not points:
        return None
    for url in points:
        host = urlparse(url).hostname
        if urlparse(url).scheme not in {"http", "https"} or not host or is_private_ip(host):
            continue
        try:
            with requests.get(url, timeout=(10, 20), allow_redirects=False, stream=True) as answer:
                answer.raise_for_status()
                content = answer.raw.read(_MAX_LIST + 1, decode_content=True)
            found = crl.CertificateList.load(content, strict=True)
            until = found["tbs_cert_list"]["next_update"].native
            fits = found.issuer.dump() == certificate.issuer.dump()
        except Exception as exc:  # noqa: BLE001 - whatever came back, it is no revocation list
            logger.warning("No revocation list from %s (%s)", host, type(exc).__name__)
            continue
        if not fits or len(content) > _MAX_LIST or (until is not None and until < datetime.now(UTC)):
            logger.warning("The revocation list from %s does not fit the certificate or is out of date", host)
            continue
        revoked = {one["user_certificate"].native for one in found["tbs_cert_list"]["revoked_certificates"] or []}
        if certificate.serial_number in revoked:
            logger.error("A certificate behind stored time stamps was revoked: %s", certificate.subject.human_friendly)
        return bytes(content)
    raise NotRenewed("a revocation list cannot be fetched")


def _tokens(db: Session, rows: list[tuple[str, int]]) -> dict[tuple[str, int], bytes]:
    found = {}
    for name, table in _TABLES.items():
        ids = [row_id for kind, row_id in rows if kind == name]
        for row_id, token in db.execute(select(table.c.id, table.c.token).where(table.c.id.in_(ids))) if ids else ():
            found[(name, int(row_id))] = bytes(token)
    return found


def _collect_lists(rows: list[tuple[str, int]], *, urgent: bool) -> list[bytes]:
    """Fetch the revocation lists for all certificates behind the stamps in *rows*."""
    certificates: dict[bytes, Any] = {}
    for at in range(0, len(rows), _CHUNK):
        with database.SessionLocal() as db:
            tokens = _tokens(db, rows[at : at + _CHUNK])
        for token in tokens.values():
            for one in evidence_record.certificates_in(cms.ContentInfo.load(token)):
                certificates.setdefault(one.sha256, one)
    lists = set()
    for certificate in certificates.values():
        try:
            found = _fetch_list(certificate)
        except NotRenewed:
            if not urgent:
                raise
            logger.error("Time stamps are renewed without a revocation list: it cannot be fetched and time runs out")
            continue
        if found is not None:
            lists.add(found)
    return sorted(lists)


def _leaves(rows: list[tuple[str, int]], lists: list[bytes]) -> dict[tuple[str, int], bytes]:
    found = {}
    for at in range(0, len(rows), _CHUNK):
        with database.SessionLocal() as db:
            tokens = _tokens(db, rows[at : at + _CHUNK])
        for key, token in tokens.items():
            found[key] = hashlib.sha256(evidence_record.with_lists(token, lists)).digest()
    return found


def renew(*, wait: float = 240) -> int:
    """Put the stamps that run out first under one new stamp. Return how many it covers, 0 when none is due.

    Raises:
        NotRenewed: It was not possible now. Nothing was changed.
    """
    from app.utils import arrival_stamp

    now = datetime.now(UTC)
    due: list[tuple[datetime, str, int]] = []
    with database.SessionLocal() as db:
        for name, table in _TABLES.items():
            query = select(table.c.expires_at, table.c.id).where(*_due(table, now)).order_by(table.c.expires_at)
            due += [(_utc(expires), name, int(row_id)) for expires, row_id in db.execute(query.limit(MAX_LEAVES))]
    due = sorted(due)[:MAX_LEAVES]
    if not due:
        return 0
    rows = [(name, row_id) for _, name, row_id in due]
    lists = _collect_lists(rows, urgent=due[0][0] <= now + URGENT)
    leaves = _leaves(rows, lists)
    if not leaves:
        return 0  # deleted meanwhile
    root, ways = evidence_record.build_tree(list(leaves.values()))
    try:
        values = arrival_stamp.stamp_digest(root.hex(), arrival_stamp.ARCHIVE, wait=wait)
    except arrival_stamp.StampError as exc:
        raise NotRenewed(f"the service gave no time stamp: {exc}") from exc
    if values["expires_at"] < due[-1][0] + GAIN:
        raise NotRenewed("a new time stamp would hardly last longer than the old ones")
    with database.SessionLocal() as db:
        renewal = StampRenewal(covered=len(leaves), lists=_pack_lists(lists), **values)
        db.add(renewal)
        db.flush()
        for name, table in _TABLES.items():
            changes = [
                {"row": row_id, "way": b"".join(way)}
                for (kind, row_id), way in zip(leaves, ways, strict=True)
                if kind == name
            ]
            if changes:
                # Together, so that a second run at the same time cannot mix its way with this renewal.
                db.execute(
                    update(table)
                    .where(table.c.id == bindparam("row"), table.c.renewal_id.is_(None))
                    .values(renewal_id=renewal.id, renewal_way=bindparam("way")),
                    changes,
                )
        db.commit()
    return len(leaves)


def _pack_lists(lists: list[bytes]) -> bytes:
    return bytes(cms.RevocationInfoChoices([cms.RevocationInfoChoice.load(one) for one in lists]).dump())


def _unpack_lists(packed: bytes) -> list[bytes]:
    return [one.dump() for one in cms.RevocationInfoChoices.load(packed)]


# --- the proof ------------------------------------------------------------------------------------------------------


@dataclass
class Link:
    """One time stamp in a chain."""

    #: The time stamp, with the revocation lists that the next one covers.
    token: bytes
    #: The checksum it starts from, its siblings up to the root, and the root, which is what was stamped.
    leaf: bytes
    way: list[bytes]
    root: bytes
    stamped_at: datetime
    expires_at: datetime
    #: The row of a renewal; None for the first stamp.
    renewal: StampRenewal | None


def chain_of(stamp: Any, sha256: str) -> list[Link]:
    """Return the stamp on *sha256* and its renewals, oldest first, after checking all of them.

    Raises:
        BrokenChain: A stamp does not hold, does not cover the one before, or came too late.
    """
    from app.utils.arrival_stamp import _check

    db = object_session(stamp)
    links: list[Link] = []
    row, leaf, way = stamp, bytes.fromhex(sha256), b""
    while row is not None:
        steps = [way[at : at + 32] for at in range(0, len(way), 32)]
        root = evidence_record.climb(leaf, steps)
        try:
            token = cms.ContentInfo.load(bytes(row.token))
            state = _check(token, root)
            expires = evidence_record.expiry_of(token)
        except Exception as exc:  # noqa: BLE001 - whatever is wrong with it, it proves nothing
            raise BrokenChain(type(exc).__name__) from exc
        if not (state.intact and state.valid):
            raise BrokenChain("a stamp does not fit what it covers")
        if links and not links[-1].stamped_at <= state.timestamp <= links[-1].expires_at:
            raise BrokenChain("a stamp was renewed after it had run out")
        renewal = row if links else None
        following = db.get(StampRenewal, row.renewal_id) if db is not None and row.renewal_id is not None else None
        kept = bytes(row.token)
        if following is not None:
            kept = evidence_record.with_lists(kept, _unpack_lists(bytes(following.lists)))
        links.append(Link(kept, leaf, steps, root, state.timestamp, expires, renewal))
        leaf, way, row = hashlib.sha256(kept).digest(), bytes(row.renewal_way or b""), following
    return links


def record_of(stamp: Any, sha256: str) -> bytes | None:
    """Return the evidence record (RFC 4998) for a renewed stamp on *sha256*, or None when it was never renewed.

    Raises:
        BrokenChain: See ``chain_of``.
    """
    if stamp.renewal_id is None:
        return None
    links = chain_of(stamp, sha256)
    return evidence_record.evidence_record([(one.token, one.way) for one in links], [one.leaf for one in links])


def renewed_at(stamp: Any) -> datetime | None:
    """When *stamp* was last renewed."""
    db = object_session(stamp)
    at, following = None, stamp.renewal_id
    while db is not None and following is not None:
        renewal = db.get(StampRenewal, following)
        if renewal is None:
            break
        at, following = renewal.stamped_at, renewal.renewal_id
    return at  # type: ignore[return-value]
