"""Who signed a document and of what level: read from the certificate, shown in both interfaces, only for who may see it."""

import hashlib
import importlib.util
import io
import json
from pathlib import Path
from unittest.mock import patch

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations
from asn1crypto.algos import SignedDigestAlgorithm
from asn1crypto.keys import PublicKeyInfo
from click.testing import CliRunner
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec, rsa
from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
from cryptography.x509 import NameOID
from pyhanko.pdf_utils.generic import StreamObject
from pyhanko.pdf_utils.incremental_writer import IncrementalPdfFileWriter
from pyhanko.pdf_utils.writer import PageObject
from pyhanko.sign.validation.qualified.tsp import TSPRegistry
from pyhanko_certvalidator.sig_validate import SignatureValidationContext
from sqlalchemy.orm import Session, sessionmaker

from app import database
from app.cli import cli
from app.config import settings
from app.models import FileRecord
from app.services import document_signatures as service
from app.services import signed_letter
from app.tasks import finalize_document_storage as finalize
from app.tasks import signed_letters as tasks
from tests.browser import launch_browser
from tests.next_pages import make_letter, make_tribe, signed_in
from tests.test_next_find import found
from tests.test_signed_letters import DAY, NOW, _certificate, _registry, _sign
from tests.test_signed_pdfs import _pdf

pytestmark = pytest.mark.integration
PERSON = [(NameOID.GIVEN_NAME, "Karla"), (NameOID.SURNAME, "Beispiel")]


@pytest.fixture(scope="module")
def authority():
    return _certificate("Muster Trust CA")


@pytest.fixture(scope="module")
def qualified(authority) -> bytes:
    return _sign(_pdf(), _certificate("Karla Beispiel", authority[:2], qualified=1, more=PERSON), authority)


@pytest.fixture
def people(db_session: Session, monkeypatch, tmp_path) -> None:
    monkeypatch.setattr(database, "SessionLocal", sessionmaker(bind=db_session.get_bind()))
    values = {"multi_user_enabled": True, "auth_enabled": True, "workdir": str(tmp_path), "enable_search": False}
    for name, value in values.items():
        monkeypatch.setattr(settings, name, value)
    monkeypatch.setattr(settings, "ui_interface_mode", "optional")
    make_tribe(db_session, "sonntag", {"anna": "Anna", "ben": "Ben"}, admin="anna")
    make_tribe(db_session, "other", {"zoe": "Zoe"}, admin="zoe")


def _document(db: Session, folder: Path, data: bytes, title: str = "Vertrag", **fields) -> int:
    path = folder / f"{title}.pdf"
    path.write_bytes(data)
    fields = {
        "original_file_path": str(path),
        "processed_file_path": str(path),
        "mime_type": "application/pdf",
    } | fields
    return make_letter(db, "anna", title, "sonntag", **fields)


@pytest.mark.parametrize(
    ("case", "level"),
    [
        ("qualified", "qualified"),
        ("seal", "seal"),
        ("person", "advanced"),
        ("service", "service"),
        ("own", "simple"),
        ("expired", "likely"),
        ("too_late", "unclear"),
        ("claimed", "unclear"),
        ("no_list", "unclear"),
        ("changed", "changed"),
    ],
)
def test_the_level(authority, qualified, case, level) -> None:
    makes = {
        "seal": {"name": "Muster GmbH", "issuer": authority[:2], "qualified": 2},
        "person": {"name": "Karla Beispiel", "issuer": authority[:2], "more": PERSON},
        "service": {"name": "Signierdienst", "issuer": authority[:2], "more": [(NameOID.ORGANIZATION_NAME, "Muster")]},
        "own": {"name": "Karla"},
        "too_late": {"name": "Karla", "issuer": authority[:2], "end": NOW - DAY, "more": PERSON},
        "expired": {"name": "Karla", "issuer": authority[:2], "qualified": 1, "end": NOW - DAY, "more": PERSON},
        "claimed": {"name": "Karla", "issuer": _certificate("Amt")[:2], "qualified": 1, "more": PERSON},
    }
    # An unknown stamp service: it says a time but proves none.
    stamp = {"clock": _certificate("Uhr", stamps=True), "at": NOW - 2 * DAY} if case == "expired" else {}
    data = _sign(_pdf(), _certificate(**makes[case]), authority, **stamp) if case in makes else qualified
    if case == "changed":
        data = data.replace(b"/MediaBox", b"/mediaBox", 1)
    registry = TSPRegistry() if case == "no_list" else _registry(authority)
    [signer] = service.read(data, lambda countries: registry)
    assert signer["level"] == level
    assert signer["note"] == {"too_late": "expired", "claimed": "claimed"}.get(case)


def test_signatures_in_less_common_forms() -> None:
    """Short hash and plain ECDSA: genuine German and Italian signatures look like this. Another text never passes."""
    data, sha256 = b"attributes", hashlib.sha256(b"attributes").digest()
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    numbers = key.private_numbers()
    block = signed_letter._SHORT_HASHES["sha256"] + sha256
    block = b"\x00\x01" + b"\xff" * (256 - 3 - len(block)) + b"\x00" + block
    short = pow(int.from_bytes(block), numbers.d, numbers.public_numbers.n).to_bytes(256)
    curve = ec.generate_private_key(ec.SECP256R1())
    r, s = decode_dss_signature(curve.sign(data, ec.ECDSA(hashes.SHA256())))
    plain = r.to_bytes(32) + s.to_bytes(32)
    for made, own, algorithm in ((short, key, "sha256_rsa"), (plain, curve, "0.4.0.127.0.7.1.1.4.1.3")):
        public = own.public_key().public_bytes(Encoding.DER, PublicFormat.SubjectPublicKeyInfo)
        arguments = PublicKeyInfo.load(public), SignedDigestAlgorithm({"algorithm": algorithm})
        context = SignatureValidationContext("sha256")
        signed_letter._validator(None).validate_signature(made, data, *arguments, context)
        signed_letter._validator(data).validate_signature(made, b"written anew", *arguments, context)
        for bad, text in ((made, b"other"), (made[:-1] + bytes([made[-1] ^ 1]), data), (b"", data)):
            with pytest.raises(InvalidSignature):
                signed_letter._validator(None).validate_signature(bad, text, *arguments, context)


def test_the_weakest_signature_decides(db_session, people, tmp_path, authority, qualified) -> None:
    both = _sign(qualified, _certificate("Ben Beispiel", authority[:2]), authority, field="Signature2")
    file_id = _document(db_session, tmp_path, both)
    assert service.note(db_session, file_id, lambda countries: _registry(authority)) == "service"
    report = service.report_of(db_session.get(FileRecord, file_id))
    assert [one["level"] for one in report["signers"]] == ["qualified", "service"]


def _add_page(data: bytes) -> bytes:
    writer = IncrementalPdfFileWriter(io.BytesIO(data), strict=False)
    writer.insert_page(
        PageObject(contents=writer.add_object(StreamObject(stream_data=b"")), media_box=(0, 0, 200, 200))
    )
    out = io.BytesIO()
    writer.write(out)
    return out.getvalue()


def test_something_added_between_or_after_signatures(authority, qualified) -> None:
    lists = {"lists": lambda countries: _registry(authority)}
    added = _add_page(qualified)
    assert [one["level"] for one in service.read(added, **lists)] == ["extended"]
    signers = service.read(_sign(added, _certificate("Dienst", authority[:2]), authority, field="Signature2"), **lists)
    assert [(one["level"], one["note"]) for one in signers] == [("qualified", "added"), ("service", None)]
    assert service._weakest(signers) == "unclear"


def test_unsigned_and_unreadable(db_session, people, tmp_path) -> None:
    plain = _document(db_session, tmp_path, _pdf(), "Plain")
    assert service.note(db_session, plain) is None
    broken = _document(db_session, tmp_path, b"%PDF-1.7 /ByteRange /Contents", "Broken")
    assert service.note(db_session, broken) == "unclear"
    assert service.report_of(db_session.get(FileRecord, broken)) == {"level": "unclear", "signers": []}
    # A signed version that was taken away leaves nothing behind.
    Path(db_session.get(FileRecord, broken).original_file_path).write_bytes(_pdf())
    assert service.note(db_session, broken) is None
    assert db_session.get(FileRecord, broken).signature_report is None


def test_both_interfaces_show_it_and_the_search_filters(client, db_session, people, tmp_path, qualified) -> None:
    file_id = _document(db_session, tmp_path, qualified)
    _document(db_session, tmp_path, _pdf(), "Plain")
    with (
        patch.object(signed_letter, "trusted_lists", side_effect=OSError("offline")),
        patch.object(tasks, "SessionLocal", database.SessionLocal),
    ):
        tasks.read_signatures(file_id)
    db_session.expire_all()
    with signed_in(client, "anna", language="de"):
        assert found(client, show="signed") == ["Vertrag"]
        assert client.get("/files").text.count('class="signature-mark"') == 1
        page = client.get(f"/files/{file_id}").text
        assert "Karla Beispiel" in page and "Signiert, Stufe unklar" in page and "data-check-signatures" in page
        assert "Karla Beispiel" in client.get(f"/files/{file_id}/detail").text
    with signed_in(client, "anna", language="de", interface="classic"):
        assert "Karla Beispiel" in client.get(f"/files/{file_id}").text
        assert 'class="signature-mark"' in client.get("/files").text


def test_a_broken_signature_stands_out(client, db_session, people, tmp_path, authority, qualified) -> None:
    """Colour alone is not enough: a broken signature says so in words. An intact one with an addition does not."""
    registry = _registry(authority)
    broken = _document(db_session, tmp_path, qualified.replace(b"/MediaBox", b"/mediaBox", 1), "Kaputt")
    extended = _document(db_session, tmp_path, _add_page(qualified), "Ergänzt")
    assert service.note(db_session, broken, lambda countries: registry) == "changed"
    assert service.note(db_session, extended, lambda countries: registry) == "extended"
    for interface in ("next", "classic"):
        with signed_in(client, "anna", language="de", interface=interface):
            listed = client.get("/files").text
            # The classic list holds each document twice, as a row and as a card.
            times = 1 if interface == "next" else 2
            assert listed.count('class="signature-broken"') == times and "Signatur ungültig" in listed
            assert listed.count('class="signature-mark"') == times and "Nach dem Signieren ergänzt" in listed
            assert 'data-level="changed" open>' in client.get(f"/files/{broken}").text
            page = client.get(f"/files/{extended}").text
            assert 'data-level="extended">' in page and "Signatur ungültig" not in page


def test_who_may_read_and_check(client, db_session, people, tmp_path, qualified) -> None:
    file_id = _document(db_session, tmp_path, qualified)
    private = _document(db_session, tmp_path, qualified, "Privat", is_private=True)
    with patch.object(tasks.read_signatures, "delay") as queued:
        for user, one, seen, checked in (
            ("anna", file_id, 200, 202),
            ("ben", file_id, 200, 404),
            ("ben", private, 404, 404),
            ("zoe", file_id, 404, 404),
        ):
            with signed_in(client, user):
                assert client.get(f"/api/files/{one}/signatures").status_code == seen
                assert client.post(f"/api/files/{one}/signatures/check").status_code == checked
    queued.assert_called_once_with(file_id)


def test_a_filed_document_is_read(db_session, people, tmp_path, qualified) -> None:
    signed = _document(db_session, tmp_path, qualified)
    plain = _document(db_session, tmp_path, _pdf(), "Plain")
    with (
        patch.object(finalize, "SessionLocal", database.SessionLocal),
        patch.object(finalize, "log_task_progress"),
        patch.object(finalize, "dispatch_document_destinations"),
        patch.object(finalize, "get_user_destination_count", return_value=1),
        patch.object(tasks.read_signatures, "delay") as queued,
        patch("app.tasks.compute_embedding.compute_document_embedding.delay"),
        patch("app.tasks.page_completeness.check_page_completeness.delay"),
    ):
        for file_id in (signed, plain):
            path = db_session.get(FileRecord, file_id).processed_file_path
            finalize.finalize_document_storage.run(path, path, {}, file_id=file_id)
    queued.assert_called_once_with(signed)


def test_earlier_documents_from_the_command_line(db_session, people, tmp_path, authority, qualified) -> None:
    file_id = _document(db_session, tmp_path, qualified)
    _document(db_session, tmp_path, _pdf(), "Plain")
    before = hashlib.sha256((tmp_path / "Vertrag.pdf").read_bytes()).hexdigest()
    with patch.object(signed_letter, "trusted_lists", return_value=_registry(authority)):
        for expected in ({"count": 1, "levels": {"qualified": 1}}, {"count": 0, "levels": {}}):
            result = CliRunner().invoke(cli, ["signatures", "--owner", "anna"])
            assert result.exit_code == 0 and json.loads(result.output) == expected
    db_session.expire_all()
    assert db_session.get(FileRecord, file_id).signature_level == "qualified"
    assert hashlib.sha256((tmp_path / "Vertrag.pdf").read_bytes()).hexdigest() == before


def test_how_it_looks(client, db_session, people, tmp_path, authority, qualified) -> None:
    from tests.live_app import live_app

    both = _sign(qualified, _certificate("Signierdienst", authority[:2]), authority, field="Signature2")
    broken = qualified.replace(b"/MediaBox", b"/mediaBox", 1)
    for title, data in (
        ("Mietvertrag", qualified),
        ("Fragebogen", both),
        ("Rechnung", _pdf()),
        ("Sicherungsschein", broken),
    ):
        file_id = _document(db_session, tmp_path, data, title)
        service.note(db_session, file_id, lambda countries: _registry(authority))
        if title == "Fragebogen":
            shown = file_id
        if title == "Sicherungsschein":
            bad = file_id
    with signed_in(client, "anna", language="de"), live_app(client) as address, launch_browser() as browser:
        for width in (390, 1280):
            page = browser.new_page(viewport={"width": width, "height": 900}, device_scale_factor=2)
            for name, path in (
                ("list", "/files"),
                ("page", f"/files/{shown}"),
                ("classic", f"/files/{shown}?ui=classic"),
                ("broken", f"/files/{bad}?ui=new"),
            ):
                page.goto(f"{address}{path}")
                if name in ("page", "classic"):
                    page.click(".signatures summary")
                    page.locator(".signer").first.wait_for()
                if name != "detail":
                    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
                page.screenshot(path=f"/tmp/signatures-{name}-{width}.png")


def test_migration_up_and_down() -> None:
    path = Path(__file__).parents[1] / "migrations" / "versions" / "196_document_signatures.py"
    spec = importlib.util.spec_from_file_location("migration_196", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    engine = sa.create_engine("sqlite://")
    with engine.begin() as connection, Operations.context(MigrationContext.configure(connection)):
        connection.execute(sa.text("CREATE TABLE files (id INTEGER PRIMARY KEY)"))
        for step, there in ((module.upgrade, True), (module.downgrade, False)):
            step()
            step()
            names = {column["name"] for column in sa.inspect(connection).get_columns("files")}
            assert ({"signature_level", "signature_report"} <= names) is there
    engine.dispose()
