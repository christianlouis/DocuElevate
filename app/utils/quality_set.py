"""Measure how many letters of a scanned mail stack are split and named correctly (#1535).

The open test set (``tests/quality_set/stacks.json``) holds 100 invented letters in 20 stacks. Every stack is drawn as
a scan without a text layer, read with Tesseract, and divided by the same code that divides an incoming scan. Each
resulting part is then named with the production prompt. A letter counts as correct only when its pages, sender, date
and type are all right.
"""

from __future__ import annotations

import io
import json
import random
import statistics
import tempfile
import textwrap
import time
from collections.abc import Callable, Iterable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import TYPE_CHECKING, Any

from app.config import settings
from app.tasks.document_split import STATUS_PROPOSED, analyse_pdf
from app.utils.extraction_evaluation import (
    ChatFn,
    ChatReply,
    actual_field_value,
    extract_for_case,
    field_matches,
)
from app.utils.separator_codes import render_sheet
from app.utils.split_ai import AISplitResult, ai_split, ocr_page_texts

if TYPE_CHECKING:
    from PIL import Image

DEFAULT_SET = Path(__file__).resolve().parents[2] / "tests" / "quality_set" / "stacks.json"
NAMING_FIELDS = ("absender", "date", "kommunikationsart")
PAGE_SIZE = (1240, 1754)  # A4 at 150 dpi
SHEET_ID = "QUALITY1"
SKEW_DEGREES = 2.5
Range = tuple[int, int]
PageReader = Callable[[str], list[str]]


def load_set(path: Path = DEFAULT_SET) -> list[dict[str, Any]]:
    """Return the stacks of a test set."""
    stacks: list[dict[str, Any]] = json.loads(path.read_text(encoding="utf-8"))["stacks"]
    return stacks


def _text_page(lines: list[str]) -> Image.Image:
    from PIL import Image, ImageDraw, ImageFont

    try:
        font = ImageFont.truetype("DejaVuSans.ttf", 24)
    except OSError as exc:
        raise RuntimeError("The font DejaVuSans.ttf is missing (package fonts-dejavu-core).") from exc
    page = Image.new("L", PAGE_SIZE, 255)
    draw = ImageDraw.Draw(page)
    y = 110
    for line in lines:
        for part in textwrap.wrap(line, 68) or [""]:
            draw.text((120, y), part, fill=20, font=font)
            y += 36
    return page


def _scanned(page: Image.Image, rng: random.Random, angle: float) -> Image.Image:
    """Add the traces of a scanner: a slight turn and a few dark specks."""
    from PIL import Image, ImageDraw

    if angle:
        page = page.rotate(angle, resample=Image.Resampling.BICUBIC, fillcolor=255)
    draw = ImageDraw.Draw(page)
    for _ in range(12):
        x, y = rng.randrange(PAGE_SIZE[0]), rng.randrange(PAGE_SIZE[1])
        draw.point((x, y), fill=120)
    return page


def render_stack(stack: dict[str, Any]) -> tuple[bytes, list[Range], set[int]]:
    """Draw one stack as a scanned PDF.

    Returns the PDF, the first and last page of every letter (from 0) and the pages that belong to no letter
    (separator sheets and empty backs).
    """
    rng = random.Random(stack["key"])  # noqa: S311 - reproducible specks, not a secret
    difficulties = stack["difficulties"]
    pages: list[Image.Image] = []
    ranges: list[Range] = []
    ignored: set[int] = set()
    # One page of a skewed stack went through the feeder at an angle: the first page of the third letter.
    for position, letter in enumerate(stack["letters"]):
        if "sheets" in difficulties:
            ignored.add(len(pages))
            sheet = render_sheet(SHEET_ID, footer="DocuElevate").convert("L")
            pages.append(sheet.resize(PAGE_SIZE))
        first = len(pages)
        for index, lines in enumerate(letter["pages"]):
            skewed = "skewed" in difficulties and position == 2 and index == 0
            pages.append(_scanned(_text_page(lines), rng, SKEW_DEGREES if skewed else 0.0))
        ranges.append((first, len(pages) - 1))
        if "duplex" in difficulties and len(letter["pages"]) % 2:
            ignored.add(len(pages))
            pages.append(_scanned(_text_page([]), rng, 0.0))
    buffer = io.BytesIO()
    pages[0].save(buffer, format="PDF", save_all=True, append_images=pages[1:], resolution=150)
    return buffer.getvalue(), ranges, ignored


class _Meter:
    """Wrap a chat function and add up calls, failures, cost and time of one stack."""

    def __init__(self, chat: ChatFn, clock: Callable[[], float]) -> None:
        self._chat = chat
        self._clock = clock
        self.calls = 0
        self.failed_calls = 0
        self.error_types: set[str] = set()
        self.seconds = 0.0
        self.cost: float | None = None

    def __call__(self, messages: list[dict[str, str]], model: str) -> str:
        started = self._clock()
        self.calls += 1
        try:
            answer = self._chat(messages, model)
        except Exception as exc:
            self.failed_calls += 1
            self.error_types.add(type(exc).__name__)
            raise
        finally:
            self.seconds += self._clock() - started
        if isinstance(answer, ChatReply):
            if answer.cost_usd is not None:
                self.cost = (self.cost or 0.0) + answer.cost_usd
            return answer.content
        return answer


def _applied_parts(values: dict[str, Any], page_count: int) -> list[Range]:
    """Return the documents an incoming scan would become: undecided scans stay in one piece."""
    parts: list[Range] = []
    if values.get("status") == STATUS_PROPOSED:
        proposal = json.loads(values["parts"])
        parts = [(part["start_page"], part["end_page"]) for part in proposal["parts"]]
        threshold = float(getattr(settings, "split_on_ingest_min_confidence", 0.6))
        if float(values.get("confidence") or 0.0) < threshold:
            parts = []
    return parts if len(parts) >= 2 else [(0, page_count - 1)]


def _content(pages: Range, ignored: set[int]) -> tuple[int, ...]:
    return tuple(page for page in range(pages[0], pages[1] + 1) if page not in ignored)


def _run_stack(
    stack: dict[str, Any],
    chat: ChatFn,
    model: str,
    split_model: str,
    read_pages: PageReader,
    clock: Callable[[], float],
) -> dict[str, Any]:
    pdf, ranges, ignored = render_stack(stack)
    with tempfile.NamedTemporaryFile(suffix=".pdf") as handle:
        handle.write(pdf)
        handle.flush()
        texts = read_pages(handle.name)
        if not any(text.strip() for text in texts):
            raise RuntimeError("Tesseract read no text at all. Check that its languages (eng, deu) are installed.")
        split_meter = _Meter(chat, clock)

        def splitter(page_texts: list[str], rule_parts: list[Range], feedback: str | None = None) -> AISplitResult:
            return ai_split(page_texts, rule_parts, model=split_model, feedback=feedback, chat=split_meter)

        values = analyse_pdf(
            handle.name,
            use_ai=True,
            owner_allows_ai=True,
            ai_votes=int(getattr(settings, "split_on_ingest_ai_votes", 2)),
            read_pages=lambda _path: list(texts),
            splitter=splitter,
        )
    found = {_content(part, ignored) for part in _applied_parts(values, len(texts))}
    letters = []
    failed, cost = split_meter.failed_calls, split_meter.cost
    error_types = set(split_meter.error_types)
    for letter, pages in zip(stack["letters"], ranges, strict=True):
        meter = _Meter(chat, clock)
        text = "\n".join(texts[pages[0] : pages[1] + 1])
        error = None
        try:
            actual, _raw = extract_for_case(meter, model, text)
        except Exception as exc:  # noqa: BLE001 - one failed call must not end the measurement
            actual, error = None, type(exc).__name__
        expected = letter["expected"]
        got = {field: actual_field_value(field, actual or {}) for field in NAMING_FIELDS}
        wrong = [field for field in NAMING_FIELDS if not field_matches(field, expected[field], got[field])]
        split_ok = _content(pages, ignored) in found
        letters.append(
            {
                "id": letter["id"],
                "stack": stack["key"],
                "groups": [stack["language"], *stack["difficulties"]],
                "split_ok": split_ok,
                "naming_ok": not wrong,
                "correct": split_ok and not wrong,
                "wrong_fields": {field: {"expected": expected[field], "actual": got[field]} for field in wrong},
                "seconds": round(meter.seconds + split_meter.seconds / len(ranges), 3),
                **({"error": error} if error else {}),
            }
        )
        failed += meter.failed_calls
        error_types |= meter.error_types
        if meter.cost is not None:
            cost = (cost or 0.0) + meter.cost
    return {
        "key": stack["key"],
        "split_status": values.get("status"),
        "split_detail": values.get("detail"),
        "letters": letters,
        "failed_calls": failed,
        "error_types": error_types,
        "cost_usd": cost,
    }


def _share(letters: list[dict[str, Any]]) -> dict[str, int]:
    return {
        "letters": len(letters),
        "correct": sum(letter["correct"] for letter in letters),
        "split_ok": sum(letter["split_ok"] for letter in letters),
        "naming_ok": sum(letter["naming_ok"] for letter in letters),
    }


def run_quality_set(
    stacks: Iterable[dict[str, Any]],
    chat: ChatFn,
    model: str,
    split_model: str | None = None,
    *,
    read_pages: PageReader = ocr_page_texts,
    clock: Callable[[], float] = time.perf_counter,
    workers: int = 4,
) -> dict[str, Any]:
    """Run the whole measurement and return the report. Every letter is named once, on its true pages."""
    split_model = split_model or model
    with ThreadPoolExecutor(max_workers=max(workers, 1)) as pool:
        results = list(
            pool.map(lambda stack: _run_stack(stack, chat, model, split_model, read_pages, clock), list(stacks))
        )
    letters = [letter for result in results for letter in result["letters"]]
    if not letters:
        raise ValueError("The test set has no letters.")
    groups = sorted({group for letter in letters for group in letter["groups"]})
    costs = [result["cost_usd"] for result in results if result["cost_usd"] is not None]
    total_cost = sum(costs) if costs else None
    return {
        "model": model,
        "split_model": split_model,
        "overall": _share(letters),
        "groups": {name: _share([item for item in letters if name in item["groups"]]) for name in groups},
        "median_seconds_per_letter": round(statistics.median(letter["seconds"] for letter in letters), 2),
        "cost_usd": round(total_cost, 4) if total_cost is not None else None,
        "cost_usd_per_letter": round(total_cost / len(letters), 5) if total_cost is not None else None,
        "failed_calls": sum(result["failed_calls"] for result in results),
        "error_types": sorted(set().union(*(result["error_types"] for result in results))),
        "stacks": [
            {key: result[key] for key in ("key", "split_status", "split_detail", "failed_calls")} for result in results
        ],
        "failures": [letter for letter in letters if not letter["correct"]],
    }


def render_markdown(report: dict[str, Any]) -> str:
    """Return the report as Markdown."""
    overall = report["overall"]
    lines = [
        "# Quality set",
        "",
        f"**{overall['correct']} of {overall['letters']} letters correctly split and named**",
        "",
        f"- Naming model: `{report['model']}`, splitting model: `{report['split_model']}`",
        f"- Median AI time per letter: {report['median_seconds_per_letter']} s",
    ]
    if report["cost_usd"] is not None:
        lines.append(f"- AI cost: {report['cost_usd']:.4f} USD ({report['cost_usd_per_letter']:.5f} USD per letter)")
    if report["failed_calls"]:
        reasons = ", ".join(report["error_types"])
        lines.append(
            f"- **{report['failed_calls']} AI calls failed** ({reasons}). The result is not a fair measurement."
        )
    lines += ["", "| Group | Letters | Correct | Split only | Naming only |", "|---|---|---|---|---|"]
    for name, share in [("all", overall), *report["groups"].items()]:
        lines.append(
            f"| {name} | {share['letters']} | {share['correct']} | {share['split_ok']} | {share['naming_ok']} |"
        )
    if report["failures"]:
        lines += ["", "| Letter | Stack | Pages | Wrong fields |", "|---|---|---|---|"]
        for letter in report["failures"]:
            wrong = ", ".join(letter["wrong_fields"]) or "none"
            lines.append(
                f"| {letter['id']} | {letter['stack']} | {'right' if letter['split_ok'] else 'wrong'} | {wrong} |"
            )
    return "\n".join(lines) + "\n"
