"""What a file really is, told from its content instead of its name.

Mail programs, shops and scanners save web pages, error messages or Word documents under the name ``.pdf``. The MIME
type found here is stored with the document, shown on its page, and decides how the file becomes a PDF.
"""

from __future__ import annotations

import re
import zipfile

import filetype
import puremagic

from app.utils.i18n import translate

PDF = "application/pdf"
TEXT = "text/plain"
HTML = "text/html"
XML = "application/xml"
ZIP = "application/zip"
UNKNOWN = "application/octet-stream"
APPLE_FILE = "application/applefile"
INDESIGN = "application/x-indesign"

_OOXML = "application/vnd.openxmlformats-officedocument."
_ODF = "application/vnd.oasis.opendocument."
_PROBE_BYTES = 8192
_MAX_OLE_BYTES = 50 * 1024 * 1024
_PDF_OBJECT = re.compile(rb"\b\d+ \d+ obj\b")
_OLE = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"

_SIGNATURES = (
    (b"\x00\x05\x16\x00", APPLE_FILE),
    (b"\x00\x05\x16\x07", APPLE_FILE),
    (b"\x06\x06\xed\xf5\xd8\x1d\x46\xe5\xbd\x31\xef\xe7\xfe\x74\xb7\x1d", INDESIGN),
    (b"{\\rtf", "application/rtf"),
)
_OOXML_FOLDERS = (
    ("word/", f"{_OOXML}wordprocessingml.document"),
    ("xl/", f"{_OOXML}spreadsheetml.sheet"),
    ("ppt/", f"{_OOXML}presentationml.presentation"),
)
_OLE_STREAMS = (
    ("WordDocument", "application/msword"),
    ("Workbook", "application/vnd.ms-excel"),
    ("PowerPoint Document", "application/vnd.ms-powerpoint"),
)

#: Real documents under a wrong name. They become a PDF without asking.
_AUTOMATIC = {
    f"{_OOXML}wordprocessingml.document": ".docx",
    f"{_OOXML}spreadsheetml.sheet": ".xlsx",
    f"{_OOXML}presentationml.presentation": ".pptx",
    f"{_ODF}text": ".odt",
    f"{_ODF}spreadsheet": ".ods",
    f"{_ODF}presentation": ".odp",
    "application/msword": ".doc",
    "application/vnd.ms-excel": ".xls",
    "application/vnd.ms-powerpoint": ".ppt",
    "application/rtf": ".rtf",
    "image/jpeg": ".jpg",
    "image/png": ".png",
    "image/tiff": ".tiff",
    "image/gif": ".gif",
    "image/bmp": ".bmp",
    "image/webp": ".webp",
}
#: Under the name of a PDF these are mostly error or sign-in pages, so a person decides.
_ON_REQUEST = {TEXT: ".txt", HTML: ".html"}

_LABELS = {
    PDF: "pdf",
    TEXT: "text",
    HTML: "html",
    XML: "xml",
    ZIP: "zip",
    APPLE_FILE: "apple",
    INDESIGN: "indesign",
    "application/msword": "word",
    "application/vnd.ms-excel": "excel",
    "application/vnd.ms-powerpoint": "powerpoint",
    f"{_OOXML}wordprocessingml.document": "word",
    f"{_OOXML}spreadsheetml.sheet": "excel",
    f"{_OOXML}presentationml.presentation": "powerpoint",
}


def _archive_type(path: str) -> str:
    """Tell Word, Excel, PowerPoint and OpenDocument files from an ordinary ZIP archive."""
    try:
        with zipfile.ZipFile(path) as archive:
            names = archive.namelist()
            if "[Content_Types].xml" in names:
                for folder, mime_type in _OOXML_FOLDERS:
                    if any(name.startswith(folder) for name in names):
                        return mime_type
            if "mimetype" in names and archive.getinfo("mimetype").file_size < 200:
                declared = archive.read("mimetype").decode("ascii", "ignore").strip()
                if declared in _AUTOMATIC:
                    return declared
    except (zipfile.BadZipFile, OSError, RuntimeError, NotImplementedError, ValueError):
        pass
    return ZIP


def _ole_type(path: str) -> str:
    """Tell the older Office formats apart by the names of their streams."""
    with open(path, "rb") as source:
        content = source.read(_MAX_OLE_BYTES)
    for stream, mime_type in _OLE_STREAMS:
        if stream.encode("utf-16-le") in content:
            return mime_type
    return UNKNOWN


def _is_text(probe: bytes) -> bool:
    """Accept readable text only: no control characters, and letters that one common encoding explains."""
    if not probe.strip() or any(byte < 32 and byte not in b"\t\n\r\f\x1b" for byte in probe):
        return False
    try:
        probe.decode("utf-8")
        return True
    except UnicodeDecodeError as error:
        if error.start >= len(probe) - 3:  # the probe ends inside a character
            return True
    # Old Windows text has single accented letters between plain ones; binary data has many high bytes.
    return sum(byte >= 128 for byte in probe) < len(probe) * 0.15


def detect_content_type(path: str) -> str | None:
    """Return the MIME type that the content of *path* shows, or None when it is not recognised.

    An encoded or cut-off PDF counts as a PDF. The name of the file plays no part.
    """
    from app.utils.pdf_security import _prefix_kind

    try:
        with open(path, "rb") as source:
            probe = source.read(_PROBE_BYTES)
    except OSError:
        return None
    if not probe:
        return None
    for signature, mime_type in _SIGNATURES:
        if probe.startswith(signature):
            return mime_type
    if probe.startswith(_OLE):
        return _ole_type(path)
    kind = _prefix_kind(probe)
    if kind == "zip":
        return _archive_type(path)
    if kind in ("base64_pdf", "mime_wrapped"):
        return PDF
    if kind in ("xml", "possible_invoice"):
        return XML
    if kind == "html":
        return "image/svg+xml" if probe.lstrip().lower().startswith(b"<svg") else HTML
    if b"%PDF-" in probe or _PDF_OBJECT.search(probe):  # a damaged PDF may have lost its first line
        return PDF
    if guess := filetype.guess(probe):
        return str(guess.mime)
    if _is_text(probe):
        # A page saved without its frame still starts with a tag, for example the HTML part of a mail.
        start = probe.lstrip().lower()
        return HTML if start.startswith((b"<head", b"<body", b"<div", b"<p>", b"<p ", b"<table", b"<br")) else TEXT
    try:
        matches = puremagic.magic_file(path)
    except (puremagic.PureError, ValueError, OSError):
        return None
    return next((match.mime_type for match in matches if match.mime_type and match.confidence >= 0.8), None)


def conversion_extension(mime_type: str | None, *, requested: bool = False) -> str | None:
    """Return the extension under which a file of *mime_type* can be converted to PDF, or None.

    Args:
        mime_type: The type found by :func:`detect_content_type`.
        requested: A person asked for the conversion. Text and web pages are converted only then.
    """
    extension = _AUTOMATIC.get(mime_type or "")
    if extension is None and requested:
        extension = _ON_REQUEST.get(mime_type or "")
    return extension


def converts_on_request(mime_type: str | None) -> bool:
    """Return whether a person can have a file of this type under the name of a PDF converted."""
    return (mime_type or "") in _ON_REQUEST


def kind_key(mime_type: str | None) -> str:
    """Return the key of the text that names a MIME type in plain words, or "" when there is none."""
    key = _LABELS.get(mime_type or "") or ("image" if (mime_type or "").startswith("image/") else "")
    return f"file_kind.{key}" if key else ""


def kind_label(mime_type: str | None, locale: str) -> str:
    """Name a MIME type in plain words together with the type itself, for example "Web page (text/html)"."""
    key = kind_key(mime_type)
    return f"{translate(key, locale)} ({mime_type})" if key else mime_type or ""
