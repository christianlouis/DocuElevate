"""E-invoice intake (#1559): plain XRechnung, mail with PDF plus XML, refusal of other XML.

All files come from ``scripts/make_einvoice_fixtures.py`` and are invented.
"""

from __future__ import annotations

import email
import io
from email.message import EmailMessage
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from fastapi.testclient import TestClient
from pypdf import PdfReader

from app.tasks.convert_to_pdf import PermanentConversionError, convert_to_pdf
from app.utils import einvoice as ei
from app.utils import einvoice_pdf as ep
from app.utils.allowed_types import ALLOWED_EXTENSIONS, CONVERSION_EXTENSIONS, CONVERSION_MIME_TYPES

FIXTURES = Path(__file__).parent / "fixtures" / "einvoice"


def _read(name: str) -> bytes:
    return (FIXTURES / name).read_bytes()


def _pdf_text(data: bytes) -> str:
    return "".join(page.extract_text() for page in PdfReader(io.BytesIO(data)).pages)


def _embedded(data: bytes, tmp_path: Path) -> bytes | None:
    path = tmp_path / "check.pdf"
    path.write_bytes(data)
    return ei.extract_embedded_xml(str(path))


@pytest.mark.unit
def test_fixtures_are_reproducible() -> None:
    """The files in tests/fixtures/einvoice are exactly what the script makes."""
    import importlib.util

    spec = importlib.util.spec_from_file_location(
        "make_einvoice_fixtures", Path(__file__).parent.parent / "scripts" / "make_einvoice_fixtures.py"
    )
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    built = module.build()
    assert sorted(built) == sorted(p.name for p in FIXTURES.iterdir())
    for name, content in built.items():
        assert _read(name) == content, name


@pytest.mark.unit
@pytest.mark.parametrize(
    ("name", "number", "syntax"),
    [
        ("zugferd1_extended.pdf", "2026-0815", "zugferd1"),
        ("facturx_en16931.pdf", "RE-2026-0042", "cii"),
        ("facturx_xrechnung.pdf", "NC-2026-777", "cii"),
        ("facturx_minimum.pdf", "MIN-1", "cii"),
    ],
)
def test_hybrid_fixtures_are_read(name: str, number: str, syntax: str) -> None:
    invoice = ei.parse_invoice(ei.extract_embedded_xml(str(FIXTURES / name)) or b"")
    assert invoice is not None
    assert invoice["number"] == number and invoice["syntax"] == syntax


@pytest.mark.unit
def test_plain_pdf_and_dmarc_are_not_invoices() -> None:
    assert ei.extract_embedded_xml(str(FIXTURES / "plain_letter.pdf")) is None
    assert ei.syntax_of(_read("dmarc_report.xml")) is None
    assert ep.render_invoice_pdf(_read("dmarc_report.xml")) is None


@pytest.mark.unit
@pytest.mark.parametrize(
    ("name", "number", "payable", "method"),
    [
        ("xrechnung_cii_transfer.xml", "XR-2026-0007", 59500, "transfer"),
        ("xrechnung_ubl_debit.xml", "GEB-2026-4711", 4998, "direct_debit"),
    ],
)
def test_plain_xrechnung_becomes_readable_pdf_with_xml(
    tmp_path: Path, name: str, number: str, payable: int, method: str
) -> None:
    xml = _read(name)
    pdf = ep.render_invoice_pdf(xml, "de")
    assert pdf is not None and pdf.startswith(b"%PDF")
    assert _embedded(pdf, tmp_path) == xml  # the original XML travels inside the PDF
    text = _pdf_text(pdf)
    assert number in text and "Rechnung" in text
    invoice = ei.parse_invoice(xml)
    assert invoice is not None
    assert invoice["payable_cents"] == payable and invoice["payment_method"] == method


@pytest.mark.unit
def test_payment_method_decides_the_fact() -> None:
    """Transfer: one payment_due fact.  Direct debit: nothing to pay."""
    transfer = ei.parse_invoice(_read("xrechnung_cii_transfer.xml"))
    debit = ei.parse_invoice(_read("xrechnung_ubl_debit.xml"))
    assert transfer is not None and debit is not None
    facts = ei.apply_to_metadata(transfer, {})
    assert facts and facts[0]["kind"] == "payment_due" and facts[0]["amount_cents"] == 59500
    assert ei.apply_to_metadata(debit, {}) == []


@pytest.mark.unit
def test_xml_types_are_allowed_but_not_gotenberg_conversions() -> None:
    assert ".xml" in ALLOWED_EXTENSIONS
    assert ".xml" not in CONVERSION_EXTENSIONS
    assert "application/xml" not in CONVERSION_MIME_TYPES


@pytest.mark.unit
def test_watch_folders_and_dropbox_import_still_skip_xml() -> None:
    from app.tasks.dropbox_corpus_import import _entry_can_be_prefetched
    from app.tasks.watch_folder_tasks import _is_allowed_file

    assert not _is_allowed_file("report.xml")
    assert _is_allowed_file("scan.pdf")
    entry = SimpleNamespace(name="x.xml", size=10)
    assert not _entry_can_be_prefetched(entry)


@pytest.mark.unit
def test_pairing_rules() -> None:
    one_pdf = [
        {"index": 1, "filename": "a.pdf", "is_pdf": True, "invoice": False},
        {"index": 2, "filename": "b.xml", "is_pdf": False, "invoice": True},
    ]
    assert ep.pair_mail_parts(one_pdf) == {2: 1}
    by_name = [
        {"index": 1, "filename": "Agb.pdf", "is_pdf": True, "invoice": False},
        {"index": 2, "filename": "RE-1.pdf", "is_pdf": True, "invoice": False},
        {"index": 3, "filename": "re-1.xml", "is_pdf": False, "invoice": True},
    ]
    assert ep.pair_mail_parts(by_name) == {3: 2}
    no_match = [
        {"index": 1, "filename": "a.pdf", "is_pdf": True, "invoice": False},
        {"index": 2, "filename": "b.pdf", "is_pdf": True, "invoice": False},
        {"index": 3, "filename": "c.xml", "is_pdf": False, "invoice": True},
    ]
    assert ep.pair_mail_parts(no_match) == {}
    assert ep.pair_mail_parts([{"index": 1, "filename": "c.xml", "is_pdf": False, "invoice": True}]) == {}


# --------------------------------------------------------------------------- convert_to_pdf


def _convert(path: Path, **kwargs):
    with (
        patch("app.tasks.convert_to_pdf.mark_bulk_processing"),
        patch("app.tasks.convert_to_pdf.log_task_progress"),
        patch("app.tasks.convert_to_pdf.mark_bulk_terminal_failure"),
        patch("app.tasks.convert_to_pdf.process_document.delay") as process,
        patch("app.tasks.convert_to_pdf.requests.post") as post,
    ):
        result = convert_to_pdf.__wrapped__(str(path), original_filename=path.name, owner_id=None, **kwargs)
    post.assert_not_called()  # no Gotenberg for invoices
    return result, process


@pytest.mark.unit
@pytest.mark.parametrize("name", ["xrechnung_cii_transfer.xml", "xrechnung_ubl_debit.xml"])
def test_convert_to_pdf_renders_xrechnung_locally(tmp_path: Path, name: str) -> None:
    source = tmp_path / name
    source.write_bytes(_read(name))
    result, process = _convert(source)
    assert result == str(source.with_suffix(".pdf"))
    process.assert_called_once()
    assert process.call_args.kwargs["original_filename"] == source.with_suffix(".pdf").name
    pdf = Path(result).read_bytes()
    assert _embedded(pdf, tmp_path) == _read(name)
    assert source.read_bytes() == _read(name)  # the original stays untouched


@pytest.mark.unit
def test_convert_to_pdf_refuses_other_xml(tmp_path: Path) -> None:
    source = tmp_path / "dmarc_report.xml"
    source.write_bytes(_read("dmarc_report.xml"))
    result, process = _convert(source)
    assert result is None
    process.assert_not_called()
    assert not source.with_suffix(".pdf").exists()
    with pytest.raises(PermanentConversionError):
        _convert(source, raise_on_error=True)


# --------------------------------------------------------------------------- mail


def _fetch(message, tmp_path: Path):
    from app.tasks import imap_tasks

    with (
        patch.object(imap_tasks, "settings", workdir=str(tmp_path)),
        patch.object(imap_tasks.process_document, "delay") as process,
        patch.object(imap_tasks.convert_to_pdf, "delay") as convert,
    ):
        found = imap_tasks.fetch_attachments_and_enqueue(message)
    return found, process, convert


@pytest.mark.unit
def test_mail_with_pdf_and_xml_becomes_one_document(tmp_path: Path) -> None:
    message = email.message_from_bytes(_read("mail_pdf_and_xml.eml"))
    found, process, convert = _fetch(message, tmp_path)
    assert found
    process.assert_called_once()
    convert.assert_not_called()  # the XML did not become a second document
    pdf = Path(process.call_args.args[0]).read_bytes()
    invoice = ei.parse_invoice(_embedded(pdf, tmp_path) or b"")
    assert invoice is not None and invoice["number"] == "RE-2026-0100"
    assert process.call_args.kwargs["original_filename"] == "RE-2026-0100.pdf"


@pytest.mark.unit
def test_mail_with_only_xrechnung_is_converted(tmp_path: Path) -> None:
    message = EmailMessage()
    message.add_attachment(
        _read("xrechnung_ubl_debit.xml"), maintype="application", subtype="xml", filename="rechnung.xml"
    )
    found, process, convert = _fetch(message, tmp_path)
    assert found
    process.assert_not_called()
    convert.assert_called_once()
    assert convert.call_args.kwargs["original_filename"] == "rechnung.xml"


@pytest.mark.unit
def test_mail_with_dmarc_report_is_ignored_as_before(tmp_path: Path) -> None:
    message = EmailMessage()
    message.add_attachment(_read("dmarc_report.xml"), maintype="application", subtype="xml", filename="report.xml")
    found, process, convert = _fetch(message, tmp_path)
    assert not found
    process.assert_not_called()
    convert.assert_not_called()


@pytest.mark.unit
def test_pdf_with_invoice_keeps_its_own_xml(tmp_path: Path) -> None:
    """A hybrid PDF plus a copy of its XML: one document, the PDF is not changed."""
    hybrid = _read("facturx_en16931.pdf")
    message = EmailMessage()
    message.add_attachment(hybrid, maintype="application", subtype="pdf", filename="re.pdf")
    message.add_attachment(_read("xrechnung_cii_transfer.xml"), maintype="text", subtype="xml", filename="re.xml")
    found, process, convert = _fetch(message, tmp_path)
    assert found
    convert.assert_not_called()
    assert Path(process.call_args.args[0]).read_bytes() == hybrid


@pytest.mark.unit
def test_durable_mail_intake_keys_use_the_received_attachment() -> None:
    from app.tasks import imap_tasks

    message = email.message_from_bytes(_read("mail_pdf_and_xml.eml"))
    with patch("app.tasks.imap_intake.prepare_imap_attachment") as prepare:
        assert imap_tasks.fetch_attachments_and_enqueue(message, ingestion_prefix="owner:mail:1:9")
    prepare.assert_called_once()
    kwargs = prepare.call_args.kwargs
    assert kwargs["is_pdf"] is True
    assert ei.parse_invoice(_embedded_bytes(kwargs["payload"])) is not None
    # Same mail again: same key and same bytes, so the durable intake stays idempotent.
    with patch("app.tasks.imap_intake.prepare_imap_attachment") as again:
        imap_tasks.fetch_attachments_and_enqueue(
            email.message_from_bytes(_read("mail_pdf_and_xml.eml")), ingestion_prefix="owner:mail:1:9"
        )
    assert again.call_args.kwargs["idempotency_key"] == kwargs["idempotency_key"]
    assert again.call_args.kwargs["payload"] == kwargs["payload"]


def _embedded_bytes(pdf: bytes) -> bytes:
    reader = PdfReader(io.BytesIO(pdf))
    return reader.attachments[ep.EMBEDDED_NAME][0]


# --------------------------------------------------------------------------- upload


@pytest.mark.integration
def test_upload_accepts_xrechnung_and_refuses_other_xml(client: TestClient) -> None:
    task = MagicMock(id="task-1")
    with (
        patch("app.api.files.process_document") as process,
        patch("app.api.files.convert_to_pdf") as convert,
    ):
        convert.delay.return_value = task
        process.delay.return_value = task
        ok = client.post(
            "/api/ui-upload",
            files={"file": ("rechnung.xml", _read("xrechnung_cii_transfer.xml"), "application/xml")},
        )
        refused = client.post(
            "/api/ui-upload", files={"file": ("report.xml", _read("dmarc_report.xml"), "application/xml")}
        )
    assert ok.status_code == 200, ok.text
    convert.delay.assert_called_once()
    assert refused.status_code == 415
