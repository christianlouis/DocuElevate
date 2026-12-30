"""A filed letter that was signed electronically somewhere else and comes back (#2068).

DocuElevate never signs. It checks that the file is the same letter and was not changed since, reads who signed it, and
asks in the background whether the issuer stands on the trusted list of the European Union. What cannot be found out is
called "not checked". The signed file replaces the processed copy byte for byte; the unsigned letter stays the original.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import hashlib
import io
import json
import logging
import re
import shutil
from pathlib import Path
from typing import Any

import pypdf
from pypdf.errors import PyPdfError
from sqlalchemy.orm import Session, object_session

from app.config import settings
from app.models import FileRecord, LetterDraft
from app.services.letter_pdf import MAX_BYTES
from app.utils import document_versions
from app.utils import text_layer_backfill as copies

logger = logging.getLogger(__name__)
# The library writes the names of signers into its warnings.
for _library in ("pyhanko", "pyhanko_certvalidator"):
    logging.getLogger(_library).setLevel(logging.CRITICAL)

MAX_SIGNATURES = 10
#: What is known about the certificate of a signer.
PENDING, QUALIFIED, SEAL, OTHER = "pending", "qualified", "seal", "other"
EXPIRED, UNCHECKED = "expired", "unchecked"
#: The certificate calls itself qualified, but its issuer is not on the list of today. Anybody can write that.
UNLISTED = "unlisted"
#: The countries whose lists the list of the European Union names.
COUNTRIES = frozenset(
    "AT BE BG CY CZ DE DK EE EL ES FI FR HR HU IE IS IT LI LT LU LV MT NL NO PL PT RO SE SI SK".split()
)
_LISTS_TIMEOUT = 60


class SignedLetterError(ValueError):
    """The file cannot be taken. ``key`` is the last part of the translation key."""

    def __init__(self, key: str) -> None:
        super().__init__(key)
        self.key = key


def _signatures(data: bytes) -> list[Any]:
    from pyhanko.pdf_utils.reader import PdfFileReader

    reader = PdfFileReader(io.BytesIO(data), strict=False)
    if reader.encrypted:
        reader.decrypt("")  # opens a file that is only protected against changes
    signatures = list(reader.embedded_regular_signatures)
    for one in signatures:
        attributes = one.signer_info["signed_attrs"]
        one.attributes_in_file = attributes.untag().dump() if attributes else None
    return signatures


#: The start of a SHA-2 hash inside an RSA signature, in the short form some signing programs use, and ECDSA signatures
#: in the plain form of the German BSI (TR-03111). Both are common in German and Italian qualified signatures.
_SHORT_HASHES = {
    "sha256": bytes.fromhex("302f300b06096086480165030402010420"),
    "sha384": bytes.fromhex("303f300b06096086480165030402020430"),
    "sha512": bytes.fromhex("304f300b06096086480165030402030440"),
}
_PLAIN_ECDSA = {
    f"0.4.0.127.0.7.1.1.4.1.{number}": name for number, name in ((3, "sha256"), (4, "sha384"), (5, "sha512"))
}


def _verifies(signature: bytes, data: bytes, key_info: Any, algorithm: Any) -> bool:
    """Check a signature in one of the two forms above, which the library does not know."""
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec, padding, rsa
    from cryptography.hazmat.primitives.asymmetric.utils import encode_dss_signature

    key = serialization.load_der_public_key(key_info.dump())
    try:
        if isinstance(key, ec.EllipticCurvePublicKey):
            digest = _PLAIN_ECDSA.get(algorithm["algorithm"].dotted)
            size = (key.curve.group_order.bit_length() + 7) // 8
            if digest is None or len(signature) != 2 * size:
                return False
            pair = encode_dss_signature(int.from_bytes(signature[:size]), int.from_bytes(signature[size:]))
            key.verify(pair, data, ec.ECDSA(getattr(hashes, digest.upper())()))
            return True
        if isinstance(key, rsa.RSAPublicKey) and algorithm.signature_algo == "rsassa_pkcs1v15":
            signed = key.recover_data_from_signature(signature, padding.PKCS1v15(), None)
            return any(signed == start + hashlib.new(name, data).digest() for name, start in _SHORT_HASHES.items())
    except (InvalidSignature, ValueError):
        pass
    return False


def _validator(original: bytes | None) -> Any:
    """Return the check of a single signature.

    *original* are the signed attributes exactly as they stand in the file. The library may write them anew while it
    reads them, and then a genuine signature no longer matches.
    """
    from cryptography.exceptions import InvalidSignature
    from pyhanko_certvalidator.errors import AlgorithmNotSupported
    from pyhanko_certvalidator.sig_validate import DefaultSignatureValidator, SignatureValidationContext

    class Validator(DefaultSignatureValidator):  # type: ignore[misc]
        def validate_signature(
            self,
            signature: bytes,
            signed_data: bytes,
            public_key_info: Any,
            signature_algorithm: Any,
            context: SignatureValidationContext = SignatureValidationContext(),
        ) -> None:
            for data in filter(None, (signed_data, original)):
                try:
                    super().validate_signature(signature, data, public_key_info, signature_algorithm, context)
                    return
                except (InvalidSignature, AlgorithmNotSupported):
                    if not context.prehashed and _verifies(signature, data, public_key_info, signature_algorithm):
                        return
            raise InvalidSignature

    return Validator()


def _status(signature: Any, trust: Any = None, moment: dt.datetime | None = None) -> Any:
    """Check one signature. Nothing is fetched: addresses in a certificate come from whoever made the file."""
    from pyhanko.sign.validation import validate_pdf_signature
    from pyhanko_certvalidator import ValidationContext

    context = ValidationContext(
        trust_manager=trust,
        trust_roots=None if trust else [],
        allow_fetching=False,
        moment=moment,
        signature_validator=_validator(getattr(signature, "attributes_in_file", None)),
    )
    return validate_pdf_signature(signature, signer_validation_context=context)


def _untouched(status: Any) -> bool:
    """Whether the letter is still the one that was signed. Later signatures are fine, other changes are not."""
    from pyhanko.sign.diff_analysis import ModificationLevel
    from pyhanko.sign.validation import SignatureCoverageLevel

    if not status.intact or status.docmdp_ok is False:
        return False
    if status.coverage == SignatureCoverageLevel.ENTIRE_FILE:
        return True
    return (
        status.coverage == SignatureCoverageLevel.ENTIRE_REVISION
        and status.modification_level is not None
        and status.modification_level <= ModificationLevel.FORM_FILLING
    )


def _name(name: Any) -> str:
    values = name.native
    for key in ("common_name", "pseudonym", "organization_name"):
        value = values.get(key)
        if value:
            return str(value[0] if isinstance(value, list) else value)[:200]
    return ""


def _time(status: Any) -> tuple[dt.datetime | None, bool]:
    """Return when it was signed, and whether a time stamp says so instead of the signer's own clock."""
    stamp = status.timestamp_validity
    if stamp is not None and stamp.intact and stamp.valid:
        return stamp.timestamp, True
    return status.signer_reported_dt, False


def read(data: bytes) -> list[dict[str, Any]]:
    """Return who signed the PDF. The issuers are not looked up yet.

    Raises:
        SignedLetterError: No signature, a changed file, or one that cannot be read.
    """
    try:
        signatures = _signatures(data)
        if not signatures:
            raise SignedLetterError("not_signed")
        if len(signatures) > MAX_SIGNATURES:
            raise SignedLetterError("unreadable")
        found = []
        for signature in signatures:
            status = _status(signature)
            if not _untouched(status):
                raise SignedLetterError("changed")
            if not status.valid:
                raise SignedLetterError("unreadable")
            when, stamped = _time(status)
            found.append(
                {
                    "name": _name(status.signing_cert.subject),
                    "issuer": _name(status.signing_cert.issuer),
                    "time": when.isoformat() if when else None,
                    "stamped": stamped,
                    "issuer_state": PENDING,
                }
            )
    except SignedLetterError:
        raise
    except Exception as exc:  # noqa: BLE001 - the file comes from outside and may be broken in any way
        logger.info("A signed letter could not be read (%s)", type(exc).__name__)
        raise SignedLetterError("unreadable") from exc
    return found


def _words(source: Any) -> list[list[str]]:
    reader = pypdf.PdfReader(source)
    return [re.findall(r"\w+", page.extract_text() or "") for page in reader.pages]


def _same_letter(letter: str, signed: bytes) -> bool:
    """Whether the signed file shows the pages of the letter. A visible signature may add words or a page at the end."""
    try:
        ours, theirs = _words(letter), _words(io.BytesIO(signed))
    except (PyPdfError, OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        raise SignedLetterError("unreadable") from exc
    if len(theirs) < len(ours):
        return False
    for words, others in zip(ours, theirs, strict=False):
        rest = iter(others)
        # In the same order, with nothing missing.
        if not all(word in rest for word in words):
            return False
    return True


def report_of(draft: LetterDraft) -> dict[str, Any] | None:
    """Return what is known about the signed version, or ``None`` without one."""
    return json.loads(str(draft.signed_report)) if draft.signed_report else None


def _put(draft: LetterDraft, record: FileRecord, path: Path, data: bytes, step: str) -> None:
    """Replace the processed PDF and keep the letter without a signature for the way back."""
    file_id, db = int(record.id), object_session(record)
    if db is None:
        raise SignedLetterError("still_filing")
    folder = copies.folder_of(file_id)
    folder.mkdir(parents=True, exist_ok=True)
    unsigned = folder / "unsigned.pdf"
    if not unsigned.exists():
        shutil.copy2(path, unsigned)
    done = {"step": step, "by": document_versions.PERSON}
    copies.put_processed(db, file_id, path, data, done, made_by=str(draft.owner_id))


def _place(record: FileRecord) -> Path:
    path = copies.processed_pdf(record)
    if path is None:
        raise SignedLetterError("still_filing")
    return path


def take(draft: LetterDraft, record: FileRecord, data: bytes) -> None:
    """Take the signed version of a filed letter. The caller commits and then queues the background work.

    Raises:
        SignedLetterError: It is too large, not signed, changed, another letter, or the letter is not filed completely.
    """
    if len(data) > MAX_BYTES:
        raise SignedLetterError("size")
    signers = read(data)
    path = _place(record)
    if not record.original_file_path or not _same_letter(str(record.original_file_path), data):
        raise SignedLetterError("other_letter")
    _put(draft, record, path, data, "signature")
    draft.signed_report = json.dumps(
        {"sha256": hashlib.sha256(data).hexdigest(), "signers": signers}, ensure_ascii=False
    )


def take_back(draft: LetterDraft, record: FileRecord) -> None:
    """Put the letter without the signature back. The caller commits.

    Raises:
        SignedLetterError: The file is not where it should be.
    """
    path, unsigned = _place(record), copies.folder_of(int(record.id)) / "unsigned.pdf"
    if not unsigned.is_file():
        raise SignedLetterError("still_filing")
    _put(draft, record, path, unsigned.read_bytes(), "take_back")
    draft.signed_report = None


# ---------------------------------------------------------------------------
# The trusted list of the European Union, in the background
# ---------------------------------------------------------------------------


async def _load(countries: set[str]) -> Any:
    import aiohttp
    from pyhanko.sign.validation.qualified.eutl_fetch import FileSystemTLCache, lotl_to_registry

    cache = FileSystemTLCache(Path(settings.workdir) / "eu-trusted-lists", dt.timedelta(days=1))
    timeout = aiohttp.ClientTimeout(total=_LISTS_TIMEOUT)
    async with aiohttp.ClientSession(timeout=timeout, trust_env=True) as client:
        registry, errors = await lotl_to_registry(None, client, only_territories=countries, cache=cache)
    if errors:
        logger.info("Trusted lists of %s read with %d problem(s)", ", ".join(sorted(countries)), len(errors))
    return registry


def trusted_lists(countries: set[str]) -> Any:
    """Return the trust services of these countries. The library checks the signatures of the lists."""
    return asyncio.run(_load(countries))


def country_of(certificate: Any) -> str:
    value = str(certificate.issuer.native.get("country_name") or "").upper()
    return {"GR": "EL", "GB": ""}.get(value, value)


def _trust(registry: Any) -> Any:
    """Return the trust in the services of the lists. Some time stamp services stand there as an issuer of stamps."""
    from pyhanko.sign.validation.qualified.tsp import TSPTrustManager

    class Trust(TSPTrustManager):  # type: ignore[misc]
        def find_potential_issuers(self, cert: Any) -> Any:
            yield from super().find_potential_issuers(cert)
            for authority in self.tsp_registry.known_timestamp_authorities:
                anchor = self.as_trust_anchor(authority)
                if anchor is not None and authority.is_potential_issuer_of(cert):
                    yield anchor

    return Trust(registry)


def _proven_time(signature: Any, trust: Any) -> dt.datetime | None:
    """Return the time a trusted time stamp proves. The certificate of the stamp itself may have expired since."""
    stamp = _status(signature, trust).timestamp_validity
    if stamp is None or not (stamp.valid and stamp.intact):
        return None
    if not stamp.trusted:
        stamp = _status(signature, trust, stamp.timestamp).timestamp_validity
    return stamp.timestamp if stamp.trusted else None


def _state(signature: Any, registry: Any, trust: Any, moment: dt.datetime | None) -> str:
    """Return whether the certificate was qualified at *moment*, or is now."""
    from pyhanko.sign.ades.qualified_asn1 import get_qc_statements
    from pyhanko.sign.validation.qualified.assess import QualificationAssessor
    from pyhanko.sign.validation.qualified.tsp import QcCertType

    status = _status(signature, trust, moment)
    certificate = status.signing_cert
    now = dt.datetime.now(dt.timezone.utc)
    if not certificate.not_valid_before <= (moment or now) <= certificate.not_valid_after:
        return EXPIRED
    if not status.trusted or status.validation_path is None:
        claims = {one["statement_id"].native for one in get_qc_statements(certificate)}
        return UNLISTED if "qc_compliance" in claims else OTHER
    result = QualificationAssessor(registry).check_entity_cert_qualified(status.validation_path, moment)
    if not result.status.qualified or not result.status.qc_key_security.is_qscd:
        return OTHER
    # A seal stands for an organisation. It does not replace the signature of a person.
    return {QcCertType.QC_ESIGN: QUALIFIED, QcCertType.QC_ESEAL: SEAL}.get(result.status.qc_type, OTHER)


def issuer_state(signature: Any, registry: Any) -> str:
    """Return whether the certificate was qualified when the letter was signed."""
    trust = _trust(registry)
    # Certificates of remote signatures live for minutes. Only a trusted time stamp proves that it was in time.
    state = _state(signature, registry, trust, _proven_time(signature, trust))
    return OTHER if state == UNLISTED else state


def state_as_stated(signature: Any, registry: Any) -> str:
    """Return what :func:`issuer_state` would be if the time that the file itself states were true. Not a proof.

    :data:`UNLISTED` is told apart here.
    """
    when, _ = _time(_status(signature))
    if when is None:
        return EXPIRED
    return _state(signature, registry, _trust(registry), when if when.tzinfo else when.replace(tzinfo=dt.timezone.utc))


def look_up(db: Session, draft_id: int) -> None:
    """Look the issuers up and store the result. Whatever goes wrong ends as "not checked"."""
    draft = db.get(LetterDraft, draft_id)
    record = db.get(FileRecord, draft.filed_file_id) if draft is not None and draft.filed_file_id else None
    report = report_of(draft) if draft is not None else None
    path = copies.processed_pdf(record) if record is not None else None
    if draft is None or report is None or path is None:
        return
    data = path.read_bytes()
    if hashlib.sha256(data).hexdigest() != report["sha256"]:
        return
    states = [UNCHECKED] * len(report["signers"])
    try:
        signatures = _signatures(data)
        countries = {country_of(one.signer_cert) for one in signatures} & COUNTRIES
        registry = trusted_lists(countries) if countries else None
        if registry is not None and any(True for _ in registry.known_certificate_authorities):
            for number, signature in enumerate(signatures):
                if country_of(signature.signer_cert) in COUNTRIES:
                    states[number] = issuer_state(signature, registry)
    except Exception as exc:  # noqa: BLE001 - an unreachable list is no verdict on the signature
        logger.warning("The issuers of a signature could not be looked up (%s)", type(exc).__name__)
    db.refresh(draft)
    if draft.signed_report is None or json.loads(str(draft.signed_report))["sha256"] != report["sha256"]:
        return
    for signer, state in zip(report["signers"], states, strict=True):
        signer["issuer_state"] = state
    draft.signed_report = json.dumps(report, ensure_ascii=False)
    db.commit()
