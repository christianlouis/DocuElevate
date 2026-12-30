"""Protection levels of documents (#1577) and the only view of a document that agents get.

Levels, from open to strict: ``A`` published, ``B`` everyday, ``C`` confidential, ``D1`` usual health and financial
data, ``D2`` stigmatising subclasses (psychotherapy, addiction, HIV, genetics, insolvency, card data) and ``E``
(danger to life or freedom).  No value means "not classified yet" and counts as ``D2`` for agents.

* Rules and the AI may only raise a level.  A level set by a person is never changed automatically.
* Anyone with access may raise a level; only the document's owner lowers it.
* ``E`` is set by hand only.  Companion files and MCP then return nothing, and the document cannot be shared.

Companion files (:mod:`app.utils.agent_sidecar`) and the MCP tools take everything from :func:`agent_view`.
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Iterable
from datetime import date, datetime, timezone
from typing import Any

from sqlalchemy.orm import Session

from app.models import FileRecord, SharedLink
from app.utils.metadata_prompt import filename_date
from app.utils.storage_link_end import end_soon

logger = logging.getLogger(__name__)

LEVELS = ("A", "B", "C", "D1", "D2", "E")
LEVEL_E = "E"
#: What rules and the AI may assign. ``E`` is set by hand only.
AUTOMATIC_LEVELS = LEVELS[:-1]
#: How agents treat a document that was not classified yet.
UNCLASSIFIED_AS = "D2"
#: Highest level whose contents an agent gets without a separate release by the user.
CONTENT_LIMIT = "D1"
#: ... and with that release.
SENSITIVE_LIMIT = "D2"

SOURCE_DERIVED = "derived"
SOURCE_AI = "ai_raised"
SOURCE_MANUAL = "manual"

#: Key of the AI's suggestion in the metadata answer. It is taken out before the metadata is stored.
METADATA_KEY = "protection_level"

_UNKNOWN = {"", "unknown", "unbekannt", "none", "null", "n/a"}


class LevelNotAllowed(Exception):
    """The person may raise the level but not lower it."""


def rank(level: str | None) -> int:
    """Return the position of *level*; an unknown or missing one counts as :data:`UNCLASSIFIED_AS`."""
    return LEVELS.index(level if level in LEVELS else UNCLASSIFIED_AS)


def effective_level(record: Any) -> str:
    """Return the level that applies to *record* for agents."""
    level = getattr(record, "protection_level", None)
    return level if level in LEVELS else UNCLASSIFIED_AS


def content_allowed(record: Any, level_limit: str = CONTENT_LIMIT) -> bool:
    """Return whether an agent with *level_limit* may get summary and text. ``E`` never leaves."""
    level = effective_level(record)
    return level != LEVEL_E and rank(level) <= rank(level_limit)


# ---------------------------------------------------------------------------
# What agents see
# ---------------------------------------------------------------------------


def metadata_of(record: Any) -> dict[str, Any]:
    """Return the stored AI metadata of *record*, or an empty dict."""
    try:
        data = json.loads(getattr(record, "ai_metadata", None) or "{}")
    except (TypeError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def clean_value(value: Any) -> str | None:
    """Return a metadata value as text, or None for empty, unknown and nested values."""
    if value is None or isinstance(value, (dict, list)):
        return None
    text = str(value).strip()
    return None if text.lower() in _UNKNOWN else text


def value_list(value: Any) -> list[str]:
    """Return a metadata list (or comma-separated text) as clean strings."""
    if isinstance(value, str):
        value = value.split(",")
    if not isinstance(value, list):
        return []
    return [text for text in (clean_value(item) for item in value) if text]


def document_date(record: Any) -> date | None:
    """Return the date a person set, else the one in the AI file name, or None when there is none."""
    metadata = metadata_of(record)
    edited = metadata.get("edited_fields")
    if isinstance(edited, list) and "date" in edited:
        try:
            return date.fromisoformat(str(metadata.get("date") or ""))
        except ValueError:
            return None  # the person took the date away
    found = filename_date(str(metadata.get("filename") or ""))
    return date.fromisoformat(found) if found else None


def agent_view(record: Any, level_limit: str = CONTENT_LIMIT) -> dict[str, Any]:
    """Return what an agent may know about *record*: header data, and the summary up to *level_limit*.

    Above the limit there is no ``summary``.  ``E`` returns an empty dict: the document does not exist for agents.
    ``content_allowed`` tells the caller whether the document's text may follow; the text itself is never in here.
    """
    if effective_level(record) == LEVEL_E:
        return {}
    metadata = metadata_of(record)
    created = getattr(record, "created_at", None)
    found = document_date(record)
    amounts = metadata.get("monetary_amounts")
    allowed = content_allowed(record, level_limit)
    view = {
        "document_id": int(record.id),
        "title": clean_value(getattr(record, "document_title", None)) or clean_value(metadata.get("title")),
        "date": found.isoformat() if found else None,
        "received": created.date().isoformat() if created else None,
        "sender": clean_value(metadata.get("absender")) or clean_value(metadata.get("correspondent")),
        "correspondent": clean_value(metadata.get("correspondent")) or clean_value(metadata.get("absender")),
        "recipient": clean_value(metadata.get("empfaenger")),
        "type": clean_value(metadata.get("document_type")) or clean_value(metadata.get("kommunikationsart")),
        # A list only: "1,234.56" must not be cut at its comma.
        "amounts": value_list(amounts)[:10] if isinstance(amounts, list) else [],
        "reference": clean_value(metadata.get("reference_number")),
        "tags": value_list(metadata.get("tags"))[:10],
        "protection_level": getattr(record, "protection_level", None),
        "content_allowed": allowed,
    }
    if allowed:
        view["summary"] = clean_value(metadata.get("summary"))
    return view


# ---------------------------------------------------------------------------
# Automatic classification
# ---------------------------------------------------------------------------

# Only sender, type, title, tags and summary are read, never the full text: a bank statement that mentions a word
# in its small print would otherwise be raised by accident.
#: Health documents of the stigmatising subclasses (part of D2) and usual ones (part of D1). The delivery rules
#: (:mod:`app.utils.destination_rules`) use the same words.
HEALTH_D2_PATTERN = (
    r"psychother|psychiatr|psychosomat|psycholog(?:isch|ical|e |in )|mental health|nervenheil"
    r"|suchtberat|suchtbehand|suchtklinik|suchthilfe|suchttherap|drogenberat|entzugsklinik|entzugsbehand|entgiftung"
    r"|methadon|substitutionsbehand|addiction|substance abuse"
    r"|\bhiv\b|\baids\b|\baids-?hilfe|hepatitis[ -]?[bc]\b|syphilis|chlamyd|gonorrh|sexual health"
    r"|humangenet|genetisch|gentest|genetic|dna[- ]test"
    r"|\b(?:tadalafil|sildenafil|vardenafil|avanafil|viagra|cialis|levitra|spedra)\b|erektion|erectile|potenzmittel"
    r"|sexualmedi|sexualthera|sexuelle gesundheit|sexuell übertragb|geschlechtskrank"
    r"|empfängnisverhüt|verhütungsmittel|antibabypille|pille danach|contracepti"
    r"|schwangerschaftsabbr|schwangerschaftskonflikt|abortion|kinderwunsch|fertility"
    r"|rehabilitation|reha-?(?:klinik|bericht|entlass|zentrum)"
)
_D2_RE = re.compile(
    HEALTH_D2_PATTERN + r"|insolven|bankruptcy|schuldnerberat|schuldenberat|schuldenbereinig|inkasso|debt collect"
    r"|pfändung|pfaendung|garnishment|zwangsvollstr|gerichtsvollz|mahnbescheid|vollstreckungsbesch|vollstreckungsank"
    r"|\bcvv\b|\bcvc\b|kartenprüfnummer|\bpin-?(?:brief|mitteilung)",
    re.IGNORECASE,
)
HEALTH_D1_PATTERN = (
    r"arzt|ärzt|aerzt|\bpraxis\b|klinik|klinikum|krankenhaus|hospital|\bclinic|medizin|medical|\bpatient"
    r"|laborbefund|laborbericht|laborwert|laborrechnung|lab report|befund|diagnos|\brezept\b|prescription"
    r"|\bimpf|schutzimpf|vaccin|\battest\b|krankschreib|krankmeldung|arbeitsunfähigkeit|sick note"
    r"|physiotherap|ergotherap|logopäd|dentist|apotheke|pharmacy|röntgen|radiolog|\bmrt\b|therapie"
    r"|pflegegrad|pflegekasse|pflegebescheid|schwerbehind|disability"
)
_D1_RE = re.compile(
    HEALTH_D1_PATTERN + r"|kontoauszug|kontoauszüge|(?:bank|account) statement|kreditkartenabr|credit card statement"
    r"|depotausz|depotabr|wertpapierabr|securities|vermögens(?:übersicht|aufstellung|auszug)"
    r"|kreditvertrag|darlehen|hypothek|grundschuld|mortgage|\bloan\b|schufa|bonität|credit report|kreditablehn"
    r"|jobcenter|bürgergeld|sozialhilfe|sozialamt|gewerkschaft|trade union"
    r"|strafbefehl|staatsanwalt|strafverf|criminal|führungszeugnis",
    re.IGNORECASE,
)
_C_RE = re.compile(
    r"gehalt|lohn|salary|payslip|payroll|einkommen|income|steuer|\btax\b|rente|pension|bescheid|bußgeld"
    r"|krankenkasse|krankenversicherung|health insurance|arbeitsvertrag|employment|kündigung|zeugnis"
    r"|ausweis|reisepass|passport|testament|vollmacht|gericht|court|rechtsanw|lawyer",
    re.IGNORECASE,
)
_B_RE = re.compile(r"invoice|rechnung|receipt|quittung|kassenbon|contract|vertrag|ticket|einladung|invitation", re.I)
_ADVERTISING = {"werbung", "newsletter"}


def derive_level(metadata: dict[str, Any]) -> str | None:
    """Return the level the rules give for stored metadata, or None when there is nothing to judge by."""
    parts = [
        clean_value(metadata.get(key))
        for key in ("title", "absender", "correspondent", "document_type", "kommunikationsart", "filename", "summary")
    ]
    parts += value_list(metadata.get("tags"))
    # File names join words with underscores, which would hide word boundaries.
    text = " ".join(part for part in parts if part).replace("_", " ")
    if not text.strip():
        return None
    if _D2_RE.search(text):
        return "D2"
    if str(metadata.get("kommunikationsart") or "").strip().lower() in _ADVERTISING:
        return "B"
    if _D1_RE.search(text):
        return "D1"
    if _C_RE.search(text):
        return "C"
    kinds = f"{metadata.get('kommunikationsart') or ''} {metadata.get('document_type') or ''}"
    return "B" if _B_RE.search(kinds) else "C"


def parse_ai_level(raw: Any) -> str | None:
    """Return the AI's suggestion when it is one it may make, else None (``E`` is never accepted)."""
    text = str(raw or "").strip().upper()
    return text if text in AUTOMATIC_LEVELS else None


def highest(levels: Iterable[str | None]) -> str | None:
    """Return the strictest of the given levels, ignoring missing ones."""
    known = [level for level in levels if level in LEVELS]
    return max(known, key=rank) if known else None


def apply_automatic_level(record: Any, metadata: dict[str, Any], ai_level: Any = None) -> bool:
    """Classify *record* from its metadata and the AI's suggestion; return whether something changed.

    A level set by a person stays.  An automatic one only ever goes up.  The caller commits.
    """
    if record.protection_level_source == SOURCE_MANUAL:
        return False
    derived = derive_level(metadata)
    level = highest((derived, parse_ai_level(ai_level)))
    current = record.protection_level
    if level is None or (current in LEVELS and rank(level) <= rank(current)):
        return False
    record.protection_level = level
    record.protection_level_source = SOURCE_DERIVED if level == derived else SOURCE_AI
    return True


def raise_from_metadata(record: Any, metadata: dict[str, Any]) -> bool:
    """After a correction by hand: raise an already classified document when the new values ask for it."""
    if record.protection_level not in LEVELS:
        return False
    return apply_automatic_level(record, metadata)


def inherit_protection(record: Any, sources: Iterable[Any], *, manual_only: bool = False) -> bool:
    """Give a new document made from *sources* their level and privacy; return whether something changed.

    Used for merged files and for the parts of a stack.  With *manual_only* only a level set by a person counts: the
    automatic level of a whole stack says little about one part, which is classified on its own later.  Nothing is
    ever lowered or made public.  The caller commits.
    """
    sources = list(sources)
    before = (record.protection_level, record.is_private)
    manual = [s for s in sources if s.protection_level_source == SOURCE_MANUAL]
    level = highest(s.protection_level for s in (manual if manual_only else sources))
    if level is not None and (record.protection_level not in LEVELS or rank(level) > rank(record.protection_level)):
        record.protection_level = level
        by_hand = any(s.protection_level == level for s in manual)
        record.protection_level_source = SOURCE_MANUAL if by_hand else SOURCE_DERIVED
    if level == LEVEL_E or any(s.is_private for s in sources):
        record.is_private = True
    return before != (record.protection_level, record.is_private)


# ---------------------------------------------------------------------------
# Changes by a person
# ---------------------------------------------------------------------------


def set_manual_level(db: Session, record: FileRecord, level: str, *, is_owner: bool, actor: str | None) -> None:
    """Set the level a person chose.  Raises :class:`LevelNotAllowed` when somebody else lowers it.

    ``E`` also makes the document private and revokes its public links.  Lowering it later does not share it
    again: that stays the owner's own decision.  The caller commits.
    """
    if level not in LEVELS:
        raise ValueError(f"Unknown protection level {level!r}")
    if not is_owner and rank(level) < rank(record.protection_level):
        raise LevelNotAllowed(level)
    record.protection_level = level
    record.protection_level_source = SOURCE_MANUAL
    if level != LEVEL_E:
        return
    if record.owner_id:
        from app.utils.file_privacy import apply_privacy_decision

        apply_privacy_decision(
            db,
            record,
            is_private=True,
            source="manual",
            manual_override=True,
            decision_owner_id=actor or record.owner_id,
        )
    db.query(SharedLink).filter(SharedLink.file_id == record.id, SharedLink.is_active.is_(True)).update(
        {SharedLink.is_active: False, SharedLink.revoked_at: datetime.now(timezone.utc)}, synchronize_session="fetch"
    )
    end_soon(db, [int(record.id)])
