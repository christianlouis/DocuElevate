#!/usr/bin/env python3
import logging
import mimetypes
import os
from email.header import decode_header, make_header
from typing import Any, Optional, Tuple
from urllib.parse import unquote

import filetype
import puremagic
import requests
from celery import shared_task

from app.config import settings
from app.tasks.process_document import process_document
from app.tasks.retry_config import BaseTaskWithRetry, mark_bulk_processing, mark_bulk_terminal_failure
from app.utils import log_task_progress
from app.utils.ai_quality import quality_kwargs

logger = logging.getLogger(__name__)


class ConversionError(RuntimeError):
    """Base error for callers opting into typed conversion failures."""


class PermanentConversionError(ConversionError):
    """The input or request is not convertible and should not be retried."""


class TransientConversionError(ConversionError):
    """Gotenberg or the network failed temporarily; retrying is appropriate."""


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
) -> Optional[str]:
    """
    Converts a file to PDF using Gotenberg's API.
    Determines the appropriate Gotenberg endpoint based on the file's MIME type.
    On success, saves the PDF locally and enqueues it for processing.

    Args:
        file_path: Path to the file to convert
        original_filename: Optional original filename (if different from path basename)
        owner_id: Optional user identifier forwarded to process_document for multi-user mode.
        file_id: Existing file record to continue after conversion.  Reusing it
            keeps one user-visible document and preserves its immutable source.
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

    gotenberg_url = getattr(settings, "gotenberg_url", None)
    if not gotenberg_url:
        logger.error(f"[{task_id}] Gotenberg URL is not configured in settings.")
        progress("convert_to_pdf", "failure", "Gotenberg URL not configured")
        if raise_on_error:
            raise PermanentConversionError("Gotenberg URL not configured")
        return

    # Try to guess the MIME type based on file content and extension
    mime_type, encoding = _detect_mime_type(file_path, original_filename)
    file_ext = _detect_extension(file_path, original_filename, mime_type)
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

    # Determine which Gotenberg endpoint to use
    endpoint = None
    form_data = {}
    files = {}
    upload_handles = []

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

    if not endpoint:
        logger.error(f"[{task_id}] Could not determine Gotenberg endpoint for file type: {mime_type}")
        progress("convert_to_pdf", "failure", f"Unknown file type: {mime_type}")
        if raise_on_error:
            raise PermanentConversionError(f"Unknown file type: {mime_type}")
        return None

    try:
        logger.info(f"[{task_id}] Converting {file_path} using endpoint: {endpoint}")
        progress("call_gotenberg", "in_progress", "Calling Gotenberg API")

        # Send the conversion request to Gotenberg
        response = requests.post(endpoint, files=files, data=form_data, timeout=settings.http_request_timeout)

        if response.status_code == 200:
            # Save the converted PDF
            converted_file_path = os.path.splitext(file_path)[0] + ".pdf"
            with open(converted_file_path, "wb") as out_file:
                out_file.write(response.content)

            logger.info(f"[{task_id}] Converted file saved as PDF: {converted_file_path}")
            progress("call_gotenberg", "success", "PDF conversion successful")
            progress("convert_to_pdf", "success", f"Converted to PDF: {os.path.basename(converted_file_path)}")

            # Enqueue the PDF for further processing, preserving original filename if provided
            if original_filename:
                # Change extension to .pdf for the original filename
                original_base = os.path.splitext(original_filename)[0]
                pdf_original_filename = f"{original_base}.pdf"
                if source_integration_id is None:
                    process_document.delay(
                        converted_file_path,
                        original_filename=pdf_original_filename,
                        file_id=file_id,
                        owner_id=owner_id,
                        **quality_kwargs(self, quality_level),
                    )
                else:
                    process_document.delay(
                        converted_file_path,
                        original_filename=pdf_original_filename,
                        file_id=file_id,
                        owner_id=owner_id,
                        source_integration_id=source_integration_id,
                        **quality_kwargs(self, quality_level),
                    )
            elif source_integration_id is None:
                process_document.delay(
                    converted_file_path,
                    file_id=file_id,
                    owner_id=owner_id,
                    **quality_kwargs(self, quality_level),
                )
            else:
                process_document.delay(
                    converted_file_path,
                    file_id=file_id,
                    owner_id=owner_id,
                    source_integration_id=source_integration_id,
                    **quality_kwargs(self, quality_level),
                )

            return converted_file_path
        else:
            error_msg = f"Status code: {response.status_code}"
            logger.error(
                f"[{task_id}] Conversion failed for {file_path}. {error_msg}, Response: {response.text[:500]}..."
            )
            progress("call_gotenberg", "failure", error_msg)
            progress("convert_to_pdf", "failure", f"Conversion failed: {error_msg}")
            error_type = (
                PermanentConversionError
                if 400 <= response.status_code < 500 and response.status_code not in {408, 429}
                else TransientConversionError
            )
            error = error_type(error_msg)
            if raise_on_error:
                raise error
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
