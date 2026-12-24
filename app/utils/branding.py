"""Own look of the instance and of each Tribe: name, logo, colours, font (#1442).

The look of a Tribe lies on top of the look of the instance, which lies on top of the built-in one. Who sees what:

* Signed in: the look of the chosen Tribe, or of the only shared Tribe a person belongs to, else that of the instance.
* Not signed in: the look of the instance. A Tribe's own look is only shown to outsiders (own sign-in address, shared
  links, invitations) after the operator allowed it, because a stranger could otherwise dress up as somebody else.

A look never contains CSS from people: colours are checked and everything else is chosen from a list, so the style
block in the page is made of values from this module only.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any

from fastapi import Request
from markupsafe import Markup
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from app.models import (
    QUARANTINE_TRIBE_ID,
    Branding,
    BrandingFile,
    Tribe,
    TribeInvitation,
    TribeMembership,
    UserProfile,
)
from app.utils.brand_colors import color_variables
from app.utils.product_name import PRODUCT, current_name, rename_title
from app.utils.tribe_scope import personal_tribe_id

logger = logging.getLogger(__name__)

INSTANCE = "instance"
FILE_PATH = "/branding"
#: Session key: the sign-in address of a Tribe this visitor opened.
SESSION_KEY = "brand_address"
DEFAULT_ACCENT = "#1e40af"

_SANS = "ui-sans-serif, system-ui, sans-serif"
#: Fonts to choose from: name in the CSS, file, weights, fallback. ``own`` is an uploaded one.
FONTS: dict[str, tuple[str, str, str, str]] = {
    "source-sans": ("Source Sans 3", "source-sans-3-latin-wght-normal.woff2", "200 900", _SANS),
    "open-sans": ("Open Sans", "open-sans-latin-wght-normal.woff2", "300 800", _SANS),
    "inter": ("Inter", "inter-latin-wght-normal.woff2", "100 900", _SANS),
    "dm-sans": ("DM Sans", "dm-sans-latin-wght-normal.woff2", "100 1000", _SANS),
    "familjen-grotesk": ("Familjen Grotesk", "familjen-grotesk-latin-wght-normal.woff2", "400 700", _SANS),
    "source-serif": ("Source Serif 4", "source-serif-4-latin-wght-normal.woff2", "200 900", "ui-serif, Georgia, serif"),
}
OWN_FONT = "own"
SYSTEM_FONT = "system"
#: Corners to choose from: the four sizes of the classic interface in rem, and the factor for those of the new one.
CORNERS: dict[str, tuple[tuple[float, float, float, float], float]] = {
    "square": ((0.0625, 0.0625, 0.125, 0.125), 0.15),
    "normal": ((0.3125, 0.375, 0.4375, 0.5), 1),
    "round": ((0.625, 0.875, 1.125, 1.375), 1.4),
}
#: Uploads, by the column that points to them.
FILE_COLUMNS = {"logo": "logo_id", "logo_dark": "logo_dark_id", "icon": "icon_id", "font": "font_id"}
_FILE_ID = re.compile(r"[0-9a-f]{32}")


@dataclass(frozen=True)
class Look:
    """The fields of one look; ``None`` where nothing is set."""

    product_name: str | None = None
    accent: str | None = None
    neutral: str | None = None
    font: str | None = None
    corners: str | None = None
    footer_text: str | None = None
    support_url: str | None = None
    logo_id: str | None = None
    logo_dark_id: str | None = None
    icon_id: str | None = None
    font_id: str | None = None

    def over(self, base: Look) -> Look:
        """Return this look with the gaps filled from *base*.

        What belongs together is taken together: a Tribe with its own name or logo does not get the pictures of the
        instance, and one with its own main colour does not get the instance's tint for the greys.
        """
        own_mark = bool(self.product_name or self.logo_id)
        own_font = self.font is not None
        return Look(
            product_name=self.product_name or base.product_name,
            accent=self.accent or base.accent,
            neutral=self.neutral or (None if self.accent else base.neutral),
            font=self.font or base.font,
            corners=self.corners or base.corners,
            footer_text=self.footer_text or base.footer_text,
            support_url=self.support_url or base.support_url,
            logo_id=self.logo_id or (None if own_mark else base.logo_id),
            logo_dark_id=self.logo_dark_id or (None if own_mark else base.logo_dark_id),
            icon_id=self.icon_id or (None if own_mark else base.icon_id),
            font_id=self.font_id if own_font else base.font_id,
        )


def look_of(row: Branding | None) -> Look:
    """Return the look stored in *row*, empty for ``None``."""
    if row is None:
        return Look()
    return Look(**{name: getattr(row, name) or None for name in Look.__dataclass_fields__})


def file_url(file_id: str | None) -> str | None:
    """Return the address of an uploaded file."""
    return f"{FILE_PATH}/{file_id}" if file_id and _FILE_ID.fullmatch(file_id) else None


def _font(look: Look) -> tuple[str, str]:
    """Return the ``@font-face`` rule and the ``font-family`` value of a look; both empty without a font."""
    if look.font == SYSTEM_FONT:
        return "", _SANS
    if look.font == OWN_FONT:
        family, url, weights, fallback = "Brand Font", file_url(look.font_id), "100 900", _SANS
    elif look.font in FONTS:
        family, name, weights, fallback = FONTS[look.font]
        url = f"/static/fonts/{name}"
    else:
        return "", ""
    if not url:
        return "", ""
    face = (
        f'@font-face{{font-family:"{family}";font-style:normal;font-display:swap;font-weight:{weights};'
        f'src:url("{url}") format("woff2")}}'
    )
    return face, f'"{family}", {fallback}'


def style_parts(look: Look) -> dict[str, Any]:
    """Return the variables of a look for light pages and for dark ones, and its ``@font-face`` rule."""
    light, dark = color_variables(look.accent or DEFAULT_ACCENT, look.neutral)
    face, family = _font(look)
    if family:
        light |= {"--font-sans": family, "--font-display": family, "--font": family}
    sizes, factor = CORNERS.get(look.corners or "", CORNERS["normal"])
    light |= {f"--radius-{name}": f"{size}rem" for name, size in zip(("md", "lg", "xl", "2xl"), sizes, strict=True)}
    light["--round"] = str(factor)
    return {"light": light, "dark": dark, "font_face": face}


# The DocuElevate pictures belong to the built-in look, see frontend/themes.css.
_NO_ART = "html[data-brand] :is(.brand-art,.art){display:none!important}html[data-brand] .brand-art-fallback{display:revert!important}"


def _css(look: Look) -> Markup:
    parts = style_parts(look)

    def block(values: dict[str, str]) -> str:
        return "{" + ";".join(f"{name}:{value}" for name, value in values.items()) + "}"

    # ``:root`` twice, so that these win over the theme and over the dark tokens of the new interface.
    return Markup(  # noqa: S704 - only values made in this module and in brand_colors
        f"{parts['font_face']}:root:root[data-brand]{block(parts['light'])}"
        f":root:root.dark[data-brand]{block(parts['dark'])}"
        ":root[data-brand] body{font-family:var(--font-sans)}" + _NO_ART
    )


@dataclass(frozen=True)
class Brand:
    """What a page or mail needs to know about its look."""

    name: str = PRODUCT
    named: bool = False
    themed: bool = False
    css: Markup = Markup("")
    accent: str = DEFAULT_ACCENT
    ground: str = "#d8ecfe"
    logo_url: str | None = None
    logo_dark_url: str | None = None
    icon_url: str | None = None
    footer_text: str | None = None
    support_url: str | None = None
    logo_id: str | None = None
    #: Shades for the iPhone app, ``None`` unless a main colour or tint is set.
    app_colors: dict[str, str] | None = None

    @property
    def attribute(self) -> Markup:
        """The attribute of ``<html>`` that switches the style on."""
        return Markup("data-brand") if self.themed else Markup("")


BUILT_IN = Brand()
#: Shades the iPhone app needs, by the variable they come from. The app knows these names (mobile/src/utils/brand.ts).
_APP_COLORS = {
    "accent": "--color-blue-600",
    "soft": "--color-blue-50",
    "tint": "--color-blue-100",
    "ink": "--ink",
    "muted": "--muted",
    "line": "--line",
    "edge": "--edge",
    "sky": "--sky",
    "sky_text": "--sky-text",
}
_last_instance = BUILT_IN


def make_brand(look: Look) -> Brand:
    """Return the brand of a complete look."""
    if look == Look():
        return BUILT_IN
    themed = bool(look.accent or look.neutral or look.font or look.corners)
    light = color_variables(look.accent or DEFAULT_ACCENT, look.neutral)[0] if themed else {}
    return Brand(
        name=look.product_name or PRODUCT,
        named=bool(look.product_name),
        themed=themed,
        css=_css(look) if themed else Markup(""),
        accent=look.accent or DEFAULT_ACCENT,
        ground=light.get("--color-gray-100", BUILT_IN.ground),
        logo_url=file_url(look.logo_id),
        logo_dark_url=file_url(look.logo_dark_id) if look.logo_id else None,
        icon_url=file_url(look.icon_id),
        footer_text=look.footer_text,
        support_url=look.support_url,
        logo_id=look.logo_id,
        app_colors={name: light[key] for name, key in _APP_COLORS.items()} if look.accent or look.neutral else None,
    )


def _shared_tribes(db: Session, owner_id: str) -> set[str]:
    rows = db.query(TribeMembership.tribe_id, TribeMembership.tenant_id).filter(TribeMembership.user_id == owner_id)
    return {str(t) for t, tenant in rows if t not in (QUARANTINE_TRIBE_ID, personal_tribe_id(owner_id, str(tenant)))}


def _tribe_of(db: Session, owner_id: str, branded: set[str], request: Request | None) -> str | None:
    """Return the Tribe whose look *owner_id* sees: the chosen one, else the only shared one."""
    from app.utils.active_tribe import chosen_tribe_id, tribe_in_view

    if not branded:
        return None
    # The app names the Tribe on its screens, for the web the stored choice counts.
    chosen = tribe_in_view(db, request) if request is not None else chosen_tribe_id(db, owner_id)
    if chosen:
        return chosen
    shared = _shared_tribes(db, owner_id)
    return shared.pop() if len(shared) == 1 else None


def load_brand(
    db: Session,
    *,
    owner_id: str | None = None,
    address: str | None = None,
    tribe_id: str | None = None,
    outsider: bool = False,
    request: Request | None = None,
) -> Brand:
    """Return the look for one page or mail.

    Args:
        db: Database session.
        owner_id: Person whose Tribe decides.
        address: Sign-in address of a Tribe that a visitor opened.
        tribe_id: The Tribe, when it is known already.
        outsider: The result is seen by somebody who is not signed in.
        request: Current request, to reuse the choice of the Tribe it already looked up.
    """
    global _last_instance

    wanted: list[Any] = [Branding.scope == INSTANCE]
    if tribe_id:
        wanted.append(Branding.tribe_id == tribe_id)
    elif owner_id:
        members = select(TribeMembership.tribe_id).where(TribeMembership.user_id == owner_id)
        wanted.append(Branding.tribe_id.in_(members))
    elif address:
        wanted.append(Branding.login_slug == address)
        outsider = True
    rows = {str(row.scope): row for row in db.query(Branding).filter(or_(*wanted))}
    instance = rows.pop(INSTANCE, None)
    base = look_of(instance)
    _last_instance = make_brand(base)

    allowed = instance is None or bool(instance.tribes_allowed)
    if outsider:
        allowed = allowed and instance is not None and bool(instance.tribes_public)
    if not allowed or not rows:
        return _last_instance
    if owner_id and not tribe_id:
        tribe_id = _tribe_of(db, owner_id, set(rows), request)
        row = rows.get(tribe_id or "")
    else:
        row = next(iter(rows.values()))
    return make_brand(look_of(row).over(base)) if row is not None else _last_instance


def brand_for_request(request: Request) -> Brand:
    """Return the look of the page being made; asked once per request. Never fails: a page must always render."""
    state = getattr(request, "state", None)
    known = getattr(state, "brand", None)
    if isinstance(known, Brand):
        return known
    brand = _last_instance
    try:
        from app import database
        from app.utils.user_scope import get_current_owner_id

        scope = getattr(request, "scope", None)
        session = (scope.get("session") if isinstance(scope, dict) else None) or {}
        owner_id = get_current_owner_id(request) if session.get("user") else None
        link_owner = getattr(state, "brand_owner", None)
        address = session.get(SESSION_KEY)
        with database.SessionLocal() as db:
            if owner_id:
                brand = load_brand(db, owner_id=owner_id, request=request)
            elif isinstance(link_owner, str):
                brand = load_brand(db, owner_id=link_owner, outsider=True)
            else:
                brand = load_brand(db, address=address if isinstance(address, str) else None)
    except Exception as exc:  # noqa: BLE001 - whatever is wrong with the database, the page must appear
        logger.debug("Could not load the look of the page: %s", type(exc).__name__)
    try:
        request.state.brand = brand
    except Exception:  # noqa: BLE001, S110 - only the shortcut for the next question is missing
        pass
    return brand


def use_last_known(request: Request) -> None:
    """Let an error page do without the database, which may be what is broken."""
    if not isinstance(getattr(request.state, "brand", None), Brand):
        request.state.brand = _last_instance


def show_look_of(request: Request, owner_id: str | None) -> None:
    """Show a page behind a link in the look of the Tribe of *owner_id*, if the operator allows that."""
    if owner_id:
        request.state.brand_owner = owner_id


def brand_context(request: Request) -> dict[str, Any]:
    """Context processor of every template environment: ``brand``, and its name in all translated texts."""
    brand = brand_for_request(request)
    current_name.set(brand.name if brand.named else None)
    return {"brand": brand}


def register_brand(templates: Any) -> None:
    """Make ``brand`` and the filter for page titles known to a ``Jinja2Templates``."""
    templates.context_processors.append(brand_context)
    templates.env.globals["brand"] = BUILT_IN
    templates.env.filters["brand_title"] = rename_title


@contextmanager
def named(brand: Brand) -> Iterator[None]:
    """Use the name of *brand* in every text translated in this block."""
    token = current_name.set(brand.name if brand.named else None)
    try:
        yield
    finally:
        current_name.reset(token)


def brand_for_address(address: str) -> Brand:
    """Return the look of a mail to *address*. Never fails, because the mail matters more than its look."""
    from app import database

    try:
        with database.SessionLocal() as db:
            wanted = address.strip().lower()
            invited = (
                db.query(TribeInvitation.tribe_id)
                .filter(
                    func.lower(TribeInvitation.invitee_id) == wanted,
                    TribeInvitation.accepted_at.is_(None),
                    TribeInvitation.revoked_at.is_(None),
                )
                .order_by(TribeInvitation.id.desc())
                .first()
            )
            if invited:
                return load_brand(db, tribe_id=str(invited[0]), outsider=True)
            profile = (
                db.query(UserProfile.user_id)
                .filter(or_(func.lower(UserProfile.contact_email) == wanted, func.lower(UserProfile.user_id) == wanted))
                .first()
            )
            return load_brand(db, owner_id=str(profile[0]) if profile else address.strip())
    except Exception as exc:  # noqa: BLE001 - see above
        logger.warning("Could not load the look of a mail: %s", type(exc).__name__)
        return _last_instance


def brand_for_owner(db: Session, owner_id: str) -> Brand:
    """Return the look for a push notification to *owner_id*. Never fails, because the message matters more."""
    try:
        return load_brand(db, owner_id=owner_id)
    except Exception as exc:  # noqa: BLE001 - see above
        logger.warning("Could not load the look of a notification: %s", type(exc).__name__)
        return _last_instance


def instance_brand(db: Session | None = None) -> Brand:
    """Return the look of the instance, for places that belong to nobody's Tribe."""
    from app import database

    try:
        if db is not None:
            return load_brand(db)
        with database.SessionLocal() as own:
            return load_brand(own)
    except Exception as exc:  # noqa: BLE001 - the name is decoration everywhere it is used
        logger.warning("Could not load the look of the instance: %s", type(exc).__name__)
        return _last_instance


def logo_bytes(brand: Brand) -> bytes | None:
    """Return the logo of *brand* as PNG, for mails that carry it with them."""
    from app import database

    if not brand.logo_id:
        return None
    try:
        with database.SessionLocal() as db:
            stored = read_file(db, brand.logo_id)
            return bytes(stored.data) if stored is not None else None
    except Exception as exc:  # noqa: BLE001 - a mail without a logo is better than no mail
        logger.warning("Could not load a logo: %s", type(exc).__name__)
        return None


def read_file(db: Session, file_id: str) -> BrandingFile | None:
    """Return an uploaded file by its random id."""
    return db.get(BrandingFile, file_id) if _FILE_ID.fullmatch(file_id) else None


def is_brandable(db: Session, tribe: Tribe | None) -> bool:
    """Return whether *tribe* is a shared one. A personal space has no look of its own."""
    if tribe is None or tribe.id == QUARANTINE_TRIBE_ID:
        return False
    members = db.query(TribeMembership.user_id).filter(TribeMembership.tribe_id == tribe.id)
    return all(tribe.id != personal_tribe_id(str(user_id), str(tribe.tenant_id)) for (user_id,) in members)
