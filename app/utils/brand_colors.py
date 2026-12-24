"""Colours of a brand: turn one or two picked colours into everything the two interfaces need (#1442).

A brand names a main colour and optionally a tint for the greys. All other shades are computed in OKLCH, a colour
space in which the same lightness looks equally light in every hue, so that text stays readable whatever was picked.
Status colours (red, green, yellow) are never touched.
"""

from __future__ import annotations

import math
import re

_HEX = re.compile(r"#[0-9a-f]{6}")
WHITE = "#ffffff"
#: Lowest contrast of text, WCAG 2.1 AA.
MIN_CONTRAST = 4.5

_STEPS = (50, 100, 200, 300, 400, 500, 600, 700, 800, 900, 950)
_GRAY_LIGHTNESS = dict(
    zip(_STEPS, (0.977, 0.957, 0.91, 0.83, 0.665, 0.485, 0.43, 0.355, 0.285, 0.245, 0.135), strict=True)
)
_GRAY_CHROMA = dict(
    zip(_STEPS, (0.006, 0.01, 0.016, 0.026, 0.036, 0.042, 0.042, 0.045, 0.045, 0.045, 0.03), strict=True)
)
_GRAY_FULL_TINT = 0.1  # a tint at least this colourful gives the greys their full chroma


def normalize_hex(value: str) -> str:
    """Return *value* as ``#rrggbb`` in lower case. Raises ``ValueError`` for everything else."""
    text = value.strip().lower()
    if re.fullmatch(r"#[0-9a-f]{3}", text):
        text = "#" + "".join(digit * 2 for digit in text[1:])
    if not _HEX.fullmatch(text):
        raise ValueError("not a colour")
    return text


def _linear(hex_color: str) -> tuple[float, float, float]:
    channels = (int(hex_color[i : i + 2], 16) / 255 for i in (1, 3, 5))
    red, green, blue = (c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4 for c in channels)
    return red, green, blue


def contrast(first: str, second: str) -> float:
    """Return the WCAG contrast ratio of two colours, 1 to 21."""

    def luminance(color: str) -> float:
        red, green, blue = _linear(color)
        return 0.2126 * red + 0.7152 * green + 0.0722 * blue

    light, dark = sorted((luminance(first), luminance(second)), reverse=True)
    return (light + 0.05) / (dark + 0.05)


def to_oklch(hex_color: str) -> tuple[float, float, float]:
    """Return lightness (0 to 1), chroma and hue (radians) of a colour."""
    r, g, b = _linear(hex_color)
    long = math.cbrt(0.4122214708 * r + 0.5363325363 * g + 0.0514459929 * b)
    medium = math.cbrt(0.2119034982 * r + 0.6806995451 * g + 0.1073969566 * b)
    short = math.cbrt(0.0883024619 * r + 0.2817188376 * g + 0.6299787005 * b)
    lightness = 0.2104542553 * long + 0.7936177850 * medium - 0.0040720468 * short
    a = 1.9779984951 * long - 2.4285922050 * medium + 0.4505937099 * short
    b_axis = 0.0259040371 * long + 0.7827717662 * medium - 0.8086757660 * short
    return lightness, math.hypot(a, b_axis), math.atan2(b_axis, a)


def from_oklch(lightness: float, chroma: float, hue: float) -> str:
    """Return the colour as ``#rrggbb``, less colourful where the screen cannot show it."""
    lightness = min(max(lightness, 0.0), 1.0)
    while True:
        a, b_axis = chroma * math.cos(hue), chroma * math.sin(hue)
        long = (lightness + 0.3963377774 * a + 0.2158037573 * b_axis) ** 3
        medium = (lightness - 0.1055613458 * a - 0.0638541728 * b_axis) ** 3
        short = (lightness - 0.0894841775 * a - 1.2914855480 * b_axis) ** 3
        channels = (
            4.0767416621 * long - 3.3077115913 * medium + 0.2309699292 * short,
            -1.2684380046 * long + 2.6097574011 * medium - 0.3413193965 * short,
            -0.0041960863 * long - 0.7034186147 * medium + 1.7076147010 * short,
        )
        if chroma <= 0.0005 or all(-0.0005 <= c <= 1.0005 for c in channels):
            break
        chroma *= 0.95
    encoded = []
    for channel in channels:
        c = min(max(channel, 0.0), 1.0)
        encoded.append(round(255 * (12.92 * c if c <= 0.0031308 else 1.055 * c ** (1 / 2.4) - 0.055)))
    return "#{:02x}{:02x}{:02x}".format(*encoded)


def accent_scale(accent: str) -> dict[int, str]:
    """Return the shades 50 to 950 of the main colour. 600, the colour of buttons and links, is exactly *accent*."""
    lightness, chroma, hue = to_oklch(accent)
    scale = {600: accent}
    lighter = {
        50: (0.0, 0.1),
        100: (0.09, 0.2),
        200: (0.22, 0.4),
        300: (0.42, 0.65),
        400: (0.65, 0.9),
        500: (0.84, 1.0),
    }
    for step, (share, colorful) in lighter.items():
        scale[step] = from_oklch(0.975 + (lightness - 0.975) * share, chroma * colorful, hue)
    if lightness < 0.3:  # hardly anything is darker than this, so a touched button gets lighter
        darker = {700: lightness + 0.1, 800: lightness + 0.05, 900: lightness, 950: lightness * 0.8}
    else:
        darker = {700: lightness * 0.87, 800: lightness * 0.75, 900: lightness * 0.64, 950: lightness * 0.45}
    for step, value in darker.items():
        scale[step] = from_oklch(value, chroma * 0.95, hue)
    return dict(sorted(scale.items()))


def gray_scale(tint: str) -> dict[int, str]:
    """Return the greys 50 to 950 with a touch of *tint*. Their lightness is fixed, so their contrast is as well."""
    _, chroma, hue = to_oklch(tint)
    strength = min(chroma / _GRAY_FULL_TINT, 1.0)
    return {step: from_oklch(_GRAY_LIGHTNESS[step], _GRAY_CHROMA[step] * strength, hue) for step in _STEPS}


def _grounds(accent: str, tint: str | None) -> tuple[str, ...]:
    grays = gray_scale(tint or accent)
    return WHITE, grays[50], grays[100], accent_scale(accent)[50]


def is_readable(accent: str, tint: str | None = None) -> bool:
    """Return whether *accent* works as text, and as a button with white text, on every light ground of the pages."""
    return all(contrast(accent, ground) >= MIN_CONTRAST for ground in _grounds(accent, tint))


def readable(accent: str, tint: str | None = None) -> str:
    """Return *accent*, or the nearest darker shade of it that :func:`is_readable`."""
    lightness, chroma, hue = to_oklch(accent)
    color = accent
    while not is_readable(color, tint):
        lightness -= 0.01
        color = from_oklch(lightness, chroma, hue)
    return color


def _lightened(color: str, ground: str, ratio: float, *, white_text: bool = False) -> str:
    """Return *color*, lighter until it stands out from the dark *ground*; white text on it stays readable."""
    lightness, chroma, hue = to_oklch(color)
    result = color
    while contrast(result, ground) < ratio and lightness < 1:
        lightness += 0.01
        lighter = from_oklch(lightness, chroma, hue)
        if white_text and contrast(lighter, WHITE) < MIN_CONTRAST:
            break
        result = lighter
    return result


def color_variables(accent: str, tint: str | None = None) -> tuple[dict[str, str], dict[str, str]]:
    """Return the CSS variables of a brand for light pages, and those that differ in the dark.

    ``--color-*`` and ``--dk-*`` feed the classic interface (``frontend/themes.css``), the short names the new one
    (``frontend/static/next/frame.css``).
    """
    blue = accent_scale(accent)
    gray = gray_scale(tint or accent)
    _, tint_chroma, tint_hue = to_oklch(tint or accent)
    strength = min(tint_chroma / _GRAY_FULL_TINT, 1.0)

    def night(lightness: float, chroma: float = 0.035) -> str:
        return from_oklch(lightness, chroma * strength, tint_hue)

    ground, surface, raised, edge = night(0.215), night(0.28), night(0.325), night(0.385, 0.045)
    _, chroma, hue = to_oklch(accent)
    glow = _lightened(from_oklch(0.8, min(chroma, 0.12), hue), raised, 7)
    night_accent = _lightened(accent, surface, 2.6, white_text=True)
    light = {
        **{f"--color-{name}-{step}": color for name in ("blue", "indigo") for step, color in blue.items()},
        **{f"--color-gray-{step}": color for step, color in gray.items()},
        "--paper-ground": gray[100],
        "--ground": gray[100],
        "--tint": blue[50],
        "--soft": gray[600],
        "--dk-bg": ground,
        "--dk-surface": surface,
        "--dk-surface-2": raised,
        "--dk-surface-3": edge,
        "--dk-text-strong": night(0.975, 0.008),
        "--dk-text": night(0.93, 0.015),
        "--dk-text-soft": night(0.87, 0.02),
        "--dk-muted": night(0.78, 0.03),
        "--dk-muted-2": night(0.63, 0.04),
        "--dk-accent": glow,
        "--dk-primary-tint": from_oklch(0.34, min(chroma, 0.07), hue),
        "--dk-primary-text": from_oklch(0.88, min(chroma, 0.07), hue),
        "--blue": accent,
        "--blue-dark": blue[700],
        "--link": accent,
        "--focus": blue[700],
        "--ink": gray[900],
        "--muted": gray[600],
        "--line": gray[200],
        "--edge": gray[400],
        "--pale": blue[50],
        "--sky": gray[100],
        "--sky-text": gray[600],
        "--strip": gray[900],
        "--on-strip": WHITE,
        "--strip-link": blue[200],
    }
    dark = {
        "--color-blue-600": night_accent,
        "--color-indigo-600": night_accent,
        "--color-blue-700": accent_scale(night_accent)[700],
        "--color-indigo-700": accent_scale(night_accent)[700],
        "--bg": ground,
        "--surface": surface,
        "--ink": night(0.96, 0.01),
        "--muted": night(0.79, 0.03),
        "--line": edge,
        "--edge": night(0.63, 0.04),
        "--pale": raised,
        "--sky": night(0.25),
        "--sky-text": night(0.84, 0.03),
        "--blue": night_accent,
        "--blue-dark": accent_scale(night_accent)[700],
        "--link": glow,
        "--focus": glow,
        "--strip": night(0.96, 0.01),
        "--on-strip": gray[900],
        "--strip-link": blue[700],
    }
    return light, dark
