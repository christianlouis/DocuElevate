"""Focused tests for conservative PDF input classification."""

import base64
from io import BytesIO

from app.utils.pdf_security import classify_pdf_input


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
