"""Separator sheets with a QR code: printing them and finding them in a scan (#1484)."""

import importlib
import io
from unittest.mock import MagicMock, patch

import pytest
import segno
import zxingcpp
from fastapi.testclient import TestClient
from PIL import Image, ImageDraw, ImageFilter
from pypdf import PdfReader

from app.api import separator_sheets as separator_api
from app.utils.separator_codes import (
    PAYLOAD_PREFIX,
    find_separator_pages,
    is_separator_payload,
    render_sheet,
    separator_sheets_pdf,
)
from app.views import account

BODY = "Lorem ipsum dolor sit amet, consectetur adipiscing elit, sed do eiusmod tempor incididunt. " * 5


def _payloads(pdf: bytes) -> list[str]:
    from pdf2image import convert_from_bytes

    found = []
    for image in convert_from_bytes(pdf, dpi=100, grayscale=True):
        found.extend(code.text for code in zxingcpp.read_barcodes(image))
    return found


def _text_page(text: str = "Ein Brief") -> Image.Image:
    page = Image.new("L", (1240, 1754), 255)
    ImageDraw.Draw(page).text((100, 100), text, fill=0)
    return page


def _write_pdf(path, pages: list[Image.Image]) -> str:
    pages[0].save(path, format="PDF", save_all=True, append_images=pages[1:], resolution=150.0)
    return str(path)


@pytest.mark.unit
class TestSheets:
    def test_each_page_has_its_own_separator_code(self):
        pdf = separator_sheets_pdf(3, footer="DocuElevate · Trennblatt · nicht abheften")
        assert len(PdfReader(io.BytesIO(pdf)).pages) == 3
        payloads = _payloads(pdf)
        assert len(payloads) == 3 and len(set(payloads)) == 3
        for payload in payloads:
            assert payload.startswith(f"{PAYLOAD_PREFIX}1:")
            assert len(payload.rsplit(":", 1)[1]) == 12

    @pytest.mark.parametrize("count", [0, 101])
    def test_count_is_bounded(self, count):
        with pytest.raises(ValueError):
            separator_sheets_pdf(count, footer="x")

    def test_payload_check(self):
        assert is_separator_payload("DE-SEP:1:abcdefghijkl")
        assert not is_separator_payload("https://example.com")
        assert not is_separator_payload(None)


@pytest.mark.unit
class TestFindSeparatorPages:
    def test_finds_the_sheet_between_letters(self, tmp_path):
        path = _write_pdf(
            tmp_path / "stack.pdf", [_text_page(), render_sheet("abcdefghijkl", footer="x"), _text_page()]
        )
        assert find_separator_pages(path, 3) == {1}

    def test_survives_a_poor_scan(self, tmp_path):
        # Low resolution, slight skew and blur, as from a scanner's low-quality profile.
        sheet = render_sheet("abcdefghijkl", footer="x").convert("L")
        poor = sheet.resize((620, 877)).rotate(2, fillcolor=255, expand=False).filter(ImageFilter.GaussianBlur(0.8))
        path = _write_pdf(tmp_path / "poor.pdf", [_text_page(), poor])
        assert find_separator_pages(path, 2) == {1}

    def test_ignores_other_qr_codes(self, tmp_path):
        other = Image.new("L", (1240, 1754), 255)
        code = segno.make_qr("https://example.com")
        other.paste(Image.open(io.BytesIO(_png(code))).convert("L").resize((400, 400)), (400, 400))
        path = _write_pdf(tmp_path / "other.pdf", [_text_page(), other])
        assert find_separator_pages(path, 2) == set()

    def test_broken_pdf_gives_no_pages(self, tmp_path):
        path = tmp_path / "broken.pdf"
        path.write_bytes(b"%PDF-1.4 nonsense")
        assert find_separator_pages(str(path), 3) == set()

    def test_timeout_falls_back_to_nothing(self, tmp_path):
        path = _write_pdf(tmp_path / "stack.pdf", [render_sheet("abcdefghijkl", footer="x"), _text_page()])
        assert find_separator_pages(path, 2, timeout=0) == set()


def _png(code) -> bytes:
    out = io.BytesIO()
    code.save(out, kind="png", scale=10)
    return out.getvalue()


@pytest.mark.unit
class TestAnalysePdf:
    def test_code_separators_split_without_ai(self, tmp_path):
        from app.tasks.document_split import analyse_pdf

        path = _write_pdf(
            tmp_path / "stack.pdf",
            [_text_page(), render_sheet("abcdefghijkl", footer="x"), _text_page(), _text_page()],
        )
        # The scan's text layer has no TRENNBLATT word (e.g. poor OCR): only the code marks the sheet.
        with (
            patch("app.tasks.document_split.extract_page_texts", return_value=[BODY, "x", BODY, BODY]),
            patch("app.tasks.document_split.ai_split") as ai,
        ):
            values = analyse_pdf(path, use_ai=True, owner_allows_ai=True, ai_votes=2)
        ai.assert_not_called()
        assert values["status"] == "proposed"
        assert values["detail"] == "separator_codes"
        assert values["part_count"] == 2

    def test_scan_without_text_is_split_at_codes(self, tmp_path, monkeypatch):
        from app.config import settings
        from app.tasks.document_split import analyse_pdf

        monkeypatch.setattr(settings, "split_page_ocr_enabled", False)
        path = _write_pdf(
            tmp_path / "stack.pdf",
            [_text_page(), _text_page(), render_sheet("abcdefghijkl", footer="x"), _text_page()],
        )
        with patch("app.tasks.document_split.extract_page_texts", return_value=["", "", "", ""]):
            values = analyse_pdf(path)
        assert values["status"] == "proposed"
        assert values["detail"] == "separator_codes"
        assert values["part_count"] == 2

    def test_switch_off_skips_code_check(self, tmp_path, monkeypatch):
        from app.config import settings
        from app.tasks.document_split import analyse_pdf

        monkeypatch.setattr(settings, "split_separator_codes_enabled", False)
        with (
            patch("app.tasks.document_split.extract_page_texts", return_value=[BODY, BODY]),
            patch("app.tasks.document_split.find_separator_codes") as find,
        ):
            analyse_pdf(str(tmp_path / "x.pdf"), use_ai=False)
        find.assert_not_called()


@pytest.mark.integration
class TestPrintRoute:
    def test_download(self, client: TestClient):
        response = client.get("/api/separator-sheets.pdf?count=2")
        assert response.status_code == 200
        assert response.headers["content-type"] == "application/pdf"
        assert 'filename="trennblaetter.pdf"' in response.headers["content-disposition"]
        assert len(PdfReader(io.BytesIO(response.content)).pages) == 2

    @pytest.mark.parametrize("count", [0, 101, "x"])
    def test_invalid_count(self, client: TestClient, count):
        assert client.get(f"/api/separator-sheets.pdf?count={count}").status_code == 422

    @pytest.mark.parametrize("language,title", [("en", "Separator sheets"), ("de", "Trennblätter")])
    def test_account_page(self, client: TestClient, language: str, title: str):
        response = client.get("/account/separator-sheets", headers={"Accept-Language": language})
        assert response.status_code == 200
        sidebar = response.text.split('id="accountSidebarNav"', 1)[1].split("</nav>", 1)[0]
        link = sidebar.split('href="/account/separator-sheets"', 1)[1].split("</a>", 1)[0]
        assert 'aria-current="page"' in link and title in link
        assert 'action="/api/separator-sheets.pdf"' in response.text
        assert 'max="100"' in response.text


@pytest.mark.asyncio
async def test_print_route_requires_login():
    request = MagicMock(session={}, url="http://localhost/api/separator-sheets.pdf", headers={})
    try:
        with patch("app.auth.AUTH_ENABLED", True):
            guarded = importlib.reload(separator_api)
        response = await guarded.separator_sheets(request=request, count=1)
        assert response.status_code in (302, 401)
    finally:
        importlib.reload(separator_api)


@pytest.mark.asyncio
async def test_account_page_requires_login():
    request = MagicMock(session={}, url="http://localhost/account/separator-sheets")
    try:
        with patch("app.auth.AUTH_ENABLED", True):
            guarded = importlib.reload(account)
        response = await guarded.separator_sheets_page(request=request)
        assert response.status_code == 302 and response.headers["location"] == "/login"
    finally:
        importlib.reload(account)
