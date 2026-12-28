"""Why did a document get stuck, which service was it, and what can really help?

The processing steps store a short message; the full reason is in the processing log. This module turns both into one
known *kind* of failure (:data:`WAYS` says what helps against each), so that a page never offers "try again" where it
cannot change anything. Texts are the translations ``failure_reason.*``.
"""

import re
from dataclasses import dataclass, replace

from sqlalchemy import func
from sqlalchemy.orm import Session

from app.models import ProcessingLog
from app.utils.attention import (
    CAUSE_DAMAGED,
    CAUSE_MISSING_FILE,
    CAUSE_OTHER,
    CAUSE_PASSWORD,
    CAUSE_TOO_COMPLEX,
    CAUSE_WRONG_TYPE,
    find_cause,
)

AREA_OCR = "ocr"
AREA_AI = "ai"
AREA_CONVERT = "convert"
AREA_STEP = "step"

UNREACHABLE = "unreachable"
BUSY = "busy"
SIGN_IN = "sign_in"
SETUP = "setup"
TOO_LARGE = "too_large"
SWITCHED_OFF = "off"
REFUSED = "refused"
TOO_LONG = "too_long"
CONTENT = "content"
ANSWER = "answer"
CHARACTERS = "characters"
TIMEOUT = "timeout"
LOST_COPY = "lost_copy"
CONVERSION = "conversion"
UNKNOWN = "unknown"

_NEW_FILE = ("upload", "trash")
_ACCESS = ("settings", "retry_after")
WAYS: dict[str, tuple[str, ...]] = {
    CAUSE_PASSWORD: ("password",),
    CAUSE_DAMAGED: _NEW_FILE,
    CAUSE_WRONG_TYPE: _NEW_FILE,
    CAUSE_TOO_COMPLEX: _NEW_FILE,
    CAUSE_MISSING_FILE: _NEW_FILE,
    TOO_LARGE: _NEW_FILE,
    CONVERSION: _NEW_FILE,
    LOST_COPY: ("retry",),
    UNREACHABLE: ("retry",),
    BUSY: ("retry",),
    SIGN_IN: _ACCESS,
    SETUP: _ACCESS,
    REFUSED: ("step_up", *_ACCESS),
    TOO_LONG: ("step_up", *_ACCESS),
    CONTENT: ("step_up", *_ACCESS),
    ANSWER: ("step_up", "retry"),
    CHARACTERS: ("retry",),
    TIMEOUT: ("retry",),
    SWITCHED_OFF: (),
    CAUSE_OTHER: ("retry",),
    UNKNOWN: ("retry",),
}
"""What can help against each kind, the best first."""

#: The same attempt gave the same result every time, so one more is no way out.
HOPELESS_AFTER_RETRIES = frozenset({ANSWER, TIMEOUT, CAUSE_OTHER})

OCR_SERVICES = {
    "AzureOCRProvider": "Microsoft Azure Document Intelligence",
    "MistralOCRProvider": "Mistral OCR",
    "GoogleDocAIOCRProvider": "Google Cloud Document AI",
    "AWSTextractOCRProvider": "Amazon Textract",
    "TesseractOCRProvider": "Tesseract",
    "EasyOCRProvider": "EasyOCR",
    "RapidOCRProvider": "RapidOCR",
}
_LOCAL_OCR = frozenset({"TesseractOCRProvider", "EasyOCRProvider", "RapidOCRProvider"})
AI_SERVICES = {
    "openai": "OpenAI",
    "azure": "Microsoft Azure OpenAI",
    "anthropic": "Anthropic",
    "gemini": "Google Gemini",
    "ollama": "Ollama",
    "openrouter": "OpenRouter",
    "portkey": "Portkey",
    "litellm": "LiteLLM",
}

# The first cause that fits wins, so the specific ones come first.
_SERVICE_MARKERS: dict[str, tuple[str, ...]] = {
    SWITCHED_OFF: ("ai processing is turned off",),
    BUSY: ("429", "rate limit", "ratelimit", "quota", "too many requests", "throttl"),
    TOO_LARGE: (
        "input image is too large",
        "invalidcontentlength",
        "invalidcontentdimensions",
        "image too large",
        "too many pages",
        "page count",
        "exceeds",
        "413",
    ),
    CAUSE_DAMAGED: (
        "no readable page",
        "unable to get page count",
        "corrupted",
        "format is unsupported",
        "unsupportedcontent",
        "unsupporteddocument",
        "unsupported file type",
        "cannot determine file type",
    ),
    SETUP: (
        "must be set",
        "is required for",
        "are required for",
        "language data",
        "not installed",
        "no module named",
        "not configured",
        "404",
    ),
    SIGN_IN: (
        "401",
        "403",
        "access denied",
        "accessdenied",
        "unauthorized",
        "invalid subscription key",
        "unrecognizedclient",
        "authentication",
        "credential",
        "invalid_grant",
    ),
    UNREACHABLE: (
        "timed out",
        "timeout",
        "connection",
        "temporar",
        "name resolution",
        "name or service not known",
        "unreachable",
        "service unavailable",
        "server error",
        "500",
        "502",
        "503",
        "504",
    ),
}
# Several services failed: this order says which of their reasons decides what helps.
_DECIDING = (CAUSE_DAMAGED, UNREACHABLE, BUSY, SIGN_IN, SETUP, TOO_LARGE, SWITCHED_OFF, CAUSE_OTHER)

_AI_KIND_BY_CODE = {
    "context_length_exceeded": TOO_LONG,
    "content_filter": CONTENT,
    "model_not_found": SETUP,
}
_AI_KIND_BY_ERROR = {
    "RateLimitError": BUSY,
    "ProviderRateLimited": BUSY,
    "ProviderQuotaUnavailable": BUSY,
    "AuthenticationError": SIGN_IN,
    "PermissionDeniedError": SIGN_IN,
    "NotFoundError": SETUP,
    "BadRequestError": REFUSED,
    "UnprocessableEntityError": REFUSED,
    "UnsupportedParamsError": REFUSED,
    "ContextWindowExceededError": TOO_LONG,
    "ContentPolicyViolationError": CONTENT,
    "UnicodeEncodeError": CHARACTERS,
    "APIConnectionError": UNREACHABLE,
    "APITimeoutError": UNREACHABLE,
    "ConnectionError": UNREACHABLE,
    "TimeoutError": UNREACHABLE,
    "Timeout": UNREACHABLE,
    "InternalServerError": UNREACHABLE,
    "ServiceUnavailableError": UNREACHABLE,
}
# The answer of a provider can quote the document, so only these known reasons are kept from it.
_AI_CODES = {
    "context_length_exceeded": ("context_length_exceeded", "contextwindowexceeded", "maximum context length"),
    "content_filter": ("content_filter", "content_policy", "contentpolicyviolation"),
    "model_not_found": ("model_not_found", "model does not exist", "invalid model name"),
}
_AI_FIELD = re.compile(r"\b(service|model|error|status|code)=([^;\n]*)")
_SEPARATORS = re.compile(r"[;\s]+")
_ERROR_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,79}")
_OCR_PART = re.compile(r"\b(\w+OCRProvider): (.*?)(?=; \w+OCRProvider: |\Z)", re.DOTALL)
_TIMEOUT = re.compile(r"Step timeout after (\d+) seconds")
_AI_STEPS = ("extract_metadata_with_gpt",)
_OCR_STEPS = ("process_with_ocr", "run_ocr_providers", "process_with_azure_document_intelligence", "validate_file")
_CONVERT_STEPS = ("convert_to_pdf", "call_gotenberg", "detect_file_type")
_MESSAGE_LIMIT = 200


@dataclass(frozen=True)
class ServiceReason:
    """What one service said: its name, the kind of problem and its own message."""

    name: str
    kind: str
    message: str = ""
    local: bool = False


@dataclass(frozen=True)
class Reason:
    """Why a document is stuck. ``area`` is what was being done, ``kind`` a key of :data:`WAYS`."""

    kind: str
    area: str = AREA_STEP
    services: tuple[ServiceReason, ...] = ()
    message: str = ""
    minutes: int = 0
    attempts: int = 0
    """How often DocuElevate tried again by itself."""

    @property
    def exhausted(self) -> bool:
        """Whether the automatic attempts showed that trying again does not help."""
        from app.tasks.batch_tasks import MAX_AUTO_REPROCESS_ATTEMPTS

        return self.kind in HOPELESS_AFTER_RETRIES and self.attempts >= MAX_AUTO_REPROCESS_ATTEMPTS

    @property
    def ways(self) -> tuple[str, ...]:
        """Return what can help, the best first."""
        ways = WAYS[self.kind]
        return (*(way for way in ways if way != "retry"), *_NEW_FILE) if self.exhausted else ways


def describe_ai_failure(error: BaseException | None, provider: str, model: str) -> str:
    """Return what may be stored about a failed AI call: service, model, type, status and a known reason.

    The provider's own message can quote the document and is therefore never part of it.
    """
    parts = {"service": provider, "model": model}
    if error is not None:
        parts["error"] = type(error).__name__
        status = getattr(error, "status_code", None) or getattr(getattr(error, "response", None), "status_code", None)
        if isinstance(status, int):
            parts["status"] = str(status)
        code = find_cause(f"{getattr(error, 'code', '')} {error}", _AI_CODES)
        if code != CAUSE_OTHER:
            parts["code"] = code
    return "; ".join(f"{key}={_SEPARATORS.sub(' ', str(value))[:100]}" for key, value in parts.items())


def _clean(message: str) -> str:
    """Return a message on one short line, without web addresses and folders of the server."""
    text = " ".join(message.split()).removeprefix("Exception: ")
    text = re.sub(r"(https?://[^/\s'\"]+)[^\s'\"]*", r"\1", text)
    text = re.sub(r"(?<![\w:/])/(?:[\w.@~-]+/)+", "", text)
    return text if len(text) <= _MESSAGE_LIMIT else f"{text[: _MESSAGE_LIMIT - 1]}…"


def _ocr(detail: str) -> Reason:
    services = tuple(
        ServiceReason(
            OCR_SERVICES.get(name, name), find_cause(text, _SERVICE_MARKERS), _clean(text), name in _LOCAL_OCR
        )
        for name, text in _OCR_PART.findall(detail)
    )
    if services:
        kinds = {service.kind for service in services}
        return Reason(next(kind for kind in _DECIDING if kind in kinds), AREA_OCR, services)
    if not detail:
        return Reason(UNKNOWN, AREA_OCR)
    return Reason(find_cause(detail, _SERVICE_MARKERS), AREA_OCR, message=_clean(detail))


def _ai(message: str, detail: str) -> Reason:
    stored = {key: value.strip() for key, value in _AI_FIELD.findall(detail)}
    # Until December 2026 only the type of the error was kept.
    error = stored.get("error") or (detail.strip() if _ERROR_NAME.fullmatch(detail.strip()) else "")
    status = stored.get("status", "")
    if message.startswith("Invalid JSON"):
        kind = ANSWER
    elif stored.get("code") in _AI_KIND_BY_CODE:
        kind = _AI_KIND_BY_CODE[stored["code"]]
    elif error in _AI_KIND_BY_ERROR:
        kind = _AI_KIND_BY_ERROR[error]
    elif status:
        kind = find_cause(status, _SERVICE_MARKERS)
    else:
        kind = CAUSE_OTHER if error else UNKNOWN
    services: tuple[ServiceReason, ...] = ()
    if stored.get("service"):
        name = AI_SERVICES.get(stored["service"], stored["service"])
        if stored.get("model"):
            name = f"{name}, {stored['model']}"
        services = (ServiceReason(name, kind),)
    shown = " ".join(part for part in (error, status) if part)
    return Reason(kind, AREA_AI, services, message=shown)


def _area(step: str) -> str:
    if step in _AI_STEPS:
        return AREA_AI
    if step in _OCR_STEPS:
        return AREA_OCR
    return AREA_CONVERT if step in _CONVERT_STEPS else AREA_STEP


def explain(step: str, message: str, detail: str, cause: str = CAUSE_OTHER) -> Reason:
    """Turn a failed step into a :class:`Reason`.

    Args:
        step: The step that failed.
        message: Its short message.
        detail: The newest entry about this step in the processing log, if any.
        cause: The cause that :func:`app.utils.attention.classify_failure` found in the message.
    """
    area = _area(step)
    if cause != CAUSE_OTHER:
        return Reason(cause, area)
    if timed_out := _TIMEOUT.match(message):
        # While DocuElevate waits for a busy service, the step runs into the time limit.
        known = _ai("", detail) if area == AREA_AI and "service=" in detail else None
        return known or Reason(TIMEOUT, area, minutes=max(1, int(timed_out[1]) // 60))
    if area == AREA_OCR:
        return _ocr(detail)
    if area == AREA_AI:
        return _ai(message, detail)
    if not message:
        return Reason(UNKNOWN, area)
    if area == AREA_CONVERT:
        kind = find_cause(message, _SERVICE_MARKERS)
        # Whatever else stopped the conversion was the file itself; it gives the same result again.
        # The converter also answers 500 when it cannot open a file.
        if kind == CAUSE_OTHER or message.endswith("Status code: 500"):
            kind = CONVERSION
        return Reason(kind, area, message=_clean(message))
    return Reason(CAUSE_OTHER, area, message=_clean(message))


def explain_failures(db: Session, failures: dict[int, dict[str, str]]) -> dict[int, Reason]:
    """Return the reason of each failure of :func:`app.utils.attention.failure_details`.

    The caller has already limited *failures* to documents the person may see.
    """
    from app.tasks.batch_tasks import AUTO_REPROCESS_STEP

    if not failures:
        return {}
    newest = (
        db.query(func.max(ProcessingLog.id))
        .filter(
            ProcessingLog.file_id.in_(failures),
            ProcessingLog.step_name.in_({failure["step"] for failure in failures.values()}),
            ProcessingLog.detail.isnot(None),
            ProcessingLog.status.in_(("failure", "in_progress")),
        )
        .group_by(ProcessingLog.file_id, ProcessingLog.step_name)
    )
    details = {
        (row.file_id, row.step_name): row.detail
        for row in db.query(ProcessingLog.file_id, ProcessingLog.step_name, ProcessingLog.detail).filter(
            ProcessingLog.id.in_(newest)
        )
    }
    attempts = dict(
        db.query(ProcessingLog.file_id, func.count(ProcessingLog.id))
        .filter(ProcessingLog.file_id.in_(failures), ProcessingLog.step_name == AUTO_REPROCESS_STEP)
        .group_by(ProcessingLog.file_id)
        .all()
    )
    return {
        file_id: replace(
            explain(failure["step"], failure["error"], details.get((file_id, failure["step"])) or "", failure["cause"]),
            attempts=attempts.get(file_id, 0),
        )
        for file_id, failure in failures.items()
    }
