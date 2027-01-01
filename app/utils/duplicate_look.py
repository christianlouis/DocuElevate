"""How the pages of a document look: whether two look the same, and which of two scans is the better one.

Only Pillow and poppler are needed. Everything here is measured on the files alone, no AI sees them. A file that cannot
be drawn simply has no look (``None``), and the comparison goes by the text.
"""

from __future__ import annotations

import logging
import math
import operator
import re
import subprocess
import tempfile
from collections.abc import Sequence
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

from PIL import Image, ImageChops, ImageFilter, ImageOps

logger = logging.getLogger(__name__)

#: So many pages are drawn. The first ones say enough about a scan.
MAX_PAGES = 4
_DPI = 150
#: No page is drawn larger than this, whatever size the file claims.
_MAX_SIDE = 2600
_TIMEOUT = 40
_SMALL = (45, 64)
_COARSE = (9, 13)
_SHIFT = 3
#: An image that covers so much of a page is the scan of it.
_COVERS = 0.6
#: A page that is nearly empty looks like every other empty page.
_MIN_INK = 0.004
#: A picture with fewer pixels on its longer side is an icon or a logo from a mail.
_ICON = 500
#: Fields of 5 x 8 pixels in which something has to be seen before a page can be told from others by its look alone.
_TELLING_FIELDS = 0.5
_TELLING_INK = 0.2
_PICTURES = {".png", ".jpg", ".jpeg", ".tif", ".tiff", ".webp", ".bmp"}

BETTER_NEW = "new"
BETTER_OLD = "old"
EQUAL = "equal"
#: With a smaller difference than this two scans are equally good.
_CLEAR = 6


@dataclass(frozen=True)
class Page:
    """One page, drawn small and measured."""

    small: bytes
    ink: float
    sharpness: float
    contrast: float
    evenness: float


@dataclass(frozen=True)
class Look:
    """The pages of a document. ``dpi`` is ``None`` for a digital document, which has no scan in it."""

    pages: tuple[Page, ...]
    dpi: int | None
    page_count: int


@dataclass(frozen=True)
class Quality:
    """How good a version is, 0 to 100, and the measurements behind it."""

    score: int
    digital: bool
    dpi: int | None
    sharpness: int
    contrast: int
    evenness: int
    pages: int


@dataclass(frozen=True)
class Verdict:
    """Which version is the better one. ``reasons`` are keys of texts, the strongest first."""

    better: str
    reasons: tuple[str, ...] = ()


def _run(*command: str) -> str | None:
    try:
        done = subprocess.run(list(command), capture_output=True, timeout=_TIMEOUT, check=True)  # noqa: S603
    except (OSError, subprocess.SubprocessError) as error:
        logger.info("Could not draw a document for the duplicate check (%s)", type(error).__name__)
        return None
    return done.stdout.decode("utf-8", "replace")


def _page_count(path: str) -> int:
    found = re.search(r"^Pages:\s+(\d+)", _run("pdfinfo", path) or "", re.MULTILINE)
    return int(found.group(1)) if found else 0


def _scan_dpi(path: str, sizes: Sequence[tuple[float, float]]) -> int | None:
    """Return the resolution of the scanned pages, or ``None`` if they are not scans. *sizes* are in inches."""
    best: dict[int, int] = {}
    for line in (_run("pdfimages", "-list", "-l", str(len(sizes)), path) or "").splitlines()[2:]:
        cells = line.split()
        try:
            page, width, height = int(cells[0]), int(cells[3]), int(cells[4])
            across, down = int(cells[-4]), int(cells[-3])
        except (IndexError, ValueError):
            continue
        if not (across and down and 1 <= page <= len(sizes)):
            continue
        wide, high = sizes[page - 1]
        if (width / across) * (height / down) >= _COVERS * wide * high:
            best[page] = max(best.get(page, 0), min(across, down))
    # One scanned page among digital ones is an enclosure, not a scan of the letter.
    return min(best.values()) if len(best) * 2 > len(sizes) else None


def _measure(image: Image.Image) -> Page:
    gray = image.convert("L")
    tiles = ImageOps.contain(gray, (480, 480), Image.Resampling.BILINEAR)
    paper = _paper_levels(tiles)
    middle = sorted(paper)[len(paper) // 2]
    histogram = gray.histogram()
    dark = _level(histogram, 0.01)
    span = max(1, middle - dark)
    edges = ImageChops.difference(gray, gray.filter(ImageFilter.GaussianBlur(1.2)))
    low, high = sorted(paper)[len(paper) // 10], sorted(paper)[-1 - len(paper) // 10]
    return Page(
        small=_small(gray),
        ink=sum(histogram[: max(1, middle - span // 2)]) / max(1, sum(histogram)),
        sharpness=_level(edges.histogram(), 0.99) / span,
        contrast=span / 255,
        evenness=1 - (high - low) / 255,
    )


def _level(histogram: Sequence[int], share: float) -> int:
    """Return the brightness below which *share* of all pixels lie."""
    wanted, seen = sum(histogram) * share, 0
    for level, count in enumerate(histogram):
        seen += count
        if seen >= wanted:
            return level
    return 255


def _paper_levels(image: Image.Image) -> list[int]:
    """Return how bright the paper is in each of 6 x 8 fields."""
    wide, high = image.size
    return [
        _level(
            image.crop(
                (x * wide // 6, y * high // 8, max(x * wide // 6 + 1, (x + 1) * wide // 6), (y + 1) * high // 8 or 1)
            ).histogram(),
            0.85,
        )
        for y in range(8)
        for x in range(6)
    ]


def _small(gray: Image.Image) -> bytes:
    """Return the page upright, small, blurred and with the paper evened out: 255 is ink, 0 is paper."""
    if gray.width > gray.height:
        gray = gray.transpose(Image.Transpose.ROTATE_90)
    page = gray.resize((_SMALL[0] * 4, _SMALL[1] * 4), Image.Resampling.BOX)
    paper = page.filter(ImageFilter.MaxFilter(9)).filter(ImageFilter.GaussianBlur(8))
    ink = ImageChops.subtract(paper, page)
    small = ink.filter(ImageFilter.GaussianBlur(3)).resize(_SMALL, Image.Resampling.BOX)
    return ImageOps.autocontrast(small).tobytes()


def read_look(path: str | None, max_pages: int = MAX_PAGES) -> Look | None:
    """Draw the first pages of a PDF or a picture and measure them."""
    if not path or not Path(path).is_file():
        return None
    try:
        if Path(path).suffix.lower() in _PICTURES:
            with Image.open(path) as picture:
                picture.draft("L", (_MAX_SIDE, _MAX_SIDE))
                # A picture does not say how large the paper is; a letter is A4.
                dpi = round(max(picture.size) / 11.7)
                upright = ImageOps.exif_transpose(picture)
                page = _measure(ImageOps.contain(upright, (1754, 1754)))
                return Look((page,), dpi, getattr(picture, "n_frames", 1))
        return _read_pdf(path, max_pages)
    except (OSError, ValueError, Image.DecompressionBombError) as error:
        logger.info("Could not measure a document for the duplicate check (%s)", type(error).__name__)
        return None


def _read_pdf(path: str, max_pages: int) -> Look | None:
    with open(path, "rb") as stream:
        if b"%PDF" not in stream.read(1024):
            return None
    sizes, pages = [], []
    with tempfile.TemporaryDirectory(prefix="look-") as directory:
        command = ("pdftoppm", "-gray", "-r", str(_DPI), "-l", str(max_pages), path, f"{directory}/page")
        found = _page_sizes(path, max_pages)
        if any(side * _DPI > _MAX_SIDE for size in found for side in size):
            command = ("pdftoppm", "-gray", "-scale-to", "1754", "-l", str(max_pages), path, f"{directory}/page")
        if _run(*command) is None:
            return None
        for name in sorted(Path(directory).iterdir()):  # pdftoppm pads the page numbers
            with Image.open(name) as image:
                pages.append(_measure(image))
                sizes.append((image.width / _DPI, image.height / _DPI))
    if not pages:
        return None
    return Look(tuple(pages), _scan_dpi(path, found[: len(pages)] or sizes), _page_count(path))


def _page_sizes(path: str, pages: int) -> list[tuple[float, float]]:
    """Return the sizes of the first pages in inches."""
    listed = _run("pdfinfo", "-l", str(pages), path) or ""
    return [
        (float(wide) / 72, float(high) / 72)
        for wide, high in re.findall(r"^Page\s+\d+ size:\s+([\d.]+) x ([\d.]+)", listed, re.MULTILINE)
    ]


# ---------------------------------------------------------------------------
# The same look
# ---------------------------------------------------------------------------


def _correlation(one: Sequence[int], two: Sequence[int]) -> float:
    count = len(one)
    mean_one, mean_two = sum(one) / count, sum(two) / count
    both = sum(map(operator.mul, one, two)) / count - mean_one * mean_two
    spread_one = sum(map(operator.mul, one, one)) / count - mean_one**2
    spread_two = sum(map(operator.mul, two, two)) / count - mean_two**2
    return both / math.sqrt(spread_one * spread_two) if spread_one > 0 and spread_two > 0 else 0.0


@lru_cache(maxsize=32)
def _turned(small: bytes) -> tuple[bytes, ...]:
    """Return the page as it is and upside down, each at a few sizes, because a photo has another margin."""
    image = Image.frombytes("L", _SMALL, small)
    wide, high = _SMALL
    variants = []
    for upright in (image, image.transpose(Image.Transpose.ROTATE_180)):
        for zoom in (1.0, 0.94, 1.06):
            x, y = wide * (1 - zoom) / 2, high * (1 - zoom) / 2
            box = (zoom, 0, x, 0, zoom, y)
            variants.append(upright.transform(_SMALL, Image.Transform.AFFINE, box, Image.Resampling.BILINEAR).tobytes())
    return tuple(variants)


def _inner(small: bytes, dx: int, dy: int) -> bytes:
    """Return the middle of the page, moved by a few pixels."""
    wide, high = _SMALL
    left, right = _SHIFT + dx, wide - _SHIFT + dx
    return b"".join(small[y * wide + left : y * wide + right] for y in range(_SHIFT + dy, high - _SHIFT + dy))


def _pages_alike(one: Page, two: Page) -> float:
    if min(one.ink, two.ink) < _MIN_INK:
        return 0.0
    still = _inner(one.small, 0, 0)
    best = 0.0
    for variant in _turned(two.small):
        found, dx, dy = max(
            (_correlation(still, _inner(variant, x, y)), x, y)
            for x in range(-_SHIFT, _SHIFT + 1, 2)
            for y in range(-_SHIFT, _SHIFT + 1, 2)
        )
        if found > best - 0.1:
            for x in range(max(-_SHIFT, dx - 1), min(_SHIFT, dx + 1) + 1):
                for y in range(max(-_SHIFT, dy - 1), min(_SHIFT, dy + 1) + 1):
                    found = max(found, _correlation(still, _inner(variant, x, y)))
        best = max(best, found)
    return best


def alike(new: Look, old: Look) -> float:
    """Say how much the pages of *new* look like pages of *old*, 0 to 1. A missing page counts as different."""
    scores = [max(_pages_alike(page, other) for other in old.pages) for page in new.pages if page.ink >= _MIN_INK]
    return sum(scores) / len(scores) if scores else 0.0


def telling(look: Look | None) -> bool:
    """Whether the first page shows enough to recognise it by its look alone.

    Icons, frames and a single line in the middle of a sheet look like many others. In an archive of 30,000 documents
    they made up nearly all pairs that looked the same and were not.
    """
    if look is None or not look.pages or look.pages[0].ink < _MIN_INK:
        return False
    if look.dpi is not None and look.dpi * 11.7 < _ICON:
        return False
    small, (wide, high) = look.pages[0].small, _SMALL
    fields = [
        b"".join(small[y * wide + left : y * wide + left + 5] for y in range(top, top + 8))
        for top in range(0, high, 8)
        for left in range(0, wide, 5)
    ]
    busy = sum(max(field) - min(field) > 50 for field in fields)
    return busy >= _TELLING_FIELDS * len(fields) and sum(one > 25 for one in small) >= _TELLING_INK * len(small)


def coarse(small: bytes) -> bytes:
    """Return a page so small that it is compared with thousands of others in a moment."""
    return Image.frombytes("L", _SMALL, small).resize(_COARSE, Image.Resampling.BOX).tobytes()


def coarsely_alike(one: bytes, others: Sequence[bytes]) -> list[float]:
    """Say how much a page looks like each of *others*, all from :func:`coarse`, upright or upside down."""
    # Turned by 180 degrees a picture has its pixels in reverse order.
    back = one[::-1]
    return [max(_correlation(one, other), _correlation(back, other)) for other in others]


def first_pages_alike(one: bytes, two: bytes) -> float:
    """Say how much two first pages look alike, 0 to 1, by what is stored of them."""
    return _pages_alike(*(Page(small, 1.0, 0.0, 0.0, 0.0) for small in (one, two)))


# ---------------------------------------------------------------------------
# The better version
# ---------------------------------------------------------------------------


def _part(value: float, low: float, high: float) -> float:
    return min(1.0, max(0.0, (value - low) / (high - low)))


def quality(look: Look) -> Quality:
    """Give a version marks. More than 300 dpi does not make a letter easier to read."""
    pages = [page for page in look.pages if page.ink >= _MIN_INK] or list(look.pages)
    sharp, contrast, even = (
        sum(getattr(page, key) for page in pages) / len(pages) for key in ("sharpness", "contrast", "evenness")
    )
    parts = {
        "sharpness": _part(sharp, 0.05, 0.35),
        "contrast": _part(contrast, 0.35, 0.9),
        "evenness": _part(even, 0.7, 0.98),
    }
    score = 100.0
    if look.dpi is not None:
        resolution = _part(look.dpi, 60, 300)
        score = 35 * resolution + 30 * parts["sharpness"] + 20 * parts["contrast"] + 10 * parts["evenness"]
    marks = {key: round(100 * value) for key, value in parts.items()}
    return Quality(round(score), look.dpi is None, look.dpi, pages=look.page_count, **marks)


def better(new: Quality | None, old: Quality | None, *, words: int, words_back: int) -> Verdict:
    """Say which version to keep.

    *words* is how much of the new text the old version has, *words_back* the other way round, both in percent. What
    is complete comes first, then a digital original, then the quality of the scan. A tie is for the old version,
    because it is filed already.
    """
    gap = words - words_back
    if new and old and new.pages != old.pages and abs(gap) >= 10:
        return Verdict(BETTER_NEW, ("pages",)) if gap < 0 else Verdict(BETTER_OLD, ("pages",))
    if abs(gap) >= 15:
        return Verdict(BETTER_NEW, ("text",)) if gap < 0 else Verdict(BETTER_OLD, ("text",))
    if new is None or old is None:
        return Verdict(EQUAL)
    if new.digital != old.digital:
        return Verdict(BETTER_NEW if new.digital else BETTER_OLD, ("digital",))
    if abs(new.score - old.score) < _CLEAR:
        return Verdict(EQUAL)
    winner, loser = (new, old) if new.score > old.score else (old, new)
    marks = {
        "resolution": 0.35 * (min(winner.dpi or 300, 300) - min(loser.dpi or 300, 300)) / 2.4,
        "sharpness": 0.3 * (winner.sharpness - loser.sharpness),
        "contrast": 0.2 * (winner.contrast - loser.contrast),
        "evenness": 0.1 * (winner.evenness - loser.evenness),
    }
    reasons = tuple(key for key, gain in sorted(marks.items(), key=lambda item: -item[1]) if gain >= 2)
    return Verdict(BETTER_NEW if winner is new else BETTER_OLD, reasons)
