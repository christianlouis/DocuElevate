"""Webhook destination (#1558): settings, payload template and signature. Nothing in here touches the database.

A person writes the payload themselves, so a template is code from an untrusted author that runs on the server. It is
Jinja2, but only a small part of it: values, a few filters, ``if`` and ``for`` over the short lists of the payload.
Calls, arithmetic, string building, macros and imports are refused when the template is saved and again before it runs,
and the size of every intermediate result is limited.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import re
import secrets
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import quote, urlsplit

from jinja2 import ChainableUndefined, TemplateError, UndefinedError, nodes
from jinja2.runtime import LoopContext
from jinja2.sandbox import ImmutableSandboxedEnvironment

from app.utils.destination_rules import LEVEL_KEY, LEVEL_LIMITS

EVENT_PROCESSED = "document.processed"
EVENT_DISTRIBUTED = "document.distributed"
EVENTS = (EVENT_PROCESSED, EVENT_DISTRIBUTED)
#: Version of the payload's fields. A field may be added under the same number, never renamed or removed.
PAYLOAD_VERSION = "1.0"

METHODS = ("POST", "PUT", "PATCH")
FILE_MODES = ("none", "link", "base64", "multipart")
CONTENT_JSON = "application/json"
CONTENT_FORM = "application/x-www-form-urlencoded"
CONTENT_TYPES = (CONTENT_JSON, CONTENT_FORM)

#: Without another choice only documents up to C leave through a webhook; D1 and above need the owner's release.
DEFAULT_LEVEL = "C"

MAX_TEMPLATE = 20_000
MAX_HEADERS = 20
MAX_LINK_DAYS = 30
DEFAULT_LINK_DAYS = 7
#: Largest document that is put into a request. Beyond that only a link makes sense.
MAX_FILE_BYTES = 20 * 1024 * 1024
MAX_BODY_CHARS = 40_000_000
_MAX_WORK_CHARS = 10 * MAX_BODY_CHARS
_MAX_SEPARATOR = 20

SIGNATURE_HEADER = "X-DocuElevate-Signature"
#: How long the previous key still signs too after a new one was made.
KEY_OVERLAP = timedelta(hours=24)

_CONFIG_KEYS = ("url", "method", "event", "content_type", "template", "include_text", "file_mode", "link_days")
_SCOPE_KEYS = ("scope", "tribe_id")
_HEADER_NAME = re.compile(r"[A-Za-z0-9!#$%&'*+.^_`|~-]{1,100}")
_OWN_HEADERS = frozenset(
    {"host", "content-length", "content-type", "transfer-encoding", "connection", "upgrade", "te", "trailer", "expect"}
)


class WebhookConfigError(ValueError):
    """The settings cannot be stored. ``key`` names the text under ``outgoing_webhook.error_``."""

    def __init__(self, key: str, **params: Any) -> None:
        super().__init__(key)
        self.key = key
        self.params = params


class PayloadError(ValueError):
    """The payload cannot be built for this document; repeating the call changes nothing."""


# ---------------------------------------------------------------------------
# Template
# ---------------------------------------------------------------------------

_ALLOWED_NODES = (
    nodes.Template,
    nodes.Output,
    nodes.TemplateData,
    nodes.Name,
    nodes.Getattr,
    nodes.Getitem,
    nodes.Const,
    nodes.Filter,
    nodes.If,
    nodes.For,
    nodes.CondExpr,
    nodes.Compare,
    nodes.Operand,
    nodes.And,
    nodes.Or,
    nodes.Not,
)
#: The only things a template may loop over. All of them are short.
LOOPS = frozenset({"document.tags", "document.amounts", "document.persons", "deadlines", "destinations"})
#: Values that exist only with the matching release in the settings.
_NEEDS_TEXT = "document.text"
_NEEDS_FILE = {"file.url": "link", "file.base64": "base64"}


def _path(node: nodes.Node) -> str | None:
    """Return ``a.b`` for a plain lookup such as ``a.b`` or ``a['b']``, else None."""
    if isinstance(node, nodes.Name):
        return str(node.name)
    if isinstance(node, nodes.Getattr):
        base = _path(node.node)
        return f"{base}.{node.attr}" if base else None
    if isinstance(node, nodes.Getitem) and isinstance(node.arg, nodes.Const) and isinstance(node.arg.value, str):
        base = _path(node.node)
        return f"{base}.{node.arg.value}" if base else None
    return None


class _UnknownField(ChainableUndefined):
    """Refuses a field that does not exist, also in front of a filter. Used with the sample, where all are filled."""

    def __init__(self, hint: str | None = None, obj: Any = None, name: str | None = None, exc: Any = None) -> None:
        if name is not None:
            raise UndefinedError(f"unknown field {name!r}")
        super().__init__(hint)


class _Environment(ImmutableSandboxedEnvironment):
    """Looks only into the payload's own fields, never at attributes of Python objects."""

    def getattr(self, obj: Any, attribute: str) -> Any:
        if isinstance(obj, dict):
            return obj[attribute] if attribute in obj else self.undefined(name=attribute)
        if isinstance(obj, LoopContext) and attribute in {"index", "index0", "first", "last", "length"}:
            return getattr(obj, attribute)
        return self.undefined(name=attribute)

    def getitem(self, obj: Any, argument: Any) -> Any:
        if isinstance(argument, str):
            return self.getattr(obj, argument)
        if isinstance(obj, list) and isinstance(argument, int) and -len(obj) <= argument < len(obj):
            return obj[argument]
        return ChainableUndefined(name=str(argument))


def _text(value: Any) -> str:
    return "" if value is None or isinstance(value, ChainableUndefined) else str(value)


def _to_json(value: Any) -> str:
    return json.dumps(None if isinstance(value, ChainableUndefined) else value, ensure_ascii=False)


def _join(value: Any, separator: str = ", ") -> str:
    if not isinstance(value, list) or len(str(separator)) > _MAX_SEPARATOR:
        raise PayloadError("join works on a list and a short separator")
    return str(separator).join(_text(item) for item in value)


def _default(value: Any, fallback: Any = "") -> Any:
    return fallback if isinstance(value, ChainableUndefined) or value in (None, "", []) else value


def _truncate(value: Any, length: int = 255) -> str:
    return _text(value)[: max(int(length), 0)]


def _length(value: Any) -> int:
    return len(value) if isinstance(value, (str, list)) else 0


def _filters() -> dict[str, Callable[..., Any]]:
    """Return the allowed filters. Together they may only produce a limited amount of text per payload."""
    spent = 0

    def limited(function: Callable[..., Any]) -> Callable[..., Any]:
        def run(*args: Any, **kwargs: Any) -> Any:
            nonlocal spent
            result = function(*args, **kwargs)
            spent += len(result) if isinstance(result, str) else 1
            if spent > _MAX_WORK_CHARS or (isinstance(result, str) and len(result) > MAX_BODY_CHARS):
                raise PayloadError("The payload is too large")
            return result

        return run

    plain: dict[str, Callable[..., Any]] = {
        "tojson": _to_json,
        "default": _default,
        "join": _join,
        "truncate": _truncate,
        "length": _length,
        "upper": lambda value: _text(value).upper(),
        "lower": lambda value: _text(value).lower(),
        "trim": lambda value: _text(value).strip(),
        "urlencode": lambda value: quote(_text(value), safe=""),
    }
    return {name: limited(function) for name, function in plain.items()}


def _environment(strict: bool) -> _Environment:
    env = _Environment(
        autoescape=False,  # nosec B701 - the result is JSON or a form, never HTML
        undefined=_UnknownField if strict else ChainableUndefined,
        finalize=lambda value: "" if value is None else value,
        keep_trailing_newline=True,
    )
    env.filters = _filters()
    env.globals = {}
    env.tests = {}
    return env


def _check_template(source: str) -> set[str]:
    """Return the fields *source* reads. Raises :class:`WebhookConfigError` for anything outside the small language."""
    if len(source) > MAX_TEMPLATE:
        raise WebhookConfigError("template_long", limit=MAX_TEMPLATE)
    env = _environment(strict=True)
    try:
        tree = env.parse(source)
    except TemplateError as exc:
        raise WebhookConfigError("template_syntax", line=getattr(exc, "lineno", None) or 1) from exc
    used: set[str] = set()

    def visit(node: nodes.Node, in_loop: bool) -> None:
        if not isinstance(node, _ALLOWED_NODES):
            raise WebhookConfigError("template_element", element=type(node).__name__)
        if isinstance(node, nodes.Filter) and (node.name not in env.filters or node.node is None):
            raise WebhookConfigError("template_element", element=node.name)
        if isinstance(node, nodes.For):
            if in_loop or node.recursive or node.test is not None or _path(node.iter) not in LOOPS:
                raise WebhookConfigError("template_loop", names=", ".join(sorted(LOOPS)))
            if not isinstance(node.target, nodes.Name):
                raise WebhookConfigError("template_element", element="for")
        path = _path(node)
        if path:
            used.add(path)
        for child in node.iter_child_nodes():
            visit(child, in_loop or isinstance(node, nodes.For))

    visit(tree, False)
    return used


def render(source: str, context: dict[str, Any], *, strict: bool = False) -> str:
    """Fill the template. An empty one gives the whole context as JSON. Raises :class:`PayloadError`."""
    if not source.strip():
        return json.dumps(context, ensure_ascii=False)
    try:
        _check_template(source)
        parts: list[str] = []
        size = 0
        for part in _environment(strict).from_string(source).generate(context):
            size += len(part)
            if size > MAX_BODY_CHARS:
                raise PayloadError("The payload is too large")
            parts.append(part)
        return "".join(parts)
    except (TemplateError, WebhookConfigError, TypeError, ValueError) as exc:
        if isinstance(exc, PayloadError):
            raise
        raise PayloadError(f"The template cannot be filled: {str(exc)[:200]}") from exc


# ---------------------------------------------------------------------------
# Settings
# ---------------------------------------------------------------------------


def is_tribe_webhook(config: Any) -> bool:
    """Whether this destination belongs to a Tribe instead of one person."""
    return isinstance(config, dict) and config.get("scope") == "tribe"


def with_level_limit(config: dict[str, Any]) -> dict[str, Any]:
    """Return *config* with a protection-level limit. A webhook never goes without one."""
    if config.get(LEVEL_KEY) in (None, ""):
        return {**config, LEVEL_KEY: DEFAULT_LEVEL}
    return config


def _clean_url(raw: Any) -> str:
    """Return the address, which must be HTTPS unless the operator allowed a host in their own network."""
    from app.utils.network import is_blocked_integration_host, is_private_ip

    url = str(raw or "").strip()
    try:
        parts = urlsplit(url)
        _ = parts.port
    except ValueError as exc:
        raise WebhookConfigError("url") from exc
    if (
        parts.scheme not in {"http", "https"}
        or not parts.hostname
        or len(url) > 2000
        or re.search(r"[\s\x00-\x1f]", url)
    ):
        raise WebhookConfigError("url")
    if parts.username or parts.password:
        raise WebhookConfigError("url_password")
    if is_blocked_integration_host(parts.hostname):
        raise WebhookConfigError("url_private")
    if parts.scheme == "http" and not is_private_ip(parts.hostname):
        raise WebhookConfigError("url_https")
    return url


def clean_config(raw: dict[str, Any] | None) -> dict[str, Any]:
    """Return the settings to store; keys of other features stay as they are.

    Raises:
        WebhookConfigError: With the text that tells the person what to change.
    """
    raw = dict(raw or {})
    own = {key: raw.pop(key, None) for key in _CONFIG_KEYS}
    raw.pop("header_names", None)
    result: dict[str, Any] = {
        **raw,
        "url": _clean_url(own["url"]),
        "method": own["method"] or "POST",
        "event": own["event"] or EVENT_PROCESSED,
        "content_type": own["content_type"] or CONTENT_JSON,
        "template": own["template"] or "",
        "include_text": own["include_text"] if own["include_text"] is not None else False,
        "file_mode": own["file_mode"] or "none",
        "link_days": own["link_days"] if own["link_days"] is not None else DEFAULT_LINK_DAYS,
    }
    for key, allowed in (
        ("method", METHODS),
        ("event", EVENTS),
        ("content_type", CONTENT_TYPES),
        ("file_mode", FILE_MODES),
        ("include_text", (True, False)),
    ):
        if result[key] not in allowed:
            raise WebhookConfigError("choice", field=key)
    days = result["link_days"]
    if isinstance(days, bool) or not isinstance(days, int) or not 1 <= days <= MAX_LINK_DAYS:
        raise WebhookConfigError("link_days", limit=MAX_LINK_DAYS)
    if not isinstance(result["template"], str):
        raise WebhookConfigError("choice", field="template")
    if result["content_type"] == CONTENT_FORM and (
        result["file_mode"] == "multipart" or not result["template"].strip()
    ):
        raise WebhookConfigError("form")
    result = with_level_limit(result)
    if result[LEVEL_KEY] not in LEVEL_LIMITS:
        raise WebhookConfigError("choice", field=LEVEL_KEY)
    _check_releases(result)
    _check_result(result)
    return result


def _check_releases(config: dict[str, Any]) -> None:
    """A template may only use the full text and the file when the settings release them."""
    used = _check_template(config["template"])
    if _NEEDS_TEXT in used and not config["include_text"]:
        raise WebhookConfigError("needs_text")
    for field, mode in _NEEDS_FILE.items():
        if field in used and config["file_mode"] != mode:
            raise WebhookConfigError("needs_file", field=field)


def _check_result(config: dict[str, Any]) -> None:
    """Fill the template with the sample document, so that a typing error shows now and not at the first letter."""
    try:
        text = render(config["template"], sample_context(config), strict=True)
    except PayloadError as exc:
        raise WebhookConfigError("template_fill", reason=str(exc)) from exc
    if config["content_type"] == CONTENT_JSON:
        try:
            json.loads(text)
        except ValueError as exc:
            raise WebhookConfigError("template_json", line=getattr(exc, "lineno", 1)) from exc


def clean_headers(raw: Any, stored: dict[str, str] | None = None) -> dict[str, str]:
    """Return the headers to store. An empty value keeps the stored one, because stored values are never shown."""
    if raw is None:
        return dict(stored or {})
    if not isinstance(raw, dict) or len(raw) > MAX_HEADERS:
        raise WebhookConfigError("headers", limit=MAX_HEADERS)
    known = {name.lower(): value for name, value in (stored or {}).items()}
    result: dict[str, str] = {}
    for raw_name, raw_value in raw.items():
        name = str(raw_name).strip()
        value = str(raw_value or "").strip() or known.get(name.lower(), "")
        if (
            not _HEADER_NAME.fullmatch(name)
            or name.lower() in _OWN_HEADERS
            or name.lower().startswith("x-docuelevate-")
        ):
            raise WebhookConfigError("header_name", name=name[:60])
        if not value or len(value) > 4000 or re.search(r"[\x00-\x1f\x7f]", value) or not value.isascii():
            raise WebhookConfigError("header_value", name=name)
        result[name] = value
    return result


def new_signing_key() -> str:
    """Return a new random key."""
    return f"whsec_{secrets.token_urlsafe(32)}"


def clean_credentials(raw: dict[str, Any] | None, stored: dict[str, Any] | None = None) -> dict[str, Any]:
    """Return the secrets to store. The signing key is the server's own; a value from outside is ignored."""
    stored = stored or {}
    result: dict[str, Any] = {
        "headers": clean_headers((raw or {}).get("headers"), stored.get("headers")),
        "signing_key": stored.get("signing_key") or new_signing_key(),
    }
    for key in ("previous_signing_key", "previous_until"):
        if stored.get(key):
            result[key] = stored[key]
    return result


def rotate_signing_key(stored: dict[str, Any], now: datetime | None = None) -> dict[str, Any]:
    """Return *stored* with a new signing key; the old one signs along for :data:`KEY_OVERLAP`."""
    now = now or datetime.now(timezone.utc)
    result = {**stored, "signing_key": new_signing_key()}
    if stored.get("signing_key"):
        result.update(previous_signing_key=stored["signing_key"], previous_until=(now + KEY_OVERLAP).isoformat())
    return result


# ---------------------------------------------------------------------------
# Request
# ---------------------------------------------------------------------------


def event_id(integration_id: int, file_id: int, event: str) -> str:
    """Return the id that stays the same for every repetition, so that a receiver can drop doubles."""
    return f"evt_{integration_id}_{file_id}_{event.rsplit('.', 1)[-1]}"


def sign(body: bytes, credentials: dict[str, Any], now: float | None = None) -> str:
    """Return the signature header: ``t=<seconds>,v1=<hex>``, with a second ``v1`` while a key is being replaced.

    The signed text is ``<t>.<body>``, so that a receiver can refuse an old request that somebody sends again.
    """
    now = time.time() if now is None else now
    stamp = str(int(now))
    keys = [credentials["signing_key"]]
    until = credentials.get("previous_until")
    if credentials.get("previous_signing_key") and until and datetime.fromisoformat(until).timestamp() > now:
        keys.append(credentials["previous_signing_key"])
    signed = stamp.encode() + b"." + body
    return ",".join(
        [f"t={stamp}", *(f"v1={hmac.new(key.encode(), signed, hashlib.sha256).hexdigest()}" for key in keys)]
    )


@dataclass(frozen=True)
class WebhookRequest:
    """One request, ready to be sent."""

    method: str
    url: str
    headers: dict[str, str]
    body: bytes
    delivery_id: str


def _multipart(payload: str, file_name: str, content_type: str, content: bytes) -> tuple[bytes, str]:
    """Return the body with the parts ``payload`` (JSON) and ``file``, and its content type."""
    boundary = f"docuelevate-{uuid.uuid4().hex}"
    # The name goes into a header: nothing in it may end the quotes or the line.
    safe = re.sub(r'[\x00-\x1f\x7f"\\]', "_", file_name)
    head = (
        f'--{boundary}\r\nContent-Disposition: form-data; name="payload"\r\n'
        f"Content-Type: {CONTENT_JSON}\r\n\r\n{payload}\r\n"
        f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="{safe}"\r\n'
        f"Content-Type: {content_type}\r\n\r\n"
    )
    return head.encode() + content + f"\r\n--{boundary}--\r\n".encode(), f"multipart/form-data; boundary={boundary}"


def build_request(
    config: dict[str, Any],
    credentials: dict[str, Any],
    context: dict[str, Any],
    file_content: bytes | None = None,
    *,
    test: bool = False,
) -> WebhookRequest:
    """Return the signed request for *context*. Raises :class:`PayloadError` when the payload is unusable."""
    text = render(config["template"], context)
    if config["content_type"] == CONTENT_JSON:
        try:
            json.loads(text)
        except ValueError as exc:
            raise PayloadError("The template does not give valid JSON for this document") from exc
    content_type = (
        f"{config['content_type']}; charset=utf-8" if config["content_type"] == CONTENT_FORM else CONTENT_JSON
    )
    body = text.encode()
    if config["file_mode"] == "multipart":
        body, content_type = _multipart(
            text, context["file"]["name"], context["file"]["content_type"], file_content or b""
        )
    delivery_id = str(uuid.uuid4())
    headers = {
        "User-Agent": "DocuElevate-Webhook/1.0",
        **credentials.get("headers", {}),
        "Content-Type": content_type,
        "X-DocuElevate-Event": context["event"],
        "X-DocuElevate-Event-Id": context["id"],
        "X-DocuElevate-Delivery": delivery_id,
        "X-DocuElevate-Webhook-Version": PAYLOAD_VERSION,
        SIGNATURE_HEADER: sign(body, credentials),
    }
    if test:
        headers["X-DocuElevate-Test"] = "true"
    return WebhookRequest(config["method"], config["url"], headers, body, delivery_id)


# ---------------------------------------------------------------------------
# Sample document and ready-made payloads
# ---------------------------------------------------------------------------

SAMPLE_PDF = (
    b"%PDF-1.4\n1 0 obj<</Type/Catalog/Pages 2 0 R>>endobj\n2 0 obj<</Type/Pages/Kids[3 0 R]/Count 1>>endobj\n"
    b"3 0 obj<</Type/Page/Parent 2 0 R/MediaBox[0 0 300 150]>>endobj\n"
    b"xref\n0 4\n0000000000 65535 f \n0000000009 00000 n \n0000000052 00000 n \n0000000101 00000 n \n"
    b"trailer<</Size 4/Root 1 0 R>>\nstartxref\n164\n%%EOF\n"
)


def sample_context(config: dict[str, Any]) -> dict[str, Any]:
    """Return a made-up document with every field filled, for the check on saving, the preview and the test."""
    import base64

    mode = config.get("file_mode")
    return {
        "version": PAYLOAD_VERSION,
        "id": event_id(0, 0, config.get("event") or EVENT_PROCESSED),
        "event": config.get("event") or EVENT_PROCESSED,
        "sent_at": "2026-01-15T09:30:00+00:00",
        "document": {
            "id": 0,
            "title": 'Invoice "January"',
            "date": "2026-01-14",
            "received": "2026-01-15",
            "sender": "Example Energy Ltd",
            "recipient": "Alex Example",
            "persons": ["Alex Example"],
            "type": "Invoice",
            "topic": "Home",
            "protection_level": "B",
            "amounts": ["84.20 EUR"],
            "reference": "2026-0042",
            "tags": ["electricity", "invoice"],
            "summary": "Electricity bill for January.\nPayable by the end of the month.",
            "url": "https://docuelevate.example.com/files/0",
            "text": "Example Energy Ltd\nInvoice 2026-0042\nTotal: 84.20 EUR" if config.get("include_text") else None,
        },
        "deadlines": [
            {
                "kind": "payment_due",
                "label": "Pay the electricity bill",
                "due_date": "2026-01-31",
                "amount": "84.20",
                "currency": "EUR",
            }
        ],
        "destinations": [{"name": "Archive", "type": "DROPBOX", "status": "delivered"}],
        "file": {
            "name": "2026-01-14_Example.pdf",
            "content_type": "application/pdf",
            "size": len(SAMPLE_PDF),
            "url": "https://docuelevate.example.com/api/share/sample/download" if mode == "link" else None,
            "base64": base64.b64encode(SAMPLE_PDF).decode() if mode == "base64" else None,
        },
    }


#: Ready-made settings the form offers. The key names the text under ``outgoing_webhook.preset_``.
PRESETS: tuple[dict[str, Any], ...] = (
    {"key": "json", "config": {"template": "", "file_mode": "none"}, "headers": []},
    {"key": "n8n", "config": {"template": "", "file_mode": "multipart"}, "headers": []},
    {
        "key": "postmark",
        "config": {
            "url": "https://api.postmarkapp.com/email",
            "file_mode": "base64",
            "template": """{
  "From": "you@example.com",
  "To": "recipient@example.com",
  "Subject": {{ document.title | default("Document") | truncate(200) | tojson }},
  "TextBody": {{ document.summary | default("") | tojson }},
  "MessageStream": "outbound",
  "Attachments": [
    {
      "Name": {{ file.name | tojson }},
      "Content": {{ file.base64 | tojson }},
      "ContentType": {{ file.content_type | tojson }}
    }
  ]
}""",
        },
        "headers": ["X-Postmark-Server-Token"],
    },
    {
        "key": "sendgrid",
        "config": {
            "url": "https://api.sendgrid.com/v3/mail/send",
            "file_mode": "base64",
            "template": """{
  "personalizations": [{"to": [{"email": "recipient@example.com"}]}],
  "from": {"email": "you@example.com"},
  "subject": {{ document.title | default("Document") | truncate(200) | tojson }},
  "content": [{"type": "text/plain", "value": {{ document.summary | default("-") | tojson }}}],
  "attachments": [
    {
      "content": {{ file.base64 | tojson }},
      "filename": {{ file.name | tojson }},
      "type": {{ file.content_type | tojson }}
    }
  ]
}""",
        },
        "headers": ["Authorization"],
    },
    {
        "key": "twilio",
        "config": {
            "url": "https://api.twilio.com/2010-04-01/Accounts/ACCOUNT_SID/Messages.json",
            "content_type": CONTENT_FORM,
            "file_mode": "none",
            "template": "From=%2B15550100&To=%2B15550101&Body={{ document.title | default('Document') | urlencode }}",
        },
        "headers": ["Authorization"],
    },
)
