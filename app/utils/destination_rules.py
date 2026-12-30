"""Which kinds of documents a personal destination takes (#1605).

The rule is part of the destination's config, under :data:`RULE_KEY`::

    {"mode": "block", "groups": ["health"], "types": ["Invitation"]}

``block`` keeps the named kinds out, ``allow`` lets only them through. No rule means everything goes, as before.
``groups`` are fixed families of documents. The document type itself is free text from the AI ("Laborbefund",
"Lab report"), so a single name would miss most spellings. ``types`` are exact names a person adds.

A second, independent limit is the strictest protection level a destination takes (#1605, phase 2)::

    "max_protection_level": "C"

A document that was not classified yet counts as D2, as it does for agents.

The worker checks both right before the upload. A stored rule it cannot read stops the delivery instead of
letting everything through.
"""

from __future__ import annotations

import json
import re
from collections import Counter
from typing import Any

from sqlalchemy.orm import Session

from app.models import FileRecord, IntegrationDirection, UserIntegration
from app.utils.i18n import translate
from app.utils.protection import (
    AUTOMATIC_LEVELS,
    HEALTH_D1_PATTERN,
    HEALTH_D2_PATTERN,
    LEVELS,
    clean_value,
    effective_level,
    metadata_of,
    rank,
    value_list,
)

RULE_KEY = "document_rule"
LEVEL_KEY = "max_protection_level"
#: The owner's yes or no to documents that come through their Tribe (#1146).
TRIBE_KEY = "tribe_deliveries"
#: Limits a destination can have. A limit of E would be no limit.
LEVEL_LIMITS = AUTOMATIC_LEVELS
MODES = ("block", "allow")
MAX_TYPES = 30
MAX_TYPE_LENGTH = 60
#: What the rule reports when it is damaged or when nothing on an allow-list matches.
INVALID = "invalid"
NOT_LISTED = "not_listed"
NO_TRIBE_CONSENT = "no_tribe_consent"
#: The stored file is gone, so an existing document could not be copied to a new destination.
FILE_MISSING = "file_missing"
_SKIP_PREFIX = "Skipped by rule: "
_TYPE_PREFIX = "type "
_LEVEL_PREFIX = "level "
#: Reported instead of the level when the document was not classified yet.
UNCLASSIFIED = "none"
_SUGGESTED_FROM = 2000
_SUGGESTED = 40

#: Health is recognised by sender, title, tags and summary too, because a doctor's bill has the type "Invoice".
_HEALTH_RE = re.compile(
    f"{HEALTH_D1_PATTERN}|{HEALTH_D2_PATTERN}|krankenkasse|krankenversicherung|health insurance|gesundheit",
    re.IGNORECASE,
)
_KIND_PATTERNS = {
    "invoices": r"invoice|rechnung|receipt|quittung|kassenbon|gutschrift|credit note|\bbill\b",
    "bank": r"kontoausz|account statement|bank statement|kreditkarten|credit card|depot|wertpapier|securities"
    r"|darlehen|kredit|\bloan\b|mortgage|hypothek",
    "contracts": r"vertrag|contract|agreement|police\b|versicherungsschein|insurance policy|kündigung|cancellation",
    "income_tax": r"gehalt|\blohn|salary|payslip|payroll|steuer|\btax\b|rente|pension",
    "official": r"behoerd|behörd|bescheid|official|court|gericht|amtlich|authorit",
    "travel": r"ticket|boarding pass|bordkarte|booking|buchung|reservation|reservierung|itinerary|reiseplan",
    "advertising": r"werbung|newsletter|advertis|brochure|prospekt|flyer|promotion",
}
_KIND_RES = {key: re.compile(pattern, re.IGNORECASE) for key, pattern in _KIND_PATTERNS.items()}
#: Documents the AI could not name, or that never went through the AI.
UNCLEAR = "unclear"
_UNCLEAR_NAMES = {"", "information", "sonstiges", "other", "document", "dokument", "miscellaneous"}

GROUPS = ("health", *_KIND_PATTERNS, UNCLEAR)


class DocumentRuleError(ValueError):
    """The rule cannot be stored."""


def _normal(value: Any) -> str:
    return " ".join(str(value or "").replace("_", " ").split()).casefold()


def clean_rule(raw: Any) -> dict[str, Any] | None:
    """Return the rule to store, or None when it names nothing.

    Raises:
        DocumentRuleError: On an unknown mode, group or field, or too many or too long names.
    """
    if not isinstance(raw, dict) or set(raw) - {"mode", "groups", "types"}:
        raise DocumentRuleError("Unknown field")
    mode, groups, types = raw.get("mode"), raw.get("groups") or [], raw.get("types") or []
    if mode not in MODES or not isinstance(groups, list) or not isinstance(types, list):
        raise DocumentRuleError("Unknown mode or list")
    if any(group not in GROUPS for group in groups):
        raise DocumentRuleError("Unknown group")
    names: dict[str, str] = {}
    for value in types:
        name = " ".join(value.split()) if isinstance(value, str) else ""
        if not isinstance(value, str) or len(name) > MAX_TYPE_LENGTH:
            raise DocumentRuleError("Unusable type name")
        if name:
            names.setdefault(_normal(name), name)
    if len(names) > MAX_TYPES:
        raise DocumentRuleError("Too many type names")
    if not groups and not names:
        return None
    return {"mode": mode, "groups": [g for g in GROUPS if g in groups], "types": list(names.values())}


def document_groups(record: Any) -> set[str]:
    """Return the groups *record* belongs to; a document can be in several, for example a doctor's bill."""
    metadata = metadata_of(record)
    names = [clean_value(metadata.get(key)) or "" for key in ("document_type", "kommunikationsart")]
    title = clean_value(getattr(record, "document_title", None)) or clean_value(metadata.get("title")) or ""
    wide = [clean_value(metadata.get(key)) or "" for key in ("absender", "correspondent", "filename", "summary")]
    health_text = " ".join([*names, title, *wide, *value_list(metadata.get("tags"))]).replace("_", " ")
    kind_text = " ".join([*names, title]).replace("_", " ")
    found = {key for key, pattern in _KIND_RES.items() if pattern.search(kind_text)}
    if _HEALTH_RE.search(health_text):
        found.add("health")
    if not found and all(_normal(name) in _UNCLEAR_NAMES for name in names):
        found.add(UNCLEAR)
    return found


def _match(rule: dict[str, Any], record: Any) -> str | None:
    """Return the group or ``type <name>`` of *rule* that fits *record*."""
    groups = document_groups(record)
    for group in rule["groups"]:
        if group in groups:
            return str(group)
    metadata = metadata_of(record)
    own = {_normal(metadata.get("document_type")), _normal(metadata.get("kommunikationsart"))} - {""}
    return next((_TYPE_PREFIX + name for name in rule["types"] if _normal(name) in own), None)


def _blocking_level(limit: Any, record: Any) -> str | None:
    """Return why the level limit keeps *record* out, or None."""
    if limit is None:
        return None
    if limit not in LEVEL_LIMITS:
        return INVALID
    if rank(effective_level(record)) <= rank(limit):
        return None
    stored = getattr(record, "protection_level", None)
    return _LEVEL_PREFIX + (stored if stored in LEVELS else UNCLASSIFIED)


def blocking_rule(config: Any, record: Any) -> str | None:
    """Return why this destination does not take *record*, or None when it does."""
    if not isinstance(config, dict):
        return None
    level = _blocking_level(config.get(LEVEL_KEY), record)
    if level is not None:
        return level
    raw = config.get(RULE_KEY)
    if raw is None:
        return None
    try:
        rule = clean_rule(raw)
    except DocumentRuleError:
        return INVALID
    if rule is None:
        return None
    matched = _match(rule, record)
    if rule["mode"] == "block":
        return matched
    return None if matched else NOT_LISTED


def takes_tribe_mail(config: Any) -> bool:
    """Whether the owner lets this destination receive documents that come through their Tribe (#1146).

    Destinations from before the question existed have no answer and keep receiving; new ones are created with
    ``False`` until the owner says yes.
    """
    return not isinstance(config, dict) or config.get(TRIBE_KEY, True) is True


def tribe_blocked(config: Any, record: Any, owner_id: str | None) -> bool:
    """Whether *record* reaches this destination only through the Tribe and its owner has not agreed to that.

    That is a document of somebody else, or one from the Tribe's shared intake.
    """
    if record is None or takes_tribe_mail(config):
        return False
    return record.owner_id != owner_id or bool(getattr(record, "tribe_intake", False))


def members_taking_tribe_mail(db: Session, user_ids: list[str]) -> set[str]:
    """Return those of *user_ids* with at least one active destination that takes documents from the Tribe."""
    from app.utils.project_delivery import everyday_destinations

    rows = db.query(UserIntegration.owner_id, UserIntegration.config).filter(
        UserIntegration.owner_id.in_(user_ids),
        UserIntegration.direction == IntegrationDirection.DESTINATION,
        UserIntegration.is_active.is_(True),
        everyday_destinations(),
    )
    return {str(owner) for owner, raw in rows if takes_tribe_mail(parse_config(raw))}


def parse_config(raw: Any) -> dict[str, Any]:
    """Return the stored settings of a destination, or an empty dict when they are unreadable."""
    try:
        config = json.loads(raw) if raw else {}
    except ValueError:
        return {}
    return config if isinstance(config, dict) else {}


def skip_message(reason: str) -> str:
    """Return the text of the skipped delivery step; :func:`describe_skip` reads it back."""
    return f"{_SKIP_PREFIX}{reason}"


def describe_skip(message: str | None, locale: str | None) -> str | None:
    """Return the skipped step's message in the reader's language, or None when no such rule wrote it."""
    if not message or not message.startswith(_SKIP_PREFIX):
        return None
    reason = message.removeprefix(_SKIP_PREFIX)
    if reason in (INVALID, NOT_LISTED, "not_in_project", NO_TRIBE_CONSENT, FILE_MISSING):
        return translate(f"integrations.rule_skipped_{reason}", locale)
    if reason in GROUPS:
        return translate(
            "integrations.rule_skipped", locale, kind=translate(f"integrations.rule_group_{reason}", locale)
        )
    if reason == _LEVEL_PREFIX + UNCLASSIFIED:
        return translate("integrations.rule_skipped_unclassified", locale)
    if reason.startswith(_LEVEL_PREFIX):
        return translate("integrations.rule_skipped_level", locale, level=reason.removeprefix(_LEVEL_PREFIX))
    if reason.startswith(_TYPE_PREFIX):
        return translate("integrations.rule_skipped", locale, kind=reason.removeprefix(_TYPE_PREFIX))
    return None


def frequent_types(db: Session, owner_id: str) -> list[str]:
    """Return the most frequent document types among the owner's latest documents, as suggestions for the form."""
    counts: Counter[str] = Counter()
    spelling: dict[str, str] = {}
    rows = (
        db.query(FileRecord.ai_metadata)
        .filter(FileRecord.owner_id == owner_id, FileRecord.ai_metadata.is_not(None))
        .order_by(FileRecord.id.desc())
        .limit(_SUGGESTED_FROM)
        .yield_per(100)
    )
    for (raw,) in rows:
        try:
            data = json.loads(raw)
        except (TypeError, ValueError):
            continue
        name = clean_value(data.get("document_type")) if isinstance(data, dict) else None
        if name and len(name) <= MAX_TYPE_LENGTH:
            key = _normal(name)
            spelling.setdefault(key, name)
            counts[key] += 1
    return [spelling[key] for key, _count in counts.most_common(_SUGGESTED)]
