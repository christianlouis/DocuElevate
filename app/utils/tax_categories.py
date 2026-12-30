"""Tax categories (#1529).

The stable keys are stored in the database.  Labels are translated under ``tax.category.<key>``.  The first set is
the German private income tax return; another country is added as another registry entry, not as a code change.
"""

from __future__ import annotations

COUNTRY_DE = "de"

CATEGORIES: dict[str, tuple[str, ...]] = {
    COUNTRY_DE: (
        "wage_statement",  # Lohnsteuerbescheinigung
        "work_expenses",  # Werbungskosten
        "donations",  # Spenden
        "health",  # Krankheitskosten
        "insurance_pension",  # Vorsorgeaufwendungen
        "household_services",  # haushaltsnahe Dienstleistungen, Handwerker
        "childcare",  # Kinderbetreuung
        "capital_income",  # Kapitalerträge, Steuerbescheinigung der Bank
        "rental",  # Vermietung
        "tax_office",  # Bescheide, Vorauszahlungen
        "other",
        "business_expense",  # Betriebsausgaben (#1581)
        "travel",  # Reisekosten, with travel_kind (#1581)
        "business_income",  # Betriebseinnahmen: invoices the person wrote
    )
}

# What an expense is for (#1581).  ``None`` means not said.
PURPOSES = ("private", "employee", "business", "rental")
# What a category is for when nothing else is said.  Travel, tax office and "other" can be several things.
_DEFAULT_PURPOSES = {
    "business_expense": "business",
    "business_income": "business",
    "wage_statement": "employee",
    "work_expenses": "employee",
    "rental": "rental",
    "donations": "private",
    "health": "private",
    "household_services": "private",
    "childcare": "private",
    "capital_income": "private",
    "insurance_pension": "private",
}
# Kinds of travel expense for the category ``travel``.
TRAVEL_KINDS = ("lodging", "transport", "meals_allowance")
# Older or looser answers of a model are mapped to the stable keys.
ALIASES = {"craftsman": "household_services", "handwerker": "household_services"}

# Documents whose type alone settles the category.  The year must still come from the document.
CERTAIN_MARKERS: tuple[tuple[str, str], ...] = (
    ("lohnsteuerbescheinigung", "wage_statement"),
    ("zuwendungsbestätigung", "donations"),
    ("zuwendungsbestaetigung", "donations"),
    ("spendenbescheinigung", "donations"),
    ("steuerbescheinigung", "capital_income"),
    ("jahressteuerbescheinigung", "capital_income"),
)

MIN_YEAR = 1990
MAX_YEAR = 2100


def categories(country: str = COUNTRY_DE) -> tuple[str, ...]:
    """Return the category keys of a country."""
    return CATEGORIES.get(country, CATEGORIES[COUNTRY_DE])


def normalize_category(value: object, country: str = COUNTRY_DE) -> str | None:
    """Return the stable key for a model or user value, or ``None`` when it is unknown."""
    if not isinstance(value, str):
        return None
    key = ALIASES.get(value.strip().lower(), value.strip().lower())
    return key if key in categories(country) else None


def default_purpose(category: str) -> str | None:
    """Return what a category is usually for, or ``None`` when it does not say."""
    return _DEFAULT_PURPOSES.get(category)


def certain_category(*texts: object) -> str | None:
    """Return a category when the document type or title names it unmistakably."""
    haystack = " ".join(str(t).lower() for t in texts if t)
    for marker, category in CERTAIN_MARKERS:
        if marker in haystack:
            return category
    return None


# Folder names in the export ZIP (German private return).
FOLDER_NAMES_DE = {
    "wage_statement": "Lohnsteuerbescheinigung",
    "work_expenses": "Werbungskosten",
    "donations": "Spenden",
    "health": "Krankheitskosten",
    "insurance_pension": "Vorsorgeaufwendungen",
    "household_services": "Haushaltsnahe_Dienstleistungen",
    "childcare": "Kinderbetreuung",
    "capital_income": "Kapitalerträge",
    "rental": "Vermietung",
    "tax_office": "Finanzamt",
    "other": "Sonstiges",
    "business_expense": "Betriebsausgaben",
    "travel": "Reisekosten",
    "business_income": "Betriebseinnahmen",
}

PURPOSE_NAMES_DE = {"private": "privat", "employee": "Arbeitnehmer", "business": "Gewerbe", "rental": "Vermietung"}


def share_of(amount_cents: int | None, share_percent: int | None) -> int | None:
    """The part of an amount that counts: amount × share, rounded half up to whole cents."""
    if amount_cents is None:
        return None
    share = 100 if share_percent is None else max(0, min(100, int(share_percent)))
    return (int(amount_cents) * share + 50) // 100
