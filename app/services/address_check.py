"""Ask Google whether a German postal address exists, before a letter is paid for (#2071).

Off until the operator enters an API key. Only street, postcode and town go to Google, never the name. Nothing of the
answer is stored: what stays is the address the person confirmed. Whatever goes wrong here never stops a letter.
"""

from __future__ import annotations

import json
import logging
import re
from typing import Any

import requests
from sqlalchemy.orm import Session

from app.config import settings
from app.models import SentLetter, UserProfile
from app.utils.feature_usage import count_up, counted

logger = logging.getLogger(__name__)

URL = "https://addressvalidation.googleapis.com/v1:validateAddress"
COUNTER = "address_check"
#: What the person sees: nothing, a suggestion, a hint, or nothing because nobody asked Google.
OK, CORRECTED, UNKNOWN, SKIPPED = "ok", "corrected", "unknown", "skipped"
_NEEDED = {"street_number", "route", "postal_code", "locality"}
_PRECISE = {"SUB_PREMISE", "PREMISE", "PREMISE_PROXIMITY"}
_GERMANY = {"", "deutschland", "germany", "de"}
_BOX = re.compile(r"\b(postfach|p\.?\s*o\.?\s*box)\b", re.IGNORECASE)


def available() -> bool:
    """Return whether the operator set this up."""
    return bool(settings.google_address_validation_api_key) and settings.address_check_monthly_limit > 0


def enabled(db: Session, owner_id: str) -> bool:
    """Return whether the addresses of this person are checked."""
    if not available():
        return False
    chosen = db.query(UserProfile.address_check_enabled).filter_by(user_id=owner_id).scalar()
    return chosen is not False


def switch(db: Session, owner_id: str, on: bool) -> None:
    """Store the choice of the person. The caller commits."""
    profile = db.query(UserProfile).filter_by(user_id=owner_id).one_or_none()
    if profile is None:
        profile = UserProfile(user_id=owner_id)
        db.add(profile)
    profile.address_check_enabled = on


def _plain(text: str) -> str:
    text = text.casefold()
    for umlaut, letters in (("ä", "ae"), ("ö", "oe"), ("ü", "ue")):
        text = text.replace(umlaut, letters)
    return re.sub(r"[\W_]+", "", re.sub(r"str(?:\.|(?=\s|\d|$))", "strasse", text))


def _same(mine: dict[str, str], other: dict[str, str]) -> bool:
    if mine["zip"].strip() != other["zip"] or _plain(mine["street"]) != _plain(other["street"]):
        return False
    towns = sorted((_plain(mine["city"]), _plain(other["city"])), key=len)
    return len(towns[0]) > 2 and towns[1].startswith(towns[0])  # "Frankfurt" and "Frankfurt am Main"


def _used(db: Session, owner_id: str, address: dict[str, str]) -> bool:
    """Return whether a letter of this person went to exactly this address, so that nobody is asked twice."""
    rows = (
        db.query(SentLetter.options)
        .filter(SentLetter.owner_id == owner_id, SentLetter.confirmed_at.isnot(None), SentLetter.is_test.is_(False))
        .order_by(SentLetter.id.desc())
        .limit(200)
    )
    places = [json.loads(str(row.options)).get("recipient") or {} for row in rows]
    return any(all(place.get(key) == address[key] for key in ("street", "zip", "city")) for place in places)


def _read(address: dict[str, str], result: dict[str, Any]) -> tuple[str, dict[str, str] | None]:
    found = result.get("address") or {}
    post = found.get("postalAddress") or {}
    parts = [part for part in found.get("addressComponents") or [] if part.get("componentType") in _NEEDED]
    doubtful = (
        (result.get("verdict") or {}).get("validationGranularity") not in _PRECISE
        or bool(found.get("unresolvedTokens"))
        or bool(_NEEDED & set(found.get("missingComponentTypes") or []))
        or any(
            part.get("unexpected") or part.get("confirmationLevel") == "UNCONFIRMED_AND_SUSPICIOUS" for part in parts
        )
    )
    suggestion = {
        "street": ", ".join(post.get("addressLines") or [])[:80],
        "zip": str(post.get("postalCode") or "")[:12],
        "city": str(post.get("locality") or "")[:80],
    }
    if doubtful or not all(suggestion.values()) or post.get("regionCode", "DE") != "DE":
        return UNKNOWN, None
    return (OK, None) if _same(address, suggestion) else (CORRECTED, suggestion)


def check(db: Session, owner_id: str, address: dict[str, str]) -> tuple[str, dict[str, str] | None]:
    """Check one address. Post office boxes and addresses abroad are not checked.

    Returns:
        One of ``ok``, ``corrected`` (with the address as Google writes it), ``unknown`` and ``skipped``.
    """
    if (
        not enabled(db, owner_id)
        or address.get("country", "").strip().casefold() not in _GERMANY
        or not (address["street"].strip() and address["city"].strip())
        or _BOX.search(address["street"])
        or _used(db, owner_id, address)
    ):
        return SKIPPED, None
    if counted(db, COUNTER) >= settings.address_check_monthly_limit:
        logger.info("The monthly limit of address checks is reached")
        return SKIPPED, None
    count_up(db, COUNTER)
    db.commit()
    lines = [address["street"], f"{address['zip']} {address['city']}".strip()]
    try:
        response = requests.post(
            URL,
            headers={"X-Goog-Api-Key": str(settings.google_address_validation_api_key)},
            json={"address": {"regionCode": "DE", "addressLines": lines}},
            timeout=5,
        )
        if response.status_code != 200:
            logger.warning("The address check answered with status %s", response.status_code)
            return SKIPPED, None
        return _read(address, response.json()["result"])
    except (requests.RequestException, ValueError, KeyError, TypeError, AttributeError) as exc:
        logger.warning("The address check failed (%s)", type(exc).__name__)
        return SKIPPED, None
