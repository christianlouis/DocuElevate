"""Safe handling and input classification for PDF inputs."""

import base64
from typing import BinaryIO

import pypdf
from pypdf import PasswordType
from pypdf.errors import FileNotDecryptedError, PdfReadError

ENCRYPTED_PDF_ERROR_CODE = "encrypted_pdf_password_required"
ENCRYPTED_PDF_MESSAGE = (
    "This PDF is password-protected. Upload an unprotected copy, then start processing again. "
    "The original file was retained and was not sent to OCR or AI services."
)

INVALID_PDF_ERROR_CODE = "invalid_pdf_stream"
INVALID_PDF_MESSAGE = (
    "This PDF is incomplete or malformed and could not be read. "
    "The original file was retained. Upload a complete PDF, then start processing again."
)
PDF_PARSER_LIMIT_ERROR_CODE = "pdf_parser_limit"
PDF_PARSER_LIMIT_MESSAGE = (
    "This PDF exceeded the parser safety limit and could not be processed. "
    "The original file was retained. Simplify the PDF, then start processing again."
)

_PDF_SIGNATURE = b"%pdf-"
_HTML_OR_XML_PREFIXES = (b"<!doctype html", b"<html", b"<?xml", b"<svg")
_MIME_HEADER_PREFIXES = (b"mime-version:", b"content-type:", b"content-transfer-encoding:")


class EncryptedPdfPasswordRequiredError(Exception):
    """Raised when a PDF cannot be opened without a user password."""


class PdfInputClassificationError(PdfReadError):
    """Raised when a file is definitively a wrapper or non-PDF payload."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def classify_pdf_input(file_obj: BinaryIO) -> str | None:
    """Return a diagnostic for definite mislabelled or wrapped PDF input.

    The probe is intentionally conservative and restores the stream position.
    It does not repair or rewrite bytes; the normal pypdf parser remains the
    authority for valid PDFs and malformed PDF streams.
    """
    position = file_obj.tell()
    try:
        file_obj.seek(0)
        prefix = file_obj.read(8192)
    finally:
        file_obj.seek(position)

    normalized = prefix.lstrip(b" \t\r\n\xef\xbb\xbf").lower()
    if normalized.startswith(_HTML_OR_XML_PREFIXES):
        return "html_or_xml_payload"
    if b"%pdf-" in normalized[:1024]:
        return None

    header = prefix[:4096].lstrip(b" \t\r\n")
    has_mime_header = header.lower().startswith(_MIME_HEADER_PREFIXES)
    if has_mime_header and (b"\r\n\r\n" in header or b"\n\n" in header):
        return "mime_wrapped_payload"

    compact = b"".join(prefix.split())
    if len(compact) >= 8 and compact.lower().startswith(b"jvberi0"):
        try:
            decoded = base64.b64decode(compact, validate=True)
        except ValueError:
            decoded = b""
        if decoded.lstrip(b" \t\r\n").lower().startswith(_PDF_SIGNATURE):
            return "base64_encoded_pdf"
    return None


def open_pdf_reader(file_obj: BinaryIO) -> pypdf.PdfReader:
    """Open a PDF, accepting owner-password-only files with an empty user password."""
    classification = classify_pdf_input(file_obj)
    if classification:
        raise PdfInputClassificationError(classification)
    reader = pypdf.PdfReader(file_obj)
    if not reader.is_encrypted:
        return reader

    try:
        password_type = reader.decrypt("")
    except FileNotDecryptedError as exc:
        raise EncryptedPdfPasswordRequiredError(ENCRYPTED_PDF_MESSAGE) from exc

    if password_type == PasswordType.NOT_DECRYPTED:
        raise EncryptedPdfPasswordRequiredError(ENCRYPTED_PDF_MESSAGE)
    return reader
