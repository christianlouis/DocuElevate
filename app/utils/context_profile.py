"""Context profile per person for agents (#1579): validation, public view and the ``Kontext.md`` mirror.

The profile holds parameters an agent needs to sort documents (calendar, employer, business, objects). They are
settings in the product, not fixed answers. The calendar address is a secret: it is stored encrypted, checked
against private hosts when saved and again before any fetch, and never shown in the API or in ``Kontext.md``.
"""

from __future__ import annotations

import json
from typing import Any
from urllib.parse import urlsplit

from sqlalchemy.orm import Session

from app.utils.encryption import decrypt_value, encrypt_value
from app.utils.network import is_private_ip

REIMBURSEMENTS = ("travel", "overnight", "meals")
PROFIT_METHODS = ("euer", "balance", "none")
OBJECT_KINDS = ("rental", "own_use", "association")
MAX_OBJECTS = 20
MAX_NOTES = 2000
MAX_URL = 2000
CONTEXT_FILE = "Kontext.md"

_REIMBURSE_DE = {"travel": "Fahrtkosten", "overnight": "Übernachtung", "meals": "Verpflegung"}
_METHOD_DE = {"euer": "EÜR", "balance": "Bilanz", "none": "keine"}
_KIND_DE = {"rental": "Vermietung", "own_use": "selbst genutzt", "association": "Eigentümergemeinschaft"}


class ContextProfileError(ValueError):
    """A value of the context profile cannot be stored; the message is safe to show."""


def checked_ics_url(value: str) -> str:
    """Return the calendar address to store or fetch, or raise :class:`ContextProfileError`.

    ``webcal://`` becomes ``https://``. Only http(s) addresses on public hosts are accepted; credentials in the
    address are allowed because many calendar links carry a token, which is why the address is encrypted.
    """
    text = str(value or "").strip()
    if len(text) > MAX_URL:
        raise ContextProfileError("The calendar address is too long")
    if text.lower().startswith("webcal://"):
        text = "https://" + text[len("webcal://") :]
    parts = urlsplit(text)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise ContextProfileError("Enter a calendar address that starts with https:// or webcal://")
    if is_private_ip(parts.hostname):
        raise ContextProfileError("Calendar addresses on private or internal hosts are not allowed")
    return text


def _clean_text(value: Any, limit: int) -> str | None:
    text = " ".join(str(value or "").split())
    if len(text) > limit:
        raise ContextProfileError(f"A text is longer than {limit} characters")
    return text or None


def clean_reimbursements(values: list[str] | None) -> list[str]:
    """Return the known reimbursement kinds in a fixed order; unknown values are an error."""
    chosen = {str(v) for v in values or []}
    unknown = chosen.difference(REIMBURSEMENTS)
    if unknown:
        raise ContextProfileError("Unknown reimbursement: " + ", ".join(sorted(unknown)))
    return [kind for kind in REIMBURSEMENTS if kind in chosen]


def clean_objects(values: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
    """Return at most 20 objects with name, address, kind and, when given, id and the person of the tax return."""
    items = list(values or [])
    if len(items) > MAX_OBJECTS:
        raise ContextProfileError(f"At most {MAX_OBJECTS} objects")
    result: list[dict[str, Any]] = []
    for item in items:
        name = _clean_text(item.get("name"), 120)
        if not name:
            continue
        kind = str(item.get("kind") or "rental")
        if kind not in OBJECT_KINDS:
            raise ContextProfileError("Unknown kind of object: " + kind)
        result.append({"name": name, "address": _clean_text(item.get("address"), 300) or "", "kind": kind})
        result[-1].update({key: item[key] for key in ("id", "tax_person_id") if key in item})
    return result


def clean_notes(value: Any) -> str | None:
    """Return the notes for agents (line breaks kept), at most 2,000 characters."""
    text = str(value or "").strip()
    if len(text) > MAX_NOTES:
        raise ContextProfileError(f"The notes are longer than {MAX_NOTES} characters")
    return text or None


def _list(raw: str | None) -> list[Any]:
    try:
        data = json.loads(raw or "[]")
    except (TypeError, ValueError):
        return []
    return data if isinstance(data, list) else []


def get_profile(db: Session, owner_id: str) -> Any | None:
    """Return the owner's profile row, or None."""
    from app.models import UserContextProfile

    return db.query(UserContextProfile).filter(UserContextProfile.owner_id == owner_id).first()


def context_view(db: Session, owner_id: str) -> dict[str, Any]:
    """Return the owner's profile with their properties, which are projects (#1564), and whose returns they do."""
    from app.utils.projects import property_objects
    from app.utils.tax_places import people_of

    return public_view(get_profile(db, owner_id)) | {
        "objects": property_objects(db, owner_id),
        "tax_people": people_of(db, owner_id),
    }


def public_view(profile: Any | None) -> dict[str, Any]:
    """Return the profile without properties (see :func:`context_view`): the calendar only as configured yes/no."""
    if profile is None:
        return {
            "calendar_configured": False,
            "employer": None,
            "employer_reimburses": [],
            "has_business": False,
            "business_profit_method": None,
            "objects": [],
            "notes_for_agents": None,
        }
    return {
        "calendar_configured": bool(profile.calendar_ics_url),
        "employer": profile.employer,
        "employer_reimburses": _list(profile.employer_reimburses),
        "has_business": bool(profile.has_business),
        "business_profit_method": profile.business_profit_method,
        "objects": [],
        "notes_for_agents": profile.notes_for_agents,
    }


def apply_update(profile: Any, data: dict[str, Any]) -> None:
    """Apply the fields present in *data* to *profile*; raise :class:`ContextProfileError` on a bad value.

    Properties (``objects``) are projects and stored by :func:`app.utils.projects.replace_property_objects`.
    ``calendar_ics_url``: a non-empty string replaces the address, an empty string removes it, absent keeps it.
    """
    if "calendar_ics_url" in data:
        url = data["calendar_ics_url"]
        profile.calendar_ics_url = encrypt_value(checked_ics_url(url)) if url else None
    if "employer" in data:
        profile.employer = _clean_text(data["employer"], 200)
    if "employer_reimburses" in data:
        profile.employer_reimburses = json.dumps(clean_reimbursements(data["employer_reimburses"]))
    if "has_business" in data:
        profile.has_business = bool(data["has_business"])
    if "business_profit_method" in data:
        method = data["business_profit_method"]
        if method is not None and method not in PROFIT_METHODS:
            raise ContextProfileError("Unknown profit method")
        profile.business_profit_method = method
    if "objects" in data:
        clean_objects(data["objects"])
    if "notes_for_agents" in data:
        profile.notes_for_agents = clean_notes(data["notes_for_agents"])


def stored_ics_url(profile: Any | None) -> str | None:
    """Return the decrypted calendar address, checked again against private hosts; None when unusable."""
    if profile is None or not profile.calendar_ics_url:
        return None
    try:
        return checked_ics_url(decrypt_value(profile.calendar_ics_url) or "")
    except ContextProfileError:
        return None


def _md(value: Any) -> str:
    return " ".join(str(value).split()).replace("|", "/")


def render_context_markdown(view: dict[str, Any]) -> str:
    """Return ``Kontext.md`` for the companion folder from :func:`context_view`: all but the calendar address."""
    lines = ["# Kontext", "", "Angaben für KI-Assistenten, gepflegt in DocuElevate unter /account/context.", ""]
    lines.append(f"- Kalender hinterlegt: {'ja' if view['calendar_configured'] else 'nein'}")
    lines.append(f"- Arbeitgeber: {_md(view['employer']) if view['employer'] else 'keiner angegeben'}")
    paid = ", ".join(_REIMBURSE_DE[k] for k in view["employer_reimburses"] if k in _REIMBURSE_DE)
    lines.append(f"- Arbeitgeber erstattet: {paid or 'nichts'}")
    lines.append(f"- Gewerbe oder freiberuflich: {'ja' if view['has_business'] else 'nein'}")
    if view["business_profit_method"]:
        lines.append(f"- Gewinnermittlung: {_METHOD_DE.get(view['business_profit_method'], '')}")
    objects = [o for o in view["objects"] if isinstance(o, dict)]
    if objects:
        lines += ["", "## Objekte", "", "| Name | Adresse | Art |", "|---|---|---|"]
        for obj in objects:
            kind = _KIND_DE.get(str(obj.get("kind")), "")
            lines.append(f"| {_md(obj.get('name', ''))} | {_md(obj.get('address', ''))} | {kind} |")
    if view["notes_for_agents"]:
        lines += ["", "## Hinweise", "", str(view["notes_for_agents"]).strip()]
    return "\n".join(lines) + "\n"
