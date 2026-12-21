"""Agent-readable companion files (#1578): a Markdown file with a YAML header next to every delivered PDF.

Agents and other models can then work with the documents without MCP and without a running server. The file
``<name>.md`` sits next to ``<name>.pdf`` in the destination; ``_index/YYYY-MM.md`` in the destination's root
folder lists the documents of one month as a Markdown table.

Protection levels (#1577) are not built yet. Until they are, a document marked private gets header data only
(level ``D2``); every other document also gets its short description (level ``C``). Level ``E`` (no file at all)
is reserved for #1577 and is never produced here.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import date, datetime, timezone
from typing import Any

from app.utils.filename_utils import sanitize_filename
from app.utils.metadata_prompt import filename_date

#: Version of the header layout. Raise it when a field changes meaning or is removed.
SIDECAR_FORMAT = 1

#: Destination types that store files in folders and can take a companion file.
SIDECAR_TYPES: frozenset[str] = frozenset(
    {"DROPBOX", "WEBDAV", "NEXTCLOUD", "FTP", "SFTP", "RCLONE", "ICLOUD", "S3", "ONEDRIVE", "SHAREPOINT"}
)

#: Config key of the per-destination switch. Missing means "never decided": off, with a one-time hint.
SIDECAR_CONFIG_KEY = "agent_sidecar"

INDEX_FOLDER = "_index"

_CURRENCY_RE = re.compile(r"\b(EUR|USD|CHF|GBP)\b|([€$£])")
_SYMBOLS = {"€": "EUR", "$": "USD", "£": "GBP"}
_UNKNOWN = {"", "unknown", "unbekannt", "none", "null"}


def sidecar_enabled(cfg: dict[str, Any] | None) -> bool:
    """Return whether the destination config has the companion file switched on."""
    return bool(cfg) and cfg.get(SIDECAR_CONFIG_KEY) is True


def sidecar_name(delivered_name: str) -> str:
    """Return the companion file name for a delivered file: ``a/b/Brief.pdf`` -> ``Brief.md``."""
    base = sanitize_filename(delivered_name.replace("\\", "/").rsplit("/", 1)[-1]) or "document"
    stem = base.rsplit(".", 1)[0] if "." in base else base
    return f"{stem or 'document'}.md"


def protection_level(record: Any) -> str:
    """Return the provisional protection level until #1577 provides ``agent_view()``."""
    return "D2" if bool(getattr(record, "is_private", False)) else "C"


def _metadata(record: Any) -> dict[str, Any]:
    try:
        data = json.loads(getattr(record, "ai_metadata", None) or "{}")
    except (TypeError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _text(value: Any) -> str | None:
    if value is None or isinstance(value, (dict, list)):
        return None
    text = str(value).strip()
    return None if text.lower() in _UNKNOWN else text


def document_date(record: Any) -> date | None:
    """Return the document date taken from the AI file name, or None when it has none."""
    found = filename_date(str(_metadata(record).get("filename") or ""))
    return date.fromisoformat(found) if found else None


def index_month(record: Any) -> tuple[int, int]:
    """Return (year, month) the document is listed under: its document date, else its intake date."""
    found = document_date(record)
    if found:
        return found.year, found.month
    created = getattr(record, "created_at", None) or datetime.now(timezone.utc)
    return created.year, created.month


def _amount(metadata: dict[str, Any]) -> tuple[str | None, str | None]:
    amounts = metadata.get("monetary_amounts")
    first = amounts[0] if isinstance(amounts, list) and amounts else None
    text = _text(first)
    if not text:
        return None, None
    match = _CURRENCY_RE.search(text)
    currency = (match.group(1) or _SYMBOLS.get(match.group(2) or "")) if match else None
    return text, currency


def _tags(metadata: dict[str, Any]) -> list[str]:
    tags = metadata.get("tags")
    if isinstance(tags, str):
        tags = [part for part in tags.split(",")]
    if not isinstance(tags, list):
        return []
    return [t for t in (_text(tag) for tag in tags) if t][:10]


@dataclass
class TaxSummary:
    """The tax entry shown in the header (one per document; the first that is not rejected)."""

    year: int
    category: str
    status: str


def sidecar_fields(
    record: Any, *, base_url: str, tax: TaxSummary | None = None, now: datetime | None = None
) -> dict[str, Any]:
    """Return the header fields in their fixed order (format 1)."""
    metadata = _metadata(record)
    amount, currency = _amount(metadata)
    found = document_date(record)
    original = getattr(record, "original_filename", None)
    return {
        "format": SIDECAR_FORMAT,
        "docuelevate_id": int(record.id),
        "titel": _text(metadata.get("title")),
        "datum": found.isoformat() if found else None,
        "absender": _text(metadata.get("correspondent")) or _text(metadata.get("absender")),
        "empfaenger": _text(metadata.get("empfaenger")),
        "typ": _text(metadata.get("document_type")) or _text(metadata.get("kommunikationsart")),
        "betrag": amount,
        "waehrung": currency,
        "schutzstufe": protection_level(record),
        "steuer": (
            {"jahr": tax.year, "kategorie": tax.category, "zweck": None, "anteil": None, "status": tax.status}
            if tax
            else None
        ),
        "projekt": None,
        "tags": _tags(metadata),
        "original": sanitize_filename(str(original).replace("\\", "/").rsplit("/", 1)[-1]) if original else None,
        "link": f"{base_url.rstrip('/')}/files/{int(record.id)}" if base_url else None,
        "aktualisiert": (now or datetime.now(timezone.utc)).replace(microsecond=0).isoformat(),
    }


def _scalar(value: Any) -> str:
    """Render one YAML scalar. Strings are JSON-quoted, which is valid YAML and escapes every special character."""
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    return json.dumps(str(value), ensure_ascii=False)


def _yaml(fields: dict[str, Any]) -> str:
    lines: list[str] = []
    for key, value in fields.items():
        if isinstance(value, dict):
            lines.append(f"{key}:")
            lines.extend(f"  {sub}: {_scalar(item)}" for sub, item in value.items())
        elif isinstance(value, list):
            lines.append(f"{key}: [{', '.join(_scalar(item) for item in value)}]")
        else:
            lines.append(f"{key}: {_scalar(value)}")
    return "\n".join(lines)


def render_sidecar(
    record: Any, *, base_url: str, tax: TaxSummary | None = None, now: datetime | None = None
) -> str | None:
    """Return the companion file text for *record*, or None when its level allows no file (``E``, #1577)."""
    level = protection_level(record)
    if level == "E":
        return None
    fields = sidecar_fields(record, base_url=base_url, tax=tax, now=now)
    body = ""
    if level == "C":
        summary = _text(_metadata(record).get("summary"))
        if summary:
            body = summary.replace("\r\n", "\n").strip() + "\n"
    title = fields["titel"] or sidecar_name(str(getattr(record, "original_filename", "") or "document"))[:-3]
    return f"---\n{_yaml(fields)}\n---\n\n# {_line(title)}\n\n{body}"


def _line(value: Any) -> str:
    """Return *value* as one line of Markdown text."""
    return " ".join(str(value or "").split())


def _cell(value: Any) -> str:
    return _line(value).replace("|", "\\|") or "–"


def render_month_index(year: int, month: int, rows: list[tuple[Any, str, TaxSummary | None]]) -> str:
    """Return ``_index/YYYY-MM.md``: one table row per document (record, delivered file name, tax entry).

    Private documents (level D2) are listed with header data only, like their companion files.
    """
    header = (
        f"# Dokumente {year:04d}-{month:02d}\n\n"
        "| Datum | Titel | Absender | Typ | Betrag | Steuer-Kategorie | Datei |\n"
        "|---|---|---|---|---|---|---|\n"
    )

    def sort_key(row: tuple[Any, str, TaxSummary | None]) -> tuple[str, int]:
        found = document_date(row[0])
        return (found.isoformat() if found else "9999", int(row[0].id))

    lines = []
    for record, delivered, tax in sorted(rows, key=sort_key):
        fields = sidecar_fields(record, base_url="", tax=tax)
        name = sanitize_filename(delivered.replace("\\", "/").rsplit("/", 1)[-1])
        lines.append(
            "| "
            + " | ".join(
                [
                    _cell(fields["datum"]),
                    _cell(fields["titel"]),
                    _cell(fields["absender"]),
                    _cell(fields["typ"]),
                    _cell(fields["betrag"]),
                    _cell(tax.category if tax else None),
                    _cell(name),
                ]
            )
            + " |"
        )
    return header + "\n".join(lines) + ("\n" if lines else "")


def index_root(folder_template: str | None) -> str:
    """Return the destination's root folder: the configured folder up to its first ``{…}`` segment."""
    segments = str(folder_template or "").replace("\\", "/").split("/")
    kept: list[str] = []
    for segment in segments:
        if "{" in segment or "}" in segment:
            break
        kept.append(segment)
    return "/".join(kept).rstrip("/")
