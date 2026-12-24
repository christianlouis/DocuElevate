"""Look at the folders of a destination and suggest a template (#1600), and notice fixed years (#1601).

Only folder names are read, at most :data:`MAX_FOLDERS`; they are neither stored nor logged. Nothing is moved or
renamed, and a template is written only after the owner's click.
"""

from __future__ import annotations

import json
import logging
import posixpath
import re
from collections import defaultdict
from dataclasses import dataclass
from datetime import date
from typing import Any

from sqlalchemy.orm import Session

from app.models import IntegrationDirection, UserIntegration, UserProfile
from app.utils.destination_cleanup import (
    DropboxHandler,
    OneDriveHandler,
    S3Handler,
    SftpHandler,
    WebDavHandler,
    _load_integration,
)
from app.utils.folder_template import FOLDER_KEYS, has_placeholders
from app.utils.topic_folders import user_topics

logger = logging.getLogger(__name__)

MAX_FOLDERS = 500
TIMEOUT_SECONDS = 15
#: Config key: the owner keeps the fixed year on purpose; holds the year in which they said so.
KEEP_YEAR_KEY = "keep_fixed_year"

_YEAR_RE = re.compile(r"(?P<year>(?:19|20)\d\d)(?P<suffix>\D{0,20})")
_DATE_RE = re.compile(r"(?:19|20)\d\d[-_. ]?[01]\d[-_. ]?[0-3]\d")
#: Common topic folders, for people who have not set up topics of their own.
_TOPIC_WORDS = frozenset(
    "steuer steuern versicherung versicherungen bank finanzen gesundheit arzt auto haus wohnung miete arbeit rente "
    "verträge rechnungen schule tax taxes insurance finance health car house rent work pension contracts invoices "
    "school".split()
)


class StructureUnavailable(Exception):
    """The folders cannot be read; ``key`` is the suffix of the message for the user."""

    def __init__(self, key: str) -> None:
        super().__init__(key)
        self.key = key


@dataclass(frozen=True)
class Suggestion:
    """What the folders look like and which template fits.

    Attributes:
        kind: ``year``, ``person``, ``topic``, ``empty``, ``other`` or ``template`` (has one already).
        template: The suggested folder, or ``None`` when there is nothing to change.
        example: Name of a folder that shows the pattern.
        since: First year of a year pattern.
    """

    kind: str
    template: str | None = None
    example: str = ""
    since: int | None = None


# ---------------------------------------------------------------------------
# Pure functions
# ---------------------------------------------------------------------------


def _year_of(name: str) -> tuple[int, str] | None:
    """Return year and suffix of a year folder such as ``2026`` or ``2026ff``."""
    match = _YEAR_RE.fullmatch(name)
    return (int(match["year"]), match["suffix"]) if match else None


def year_in_folder(folder: str | None) -> int | None:
    """Return the last fixed year in *folder*, or ``None``; a folder with a year placeholder has none."""
    if not folder or has_placeholders(folder):
        return None
    years = [found[0] for part in str(folder).split("/") if (found := _year_of(part.strip()))]
    return years[-1] if years else None


def with_year_template(folder: str) -> str:
    """Return *folder* with its last fixed year replaced: ``/Post/2026ff`` becomes ``/Post/{Eingangsjahr}ff``."""
    parts = folder.split("/")
    for index in range(len(parts) - 1, -1, -1):
        if found := _year_of(parts[index].strip()):
            parts[index] = f"{{Eingangsjahr}}{found[1]}"
            break
    return "/".join(parts)


def _join(folder: str, *names: str) -> str:
    return "/".join([folder.rstrip("/"), *names])


def _year_pattern(names: list[str]) -> tuple[str, list[int]] | None:
    """Return the suffix that at least two year folders share, and their years."""
    by_suffix: dict[str, list[int]] = defaultdict(list)
    for name in names:
        if found := _year_of(name):
            by_suffix[found[1]].append(found[0])
    suffix, years = max(by_suffix.items(), key=lambda item: (len(set(item[1])), max(item[1])), default=("", []))
    return (suffix, sorted(set(years))) if len(set(years)) >= 2 else None


def suggest(
    folder: str,
    names: list[str],
    *,
    own_names: set[str] | None = None,
    own_folders: list[str] | None = None,
    topics: list[str] | None = None,
) -> Suggestion:
    """Return the suggestion for *folder* that holds folders called *names*.

    Args:
        folder: The configured folder.
        names: Folder names directly below it, or beside it when *folder* itself ends in a year.
        own_names: How the owner may be called in a folder name, in lower case.
        own_folders: Folder names inside the owner's own folder, if there is one.
        topics: The owner's topic folders.
    """
    if has_placeholders(folder):
        return Suggestion("template")
    if year_in_folder(folder):
        pattern = _year_pattern(names)
        last = next(part for part in reversed(folder.split("/")) if _year_of(part.strip()))
        return Suggestion("year", with_year_template(folder), last, pattern[1][0] if pattern else None)
    if pattern := _year_pattern(names):
        suffix, years = pattern
        return Suggestion("year", _join(folder, f"{{Eingangsjahr}}{suffix}"), f"{years[-1]}{suffix}", years[0])
    own = next((name for name in names if name.casefold() in (own_names or set())), None)
    if own:
        inner = _year_pattern(own_folders or [])
        return Suggestion("person", _join(folder, own, f"{{Eingangsjahr}}{inner[0] if inner else ''}"), own)
    known = {topic.casefold() for topic in topics or []}
    if topics and sum(name.casefold() in known for name in names) >= 2:
        return Suggestion("topic", _join(folder, "{Bereich}"), next(n for n in names if n.casefold() in known))
    if sum(name.casefold() in _TOPIC_WORDS for name in names) >= 2:
        # Without topics of their own everything would land in "Sonstiges", so only the way there is shown.
        return Suggestion("topic", None, next(n for n in names if n.casefold() in _TOPIC_WORDS))
    if not [name for name in names if not _DATE_RE.fullmatch(name)]:
        return Suggestion("empty", _join(folder, "{Eingangsjahr}"))
    return Suggestion("other")


# ---------------------------------------------------------------------------
# Reading folder names
# ---------------------------------------------------------------------------


def _dropbox(cfg: dict[str, Any], creds: dict[str, Any]) -> list[str]:
    import dropbox

    handler = DropboxHandler(cfg, creds)
    client = handler._client().clone(timeout=TIMEOUT_SECONDS)
    names: list[str] = []
    folder = str(cfg.get("folder") or "").strip("/")
    result = client.files_list_folder(f"/{folder}" if folder else "", limit=2000)
    for _ in range(5):
        names += [entry.name for entry in result.entries if isinstance(entry, dropbox.files.FolderMetadata)]
        if not result.has_more or len(names) >= MAX_FOLDERS:
            break
        result = client.files_list_folder_continue(result.cursor)
    return names


def _onedrive(cfg: dict[str, Any], creds: dict[str, Any]) -> list[str]:
    from urllib.parse import quote

    import requests

    handler = OneDriveHandler(cfg, creds)
    path = quote(str(cfg.get("folder_path") or "").strip("/"))
    base = f"{handler.graph}/me/drive/root" + (f":/{path}:" if path else "")
    response = requests.get(
        f"{base}/children?$select=name,folder&$top=999", headers=handler._headers(), timeout=TIMEOUT_SECONDS
    )
    response.raise_for_status()
    return [item["name"] for item in response.json().get("value", []) if "folder" in item]


def _webdav(cfg: dict[str, Any], creds: dict[str, Any]) -> list[str]:
    from urllib.parse import unquote, urlparse

    import requests
    from defusedxml import ElementTree

    handler = WebDavHandler(cfg, creds)
    base = handler._folder_url()
    response = requests.request(
        "PROPFIND",
        base,
        auth=handler._auth(),
        headers={"Depth": "1"},
        verify=handler._verify(),
        timeout=TIMEOUT_SECONDS,
        allow_redirects=False,
    )
    response.raise_for_status()
    own_path = unquote(urlparse(base).path).rstrip("/")
    names = []
    for item in ElementTree.fromstring(response.content).iter("{DAV:}response"):
        path = unquote(urlparse(item.findtext("{DAV:}href") or "").path).rstrip("/")
        if item.find(".//{DAV:}collection") is not None and path != own_path:
            names.append(posixpath.basename(path))
    return names


def _s3(cfg: dict[str, Any], creds: dict[str, Any]) -> list[str]:
    handler = S3Handler(cfg, creds)
    prefix = handler._prefix()
    page = handler._client().list_objects_v2(Bucket=cfg["bucket"], Prefix=prefix, Delimiter="/", MaxKeys=1000)
    return [item["Prefix"][len(prefix) :].strip("/") for item in page.get("CommonPrefixes", [])]


def _sftp(cfg: dict[str, Any], creds: dict[str, Any]) -> list[str]:
    import stat

    handler = SftpHandler(cfg, creds)
    ssh, sftp = handler._connect()
    try:
        sftp.get_channel().settimeout(TIMEOUT_SECONDS)
        return [item.filename for item in sftp.listdir_attr(handler._folder()) if stat.S_ISDIR(item.st_mode or 0)]
    finally:
        sftp.close()
        ssh.close()


def _box(cfg: dict[str, Any], creds: dict[str, Any]) -> list[str]:
    from app.utils.box_client import BoxClient

    client = BoxClient(creds)
    trail = client.find(cfg.get("folder_path"))
    if trail is None:
        return []  # The folder is created with the first document.
    return [name for _, name in client.folders(trail[-1][0] if trail else "0")[0]]


def _azure_storage(cfg: dict[str, Any], creds: dict[str, Any]) -> list[str]:
    from app.utils.azure_storage import folder_names

    return folder_names(cfg, creds, MAX_FOLDERS)


_READERS = {
    "DROPBOX": _dropbox,
    "ONEDRIVE": _onedrive,
    "WEBDAV": _webdav,
    "NEXTCLOUD": _webdav,
    "S3": _s3,
    "SFTP": _sftp,
    "BOX": _box,
    "AZURE_STORAGE": _azure_storage,
}


def folder_of(row: UserIntegration, default: str = "") -> str:
    """Return the configured folder of a destination, or *default* when the settings name none."""
    key = FOLDER_KEYS.get(str(row.integration_type))
    return str(_config(row).get(key, default) or "") if key else ""


def _config(row: UserIntegration) -> dict[str, Any]:
    try:
        config = json.loads(str(row.config or "{}"))
    except ValueError:
        return {}
    return config if isinstance(config, dict) else {}


def _folder_names(itype: str, cfg: dict[str, Any], creds: dict[str, Any], folder: str) -> list[str]:
    names = _READERS[itype]({**cfg, FOLDER_KEYS[itype]: folder}, creds)
    return [name for name in names if name and not name.startswith(".")][:MAX_FOLDERS]


def _own_names(db: Session, owner_id: str) -> set[str]:
    """Return how the owner may be called in a folder name: the display name, and its first word."""
    name = str(db.query(UserProfile.display_name).filter(UserProfile.user_id == owner_id).scalar() or "").strip()
    return {part.casefold() for part in (name, name.split(" ")[0]) if part}


def check(db: Session, row: UserIntegration) -> Suggestion:
    """Read the folders of a destination and return the suggestion.

    Raises:
        StructureUnavailable: The type is not supported, the host is not allowed, or the folders cannot be read.
    """
    from app.utils.network import find_blocked_integration_host

    itype, cfg, creds = _load_integration(row)
    if itype not in _READERS:
        raise StructureUnavailable("unsupported")
    folder = folder_of(row)
    if has_placeholders(folder):
        return Suggestion("template")
    if find_blocked_integration_host(itype, cfg):
        raise StructureUnavailable("blocked")
    owner_id = str(row.owner_id)
    own_names, topics = _own_names(db, owner_id), user_topics(db, owner_id)
    db.commit()  # give the connection back before talking to a slow server
    listed = folder
    if year_in_folder(folder):
        parts = folder.split("/")
        last = max(index for index, part in enumerate(parts) if _year_of(part.strip()))
        listed = "/".join(parts[:last])
    try:
        names = _folder_names(itype, cfg, creds, listed)
        own = next((name for name in names if name.casefold() in own_names), None)
        own_folders = _folder_names(itype, cfg, creds, _join(folder, own)) if own and listed == folder else []
    except Exception as exc:  # noqa: BLE001 - providers raise many types; the text may hold paths, so only the type
        logger.info("Folder check of integration %s failed: %s", row.id, type(exc).__name__)
        raise StructureUnavailable("unreadable") from exc
    return suggest(folder, names, own_names=own_names, own_folders=own_folders, topics=topics)


# ---------------------------------------------------------------------------
# Fixed years (#1601)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class FixedYear:
    """A destination that keeps filing under one year."""

    integration_id: int
    name: str
    folder: str
    template: str
    year: int
    over: bool  #: The year is over: new documents already land in the wrong folder.


def fixed_years(db: Session, owner_id: str | None, today: date) -> list[FixedYear]:
    """Return the own destinations with a fixed year that need a decision.

    In December this includes the current year, so that the switch happens in time; otherwise only past years.
    It is worked out from the settings each time, so there is nothing that could get out of date.
    """
    if not owner_id:
        return []
    rows = (
        db.query(UserIntegration)
        .filter(
            UserIntegration.owner_id == owner_id,
            UserIntegration.direction == IntegrationDirection.DESTINATION,
            UserIntegration.is_active.is_(True),
            UserIntegration.integration_type.in_(FOLDER_KEYS),
        )
        .order_by(UserIntegration.id)
        .all()
    )
    found = []
    for row in rows:
        folder = folder_of(row)
        year = year_in_folder(folder)
        if year is None or year > today.year or (year == today.year and today.month < 12):
            continue
        if _config(row).get(KEEP_YEAR_KEY) == year:
            continue
        found.append(FixedYear(int(row.id), str(row.name), folder, with_year_template(folder), year, year < today.year))
    return found


def set_folder(db: Session, row: UserIntegration, folder: str) -> None:
    """Write a new folder into the settings of a destination. The caller checked the template and the owner."""
    config = {**_config(row), FOLDER_KEYS[str(row.integration_type)]: folder}
    config.pop(KEEP_YEAR_KEY, None)
    row.config = json.dumps(config)
    db.commit()


def keep_year(db: Session, row: UserIntegration) -> None:
    """Remember that the owner wants to keep the fixed year."""
    row.config = json.dumps({**_config(row), KEEP_YEAR_KEY: year_in_folder(folder_of(row))})
    db.commit()


def main() -> int:
    """Print every destination with a fixed year and its template, for the operator. Changes nothing."""
    from app.database import SessionLocal

    with SessionLocal() as db:
        rows = db.query(UserIntegration).filter(UserIntegration.direction == IntegrationDirection.DESTINATION)
        for row in rows.order_by(UserIntegration.id):
            folder = folder_of(row)
            if year_in_folder(folder):
                print(f"{row.id}\t{row.integration_type}\t{folder}\t{with_year_template(folder)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
