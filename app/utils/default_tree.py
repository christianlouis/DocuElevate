"""Recommended filing structure (#1617): permanent files apart from year files, private apart from business.

A person (or their Tribe, as a default) chooses between ``simple`` (one folder per year, as before) and
``recommended``. With ``recommended`` the metadata prompt asks the AI for three values constrained to the tree in
``app/data/default_tree.json``: ``sphere`` (private, business or a property), ``file_kind`` (permanent or year) and
``area`` (one leaf). The answer is stored as ``ablage`` in the document's metadata and fills the
``{Standardablage}`` placeholder (alias ``{default_tree}``) of folder templates, for example
``Privat/2026/Rechnungen und Belege`` or ``Immobilie Gartenweg/Dauerakte/Kauf und Grundbuch``.

Business folders exist only for people whose context profile (#1579) says they run a business; property folders
only for the objects in that profile. A year file without a reliable document date never lands in a guessed year:
it goes to ``<Sphere>/Ohne Jahr`` and onto the review list.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from datetime import date
from functools import lru_cache
from pathlib import Path
from typing import Any

from sqlalchemy.orm import Session

from app.utils.filename_utils import sanitize_filename

logger = logging.getLogger(__name__)

TREE_FILE = Path(__file__).resolve().parent.parent / "data" / "default_tree.json"
SIMPLE = "simple"
RECOMMENDED = "recommended"
STRUCTURES = (SIMPLE, RECOMMENDED)
#: Key of the AI's answer in the stored metadata.
METADATA_KEY = "ablage"
SPHERES = ("private", "business", "property")
KINDS = ("permanent", "year")
FALLBACK_AREA = "other"
#: Review reason for a year file without a reliable date.
REVIEW_REASON = "no_document_date"


@lru_cache(maxsize=1)
def tree() -> dict[str, Any]:
    """Return the tree definition (read once)."""
    with TREE_FILE.open(encoding="utf-8") as handle:
        return json.load(handle)


def areas(sphere: str, kind: str) -> list[dict[str, Any]]:
    """Return the leaves of one branch."""
    return list(tree()["areas"].get(sphere, {}).get(kind, []))


def clean_structure(value: Any) -> str | None:
    """Return ``simple``, ``recommended`` or None (not set); raise ValueError for anything else."""
    if value in (None, ""):
        return None
    text = str(value).strip().lower()
    if text not in STRUCTURES:
        raise ValueError(f"Unknown filing structure: {text[:20]}")
    return text


@dataclass
class FilingConfig:
    """What the recommended structure needs to know about one person."""

    enabled: bool = False
    has_business: bool = False
    properties: list[dict[str, str]] = field(default_factory=list)

    def property_pairs(self) -> list[tuple[str, str]]:
        """(name, address) of the person's properties whose name can be a folder name."""
        pairs = []
        for item in self.properties:
            name = " ".join(str(item.get("name") or "").split())
            if name and sanitize_filename(name) == name:
                pairs.append((name, " ".join(str(item.get("address") or "").split())))
        return pairs

    def property_names(self) -> list[str]:
        """Names of the person's properties that can be folder names."""
        return [name for name, _address in self.property_pairs()]


def user_structure(db: Session, user_id: str | None) -> str | None:
    """Return the person's own choice, or None when they have not chosen."""
    from app.models import UserProfile

    if not user_id:
        return None
    profile = db.query(UserProfile).filter(UserProfile.user_id == user_id).first()
    return getattr(profile, "filing_structure", None) if profile else None


def tribe_structure(db: Session, tribe_id: str | None) -> str | None:
    """Return the Tribe default, or None."""
    from app.models import TribeSettings

    if not tribe_id:
        return None
    row = db.query(TribeSettings).filter(TribeSettings.tribe_id == tribe_id).first()
    return getattr(row, "filing_structure", None) if row else None


def config_for_file(db: Session, record: Any) -> FilingConfig:
    """Return the structure that applies to *record*: the owner's choice, else the Tribe default, else simple."""
    if record is None:
        return FilingConfig()
    owner = getattr(record, "owner_id", None) or "default"
    structure = user_structure(db, owner) or tribe_structure(db, getattr(record, "tribe_id", None)) or SIMPLE
    if structure != RECOMMENDED:
        return FilingConfig()
    from app.utils.context_profile import get_profile, public_view

    view = public_view(get_profile(db, owner))
    objects = [item for item in view.get("objects") or [] if isinstance(item, dict)]
    return FilingConfig(enabled=True, has_business=bool(view.get("has_business")), properties=objects)


def config_for_file_id(file_id: int | None) -> FilingConfig:
    """Return the structure for a document id; never raises (simple structure on any error)."""
    if file_id is None:
        return FilingConfig()
    try:
        from app.database import SessionLocal
        from app.models import FileRecord

        with SessionLocal() as db:
            return config_for_file(db, db.get(FileRecord, file_id))
    except Exception as exc:  # noqa: BLE001 - the structure is optional; extraction goes on without it
        logger.warning("Could not read the filing structure for file %s (%s)", file_id, type(exc).__name__)
        return FilingConfig()


def prompt_rule(config: FilingConfig) -> str:
    """Return the extra prompt field for the recommended structure, or "" when it is off."""
    if not config.enabled:
        return ""
    spheres = ["private"] + (["business"] if config.has_business else [])
    lines = []
    for sphere in spheres + (["property"] if config.property_names() else []):
        for kind in KINDS:
            keys = ", ".join(json.dumps(leaf["key"]) for leaf in areas(sphere, kind))
            lines.append(f"   - {sphere}/{kind}: [{keys}]")
    properties = ""
    if config.property_names():
        listed = "; ".join(
            f"{json.dumps(name, ensure_ascii=False)} ({address})" for name, address in config.property_pairs()
        )
        properties = (
            f' "property" (only with sphere "property": exactly one of these names, written as given: {listed}).'
            " Use sphere property only when the document is about that address."
        )
    business = (
        ' Use "business" for documents of the person\'s own business, "private" for everything else.'
        if config.has_business
        else ' Always use "private" unless a property fits.'
    )
    return (
        f"18. **{METADATA_KEY}**: Where the document is filed: an object with "
        f'"sphere" (one of {json.dumps(spheres + (["property"] if config.property_names() else []))}), '
        '"file_kind" ("permanent" for documents that stay valid for years: contracts, policies, certificates, IDs, '
        'purchase deeds; "year" for receipts, statements and letters about one period) and "area" (one key from '
        f"the list for that sphere and kind).{business}{properties}\n" + "\n".join(lines) + "\n"
    )


def normalize(metadata: dict[str, Any], config: FilingConfig) -> None:
    """Constrain ``metadata["ablage"]`` to the tree, or drop it when the structure is off."""
    if not config.enabled:
        metadata.pop(METADATA_KEY, None)
        return
    raw = metadata.get(METADATA_KEY)
    answer = raw if isinstance(raw, dict) else {}
    sphere = str(answer.get("sphere") or "").strip().lower()
    kind = str(answer.get("file_kind") or "").strip().lower()
    area = str(answer.get("area") or "").strip().lower()
    names = config.property_names()
    chosen_property = None
    if sphere == "property":
        wanted = " ".join(str(answer.get("property") or "").split()).casefold()
        chosen_property = next((n for n in names if n.casefold() == wanted), None)
        if chosen_property is None:
            sphere = "private"
    if sphere == "business" and not config.has_business:
        sphere = "private"
    if sphere not in SPHERES:
        sphere = "private"
    if kind not in KINDS:
        kind = "year"
    keys = {leaf["key"] for leaf in areas(sphere, kind)}
    if area not in keys:
        kind, area = "year", FALLBACK_AREA
    result: dict[str, Any] = {"sphere": sphere, "file_kind": kind, "area": area}
    if chosen_property:
        result["property"] = chosen_property
    metadata[METADATA_KEY] = result


def _name(entry: dict[str, Any], locale: str) -> str:
    return str(entry.get("de") if locale == "de" else entry.get("en") or entry.get("de"))


def _document_date(metadata: dict[str, Any]) -> date | None:
    from app.utils.metadata_prompt import filename_date

    found = filename_date(str(metadata.get("filename") or ""))
    return date.fromisoformat(found) if found else None


def document_date(metadata: dict[str, Any]) -> date | None:
    """Return the reliable document date of stored metadata (from the AI file name), or None."""
    return _document_date(metadata)


def label(key: str, locale: str | None) -> str:
    """Return a top-level label (``private``, ``business``, ``property``, ``permanent``, ``no_date``)."""
    lang = "de" if (locale or "de").lower().startswith("de") else "en"
    return _name(tree()["labels"][key], lang)


def leaf_name(sphere: str, kind: str, area: str, locale: str | None) -> str | None:
    """Return the folder name of one area in the given language, or None for an unknown area."""
    lang = "de" if (locale or "de").lower().startswith("de") else "en"
    leaf = next((leaf for leaf in areas(sphere, kind) if leaf["key"] == area), None)
    return _name(leaf, lang) if leaf else None


def needs_date_review(metadata: dict[str, Any]) -> bool:
    """True when a year file has no reliable document date."""
    placement = metadata.get(METADATA_KEY)
    return isinstance(placement, dict) and placement.get("file_kind") == "year" and _document_date(metadata) is None


def path_for(metadata: dict[str, Any], locale: str | None) -> str | None:
    """Return the relative folder path for stored metadata, or None when the document has no placement."""
    placement = metadata.get(METADATA_KEY)
    if not isinstance(placement, dict):
        return None
    lang = "de" if (locale or "de").lower().startswith("de") else "en"
    labels = tree()["labels"]
    sphere = placement.get("sphere")
    kind = placement.get("file_kind")
    area = placement.get("area")
    if sphere not in SPHERES or kind not in KINDS:
        return None
    leaf = next((leaf for leaf in areas(sphere, kind) if leaf["key"] == area), None)
    if leaf is None:
        return None
    if sphere == "property":
        top = f"{_name(labels['property'], lang)} {placement.get('property') or ''}".strip()
    else:
        top = _name(labels[sphere], lang)
    parts = [top]
    if kind == "permanent":
        parts += [_name(labels["permanent"], lang), _name(leaf, lang)]
    else:
        found = _document_date(metadata)
        if found is None:
            parts.append(_name(labels["no_date"], lang))
        else:
            parts += [f"{found.year:04d}", _name(leaf, lang)]
            if leaf.get("monthly"):
                parts.append(f"{found.month:02d}")
    return "/".join(sanitize_filename(part) for part in parts if part)


def path_for_record(record: Any) -> str | None:
    """Return the relative path for a document, in its owner's language; None when it has no placement."""
    try:
        metadata = json.loads(getattr(record, "ai_metadata", None) or "{}")
    except (TypeError, ValueError):
        return None
    if not isinstance(metadata, dict):
        return None
    return path_for(metadata, _owner_locale(getattr(record, "owner_id", None) or "default"))


def _owner_locale(owner_id: str) -> str | None:
    try:
        from app.database import SessionLocal
        from app.models import UserProfile

        with SessionLocal() as db:
            row = db.query(UserProfile.preferred_language).filter(UserProfile.user_id == owner_id).first()
        return row[0] if row else None
    except Exception:  # noqa: BLE001 - folder names fall back to German
        return None


def enqueue_date_review(db: Session, record: Any, metadata: dict[str, Any]) -> Any | None:
    """Put a year file without a reliable date on the review list once; return the new item or None."""
    from app.models import DocumentReviewItem

    if not needs_date_review(metadata):
        return None
    existing = (
        db.query(DocumentReviewItem)
        .filter(DocumentReviewItem.file_id == record.id, DocumentReviewItem.status == "pending")
        .first()
    )
    if existing:
        return None
    item = DocumentReviewItem(file_id=record.id, reason=REVIEW_REASON, status="pending", created_by="system")
    db.add(item)
    return item
