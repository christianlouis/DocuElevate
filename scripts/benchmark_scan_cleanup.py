#!/usr/bin/env python3
"""Time the local OCR pipeline without external AI calls, delivery or database writes.

Run on Linux from the repository root with PYTHONPATH=. and a directory of
scanned PDFs. Use --synthetic once to generate the reproducible 50-file set.
Each worker admits a document when it becomes free. Latency includes input
inspection and ends when the Tesseract provider returns. No text is printed.
"""

import argparse
import json
import math
import os
import resource
import statistics
import tempfile
import time
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont
from pypdf import PdfReader, PdfWriter

os.environ.setdefault("DATABASE_URL", "sqlite://")
os.environ.setdefault("AUTH_ENABLED", "false")
os.environ["OMP_THREAD_LIMIT"] = "1"

from app.utils.ocr_provider import TesseractOCRProvider  # noqa: E402


@dataclass
class Sample:
    """One local OCR job, without any identifying document information."""

    pages: int
    seconds: float
    peak_kib: int
    recognized: bool
    skipped: str | None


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


def measure(path: Path, enabled: bool, language: str) -> Sample:
    """Process one document using a private disposable output path."""
    if enabled:
        from app.utils.scan_cleanup import ScanCleanupSkipped, clean_scan

    with tempfile.TemporaryDirectory() as workdir:
        started = time.monotonic()
        with path.open("rb") as source:
            pages = len(PdfReader(source).pages)
        input_path = str(path)
        skipped = None
        if enabled:
            candidate = str(Path(workdir) / "cleaned.pdf")
            try:
                clean_scan(input_path, candidate, language=language)
                input_path = candidate
            except ScanCleanupSkipped as exc:
                skipped = exc.reason
        text = TesseractOCRProvider(language=language).process(input_path).text
        elapsed = time.monotonic() - started
        return Sample(pages, elapsed, resource.getrusage(resource.RUSAGE_SELF).ru_maxrss, bool(text.strip()), skipped)


def percentile95(values: list[float]) -> float:
    """Use nearest-rank p95, including small samples."""
    return sorted(values)[math.ceil(len(values) * 0.95) - 1]


def report(samples: list[Sample]) -> dict:
    """Calculate latency, OCR availability and peak per-worker resident memory."""
    times = [s.seconds for s in samples]
    per_page = [s.seconds / s.pages for s in samples]
    return {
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


def main() -> None:
    """Run each variant in a fresh pool to reset peak memory statistics."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    parser.add_argument("--parallel", type=int, default=6)
    parser.add_argument("--language", default="eng+deu")
    parser.add_argument("--variant", choices=("both", "off", "on"), default="both")
    parser.add_argument("--synthetic", action="store_true")
    args = parser.parse_args()
    if args.synthetic:
        generate_scans(args.directory)
    paths = sorted(path for path in args.directory.iterdir() if path.is_file() and path.suffix.lower() == ".pdf")
    if not paths or args.parallel < 1:
        parser.error("Provide at least one PDF and positive parallelism")
    baseline = None
    for variant in ["off", "on"] if args.variant == "both" else [args.variant]:
        with ProcessPoolExecutor(max_workers=args.parallel) as workers:
            jobs = [workers.submit(measure, path, variant == "on", args.language) for path in paths]
            samples = [job.result() for job in jobs]
        result = report(samples)
        if baseline:
            result["lost_results"] = sum(
                old.recognized and not new.recognized for old, new in zip(baseline, samples, strict=True)
            )
        print(json.dumps({"variant": variant, **result}), flush=True)
        baseline = samples


if __name__ == "__main__":
    main()
