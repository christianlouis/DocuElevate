"""The name the application goes by in its texts (#1442).

Texts are written with "DocuElevate". While a page or mail of a branded instance or Tribe is made, the name in this
module replaces it, so no translation needs a placeholder.
"""

from __future__ import annotations

import re
from contextvars import ContextVar

PRODUCT = "DocuElevate"

#: Set for the page or mail being made; ``None`` keeps the texts as they are written.
current_name: ContextVar[str | None] = ContextVar("product_name", default=None)

# Not in paths, addresses and identifiers: "/DocuElevate" is a real folder and "X-DocuElevate-Secret" a real header.
_IN_TEXT = re.compile(rf"(?<![\w/.-]){PRODUCT}(?![\w/])")
# In a page title only as its first or last part, because the rest may be the title of somebody's document.
_IN_TITLE = re.compile(rf"^{PRODUCT}(?=\s+[-–—·]|$)|(?<=[-–—·] ){PRODUCT}$")
# Pages about the open-source project itself, its licence and its authors.
_PROJECT_TEXTS = ("about.", "attribution.", "license.", "branding.name_hint")


def rename(text: str, name: str | None) -> str:
    """Return *text* with the product called *name*."""
    return _IN_TEXT.sub(lambda _match: name, text) if name else text


def rename_translation(key: str, text: str) -> str:
    """Return the translated *text* of *key* with the name of the page or mail being made."""
    name = current_name.get()
    return text if not name or key.startswith(_PROJECT_TEXTS) else rename(text, name)


def rename_title(title: str) -> str:
    """Return the title of a page with the name of the page being made."""
    name = current_name.get()
    title = title.strip()
    return _IN_TITLE.sub(lambda _match: name, title) if name else title
