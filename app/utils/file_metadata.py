"""Validated manual metadata corrections shared by file and review endpoints."""

import json
from datetime import date as calendar_date
from datetime import datetime, timezone
from pathlib import Path
from typing import Annotated, Any, Self

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator, model_validator

from app.config import settings
from app.models import FileRecord
from app.utils.filename_utils import sanitize_filename
from app.utils.money import parse_money, plain_money
from app.utils.protection import raise_from_metadata

Text = Annotated[str, StringConstraints(strip_whitespace=True, max_length=300, pattern=r"^[^\x00]*$")]
Tag = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=60, pattern=r"^[^\x00]*$")]


class MetadataPatch(BaseModel):
    """Only fields that users can correct, with no implicit clearing of omitted values."""

    model_config = ConfigDict(extra="forbid")

    title: Text | None = None
    document_type: Text | None = None
    absender: Text | None = None
    empfaenger: Text | None = None
    kommunikationsart: Text | None = None
    date: Text | None = None
    tags: list[Tag] | None = Field(default=None, max_length=30)
    filename: Text | None = None
    betrag: Text | None = None
    bereich: Text | None = None

    @field_validator("date")
    @classmethod
    def validate_date(cls, value: str) -> str:
        """Accept only a real calendar date written as YYYY-MM-DD; an empty value removes the date."""
        if value and calendar_date.fromisoformat(value).isoformat() != value:
            raise ValueError("Invalid date")
        return value

    @field_validator("betrag")
    @classmethod
    def validate_amount(cls, value: str) -> str:
        """Store an amount as ``1234.56 EUR``; an empty value goes back to what was read from the letter."""
        if not value:
            return value
        money = parse_money(value)
        if money is None:
            raise ValueError("Invalid amount")
        return plain_money(*money)

    @field_validator("filename")
    @classmethod
    def clean_filename(cls, value: str) -> str:
        """Keep suggested filenames safe for delivery."""
        if not value:
            raise ValueError("Empty filename")
        return sanitize_filename(value)

    @model_validator(mode="after")
    def check_fields(self) -> Self:
        """Require one or more edits and reject explicit nulls."""
        if not self.model_fields_set or any(getattr(self, key) is None for key in self.model_fields_set):
            raise ValueError("Supply at least one field and omit null values")
        return self


def stored_metadata(file: FileRecord) -> dict[str, Any]:
    """Read the database metadata, accounting for missing or malformed legacy rows."""
    try:
        data = json.loads(file.ai_metadata or "{}")
    except (TypeError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def document_title(metadata: dict[str, Any], original_filename: str | None) -> str | None:
    """Use the same title fallback for manual corrections and automatic extraction."""
    return metadata.get("title") or metadata.get("filename") or original_filename


def _edited_fields(metadata: dict[str, Any]) -> set[str]:
    fields = metadata.get("edited_fields")
    if not isinstance(fields, list):
        return set()
    return {key for key in MetadataPatch.model_fields if key in fields and key in metadata}


def preserve_edits(current: dict[str, Any], extracted: dict[str, Any]) -> dict[str, Any]:
    """Keep human corrections, ignoring any edit markers returned by the AI."""
    result = extracted.copy()
    result.pop("edited_at", None)
    result.pop("edited_fields", None)
    fields = _edited_fields(current)
    if fields:
        result.update({key: current[key] for key in fields})
        result["edited_fields"] = sorted(fields)
        result["edited_at"] = current.get("edited_at")
    return result


def apply_metadata_patch(file: FileRecord, patch: MetadataPatch, now: datetime | None = None) -> dict[str, Any]:
    """Apply validated edits to an authorized record and refresh its existing sidecar."""
    from app.tasks.embed_metadata_into_pdf import persist_metadata

    metadata = stored_metadata(file)
    fields = _edited_fields(metadata) | patch.model_fields_set
    metadata.update(patch.model_dump(exclude_unset=True))
    metadata["edited_fields"] = sorted(fields)
    metadata["edited_at"] = (now or datetime.now(timezone.utc)).isoformat()
    file.ai_metadata = json.dumps(metadata, ensure_ascii=False)
    file.document_title = document_title(metadata, file.original_filename)
    raise_from_metadata(file, metadata)

    if file.processed_file_path:
        pdf = Path(file.processed_file_path)
        sidecar = pdf.with_suffix(".json")
        if (
            pdf.suffix.lower() == ".pdf"
            and not pdf.is_symlink()
            and not sidecar.is_symlink()
            and sidecar.resolve().is_relative_to(Path(settings.workdir).resolve())
            and sidecar.is_file()
        ):
            persist_metadata(metadata, str(pdf), file.original_file_path, str(pdf))
    return metadata
