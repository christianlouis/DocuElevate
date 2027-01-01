"""Synthetic edge cases for fitting searchable text to OCR boxes."""

from pathlib import Path

import pytest
from PIL import Image
from pypdf import PdfReader

from app.utils.scan_archive_writer import FONT, Page, Word, _line_boxes, write_candidate
from tests.pdf_text_modes import INVISIBLE, modes_of_strings


def test_overlapping_lines_and_small_print_remain_separate() -> None:
    """A tall outlier must not swallow a neighbouring line in the selection layer."""
    lines = (
        (Word("First", 12, 14, 89, 46), Word("line", 97, 15, 168, 45), Word("I", 175, 8, 193, 81)),
        (Word("Second", 12, 43, 125, 70),),
        (Word("Small", 15, 70, 32, 74),),
    )
    first, second, small = _line_boxes(lines)
    assert first.bottom < second.top
    assert second.bottom < small.top
    assert all(rect.bottom > rect.top for rect in (first, second, small))
    assert first.left == 12 and first.right == 193


@pytest.mark.skipif(not FONT.is_file(), reason="fonts-dejavu-core required")
@pytest.mark.parametrize("down", [False, True])
def test_vertical_margin_and_hyphen_keep_unicode_and_spaces(tmp_path: Path, down: bool) -> None:
    """Include explicit words, a line-ending hyphen, and both marginal text directions."""
    raster = tmp_path / "synthetic.png"
    Image.new("RGB", (850, 1024), "white").save(raster)
    start, end = (105, 350) if down else (350, 105)
    lines = (
        (Word("Side", 30, start, 69, start + 210), Word("label", 30, end, 69, end + 210)),
        (Word("Mehr-", 120, 100, 235, 141),),
        (Word("seitige", 120, 180, 253, 221), Word("Prüfung", 269, 180, 400, 221)),
    )
    candidate = tmp_path / "vertical.pdf"
    write_candidate([Page(raster, 850, 1024, lines)], candidate)
    page = PdfReader(candidate).pages[0]
    assert page.extract_text().strip() == "Side label\nMehr-\nseitige Prüfung"
    ops = page.get_contents().operations
    assert modes_of_strings(ops) == [INVISIBLE] * 4
    assert [args[1]["/ActualText"] for args, op in ops if op == b"BDC"] == ["Side label"]
    assert any(op == b"cm" and args[1] == (-1 if down else 1) for args, op in ops)
    cmap = page["/Resources"]["/Font"]["/F1"]["/ToUnicode"].get_data()
    assert b" <000A>" in cmap


@pytest.mark.skipif(not FONT.is_file(), reason="fonts-dejavu-core required")
def test_ordinary_row_anchors_selectable_runs_to_scanned_words(tmp_path: Path) -> None:
    """Keep narrow gaps inside runs and set independent cursor targets at wider ones."""
    raster = tmp_path / "synthetic.png"
    Image.new("RGB", (450, 64), "white").save(raster)
    line = (
        Word("First", 12, 14, 89, 46),
        Word("line", 91, 15, 168, 45),
        Word("I", 212, 16, 236, 45),
        Word("read", 252, 15, 312, 45),
        Word("slowly", 331, 13, 409, 45),
    )
    candidate = tmp_path / "ordinary.pdf"
    write_candidate([Page(raster, 450, 64, (line,))], candidate)
    page = PdfReader(candidate).pages[0]
    assert page.extract_text() == "First line I read slowly"
    ops = page.get_contents().operations
    starts = [float(args[0]) * 300 / 72 for args, op in ops if op == b"Td"]
    assert starts == pytest.approx([12, 212, 252, 331], abs=2.1)
    assert modes_of_strings(ops) == [INVISIBLE] * 4
    strings = [args[0].original_bytes for args, op in ops if op == b"Tj"]
    assert [part.count(b"\x00 ") for part in strings] == [2, 1, 1, 0]
    assert all(part.endswith(b"\x00 ") for part in strings[:-1])
