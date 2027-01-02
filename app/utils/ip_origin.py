"""Say who runs the network of an IP address, without asking anybody about that address.

Uses the free list of iptoasn.com (public domain, PDDL v1.0). The whole list is downloaded and searched here, so no
address of a user leaves the instance. The country is the one the operator of the network is registered in, which is
not always where the person is.
"""

from __future__ import annotations

import gzip
import ipaddress
import logging
import os
import sqlite3
import tempfile
import time
from collections.abc import Iterator
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path

import httpx

from app.config import settings

logger = logging.getLogger(__name__)

LIST_URL = "https://iptoasn.com/data/ip2asn-combined.tsv.gz"
MAX_DOWNLOAD_BYTES = 60 * 1024 * 1024
MAX_AGE_DAYS = 14
_MIN_ROWS = 100_000


@dataclass(frozen=True)
class Origin:
    """The network of an address. Both values are ``None`` when the list does not know it."""

    network: str | None = None
    country: str | None = None
    private: bool = False


def _path() -> Path:
    return Path(settings.workdir) / "netinfo" / "networks.sqlite"


def _key(address: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bytes:
    """Return 16 bytes that sort like the addresses themselves, IPv4 and IPv6 in one range."""
    return address.packed.rjust(16, b"\0")


def look_up(ip_address: str | None) -> Origin:
    """Return the network of *ip_address*. Never raises; without the list only private addresses are recognised."""
    try:
        address = ipaddress.ip_address(str(ip_address or "").strip())
    except ValueError:
        return Origin()
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped:
        address = address.ipv4_mapped
    if not address.is_global:
        return Origin(private=True)
    path = _path()
    if not path.is_file():
        return Origin()
    try:
        with closing(sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro&immutable=1", uri=True)) as db:
            row = db.execute(
                "SELECT last, name, country FROM networks WHERE first <= ? ORDER BY first DESC LIMIT 1",
                (_key(address),),
            ).fetchone()
    except sqlite3.Error:
        logger.warning("The list of networks cannot be read", exc_info=True)
        return Origin()
    if row is None or row[0] < _key(address):
        return Origin()
    return Origin(network=row[1], country=row[2])


def _rows(packed: Path) -> Iterator[tuple[bytes, bytes, str, str | None]]:
    with gzip.open(packed, "rt", encoding="utf-8", errors="replace") as lines:
        for line in lines:
            parts = line.rstrip("\n").split("\t")
            if len(parts) != 5 or parts[2] == "0":  # 0: this range is not in use
                continue
            first, last = ipaddress.ip_address(parts[0]), ipaddress.ip_address(parts[1])
            country = parts[3].upper()
            usable = len(country) == 2 and country.isascii() and country.isalpha()
            # Often "SHORT-NAME - Name of the company".
            name = parts[4].rpartition(" - ")[2].strip() or f"AS{parts[2]}"
            yield _key(first), _key(last), name[:200], country if usable else None


def _build(packed: Path, target: Path) -> int:
    with closing(sqlite3.connect(target)) as db:
        db.execute("PRAGMA journal_mode=OFF")
        db.execute("PRAGMA synchronous=OFF")
        db.execute("CREATE TABLE networks (first BLOB PRIMARY KEY, last BLOB, name TEXT, country TEXT) WITHOUT ROWID")
        db.executemany("INSERT OR REPLACE INTO networks VALUES (?, ?, ?, ?)", _rows(packed))
        db.commit()
        return int(db.execute("SELECT count(*) FROM networks").fetchone()[0])


def refresh(*, min_rows: int = _MIN_ROWS) -> bool:
    """Download the list again when it is missing or older than two weeks. The old one stays when that fails."""
    path = _path()
    if path.is_file() and time.time() - path.stat().st_mtime < MAX_AGE_DAYS * 86400:
        return False
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=path.parent) as folder:
        packed, built = Path(folder) / "list.tsv.gz", Path(folder) / "networks.sqlite"
        size = 0
        with httpx.stream("GET", LIST_URL, timeout=60) as response, packed.open("wb") as file:
            response.raise_for_status()
            for chunk in response.iter_bytes():
                size += len(chunk)
                if size > MAX_DOWNLOAD_BYTES:
                    raise ValueError("The list of networks is larger than expected")
                file.write(chunk)
        rows = _build(packed, built)
        if rows < min_rows:
            raise ValueError(f"The list of networks has only {rows} entries")
        os.replace(built, path)
    logger.info("List of networks renewed: %d entries", rows)
    return True
