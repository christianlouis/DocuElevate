"""A letter that comes back signed (#2068): unchanged bytes, who signed, the trusted list, one author. Nothing is fetched."""

import datetime as dt
import importlib.util
import io
from pathlib import Path
from unittest.mock import MagicMock, patch

import pypdf
import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations
from asn1crypto import x509
from cryptography import x509 as cx
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from pyhanko.pdf_utils.incremental_writer import IncrementalPdfFileWriter
from pyhanko.sign import signers
from pyhanko.sign.timestamps import DummyTimeStamper
from pyhanko.sign.validation.qualified.tsp import (
    CA_QC_URI,
    QTST_URI,
    BaseServiceInformation,
    CAServiceInformation,
    QTSTServiceInformation,
    TSPRegistry,
)
from pyhanko_certvalidator.registry import SimpleCertificateStore

from app.config import settings
from app.models import FileRecord, LetterDraft
from app.services import signed_letter
from app.tasks import embed_metadata_into_pdf as embed
from app.utils import text_layer_backfill as copies
from app.utils.signed_pdf import is_signed
from tests.browser import launch_browser
from tests.live_app import live_app
from tests.next_pages import make_tribe, signed_in

NOW = dt.datetime.now(dt.UTC).replace(microsecond=0)
DAY = dt.timedelta(days=1)
OWN = {"name": "Karla Beispiel", "street": "Lindenweg 4", "zip": "50667", "city": "Köln"}
TO = {"name": "FitWerk Studio GmbH", "street": "Ringstr. 12", "zip": "50672", "city": "Köln"}
pytestmark = pytest.mark.integration


def _qc_statements(kind_of: int) -> bytes:
    def oid(last: int) -> bytes:
        return bytes([0x06, 0x06, 0x04, 0x00, 0x8E, 0x46, 0x01, last])

    kind = bytes([0x06, 0x07, 0x04, 0x00, 0x8E, 0x46, 0x01, 0x06, kind_of])
    parts = [oid(1), oid(4), oid(6) + bytes([0x30, len(kind)]) + kind]
    body = b"".join(bytes([0x30, len(one)]) + one for one in parts)
    return bytes([0x30, len(body)]) + body


def _certificate(name: str, issuer=None, start=NOW - 30 * DAY, end=NOW + 300 * DAY, qualified=0, stamps=False, more=()):
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    names = [(cx.NameOID.COUNTRY_NAME, "DE"), (cx.NameOID.COMMON_NAME, name), *more]
    subject = cx.Name([cx.NameAttribute(*one) for one in names])
    issuer_key, issuer_name = issuer or (key, subject)
    builder = (
        cx.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(issuer_name)
        .public_key(key.public_key())
        .serial_number(cx.random_serial_number())
        .not_valid_before(start)
        .not_valid_after(end)
        .add_extension(cx.BasicConstraints(ca=issuer is None, path_length=None), critical=True)
        .add_extension(
            cx.KeyUsage(
                issuer is not None,
                issuer is not None,
                False,
                False,
                False,
                issuer is None,
                issuer is None,
                False,
                False,
            ),
            critical=True,
        )
    )
    if qualified:
        builder = builder.add_extension(
            cx.UnrecognizedExtension(cx.ObjectIdentifier("1.3.6.1.5.5.7.1.3"), _qc_statements(qualified)),
            critical=False,
        )
    if stamps:
        builder = builder.add_extension(cx.ExtendedKeyUsage([cx.ExtendedKeyUsageOID.TIME_STAMPING]), critical=True)
    made = builder.sign(issuer_key, hashes.SHA256())
    return key, subject, x509.Certificate.load(made.public_bytes(serialization.Encoding.DER))


def _signer(made, chain) -> signers.SimpleSigner:
    from asn1crypto import keys

    key = keys.PrivateKeyInfo.load(
        made[0].private_bytes(
            serialization.Encoding.DER, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
        )
    )
    store = SimpleCertificateStore()
    store.register_multiple(chain)
    return signers.SimpleSigner(signing_cert=made[2], signing_key=key, cert_registry=store)


@pytest.fixture(scope="module")
def authority():
    return _certificate("Muster Trust CA")


@pytest.fixture(scope="module")
def anna(authority):
    return _certificate("Karla Beispiel", authority[:2], qualified=1)


@pytest.fixture(scope="module")
def clock(authority):
    return _certificate("Muster Zeit", authority[:2], stamps=True)


def _sign(pdf: bytes, made, authority, clock=None, field: str = "Signature1", at=None) -> bytes:
    stamper = None
    if clock is not None:
        one = _signer(clock, [authority[2]])
        stamper = DummyTimeStamper(clock[2], one.signing_key, certs_to_embed=one.cert_registry, fixed_dt=at)
    out = signers.sign_pdf(
        IncrementalPdfFileWriter(io.BytesIO(pdf), strict=False),
        signers.PdfSignatureMetadata(field_name=field, md_algorithm="sha256"),
        signer=_signer(made, [authority[2]]),
        timestamper=stamper,
    )
    return out.getvalue()


def _registry(authority, clock=None) -> TSPRegistry:
    registry = TSPRegistry()

    def base(kind, certificate):
        return BaseServiceInformation(kind, "Muster", NOW - 3000 * DAY, None, (certificate,), frozenset(), frozenset())

    registry.register_ca(CAServiceInformation(base(CA_QC_URI, authority[2]), frozenset(), None))
    if clock is not None:
        registry.register_tst(QTSTServiceInformation(base(QTST_URI, clock[2]), frozenset()))
    return registry


@pytest.fixture(autouse=True)
def people(client, db_session, monkeypatch, tmp_path):
    """Anna and Ben share a Tribe, Zoe has another one. The background work is only noted."""
    monkeypatch.delenv("UI_INTERFACE_MODE", raising=False)
    for name, value in {
        "ui_interface_mode": "optional",
        "multi_user_enabled": True,
        "auth_enabled": True,
        "workdir": str(tmp_path),
    }.items():
        monkeypatch.setattr(settings, name, value)
    make_tribe(db_session, "sonntag", {"anna": "Anna", "ben": "Ben"}, admin="anna")
    make_tribe(db_session, "other", {"zoe": "Zoe"}, admin="zoe")
    with (
        patch("app.tasks.embed_metadata_into_pdf.embed_metadata_into_pdf.delay"),
        patch("app.tasks.signed_letters.start") as start,
    ):
        yield start


def _filed(client, db, body: str = "Bitte bestätigen Sie mir den Termin am Montag.") -> tuple[int, FileRecord, bytes]:
    """Write and file a letter. Its processed copy is where the pipeline would put it."""
    path = "/api/reply-drafts"
    draft_id = client.post(path, json={"kind": "letter"}).json()["id"]
    values = {"recipient": TO, "sender": OWN, "no_number": True, "subject": "Termin", "body": body}
    for key, value in values.items():
        if key != "no_number":
            assert client.patch(f"{path}/{draft_id}", json={key: value}).status_code == 200, key
    answer = client.post(f"{path}/{draft_id}/file")
    assert answer.status_code in (200, 201), answer.text
    record = db.get(FileRecord, answer.json()["file_id"])
    place = Path(settings.workdir) / "processed" / f"brief-{draft_id}.pdf"
    place.parent.mkdir(exist_ok=True)
    letter = Path(record.original_file_path).read_bytes()
    embed._write_pdf_metadata(record.original_file_path, str(place), {"filename": "Brief"})
    record.processed_file_path = str(place)
    db.commit()
    return draft_id, record, letter


def _upload(client, draft_id: int, data: bytes):
    return client.put(f"/api/reply-drafts/{draft_id}/signed", files={"file": ("x.pdf", data, "application/pdf")})


def test_it_comes_back_byte_for_byte_and_can_be_taken_back(
    client, db_session, authority, anna, people, monkeypatch
) -> None:
    monkeypatch.setattr("app.views.letters.account_of", lambda db, owner: MagicMock(live=True))
    with signed_in(client, "anna"):
        draft_id, record, letter = _filed(client, db_session)
        place = Path(record.processed_file_path)
        unsigned = place.read_bytes()
        assert "On paper the signature is lost" not in client.get(f"/files/{record.id}/letter").text
        data = _sign(letter, anna, authority)
        answer = _upload(client, draft_id, data)
        assert answer.status_code == 200, answer.text
        [signer] = answer.json()["signed"]["signers"]
        assert signer["name"] == "Karla Beispiel" and signer["issuer"] == "Muster Trust CA"
        assert signer["issuer_state"] == "pending" and signer["stamped"] is False
        assert place.read_bytes() == data and copies.kept_pdf(record.id).read_bytes() == unsigned
        assert Path(record.original_file_path).read_bytes() == letter
        people.assert_called_once_with(draft_id, record.id)
        assert client.get(f"/api/files/{record.id}/download?version=processed").content == data
        assert "Signed electronically" in client.get(f"/reply-drafts/{draft_id}").text
        assert "On paper the signature is lost" in client.get(f"/files/{record.id}/letter").text
        # Turning the pages would break it.
        assert client.get(f"/api/files/{record.id}/page-turns").status_code in (404, 409)
        assert client.delete(f"/api/reply-drafts/{draft_id}/signed").json() == {"signed": None}
        assert place.read_bytes() == unsigned


def test_what_is_refused(client, db_session, authority, anna) -> None:
    with signed_in(client, "anna"):
        draft_id, record, letter = _filed(client, db_session)
        _other_id, _other, other = _filed(client, db_session, "Das ist ein ganz anderer Brief.")
        before = Path(record.processed_file_path).read_bytes()
        good = _sign(letter, anna, authority)
        touched = (
            good.replace(b"/Title", b"/Titel", 1) if b"/Title" in good[: len(letter)] else good[:40] + b" " + good[41:]
        )
        writer = pypdf.PdfWriter(io.BytesIO(good), incremental=True)
        writer.pages[0].rotate(180)
        later = io.BytesIO()
        writer.write(later)
        for data, words in (
            (letter, "no electronic signature"),
            (touched, "changed after|cannot be checked"),
            (later.getvalue(), "changed after"),
            (_sign(other, anna, authority), "not the same letter"),
            (b"%PDF-1.7 /ByteRange /Contents nothing", "cannot be checked"),
            (b"no pdf", "cannot be checked"),
        ):
            answer = _upload(client, draft_id, data)
            assert answer.status_code == 422, words
            assert any(word in answer.json()["detail"] for word in words.split("|")), answer.json()
        assert Path(record.processed_file_path).read_bytes() == before
        assert client.get(f"/api/reply-drafts/{draft_id}/signed").json() == {"signed": None}


def test_two_people_may_sign(authority, anna) -> None:
    writer = pypdf.PdfWriter()
    writer.add_blank_page(200, 200)
    out = io.BytesIO()
    writer.write(out)
    ben = _certificate("Ben Beispiel", authority[:2])
    data = _sign(_sign(out.getvalue(), anna, authority), ben, authority, field="Signature2")
    assert [one["name"] for one in signed_letter.read(data)] == ["Karla Beispiel", "Ben Beispiel"]


@pytest.mark.parametrize("case", ["qualified", "seal", "stamped", "not_qualified", "expired", "unknown", "no_list"])
def test_the_trusted_list(client, db_session, authority, anna, clock, case) -> None:
    signing = anna
    if case == "not_qualified":
        signing = _certificate("Karla Beispiel", authority[:2])
    if case == "seal":
        signing = _certificate("Muster GmbH", authority[:2], qualified=2)
    if case == "expired":
        signing = _certificate("Karla Beispiel", authority[:2], end=NOW - DAY, qualified=1)
    registry = _registry(_certificate("Andere CA") if case == "unknown" else authority, clock)
    lists = {"side_effect": OSError("offline")} if case == "no_list" else {"return_value": registry}
    with signed_in(client, "anna"):
        draft_id, _record, letter = _filed(client, db_session)
        data = _sign(letter, signing, authority, clock if case == "stamped" else None)
        assert _upload(client, draft_id, data).status_code == 200
    with patch.object(signed_letter, "trusted_lists", **lists) as asked:
        signed_letter.look_up(db_session, draft_id)
    asked.assert_called_once_with({"DE"})
    [signer] = signed_letter.report_of(db_session.get(LetterDraft, draft_id))["signers"]
    expected = {"stamped": "qualified", "not_qualified": "other", "unknown": "other", "no_list": "unchecked"}
    assert signer["issuer_state"] == expected.get(case, case)
    assert signer["stamped"] is (case == "stamped")


def test_the_certificate_of_the_time_stamp_may_have_expired(authority) -> None:
    """Remote signatures: a certificate for minutes, and a stamp whose issuer stands on the list instead of itself."""
    then = NOW - 20 * DAY
    stamps = _certificate("Muster Zeit CA")
    clock = _certificate("Muster Zeit 7", stamps[:2], end=NOW - 10 * DAY, stamps=True)
    short = _certificate("Karla Beispiel", authority[:2], start=then - DAY / 24, end=then + DAY / 24, qualified=1)
    out = io.BytesIO()
    writer = pypdf.PdfWriter()
    writer.add_blank_page(200, 200)
    writer.write(out)
    [signature] = signed_letter._signatures(_sign(out.getvalue(), short, authority, clock, at=then))
    assert signed_letter.issuer_state(signature, _registry(authority, stamps)) == "qualified"
    assert signed_letter.issuer_state(signature, _registry(authority)) == "expired"


def test_the_pipeline_never_changes_a_signed_file(client, db_session, authority, anna) -> None:
    with signed_in(client, "anna"):
        _draft_id, record, letter = _filed(client, db_session)
    data = _sign(letter, anna, authority)
    Path(record.original_file_path).write_bytes(data)
    record.processed_file_path = None
    db_session.commit()
    # What the steps before made of the working copy does not count.
    working = Path(settings.workdir) / "tmp" / "arbeit.pdf"
    working.parent.mkdir(exist_ok=True)
    working.write_bytes(letter)
    with (
        patch.object(embed, "SessionLocal") as session,
        patch.object(embed, "log_task_progress"),
        patch.object(embed.finalize_document_storage, "delay")
        if hasattr(embed, "finalize_document_storage")
        else patch.object(embed, "logger"),
    ):
        session.return_value.__enter__.return_value = db_session
        assert embed._signed_source(record.id) == record.original_file_path
        result = embed.embed_metadata_into_pdf.run(str(working), "Text", {"filename": "Brief"}, record.id)
    db_session.refresh(record)
    assert Path(record.processed_file_path).read_bytes() == data, result
    assert is_signed(record.processed_file_path) and not is_signed(None) and not is_signed("/nowhere")
    assert copies.add_layer(record.id, "anna") == "skipped"


def test_only_the_author(client, db_session, authority, anna) -> None:
    with signed_in(client, "anna"):
        draft_id, record, letter = _filed(client, db_session)
        data = _sign(letter, anna, authority)
        assert _upload(client, draft_id, data).status_code == 200
        assert "On paper the signature is lost" not in client.get("/account/letters").text
    path = f"/api/reply-drafts/{draft_id}/signed"
    for user in ("ben", "zoe"):
        with signed_in(client, user):
            calls = (
                client.get(path),
                client.delete(path),
                client.post(f"{path}/check"),
                _upload(client, draft_id, data),
            )
            assert {one.status_code for one in calls} == {404}
    assert Path(record.processed_file_path).read_bytes() == data


def test_upload_in_the_browser(client, db_session, tmp_path, authority, anna) -> None:
    with signed_in(client, "anna"):
        draft_id, _record, letter = _filed(client, db_session)
        signed, wrong = tmp_path / "signed.pdf", tmp_path / "wrong.pdf"
        signed.write_bytes(_sign(letter, anna, authority))
        wrong.write_bytes(letter)
        with live_app(client) as address, launch_browser() as browser:
            page = browser.new_page(viewport={"width": 390, "height": 900})
            page.goto(f"{address}/reply-drafts/{draft_id}")
            page.click("#signed-letter summary")
            page.set_input_files("[data-signed-file]", str(wrong))
            page.locator("#signed-wrong", has_text="no electronic signature").wait_for()
            page.set_input_files("[data-signed-file]", str(signed))
            page.locator("[data-signed=pending]").wait_for()
            assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
            page.locator("#signed-letter").screenshot(path="/tmp/signed-390.png")
            page.click("[data-signed-step=remove]")
            page.locator("#signed-letter summary").wait_for()


def test_migration_up_and_down() -> None:
    path = Path(__file__).parents[1] / "migrations" / "versions" / "193_signed_letters.py"
    spec = importlib.util.spec_from_file_location("migration_193", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    engine = sa.create_engine("sqlite://")
    with engine.begin() as connection, Operations.context(MigrationContext.configure(connection)):
        connection.execute(sa.text("CREATE TABLE letter_drafts (id INTEGER PRIMARY KEY)"))
        for step, there in ((module.upgrade, True), (module.downgrade, False)):
            step()
            step()
            names = {column["name"] for column in sa.inspect(connection).get_columns("letter_drafts")}
            assert ("signed_report" in names) is there
    engine.dispose()
