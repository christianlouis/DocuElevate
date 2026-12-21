"""
Canonical file-type lists for DocuElevate uploads.

All file types listed here are supported by Gotenberg (the PDF-conversion service
used by DocuElevate) via its LibreOffice, Chromium, or Markdown routes.  This
module is the single source of truth consumed by:

  - the UI, bulk, URL, intake and automation upload endpoints
  - app/tasks/imap_tasks.py (IMAP email-attachment ingestion)
  - app/views/base.py (browser upload validation and file pickers)

Keep in sync with the OFFICE_EXTENSIONS / IMAGE_EXTENSIONS sets defined in
app/tasks/convert_to_pdf.py.
"""

import os

from fastapi import HTTPException, Request, status

from app.utils.features import feature_availability
from app.utils.i18n import detect_language, translate

# ---------------------------------------------------------------------------
# Document / office MIME types (converted via Gotenberg LibreOffice route)
# ---------------------------------------------------------------------------
DOCUMENT_MIME_TYPES: set[str] = {
    # PDF
    "application/pdf",
    # Word
    "application/msword",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.template",
    "application/vnd.ms-word.document.macroEnabled.12",
    "application/vnd.ms-word.template.macroEnabled.12",
    # Excel
    "application/vnd.ms-excel",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.template",
    "application/vnd.ms-excel.sheet.macroEnabled.12",
    "application/vnd.ms-excel.sheet.binary.macroEnabled.12",
    # PowerPoint
    "application/vnd.ms-powerpoint",
    "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    "application/vnd.openxmlformats-officedocument.presentationml.template",
    "application/vnd.openxmlformats-officedocument.presentationml.slideshow",
    "application/vnd.ms-powerpoint.presentation.macroEnabled.12",
    # OpenDocument (LibreOffice native)
    "application/vnd.oasis.opendocument.text",
    "application/vnd.oasis.opendocument.spreadsheet",
    "application/vnd.oasis.opendocument.presentation",
    "application/vnd.oasis.opendocument.graphics",
    "application/vnd.oasis.opendocument.formula",
    # Plain text / data
    "text/plain",
    "text/csv",
    "application/rtf",
    "text/rtf",
    # HTML (converted via Gotenberg Chromium route)
    "text/html",
    # Markdown (converted via Gotenberg Chromium/Markdown route)
    "text/markdown",
    "text/x-markdown",
}

# ---------------------------------------------------------------------------
# Image MIME types (Gotenberg, or Pillow for supported raster formats)
# ---------------------------------------------------------------------------
IMAGE_MIME_TYPES: set[str] = {
    "image/jpeg",
    "image/jpg",
    "image/png",
    "image/gif",
    "image/bmp",
    "image/tiff",
    "image/webp",
    "image/svg+xml",
    "image/heic",
    "image/heif",
}

# ---------------------------------------------------------------------------
# Combined set – every MIME type accepted by the upload endpoints
# ---------------------------------------------------------------------------
# ---------------------------------------------------------------------------
# E-invoice XML (#1559): accepted only when the content is an invoice
# (XRechnung CII/UBL, ZUGFeRD).  convert_to_pdf renders it locally and refuses
# any other XML, so these are not Gotenberg conversions.
# ---------------------------------------------------------------------------
EINVOICE_MIME_TYPES: set[str] = {"application/xml", "text/xml"}
EINVOICE_EXTENSIONS: set[str] = {".xml"}

ALLOWED_MIME_TYPES: set[str] = DOCUMENT_MIME_TYPES | IMAGE_MIME_TYPES | EINVOICE_MIME_TYPES

# ---------------------------------------------------------------------------
# File extensions (lower-case, with leading dot) accepted by Gotenberg
# ---------------------------------------------------------------------------
ALLOWED_EXTENSIONS: set[str] = {
    # PDF
    ".pdf",
    # Word
    ".doc",
    ".docx",
    ".docm",
    ".dot",
    ".dotx",
    ".dotm",
    # Excel
    ".xls",
    ".xlsx",
    ".xlsm",
    ".xlsb",
    ".xlt",
    ".xltx",
    ".xlw",
    # PowerPoint
    ".ppt",
    ".pptx",
    ".pptm",
    ".pps",
    ".ppsx",
    ".pot",
    ".potx",
    # OpenDocument
    ".odt",
    ".ods",
    ".odp",
    ".odg",
    ".odf",
    # Text / data
    ".rtf",
    ".txt",
    ".csv",
    # Images
    ".jpg",
    ".jpeg",
    ".png",
    ".gif",
    ".bmp",
    ".tiff",
    ".tif",
    ".webp",
    ".svg",
    ".heic",
    ".heif",
    # Web
    ".html",
    ".htm",
    # Markdown
    ".md",
    ".markdown",
    # E-invoice XML (content-checked, see EINVOICE_EXTENSIONS)
    ".xml",
}

# ---------------------------------------------------------------------------
# Fine-grained file-type categories used by IMAP ingestion profiles.
# Each category groups related MIME types and extensions so that users can
# enable/disable a logical collection of formats (e.g. "images") rather than
# having to manage individual MIME strings.
# ---------------------------------------------------------------------------

FILE_TYPE_CATEGORIES: dict[str, dict] = {
    "pdf": {
        "label": "PDF",
        "description": "PDF documents (.pdf)",
        "mime_types": frozenset({"application/pdf"}),
        "extensions": frozenset({".pdf"}),
    },
    "office": {
        "label": "Microsoft Office",
        "description": "Word, Excel and PowerPoint files (.doc, .docx, .xls, .xlsx, .ppt, .pptx, …)",
        "mime_types": frozenset(
            {
                "application/msword",
                "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                "application/vnd.openxmlformats-officedocument.wordprocessingml.template",
                "application/vnd.ms-word.document.macroEnabled.12",
                "application/vnd.ms-word.template.macroEnabled.12",
                "application/vnd.ms-excel",
                "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                "application/vnd.openxmlformats-officedocument.spreadsheetml.template",
                "application/vnd.ms-excel.sheet.macroEnabled.12",
                "application/vnd.ms-excel.sheet.binary.macroEnabled.12",
                "application/vnd.ms-powerpoint",
                "application/vnd.openxmlformats-officedocument.presentationml.presentation",
                "application/vnd.openxmlformats-officedocument.presentationml.template",
                "application/vnd.openxmlformats-officedocument.presentationml.slideshow",
                "application/vnd.ms-powerpoint.presentation.macroEnabled.12",
            }
        ),
        "extensions": frozenset(
            {
                ".doc",
                ".docx",
                ".docm",
                ".dot",
                ".dotx",
                ".dotm",
                ".xls",
                ".xlsx",
                ".xlsm",
                ".xlsb",
                ".xlt",
                ".xltx",
                ".xlw",
                ".ppt",
                ".pptx",
                ".pptm",
                ".pps",
                ".ppsx",
                ".pot",
                ".potx",
            }
        ),
    },
    "opendocument": {
        "label": "OpenDocument (LibreOffice)",
        "description": "LibreOffice / OpenOffice files (.odt, .ods, .odp, …)",
        "mime_types": frozenset(
            {
                "application/vnd.oasis.opendocument.text",
                "application/vnd.oasis.opendocument.spreadsheet",
                "application/vnd.oasis.opendocument.presentation",
                "application/vnd.oasis.opendocument.graphics",
                "application/vnd.oasis.opendocument.formula",
            }
        ),
        "extensions": frozenset({".odt", ".ods", ".odp", ".odg", ".odf"}),
    },
    "text": {
        "label": "Text & Data",
        "description": "Plain text, CSV and RTF files (.txt, .csv, .rtf)",
        "mime_types": frozenset(
            {
                "text/plain",
                "text/csv",
                "application/rtf",
                "text/rtf",
            }
        ),
        "extensions": frozenset({".txt", ".csv", ".rtf"}),
    },
    "web": {
        "label": "Web & Markup",
        "description": "HTML and Markdown files (.html, .htm, .md, .markdown)",
        "mime_types": frozenset(
            {
                "text/html",
                "text/markdown",
                "text/x-markdown",
            }
        ),
        "extensions": frozenset({".html", ".htm", ".md", ".markdown"}),
    },
    "images": {
        "label": "Images",
        "description": "Image files (.jpg, .png, .gif, .bmp, .tiff, .webp, .svg, .heic, .heif)",
        "mime_types": frozenset(
            {
                "image/jpeg",
                "image/jpg",
                "image/png",
                "image/gif",
                "image/bmp",
                "image/tiff",
                "image/webp",
                "image/svg+xml",
                "image/heic",
                "image/heif",
            }
        ),
        "extensions": frozenset(
            {
                ".jpg",
                ".jpeg",
                ".png",
                ".gif",
                ".bmp",
                ".tiff",
                ".tif",
                ".webp",
                ".svg",
                ".heic",
                ".heif",
            }
        ),
    },
}

# Default categories for the "documents only" built-in profile (no images)
DEFAULT_CATEGORIES: list[str] = ["pdf", "office", "opendocument", "text", "web"]
# All categories including images
ALL_CATEGORIES: list[str] = ["pdf", "office", "opendocument", "text", "web", "images"]


def get_allowed_types_for_categories(
    categories: list[str],
) -> tuple[frozenset[str], frozenset[str]]:
    """Return ``(mime_types, extensions)`` for the given category list.

    Unknown category names are silently ignored so that future categories
    don't break existing profiles.
    """
    mime_types: set[str] = set()
    extensions: set[str] = set()
    for cat in categories:
        info = FILE_TYPE_CATEGORIES.get(cat)
        if info:
            mime_types |= info["mime_types"]
            extensions |= info["extensions"]
    return frozenset(mime_types), frozenset(extensions)


# Restrict Pillow to the same raster formats offered by the Lite uploader.
# Keep the full catalog above intact for configured instances and IMAP profiles.
LOCAL_IMAGE_FORMATS = ("JPEG", "PNG", "TIFF", "GIF", "BMP", "WEBP")
LOCAL_IMAGE_MIME_TYPES = frozenset(f"image/{fmt.lower()}" for fmt in LOCAL_IMAGE_FORMATS) | {"image/jpg"}
LOCAL_IMAGE_EXTENSIONS = frozenset(f".{fmt.lower()}" for fmt in LOCAL_IMAGE_FORMATS) | {".jpg", ".tif"}

CONVERSION_MIME_TYPES = frozenset(
    ALLOWED_MIME_TYPES - {"application/pdf"} - LOCAL_IMAGE_MIME_TYPES - EINVOICE_MIME_TYPES
)
CONVERSION_EXTENSIONS = frozenset(ALLOWED_EXTENSIONS - {".pdf"} - LOCAL_IMAGE_EXTENSIONS - EINVOICE_EXTENSIONS)
_CONVERSION_MIMES_LOWER = frozenset(mime.lower() for mime in CONVERSION_MIME_TYPES)


def require_upload_conversion(request: Request, filename: str, content_type: str | None) -> None:
    """Reject conversion-dependent uploads before storing them or scheduling work."""
    if feature_availability().office_conversion:
        return
    extension = os.path.splitext(filename)[1].lower()
    mime = (content_type or "").partition(";")[0].strip().lower()
    if extension in CONVERSION_EXTENSIONS or mime in _CONVERSION_MIMES_LOWER:
        raise HTTPException(
            status_code=status.HTTP_415_UNSUPPORTED_MEDIA_TYPE,
            detail=translate("features.office_conversion_required", detect_language(request)),
        )
