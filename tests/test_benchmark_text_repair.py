"""Verify the synthetic workload and metrics for the combined OCR benchmark."""

import shutil
from pathlib import Path
from unittest.mock import patch

from pypdf import PdfReader

from app.utils.processing_budget import ProcessingBudget
from app.utils.text_quality import assess_text
from scripts.benchmark_scan_cleanup import Sample, extract_metadata, generate_broken, measure, report


def test_bad_fonts_follow_the_native_text_path(tmp_path: Path) -> None:
    """The same PDF skips ordinary OCR in both runs and only the enabled run repairs it."""
    generate_broken(tmp_path)
    paths = sorted(tmp_path.glob("*.pdf"))
    assert len(paths) == 10
    assert all(not assess_text(PdfReader(pdf).pages[0].extract_text()).usable for pdf in paths)

    def recognize(source: Path, output: Path, pages: int, deadline: float) -> str:
        shutil.copyfile(source, output)
        return "Thank you for your order. Please pay the invoice by the end of the month. " * 4

    with (
        patch("scripts.benchmark_scan_cleanup.peak_worker_kib", return_value=1024),
        patch("scripts.benchmark_scan_cleanup.TesseractOCRProvider.process") as ocr,
        patch("app.utils.text_repair._recognize", side_effect=recognize) as forced,
    ):
        baseline = measure(paths[0], False, "eng", with_text_repair=True)
        enabled = measure(paths[0], True, "eng", with_text_repair=True)
    ocr.assert_not_called()
    forced.assert_called_once()
    assert baseline.broken and enabled.broken
    assert baseline.repair_result is None and enabled.repair_result == "replaced"
    assert report([enabled], with_text_repair=True)["broken_replaced"] == 1


def test_cleanup_time_counts_against_repair(tmp_path: Path) -> None:
    """When cleanup leaves less than 30 seconds, the repair skips and metadata still runs."""
    generate_broken(tmp_path)
    path = tmp_path / "broken-00.pdf"
    text = PdfReader(path).pages[0].extract_text()
    budget = ProcessingBudget(1)
    budget.spend(31)
    with patch("app.utils.text_repair._recognize") as recognize:
        assert extract_metadata(str(path), text, True, budget) == ("skipped", True)
    recognize.assert_not_called()


def test_report_separates_normal_latency_and_counts_exhausted_documents() -> None:
    """A slow, corrupt native layer must not skew the normal document p95."""
    samples = [
        Sample(1, 2, 1024, True, None),
        Sample(1, 3, 2048, True, None, repair_result="replaced"),
        Sample(1, 50, 1024, True, None, broken=True, repair_result="skipped", budget_exhausted=True),
    ]
    result = report(samples, with_text_repair=True)
    assert result["normal_documents"] == 2 and result["broken_documents"] == 1
    assert result["median_seconds"] == 3 and result["p95_seconds"] == 50
    assert result["normal_p95_seconds"] == 3 and result["peak_worker_mib"] == 2
    assert result["repair_attempts"] == 2 and result["replaced"] == 1
    assert result["budget_exhausted"] == 1
    assert "normal_p95_seconds" not in report(samples)
