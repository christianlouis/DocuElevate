"""One ZIP file that proves a document to somebody who has no DocuElevate (#2089).

It holds the file as received, the present version, their time stamps with the certificates to check them, a page that
says what was changed, and the commands to check it all. File names inside are plain ASCII and never those of the
document, so that a command can be copied as it stands.

Every file is hashed while it is packed. If one is not what was noted, there is no package.
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import tempfile
import zipfile
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from sqlalchemy.orm import Session

from app.config import settings
from app.models import DocumentVersion, FileRecord
from app.services import document_history as history
from app.utils import arrival_stamp, evidence_record
from app.utils import document_versions as versions
from app.utils.file_operations import hash_file
from app.utils.i18n import translate
from app.utils.sent_files import name_of
from app.utils.stamp_renewal import BrokenChain, chain_of
from app.utils.version_stamp import arrival_of, problem_with, stamps_of

logger = logging.getLogger(__name__)

FORMAT = "docuelevate-proof/1"
SUMS, CERTIFICATES = "SHA256SUMS", "certificates.pem"
#: A public service that checks time stamps, and the trusted lists of the European Union.
CHECKING_SERVICE = "https://ec.europa.eu/digital-building-blocks/DSS/webapp-demo/validation"
TRUSTED_LISTS = "https://eidas.ec.europa.eu/efda/trust-services/browse/eidas/tls"

#: Shell function for check.txt: climbs from a file through the hash tree (RFC 4998) and prints the checksum on top.
_WAY = """way() {
  top=$(openssl dgst -sha256 -r "$1" | cut -c1-64); shift
  for side in "$@"; do
    top=$(printf '%s\\n' "$top" "$side" | LC_ALL=C sort | perl -ne 'chomp; print pack("H*", $_)' \\
      | openssl dgst -sha256 -r | cut -c1-64)
  done
  echo "$top"
}"""


class NothingToProve(Exception):
    """No file of the document has a time stamp."""


class Damaged(Exception):
    """Files that are not what was noted about them. ``names`` are what they are called on the page."""

    def __init__(self, names: list[str]) -> None:
        super().__init__(", ".join(names))
        self.names = names


# --- packing --------------------------------------------------------------------------------------------------------


@dataclass
class _Package:
    """The ZIP file while it is filled."""

    zip: zipfile.ZipFile
    locale: str
    sums: list[str] = field(default_factory=list)
    certificates: dict[bytes, Any] = field(default_factory=dict)
    damaged: list[str] = field(default_factory=list)
    checks: list[str] = field(default_factory=list)
    ways: list[str] = field(default_factory=list)
    shared: set[str] = field(default_factory=set)

    def say(self, key: str, **values: Any) -> str:
        return translate(f"proof.{key}", self.locale, **values)

    def text(self, name: str, content: str | bytes) -> str:
        data = content.encode() if isinstance(content, str) else content
        self.zip.writestr(name, data)
        self.sums.append(f"{hashlib.sha256(data).hexdigest()}  {name}")
        return name

    def file(self, name: str, path: Path | None, sha256: str, called: str) -> str | None:
        """Pack a file under *name* and compare what is packed with the noted checksum."""
        if path is None:
            self.damaged.append(called)
            return None
        name = f"files/{name}{path.suffix.lower() if path.suffix[1:].isalnum() and path.suffix.isascii() else ''}"
        digest = hashlib.sha256()
        with path.open("rb") as source, self.zip.open(name, "w", force_zip64=True) as entry:
            while chunk := source.read(1024 * 1024):
                digest.update(chunk)
                entry.write(chunk)
        if digest.hexdigest() != sha256:
            self.damaged.append(called)
        self.sums.append(f"{digest.hexdigest()}  {name}")
        return name

    def stamp(self, name: str, stamp: Any, sha256: str, called: str) -> dict[str, Any]:
        """Pack a time stamp after checking that it is one for *sha256*."""
        from asn1crypto import cms

        try:
            token = cms.ContentInfo.load(bytes(stamp.token))
            status = arrival_stamp._check(token, bytes.fromhex(sha256))
            good = status.intact and status.valid
        except Exception as exc:  # noqa: BLE001 - whatever is wrong with it, it proves nothing
            logger.warning("A time stamp cannot be read (%s)", type(exc).__name__)
            good = False
        if not good:
            self.damaged.append(called)
            return {}
        self.certificates.setdefault(status.signing_cert.sha256, status.signing_cert)
        for one in token["content"]["certificates"]:
            if one.name == "certificate":
                self.certificates.setdefault(one.chosen.sha256, one.chosen)
        noted = {
            "file": self.text(f"stamps/{name}.tst", bytes(stamp.token)),
            "sha256": sha256,
            "time": _utc(stamp.stamped_at),
            "authority": str(stamp.authority),
            "issuer_state": str(stamp.issuer_state),
        }
        if stamp.renewal_id is not None:
            try:
                noted["renewed"] = self.renewals(name, stamp, sha256, called)
            except BrokenChain as exc:
                logger.error("A renewed time stamp does not hold: %s", exc)
                self.damaged.append(called)
                return {}
        return noted

    def renewals(self, name: str, stamp: Any, sha256: str, called: str) -> list[dict[str, str]]:
        """Pack the later time stamps that cover *stamp*, and how to check the way to each of them."""
        from asn1crypto import cms

        links = chain_of(stamp, sha256)
        records = [(one.token, one.way) for one in links], [one.leaf for one in links]
        self.text(f"stamps/{name}.ers", evidence_record.evidence_record(*records))
        # As the next stamp covers it: together with the revocation lists.
        covered = self.text(f"stamps/{name}.renewed.tst", links[0].token)
        told = []
        for index, link in enumerate(links[1:], 1):
            for one in evidence_record.certificates_in(cms.ContentInfo.load(link.token)):
                self.certificates.setdefault(one.sha256, one)
            file = f"stamps/renewal-{link.renewal.id}.tst"  # type: ignore[union-attr]
            if file not in self.shared:
                self.shared.add(self.text(file, link.token))
            until = links[index + 1].stamped_at if index + 1 < len(links) else None
            siblings = "".join(f" \\\n  {one.hex()}" for one in link.way)
            self.ways.append(
                "\n".join(
                    [
                        f"# {self.say('check_renewal', name=called)}",
                        f"way {covered}{siblings}",
                        f"# {self.say('check_root', root=link.root.hex())}",
                        f"openssl ts -verify -digest {link.root.hex()} -in {file} -token_in -CAfile {CERTIFICATES}"
                        f" -partial_chain{_as_of(until)}",
                    ]
                )
            )
            told.append({"file": file, "time": _utc(link.stamped_at)})
            covered = file
        return told

    def check(self, title: str, *commands: str) -> None:
        self.checks.append("\n".join([f"# {title}", *commands]))

    def verify(
        self, title: str, stamp: dict[str, Any], *, data: str | None = None, sha256: str = "", then: str = ""
    ) -> None:
        what, file = f"-data {data}" if data else f"-digest {sha256}", stamp["file"]
        # A renewed stamp only has to hold on the day it was renewed.
        until = datetime.fromisoformat(stamp["renewed"][0]["time"]) if stamp.get("renewed") else None
        commands = [
            f"openssl ts -verify {what} -in {file} -token_in -CAfile {CERTIFICATES} -partial_chain{_as_of(until)}",
            f"openssl ts -reply -in {file} -token_in -text",
        ]
        self.check(title, *commands, *([then] if then else []))


def _utc(moment: datetime) -> str:
    # SQLite gives the time back without its zone. It is always UTC.
    aware = moment if moment.tzinfo else moment.replace(tzinfo=UTC)
    return aware.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _as_of(moment: datetime | None) -> str:
    """Let OpenSSL judge the certificates on that day, not today."""
    return f" -attime {int(moment.timestamp())}" if moment else ""


def _shown(moment: datetime | None) -> str:
    return f"{_utc(moment)[:19].replace('T', ' ')} UTC" if moment else ""


def _pem(certificate: Any) -> str:
    lines = base64.encodebytes(certificate.dump()).decode().replace("\n", "")
    body = "\n".join(lines[at : at + 64] for at in range(0, len(lines), 64))
    subject = str(certificate.subject.human_friendly).encode("ascii", "replace").decode()
    return f"# {subject}\n-----BEGIN CERTIFICATE-----\n{body}\n-----END CERTIFICATE-----\n"


def _pack_versions(
    db: Session, package: _Package, record: FileRecord, rows: list[DocumentVersion], every: bool
) -> list[dict[str, Any]]:
    arrival, stamps = arrival_stamp.stamp_of(db, record), stamps_of(db, int(record.id))
    told = []
    for row in rows:
        number, sha256 = int(row.number), str(row.sha256)
        called = history.version_name(number, package.locale)
        name = f"version-{number}" if number else "received"
        entry: dict[str, Any] = {
            "version": number,
            "kind": row.kind,
            "sha256": sha256,
            "size_bytes": row.size_bytes,
            "media_type": row.media_type,
            "made_from": row.made_from,
            "steps": json.loads(str(row.steps)),
            "program": row.program,
            "noted_at": _utc(row.created_at),  # type: ignore[arg-type]
            "file": None,
        }
        told.append(entry)
        if not (every or row is rows[0] or row is rows[-1]):
            continue
        if row.path:
            entry["file"] = package.file(name, versions.stored_file(str(row.path)), sha256, called)
        if arrival is not None and row.path == arrival.source_path:
            entry["stamp"] = package.stamp(name, arrival, sha256, called)
            if entry["file"] and entry["stamp"]:
                package.verify(called, entry["stamp"], data=entry["file"])
        stamp = stamps.get(number)
        if stamp is None or not entry["file"]:
            continue
        problem = problem_with(db, row, stamp)
        if problem is not None:
            logger.error("Version %s of document %s does not fit its time stamp: %s", number, record.id, problem)
            package.damaged.append(called)
            continue
        text = str(stamp.record).encode()
        entry["record"] = package.text(f"stamps/{name}.json", text)
        entry["record_stamp"] = package.stamp(f"{name}.json", stamp, hashlib.sha256(text).hexdigest(), called)
        if entry["record_stamp"]:
            title = package.say("check_record", name=called)
            then = f"openssl dgst -sha256 {entry['file']}   # {package.say('check_same', file=entry['record'])}"
            package.verify(title, entry["record_stamp"], data=entry["record"], then=then)
    return told


def _pack_old(db: Session, package: _Package, record: FileRecord) -> list[dict[str, Any]]:
    """A document from before versions were kept: only its original has a stamp."""
    stamp = arrival_stamp.stamp_of(db, record)
    if stamp is None:
        return []
    called, sha256 = history.version_name(0, package.locale), str(stamp.sha256)
    file = package.file("received", versions.stored_file(str(stamp.source_path)), sha256, called)
    noted = package.stamp("received", stamp, sha256, called)
    if file and noted:
        package.verify(called, noted, data=file)
    entry = {"version": 0, "kind": versions.RECEIVED, "sha256": sha256, "file": file, "stamp": noted}
    present = versions.stored_file(record.processed_file_path)  # type: ignore[arg-type]
    if present is None:
        return [entry]
    # Nothing was noted about this file, so there is nothing to compare it with.
    sha256 = hash_file(str(present))
    name = package.file("present", present, sha256, translate("versions.present", package.locale))
    return [entry, {"version": None, "kind": versions.PROCESSED, "sha256": sha256, "file": name}]


def _pack_sent(db: Session, package: _Package, record: FileRecord) -> dict[str, Any] | None:
    """The photo, Office file or text that became the PDF, as it was sent."""
    stamp = arrival_stamp.stamp_of(db, record, sent=True)
    if stamp is None:
        return None
    called, sha256 = package.say("sent"), str(stamp.sha256)
    file = package.file("sent", versions.stored_file(str(stamp.source_path)), sha256, called)
    noted = package.stamp("sent", stamp, sha256, called)
    if file and noted:
        package.verify(called, noted, data=file)
    return {"sha256": sha256, "file": file, "stamp": noted}


def _pack_sources(
    db: Session, package: _Package, record: FileRecord, user_id: str | None, with_files: bool
) -> list[dict[str, Any]]:
    told = []
    for index, source in enumerate(history.sources_of(db, int(record.id)), 1):
        sha256 = str(source.sha256)
        entry: dict[str, Any] = {
            "sha256": sha256,
            "pages": json.loads(str(source.pages)),
            "turns": json.loads(str(source.turns)) if source.turns else None,
            "files": [],
        }
        told.append(entry)
        called = package.say("source", number=index)
        arrival = arrival_of(db, source.source_file_id)
        origin = history.visible_source(db, source, user_id) if with_files else None
        received = None
        if origin is not None:
            rows = versions.versions_of(db, int(origin.id))
            # The scan as it came in, and the version that was cut when that was another file.
            wanted = {str(row.sha256): row for row in rows if row.number == 0 or row.sha256 == sha256}
            for noted, row in wanted.items():
                name = f"source-{index}" if row.number == 0 else f"source-{index}-used"
                if row.path:
                    packed = package.file(name, versions.stored_file(str(row.path)), noted, called)
                    entry["files"].append(packed)
                    if arrival is not None and noted == arrival.sha256:
                        received = packed
        if arrival is not None:
            entry["stamp"] = package.stamp(f"source-{index}", arrival, str(arrival.sha256), called)
            if entry["stamp"]:
                package.verify(called, entry["stamp"], data=received, sha256=str(arrival.sha256))
    return told


# --- the page for people --------------------------------------------------------------------------------------------


class _Page:
    """The readable part, as a PDF."""

    def __init__(self) -> None:
        from fpdf import FPDF

        from app.utils.einvoice_pdf import FONT, FONT_BOLD

        self.pdf = FPDF(unit="mm", format="A4")
        self.pdf.set_margins(20, 18, 20)
        self.pdf.set_auto_page_break(True, 18)
        self.unicode = FONT.exists() and FONT_BOLD.exists()
        self.family = "Proof" if self.unicode else "Helvetica"
        if self.unicode:
            self.pdf.add_font("Proof", fname=str(FONT))
            self.pdf.add_font("Proof", style="B", fname=str(FONT_BOLD))
        self.pdf.add_page()

    def write(self, text: str, size: float = 10, bold: bool = False, above: float = 0) -> None:
        if not self.unicode:
            text = text.translate(str.maketrans("–„“”’", '-"""\'')).encode("latin-1", "replace").decode("latin-1")
        if above:
            self.pdf.ln(above)
        self.pdf.set_font(self.family, "B" if bold else "", size)
        self.pdf.multi_cell(0, size * 0.52, text, align="L", new_x="LMARGIN", new_y="NEXT", wrapmode="WORD")

    def head(self, text: str) -> None:
        self.write(text, 13, bold=True, above=5)
        self.pdf.ln(1)


def _stamp_words(package: _Package, key: str, stamp: dict[str, Any]) -> str:
    time = stamp["time"].replace("T", " ").replace("Z", " UTC")
    issuer = translate(f"arrival_stamp.issuer_{stamp['issuer_state']}", package.locale, name=stamp["authority"])
    words = f"{package.say(f'has_{key}', time=time)} {issuer}"
    if renewed := stamp.get("renewed"):
        words += " " + package.say("renewed", time=renewed[-1]["time"].replace("T", " ").replace("Z", " UTC"))
    return words


def _what_happened(page: _Page, package: _Package, entries: list[dict[str, Any]], told: list[dict[str, Any]]) -> None:
    for shown, noted in zip(entries, told, strict=False):
        when = f" ({_shown(shown['at'])})" if shown["at"] else ""
        page.write(f"{shown['name']}: {shown['title']}{when}", bold=True, above=2)
        if shown["changes"]:
            page.write(". ".join(shown["changes"]) + ".")
        if shown["automatic"]:
            page.write(translate("versions.automatic", package.locale, steps=", ".join(shown["automatic"])))
        page.write(f"SHA-256: {noted['sha256']}", 8)
        page.write(package.say("in_file", file=noted["file"]) if noted["file"] else package.say("not_inside"))
        for key in ("stamp", "record_stamp"):
            if stamp := noted.get(key):
                page.write(_stamp_words(package, key, stamp))
        if not (noted.get("stamp") or noted.get("record_stamp")) and noted["file"]:
            page.write(package.say("no_stamp"))


def _readable(
    db: Session,
    package: _Package,
    record: FileRecord,
    user_id: str | None,
    told: list[dict[str, Any]],
    origins: list[dict[str, Any]],
    sent: dict[str, Any] | None,
    made_at: datetime,
) -> bytes:
    page, say = _Page(), package.say
    page.write(say("title"), 18, bold=True)
    page.write(str(record.document_title or record.original_filename or ""), 12, above=2)
    if record.document_title and record.original_filename:
        page.write(say("arrived_as", name=name_of(record) if sent else record.original_filename))
    page.write(say("made_at", time=_shown(made_at)))
    page.head(say("happened"))
    if sent:
        page.write(say("sent"), bold=True, above=2)
        page.write(f"SHA-256: {sent['sha256']}", 8)
        page.write(say("in_file", file=sent["file"]))
        page.write(_stamp_words(package, "stamp", sent["stamp"]))
    shown = history.entries(db, record, user_id, package.locale, can_edit=False, for_others=True)
    _what_happened(page, package, shown, told)
    if origins:
        page.head(say("origin"))
        kind = "scan" if record.split_parent_id is not None else "document"
        for index, origin in enumerate(origins, 1):
            pages = history.page_words(origin["pages"], package.locale)
            page.write(f"{index}. " + translate(f"versions.source_{kind}", package.locale, pages=pages), above=1)
            page.write(f"SHA-256: {origin['sha256']}", 8)
            files = ", ".join(origin["files"])
            page.write(say("in_file", file=files) if files else say("source_not_inside"))
            if stamp := origin.get("stamp"):
                page.write(_stamp_words(package, "stamp", stamp))
    page.head(say("proves"))
    for name in ("proves_bytes", "proves_record"):
        page.write("• " + say(name), above=1)
    page.head(say("proves_not"))
    for name in ("not_author", "not_paper", "not_arrival", "not_editor", "not_forever"):
        page.write("• " + say(name), above=1)
    page.head(say("how"))
    page.write(say("how_text"))
    return bytes(page.pdf.output())


def _instructions(package: _Package) -> str:
    prints = [f"{one.subject.human_friendly}\n  SHA-256: {one.sha256.hex()}" for one in package.certificates.values()]
    parts = [
        package.say("check_intro"),
        f"# {package.say('check_sums')}\nsha256sum -c {SUMS}        # macOS: shasum -a 256 -c {SUMS}",
        *package.checks,
        *([f"# {package.say('check_renewals')}\n{_WAY}", *package.ways] if package.ways else []),
        package.say("check_issuer", url=TRUSTED_LISTS),
        "\n".join(prints),
        package.say("check_service", url=CHECKING_SERVICE),
    ]
    return "\n\n".join(parts) + "\n"


def build(
    db: Session, record: FileRecord, user_id: str | None, locale: str, *, every: bool = False, sources: bool = False
) -> Path:
    """Pack the proof of *record*. The caller has checked that *user_id* may read it, and deletes the file.

    Args:
        every: Put in all versions, not only the received and the present one.
        sources: Put in the scan or the documents its pages came from, where *user_id* may see them.

    Raises:
        NothingToProve: No time stamp belongs to the document.
        Damaged: A file, its history or a stamp is not what was noted.
    """
    if history.proof_of(db, record, user_id) is None:
        raise NothingToProve
    folder = Path(settings.workdir) / "tmp"
    folder.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=folder, prefix="proof-", suffix=".zip", delete=False) as handle:
        target = Path(handle.name)
    made_at = datetime.now(UTC)
    try:
        with zipfile.ZipFile(target, "w") as archive:
            package = _Package(archive, locale)
            sent = _pack_sent(db, package, record)
            rows = versions.versions_of(db, int(record.id))
            told = _pack_versions(db, package, record, rows, every) if rows else _pack_old(db, package, record)
            origins = _pack_sources(db, package, record, user_id, sources)
            if package.damaged:
                raise Damaged(list(dict.fromkeys(package.damaged)))
            summary = {"format": FORMAT, "made_at": _utc(made_at), "versions": told, "sources": origins}
            summary |= {"sent": sent} if sent else {}
            package.text("versions.json", json.dumps(summary, ensure_ascii=False, indent=2) + "\n")
            package.text(CERTIFICATES, "\n".join(_pem(one) for one in package.certificates.values()))
            package.text("proof.pdf", _readable(db, package, record, user_id, told, origins, sent, made_at))
            package.text("check.txt", _instructions(package))
            archive.writestr(SUMS, "\n".join(package.sums) + "\n")
    except BaseException:
        target.unlink(missing_ok=True)
        raise
    return target
