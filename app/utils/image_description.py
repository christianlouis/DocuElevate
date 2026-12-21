"""Describe picture-only documents (photos, drawings) with a vision model when OCR finds no usable text.

A PDF of photos, for example pictures of a burst pipe, gives OCR nothing to read. Metadata extraction then
only sees noise and files the document as "unreadable". This module renders a few pages as small JPEGs and
asks the configured AI model what it sees. The answer is fed to metadata extraction in place of the noise.
"""

from __future__ import annotations

import base64
import io
import json
import logging
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from app.config import settings
from app.utils.metadata_prompt import extract_json_from_text
from app.utils.text_quality import assess_text

logger = logging.getLogger(__name__)

# Words of three or more letters. Fewer than this many means OCR found nothing worth reading.
_WORD_RE = re.compile(r"[^\W\d_]{3,}")
MIN_READABLE_WORDS = 15
# Long side of each rendered page, in pixels. Enough to recognise what a photo shows, cheap to send.
MAX_IMAGE_SIDE = 1024
JPEG_QUALITY = 70
RENDER_DPI = 72
RENDER_TIMEOUT_SECONDS = 60
MAX_DESCRIPTION_CHARS = 2000
MAX_VISIBLE_TEXT_CHARS = 1000

IMAGE_DESCRIPTION_SYSTEM_PROMPT = (
    "You look at pages of a document that OCR could not read. Decide whether the pages are pictures "
    "(photos, drawings, diagrams, screenshots) or a text document that was scanned badly. Describe what "
    "the pages show in a few factual sentences: objects, places, damage, people's roles (never guess names "
    "or identities of people), and anything that hints at the purpose, such as an insurance claim or a "
    "product. Copy short legible text you can see (signs, labels, dates) into visible_text. Answer in the "
    "language chosen by the rule in the user message. Reply with one JSON object only."
)


@dataclass(frozen=True)
class ImageDescription:
    """What the vision model saw on the rendered pages."""

    is_picture: bool
    kind: str
    description: str
    visible_text: str
    pages: list[int]

    def as_metadata(self) -> dict[str, Any]:
        """Return the stored form under ``ai_metadata['image_description']``."""
        return {
            "is_picture": self.is_picture,
            "kind": self.kind,
            "description": self.description,
            "visible_text": self.visible_text,
            "pages": self.pages,
        }

    def as_metadata_input(self, original_name: str | None, ocr_text: str) -> str:
        """Return the text that metadata extraction reads instead of the OCR noise."""
        lines = ["[Description of the document's pictures, written by an AI model because OCR found no text]"]
        if original_name:
            lines.append(f"Original file name: {original_name}")
        lines.append(f"Kind: {self.kind}")
        lines.append(self.description)
        if self.visible_text:
            lines.append(f"Legible text in the pictures: {self.visible_text}")
        leftover = " ".join(_WORD_RE.findall(ocr_text))
        if leftover:
            lines.append(f"[OCR fragments, mostly noise] {leftover[:500]}")
        return "\n".join(lines)


def needs_image_description(text: str | None) -> bool:
    """Return True when the OCR text holds too few real words to classify the document."""
    text = text or ""
    if len(_WORD_RE.findall(text)) < MIN_READABLE_WORDS:
        return True
    return not assess_text(text).usable


def resolve_document_path(filename: str, record_paths: list[str | None]) -> Path | None:
    """Find the working PDF inside the work directory without following links out of it."""
    root = Path(settings.workdir).resolve()
    candidates: list[Path] = []
    name = Path(filename)
    candidates.append(name if name.is_absolute() else root / "tmp" / name)
    candidates += [Path(path) for path in record_paths if path]
    for candidate in candidates:
        if candidate.is_symlink():
            continue
        resolved = candidate.resolve()
        if resolved.is_relative_to(root) and resolved.is_file() and resolved.suffix.lower() == ".pdf":
            return resolved
    return None


def pick_pages(page_count: int, limit: int) -> list[int]:
    """Return up to ``limit`` page numbers (1-based), spread evenly from first to last page."""
    if page_count <= 0 or limit <= 0:
        return []
    if page_count <= limit:
        return list(range(1, page_count + 1))
    if limit == 1:
        return [1]
    step = (page_count - 1) / (limit - 1)
    return sorted({1 + round(index * step) for index in range(limit)})


def _page_count(path: Path) -> int:
    from pypdf import PdfReader

    return len(PdfReader(str(path)).pages)


def render_pages(path: Path, pages: list[int]) -> list[str]:
    """Render the given pages as base64 JPEG data URLs, long side at most ``MAX_IMAGE_SIDE`` pixels."""
    from pdf2image import convert_from_path

    images: list[str] = []
    for page in pages:
        (image,) = convert_from_path(
            str(path), dpi=RENDER_DPI, first_page=page, last_page=page, timeout=RENDER_TIMEOUT_SECONDS
        )
        with image:
            rgb = image.convert("RGB")
            rgb.thumbnail((MAX_IMAGE_SIDE, MAX_IMAGE_SIDE))
            buffer = io.BytesIO()
            rgb.save(buffer, format="JPEG", quality=JPEG_QUALITY)
        images.append("data:image/jpeg;base64," + base64.b64encode(buffer.getvalue()).decode("ascii"))
    return images


def build_messages(images: list[str], original_name: str | None, language: str) -> list[dict[str, Any]]:
    """Return one chat request with the pictures attached as ``image_url`` parts."""
    instruction = (
        "Write the description in the language of the legible text in the pictures; "
        f"if there is none, in the language of the file name; if that shows none either, in {language}.\n"
        f"Original file name (may hint at the content): {original_name or 'unknown'}\n"
        "Return JSON with these keys: "
        '"is_picture" (true if the pages are mainly pictures, false if they are a text document), '
        '"kind" (one of: photo, drawing, diagram, screenshot, scanned_text, blank, other), '
        '"description" (2-5 sentences), "visible_text" (short legible text, or empty string).'
    )
    content: list[dict[str, Any]] = [{"type": "text", "text": instruction}]
    content += [{"type": "image_url", "image_url": {"url": url, "detail": "low"}} for url in images]
    return [
        {"role": "system", "content": IMAGE_DESCRIPTION_SYSTEM_PROMPT},
        {"role": "user", "content": content},
    ]


def parse_description(content: str | None, pages: list[int]) -> ImageDescription | None:
    """Parse the model answer; return None when it is not a usable JSON object."""
    raw = extract_json_from_text(content or "")
    if not raw:
        return None
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        return None
    if not isinstance(data, dict):
        return None
    description = str(data.get("description") or "").strip()
    if not description:
        return None
    kind = str(data.get("kind") or "other").strip().lower()[:30] or "other"
    return ImageDescription(
        is_picture=bool(data.get("is_picture")),
        kind=kind,
        description=description[:MAX_DESCRIPTION_CHARS],
        visible_text=str(data.get("visible_text") or "").strip()[:MAX_VISIBLE_TEXT_CHARS],
        pages=pages,
    )


def describe_document(
    path: Path,
    provider: Any,
    model: str,
    *,
    original_name: str | None = None,
    max_pages: int | None = None,
    language: str | None = None,
) -> ImageDescription | None:
    """Render a few pages and ask the vision model what they show.

    Returns None when the pages cannot be rendered or the model gives no usable answer. Provider
    errors are raised so the caller decides whether to retry.
    """
    limit = max_pages if max_pages is not None else settings.image_description_max_pages
    try:
        pages = pick_pages(_page_count(path), limit)
        images = render_pages(path, pages)
    except Exception as exc:
        logger.warning("Could not render pages for image description (%s)", type(exc).__name__)
        return None
    if not images:
        return None
    messages = build_messages(images, original_name, language or "English")
    content = provider.chat_completion(messages=messages, model=model, temperature=0)
    return parse_description(content, pages)
