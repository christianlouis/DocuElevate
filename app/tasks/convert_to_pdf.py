#!/usr/bin/env python3
import logging
import mimetypes
import os
import tempfile
import warnings
from email.header import decode_header, make_header
from io import BytesIO
from typing import Any, Optional, Tuple
from urllib.parse import unquote

import filetype
import puremagic
import requests
from celery import shared_task
from PIL import Image, ImageOps, ImageSequence
from pypdf import PdfReader, PdfWriter

from app.config import settings
from app.tasks.process_document import process_document
from app.tasks.retry_config import BaseTaskWithRetry, mark_bulk_processing, mark_bulk_terminal_failure
from app.utils import hash_file, log_task_progress
from app.utils.ai_quality import quality_kwargs
from app.utils.allowed_types import (
    ALLOWED_EXTENSIONS,
    LOCAL_IMAGE_EXTENSIONS,
    LOCAL_IMAGE_FORMATS,
    LOCAL_IMAGE_MIME_TYPES,
)
from app.utils.einvoice_pdf import invoice_xml_from_file, is_xml, render_invoice_pdf
from app.utils.file_kind import conversion_extension, detect_content_type
from app.utils.filename_utils import sanitize_filename
from app.utils.i18n import translate

logger = logging.getLogger(__name__)


class ConversionError(RuntimeError):
    """Base error for callers opting into typed conversion failures."""


class PermanentConversionError(ConversionError):
    """The input or request is not convertible and should not be retried."""


class TransientConversionError(ConversionError):
    """Conversion or dispatch failed temporarily; retrying is appropriate."""


def _image_page(frame: Image.Image) -> Image.Image:
    """Apply camera orientation and flatten transparency onto white paper."""
    page = ImageOps.exif_transpose(frame)
    if page.mode.startswith("I;16"):
        # A direct RGB conversion clips every grayscale value above 255 to white.
        page = page.convert("I").point(lambda value: value / 257)
    if page.has_transparency_data:
        rgba = page.convert("RGBA")
        page = Image.new("RGB", rgba.size, "white")
        page.paste(rgba, mask=rgba)
    elif page.mode != "RGB":
        page = page.convert("RGB")
    return page


def _convert_image_locally(file_path: str, pdf_path: str) -> str:
    """Convert raster frames in order without holding an entire decoded scan in memory."""
    writer = PdfWriter()
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(file_path, formats=LOCAL_IMAGE_FORMATS) as image:
                for frame in ImageSequence.Iterator(image):
                    # Compress each page before moving to the next frame of a multipage TIFF.
                    with BytesIO() as data:
                        _image_page(frame).save(data, format="PDF", resolution=200, quality=95)
                        writer.add_page(PdfReader(data).pages[0])
    except (OSError, ValueError, SyntaxError, Image.DecompressionBombError, Image.DecompressionBombWarning) as exc:
        if isinstance(exc, OSError) and exc.errno is not None:
            raise  # Filesystem errors can be temporary.
        raise PermanentConversionError(translate("features.image_conversion_failed")) from exc

    # Watch folders can stage scan.jpg, scan.png and scan.pdf together.
    try:
        output = open(pdf_path, "xb")
    except FileExistsError:
        output = tempfile.NamedTemporaryFile(dir=os.path.dirname(pdf_path) or ".", suffix=".pdf", delete=False)
    try:
        with output:
            writer.write(output)
    except Exception:
        os.remove(output.name)
        raise
    return output.name


def _owner_locale(owner_id: Optional[str]) -> Optional[str]:
    """The owner's preferred language for the readable invoice page, or None for the default."""
    if not owner_id:
        return None
    try:
        from app.database import SessionLocal
        from app.models import UserProfile

        with SessionLocal() as db:
            row = db.query(UserProfile.preferred_language).filter(UserProfile.user_id == owner_id).first()
        return row[0] if row else None
    except Exception:  # noqa: BLE001 - the page falls back to the default language
        return None


def _convert_invoice_xml(
    file_path: str,
    original_filename: Optional[str],
    owner_id: Optional[str],
    progress: Any,
    enqueue_pdf: Any,
    raise_on_error: bool,
) -> Optional[str]:
    """Turn a plain XRechnung (CII or UBL) into a readable PDF with the XML embedded (#1559).

    Any other XML (a DMARC report, a feed, a config file) is refused, as XML was before.
    """
    xml = invoice_xml_from_file(file_path)
    pdf = render_invoice_pdf(xml, _owner_locale(owner_id)) if xml else None
    if pdf is None:
        message = translate("einvoice.not_an_invoice")
        progress("convert_to_pdf", "failure", message)
        if raise_on_error:
            raise PermanentConversionError(message)
        return None
    target = os.path.join(
        os.path.dirname(file_path), sanitize_filename(os.path.splitext(os.path.basename(file_path))[0] + ".pdf")
    )
    with open(target, "wb") as stream:
        stream.write(pdf)
    return enqueue_pdf(target)


def _decode_original_filename(original_filename: Optional[str]) -> Optional[str]:
    """Decode legacy RFC2047/RFC2231 names before extension inference."""
    if not original_filename:
        return original_filename
    try:
        decoded = str(make_header(decode_header(original_filename)))
    except (LookupError, UnicodeDecodeError, ValueError):
        decoded = original_filename
    decoded = unquote(decoded)
    # A legacy RFC2047 parser in the intake path left the encoded-word
    # terminator behind (for example ``invoice.doc?=``).  It must not become
    # the apparent extension and route the document to the fallback handler.
    return decoded[:-2] if decoded.endswith("?=") else decoded


def _normalise_magic_match(matches) -> tuple[Optional[str], Optional[str]]:
    """Normalise puremagic return shapes across supported library versions."""
    if not matches:
        return None, None
    if isinstance(matches, str):
        return (matches, None) if "/" in matches else (None, matches)
    match = matches[0]
    if isinstance(match, str):
        return (match, None) if "/" in match else (None, match)
    return getattr(match, "mime_type", None), getattr(match, "extension", None)


def _detect_mime_type_from_magic(file_path: str) -> Optional[str]:
    """
    Detect MIME type from file headers using platform-agnostic libraries.

    Args:
        file_path: Path to the file on disk.

    Returns:
        Detected MIME type or None if unknown.
    """
    try:
        matches = puremagic.from_file(file_path)
        mime_type, _extension = _normalise_magic_match(matches)
        if mime_type:
            return mime_type
    except puremagic.PureError:
        pass

    guess = filetype.guess(file_path)
    if guess:
        return guess.mime

    return None


def _detect_mime_type(file_path: str, original_filename: Optional[str]) -> Tuple[Optional[str], Optional[str]]:
    """
    Detect MIME type using extension, original filename, or magic bytes.

    Args:
        file_path: Path to the file on disk.
        original_filename: Optional original filename provided at upload time.

    Returns:
        Tuple of detected MIME type and encoding.
    """
    original_filename = _decode_original_filename(original_filename)
    if original_filename:
        mime_type, encoding = mimetypes.guess_type(original_filename)
        if mime_type:
            return mime_type, encoding

    mime_type, encoding = mimetypes.guess_type(file_path)
    if mime_type:
        return mime_type, encoding

    return _detect_mime_type_from_magic(file_path), encoding


def _detect_extension(file_path: str, original_filename: Optional[str], mime_type: Optional[str]) -> str:
    """
    Detect file extension from file path, original filename, or MIME type.

    Args:
        file_path: Path to the file on disk.
        original_filename: Optional original filename provided at upload time.
        mime_type: Detected MIME type if available.

    Returns:
        File extension with leading dot (e.g., ".pdf") or empty string if unknown.
    """
    original_filename = _decode_original_filename(original_filename)
    if original_filename:
        file_ext = os.path.splitext(original_filename)[1].lower()
        if file_ext:
            return file_ext

    file_ext = os.path.splitext(file_path)[1].lower()
    if file_ext:
        return file_ext

    if mime_type:
        return mimetypes.guess_extension(mime_type) or ""

    try:
        matches = puremagic.from_file(file_path)
        _mime_type, extension = _normalise_magic_match(matches)
        if extension:
            return f".{extension.lstrip('.')}"
    except puremagic.PureError:
        pass

    guess = filetype.guess(file_path)
    if guess and guess.extension:
        return f".{guess.extension.lstrip('.')}"

    return ""


def _build_filename(file_path: str, original_filename: Optional[str], file_ext: str) -> str:
    """
    Build a filename for upload that includes a valid extension when possible.

    Args:
        file_path: Path to the file on disk.
        original_filename: Optional original filename provided at upload time.
        file_ext: Detected file extension.

    Returns:
        Filename to send to Gotenberg.
    """
    if original_filename and os.path.splitext(original_filename)[1]:
        if not file_ext or os.path.splitext(original_filename)[1].lower() == file_ext.lower():
            return original_filename
        return f"{os.path.splitext(original_filename)[0]}{file_ext}"

    base_name = os.path.basename(file_path)
    if file_ext and not base_name.lower().endswith(file_ext):
        return f"{base_name}{file_ext}"

    return base_name


def _gotenberg_request(
    gotenberg_url: str, file_path: str, original_filename: Optional[str], mime_type: Optional[str], file_ext: str
) -> tuple[str, Any, dict[str, str], list[Any]]:
    """Return endpoint, files, form fields and the open file handles for one conversion; the caller closes them."""
    form_data: dict[str, str] = {}
    files: Any = {}
    upload_handles: list[Any] = []

    def upload_file(field_name: str, filename: str, path: str):
        handle = open(path, "rb")
        upload_handles.append(handle)
        return field_name, (filename, handle)

    # Dictionary mapping file extensions to their handlers
    OFFICE_EXTENSIONS = {
        ".doc",
        ".docx",
        ".docm",
        ".dot",
        ".dotx",
        ".dotm",  # Word
        ".xls",
        ".xlsx",
        ".xlsm",
        ".xlsb",
        ".xlt",
        ".xltx",
        ".xlw",  # Excel
        ".ppt",
        ".pptx",
        ".pptm",
        ".pps",
        ".ppsx",
        ".pot",
        ".potx",  # PowerPoint
        ".odt",
        ".ods",
        ".odp",
        ".odg",
        ".odf",  # OpenOffice/LibreOffice
        ".rtf",
        ".txt",
        ".csv",  # Text formats
        ".pdf",  # PDF (already in PDF format but can be processed)
    }

    IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png", ".gif", ".bmp", ".tiff", ".tif", ".webp", ".svg"}

    HTML_EXTENSIONS = {".html", ".htm"}

    # Use LibreOffice endpoint for office documents and images
    if (
        (mime_type and "office" in mime_type)
        or (mime_type and "opendocument" in mime_type)
        or (mime_type and mime_type.startswith("image/"))
        or file_ext in OFFICE_EXTENSIONS
        or file_ext in IMAGE_EXTENSIONS
    ):
        endpoint = f"{gotenberg_url}/forms/libreoffice/convert"
        files = dict([upload_file("files", _build_filename(file_path, original_filename, file_ext), file_path)])

        # Add some quality settings for better PDF output
        form_data = {
            "landscape": "false",
            "exportBookmarks": "true",
            "exportNotes": "false",
            "losslessImageCompression": "true",  # Use lossless compression for images
            "pdfa": "PDF/A-2b",  # Produce PDF/A-2b compatible output
        }

    # Use Chromium endpoint for HTML documents
    elif (mime_type and mime_type == "text/html") or file_ext in HTML_EXTENSIONS:
        endpoint = f"{gotenberg_url}/forms/chromium/convert/html"
        # Chromium expects the repeated multipart field name ``files`` and an
        # index.html filename; using ``index.html`` as the field name returns
        # HTTP 400 on current Gotenberg.
        files = dict([upload_file("files", "index.html", file_path)])

        # Add options for better HTML to PDF conversion
        form_data = {
            "paperWidth": "8.27",  # A4 width in inches
            "paperHeight": "11.7",  # A4 height in inches
            "marginTop": "0.4",
            "marginBottom": "0.4",
            "marginLeft": "0.4",
            "marginRight": "0.4",
            "printBackground": "true",
            "preferCssPageSize": "false",
            "waitDelay": "2s",  # Wait for JavaScript to execute
        }

    # Use Markdown route for markdown files
    elif (mime_type and mime_type in ["text/markdown", "text/x-markdown"]) or file_ext in [".md", ".markdown"]:
        # For Markdown, we need both the markdown file and an HTML wrapper
        endpoint = f"{gotenberg_url}/forms/chromium/convert/markdown"

        # Create a simple HTML wrapper for the markdown
        # IMPORTANT: The filename in the template must match the key used in the files dictionary
        markdown_filename = os.path.basename(file_path)
        html_wrapper = f"""<!DOCTYPE html>
<html>
<head>
    <meta charset="UTF-8">
    <title>Converted Markdown</title>
    <style>
        body {{
            font-family: Arial, sans-serif;
            line-height: 1.6;
            margin: 2em;
            max-width: 50em;
        }}
    </style>
</head>
<body>
    {{{{ toHTML "{markdown_filename}" }}}}
</body>
</html>"""

        # Create a temporary HTML wrapper file
        wrapper_path = os.path.join(os.path.dirname(file_path), "md_wrapper.html")
        with open(wrapper_path, "w") as f:
            f.write(html_wrapper)

        try:
            files = [
                upload_file("files", "index.html", wrapper_path),
                upload_file("files", markdown_filename, file_path),
            ]

            form_data = {
                "paperWidth": "8.27",  # A4 width in inches
                "paperHeight": "11.7",  # A4 height in inches
                "marginTop": "0.4",
                "marginBottom": "0.4",
                "marginLeft": "0.4",
                "marginRight": "0.4",
            }
        finally:
            # Clean up the temporary wrapper file after preparing the request
            if os.path.exists(wrapper_path):
                os.remove(wrapper_path)

    # Fallback to LibreOffice for everything else
    else:
        endpoint = f"{gotenberg_url}/forms/libreoffice/convert"
        files = dict([upload_file("files", _build_filename(file_path, original_filename, file_ext), file_path)])
        logger.warning(f"Using fallback conversion for unknown type: {mime_type} / {file_ext}")

    return endpoint, files, form_data, upload_handles


def _raise_for_conversion_status(status_code: int) -> None:
    """Raise a typed error for a failed Gotenberg answer: only a refused document is permanent."""
    if status_code == 200:
        return
    permanent = 400 <= status_code < 500 and status_code not in {408, 429}
    raise (PermanentConversionError if permanent else TransientConversionError)(f"Status code: {status_code}")


def render_pdf(file_path: str, original_filename: str, target_path: str) -> None:
    """Convert *file_path* with Gotenberg and write the PDF to *target_path*, without starting the pipeline.

    Raises:
        PermanentConversionError: Gotenberg is not configured or refuses the document.
        TransientConversionError: Gotenberg cannot be reached or is overloaded.
    """
    gotenberg_url = (getattr(settings, "gotenberg_url", None) or "").strip()
    if not gotenberg_url:
        raise PermanentConversionError("Gotenberg URL not configured")
    mime_type, _ = _detect_mime_type(file_path, original_filename)
    file_ext = _detect_extension(file_path, original_filename, mime_type)
    endpoint, files, form_data, handles = _gotenberg_request(
        gotenberg_url, file_path, original_filename, mime_type, file_ext
    )
    try:
        response = requests.post(endpoint, files=files, data=form_data, timeout=settings.http_request_timeout)
    except requests.exceptions.RequestException as exc:
        raise TransientConversionError(type(exc).__name__) from exc
    finally:
        for handle in handles:
            handle.close()
    _raise_for_conversion_status(response.status_code)
    with open(target_path, "wb") as output:
        output.write(response.content)


@shared_task(base=BaseTaskWithRetry, bind=True, autoretry_for=())
def convert_to_pdf(
    self,
    file_path: str,
    original_filename: Optional[str] = None,
    owner_id: Optional[str] = None,
    file_id: Optional[int] = None,
    source_integration_id: Optional[int] = None,
    raise_on_error: bool = False,
    quality_level: str | None = None,
    force_cloud_ocr: bool = False,
    filing_tribe_id: str | None = None,
) -> Optional[str]:
    """
    Converts a file to PDF using Gotenberg, or Pillow for images when Gotenberg is off.
    On success, saves the PDF locally and enqueues it for processing.

    Args:
        file_path: Path to the file to convert
        original_filename: Optional original filename (if different from path basename)
        owner_id: Optional user identifier forwarded to process_document for multi-user mode.
        file_id: Existing file record to continue after conversion.  Reusing it
            keeps one user-visible document and preserves its immutable source.
        force_cloud_ocr: Apply requested OCR to the rendered PDF, never to the invoice XML.
        filing_tribe_id: Tribe the person uploaded the file to, forwarded to process_document.
    """
    original_filename = _decode_original_filename(original_filename)
    task_id = self.request.id
    mark_bulk_processing(file_id)
    logger.info(f"[{task_id}] Starting PDF conversion: {file_path}")

    def progress(step: str, status: str, message: str, **kwargs: Any) -> None:
        """Attach conversion history to the original user-visible record."""
        log_task_progress(task_id, step, status, message, file_id=file_id, **kwargs)
        # Opt-in callers (the intake worker) classify the typed exception and
        # decide whether the original should remain retryable.  Legacy callers
        # retain the existing terminal-failure bookkeeping.
        if status == "failure" and not raise_on_error:
            mark_bulk_terminal_failure(file_id, f"{step}: {message}")

    progress("convert_to_pdf", "in_progress", f"Converting file: {os.path.basename(file_path)}")

    def enqueue_pdf(path: str) -> str:
        """Continue the same document, preserving source and quality across both converters."""
        progress("convert_to_pdf", "success", f"Converted to PDF: {os.path.basename(path)}")
        kwargs: dict[str, Any] = quality_kwargs(self, quality_level)
        if original_filename:
            kwargs["original_filename"] = os.path.splitext(original_filename)[0] + ".pdf"
        if filing_tribe_id:
            kwargs["filing_tribe_id"] = filing_tribe_id
        if source_integration_id is not None:
            kwargs["source_integration_id"] = source_integration_id
        if force_cloud_ocr:
            kwargs["force_cloud_ocr"] = True
        if file_id is None:
            # The converter writes a different PDF each time, so only the original can be recognised again.
            kwargs["source_filehash"] = hash_file(file_path)
            if path != file_path:
                kwargs["sent_file"] = file_path
        process_document.delay(path, file_id=file_id, owner_id=owner_id, **kwargs)
        return path

    if is_xml(original_filename or file_path):
        return _convert_invoice_xml(file_path, original_filename, owner_id, progress, enqueue_pdf, raise_on_error)

    gotenberg_url = (getattr(settings, "gotenberg_url", None) or "").strip()
    mime_type, _ = _detect_mime_type(file_path, original_filename)
    file_ext = _detect_extension(file_path, original_filename, mime_type)
    if file_ext not in ALLOWED_EXTENSIONS and mime_type in (None, "text/plain", "application/octet-stream"):
        # Gotenberg goes by the extension and refuses a file without a known one.
        content_type = detect_content_type(file_path)
        if extension := conversion_extension(content_type, requested=True):
            mime_type, file_ext = content_type, extension
    # LibreOffice in Gotenberg does not open WebP.
    convert_here = not gotenberg_url or file_ext == ".webp"
    if not gotenberg_url and file_ext not in LOCAL_IMAGE_EXTENSIONS and mime_type not in LOCAL_IMAGE_MIME_TYPES:
        logger.error(f"[{task_id}] Gotenberg URL is not configured in settings.")
        progress("convert_to_pdf", "failure", "Gotenberg URL not configured")
        if raise_on_error:
            raise PermanentConversionError("Gotenberg URL not configured")
        return

    logger.info(f"[{task_id}] Guessed MIME type for '{file_path}' is: {mime_type}, extension: {file_ext}")
    if not mime_type and not file_ext:
        progress(
            "detect_file_type",
            "failure",
            "Unable to determine file type for conversion",
            detail=(
                f"File: {file_path}\n"
                f"Original filename: {original_filename or 'N/A'}\n"
                "No extension and no detectable magic header."
            ),
        )
        logger.error(f"[{task_id}] Unable to determine file type for conversion: {file_path}")
        if raise_on_error:
            raise PermanentConversionError("Unable to determine file type for conversion")
        return None
    progress("detect_file_type", "success", f"File type: {mime_type or file_ext}")

    converted_file_path = os.path.splitext(file_path)[0] + ".pdf"

    if convert_here:
        try:
            converted_file_path = os.path.join(
                os.path.dirname(file_path), sanitize_filename(os.path.basename(converted_file_path))
            )
            local_pdf = _convert_image_locally(file_path, converted_file_path)
            if original_filename or local_pdf != converted_file_path:
                original_filename = sanitize_filename(original_filename or os.path.basename(file_path))
            return enqueue_pdf(local_pdf)
        except Exception as exc:
            message = translate("features.image_conversion_failed")
            logger.error("[%s] Local image conversion failed (%s)", task_id, type(exc).__name__)
            progress("convert_to_pdf", "failure", message)
            if raise_on_error:
                if isinstance(exc, ConversionError):
                    raise
                raise TransientConversionError(message) from exc
            return None

    endpoint, files, form_data, upload_handles = _gotenberg_request(
        gotenberg_url, file_path, original_filename, mime_type, file_ext
    )

    try:
        logger.info(f"[{task_id}] Converting {file_path} using endpoint: {endpoint}")
        progress("call_gotenberg", "in_progress", "Calling Gotenberg API")

        # Send the conversion request to Gotenberg
        response = requests.post(endpoint, files=files, data=form_data, timeout=settings.http_request_timeout)

        if response.status_code == 200:
            # Save the converted PDF
            with open(converted_file_path, "wb") as out_file:
                out_file.write(response.content)

            logger.info(f"[{task_id}] Converted file saved as PDF: {converted_file_path}")
            progress("call_gotenberg", "success", "PDF conversion successful")
            return enqueue_pdf(converted_file_path)
        else:
            error_msg = f"Status code: {response.status_code}"
            logger.error(
                f"[{task_id}] Conversion failed for {file_path}. {error_msg}, Response: {response.text[:500]}..."
            )
            progress("call_gotenberg", "failure", error_msg)
            progress("convert_to_pdf", "failure", f"Conversion failed: {error_msg}")
            if raise_on_error:
                _raise_for_conversion_status(response.status_code)
            return None
    except Exception as e:
        if raise_on_error and isinstance(e, ConversionError):
            raise
        logger.exception(f"[{task_id}] Error converting {file_path} to PDF: {e}")
        progress("convert_to_pdf", "failure", f"Exception: {str(e)}")
        if raise_on_error and isinstance(e, (requests.exceptions.Timeout, requests.exceptions.ConnectionError)):
            raise TransientConversionError(str(e)) from e
        if raise_on_error:
            # Unknown infrastructure/publish failures must stay recoverable.
            raise TransientConversionError(str(e)) from e
        return None
    finally:
        for handle in upload_handles:
            handle.close()
