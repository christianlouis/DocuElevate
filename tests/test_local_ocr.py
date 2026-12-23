"""Local text recognition for photos (#1800): geometry, fallback after Tesseract, pinned models."""

from __future__ import annotations

import os
import sys
import types
from pathlib import Path
from unittest.mock import MagicMock, patch

import numpy as np
import pytest
from PIL import Image, ImageChops, ImageDraw, ImageFilter, ImageFont

from app.config import settings
from app.utils import local_ocr, ocr_provider, pinned_models
from app.utils.local_ocr import PhotoReader, TextLine

LETTER = [
    "Stadtwerke Musterstadt GmbH",
    "Rechnung Nr. 2026-104577 vom 03.11.2026",
    "Sehr geehrte Frau Beispiel,",
    "der Betrag von 94,21 EUR ist bis zum 17.11.2026 fällig.",
    "Bitte überweisen Sie ihn auf das unten genannte Konto.",
    "Mit freundlichen Grüßen",
]
GOOD = " ".join(LETTER) * 2


def _page(*, photo: bool) -> Image.Image:
    """An invented letter, as a clean scan or photographed at an angle in uneven light."""
    page = Image.new("L", (900, 1200), 255)
    draw = ImageDraw.Draw(page)
    font = ImageFont.load_default(size=24)
    for row, line in enumerate(LETTER):
        draw.text((80, 120 + row * 60), line, fill=0, font=font)
    if not photo:
        return page.convert("RGB")
    shade = Image.linear_gradient("L").resize(page.size).point(lambda v: 90 + v * 165 // 255)
    page = ImageChops.multiply(page.filter(ImageFilter.GaussianBlur(0.8)), shade)
    corners = (-50, -40, 20, 1250, 940, 1215, 890, -60)
    return page.transform(page.size, Image.Transform.QUAD, corners, Image.Resampling.BICUBIC, fillcolor=50).convert(
        "RGB"
    )


# ── Finding lines ────────────────────────────────────────────────────────────


def test_marks_are_separated_by_connection_not_by_position():
    mask = np.zeros((9, 12), dtype=bool)
    mask[1:4, 1:3] = True  # block
    mask[4, 3] = True  # touches it diagonally
    mask[1:8, 9] = True  # a "U": two arms that only meet at the bottom
    mask[1:8, 6] = True
    mask[7, 6:10] = True
    found = sorted(len(ys) for ys, _ in local_ocr._label_components(mask))
    assert found == [7, 7 + 7 + 2]
    assert local_ocr._label_components(np.zeros((3, 3), dtype=bool)) == []


def test_component_labels_match_a_flood_fill():
    rng = np.random.default_rng(3)
    mask = rng.random((40, 50)) < 0.4
    seen, expected = np.zeros_like(mask), []
    for start in zip(*np.nonzero(mask), strict=True):
        if seen[start]:
            continue
        stack, size = [start], 0
        seen[start] = True
        while stack:
            y, x = stack.pop()
            size += 1
            for ny in range(max(0, y - 1), min(40, y + 2)):
                for nx in range(max(0, x - 1), min(50, x + 2)):
                    if mask[ny, nx] and not seen[ny, nx]:
                        seen[ny, nx] = True
                        stack.append((ny, nx))
        expected.append(size)
    assert sorted(len(ys) for ys, _ in local_ocr._label_components(mask)) == sorted(expected)


@pytest.mark.parametrize("angle", [0, 8, -8, 90])
def test_a_line_box_follows_the_angle_of_the_text(angle):
    canvas = Image.new("L", (400, 400))
    ImageDraw.Draw(canvas).rectangle((100, 190, 299, 209), fill=255)
    ys, xs = np.nonzero(np.asarray(canvas.rotate(angle)) > 127)
    corners, width, height = local_ocr._line_box(ys, xs)
    long, short = (height, width) if angle == 90 else (width, height)
    assert long == pytest.approx(200 + 29, abs=5)  # 200 x 20, widened by 14.5 on every side
    assert short == pytest.approx(20 + 29, abs=5)
    assert corners.mean(axis=0) == pytest.approx([200, 200], abs=2)
    # The first corner is the top left one, whatever the angle.
    assert corners[0][0] < corners[1][0] and corners[0][1] < corners[3][1]


def test_specks_are_not_lines():
    assert local_ocr._line_box(np.array([5]), np.array([5])) is None


def _line(text: str, x: float, y: float, tilt: float = 0.0, width: float = 200) -> TextLine:
    y += x * tilt
    return TextLine(
        text, 0.9, np.array([[x, y], [x + width, y + width * tilt], [x + width, y + 20 + width * tilt], [x, y + 20]])
    )


def test_columns_of_a_table_end_up_in_one_line_also_when_the_page_is_tilted():
    for tilt in (0.0, 0.1, -0.1):
        lines = [
            _line("66,77", 600, 100, tilt),
            _line("Strom", 50, 100, tilt),
            _line("Summe", 50, 130, tilt),
            _line("79,17", 600, 130, tilt),
        ]
        assert local_ocr.lines_to_text(lines) == "Strom 66,77\nSumme 79,17"
    assert local_ocr.lines_to_text([]) == ""


def test_uneven_light_marks_photos_only():
    assert local_ocr.light_is_uneven(_page(photo=True))
    assert not local_ocr.light_is_uneven(_page(photo=False))
    assert not local_ocr.light_is_uneven(_page(photo=False).point(lambda v: 60 + v * 150 // 255))  # grey scan
    assert not local_ocr.light_is_uneven(Image.new("RGB", (30, 30)))


# ── Reading, with stand-ins for the two models ───────────────────────────────


class _FakeSession:
    """Detection marks dark pixels; recognition writes "ab b" for every line."""

    def __init__(self, path: str, options: object, providers: list[str]) -> None:
        assert providers == ["CPUExecutionProvider"]
        self.detects = "detection" in path

    def get_inputs(self) -> list[types.SimpleNamespace]:
        return [types.SimpleNamespace(name="x")]

    def run(self, _outputs: object, feed: dict) -> list:
        values = feed["x"]
        assert values.dtype == np.float32
        if self.detects:
            assert values.shape[2] % 32 == 0 and values.shape[3] % 32 == 0
            return [(values.mean(axis=1, keepdims=True) < -1).astype(np.float32)]
        assert values.shape[1:3] == (3, 48)
        scores = np.zeros((values.shape[0], 7, 4), dtype=np.float32)
        # Twice "a", nothing, "b", space, "b" twice: repeats collapse.
        for step, label in enumerate((1, 1, 0, 2, 3, 2, 2)):
            scores[:, step, label] = 0.95
        return [scores]


@pytest.fixture
def fake_reader(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> PhotoReader:
    """A reader with the real image code and stand-ins for the models."""
    fake_ort = types.ModuleType("onnxruntime")
    fake_ort.SessionOptions = types.SimpleNamespace  # type: ignore[attr-defined]
    fake_ort.InferenceSession = _FakeSession  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "onnxruntime", fake_ort)
    monkeypatch.setattr(settings, "local_embedding_threads", 2)
    description = tmp_path / "recognition" / local_ocr._MODELS["recognition"][1][:12] / "inference.yml"
    description.parent.mkdir(parents=True)
    description.write_text("PostProcess:\n  character_dict: [a, b]\n", encoding="utf-8")
    return PhotoReader(tmp_path)


def test_lines_are_found_cut_out_and_decoded(fake_reader):
    page = Image.new("RGB", (800, 600), "white")
    draw = ImageDraw.Draw(page)
    for top in (100, 300):
        draw.rectangle((80, top, 500, top + 20), fill="black")
    assert fake_reader.read_page(page) == "ab b\nab b"
    assert fake_reader.read_page(Image.new("RGB", (800, 600), "white")) == ""


def test_a_page_on_its_side_is_turned_until_it_can_be_read(fake_reader):
    readings = iter([0.3, 0.4, 0.95, 0.2])
    fake_reader.read = lambda _page: [TextLine(f"certainty {(c := next(readings))}", c, np.zeros((4, 2)))]
    assert fake_reader.read_page(Image.new("RGB", (100, 100))) == "certainty 0.95"
    fake_reader.read = lambda _page: [TextLine("noise", 0.3, np.zeros((4, 2)))]
    assert fake_reader.read_page(Image.new("RGB", (100, 100))) == ""


def test_a_page_with_countless_marks_stays_bounded(fake_reader, monkeypatch):
    monkeypatch.setattr(local_ocr, "_MAX_BOXES", 3)
    page = Image.new("RGB", (800, 800), "white")
    for top in range(50, 750, 100):
        ImageDraw.Draw(page).rectangle((80, top, 500, top + 20), fill="black")
    assert len(fake_reader.find_lines(page)) == 3


def test_missing_onnxruntime_gives_a_clear_error(tmp_path, monkeypatch):
    monkeypatch.setitem(sys.modules, "onnxruntime", None)
    with pytest.raises(local_ocr.LocalOcrError, match="requirements-local-ai.txt"):
        PhotoReader(tmp_path)


def test_a_model_with_the_wrong_checksum_is_never_loaded(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "local_ocr_dir", str(tmp_path))
    response = MagicMock(status_code=200)
    response.__enter__.return_value = response
    response.iter_content.return_value = iter([b"something else"])
    local_ocr.reset_for_tests()
    with (
        patch.object(pinned_models.requests, "get", return_value=response) as get,
        patch.object(local_ocr, "PhotoReader") as reader,
        pytest.raises(local_ocr.LocalOcrError, match="Checksum"),
    ):
        local_ocr.get_reader()
    reader.assert_not_called()
    assert "/resolve/e6f4fa85f00e168c862bc462aebca69eef9b3d3d/" in get.call_args.args[0]
    assert not [path for path in tmp_path.rglob("*") if path.suffix in (".onnx", ".part")]


def test_an_unreachable_model_server_is_a_model_error(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "local_ocr_dir", str(tmp_path))
    with (
        patch.object(pinned_models.requests, "get", side_effect=pinned_models.requests.ConnectionError),
        pytest.raises(local_ocr.LocalOcrError, match="ConnectionError"),
    ):
        local_ocr.ensure_model_files()


# ── The fallback after Tesseract ─────────────────────────────────────────────


@pytest.fixture
def second_reader(monkeypatch: pytest.MonkeyPatch) -> MagicMock:
    """Switch the fallback on and stand in for the photo engine."""
    monkeypatch.setattr(settings, "ocr_photo_fallback", True)
    reader = MagicMock()
    reader.read_page.return_value = GOOD
    monkeypatch.setattr(local_ocr, "get_reader", lambda: reader)
    return reader


def test_a_clean_scan_goes_through_tesseract_only(second_reader):
    fallback = ocr_provider.PhotoFallback()
    assert fallback.read_again(_page(photo=False), GOOD) is None
    second_reader.read_page.assert_not_called()
    assert (fallback.tried, fallback.replaced) == (0, 0)


def test_a_photo_is_read_again_although_the_words_look_fine(second_reader):
    fallback = ocr_provider.PhotoFallback()
    assert fallback.read_again(_page(photo=True), " ".join(LETTER[2:5])) == GOOD
    assert fallback.replaced == 1


@pytest.mark.parametrize("bad", ["", "x7 ~~ ii1 vvvw lkjh qwrt zxcv " * 12])
def test_empty_or_unreadable_text_is_read_again(second_reader, bad):
    assert ocr_provider.PhotoFallback().read_again(_page(photo=False), bad) == GOOD


def test_tesseract_wins_a_tie_and_against_nonsense(second_reader):
    fallback = ocr_provider.PhotoFallback()
    assert fallback.read_again(_page(photo=True), GOOD) is None
    second_reader.read_page.return_value = "x7 ~~ ii1 vvvw lkjh qwrt zxcv " * 40
    assert fallback.read_again(_page(photo=True), GOOD) is None
    second_reader.read_page.return_value = ""
    assert fallback.read_again(_page(photo=True), "") is None
    assert (fallback.tried, fallback.replaced) == (3, 0)


def test_the_fallback_is_off_by_default_and_bounded(second_reader, monkeypatch):
    fallback = ocr_provider.PhotoFallback()
    for _ in range(fallback.MAX_PAGES + 5):
        fallback.read_again(_page(photo=False), "")
    assert second_reader.read_page.call_count == fallback.MAX_PAGES
    assert type(settings).model_fields["ocr_photo_fallback"].default is False
    monkeypatch.setattr(settings, "ocr_photo_fallback", False)
    assert ocr_provider.PhotoFallback().read_again(_page(photo=True), "") is None


def test_missing_models_keep_the_text_and_are_not_asked_for_twice(monkeypatch):
    monkeypatch.setattr(settings, "ocr_photo_fallback", True)
    get = MagicMock(side_effect=local_ocr.LocalOcrError("no network"))
    monkeypatch.setattr(local_ocr, "get_reader", get)
    fallback = ocr_provider.PhotoFallback()
    assert fallback.read_again(_page(photo=True), "abc") is None
    assert fallback.read_again(_page(photo=True), "abc") is None
    get.assert_called_once()


def test_tesseract_provider_replaces_only_the_photo_page(second_reader, tmp_path):
    archive = MagicMock(active=False)
    with (
        patch("app.utils.ocr_language_manager.ensure_tesseract_languages", return_value=[]),
        patch.object(ocr_provider, "_iter_pdf_pages", lambda *a, **k: iter_pages()),
        patch("pytesseract.image_to_string", side_effect=[GOOD, "Sehr geehrte"]),
    ):

        def iter_pages():
            yield _page(photo=False)
            yield _page(photo=True)

        second_reader.read_page.return_value = "Text of the photo. " * 20
        result = ocr_provider.TesseractOCRProvider().process(str(tmp_path / "a.pdf"), archive=archive)
    assert result.text == GOOD + "\n" + "Text of the photo. " * 20
    assert result.metadata == {"photo_pages": 1}
    archive.close.assert_called_once()  # its positions would belong to the wrong text


def test_rapidocr_can_be_chosen_as_an_engine(second_reader, monkeypatch):
    monkeypatch.setattr(settings, "ocr_providers", "rapidocr")
    (provider,) = ocr_provider.get_ocr_providers(language="deu")
    with patch.object(ocr_provider, "_iter_pdf_pages", lambda *a, **k: (p for p in [_page(photo=True)] * 2)):
        result = provider.process("letter.pdf")
    assert (result.provider, result.text) == ("rapidocr", f"{GOOD}\n{GOOD}")


def test_no_page_leaves_the_machine_with_rapidocr():
    from app.utils.ai_consent import CLOUD_OCR_PROVIDERS

    assert "rapidocr" in ocr_provider.KNOWN_OCR_PROVIDERS
    assert "rapidocr" not in CLOUD_OCR_PROVIDERS


@pytest.mark.skipif(
    not os.environ.get("LOCAL_OCR_TEST_DIR"),
    reason="set LOCAL_OCR_TEST_DIR to run against the real models (downloads 13 MB once)",
)
def test_real_models_read_scan_photo_and_turned_page(monkeypatch):  # pragma: no cover
    """Runs the real pinned models, with their real checksums."""
    import difflib

    pytest.importorskip("onnxruntime")
    monkeypatch.setattr(settings, "local_ocr_dir", os.environ["LOCAL_OCR_TEST_DIR"])
    local_ocr.reset_for_tests()
    reader = local_ocr.get_reader()
    noisy = _page(photo=False).rotate(1.5, fillcolor="white")
    pixels = np.asarray(noisy).astype(int) + np.random.default_rng(1).normal(0, 20, (1200, 900, 1)).astype(int)
    poor = Image.fromarray(np.clip(pixels, 0, 255).astype(np.uint8))
    turned = _page(photo=True).rotate(270, expand=True)
    for page in (_page(photo=False), poor, _page(photo=True), turned):
        text = reader.read_page(page)
        assert difflib.SequenceMatcher(None, "\n".join(LETTER), text, autojunk=False).ratio() > 0.95, text
    local_ocr.reset_for_tests()
