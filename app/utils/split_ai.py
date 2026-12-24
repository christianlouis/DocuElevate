"""Page OCR and AI review for splitting multi-document scans (#1355, part 2).

The rule-based detector in :mod:`app.utils.document_boundaries` is cheap but
misses one-page forms without salutation or page numbering. When it finds more
than one document, or is unsure about a page, the whole stack goes to the AI
model, which decides the final boundaries. The rules are only the trigger.

Scans without a text layer are first read page by page with Tesseract, locally.
"""

from __future__ import annotations

import json
import logging
import os
import re
import subprocess  # noqa: S404 - fixed argument lists, no shell
import tempfile
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from app.config import DEFAULT_AI_MODEL, settings
from app.utils.document_boundaries import MAX_CHARS_PER_PAGE, MAX_PAGES
from app.utils.text_quality import assess_text

logger = logging.getLogger(__name__)

PAGE_OCR_DPI = 150
PAGE_OCR_TIMEOUT_SECONDS = 90
PAGE_HEAD_CHARS = 900
PAGE_TAIL_CHARS = 300
AI_REVIEW_BELOW = 0.6

SYSTEM_PROMPT = (
    "You split scanned paper mail into separate documents. A scan is a stack of pages fed through a "
    "scanner in one go. Respond only with valid JSON."
)

USER_PROMPT = """The scan below has {page_count} pages. For each page you see its beginning and its end \
(OCR text, may contain errors).

Decide where each separate document starts and ends. A document is one letter, form, invoice, report, \
notice, questionnaire, label sheet etc. as it was sent or handed out. Rules:
- Pages of one document are always consecutive.
- "Seite 2/4", "Page 2 of 4" and a matching letterhead or case number mean the page continues the document.
- A new letterhead, a new date and recipient block, a new form title or "Seite 1" usually start a new document.
- Two copies of the same document are two documents.
- Several separate matters sent together in one envelope are separate documents.
- A separator sheet (e.g. the word TRENNBLATT, a patch code) belongs to no document: list it in \
"separator_pages".
- When unsure, prefer keeping pages together over splitting.

A rule-based pre-check suggested these documents (first-last page): {rule_parts}. It is often wrong \
with one-page forms; decide yourself.

Return exactly this JSON:
{{"documents": [{{"first_page": 1, "last_page": 2, "kind": "short label in the document's language", \
"confidence": 0.0}}], "separator_pages": []}}
Pages are numbered from 1. Every page must be in exactly one document or in separator_pages.

{pages}"""


#: What a person can say about a division they want recalculated.
FEEDBACK_HINTS = {
    "fewer": "It cut the scan into too many documents. Look for pages that belong together.",
    "more": "It kept pages together that are separate documents. Look for boundaries it missed.",
}


def feedback_text(rejected: list[tuple[int, int]], hint: str | None) -> str:
    """Tell the model that a person did not accept an earlier division."""
    ranges = ", ".join(f"{a + 1}-{b + 1}" for a, b in rejected) or "none"
    text = f"A person looked at an earlier division of this scan ({ranges}) and asked for a new one."
    extra = FEEDBACK_HINTS.get(hint or "", "Decide again from scratch.")
    return f"{text} {extra}"


@dataclass
class AISplitResult:
    """The AI model's decision for one scan. Pages are 0-based here."""

    parts: list[tuple[int, int]]
    kinds: list[str] = field(default_factory=list)
    confidences: list[float] = field(default_factory=list)
    separator_pages: list[int] = field(default_factory=list)
    model: str = ""

    @property
    def confidence(self) -> float:
        """Lowest confidence over all documents (1.0 when the model gave none)."""
        return min(self.confidences) if self.confidences else 1.0

    def to_dict(self) -> dict[str, Any]:
        """Serialise for ``document_split_proposals.parts``."""
        return {
            "decided_by": "ai",
            "model": self.model,
            "part_count": len(self.parts),
            "confidence": round(self.confidence, 3),
            "separator_pages": self.separator_pages,
            "parts": [
                {
                    "start_page": start,
                    "end_page": end,
                    "pages": list(range(start, end + 1)),
                    "kind": self.kinds[i] if i < len(self.kinds) else "",
                    "confidence": self.confidences[i] if i < len(self.confidences) else None,
                }
                for i, (start, end) in enumerate(self.parts)
            ],
        }


def ocr_page_texts(pdf_path: str, max_pages: int = MAX_PAGES, timeout: float = PAGE_OCR_TIMEOUT_SECONDS) -> list[str]:
    """Render every page of *pdf_path* and read it with Tesseract.

    Returns one text per page (empty string when a page could not be read).
    Raises ``ValueError("too_many_pages:N")`` like ``extract_page_texts``.
    """
    from app.utils.pdf_security import open_pdf_reader

    with open(pdf_path, "rb") as fh:
        page_count = len(open_pdf_reader(fh).pages)
    if page_count > max_pages:
        raise ValueError(f"too_many_pages:{page_count}")

    language = getattr(settings, "tesseract_language", None) or "deu+eng"
    texts: list[str] = []
    with tempfile.TemporaryDirectory(prefix="split-ocr-") as work_dir:
        for page in range(1, page_count + 1):
            prefix = os.path.join(work_dir, f"p{page}")
            texts.append(_ocr_one_page(pdf_path, page, prefix, language, timeout))
    return texts


def _ocr_one_page(pdf_path: str, page: int, prefix: str, language: str, timeout: float) -> str:
    render = [
        "pdftoppm",
        "-r",
        str(PAGE_OCR_DPI),
        "-gray",
        "-png",
        "-singlefile",
        "-f",
        str(page),
        "-l",
        str(page),
        pdf_path,
        prefix,
    ]
    try:
        subprocess.run(render, check=False, capture_output=True, timeout=timeout)  # noqa: S603, S607
        image = prefix + ".png"
        if not os.path.exists(image):
            return ""
        text = _tesseract(image, language, "3", timeout)
        before = assess_text(text)
        if not before.usable:
            # Often a page that lay upside down in the feeder. One such page makes the AI answers differ, and then
            # the whole stack stays unsplit. Mode 1 finds the orientation first.
            turned = _tesseract(image, language, "1", timeout)
            after = assess_text(turned)
            if after.usable and after.common_word_ratio > before.common_word_ratio:
                text = turned
        os.remove(image)
        return text[:MAX_CHARS_PER_PAGE]
    except (OSError, subprocess.SubprocessError) as exc:
        logger.info("Split page OCR failed on page %s: %s", page, type(exc).__name__)
        return ""


def _tesseract(image: str, language: str, mode: str, timeout: float) -> str:
    """Read one page image with the given page segmentation mode."""
    result = subprocess.run(  # noqa: S603
        ["tesseract", image, "-", "-l", language, "--psm", mode],  # noqa: S607
        check=False,
        capture_output=True,
        text=True,
        timeout=timeout,
        # Scans are read side by side. With several threads each, Tesseract stalls on the shared cores.
        env={**os.environ, "OMP_THREAD_LIMIT": "1"},
    )
    return result.stdout or ""


def _excerpt(text: str) -> str:
    clean = re.sub(r"[ \t]+", " ", text).strip()
    clean = re.sub(r"\n\s*\n+", "\n", clean)
    if len(clean) <= PAGE_HEAD_CHARS + PAGE_TAIL_CHARS:
        return clean
    return clean[:PAGE_HEAD_CHARS] + "\n[…]\n" + clean[-PAGE_TAIL_CHARS:]


def build_messages(
    page_texts: list[str], rule_parts: list[tuple[int, int]], feedback: str | None = None
) -> list[dict[str, str]]:
    """Build the chat messages for the boundary decision. *feedback* is our own text, never user input."""
    pages = "\n\n".join(f"=== PAGE {i + 1} ===\n{_excerpt(text) or '(no text)'}" for i, text in enumerate(page_texts))
    rule_text = ", ".join(f"{a + 1}-{b + 1}" for a, b in rule_parts) or "none"
    user = USER_PROMPT.format(page_count=len(page_texts), rule_parts=rule_text, pages=pages)
    if feedback:
        user = f"{user}\n\n{feedback}"
    return [{"role": "system", "content": SYSTEM_PROMPT}, {"role": "user", "content": user}]


def parse_response(response: str, page_count: int) -> AISplitResult:
    """Parse and validate the model's JSON. Raises ``ValueError`` when it does not cover the scan."""
    clean = re.sub(r"```(?:json)?\s*", "", response).strip().rstrip("`").strip()
    start, end = clean.find("{"), clean.rfind("}")
    if start < 0 or end < start:
        raise ValueError("no_json")
    data = json.loads(clean[start : end + 1])

    separators = sorted({int(p) - 1 for p in data.get("separator_pages") or []})
    documents = sorted(data.get("documents") or [], key=lambda d: int(d["first_page"]))
    parts: list[tuple[int, int]] = []
    kinds: list[str] = []
    confidences: list[float] = []
    covered: list[int] = []
    for doc in documents:
        first, last = int(doc["first_page"]) - 1, int(doc["last_page"]) - 1
        if first < 0 or last < first or last >= page_count:
            raise ValueError("page_out_of_range")
        parts.append((first, last))
        kinds.append(str(doc.get("kind") or "")[:80])
        try:
            confidences.append(max(0.0, min(1.0, float(doc.get("confidence", 1.0)))))
        except (TypeError, ValueError):
            confidences.append(0.5)
        covered.extend(range(first, last + 1))
    if not parts or sorted(covered + separators) != list(range(page_count)):
        raise ValueError("pages_not_covered")
    return AISplitResult(parts=parts, kinds=kinds, confidences=confidences, separator_pages=separators)


def split_model() -> str:
    """Model used for the boundary decision."""
    return getattr(settings, "split_ai_model", None) or settings.ai_model or settings.openai_model or DEFAULT_AI_MODEL


def ai_split(
    page_texts: list[str],
    rule_parts: list[tuple[int, int]],
    model: str | None = None,
    feedback: str | None = None,
    chat: Callable[[list[dict[str, str]], str], str] | None = None,
) -> AISplitResult:
    """Ask the AI model for the document boundaries of one scan.

    *chat* replaces the configured AI provider; the quality measurement passes one that also counts the cost.

    Raises ``ValueError`` when the answer cannot be used; the caller keeps the
    rule-based proposal and marks the file for review.
    """
    model = model or split_model()
    messages = build_messages(page_texts, rule_parts, feedback)
    if chat is not None:
        response = chat(messages, model)
    else:
        from app.utils.ai_provider import get_ai_provider

        response = get_ai_provider().chat_completion(messages=messages, model=model, temperature=0)
    result = parse_response(response, len(page_texts))
    result.model = model
    return result
