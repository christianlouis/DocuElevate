"""Safe handling and input classification for PDF inputs."""

import re
from typing import BinaryIO

import pypdf
from pypdf import PasswordType
from pypdf.errors import FileNotDecryptedError, PdfReadError

from app.utils.i18n import translate

ENCRYPTED_PDF_ERROR_CODE = "encrypted_pdf_password_required"
ENCRYPTED_PDF_MESSAGE = "This PDF is password-protected. Enter the password to unlock it."

INVALID_PDF_ERROR_CODE = "invalid_pdf_stream"
INVALID_PDF_MESSAGE = (
    "This PDF is incomplete or malformed and could not be read. "
    "The original file was retained. Upload a complete PDF, then start processing again."
)
ZIP_PDF_ERROR_CODE = "zip_instead_of_pdf"
ZIP_PDF_MESSAGE = translate("pdf.zip_instead_of_pdf")
XML_PDF_ERROR_CODE = "xml_instead_of_pdf"
XML_PDF_MESSAGE = translate("pdf.xml_instead_of_pdf")
#: A web page, an error message or another file that only carries the name of a PDF.
NOT_A_PDF_ERROR_CODE = "not_a_pdf"
NOT_A_PDF_MESSAGE = translate("pdf.not_a_pdf")
EMPTY_PDF_ERROR_CODE = "pdf_without_pages"
EMPTY_PDF_MESSAGE = translate("pdf.without_pages")
PDF_PARSER_LIMIT_ERROR_CODE = "pdf_parser_limit"
PDF_PARSER_LIMIT_MESSAGE = (
    "This PDF exceeded the parser safety limit and could not be processed. "
    "The original file was retained. Simplify the PDF, then start processing again."
)
#: A page that is too large for text recognition. Set by the OCR step, not by the check of the upload.
PAGE_TOO_LARGE_MESSAGE = translate("pdf.page_too_large")

PERMANENT_PDF_ERRORS = {
    INVALID_PDF_ERROR_CODE: INVALID_PDF_MESSAGE,
    PDF_PARSER_LIMIT_ERROR_CODE: PDF_PARSER_LIMIT_MESSAGE,
    XML_PDF_ERROR_CODE: XML_PDF_MESSAGE,
    ZIP_PDF_ERROR_CODE: ZIP_PDF_MESSAGE,
    NOT_A_PDF_ERROR_CODE: NOT_A_PDF_MESSAGE,
    EMPTY_PDF_ERROR_CODE: EMPTY_PDF_MESSAGE,
}

_PROBE_BYTES = 8192
_HTML_PREFIXES = (b"<!doctype html", b"<html")
_MIME_HEADER_PREFIXES = (b"mime-version:", b"content-type:", b"content-transfer-encoding:")
_DIAGNOSTICS = {
    "zip": "zip_payload",
    "html": "html_or_xml_payload",
    "xml": "html_or_xml_payload",
    "mime_wrapped": "mime_wrapped_payload",
    "base64_pdf": "base64_encoded_pdf",
}


class EncryptedPdfPasswordRequiredError(Exception):
    """Raised when a PDF cannot be opened without a user password."""

    def __init__(self, message: str = ENCRYPTED_PDF_MESSAGE, *, protection: str | None = None) -> None:
        super().__init__(message)
        self.protection = protection


# Only these display codes may cross the parser boundary. PDF encryption
# dictionaries themselves contain secret material and must never be logged.
_PROTECTION = {
    f"{cipher}-{bits}-{metadata}": {"cipher": cipher, "bits": bits, "metadata_encrypted": encrypted}
    for cipher, bits in (("AES", 128), ("AES", 256), ("RC4", 40), ("RC4", 128))
    for metadata, encrypted in (("yes", True), ("no", False), ("unknown", None))
}


def protection_summary(code: str | None) -> dict[str, object] | None:
    """Return display properties only. A key length never measures password strength."""
    return _PROTECTION.get(code) if code else None


def _protection_code(reader: pypdf.PdfReader) -> str | None:
    """Describe the declared protection of this PDF, without opening it again."""
    try:
        info = reader.trailer["/Encrypt"]
        if info.get("/Filter") != "/Standard":
            return None
        version = info.get("/V")
        length = info.get("/Length", 40 if version in (1, 2) else None)
        if version in (1, 2):
            if length not in (40, 128) or (version == 1 and length != 40):
                return None
            return f"RC4-{int(length)}-yes"
        # A document can declare different protections for text and streams.
        # Avoid a single verdict when the declarations differ or are incomplete.
        name = info.get("/StmF")
        if not name or name == "/Identity" or name != info.get("/StrF") or info.get("/EFF", name) != name:
            return None
        method = info["/CF"][name].get("/CFM")
        algorithms = {(4, "/AESV2"): ("AES", 128), (5, "/AESV3"): ("AES", 256), (4, "/V2"): ("RC4", 128)}
        algorithm = algorithms.get((version, method))
        if not algorithm or length != algorithm[1]:
            return None
        flag = info.get("/EncryptMetadata", True)
        value = getattr(flag, "value", flag)
        metadata = "yes" if value is True else "no" if value is False else "unknown"
        return f"{algorithm[0]}-{algorithm[1]}-{metadata}"
    except Exception:
        # A malformed or unsupported declaration never changes the password-required state.
        return None


class PdfInputClassificationError(PdfReadError):
    """Raised when a file is definitively a wrapper or non-PDF payload."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def _prefix_kind(prefix: bytes) -> str | None:
    """Keep the parser's tolerance for short prefixes, except for known non-PDF formats."""
    if prefix.startswith(b"PK\x03\x04"):
        return "zip"
    stripped = prefix.lstrip().removeprefix(b"\xef\xbb\xbf").lstrip()
    normalized = stripped.lower()
    if normalized.startswith((*_HTML_PREFIXES, b"<svg")):
        return "html"
    if normalized.startswith(b"<?xml"):
        root = normalized.partition(b"?>")[2].lstrip()
        return "html" if root.startswith(_HTML_PREFIXES) else "xml"
    if b"%pdf-" in normalized[:1024]:
        return None

    header = prefix[:4096].lstrip(b" \t\r\n")
    has_mime_header = header.lower().startswith(_MIME_HEADER_PREFIXES)
    if has_mime_header and (b"\r\n\r\n" in header or b"\n\n" in header):
        return "mime_wrapped"

    compact = b"".join(prefix.split())
    if compact.startswith(b"JVBERi0"):  # Base64 prefix for %PDF-
        return "base64_pdf"

    # A bare tag is not a parser diagnostic. Only a potential invoice root
    # warrants reading more for syntax_of() during intake or inventory.
    if match := re.match(rb"<(?:[\w.-]+:)?([\w.-]+)(?=[\s/>])", stripped):
        from app.utils.einvoice import ROOTS

        if match[1].decode("ascii") in ROOTS:
            return "possible_invoice"
    return None


def is_not_a_pdf(path: str) -> bool:
    """Return whether a file named .pdf holds no PDF at all, also not an encoded or wrapped one."""
    with open(path, "rb") as file_obj:
        prefix = file_obj.read(_PROBE_BYTES)
    if b"%pdf-" in prefix.lower() or _prefix_kind(prefix) in ("base64_pdf", "mime_wrapped"):
        return False
    return bool(prefix)


def classify_pdf_input(file_obj: BinaryIO) -> str | None:
    """Return the parser diagnostic from a bounded probe and restore the stream position."""
    position = file_obj.tell()
    try:
        file_obj.seek(0)
        kind = _prefix_kind(file_obj.read(_PROBE_BYTES))
        return _DIAGNOSTICS.get(kind) if kind else None
    finally:
        file_obj.seek(position)


def mislabelled_pdf_kind(file_obj: BinaryIO) -> str | None:
    """Classify a stored PDF for intake or the CLI. Only invoice detection reads beyond 8 KiB."""
    position = file_obj.tell()
    try:
        file_obj.seek(0)
        prefix = file_obj.read(_PROBE_BYTES)
        kind = _prefix_kind(prefix)
        if kind not in ("xml", "possible_invoice"):
            return kind

        from app.utils.einvoice import MAX_XML_BYTES, syntax_of

        fallback = "other_xml" if kind == "xml" else None
        if len(prefix) > MAX_XML_BYTES:
            return fallback
        if len(prefix) == _PROBE_BYTES:
            prefix += file_obj.read(MAX_XML_BYTES + 1 - len(prefix))
        return "einvoice_xml" if syntax_of(prefix) else fallback
    finally:
        file_obj.seek(position)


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
        raise EncryptedPdfPasswordRequiredError(protection=_protection_code(reader)) from exc

    if password_type == PasswordType.NOT_DECRYPTED:
        raise EncryptedPdfPasswordRequiredError(protection=_protection_code(reader))
    return reader
