"""Regression test: the German UI addresses the user informally ("du"), never formally ("Sie").

The product decision (issue #1414) is that every German string uses "du/dein/dir". The formal pronouns
are always capitalised in German ("Sie", "Ihnen", "Ihr", "Ihre", ...), while "sie" (she/they) and
"ihr/ihre" (her/their) are lower-case inside a sentence. A capitalised form is therefore formal address,
except at the start of a sentence, where "Sie ..." can also mean "they" and "Ihre ..." can mean "their".

To catch sentence-initial formal address as well ("Sie können ...", "Ihr Konto ..."), this test flags the
capitalised forms everywhere and keeps a small allowlist of reviewed phrases in which the word means "they".
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

DE_JSON = Path(__file__).resolve().parent.parent / "frontend" / "translations" / "de.json"

FORMAL_ADDRESS = re.compile(r"\b(Sie|Ihnen|Ihr|Ihre|Ihren|Ihrem|Ihrer|Ihres)\b")

# Reviewed phrases in which a capitalised, sentence-initial pronoun does NOT address the user.
# Key -> the exact phrases that are allowed in that value. Anything else in the value is still checked.
# When you add an entry, say in the comment what the pronoun refers to.
ALLOWED_PHRASES: dict[str, tuple[str, ...]] = {
    # "Sie" = the cookies ("They are widely used ...").
    "cookie_policy.s1_p1": ("Sie werden häufig verwendet",),
    # "Sie" = the privacy rules ("They never change owner, pipeline, ...").
    "privacy_rules.boundary_body": ("Sie ändern niemals",),
    # "Sie" = the destructive actions ("They cannot be undone.").
    "system_reset.danger_desc": ("Sie können nicht rückgängig gemacht werden",),
}


def find_formal_address(key: str, value: str) -> list[str]:
    """Return the formal pronouns found in ``value``, ignoring the reviewed phrases for ``key``."""
    for phrase in ALLOWED_PHRASES.get(key, ()):
        value = value.replace(phrase, "")
    return FORMAL_ADDRESS.findall(value)


def _load_german() -> dict[str, str]:
    """Load the German translation file."""
    return json.loads(DE_JSON.read_text(encoding="utf-8"))


@pytest.mark.unit
def test_german_translations_use_informal_address() -> None:
    """No German string may address the user with "Sie", "Ihnen" or "Ihr/Ihre/...". Use "du/dir/dein"."""
    offenders = {
        key: value
        for key, value in _load_german().items()
        if isinstance(value, str) and find_formal_address(key, value)
    }
    report = "\n".join(f"  {key}: {value}" for key, value in offenders.items())
    assert not offenders, (
        f"{len(offenders)} German string(s) use formal address. Rewrite them with du/dir/dein, or, if the "
        f"pronoun means 'they/their', add the phrase to ALLOWED_PHRASES with a comment:\n{report}"
    )


@pytest.mark.unit
def test_allowed_phrases_are_still_present() -> None:
    """Every allowlisted phrase must still occur, so that stale entries do not hide new formal strings."""
    german = _load_german()
    stale = [
        f"{key}: {phrase}"
        for key, phrases in ALLOWED_PHRASES.items()
        for phrase in phrases
        if phrase not in german.get(key, "")
    ]
    assert not stale, f"Remove stale ALLOWED_PHRASES entries: {stale}"


@pytest.mark.unit
@pytest.mark.parametrize(
    "value",
    [
        "Bitte geben Sie eine URL ein",
        "Sind Sie sicher?",
        "Wir haben Ihnen eine E-Mail gesendet.",
        "Fügen Sie Ihre erste Integration hinzu",
        "Ihr Konto wurde erstellt.",
        "Fertig. Sie können sich jetzt anmelden.",
    ],
)
def test_detector_finds_formal_address(value: str) -> None:
    """The detector recognises formal address in the middle and at the start of a sentence."""
    assert find_formal_address("some.key", value)


@pytest.mark.unit
@pytest.mark.parametrize(
    "value",
    [
        "Bitte gib eine URL ein",
        "Bist du sicher?",
        "Füge deine erste Integration hinzu",
        "Dateien werden verarbeitet, sobald sie eingehen.",
        "Einwohner können die Löschung ihrer Daten beantragen.",
        "Ihrerseits",
    ],
)
def test_detector_ignores_informal_and_third_person(value: str) -> None:
    """Informal address and lower-case third-person pronouns are not flagged."""
    assert not find_formal_address("some.key", value)


@pytest.mark.unit
def test_detector_honours_allowed_phrase_only_for_its_key() -> None:
    """An allowlisted phrase is ignored for its own key only, and the rest of the value is still checked."""
    key = "cookie_policy.s1_p1"
    phrase = ALLOWED_PHRASES[key][0]
    assert not find_formal_address(key, f"Cookies sind Textdateien. {phrase}.")
    assert find_formal_address(key, f"{phrase}, wenn Sie eine Website besuchen.")
    assert find_formal_address("other.key", f"{phrase}.")
