"""The original of a document and what was changed on it, for the people who may read it (#2085)."""

from __future__ import annotations

import json
from collections.abc import Iterable
from datetime import datetime
from pathlib import Path
from typing import Any

from sqlalchemy.orm import Session

from app.config import settings
from app.models import DocumentSource, DocumentSplitProposal, DocumentVersion, FileRecord
from app.services.inbound_mail import mail_of_document, stamp_of_mail
from app.utils import document_versions as versions
from app.utils import text_layer_backfill as copies
from app.utils.arrival_stamp import stamp_of
from app.utils.file_operations import hash_file
from app.utils.i18n import translate
from app.utils.page_turns import PageEdits
from app.utils.sent_files import name_of
from app.utils.signed_pdf import is_signed
from app.utils.split_edit import dropped_pages, load_data, ranges_of, written_letters
from app.utils.stamp_renewal import renewed_at
from app.utils.text_corrections import correct_text, stored_corrections, to_json, undone
from app.utils.trash import with_trashed
from app.utils.tribe_people import tribe_people
from app.utils.user_scope import has_file_role
from app.utils.version_stamp import arrival_of, stamps_of

PDF = "application/pdf"
#: Pictures that every browser shows. Other originals can be downloaded.
_PICTURES = frozenset({"image/jpeg", "image/png", "image/gif", "image/webp"})
#: Steps with a text of their own that needs nothing filled in.
_PLAIN_STEPS = frozenset(
    {
        "convert",
        "crop",
        "details",
        "import",
        "pdfa",
        "repair",
        "signature",
        "signed_original",
        "straighten",
        "take_back",
        "text",
        "unlock",
        "unrecorded",
    }
)


class HistoryError(ValueError):
    """An earlier version cannot be used again. ``reason`` is the last part of the translation key."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def page_words(pages: Iterable[int], locale: str) -> str:
    """Return page numbers in words, such as ``Page 2`` or ``Pages 3 to 5, 8``."""
    numbers = sorted(set(pages))
    runs: list[list[int]] = []
    for number in numbers:
        if runs and number == runs[-1][-1] + 1:
            runs[-1].append(number)
        else:
            runs.append([number])
    shown = ", ".join(
        str(run[0]) if len(run) == 1 else translate("versions.page_range", locale, first=run[0], last=run[-1])
        for run in runs
    )
    return translate("versions.page_one" if len(numbers) == 1 else "versions.page_many", locale, pages=shown)


def version_name(number: int, locale: str) -> str:
    """Return what a version is called on the page."""
    return translate("versions.original", locale) if number == 0 else translate("versions.name", locale, number=number)


def _pages_text(edits: PageEdits, locale: str) -> str:
    """Say what a person did to the pages, with the page numbers of the original."""
    kept = [page.page for page in edits.pages]
    found = {
        "turn": [page.page for page in edits.pages if page.turn],
        "mirror": [page.page for page in edits.pages if page.mirror],
        "cut": [page.page for page in edits.pages if page.crop],
        "left_out": [number for number in range(1, edits.total + 1) if number not in kept],
    }
    words = [
        translate(f"versions.step_{name}", locale, pages=page_words(pages, locale))
        for name, pages in found.items()
        if pages
    ]
    if kept != sorted(kept):
        words.append(translate("versions.step_order", locale))
    if edits.as_scanned:
        words.append(translate("versions.step_as_scanned", locale))
    return ", ".join(words)


def _step_text(step: dict[str, Any], locale: str) -> str | None:
    name = step.get("step")
    if name == "turn":
        pages = step.get("pages") or [page for page, angle in enumerate(step.get("angles") or [], 1) if angle]
        if pages:
            return translate("versions.step_turn", locale, pages=page_words(pages, locale))
        return translate("versions.step_turn_none" if "angles" in step else "versions.step_turn_some", locale)
    if name == "pages":
        return _pages_text(PageEdits.from_data(step), locale)
    if name == "text" and step.get("by") == versions.PERSON:
        # The words themselves stay out of the list: it is also shown where the text is not.
        return translate("versions.step_corrected", locale, count=len(step.get("lines") or []))
    if name == "restore":
        return translate("versions.step_restore", locale, version=version_name(int(step["version"]), locale))
    return translate(f"versions.step_{name}", locale) if name in _PLAIN_STEPS else None


def _steps(row: DocumentVersion, by: str, locale: str) -> list[str]:
    found = [_step_text(step, locale) for step in json.loads(str(row.steps)) if step.get("by") == by]
    return [text for text in dict.fromkeys(found) if text]


def _title(
    row: DocumentVersion, user_id: str | None, names: dict[str | None, str], locale: str, received: str = "received"
) -> str:
    if row.kind == versions.RECEIVED:
        return translate(f"versions.{received}", locale)
    if row.kind == versions.PROCESSED:
        return translate("versions.processed", locale)
    if row.made_by is None:
        return translate("versions.edited", locale)
    if row.made_by == user_id:
        return translate("versions.edited_you", locale)
    if row.made_by == versions.DELETED_PERSON:
        return translate("versions.edited_deleted", locale)
    # Only people of the reader's own Tribes are named.
    name = names.get(str(row.made_by))
    return translate("versions.edited_by", locale, name=name) if name else translate("versions.edited", locale)


def _when(row: DocumentVersion, record: FileRecord) -> datetime | None:
    if row.kind == versions.RECEIVED:
        return record.created_at  # type: ignore[return-value]
    # A file from before versions were kept is older than its row.
    noted = any(step.get("step") == "unrecorded" for step in json.loads(str(row.steps)))
    return None if noted else row.created_at  # type: ignore[return-value]


def _looks(media_type: str | None) -> str:
    """How the pages can be shown: rendered one by one, as one picture, or not at all."""
    return "pages" if media_type == PDF else "picture" if media_type in _PICTURES else ""


def _proof(stamp: Any, label: str, url: str, locale: str) -> dict[str, Any]:
    issuer = translate(f"arrival_stamp.issuer_{stamp.issuer_state}", locale, name=stamp.authority)
    return {
        "label": translate(f"versions.{label}", locale),
        "at": stamp.stamped_at,
        "issuer": issuer,
        "renewed_at": renewed_at(stamp),
        "url": url,
    }


def _proofs(row: DocumentVersion, arrival: Any, stamps: dict[int, Any], locale: str) -> list[dict[str, Any]]:
    """The time stamps of one version: when it was sealed, by whom, and where to get the proof."""
    base, number = f"/api/files/{row.file_id}", int(row.number)
    found = []
    if arrival is not None and row.path == arrival.source_path:
        found.append(_proof(arrival, "stamp", f"{base}/download?version=stamped", locale))
    if number in stamps:
        label = "stamp" if number else "stamp_origin"
        found.append(_proof(stamps[number], label, f"{base}/versions/{number}/proof", locale))
    return found


def _without_rows(record: FileRecord, locale: str) -> list[dict[str, Any]]:
    """The two files of a document from before versions were kept."""
    found = []
    base = f"/api/files/{record.id}"
    for which, title, path, media_type in (
        ("original", "received", record.original_file_path, record.mime_type or ""),
        ("processed", "processed", record.processed_file_path, PDF),
    ):
        if versions.stored_file(path) is None:
            continue
        found.append(
            {
                "number": None,
                "name": translate("versions.original" if which == "original" else "versions.present", locale),
                "title": translate(f"versions.{title}", locale),
                "at": record.created_at if which == "original" else None,
                "changes": [],
                "automatic": [],
                "stamps": [],
                "stamp_waits": False,
                "current": which == "processed",
                "looks": _looks(media_type),
                "open_url": f"{base}/preview?version={which}",
                "download_url": f"{base}/download?version={which}",
                "can_use": False,
            }
        )
    return found


def entries(
    db: Session, record: FileRecord, user_id: str | None, locale: str, *, can_edit: bool, for_others: bool = False
) -> list[dict[str, Any]]:
    """Every version of *record*, the original first. The caller has checked that *user_id* may read the document.

    With *for_others* somebody else will read it, so *user_id* is called by name and not "you".
    """
    rows = versions.versions_of(db, int(record.id))
    if not rows:
        return _without_rows(record, locale)
    names = {person.user_id: person.name for person in tribe_people(db, user_id)}
    replaceable = can_edit and copies.processed_pdf(record) is not None and not record.signature_level
    latest = rows[-1]
    arrival, stamps = stamp_of(db, record), stamps_of(db, int(record.id))
    received = "received"
    if db.query(DocumentSource.id).filter_by(file_id=record.id).first() is not None:
        # This file did not come in, DocuElevate made it. The line above it says what came in, and when.
        received = "made_split" if record.split_parent_id is not None else "made_merge"
    found = []
    for row in rows:
        number, kept = int(row.number), versions.stored_file(row.path) is not None
        url = f"/api/files/{record.id}/versions/{number}"
        pdf = row.media_type == PDF
        proofs = _proofs(row, arrival, stamps, locale)
        found.append(
            {
                "number": number,
                "name": version_name(number, locale),
                "title": _title(row, None if for_others else user_id, names, locale, received),
                "at": _when(row, record),
                "changes": _steps(row, versions.PERSON, locale),
                "automatic": _steps(row, versions.MACHINE, locale),
                "stamps": proofs,
                "stamp_waits": bool(
                    settings.arrival_stamp_enabled and row.kind == versions.EDITED and kept and not proofs
                ),
                "current": row is latest,
                "looks": _looks(str(row.media_type)) if kept else "",
                "open_url": f"{url}/file" if kept else None,
                "download_url": f"{url}/file?download=true" if kept else None,
                "can_use": bool(replaceable and kept and pdf and row.sha256 != latest.sha256),
            }
        )
    return found


def _mail(db: Session, record: FileRecord, user_id: str | None, locale: str) -> list[dict[str, Any]]:
    """The mail the document came with, only for who may read that mail."""
    mail = mail_of_document(db, int(record.id), user_id)
    if mail is None:
        return []
    subject = mail.subject or translate("versions.source_no_subject", locale)
    stamp = stamp_of_mail(db, mail)
    url = f"/api/files/{record.id}/mail"
    return [
        {
            "text": translate("versions.source_mail", locale, subject=subject, sender=mail.sender),
            "at": mail.received_at,
            "url": url,
            "stamped_at": stamp.stamped_at if stamp else None,
            **_source_changes([], [], locale),
            "kind": "mail",
            "proof_url": f"{url}?stamped=true" if stamp else None,
        }
    ]


def _sent(db: Session, record: FileRecord, locale: str) -> list[dict[str, Any]]:
    """The photo, Office file or text that became the PDF, exactly as it was sent."""
    if versions.stored_file(record.sent_file_path) is None:
        return []
    stamp = stamp_of(db, record, sent=True)
    url = f"/api/files/{record.id}/download?version=sent"
    return [
        {
            "text": translate("versions.source_sent", locale, name=name_of(record)),
            "at": None,
            "url": url,
            "stamped_at": stamp.stamped_at if stamp else None,
            **_source_changes([], [], locale),
            "kind": "sent",
            "proof_url": f"{url}-stamped" if stamp else None,
        }
    ]


def _source_changes(numbers: list[int], changes: list[Any], locale: str) -> dict[str, str | None]:
    """Which pages of a source were turned, mirrored or cropped for the new document, in words."""
    found: dict[str, list[int]] = {"turned": [], "mirrored": [], "cropped": []}
    for page, noted in zip(numbers, changes, strict=False):
        change = noted if isinstance(noted, dict) else {"turn": noted}
        for name, key in (("turned", "turn"), ("mirrored", "mirror"), ("cropped", "crop")):
            if change.get(key):
                found[name].append(page)
    return {name: page_words(pages, locale) if pages else None for name, pages in found.items()}


def sources(db: Session, record: FileRecord, user_id: str | None, locale: str) -> list[dict[str, Any]]:
    """Where the pages came from. Only who may open the source gets its title and a link."""
    found = [*_mail(db, record, user_id, locale), *_sent(db, record, locale)]
    rows = sources_of(db, int(record.id))
    kind = "scan" if record.split_parent_id is not None else "document"
    for row in rows:
        numbers = json.loads(str(row.pages))
        pages = page_words(numbers, locale)
        changes = _source_changes(numbers, json.loads(str(row.turns)) if row.turns else [], locale)
        source = with_trashed(db.query(FileRecord)).filter(FileRecord.id == row.source_file_id).first()
        text = translate(f"versions.source_{kind}", locale, pages=pages)
        url = None
        if source is not None and source.deleted_at is None and has_file_role(source, user_id, db):
            url = f"/files/splits?scan={source.id}" if kind == "scan" else f"/files/{source.id}"
        at = source.created_at if source is not None and kind == "scan" else None
        stamp = arrival_of(db, row.source_file_id) if kind == "scan" else None
        found.append(
            {
                "text": text,
                "at": at,
                "url": url,
                "stamped_at": stamp.stamped_at if stamp else None,
                **changes,
                "kind": kind,
                "proof_url": None,
            }
        )
    return found


def _letter(letter: FileRecord | None, pages: list[int], locale: str) -> dict[str, Any]:
    return {
        "pages": page_words(pages, locale),
        "title": (letter.document_title or letter.original_filename) if letter is not None else None,
        "url": f"/files/{letter.id}" if letter is not None else None,
    }


def letters_of(db: Session, record: FileRecord, user_id: str | None, locale: str) -> dict[str, Any] | None:
    """What became of every page of a split scan: the letters in page order, and the pages that went into none.

    Only who may open a letter gets its title and a link.
    """
    row = db.query(DocumentSplitProposal).filter_by(file_id=record.id, status="applied").first()
    data = load_data(row) if row is not None else {}
    names = [part.get("name") for part in (data.get("ingest") or {}).get("parts") or []]
    ranges = ranges_of(data)
    if row is None or not names or len(names) != len(ranges):
        return None
    dropped = dropped_pages(data)
    made = {
        str(one.original_filename): one
        for one in db.query(FileRecord).filter_by(split_parent_id=record.id)
        if has_file_role(one, user_id, db)
    }
    letters, used = [], set()
    for name, (first, last) in zip(names, ranges, strict=True):
        pages = {*range(first, last + 1)} - dropped
        used |= pages
        letters.append(_letter(made.get(str(name)), [page + 1 for page in pages], locale))
    unused = [page + 1 for page in range(int(row.page_count or 0)) if page not in used]
    # Letters of an earlier division stay until the person deletes them.
    earlier = [
        _letter(made[str(part["name"])], part["source"]["pages"], locale)
        for part in written_letters(data)
        if part.get("name") not in names and str(part.get("name")) in made and part.get("source")
    ]
    return {"letters": letters, "unused": page_words(unused, locale) if unused else None, "earlier": earlier}


def visible_source(db: Session, source: DocumentSource, user_id: str | None) -> FileRecord | None:
    """The document that pages were taken from, if *user_id* may have its file.

    An original that was deleted and stays only as proof is for its owner, as in the trash.
    """
    record = with_trashed(db.query(FileRecord)).filter(FileRecord.id == source.source_file_id).first()
    if record is None or (record.deleted_at is not None and record.kept_as_proof_at is None):
        return None
    if record.deleted_at is None:
        return record if has_file_role(record, user_id, db) else None
    return record if has_file_role(record, user_id, db, minimum_role="owner") else None


def sources_of(db: Session, file_id: int) -> list[DocumentSource]:
    """Where the pages of a document came from, in order."""
    return db.query(DocumentSource).filter_by(file_id=file_id).order_by(DocumentSource.position).all()


def proof_of(db: Session, record: FileRecord, user_id: str | None) -> dict[str, Any] | None:
    """What can be put into the package of *record*, or None when nothing of it has a time stamp."""
    file_id = int(record.id)
    if not (stamp_of(db, record) or stamp_of(db, record, sent=True) or stamps_of(db, file_id)):
        return None
    visible = any(visible_source(db, one, user_id) for one in sources_of(db, file_id))
    kind = "scan" if record.split_parent_id is not None else "document"
    return {
        "url": f"/api/files/{file_id}/versions/proof",
        "others": len(versions.versions_of(db, file_id)) > 2,
        "sources": kind if visible else None,
    }


def history_of(
    db: Session, record: FileRecord, user_id: str | None, locale: str, *, can_edit: bool
) -> dict[str, Any] | None:
    """Everything for the section "Original and changes", or ``None`` when no file of the document is there."""
    found = entries(db, record, user_id, locale, can_edit=can_edit)
    if not found:
        return None
    return {
        "entries": found,
        "sources": sources(db, record, user_id, locale),
        "made": letters_of(db, record, user_id, locale),
        "proof": proof_of(db, record, user_id),
        "comparable": [one for one in found if one["number"] is not None and one["looks"]],
    }


def use_again(db: Session, record: FileRecord, number: int, user_id: str | None) -> None:
    """Make a new version with the content of version *number*. The caller holds the row, commits and queues the copies.

    Raises:
        HistoryError: The version cannot be used, or it is the present one.
    """
    versions.keep_present(db, record)
    rows = versions.versions_of(db, int(record.id))
    chosen = next((row for row in rows if row.number == number), None)
    kept = versions.stored_file(str(chosen.path)) if chosen is not None and chosen.path else None
    if chosen is None or kept is None:
        raise HistoryError("gone")
    if chosen.sha256 == rows[-1].sha256:
        raise HistoryError("current")
    present: Path | None = copies.processed_pdf(record)
    if chosen.media_type != PDF or present is None:
        raise HistoryError("no_pdf")
    if any(is_signed(path) for path in (kept, present, record.original_file_path)):
        raise HistoryError("signed")
    if hash_file(str(kept)) != chosen.sha256:
        raise HistoryError("damaged")
    edits = versions.chosen_edits(rows, number)
    # The next processing run starts from the original again and has to change the pages the same way.
    record.page_turns = json.dumps(edits.to_data()) if edits is not None else None  # type: ignore[assignment]
    record.page_turns_by = user_id if edits is not None else None  # type: ignore[assignment]
    before, wanted = stored_corrections(record), versions.chosen_corrections(rows, number)
    if before or wanted:
        had = [one.plain for one in before if not one.lost and one.present is None]
        back = [undone(one) for one in had if one not in wanted]
        record.ocr_text = correct_text(  # type: ignore[assignment]
            str(record.ocr_text or ""), [*back, *(one for one in wanted if one not in had)]
        )
        record.text_corrections = to_json(wanted)  # type: ignore[assignment]
        record.text_corrections_by = user_id if wanted else None  # type: ignore[assignment]
    step = {"step": "restore", "version": number, "by": versions.PERSON}
    copies.put_processed(db, int(record.id), present, kept.read_bytes(), step, made_by=user_id, made_from=number)
