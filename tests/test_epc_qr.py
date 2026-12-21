"""Pay with a banking app (#1527): EPC QR payload, QR round trip and the owner-only payment API."""

import io

import pytest
from fastapi.testclient import TestClient
from PIL import Image
from sqlalchemy.orm import Session

from app.config import settings
from app.models import DocumentFact, FileRecord, TribeMembership
from app.utils.encryption import encrypt_value
from app.utils.epc_qr import EpcPayloadError, epc_payload, format_amount, qr_svg_data_uri
from app.utils.tribe_scope import ensure_document_scope

VALID_IBAN = "DE89370400440532013000"

# The example of EPC069-12 (Red Cross of Belgium), written as version 002 of the format.
EPC_EXAMPLE = "BCD\n002\n1\nSCT\nBPOTBEB1\nRed Cross of Belgium\nBE72000000001616\nEUR1\nCHAR\n\nUrgency fund"


@pytest.mark.unit
def test_payload_matches_the_epc_example() -> None:
    payload = epc_payload(
        name="Red Cross of Belgium",
        iban="BE72000000001616",
        amount_cents=100,
        currency="EUR",
        remittance="Urgency fund",
        bic="BPOTBEB1",
        purpose="CHAR",
    )
    assert payload == EPC_EXAMPLE


@pytest.mark.unit
def test_payload_without_optional_fields_ends_with_the_remittance() -> None:
    payload = epc_payload(
        name="Stadtwerke  Musterstadt",
        iban="de89 3704 0044 0532 0130 00",
        amount_cents=1234,
        currency="eur",
        remittance="Kd 4711",
    )
    assert payload.split("\n") == [
        "BCD",
        "002",
        "1",
        "SCT",
        "",
        "Stadtwerke Musterstadt",
        VALID_IBAN,
        "EUR12.34",
        "",
        "",
        "Kd 4711",
    ]


@pytest.mark.unit
@pytest.mark.parametrize(
    ("cents", "text"), [(1, "EUR0.01"), (100, "EUR1"), (1230, "EUR12.3"), (99999999999, "EUR999999999.99")]
)
def test_amount_format(cents: int, text: str) -> None:
    assert format_amount(cents) == text


@pytest.mark.unit
@pytest.mark.parametrize(
    ("values", "reason"),
    [
        ({"name": "", "iban": VALID_IBAN, "amount_cents": 100, "currency": "EUR"}, "missing_payee"),
        ({"name": "A", "iban": None, "amount_cents": 100, "currency": "EUR"}, "missing_iban"),
        ({"name": "A", "iban": "DE00370400440532013000", "amount_cents": 100, "currency": "EUR"}, "invalid_iban"),
        ({"name": "A", "iban": VALID_IBAN, "amount_cents": None, "currency": "EUR"}, "missing_amount"),
        ({"name": "A", "iban": VALID_IBAN, "amount_cents": 100, "currency": "USD"}, "not_eur"),
        ({"name": "A", "iban": VALID_IBAN, "amount_cents": 0, "currency": "EUR"}, "invalid_amount"),
    ],
)
def test_incomplete_or_foreign_values_are_refused(values: dict, reason: str) -> None:
    with pytest.raises(EpcPayloadError) as error:
        epc_payload(**values)
    assert error.value.reason == reason


@pytest.mark.unit
def test_qr_decodes_back_to_the_payload() -> None:
    import segno
    import zxingcpp

    payload = epc_payload(
        name="Müller & Söhne GmbH", iban=VALID_IBAN, amount_cents=8450, currency="EUR", remittance="Rechnung 2026-17"
    )
    assert qr_svg_data_uri(payload).startswith("data:image/svg+xml")
    buffer = io.BytesIO()
    segno.make_qr(payload, error="m", boost_error=False, encoding="utf-8").save(buffer, kind="png", scale=6)
    image = Image.open(io.BytesIO(buffer.getvalue())).convert("L")
    decoded = [code.text for code in zxingcpp.read_barcodes(image)]
    assert decoded == [payload]


def _file(db: Session) -> FileRecord:
    tenant, tribe = ensure_document_scope(db, "alice")
    db.add(TribeMembership(tenant_id=tenant, tribe_id=tribe, user_id="bob", role="admin"))
    record = FileRecord(
        filehash="h-pay",
        original_filename="bill.pdf",
        local_filename="bill.pdf",
        owner_id="alice",
        tenant_id=tenant,
        tribe_id=tribe,
        file_size=1,
    )
    db.add(record)
    db.commit()
    return record


def _payment_fact(db: Session, record: FileRecord, **extra) -> DocumentFact:
    values = {
        "file_id": record.id,
        "owner_id": "alice",
        "kind": "payment_due",
        "label": "Rechnung",
        "amount_cents": 8450,
        "currency": "EUR",
        "payee": "Stadtwerke",
        "iban": encrypt_value(VALID_IBAN),
        "payment_reference": "Kd 4711",
    }
    values.update(extra)
    fact = DocumentFact(**values)
    db.add(fact)
    db.commit()
    return fact


@pytest.fixture
def as_user(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(settings, "multi_user_enabled", True)

    def login(user: str) -> None:
        monkeypatch.setattr("app.auth.get_current_user", lambda request: {"sub": user})

    return login


@pytest.mark.integration
def test_owner_gets_values_and_qr(client: TestClient, db_session: Session, as_user) -> None:
    fact = _payment_fact(db_session, _file(db_session))
    as_user("alice")

    data = client.get(f"/api/facts/{fact.id}/payment").json()
    listed = client.get(f"/api/files/{fact.file_id}/facts").json()["facts"][0]

    assert data["iban"] == VALID_IBAN and data["amount"] == "84.50" and data["payee"] == "Stadtwerke"
    assert data["qr"].startswith("data:image/svg+xml") and data["qr_unavailable"] is None
    assert listed["iban"] == VALID_IBAN and listed["can_pay"] is True


@pytest.mark.integration
@pytest.mark.parametrize(("extra", "reason"), [({"currency": "CHF"}, "not_eur"), ({"iban": None}, "missing_iban")])
def test_no_qr_for_incomplete_or_foreign_fact_but_values_shown(
    client: TestClient, db_session: Session, as_user, extra: dict, reason: str
) -> None:
    fact = _payment_fact(db_session, _file(db_session), **extra)
    as_user("alice")

    data = client.get(f"/api/facts/{fact.id}/payment").json()

    assert data["qr"] is None and data["qr_unavailable"] == reason
    assert data["payee"] == "Stadtwerke" and data["amount"] == "84.50"


@pytest.mark.integration
def test_iban_only_for_the_owner(client: TestClient, db_session: Session, as_user) -> None:
    fact = _payment_fact(db_session, _file(db_session))
    as_user("bob")  # admin of the same Tribe, sees the document

    listed = client.get(f"/api/files/{fact.file_id}/facts")
    payment = client.get(f"/api/facts/{fact.id}/payment")

    assert listed.status_code == 200
    assert listed.json()["facts"][0]["iban"] is None and listed.json()["facts"][0]["can_pay"] is False
    assert VALID_IBAN not in listed.text
    assert payment.status_code == 404 and VALID_IBAN not in payment.text


@pytest.mark.integration
def test_other_kinds_have_no_payment(client: TestClient, db_session: Session, as_user) -> None:
    fact = _payment_fact(db_session, _file(db_session), kind="deadline")
    as_user("alice")
    assert client.get(f"/api/facts/{fact.id}/payment").status_code == 404
