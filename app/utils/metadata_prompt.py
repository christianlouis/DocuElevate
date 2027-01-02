"""Shared metadata-extraction prompt, response parsing and output clean-up.

The Celery task (`app.tasks.extract_metadata_with_gpt`), the "test extraction" API endpoint and the
extraction evaluation harness (`app.utils.extraction_evaluation`) all use these helpers, so an evaluation
run measures exactly the prompt that production sends.
"""

from __future__ import annotations

import datetime as dt
import json
import re
from typing import Any

from app.utils.postage import apply_postage

METADATA_SYSTEM_PROMPT = "You are an intelligent document classifier."

#: Replaces the sentence on relative deadlines when the program counts them itself (#1942, app.utils.deadline_rules).
RELATIVE_DEADLINE = (
    'Resolve a relative deadline (for example "within one month of notification") from the document date and give it a '
    "lower confidence. "
)
DEADLINE_RULE = (
    "Resolve a relative date from the document date and give it a lower confidence. Exception: a deadline that starts "
    "with the delivery, receipt or notification of the letter and whose last day is not printed. Never calculate that "
    'one: keep the entry with "due_date" null, quote the sentence in "evidence" and add "rule": {"period": integer, '
    '"unit": "day", "week", "month" or "year"}. '
)


def deadline_sentence(by_rule: bool | None = None) -> str:
    """Return how the AI handles relative deadlines; by default as the operator set it."""
    from app.config import settings

    return DEADLINE_RULE if (settings.deadline_rules_enabled if by_rule is None else by_rule) else RELATIVE_DEADLINE


# Shared by the metadata prompt and the classification of existing documents (#1577).
PROTECTION_LEVEL_RULE = (
    'How sensitive the document is for the person it concerns. One of: "A" (published anyway), "B" (everyday: '
    'advertising, tickets, ordinary invoices and contracts), "C" (income, taxes, official notices, health insurer '
    'letters without a diagnosis), "D1" (usual medical letters, findings and prescriptions, bank and securities '
    'statements, loans, credit reports, social benefits, criminal matters), "D2" (psychotherapy and psychiatry, '
    "addiction, HIV and other stigmatised infections, genetics, sexual and reproductive health, debt collection, "
    "seizure, insolvency, full card data with PIN or security code). Judge by what the document is about, not by "
    "words in the small print."
)

# How often the AI provider is asked for metadata when its answer holds no
# parseable JSON object. The second request repeats the conversation and asks
# for the JSON object only.
AI_JSON_MAX_ATTEMPTS = 2
AI_JSON_REPAIR_PROMPT = (
    "Your previous answer was not a valid JSON object. Return the same metadata again "
    "as one valid JSON object only, with no Markdown and no commentary."
)

# A date-shaped prefix at the start of a suggested filename, such as "2026-11-03_", "0000-00-00_" or the
# literal template "YYYY-MM-DD_". The separator after the date is optional so that a bare date also matches.
_LEADING_DATE_RE = re.compile(
    r"^(?P<year>[0-9Xx]{4}|YYYY)-(?P<month>[0-9Xx]{2}|MM)-(?P<day>[0-9Xx]{2}|DD)(?P<sep>[_\-. ]+|$)"
)
_LOOSE_DATE_RE = re.compile(r"^(?P<year>\d{4})(?P<mark>[_.])(?P<month>\d{2})(?P=mark)(?P<day>\d{2})(?:[_\-. ]+|$)")
# Years before this are treated as placeholders (e.g. "0000" or "0001"), not as real document dates.
_MIN_PLAUSIBLE_YEAR = 1900
_MONTHS_DE = (
    "Januar", "Februar", "März", "April", "Mai", "Juni", "Juli", "August", "September", "Oktober", "November", "Dezember"
)  # fmt: skip
_MONTHS_EN = (
    "January", "February", "March", "April", "May", "June", "July", "August", "September", "October", "November", "December"
)  # fmt: skip


def build_metadata_prompt(
    text: str,
    topics: list[str] | None = None,
    filing: Any = None,
    corrections: str = "",
    known_names_section: str = "",
    business_section: str = "",
    deadline_rules: bool | None = None,
) -> str:
    """Return the user prompt that asks the AI provider for document metadata as JSON.

    With *topics* (#1609) the model also picks one topic folder from that list. With *filing* (a
    :class:`app.utils.default_tree.FilingConfig` that is enabled, #1617) it also places the document in the
    recommended structure. *business_section* is the rule for self-employed people
    (:mod:`app.utils.business_receipts`), empty for everybody else. *deadline_rules* replaces
    ``DEADLINE_RULES_ENABLED``, for the evaluation.
    """
    from app.utils.default_tree import prompt_rule as filing_rule
    from app.utils.topic_folders import prompt_rule

    return (
        "You are a specialized document analyzer trained to extract structured metadata from documents.\n"
        "Your task is to analyze the given text and return a well-structured JSON object.\n\n"
        "Extract and return the following fields:\n"
        "1. **filename**: Machine-readable filename "
        "(YYYY-MM-DD_DescriptiveTitle, use only letters, numbers, periods, and underscores). "
        "If the document contains no date, use DescriptiveTitle alone without any date prefix.\n"
        '2. **empfaenger**: The recipient, or "Unknown" if not found.\n'
        '3. **absender**: The sender, or "Unknown" if not found.\n'
        "4. **correspondent**: The entity or company that issued the document "
        '(shortest possible name, e.g., "Amazon" instead of "Amazon EU SARL, German branch").\n'
        "5. **kommunikationsart**: One of [Behoerdlicher_Brief, Rechnung, Kontoauszug, Vertrag, "
        "Quittung, Privater_Brief, Einladung, Gewerbliche_Korrespondenz, Newsletter, Werbung, Sonstiges].\n"
        "6. **kommunikationskategorie**: One of [Amtliche_Postbehoerdliche_Dokumente, "
        "Finanz_und_Vertragsdokumente, Geschaeftliche_Kommunikation, "
        "Private_Korrespondenz, Sonstige_Informationen].\n"
        "7. **document_type**: Precise classification (e.g., Invoice, Contract, Information, Unknown).\n"
        "8. **tags**: A list of up to 4 relevant thematic keywords.\n"
        '9. **language**: Detected document language (ISO 639-1 code, e.g., "de" or "en").\n'
        "10. **title**: A human-readable title summarizing the document content.\n"
        "11. **confidence_score**: A numeric value (0-100) indicating the confidence level "
        "of the extracted metadata.\n"
        "12. **reference_number**: Extracted invoice/order/reference number if available.\n"
        "13. **monetary_amounts**: A list of key monetary values detected in the document.\n"
        "14. **facts**: A list of things the reader must do or know by a date. Each entry is an object with "
        '"kind" (one of payment_due, deadline, appointment, contract_end, cancel_by, price_change), '
        '"due_date" (YYYY-MM-DD, may be null only for payment_due without a date), '
        '"amount_cents" (integer, for payments and prices) with "currency" (ISO 4217), '
        '"payee", "iban", "payment_reference", "label" (one short line in the document\'s language), '
        '"evidence" (the sentence from the document, max 300 characters) and "confidence" (0-100). '
        "An empty list is the normal case.\n"
        '15. **tax**: Whether the document belongs in an income tax return: an object with "relevant" '
        '(true or false), "year" (the year the cost or income belongs to), "category" (one of wage_statement, '
        "work_expenses, donations, health, insurance_pension, household_services, childcare, capital_income, "
        "rental, tax_office, business_expense (a cost of the person's own business), "
        "business_income (an invoice the person wrote to a customer), travel (hotel, tickets or "
        'other costs of a business or work trip), other), "amount_cents" (integer, optional), "note" (one short '
        "line, optional) and "
        '"confidence" (0-100).\n'
        "16. **summary**: Two to three plain sentences in the document's language that say what this document is "
        "and what it is about, for a reader who has not opened it. No addresses, account numbers or other "
        "personal identifiers.\n"
        f"{prompt_rule(topics or [])}"
        f"{filing_rule(filing) if filing is not None else ''}"
        f"19. **protection_level**: {PROTECTION_LEVEL_RULE}\n\n"
        "### Important Rules:\n"
        "- **OCR Correction**: Assume the text has been corrected for OCR errors.\n"
        "- **Tagging**: Max 4 tags, avoiding generic or overly specific terms.\n"
        "- **Title**: Concise, no addresses, and contains key identifying features.\n"
        "- **Kommunikationsart**: Decide by who wrote to whom, not by the topic. If one of the specific types names "
        "the document, use it. Otherwise a letter or message from a public authority or public body is "
        "Behoerdlicher_Brief, one from any other organisation (company, association or institution) to a customer, "
        "member or other person is Gewerbliche_Korrespondenz, and one from a private person is Privater_Brief. "
        "Einladung is only for a document whose main purpose is to invite somebody to an event, such as a "
        "celebration or a meeting. A letter that sets or confirms a date keeps the type of its sender. "
        "Sonstiges is only for documents that are not a message from a sender to a recipient and match no other "
        "type. An unusual topic is no reason for Sonstiges.\n"
        "- **Date Selection**: Prefer an explicit document-level date in the header "
        "(such as report date, invoice date, or letter date) over line-item, due, completion, "
        "or historical dates. Infer ambiguous numeric date order from unambiguous dates elsewhere "
        "in the same document.\n"
        "- **Missing Date**: Never invent a date, never use today's date or a default date such as the first "
        "of a month, and never use placeholders such as 0000-00-00 or YYYY-MM-DD. If the text does not "
        "state a date with a year, leave the date out of the filename.\n"
        "- **Short Years**: A numeric date with a two-digit year, such as 15.12.25, states a year: German dates are "
        "day.month.year, so this is 2025-12-15.\n"
        "- **Postage**: On an envelope or postage label the date and price next to the stamp (for example "
        '"IM 15.12.25 3,45") are the document date and a monetary amount in EUR. Postage is already paid and is never '
        "a payment_due. The postal company that carried the letter is neither absender nor correspondent; the return "
        "address is.\n"
        "- **Document Parties**: Extract sender and recipient only from document-level authorship or "
        "addressing. Do not use a report title, scope, or arbitrary person from a table as a party.\n"
        "- **Facts**: Only include facts the text states. Write dates as YYYY-MM-DD. "
        f"{deadline_sentence(deadline_rules)}"
        "Never invent a date or an IBAN. Advertising and newsletters have no facts.\n"
        "- **Tax**: The year is the year the cost or income belongs to (usually the invoice or statement year), "
        'never the scan date. When unsure, answer {"relevant": false}. Advertising and newsletters are never '
        "tax relevant. This is a hint for the reader, not tax advice.\n"
        f"{business_section}"
        "- **Output Language**: Maintain the document's original language.\n"
        f"{corrections}{known_names_section}\n"
        f"Extracted text:\n{text}\n\n"
        "Return only valid JSON with no additional commentary.\n"
    )


def build_metadata_messages(
    text: str,
    topics: list[str] | None = None,
    filing: Any = None,
    corrections: str = "",
    known_names_section: str = "",
    business_section: str = "",
    deadline_rules: bool | None = None,
) -> list[dict[str, str]]:
    """Build the extraction messages with optional corrections and existing names for this document."""
    return [
        {"role": "system", "content": METADATA_SYSTEM_PROMPT},
        {
            "role": "user",
            "content": build_metadata_prompt(
                text, topics, filing, corrections, known_names_section, business_section, deadline_rules
            ),
        },
    ]


def extract_json_from_text(text: str) -> str | None:
    """Return the JSON object text from an AI answer.

    Looks for a JSON block inside triple backticks first, then falls back to the text from the first
    ``{`` to the last ``}``.
    """
    pattern = r"```(?:json)?\s*(\{.*?\})\s*```"
    match = re.search(pattern, text, re.DOTALL)
    if match:
        return match.group(1)
    start = text.find("{")
    end = text.rfind("}")
    if start != -1 and end != -1 and end > start:
        return text[start : end + 1]
    return None


def parse_metadata_json(content: str | None) -> dict | None:
    """Return the metadata object from an AI response, or None when it holds no valid JSON object."""
    if not content:
        return None
    json_text = extract_json_from_text(content)
    if not json_text:
        return None
    try:
        parsed = json.loads(json_text)
    except json.JSONDecodeError:
        return None
    return parsed if isinstance(parsed, dict) else None


def _valid_date(year: str, month: str, day: str) -> dt.date | None:
    """Return the calendar date for the parts, or None for placeholders and impossible dates."""
    if not (year.isdigit() and month.isdigit() and day.isdigit()):
        return None
    try:
        value = dt.date(int(year), int(month), int(day))
    except ValueError:
        return None
    return value if value.year >= _MIN_PLAUSIBLE_YEAR else None


def filename_date(filename: str | None) -> str | None:
    """Return the ISO date at the start of a suggested filename, or None when it has no real date."""
    if not filename:
        return None
    match = _LEADING_DATE_RE.match(filename.strip())
    if not match:
        return None
    value = _valid_date(match["year"], match["month"], match["day"])
    return value.isoformat() if value else None


def has_placeholder_date(filename: str | None) -> bool:
    """Return True when a suggested filename starts with a date-shaped prefix that is not a real date."""
    if not filename:
        return False
    match = _LEADING_DATE_RE.match(filename.strip())
    return bool(match) and filename_date(filename) is None


def strip_placeholder_date(filename: str) -> str:
    """Remove a placeholder or impossible date prefix (e.g. ``0000-00-00_``) from a suggested filename.

    A filename with a real date, or with no date prefix, is returned unchanged.
    """
    stripped = filename.strip()
    match = _LEADING_DATE_RE.match(stripped)
    if match is None or filename_date(stripped) is not None:
        return filename
    return stripped[match.end() :].lstrip("_-. ")


def hyphenate_date(filename: str) -> str:
    """Write a date prefix with the hyphens the rest of the app expects: ``2026_10_20_Bill`` → ``2026-10-20_Bill``.

    Some models write the date with underscores or dots. Without this, the document counts as undated.
    """
    match = _LOOSE_DATE_RE.match(filename.strip())
    if match is None or _valid_date(match["year"], match["month"], match["day"]) is None:
        return filename
    rest = filename.strip()[match.end() :]
    return f"{match['year']}-{match['month']}-{match['day']}" + (f"_{rest}" if rest else "")


def date_supported_by_text(iso_date: str, text: str) -> bool:
    """Return True when the year of ``iso_date`` (``YYYY-MM-DD``) is evidenced in the document text.

    The year counts as evidenced when it appears as a four-digit number, or as the two-digit year of a numeric
    date such as ``31.10.15``, ``31-10-15`` or ``15-10-31``. The year comes first only with hyphens: ``15.11.25`` is a
    day in 2025, not in 2015. Models without a real date in the text tend to
    write a default instead (seen in production: thousands of documents dated 2023-10-01, the training cut-off
    of the model that wrote them), and such a date has no year anywhere in the text.
    """
    year = iso_date[:4]
    if re.search(rf"(?<!\d){year}(?!\d)", text):
        return True
    yy = re.escape(year[2:])
    numeric_date = rf"(?<!\d)\d{{1,2}}[./-]\d{{1,2}}[./-]{yy}(?!\d)|(?<!\d){yy}-\d{{1,2}}-\d{{1,2}}(?!\d)"
    return re.search(numeric_date, text) is not None


def contains_date(iso_date: str, text: str) -> bool:
    """Return True when *text* holds this very day, in digits or with a German or English month name."""
    day = dt.date.fromisoformat(iso_date)
    year = rf"(?:{day.year}|{day.year % 100:02d})"
    d, m = rf"0?{day.day}", rf"0?{day.month}"
    names = "|".join({_MONTHS_DE[day.month - 1], _MONTHS_EN[day.month - 1], _MONTHS_EN[day.month - 1][:3]})
    patterns = (
        rf"{day.year}[-./_: ]?{day.month:02d}[-./_: ]?{day.day:02d}",
        rf"{d}[-./_]\s?{m}[-./_]\s?{year}",
        rf"{m}/{d}/{year}",
        rf"{d}\.?(?:st|nd|rd|th)?\s+(?:{names})\.?,?\s+{day.year}",
        rf"(?:{names})\.?\s+{d}(?:st|nd|rd|th)?,?\s+{day.year}",
    )
    return re.search(rf"(?<!\d)(?:{'|'.join(patterns)})(?!\d)", text, re.IGNORECASE) is not None


def in_far_future(iso_date: str) -> bool:
    """Return True for a year after the next one: an expiry date or a misread year, not the date of a document."""
    return int(iso_date[:4]) > dt.date.today().year + 1


def strip_date(filename: str) -> str:
    """Remove the date prefix from a suggested filename."""
    stripped = filename.strip()
    match = _LEADING_DATE_RE.match(stripped)
    return stripped[match.end() :].lstrip("_-. ") if match else filename


def strip_unsupported_date(filename: str, text: str) -> str:
    """Remove a real-looking date prefix whose year does not occur in the document text.

    A filename without a date prefix, or with a date the text supports, is returned unchanged.
    """
    stripped = filename.strip()
    iso_date = filename_date(stripped)
    if iso_date is None or date_supported_by_text(iso_date, text):
        return filename
    return strip_date(stripped)


def normalize_metadata(metadata: dict[str, Any], text: str | None = None) -> dict[str, Any]:
    """Clean known model quirks from extracted metadata in place and return it.

    * A date written with underscores or dots gets hyphens.
    * Placeholder or impossible dates such as ``0000-00-00`` are removed from the suggested filename.
    * When the document ``text`` is given, a date whose year the text does not contain is removed too,
      because the model invented it.
    * A date after the next year is removed: it is an expiry date or a misread year.
    * A postage label gets the date and the price of its stamp (:func:`app.utils.postage.apply_postage`).

    A document without a trustworthy date is then filed under its title alone instead of under a fake date.
    """
    suggested = metadata.get("filename")
    if isinstance(suggested, str) and suggested:
        cleaned = strip_placeholder_date(hyphenate_date(suggested))
        if text and text.strip():
            cleaned = strip_unsupported_date(cleaned, text)
        iso_date = filename_date(cleaned)
        if iso_date and in_far_future(iso_date):
            cleaned = strip_date(cleaned)
        metadata["filename"] = cleaned
    apply_postage(metadata, text)
    return metadata
