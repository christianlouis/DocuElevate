"""Focused tests for conservative PDF input classification."""

import base64
from io import BytesIO
from pathlib import Path
from zipfile import ZIP_STORED, ZipFile

import pytest

from app.utils.pdf_security import classify_pdf_input, mislabelled_pdf_kind


def test_stored_pdf_does_not_hide_the_zip_header() -> None:
    stream = BytesIO()
    with ZipFile(stream, "w", compression=ZIP_STORED) as archive:
        archive.writestr("scan.pdf", b"%PDF-1.7\n")
    assert b"%PDF-" in stream.getvalue()[:1024]
    position = stream.tell()
    assert classify_pdf_input(stream) == "zip_payload"
    assert mislabelled_pdf_kind(stream) == "zip"
    assert stream.tell() == position


@pytest.mark.parametrize(
    ("prefix", "kind"),
    [
        (b"PK\x03\x04", "zip"),
        (b"%PDF-1.7\n", None),
        (b" \nJVBE\r\nRi0xLjQ=", "base64_pdf"),
        (b"\xef\xbb\xbf \t<html>", "html"),
        (b"Content-Transfer-Encoding: base64\r\n\r\nJVBERi0", "mime_wrapped"),
        (b"<div><p>Fragment</p></div>", None),
        (b'<?xml version="1.0"?>\n<html xmlns="http://www.w3.org/1999/xhtml">', "html"),
    ],
)
def test_non_xml_probe_reads_at_most_8_kib(prefix: bytes, kind: str | None) -> None:
    class Probe(BytesIO):
        def read(self, size: int = -1) -> bytes:
            assert 0 < size <= 8192 - self.tell()
            return super().read(size)

    stream = Probe(prefix + bytes(9000))
    stream.seek(3)
    assert mislabelled_pdf_kind(stream) == kind
    assert stream.tell() == 3


@pytest.mark.parametrize(
    "prefix", [b"Content-Type: application/pdf\r\n\r\n", b"<junk>\n", b'<Invoice xmlns="urn:ubl">']
)
def test_short_prefix_before_pdf_is_not_a_wrapper(prefix: bytes) -> None:
    stream = BytesIO(prefix + b"%PDF-1.7\n")
    assert classify_pdf_input(stream) is None
    assert mislabelled_pdf_kind(stream) is None


@pytest.mark.parametrize("data", [b"<div><p>Fragment</p></div>", b"<report/>", b"<Invoice/>", b"<Invoice"])
def test_bare_tags_alone_do_not_establish_xml(data: bytes) -> None:
    assert classify_pdf_input(BytesIO(data)) is None
    assert mislabelled_pdf_kind(BytesIO(data)) is None


@pytest.mark.parametrize("prefix", [b"<!doctype html>", b"<html>", b"<svg>", b'<?xml version="1.0"?>'])
def test_explicit_markup_precedes_embedded_pdf(prefix: bytes) -> None:
    assert classify_pdf_input(BytesIO(prefix + b"%PDF-1.7")) == "html_or_xml_payload"


def test_xml_and_html_keep_the_parser_diagnostic_but_use_different_routes() -> None:
    xml = BytesIO(b"\xef\xbb\xbf \t\r\n<?xml version='1.0'?><report>%PDF-</report>")
    assert classify_pdf_input(xml) == "html_or_xml_payload"
    assert mislabelled_pdf_kind(xml) == "other_xml"
    xhtml = BytesIO(b'\xef\xbb\xbf<?xml version="1.0"?>\r\n<html xmlns="http://www.w3.org/1999/xhtml"/>')
    assert classify_pdf_input(xhtml) == "html_or_xml_payload"
    assert mislabelled_pdf_kind(xhtml) == "html"
    assert mislabelled_pdf_kind(BytesIO(b"<!DOCTYPE html>")) == "html"


@pytest.mark.parametrize("name", ["xrechnung_ubl_debit.xml", "xrechnung_cii_transfer.xml"])
def test_invoice_confirmation_is_bounded_and_restores_position(name: str, monkeypatch: pytest.MonkeyPatch) -> None:
    xml = (Path(__file__).parent / "fixtures" / "einvoice" / name).read_bytes()
    bare = BytesIO(xml.split(b"?>", 1)[1] + b" " * 9000)
    assert classify_pdf_input(bare) is None
    assert mislabelled_pdf_kind(bare) == "einvoice_xml"
    stream = BytesIO(xml + b" " * 9000)
    stream.seek(9)
    assert mislabelled_pdf_kind(stream) == "einvoice_xml"
    assert stream.tell() == 9
    monkeypatch.setattr("app.utils.einvoice.MAX_XML_BYTES", 8192)
    assert mislabelled_pdf_kind(bare) is None
    assert mislabelled_pdf_kind(stream) == "other_xml"
    assert stream.tell() == 9


def test_classify_pdf_input_detects_html_xml_and_mime_wrappers():
    assert classify_pdf_input(BytesIO(b"\xef\xbb\xbf <!doctype html><body>error</body>")) == "html_or_xml_payload"
    assert classify_pdf_input(BytesIO(b"<?xml version='1.0'?><error/>")) == "html_or_xml_payload"
    assert (
        classify_pdf_input(BytesIO(b"Content-Type: application/pdf\r\n\r\n<html>error</html>"))
        == "mime_wrapped_payload"
    )


def test_classify_pdf_input_detects_base64_pdf_without_decoding_or_repairing():
    encoded = base64.b64encode(b"%PDF-1.7\ntruncated")
    assert classify_pdf_input(BytesIO(encoded)) == "base64_encoded_pdf"


def test_classify_pdf_input_leaves_true_pdf_and_near_head_signature_unclassified():
    valid_prefix = b"\n" * 700 + b"%PDF-1.7\n"
    stream = BytesIO(valid_prefix + b"1 0 obj\n")
    stream.seek(4)
    assert classify_pdf_input(stream) is None
    assert stream.tell() == 4
