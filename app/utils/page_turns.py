"""Pages a person turned by hand.

The stored original is never changed. ``FileRecord.page_turns`` holds one clockwise angle per page, relative to that
original, and every processing run applies it to its own working copy. While it is set, the automatic orientation
stays off for the document, so that it cannot undo what the person chose.
"""

from __future__ import annotations

import json
import logging
import os
import subprocess
import tempfile
import threading
from collections.abc import Iterable
from concurrent.futures import ThreadPoolExecutor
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


def stored_turns(record: Any) -> list[int] | None:
    """Return the angles chosen for *record*, or ``None`` while nobody turned a page."""
    raw = getattr(record, "page_turns", None)
    if not isinstance(raw, str):
        return None
    try:
        turns = json.loads(raw)
    except ValueError:
        return None
    if not isinstance(turns, list) or any(turn not in _ANGLES for turn in turns):
        return None
    return turns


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


def apply_turns(path: str, turns: list[int], groups: Iterable[Iterable[int]] = ()) -> bool:
    """Turn the pages of the working copy *path*. The file is replaced only once it is complete.

    Text that a scanner read from a page lying on its side is of no use, so a turned page loses its invisible text
    layer. Returns ``True`` when that happened and the text must be recognized again.

    *groups* are pages (0-based) that become a document of their own. When one of them loses its text, the others do as
    well: a document with text on some of its pages would not be read again.
    """
    dropped: set[int] = set()
    with tempfile.TemporaryDirectory(dir=os.path.dirname(path)) as directory:
        turned = os.path.join(directory, "turned.pdf")
        with pikepdf.open(path) as pdf:
            if len(pdf.pages) != len(turns):
                raise PageTurnError("pages_changed")
            for index, angle in enumerate(turns):
                if angle:
                    pdf.pages[index].rotate(angle, relative=True)
                    if _drop_text(pdf, pdf.pages[index]):
                        dropped.add(index)
            for group in ({*pages} for pages in groups):
                if group & dropped:
                    for index in sorted(group - dropped):
                        _drop_text(pdf, pdf.pages[index])
            pdf.save(turned)
        os.replace(turned, path)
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


def turns_after(source: str, shown: str, clicks: dict[int, int], stored: list[int] | None) -> list[int]:
    """Return the angle of every page relative to the original once the person's *clicks* are added.

    The person turns what is on the screen. That page may already stand differently than in the original, because the
    automatic orientation turned it. So both files are compared page by page first.

    Args:
        source: The original that processing starts from: a PDF, a picture or another format.
        shown: The PDF whose pages the person saw.
        clicks: Clockwise angle by page number, starting at 1.
        stored: The angles of an earlier turn.
    """
    pages = count_pages(shown)
    if pages > MAX_PAGES:
        raise PageTurnError("too_many_pages")
    if any(not 1 <= page <= pages for page in clicks):
        raise PageTurnError("pages_changed")
    known = stored if stored is not None and len(stored) == pages else [0] * pages
    with open(source, "rb") as stream:
        is_pdf = b"%PDF-" in stream.read(1024)
    # How a converter places a camera picture is not certain. Once its pages were turned by hand nothing else turns
    # them, so the stored angles are the better answer there.
    comparable = is_pdf or (stored is None and Path(source).suffix.lower() in _IMAGE_SUFFIXES)
    present = known
    if source != shown and comparable:
        if is_pdf and count_pages(source) != pages:
            raise PageTurnError("pages_changed")
        with _render_slot, ThreadPoolExecutor(max_workers=2) as pool:
            before = pool.submit(_pdf_pictures, source, pages) if is_pdf else pool.submit(_image_pictures, source)
            after = pool.submit(_pdf_pictures, shown, pages)
            originals, pictures = before.result(), after.result()
        if len(originals) != pages or len(pictures) != pages:
            raise PageTurnError("pages_changed")
        present = [_present_turn(*pair) for pair in zip(originals, pictures, known, strict=True)]
    elif source == shown:
        present = [0] * pages
    return [(angle + clicks.get(number, 0)) % 360 for number, angle in enumerate(present, start=1)]
