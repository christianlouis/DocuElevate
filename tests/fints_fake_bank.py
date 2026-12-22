"""A small FinTS bank for tests: it answers real FinTS messages, so the whole client side runs unchanged."""

import base64
import io
import uuid
from datetime import date
from typing import Any

import requests
from fints.formals import (
    BankIdentifier,
    EncryptionAlgorithm,
    KeyName,
    SecurityDateTime,
    SecurityIdentificationDetails,
    SecurityProfile,
)
from fints.segments.message import HNHBK3, HNHBS1, HNVSD1, HNVSK3
from fints.types import SegmentSequence

PIN = "geheim-4711"
TAN = "123456"
PRODUCT = "TESTPRODUCT0123456789ABCD"
SERVER = "https://fints.bank.example/fints"
GIRO = "DE89370400440532013000"
SAVINGS = "DE02120300000000202051"

_APP = "922:2:PUSH:Decoupled::App-Freigabe:6:1:Freigabe:2048:J:2:N:0:0:N:N:00:0:N:1:180:3:2:J:J"
_SMS = "942:2:SMS:mobileTAN::SMS-TAN:6:1:TAN:2048:J:2:N:0:0:N:N:00:0:N:1"


def mt940(entries: list[tuple[date, str, str, str]]) -> bytes:
    """Return a statement with (day, "C12,50" or "D3,00", name, purpose) entries."""
    rows = ["", ":20:STARTUMS", ":25:37040044/0532013000", ":28C:0", ":60F:C260101EUR100,00"]
    for day, amount, name, purpose in entries:
        rows.append(f":61:{day:%y%m%d}{day:%m%d}{amount}NMSCNONREF")
        rows.append(f":86:166?00UEBERWEISUNG?20{purpose}?30COBADEFF?31{SAVINGS}?32{name}")
    rows += [":62F:C260101EUR100,00", "-"]
    return "\r\n".join(rows).encode("iso-8859-1")


class FakeBank:
    """Set the attributes to make the bank behave in a certain way; ``orders`` lists what it was asked."""

    def __init__(self) -> None:
        self.methods = ["922"]
        self.tan_for: set[str] = set()  # orders that need an approval: HKIDN, HKSPA, HKKAZ
        self.approved = False  # the person has confirmed in the app
        self.unknown_product = False
        self.locked = False
        self.hangs_up = False  # like DKB: after the first answer every further message gets HTTP 400
        self.refuse_lines = False
        self.list_accounts = True
        self.accounts = [(GIRO, "0532013000", "Girokonto", 1)]
        self.pdf_order: str | None = None  # HKEKP, HKEKA or None: which order for PDF statements the bank offers
        self.pdf_format = "3"  # what HIEKAS names as format
        self.pdf_list = True  # the bank also has a list of statements (HKKAU)
        self.pdf_wrapped = False  # like some banks: the file is Base64 inside the binary field
        self.pdf_refused: set[int] = set()
        self.pdfs: dict[str, list[tuple[int, int, date, bytes]]] = {}  # IBAN: (number, year, created, file)
        self.asked_pdfs: list[tuple[str, int | None]] = []
        self.lines: dict[str, list[tuple[date, str, str, str]]] = {}
        self.orders: list[str] = []
        self.raw: list[bytes] = []
        self.products: list[str] = []
        self.dialogs: dict[str, int] = {}
        self.pending: dict[str, Any] = {}

    # --- transport ---

    def post(self, _session: Any, url: str, data: bytes = b"", **kwargs: Any) -> requests.Response:
        """Stand in for ``requests.Session.post``."""
        assert url == SERVER
        assert kwargs["allow_redirects"] is False and kwargs["timeout"]
        response = requests.Response()
        if self.hangs_up and self.raw:
            response.status_code = 400
            response.raw = io.BytesIO(b"")
            return response
        response.status_code = 200
        response.raw = io.BytesIO(base64.b64encode(self._answer(base64.b64decode(data))))
        return response

    def _answer(self, raw: bytes) -> bytes:
        self.raw.append(raw)
        message = SegmentSequence(raw)
        head = message.segments[0]
        inner = next(s for s in message.segments if s.header.type == "HNVSD").data.segments
        dialog_id, number = head.dialog_id, int(head.message_number)
        if dialog_id == "0":
            dialog_id = uuid.uuid4().hex[:20]
            self.dialogs[dialog_id] = 0
        assert number == self.dialogs[dialog_id] + 1, "message counter out of step"
        self.dialogs[dialog_id] = number
        body = self._body(inner)
        answer = SegmentSequence(
            [
                HNHBK3(hbci_version=300, dialog_id=dialog_id, message_number=number),
                HNVSK3(
                    SecurityProfile("PIN", "1"),
                    "998",
                    "1",
                    SecurityIdentificationDetails("1", None, "0"),
                    SecurityDateTime("1"),
                    EncryptionAlgorithm("2", "2", "13", None, "5", "1"),
                    KeyName(BankIdentifier("280", "37040044"), "0", "S", 0, 0),
                    "0",
                ),
                HNVSD1(),
                HNHBS1(message_number=number),
            ]
        )
        answer.segments[2].data = body
        return answer.render_bytes()

    # --- content ---

    def _body(self, inner: Any) -> bytes:
        by_type = {str(s.header.type): s for s in inner}
        orders = [t for t in by_type if t.startswith("HK")]
        self.orders += orders
        pin = tan = None
        if "HNSHA" in by_type:
            signature = by_type["HNSHA"].user_defined_signature
            pin, tan = str(signature.pin), signature.tan and str(signature.tan)
        anonymous = "HNSHA" not in by_type
        if not anonymous and pin != PIN:
            return b"HIRMG:3:2+9050::Die Nachricht enthaelt Fehler.+9910::PIN falsch.'"
        out: list[bytes] = [b"HIRMG:3:2+0010::Nachricht entgegengenommen.'"]
        if "HKVVB" in by_type:
            self.products.append(str(by_type["HKVVB"].product_name))
            if self.unknown_product:
                text = "Die Software ist nicht als FinTS-Produkt registriert."
                return f"HIRMG:3:2+9050::Teilweise fehlerhaft.+9078::{text}'".encode()
            out += self._parameters(by_type["HKVVB"].header.number)
            if self.locked:
                return b"HIRMG:3:2+9050::Teilweise fehlerhaft.+3938::Ihr Zugang ist gesperrt.'"
        if "HKSYN" in by_type:
            out.append(b"HISYN:90:4:5+SYSTEM0001'")
        out += self._tan_step(by_type, tan)
        return b"".join(out)

    def _parameters(self, ref: int) -> list[bytes]:
        two_step = ":".join({"922": _APP, "942": _SMS}[m] for m in self.methods)
        holders = [
            f"HIUPD:{40 + i}:6:4+{number}::280:37040044+{iban}+KUNDE+{kind}+EUR+Test Person++{name}++HKSPA:1+HKKAZ:1'"
            for i, (iban, number, name, kind) in enumerate(self.accounts)
        ]
        extra = ""
        if self.pdf_order == "HKEKP":
            extra = "HIEKPS:20:2:4+1+1+1+J:N:J:N'"
        elif self.pdf_order == "HKEKA":
            extra = f"HIEKAS:20:5:4+1+1+1+J:N:J:1:{self.pdf_format}'"
        if self.pdf_order and self.pdf_list:
            extra += "HIKAUS:21:2:4+1+1+1'"
        text = (
            f"HIRMS:4:2:{ref}+3920::Zugelassene Verfahren:{':'.join(self.methods)}+0020::Dialog begonnen.'"
            "HIBPA:5:3:4+7+280:37040044+Testbank+1+1+300'"
            "HIKAZS:6:7:4+1+1+1+90:N:N'"
            "HISPAS:7:1:4+1+1+1+J:N:N:sepade.pain.001.001.03.xsd'"
            f"HITANS:8:7:4+1+1+1+N:N:0:{two_step}'"
            "HIPINS:9:1:4+1+1+1+4:20:6:::HKSPA:J:HKKAZ:J:HKTAN:N:HKKAU:J:HKEKA:J:HKEKP:J'"
            f"HIUPA:10:4:4+KUNDE+1+0'{extra}"
        )
        return [text.encode(), *[h.encode() for h in holders]]

    def _tan_step(self, by_type: dict[str, Any], tan: str | None) -> list[bytes]:
        step = by_type.get("HKTAN")
        if step is None:
            return self._result(by_type)
        ref = step.header.number
        if str(step.tan_process) == "4":
            subject = str(step.segment_type)
            if subject not in self.tan_for:
                return [f"HIRMS:91:2:{ref}+3076::Starke Kundenauthentifizierung nicht notwendig.'".encode()] + (
                    self._result(by_type)
                )
            task = uuid.uuid4().hex
            self.pending[task] = by_type
            app = self.methods[0] == "922"
            code = "3955::Freigabe ueber die App noetig." if app else "0030::Auftrag empfangen, TAN noetig."
            return [f"HIRMS:91:2:{ref}+{code}'HITAN:92:7:{ref}+4++{task}+Bitte <b>freigeben</b>?: Umsaetze'".encode()]
        task = str(step.task_reference)
        status = f"HITAN:92:7:{ref}+{step.tan_process}++{task}'"
        if str(step.tan_process) == "S":
            if not self.approved:
                return [f"HIRMS:91:2:{ref}+3956::Freigabe noch nicht erfolgt.'{status}".encode()]
        elif tan != TAN:
            return [f"HIRMS:91:2:{ref}+9941::TAN ungueltig.'".encode()]
        return [
            f"HIRMS:91:2:{ref}+0020::Auftrag ausgefuehrt.'{status}".encode(),
            *self._result(self.pending.pop(task), ref),
        ]

    def _result(self, by_type: dict[str, Any], tan_ref: int | None = None) -> list[bytes]:
        if "HKSPA" in by_type:
            ref = tan_ref or by_type["HKSPA"].header.number
            if not self.list_accounts:
                return [f"HIRMS:93:2:{ref}+9010::Auftrag abgelehnt.'".encode()]
            rows = "+".join(f"J:{iban}:COBADEFFXXX:{number}::280:37040044" for iban, number, _, _ in self.accounts)
            return [f"HISPA:93:1:{ref}+{rows}'".encode()]
        if "HKKAZ" in by_type:
            ref = tan_ref or by_type["HKKAZ"].header.number
            if self.refuse_lines:
                return [f"HIRMS:93:2:{ref}+9010::Auftrag abgelehnt.'".encode()]
            entries = self.lines.get(str(by_type["HKKAZ"].account.iban), [])
            if not entries:
                return [f"HIRMS:93:2:{ref}+3010::Keine Umsaetze vorhanden.'".encode()]
            data = mt940(entries)
            return [f"HIKAZ:93:7:{ref}+@{len(data)}@".encode() + data + b"'"]
        if "HKKAU" in by_type:
            ref = tan_ref or by_type["HKKAU"].header.number
            return [
                f"HIKAU:93:2:{ref}+{number}+1+J+{year}+{created:%Y%m%d}'".encode()
                for number, year, created, _ in self.pdfs.get(str(by_type["HKKAU"].account.iban), [])
            ]
        for order in ("HKEKP", "HKEKA"):
            if order in by_type:
                return self._statement(by_type[order], order, tan_ref or by_type[order].header.number)
        return []

    def _statement(self, order: Any, name: str, ref: int) -> list[bytes]:
        if hasattr(order, "account"):
            iban, wanted = str(order.account.iban), order.statement_number and int(order.statement_number)
        else:  # the library cannot read its own HKEKA back when the number is left out
            iban, wanted = str(order._additional_data[0][0]), None
        self.asked_pdfs.append((iban, wanted))
        if wanted in self.pdf_refused:
            return [f"HIRMS:93:2:{ref}+9210::Auszug nicht vorhanden.'".encode()]
        out = []
        for number, year, created, file in self.pdfs.get(iban, []):
            if wanted not in (None, number):
                continue
            data = base64.b64encode(file) if self.pdf_wrapped else file
            period = f"{created:%Y}0101:{created:%Y%m%d}"
            if name == "HKEKP":
                head, tail = f"HIEKP:93:2:{ref}+", f"+{period}+{created:%Y%m%d}+{year}+{number}+{iban}'"
            else:
                head, tail = f"HIEKA:93:5:{ref}+3+{period}+{created:%Y%m%d}+{year}+{number}+", "'"
            out.append(f"{head}@{len(data)}@".encode() + data + tail.encode())
        return out or [f"HIRMS:93:2:{ref}+3010::Kein Auszug vorhanden.'".encode()]
