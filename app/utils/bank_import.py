"""Read bank lines from files a person exports at their bank: CSV, CAMT.053 and MT940 (#1632).

Nothing here touches the database or the network.  :func:`read_file` recognises the format and returns the booked
lines; pending entries are left out, because they appear again, often changed, once they are booked.  The column names
of common CSV exports are data (``app/data/bank_csv_formats.json``); for any other CSV the person says once which
column is which, and that mapping is kept with the account.
"""

from __future__ import annotations

import csv
import io
import json
import re
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from functools import lru_cache
from pathlib import Path
from typing import Any

from defusedxml import ElementTree
from defusedxml.common import DefusedXmlException

from app.services.fints_client import Line, parse_mt940, read_lines
from app.utils.payment_kind import DIRECT_DEBIT, read_kind

FORMATS_FILE = Path(__file__).resolve().parent.parent / "data" / "bank_csv_formats.json"
MAX_BYTES = 5 * 1024 * 1024
MAX_LINES = 20_000
HEADER_ROWS = 30
MAX_CENTS = 10**13
#: Fields a person can assign to a column of an unknown CSV file.
MAPPING_FIELDS = ("date", "amount", "debit", "credit", "value_date", "counterparty", "reference", "currency")
_DATE_FORMATS = ("%d.%m.%Y", "%d.%m.%y", "%Y-%m-%d", "%d/%m/%Y", "%d/%m/%y", "%d-%m-%Y", "%Y/%m/%d")


class ImportProblem(ValueError):
    """The file cannot be imported; ``code`` selects the text the person sees."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


@dataclass
class ReadFile:
    """What a file contains. With ``columns`` filled the format is unknown and the person has to map the columns."""

    source: str
    format_name: str
    lines: list[Line] = field(default_factory=list)
    unreadable: int = 0
    pending: int = 0
    #: IBANs of the accounts the file is about, as far as it names them.
    own_ibans: set[str] = field(default_factory=set)
    columns: list[str] = field(default_factory=list)
    sample: list[list[str]] = field(default_factory=list)


def _text(content: bytes) -> str:
    if content[:2] in (b"\xff\xfe", b"\xfe\xff"):
        return content.decode("utf-16", errors="replace")
    try:
        return content.decode("utf-8-sig")
    except UnicodeDecodeError:
        return content.decode("cp1252", errors="replace")


def _clean(parts: Iterable[Any], limit: int) -> str | None:
    text = " ".join(" ".join(str(part or "").replace("\x00", "").split()) for part in parts)
    return " ".join(text.split())[:limit] or None


def _iban(value: str | None) -> str | None:
    text = re.sub(r"[^A-Z0-9]", "", str(value or "").upper())
    return text if re.fullmatch(r"[A-Z]{2}\d{2}[A-Z0-9]{11,30}", text) else None


def cents(value: str | None, comma: bool) -> int | None:
    """Return an amount as cents; *comma* says whether the comma is the decimal sign."""
    text = re.sub(r"[^\d,.+\-−]", "", str(value or "")).replace("−", "-")
    negative = text.startswith("-") or text.endswith("-")
    text = text.strip("+-")
    text = text.replace(".", "").replace(",", ".") if comma else text.replace(",", "")
    if not re.fullmatch(r"\d+(\.\d*)?|\.\d+", text):
        return None
    try:
        number = int((Decimal(text) * 100).to_integral_value())
    except InvalidOperation:
        return None
    if number > MAX_CENTS:
        return None
    return -number if negative else number


def _uses_comma(values: Iterable[str]) -> bool:
    """Decide the decimal sign for a whole column: the last separator followed by one or two digits."""
    for value in values:
        found = re.search(r"([.,])\d{1,2}\D*$", value or "")
        if found:
            return found[1] == ","
    return True


def _date(value: str | None) -> date | None:
    text = str(value or "").strip().split("T")[0].split(" ")[0]
    for pattern in _DATE_FORMATS:
        try:
            found = datetime.strptime(text, pattern).date()
        except ValueError:
            continue
        return found if 1990 <= found.year <= 2100 else None
    return None


# --- CSV -------------------------------------------------------------------------------------------------------


@lru_cache(maxsize=1)
def csv_formats() -> tuple[dict[str, Any], ...]:
    """Return the built-in CSV formats."""
    return tuple(json.loads(FORMATS_FILE.read_text(encoding="utf-8"))["formats"])


def _key(name: str) -> str:
    return re.sub(r"[\W_]+", "", name.casefold())


def _rows(text: str, delimiter: str) -> list[list[str]]:
    try:
        return [[cell.strip() for cell in row] for row in csv.reader(io.StringIO(text), delimiter=delimiter)]
    except csv.Error:
        return []


def _index(header: list[str]) -> dict[str, int]:
    index: dict[str, int] = {}
    for position, name in enumerate(header):
        if name:
            index.setdefault(_key(name), position)
    return index


def _find_known(tables: list[list[list[str]]]) -> tuple[dict[str, Any], list[list[str]], int] | None:
    for rows in tables:
        for number, header in enumerate(rows[:HEADER_ROWS]):
            names = set(_index(header))
            fits = [f for f in csv_formats() if {_key(name) for name in f["match"]} <= names]
            if fits:
                return max(fits, key=lambda f: len(f["match"])), rows, number
    return None


def _find_header(tables: list[list[list[str]]]) -> tuple[list[list[str]], int] | None:
    """Return the table and row that look most like a header: the most filled cells, and text instead of numbers."""
    best: tuple[int, list[list[str]], int] | None = None
    for rows in tables:
        for number, row in enumerate(rows[:HEADER_ROWS]):
            filled = [cell for cell in row if cell]
            if len(filled) < 3 or any(_date(cell) or re.fullmatch(r"[\d.,+\-\s€]+", cell) for cell in filled):
                continue
            if number + 1 < len(rows) and (best is None or len(filled) > best[0]):
                best = (len(filled), rows, number)
    return (best[1], best[2]) if best else None


def _as_list(value: Any) -> list[str]:
    return [] if value is None else [value] if isinstance(value, str) else list(value)


def _csv_kind(name: str, creditor: str, amount: int) -> str | None:
    if amount >= 0:
        return None
    # Only a direct debit names the creditor who collects it.
    return read_kind(names=[name]) or (DIRECT_DEBIT if creditor else None)


def _read_table(layout: dict[str, Any], rows: list[list[str]], number: int, result: ReadFile) -> None:
    index = _index(rows[number])
    body = [row for row in rows[number + 1 :] if any(row)]

    def cell(row: list[str], names: Any) -> str:
        for name in _as_list(names):
            position = index.get(_key(name))
            if position is not None and position < len(row) and row[position]:
                return row[position]
        return ""

    amounts = [cell(row, layout.get(name)) for row in body for name in ("amount", "debit", "credit")]
    comma = _uses_comma(amounts)
    sign = -1 if layout.get("invert") else 1
    for row in body:
        if any(cell(row, name).casefold() in values for name, values in layout.get("skip", {}).items()) or any(
            cell(row, name).casefold() not in values for name, values in layout.get("only", {}).items()
        ):
            result.pending += 1
            continue
        booked = _date(cell(row, layout["date"]))
        amount = cents(cell(row, layout.get("amount")), comma)
        if amount is None and (layout.get("debit") or layout.get("credit")):
            debit, credit = cents(cell(row, layout.get("debit")), comma), cents(cell(row, layout.get("credit")), comma)
            amount = abs(credit) if credit else -abs(debit) if debit else None
        if booked is None or amount is None:
            result.unreadable += 1
            continue
        amount *= sign
        names = [cell(row, name) for name in _as_list(layout.get("counterparty"))]
        if layout.get("payer"):
            names = [cell(row, layout["payer"] if amount > 0 else layout["payee"])]
        own = _iban(cell(row, layout.get("own_iban")))
        if own:
            result.own_ibans.add(own)
        currency = cell(row, layout.get("currency")).upper()
        result.lines.append(
            Line(
                booking_date=booked,
                value_date=_date(cell(row, layout.get("value_date"))),
                amount_cents=amount,
                currency=currency if re.fullmatch(r"[A-Z]{3}", currency) else "EUR",
                counterparty=_clean(names, 300),
                reference=_clean([cell(row, name) for name in _as_list(layout.get("reference"))], 2000),
                counterparty_iban=_iban(cell(row, layout.get("iban"))),
                payment_kind=_csv_kind(cell(row, layout.get("kind")), cell(row, layout.get("creditor")), amount),
            )
        )


def check_mapping(mapping: Any) -> dict[str, Any]:
    """Return a clean column mapping.

    Raises:
        ImportProblem: When no date or no amount column is named.
    """
    if not isinstance(mapping, dict):
        raise ImportProblem("mapping_incomplete")
    clean: dict[str, Any] = {
        name: str(mapping[name])[:200]
        for name in MAPPING_FIELDS
        if isinstance(mapping.get(name), str) and mapping[name]
    }
    if "date" not in clean or not {"amount", "debit", "credit"} & set(clean):
        raise ImportProblem("mapping_incomplete")
    clean["invert"] = bool(mapping.get("invert"))
    return clean


def _read_csv(text: str, mapping: dict[str, Any] | None) -> ReadFile:
    tables = [rows for rows in (_rows(text, delimiter) for delimiter in ";,\t") if rows]
    header = _find_header(tables)
    if mapping:
        for rows in tables:
            for number, row in enumerate(rows[:HEADER_ROWS]):
                wanted = {_key(str(mapping[name])) for name in MAPPING_FIELDS if mapping.get(name)}
                if wanted <= set(_index(row)):
                    result = ReadFile("csv", "")
                    _read_table(mapping, rows, number, result)
                    return result
    known = _find_known(tables)
    if known:
        layout, rows, number = known
        result = ReadFile("csv", layout["name"])
        # Some exports name the own account in the rows above the header.
        above = (_iban(cell) for row in rows[:number] for cell in row)
        result.own_ibans.update(iban for iban in above if iban)
        _read_table(layout, rows, number, result)
        return result
    if header is None:
        raise ImportProblem("unknown_format")
    rows, number = header
    sample = [row for row in rows[number + 1 :] if any(row)][:3]
    return ReadFile("csv", "", columns=[name for name in rows[number] if name], sample=sample)


# --- CAMT ------------------------------------------------------------------------------------------------------


def _name(element: Any) -> str:
    return str(element.tag).rsplit("}", 1)[-1]


def _child(element: Any, path: str) -> Any:
    """Return the first element below *element* along *path*, whatever the namespace version is."""
    for step in path.split("/"):
        element = next((child for child in element if _name(child) == step), None) if element is not None else None
    return element


def _value(element: Any, *paths: str) -> str | None:
    for path in paths:
        found = _child(element, path)
        if found is not None and (found.text or "").strip():
            return str(found.text).strip()
    return None


def _camt_kind(entry: Any, detail: Any) -> str | None:
    """Return how money left the account, from the ISO code, the bank's own code or the text of the booking."""
    codes = [
        _value(place, f"BkTxCd/{path}")
        for place in (entry, detail)
        for path in ("Domn/Fmly/SubFmlyCd", "Domn/Fmly/Cd", "Prtry/Cd")
    ]
    return read_kind(codes, [_value(entry, "AddtlNtryInf")])


def _camt_line(entry: Any) -> Line | None:
    amount = cents(_value(entry, "Amt"), False)
    direction = _value(entry, "CdtDbtInd")
    value_date = _date(_value(entry, "ValDt/Dt", "ValDt/DtTm"))
    booked = _date(_value(entry, "BookgDt/Dt", "BookgDt/DtTm")) or value_date
    if amount is None or booked is None or direction not in ("CRDT", "DBIT"):
        return None
    details = [d for group in entry if _name(group) == "NtryDtls" for d in group if _name(d) == "TxDtls"]
    # An entry with several payments (a collected transfer) stays one line, as on the account.
    detail = details[0] if len(details) == 1 else None
    counterparty = iban = None
    texts: list[str | None] = []
    if detail is not None:
        side = "Dbtr" if direction == "CRDT" else "Cdtr"
        counterparty = _value(detail, f"RltdPties/{side}/Nm", f"RltdPties/{side}/Pty/Nm")
        iban = _value(detail, f"RltdPties/{side}Acct/Id/IBAN")
        remittance = _child(detail, "RmtInf")
        texts = [part.text for part in (remittance if remittance is not None else []) if _name(part) == "Ustrd"]
        reference = _value(detail, "Refs/EndToEndId")
        if reference and reference.upper() != "NOTPROVIDED":
            texts.append(reference)
    currency = str(_child(entry, "Amt").get("Ccy") or "EUR").upper()[:3]
    return Line(
        booking_date=booked,
        value_date=value_date,
        amount_cents=amount if direction == "CRDT" else -amount,
        currency=currency,
        counterparty=_clean([counterparty], 300),
        reference=_clean(texts, 2000) or _clean([_value(entry, "AddtlNtryInf")], 2000),
        counterparty_iban=_iban(iban),
        payment_kind=_camt_kind(entry, detail) if direction == "DBIT" else None,
    )


def _read_camt(content: bytes) -> ReadFile:
    try:
        root = ElementTree.fromstring(content, forbid_dtd=True)
    except (ElementTree.ParseError, DefusedXmlException, ValueError, LookupError):
        raise ImportProblem("unknown_format") from None
    result = ReadFile("camt", "CAMT")
    statements = [element for element in root.iter() if _name(element) in ("Stmt", "Rpt")]
    if not statements:
        raise ImportProblem("unknown_format")
    for statement in statements:
        own = _iban(_value(statement, "Acct/Id/IBAN"))
        if own:
            result.own_ibans.add(own)
        for entry in statement:
            if _name(entry) != "Ntry":
                continue
            if (_value(entry, "Sts/Cd", "Sts") or "BOOK").upper() != "BOOK":
                result.pending += 1
                continue
            line = _camt_line(entry)
            if line is None:
                result.unreadable += 1
            else:
                result.lines.append(line)
    return result


# --- MT940 -----------------------------------------------------------------------------------------------------


def _read_mt940(text: str) -> ReadFile:
    result = ReadFile("mt940", "MT940")
    try:
        found = read_lines(parse_mt940(text))
    except Exception:  # noqa: BLE001 - the parser raises many kinds of errors on a broken file
        raise ImportProblem("unknown_format") from None
    result.lines, result.unreadable = found.items, found.unreadable
    for account in re.findall(r"^:25:(.+)$", text, re.MULTILINE):
        own = _iban(account.strip()[:34])
        if own:
            result.own_ibans.add(own[:22] if own.startswith("DE") else own)
    return result


def read_file(content: bytes, mapping: dict[str, Any] | None = None) -> ReadFile:
    """Recognise the format of *content* and return its booked lines.

    Args:
        content: The uploaded file.
        mapping: Column mapping of the account for CSV files (see :func:`check_mapping`).

    Raises:
        ImportProblem: When the file is empty, too large or not a format we know.
    """
    if not content.strip():
        raise ImportProblem("empty")
    if len(content) > MAX_BYTES:
        raise ImportProblem("too_large")
    head = content[:4096].lstrip(b"\xef\xbb\xbf \t\r\n")
    if head.startswith(b"%PDF") or head.startswith(b"PK"):
        raise ImportProblem("not_an_export")
    if head.startswith(b"<"):
        result = _read_camt(content)
    else:
        text = _text(content)
        result = _read_mt940(text) if re.search(r"^:20:", text[:4096], re.MULTILINE) else _read_csv(text, mapping)
    if len(result.lines) > MAX_LINES:
        raise ImportProblem("too_large")
    if not result.lines and not result.columns:
        raise ImportProblem("no_lines")
    return result
