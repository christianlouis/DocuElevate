"""Classify processing and delivery errors for document lists and detail pages."""

from sqlalchemy.orm import Session

from app.models import FileProcessingStep

CAUSE_PASSWORD = "password"
CAUSE_DAMAGED = "damaged"
CAUSE_TOO_COMPLEX = "too_complex"
CAUSE_MISSING_FILE = "missing_file"
CAUSE_OTHER = "other"

FAILURE_CAUSES = (CAUSE_PASSWORD, CAUSE_DAMAGED, CAUSE_TOO_COMPLEX, CAUSE_MISSING_FILE, CAUSE_OTHER)
DELIVERY_CAUSES = ("too_large", "sign_in", "unreachable", CAUSE_OTHER)

_PROCESSING_MARKERS = {
    CAUSE_PASSWORD: ("password-protected", "requires a password", "password required", "encrypted_pdf"),
    CAUSE_TOO_COMPLEX: ("parser safety limit", "pdf_parser_limit"),
    CAUSE_DAMAGED: (
        "incomplete or malformed",
        "invalid_pdf_stream",
        "html_or_xml_payload",
        "mime_wrapped_payload",
        "base64_encoded_pdf",
    ),
    CAUSE_MISSING_FILE: ("file not found", "no such file", "pdf_not_found"),
}
_DELIVERY_MARKERS = {
    "too_large": ("exceeds", "too large", "size limit", "upload limit", "413"),
    "sign_in": ("unauthorized", "401", "403", "invalid_grant", "token", "authentication", "credentials", "expired"),
    "unreachable": (
        "timed out",
        "timeout",
        "connection",
        "unreachable",
        "name or service not known",
        "dns",
        "refused",
        "502",
        "503",
        "504",
    ),
}


def _classify(error_message: str | None, markers: dict[str, tuple[str, ...]]) -> str:
    message = (error_message or "").casefold()
    for cause, phrases in markers.items():
        if any(phrase in message for phrase in phrases):
            return cause
    return CAUSE_OTHER


def classify_failure(error_message: str | None) -> str:
    """Return the processing cause for a PDF error message or error code."""
    return _classify(error_message, _PROCESSING_MARKERS)


def classify_delivery_failure(error_message: str | None) -> str:
    """Return the delivery cause for a destination error."""
    return _classify(error_message, _DELIVERY_MARKERS)


def failure_details(db: Session, file_ids: list[int]) -> dict[int, dict[str, str]]:
    """Return the newest specific failure, or newest fallback, for each already scoped file."""
    if not file_ids:
        return {}

    rows = (
        db.query(FileProcessingStep.file_id, FileProcessingStep.step_name, FileProcessingStep.error_message)
        .filter(
            FileProcessingStep.file_id.in_(file_ids),
            FileProcessingStep.status == "failure",
            ~FileProcessingStep.step_name.startswith("upload_to_", autoescape=True),
        )
        .order_by(FileProcessingStep.updated_at.desc(), FileProcessingStep.id.desc())
        .all()
    )
    details: dict[int, dict[str, str]] = {}
    for file_id, step_name, error_message in rows:
        current = details.get(file_id)
        if current and current["cause"] != CAUSE_OTHER:
            continue
        cause = classify_failure(error_message)
        if current is None or cause != CAUSE_OTHER:
            details[file_id] = {"step": step_name, "error": error_message or "", "cause": cause}
    return details


def failure_for_file(db: Session, file_id: int) -> dict[str, str] | None:
    """Return the processing failure for one already scoped file, if any."""
    return failure_details(db, [file_id]).get(file_id)
