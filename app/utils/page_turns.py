"""Pages a person turned, mirrored, cropped, put in another order or left out.

The stored original is never changed. ``FileRecord.page_turns`` says how the pages must stand, relative to that
original, and every processing run applies it to its own working copy. So changes never add up on an edited copy.
While it is set, the automatic orientation stays off for the document, so that it cannot undo what the person chose.

When pages were only turned, it is a JSON list with one clockwise angle per page. Otherwise it is an object with every
page that stays, in the order chosen (:meth:`PageEdits.to_data`).
"""

from __future__ import annotations

import io
import json
import logging
import os
import subprocess
import tempfile
import threading
from collections.abc import Iterable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

import pikepdf
from PIL import Image, ImageChops, ImageOps, ImageSequence, ImageStat

logger = logging.getLogger(__name__)

#: Pages of one document that can be turned by hand. Every page is rendered twice to find its present position.
MAX_PAGES = 100
_ANGLES = (0, 90, 180, 270)
_SIZE = 48
_RENDER_SECONDS = 50
_IMAGE_SUFFIXES = frozenset({".jpg", ".jpeg", ".png", ".gif", ".bmp", ".tiff", ".tif", ".webp"})
# Rendering is heavy for the API: one document at a time per process.
_render_slot = threading.BoundedSemaphore(1)


class PageTurnError(ValueError):
    """The pages cannot be turned. ``reason`` is the last part of the translation key."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


Crop = tuple[float, float, float, float]
#: The smallest part of the width and height that a crop leaves.
MIN_CROP = 0.1


def _usable_crop(crop: Any) -> Crop | None:
    """Return *crop* as left, top, right and bottom, or raise ValueError. The whole page is no crop."""
    if crop is None:
        return None
    left, top, right, bottom = (round(float(value), 4) for value in crop)
    if not (0 <= left and right <= 1 and 0 <= top and bottom <= 1):  # also refuses NaN
        raise ValueError("outside the page")
    if right - left < MIN_CROP - 1e-6 or bottom - top < MIN_CROP - 1e-6:
        raise ValueError("too small")
    return None if (left, top, right, bottom) == (0, 0, 1, 1) else (left, top, right, bottom)


@dataclass(frozen=True)
class PageEdit:
    """How one page of the original stands: first cropped, then mirrored left to right, then turned.

    Attributes:
        page: Its number in the original, from 1.
        turn: Clockwise angle.
        crop: The part that stays visible, as parts of the width and height of the page as the original shows it.
    """

    page: int
    turn: int = 0
    mirror: bool = False
    crop: Crop | None = None

    def to_data(self) -> dict[str, Any]:
        """Return what differs from the original, with the page number."""
        data: dict[str, Any] = {"page": self.page}
        if self.turn:
            data["turn"] = self.turn
        if self.mirror:
            data["mirror"] = True
        if self.crop:
            data["crop"] = list(self.crop)
        return data


@dataclass(frozen=True)
class PageEdits:
    """All pages that stay, in their order, out of the *total* pages of the original."""

    total: int
    pages: tuple[PageEdit, ...]
    as_scanned: bool = False

    @classmethod
    def turned(cls, turns: Iterable[int]) -> PageEdits:
        """Every page in its place, turned by the given angles."""
        pages = tuple(PageEdit(number, turn) for number, turn in enumerate(turns, start=1))
        return cls(len(pages), pages)

    @classmethod
    def from_data(cls, data: Any) -> PageEdits:
        """Read what :meth:`to_data` wrote. Raises ValueError when it is anything else."""
        try:
            if isinstance(data, list):
                edits = cls.turned(data)
            else:
                pages = tuple(
                    PageEdit(
                        int(page["page"]),
                        page.get("turn", 0),
                        page.get("mirror") is True,
                        _usable_crop(page.get("crop")),
                    )
                    for page in data["pages"]
                )
                edits = cls(int(data["total"]), pages, data.get("as_scanned") is True)
        except (AttributeError, KeyError, TypeError) as error:
            raise ValueError("not a list of pages") from error
        numbers = [page.page for page in edits.pages]
        if not isinstance(data, list) and not numbers:
            raise ValueError("no page left")
        if len(set(numbers)) != len(numbers) or any(not 1 <= number <= edits.total for number in numbers):
            raise ValueError("unknown page")
        if any(page.turn not in _ANGLES for page in edits.pages):
            raise ValueError("unknown angle")
        return edits

    @property
    def in_place(self) -> bool:
        """Whether every page is there and in its old place."""
        return [page.page for page in self.pages] == list(range(1, self.total + 1))

    @property
    def only_turned(self) -> bool:
        """Whether the angles say everything."""
        return self.in_place and not self.as_scanned and not any(page.mirror or page.crop for page in self.pages)

    @property
    def turns(self) -> list[int]:
        """The angle of every page that stays."""
        return [page.turn for page in self.pages]

    def to_data(self) -> list[int] | dict[str, Any]:
        """Return the JSON for the database, the history and the time stamp."""
        if self.only_turned:
            return self.turns
        data: dict[str, Any] = {"total": self.total, "pages": [page.to_data() for page in self.pages]}
        return data | {"as_scanned": True} if self.as_scanned else data

    def clicked(self, clicks: dict[int, int]) -> PageEdits:
        """Add clockwise angles by the present place of the page, from 1."""
        pages = tuple(
            replace(page, turn=(page.turn + clicks.get(place, 0)) % 360)
            for place, page in enumerate(self.pages, start=1)
        )
        return replace(self, pages=pages)


def stored_edits(record: Any) -> PageEdits | None:
    """Return what a person chose for the pages of *record*, or ``None`` while nobody did."""
    raw = getattr(record, "page_turns", None)
    if not isinstance(raw, str):
        return None
    try:
        return PageEdits.from_data(json.loads(raw))
    except ValueError:
        return None


def count_pages(path: str) -> int:
    """Return the number of pages, or say why this PDF cannot be turned."""
    try:
        with pikepdf.open(path) as pdf:
            return len(pdf.pages)
    except pikepdf.PasswordError:
        raise PageTurnError("password") from None
    except Exception:
        raise PageTurnError("unreadable") from None


def _drop_hidden_text(pdf: pikepdf.Pdf, content: Any, mode: int, *, depth: int = 0) -> bool:
    """Remove the invisible text that a scanner or OCR put over the picture in a page or form *content*."""
    if depth > 5:
        return False
    resources = content.resources if isinstance(content, pikepdf.Page) else content.get("/Resources", None)
    forms = resources.get("/XObject", None) if resources is not None else None
    kept: list[Any] = []
    saved: list[int] = []
    dropped = False
    for instruction in pikepdf.parse_content_stream(content):
        operator = str(instruction.operator)
        if operator == "q":
            saved.append(mode)
        elif operator == "Q" and saved:
            mode = saved.pop()
        elif operator == "Tr":
            mode = int(instruction.operands[0])
        elif operator == "Do" and forms is not None:
            form = forms.get(str(instruction.operands[0]), None)
            if form is not None and form.get("/Subtype", None) == "/Form":
                dropped |= _drop_hidden_text(pdf, form, mode, depth=depth + 1)
        elif mode == 3 and operator in ("Tj", "TJ", "'", '"'):
            dropped = True
            if operator in ("'", '"'):  # these two also start a new line
                kept.append(pikepdf.ContentStreamInstruction([], pikepdf.Operator("T*")))
            continue
        kept.append(instruction)
    if dropped:
        data = pikepdf.unparse_content_stream(kept)
        if isinstance(content, pikepdf.Page):
            content.obj.Contents = pdf.make_stream(data)
        else:
            content.write(data)
    return dropped


def _drop_text(pdf: pikepdf.Pdf, page: pikepdf.Page) -> bool:
    try:
        return _drop_hidden_text(pdf, page, 0)
    except (pikepdf.PdfError, AttributeError, IndexError, TypeError, ValueError):
        logger.info("Kept the text layer of a turned page: its content cannot be read")
        return False


def _crop_page(page: pikepdf.Page, crop: Crop) -> None:
    """Show only a part of *page*. The rest stays in the file."""
    # The page may be shown turned, while its boxes count without that.
    for _ in range(int(page.obj.get("/Rotate", 0)) % 360 // 90):
        left, top, right, bottom = crop
        crop = (top, 1 - right, bottom, 1 - left)
    left, top, right, bottom = crop
    x0, y0, x1, y1 = (float(value) for value in page.mediabox)
    box = [x0 + (x1 - x0) * left, y1 - (y1 - y0) * bottom, x0 + (x1 - x0) * right, y1 - (y1 - y0) * top]
    # Like the automatic crop: some programs only look at one of the two.
    page.mediabox = pikepdf.Array(box)
    page.cropbox = pikepdf.Array(box)


def _mirror_page(page: pikepdf.Page) -> None:
    """Swap left and right. Only the coordinates change, the pictures stay as they are."""
    x0, y0, x1, y1 = (float(value) for value in page.mediabox)
    if int(page.obj.get("/Rotate", 0)) % 180:
        matrix = pikepdf.Matrix(1, 0, 0, -1, 0, y0 + y1)
    else:
        matrix = pikepdf.Matrix(-1, 0, 0, 1, x0 + x1, 0)
    page.contents_add(b"q %s cm\n" % matrix.encode(), prepend=True)
    page.contents_add(b"\nQ")


def apply_edits(path: str, edits: PageEdits, groups: Iterable[Iterable[int]] = ()) -> bool:
    """Make the pages of the working copy *path* stand as chosen. The file is replaced only once it is complete.

    Text that a scanner read from a page lying on its side is of no use, so a turned or mirrored page loses its
    invisible text layer. Returns ``True`` when that happened and the text must be recognized again.

    *groups* are pages (0-based, in the new order) that become a document of their own. When one of them loses its
    text, the others do as well: a document with text on some of its pages would not be read again.
    """
    dropped: set[int] = set()
    with tempfile.TemporaryDirectory(dir=os.path.dirname(path)) as directory:
        edited = os.path.join(directory, "edited.pdf")
        with pikepdf.open(path) as pdf:
            if len(pdf.pages) != edits.total:
                raise PageTurnError("pages_changed")
            received = list(pdf.pages)
            chosen = [received[edit.page - 1] for edit in edits.pages]
            for index, (edit, page) in enumerate(zip(edits.pages, chosen, strict=True)):
                if edit.crop:
                    _crop_page(page, edit.crop)
                if edit.mirror:
                    _mirror_page(page)
                if edit.turn:
                    page.rotate(edit.turn, relative=True)
                if (edit.turn or edit.mirror) and _drop_text(pdf, page):
                    dropped.add(index)
            for group in ({*pages} for pages in groups):
                if group & dropped:
                    for index in sorted(group - dropped):
                        _drop_text(pdf, chosen[index])
            if not edits.in_place:
                del pdf.pages[:]
                pdf.pages.extend(chosen)
            pdf.save(edited)
        os.replace(edited, path)
    return bool(dropped)


def _pdf_pictures(path: str, pages: int) -> list[Image.Image]:
    with tempfile.TemporaryDirectory(prefix="page-turns-") as directory:
        command = ["pdftoppm", "-gray", "-scale-to", str(_SIZE * 2), "-l", str(pages), path, f"{directory}/page"]
        try:
            subprocess.run(command, check=True, capture_output=True, timeout=_RENDER_SECONDS)  # noqa: S603
        except subprocess.TimeoutExpired:
            raise PageTurnError("too_large") from None
        except (OSError, subprocess.SubprocessError):
            raise PageTurnError("unreadable") from None
        pictures = []
        for name in sorted(Path(directory).iterdir()):  # pdftoppm pads the page numbers
            with Image.open(name) as picture:
                pictures.append(picture.convert("L"))
    return pictures


def _image_pictures(path: str) -> list[Image.Image]:
    pictures = []
    try:
        with Image.open(path) as image:
            for frame in ImageSequence.Iterator(image):
                # The conversion to PDF applies the camera orientation as well.
                picture = ImageOps.exif_transpose(frame).convert("L")
                picture.thumbnail((_SIZE * 2, _SIZE * 2))
                pictures.append(picture)
    except (OSError, ValueError, SyntaxError, Image.DecompressionBombError):
        raise PageTurnError("unreadable") from None
    return pictures


def _is_tall(picture: Image.Image) -> bool | None:
    """Tell portrait from landscape, or ``None`` for a page that is nearly square."""
    ratio = picture.height / picture.width
    return None if 0.9 < ratio < 1.1 else ratio > 1


def _present_turn(original: Image.Image, shown: Image.Image, expected: int) -> int:
    """Return the clockwise angle that leads from the page in the original to the page as it is shown."""
    was, now = _is_tall(original), _is_tall(shown)
    angles = _ANGLES if was is None or now is None else (0, 180) if was == now else (90, 270)
    target = ImageOps.autocontrast(shown.resize((_SIZE, _SIZE)))
    source = ImageOps.autocontrast(original.resize((_SIZE, _SIZE)))
    # Pillow turns counter-clockwise.
    distance = {a: ImageStat.Stat(ImageChops.difference(source.rotate(-a), target)).mean[0] for a in angles}
    best = min(angles, key=distance.__getitem__)
    # An empty page looks the same either way: keep what is known about it.
    return expected if expected in distance and distance[expected] <= distance[best] * 1.02 else best


def _looks_empty(picture: Image.Image) -> bool:
    """Tell whether nothing on a small picture stands out from the paper. A doubtful page is not empty."""
    width, height = picture.size
    inner = picture.crop((width // 16, height // 16, width - width // 16, height - height // 16))
    darkest, _ = inner.getextrema()
    return bool(darkest >= ImageStat.Stat(inner).median[0] - 20)


@dataclass(frozen=True)
class PagesNow:
    """The pages of a document for the window in which a person changes them.

    Attributes:
        full: The pages of the original can be shown, so every change is possible. Otherwise they can only be turned.
        can_crop: Where a converter places a picture on the page is not certain, so only PDFs can be cropped.
        empty: Pages of the original that look empty.
    """

    edits: PageEdits
    full: bool
    can_crop: bool = False
    empty: tuple[int, ...] = ()


def source_is_pdf(path: str) -> bool:
    """Tell from its content whether the original is a PDF."""
    with open(path, "rb") as stream:
        return b"%PDF-" in stream.read(1024)


def pages_now(source: str, shown: str, stored: PageEdits | None, *, find_empty: bool = True) -> PagesNow:
    """Find out how the pages stand at present, relative to the original.

    A page may already stand differently than in the original, because the automatic orientation turned it. So both
    files are compared page by page first.

    Args:
        source: The original that processing starts from: a PDF, a picture or another format.
        shown: The PDF that the person sees.
        stored: What a person chose earlier.
        find_empty: Look for pages that seem empty as well.
    """
    pages = count_pages(shown)
    if pages > MAX_PAGES or (stored is not None and stored.total > MAX_PAGES):
        raise PageTurnError("too_many_pages")
    is_pdf = source_is_pdf(source)
    is_picture = Path(source).suffix.lower() in _IMAGE_SUFFIXES
    if source == shown:
        known = PageEdits.turned([0] * pages)
    elif stored is not None and (not stored.only_turned or stored.total == pages):
        known = stored
    else:
        known = PageEdits.turned([0] * pages)
    if not is_pdf and not is_picture:
        return PagesNow(known, full=False)
    total = known.total
    if is_pdf and count_pages(source) != total:
        raise PageTurnError("pages_changed")
    # How a converter places a camera picture is not certain. Once its pages were turned by hand nothing else turns
    # them, so the stored angles are the better answer there. The same holds once pages were moved or mirrored.
    compare = source != shown and known.only_turned and (is_pdf or stored is None)
    if is_pdf and not compare and not find_empty:
        return PagesNow(known, full=True, can_crop=True)
    with _render_slot, ThreadPoolExecutor(max_workers=2) as pool:
        before = pool.submit(_pdf_pictures, source, total) if is_pdf else pool.submit(_image_pictures, source)
        after = pool.submit(_pdf_pictures, shown, pages) if compare else None
        try:
            originals, pictures = before.result(), after.result() if after else None
        except PageTurnError:
            if compare or not is_pdf:
                raise
            # The angles are known; only the hint at empty pages is missing.
            return PagesNow(known, full=True, can_crop=True)
    if len(originals) != total or (pictures is not None and len(pictures) != pages):
        raise PageTurnError("pages_changed")
    if pictures is not None:
        known = PageEdits.turned(_present_turn(*pair) for pair in zip(originals, pictures, known.turns, strict=True))
    empty = tuple(number for number, picture in enumerate(originals, start=1) if _looks_empty(picture))
    return PagesNow(known, full=True, can_crop=is_pdf, empty=empty)


def original_pages(source: str, shown: str, stored: PageEdits | None) -> tuple[int, bool]:
    """Return how many pages the original has and whether they can be cropped.

    Raises:
        PageTurnError: The pages can only be turned, or not even that.
    """
    if is_pdf := source_is_pdf(source):
        total = count_pages(source)
    elif Path(source).suffix.lower() in _IMAGE_SUFFIXES:
        total = stored.total if stored is not None else count_pages(shown)
    else:
        raise PageTurnError("pages_changed")
    if total > MAX_PAGES:
        raise PageTurnError("too_many_pages")
    return total, is_pdf


def edits_after(source: str, shown: str, clicks: dict[int, int], stored: PageEdits | None) -> PageEdits:
    """Return how the pages stand once the person's *clicks* are added.

    *clicks* are clockwise angles by page number, starting at 1, relative to the pages of *shown*.
    """
    now = pages_now(source, shown, stored, find_empty=False).edits
    if any(not 1 <= page <= len(now.pages) for page in clicks):
        raise PageTurnError("pages_changed")
    return now.clicked(clicks)


def picture_page(path: str, page: int, width: int) -> bytes | None:
    """Return page *page* of the picture file *path* as a PNG, the way it goes into the PDF, or ``None``."""
    try:
        with Image.open(path) as image:
            image.seek(page - 1)
            picture = ImageOps.exif_transpose(image).convert("RGB")
            picture.thumbnail((width, width * 3))
            data = io.BytesIO()
            picture.save(data, format="PNG")
            return data.getvalue()
    except (OSError, ValueError, SyntaxError, Image.DecompressionBombError):
        return None
