#!/usr/bin/env python3
"""Time the local OCR pipeline without external AI calls, delivery or database writes.

Run on Linux from the repository root with PYTHONPATH=. and a directory of
scanned PDFs. Use --synthetic once to generate the reproducible 50-file set.
Each worker admits a document when it becomes free. Latency includes input
inspection and ends when the Tesseract provider returns. With --with-text-repair,
include native text extraction and the metadata task with a local mock provider.
This adds ten bad-font letters to --synthetic and reports the separate p95
for inputs without a corrupt text layer. No text is printed.
"""

import argparse
import json
import math
import os
import shutil
import statistics
import sys
import tempfile
import time
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from unittest.mock import patch

from PIL import Image, ImageDraw, ImageFont
from pypdf import PdfReader, PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

os.environ.setdefault("DATABASE_URL", "sqlite://")
os.environ.setdefault("AUTH_ENABLED", "false")

from app.utils.ocr_provider import TesseractOCRProvider  # noqa: E402
from app.utils.processing_budget import ProcessingBudget  # noqa: E402


@dataclass
class Sample:
    """One local OCR job, without any identifying document information."""

    pages: int
    seconds: float
    peak_kib: int
    recognized: bool
    skipped: str | None
    broken: bool = False
    repair_result: str | None = None
    budget_exhausted: bool = False


def generate_scans(directory: Path) -> None:
    """Build 50 synthetic, mixed-orientation, skewed 150 dpi letters."""
    directory.mkdir(parents=True, exist_ok=True)
    if any(directory.iterdir()):
        raise ValueError("Synthetic scans require an empty directory")
    font = ImageFont.truetype("DejaVuSans.ttf", 28)
    for number, count in enumerate([1, 2, 1, 3, 4] * 9 + [41, 44, 48, 54, 60]):
        writer = PdfWriter()
        for page in range(count):
            image = Image.new("L", (1200, 1600), 0)
            draw = ImageDraw.Draw(image)
            draw.rectangle((65, 80, 1135, 1510), fill=255)
            lines = [
                f"Invoice {number + 1:04d}                             Page {page + 1} of {count}",
                "Example Company                 Date 01 December 2026",
                "Dear Customer,",
                "Thank you for your recent order of the following items.",
                "Description               Quantity       Unit price       Amount",
                "Printer paper                  2                 12.00             24.00",
                "Shipping                        1                    6.00               6.00",
                "Total amount due                                              EUR 30.00",
                "Please transfer the amount by the end of the month.",
                "Use the invoice number as a reference for the transfer.",
                "Please contact us with any questions about your order.",
                "We look forward to working with you again.",
                "Kind regards,",
                "The accounts team",
            ]
            for index, line in enumerate(lines):
                draw.text((107, 154 + 77 * index), line, font=font, fill=0)
            angle = (number + page) % 7 - 3
            if (number + page) % 10 == 0:
                angle += 180
            with tempfile.TemporaryFile() as stream:
                image.rotate(angle).save(stream, format="PDF", resolution=150)
                stream.seek(0)
                writer.append(PdfReader(stream))
        writer.write(directory / f"scan-{number:02d}.pdf")


def generate_broken(directory: Path) -> None:
    """Create readable letters with a deliberately incorrect Unicode font map."""
    for number in range(10):
        writer = PdfWriter()
        page = writer.add_blank_page(width=612, height=792)
        cmap = DecodedStreamObject()
        cmap.set_data(
            b"begincmap\n1 begincodespacerange\n<00> <ff>\nendcodespacerange\n"
            b"1 beginbfrange\n<21> <7e> <e000>\nendbfrange\nendcmap\n"
        )
        font = DictionaryObject(
            {
                NameObject("/Type"): NameObject("/Font"),
                NameObject("/Subtype"): NameObject("/Type1"),
                NameObject("/BaseFont"): NameObject("/Helvetica"),
                NameObject("/ToUnicode"): writer._add_object(cmap),
            }
        )
        page[NameObject("/Resources")] = DictionaryObject(
            {NameObject("/Font"): DictionaryObject({NameObject("/F1"): font})}
        )
        content = DecodedStreamObject()
        lines = [
            f"Invoice {number + 1:04d} from Example Company",
            "Date 01 December 2026",
            "Dear Customer,",
            "Thank you for your recent order of printer paper.",
            "Please transfer the amount of EUR 30.00 by the end of the month.",
            "Use the invoice number as a reference for the transfer.",
            "Please contact us with any questions about your order.",
            "Kind regards,",
            "The accounts team",
        ]
        commands = "".join(f"({line}) Tj T*\n" for line in lines)
        content.set_data(f"BT /F1 14 Tf 50 720 Td 35 TL\n{commands}ET".encode("ascii"))
        page[NameObject("/Contents")] = writer._add_object(content)
        writer.write(directory / f"broken-{number:02d}.pdf")


def extract_metadata(path: str, text: str, enabled: bool, budget: ProcessingBudget) -> tuple[str | None, bool]:
    """Exercise the real repair and metadata task, isolating all external side effects."""
    import app.tasks.extract_metadata_with_gpt as metadata_task
    from app.utils import text_repair

    state = {"text_repair": {"ran": True}}
    budget.save(state)
    with (
        patch.object(text_repair.settings, "workdir", str(Path(path).parent)),
        patch.object(text_repair.settings, "text_repair_enabled", enabled),
        patch.object(text_repair, "_claim", return_value=state) as claim,
        patch.object(text_repair, "_finish"),
        patch.object(text_repair, "log_task_progress"),
        patch.object(metadata_task, "log_task_progress"),
        patch.object(metadata_task, "ai_enabled_for_file", return_value=True),
        patch.object(metadata_task, "is_ai_provider_configured", return_value=True),
        patch.object(metadata_task, "get_ai_provider") as provider,
        # The synthetic ID must never resolve to a real account or its AI key.
        patch.object(metadata_task, "_task_choice", return_value=(metadata_task.default_level(), None, None)),
        patch.object(metadata_task, "_metadata_for_embedding", side_effect=lambda _id, value, observed=None: value),
        patch.object(metadata_task.embed_metadata_into_pdf, "delay"),
        # Select the task's offline sampling fallback to avoid downloading tokenizer files.
        patch.dict(sys.modules, {"tiktoken": None}),
    ):
        provider.return_value.chat_completion.return_value = '{"filename":"Invoice","confidence_score":90}'
        response = metadata_task.extract_metadata_with_gpt.run(path, text, file_id=1)
        if not response.get("metadata"):
            raise RuntimeError("Mock metadata extraction did not complete")
    repair = state["text_repair"] if claim.called else {}
    return repair.get("result"), repair.get("reason") == "budget_exhausted"


def peak_worker_kib() -> int:
    """Read Linux peak RSS for the current worker, excluding subprocesses."""
    import resource

    return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss


def measure(path: Path, enabled: bool, language: str, with_text_repair: bool = False) -> Sample:
    """Process one document using a private disposable output path."""
    if with_text_repair:
        # Match a warm Celery worker. Module loading precedes admission.
        import app.tasks.extract_metadata_with_gpt  # noqa: F401
        from app.utils.text_quality import assess_text

    with tempfile.TemporaryDirectory() as workdir:
        started = time.monotonic()
        with path.open("rb") as source:
            reader = PdfReader(source)
            pages = len(reader.pages)
            text = "\n".join(page.extract_text() or "" for page in reader.pages).strip() if with_text_repair else ""
        budget = ProcessingBudget(pages)
        broken = bool(text) and not assess_text(text).usable
        input_path = str(path)
        skipped = None
        if enabled and not text:
            from app.utils.scan_cleanup import ScanCleanupSkipped, clean_scan

            candidate = str(Path(workdir) / "cleaned.pdf")
            cleanup_started = time.monotonic()
            try:
                clean_scan(input_path, candidate, language=language)
                input_path = candidate
            except ScanCleanupSkipped as exc:
                skipped = exc.reason
            budget.spend(budget.remaining() if skipped == "budget_exhausted" else time.monotonic() - cleanup_started)
        if not text:
            text = TesseractOCRProvider(language=language).process(input_path).text
        repair_result = None
        exhausted = False
        if with_text_repair:
            if input_path == str(path):
                input_path = shutil.copyfile(path, str(Path(workdir) / "input.pdf"))
            repair_result, exhausted = extract_metadata(input_path, text, enabled, budget)
        elapsed = time.monotonic() - started
        return Sample(
            pages,
            elapsed,
            peak_worker_kib(),
            bool(text.strip()),
            skipped,
            broken,
            repair_result,
            exhausted or skipped == "budget_exhausted",
        )


def percentile95(values: list[float]) -> float:
    """Use nearest-rank p95, including small samples."""
    return sorted(values)[math.ceil(len(values) * 0.95) - 1]


def report(samples: list[Sample], with_text_repair: bool = False) -> dict:
    """Calculate latency, OCR availability and peak per-worker resident memory."""
    times = [s.seconds for s in samples]
    per_page = [s.seconds / s.pages for s in samples]
    result = {
        "documents": len(samples),
        "pages": sum(s.pages for s in samples),
        "median_seconds": statistics.median(times),
        "p95_seconds": percentile95(times),
        "median_seconds_per_page": statistics.median(per_page),
        "p95_seconds_per_page": percentile95(per_page),
        "peak_worker_mib": max(s.peak_kib for s in samples) / 1024,
        "recognized": sum(s.recognized for s in samples),
        "limit_skip_share": sum(s.skipped in {"page_limit", "size_limit", "budget_exhausted"} for s in samples)
        / len(samples),
        "other_skips": sum(s.skipped not in {None, "page_limit", "size_limit", "budget_exhausted"} for s in samples),
    }
    if with_text_repair:
        normal = [s.seconds for s in samples if not s.broken]
        result.update(
            normal_documents=len(normal),
            normal_p95_seconds=percentile95(normal) if normal else None,
            broken_documents=len(samples) - len(normal),
            repair_attempts=sum(s.repair_result is not None for s in samples),
            replaced=sum(s.repair_result == "replaced" for s in samples),
            broken_replaced=sum(s.broken and s.repair_result == "replaced" for s in samples),
            budget_exhausted=sum(s.budget_exhausted for s in samples),
        )
    return result


def main() -> None:
    """Run each variant in a fresh pool to reset peak memory statistics."""
    os.environ["OMP_THREAD_LIMIT"] = "1"
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    parser.add_argument("--parallel", type=int, default=6)
    parser.add_argument("--language", default="eng+deu")
    parser.add_argument("--variant", choices=("both", "off", "on"), default="both")
    parser.add_argument("--synthetic", action="store_true")
    parser.add_argument("--with-text-repair", action="store_true")
    args = parser.parse_args()
    if args.synthetic:
        generate_scans(args.directory)
        if args.with_text_repair:
            generate_broken(args.directory)
    paths = sorted(path for path in args.directory.iterdir() if path.is_file() and path.suffix.lower() == ".pdf")
    if not paths or args.parallel < 1:
        parser.error("Provide at least one PDF and positive parallelism")
    baseline = None
    for variant in ["off", "on"] if args.variant == "both" else [args.variant]:
        with ProcessPoolExecutor(max_workers=args.parallel) as workers:
            jobs = [
                workers.submit(measure, path, variant == "on", args.language, args.with_text_repair) for path in paths
            ]
            samples = [job.result() for job in jobs]
        result = report(samples, args.with_text_repair)
        if baseline:
            result["lost_results"] = sum(
                old.recognized and not new.recognized for old, new in zip(baseline, samples, strict=True)
            )
        print(json.dumps({"variant": variant, **result}), flush=True)
        baseline = samples


if __name__ == "__main__":
    main()
