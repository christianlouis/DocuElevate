"""Straightening keeps the scanned images, so a scan stays about as small as it came in."""

import io
import shutil
import subprocess
import zlib
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import img2pdf
import pikepdf
import pytest
from pdf2image import convert_from_path
from PIL import Image, ImageDraw, ImageFont

from app.utils import scan_deskew
from app.utils.scan_cleanup import clean_scan
from app.utils.scan_deskew import MIN_ANGLE, straighten_pages

pytestmark = pytest.mark.unit
needs_tools = pytest.mark.skipif(
    any(shutil.which(tool) is None for tool in ("ocrmypdf", "tesseract", "pdftoppm")), reason="needs OCRmyPDF"
)
LINE = "The invoice is due today, please pay the amount of 750 Euro"


def _sheet(tilt: float) -> Image.Image:
    sheet = Image.new("L", (1240, 1754), 255)
    draw = ImageDraw.Draw(sheet)
    font = ImageFont.load_default(size=30)
    for row in range(24):
        draw.text((120, 150 + 60 * row), f"{row}. {LINE}", font=font, fill=0)
    return sheet.rotate(tilt, resample=Image.Resampling.BICUBIC, fillcolor=255)


def _bytes(image: Image.Image, **options) -> bytes:
    stream = io.BytesIO()
    image.save(stream, **options)
    return stream.getvalue()


def _black_and_white(path: Path, tilts: list[float]) -> None:
    pages = [
        _bytes(_sheet(tilt).convert("1", dither=Image.Dither.NONE), format="TIFF", compression="group4", dpi=(150, 150))
        for tilt in tilts
    ]
    path.write_bytes(img2pdf.convert(pages))


def _layered(path: Path, tilt: float) -> None:
    """Build a page like office scanners do: a coarse picture of the paper, and the ink with a sharp 1-bit mask."""
    ink = _sheet(tilt)
    pdf = pikepdf.new()

    def picture(data: bytes, size: tuple[int, int], colors: str, kind: str, **options) -> pikepdf.Object:
        return pdf.make_stream(
            data,
            Type=pikepdf.Name.XObject,
            Subtype=pikepdf.Name.Image,
            Width=size[0],
            Height=size[1],
            ColorSpace=pikepdf.Name(colors),
            Filter=pikepdf.Name(kind),
            **options,
        )

    mask = ink.point(lambda value: 0 if value > 128 else 255).convert("1", dither=Image.Dither.NONE)
    flat = {"format": "JPEG", "quality": 40}
    page = pdf.add_blank_page(page_size=(595.2, 841.92))
    page.Resources.XObject = pikepdf.Dictionary(
        Paper=picture(
            _bytes(Image.new("RGB", (620, 877), (250, 248, 240)), **flat),
            (620, 877),
            "/DeviceRGB",
            "/DCTDecode",
            BitsPerComponent=8,
        ),
        Ink=picture(
            _bytes(Image.new("RGB", ink.size, (20, 20, 90)), **flat),
            ink.size,
            "/DeviceRGB",
            "/DCTDecode",
            BitsPerComponent=8,
            SMask=picture(zlib.compress(mask.tobytes()), ink.size, "/DeviceGray", "/FlateDecode", BitsPerComponent=1),
        ),
    )
    page.Contents = pdf.make_stream(b"q 595.2 0 0 841.92 0 0 cm /Paper Do /Ink Do Q")
    pdf.save(path)


def _images(path: Path) -> list[bytes]:
    with pikepdf.open(path) as pdf:
        found = [image for page in pdf.pages for image in page.get_images().values()]
        return sorted(image.read_raw_bytes() for image in found)


def _angle(path: Path, tmp_path: Path, page: int = 1) -> float:
    return scan_deskew._skew_angle(
        str(path), page, language="eng", work=str(tmp_path), deadline=scan_deskew.time.monotonic() + 60
    )


@needs_tools
@pytest.mark.parametrize("kind", ["black_and_white", "layered"])
def test_tilted_scan_stays_small_and_becomes_straight_and_searchable(tmp_path, kind):
    source, output = tmp_path / "in.pdf", tmp_path / "out.pdf"
    if kind == "layered":
        _layered(source, 2)
    else:
        _black_and_white(source, [2, -3, 0])
    texts: list[str] = []
    result = clean_scan(str(source), str(output), language="eng", embedded_pages=texts)
    assert result["deskewed"] and not result["rotated"]
    assert output.stat().st_size <= 1.5 * source.stat().st_size
    assert _images(output) == _images(source)
    with pikepdf.open(source) as before, pikepdf.open(output) as after:
        assert len(after.pages) == len(before.pages) == len(texts)
        for old, new in zip(before.pages, after.pages, strict=True):
            assert [float(v) for v in new.mediabox] == pytest.approx([float(v) for v in old.mediabox], abs=0.1)
    assert abs(_angle(source, tmp_path)) == pytest.approx(2, abs=0.3)
    for number, text in enumerate(texts, 1):
        assert abs(_angle(output, tmp_path, number)) < 0.3
        assert text.count("please pay the amount") >= 22


@needs_tools
@pytest.mark.parametrize("turn", [90, 180, 270])
def test_page_that_lies_on_its_side_is_straightened_too(tmp_path, turn):
    source, output = tmp_path / "in.pdf", tmp_path / "out.pdf"
    _sheet(2).rotate(turn, expand=True).save(source, resolution=150)
    assert straighten_pages(str(source), str(output), language="eng", scan_pages=[0], timeout=60) == [0]
    assert abs(_angle(output, tmp_path)) < 0.3
    with convert_from_path(str(output), dpi=50)[0] as image:
        assert (image.width > image.height) is (turn != 180)


def _measured(stdout: str):
    return SimpleNamespace(stdout=stdout, stderr="", returncode=0)


@pytest.mark.parametrize("answer", ["", "Empty page!!", "Deskew angle: 0.0010", "Deskew angle: -0.0010"])
def test_straight_or_empty_page_is_not_written(tmp_path, answer):
    source, output = tmp_path / "in.pdf", tmp_path / "out.pdf"
    _black_and_white(source, [0])
    with (
        patch.object(scan_deskew, "convert_from_path", return_value=[Image.new("L", (10, 10))]),
        patch.object(scan_deskew, "_render_dpi", return_value=150),
        patch.object(scan_deskew.subprocess, "run", return_value=_measured(answer)),
    ):
        assert straighten_pages(str(source), str(output), language="eng", scan_pages=[0], timeout=60) == []
    assert not output.exists()
    assert list(tmp_path.iterdir()) == [source]


def test_only_the_tilted_scan_pages_are_touched(tmp_path):
    source, output = tmp_path / "in.pdf", tmp_path / "out.pdf"
    _black_and_white(source, [0, 0, 0])
    with (
        patch.object(scan_deskew, "convert_from_path", side_effect=lambda *_, **__: [Image.new("L", (10, 10))]),
        patch.object(scan_deskew, "_render_dpi", return_value=150),
        patch.object(
            scan_deskew.subprocess,
            "run",
            side_effect=[_measured("Deskew angle: 0.0"), _measured("Deskew angle: -0.035")],
        ),
    ):
        assert straighten_pages(str(source), str(output), language="eng", scan_pages=[0, 2], timeout=60) == [2]
    with pikepdf.open(source) as before, pikepdf.open(output) as after:
        for index in (0, 1):
            assert after.pages[index].Contents.read_bytes() == before.pages[index].Contents.read_bytes()
        assert len(after.pages[2].Contents) == 3
    assert MIN_ANGLE < 2


def test_measuring_stops_at_the_deadline(tmp_path):
    source = tmp_path / "in.pdf"
    _black_and_white(source, [0])
    with (
        patch.object(scan_deskew, "convert_from_path", return_value=[Image.new("L", (10, 10))]),
        patch.object(scan_deskew, "_render_dpi", return_value=150),
        patch.object(scan_deskew.subprocess, "run", side_effect=subprocess.TimeoutExpired("tesseract", 1)),
        pytest.raises(subprocess.TimeoutExpired),
    ):
        straighten_pages(str(source), str(tmp_path / "out.pdf"), language="eng", scan_pages=[0], timeout=60)
