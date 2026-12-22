"""One compartment colour per person in a Tribe.

Every member of a Tribe has their own colour, the same on the Tribe pages and on
printed separator sheets. New members get the first colour nobody in the Tribe
has yet; once there are more people than colours, the least used one repeats.
Colour is never the only sign: the name always stands next to it.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable

# Name -> (paper, ink). The same values are in frontend/input.css (.person-chip);
# tests/test_tribe_colors.py keeps both in step and checks the contrast.
TRIBE_COLORS: dict[str, tuple[str, str]] = {
    "peach": ("#ffc0a3", "#7a2c0f"),
    "sky": ("#addbff", "#113e83"),
    "sun": ("#ffe27e", "#694300"),
    "mint": ("#9ee8d7", "#084e4d"),
    "lavender": ("#d9ccff", "#43308a"),
    "rose": ("#ffc4dc", "#7d1b49"),
    "leaf": ("#cbe58f", "#37500b"),
    "stone": ("#d3dae3", "#334155"),
}
DEFAULT_COLOR = next(iter(TRIBE_COLORS))


def pick_color(used: Iterable[str | None]) -> str:
    """Return the first colour that is used least among *used*."""
    counts = Counter(used)
    return min(TRIBE_COLORS, key=lambda name: counts[name])
