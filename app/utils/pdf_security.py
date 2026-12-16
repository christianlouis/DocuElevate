"""Safe handling and input classification for PDF inputs."""

from typing import BinaryIO

import pypdf
from pypdf import PasswordType
from pypdf.errors import FileNotDecryptedError, PdfReadError

ENCRYPTED_PDF_ERROR_CODE = "encrypted_pdf_password_required"
ENCRYPTED_PDF_MESSAGE = "This PDF is password-protected. Enter the password to unlock it."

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

_HTML_OR_XML_PREFIXES = (b"<!doctype html", b"<html", b"<?xml", b"<svg")
_MIME_HEADER_PREFIXES = (b"mime-version:", b"content-type:", b"content-transfer-encoding:")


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
    if compact.startswith(b"JVBERi0"):  # Base64 prefix for %PDF-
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
        raise EncryptedPdfPasswordRequiredError(protection=_protection_code(reader)) from exc

    if password_type == PasswordType.NOT_DECRYPTED:
        raise EncryptedPdfPasswordRequiredError(protection=_protection_code(reader))
    return reader
