"""Guard: the group of people who share documents is always called "Tribe" in user-facing text.

Christian decided (2026-12-19) that the user-facing name is "Tribe". Earlier texts mixed in
"Family & Teams", "family or team", "shared space" and similar labels. This test keeps those
synonyms out of the English and German translations and out of the templates.
"""

import json
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
TRANSLATIONS = ROOT / "frontend" / "translations"
TEMPLATES = ROOT / "frontend" / "templates"

# Labels that name the group concept with another word.  Checked everywhere.
FORBIDDEN_LABELS = [
    re.compile(r"\bFamil(?:y|ie)\s*(?:&|and|und|or|oder|/)\s*(?:Teams?|Tribe)\b", re.IGNORECASE),
    re.compile(r"\b(?:Familien|Family)[- ]?(?:und|and|&)?\s*Team", re.IGNORECASE),
    re.compile(r"\bshared spaces?\b", re.IGNORECASE),
    re.compile(r"\bgemeinsame[nmrs]?\s+Bereich", re.IGNORECASE),
    re.compile(r"\bTeambereich", re.IGNORECASE),
]

# "team" in any form is not a word for a Tribe.  Only these keys may use it, for other meanings.
TEAM = re.compile(r"\bteams?\b|\bTeambereich", re.IGNORECASE)
TEAM_ALLOWED_KEYS = {
    "help.support_description",  # DocuElevate's support team
    "help.support_ticket_desc",
}

# Keys that belong to the Tribe feature must not call it a group, household or space either.
TRIBE_KEY = re.compile(r"(^|\.)(tribes?|tribe_[a-z_]+)(\.|$)")
TRIBE_SYNONYMS = re.compile(r"\b(?:Haushalt|household|Bereiche?|spaces?)\b", re.IGNORECASE)
TRIBE_SYNONYM_ALLOWED_KEYS = {
    "tribes.personal_space",  # the personal (one-person) area, not a group
    "admin.tribes.empty",  # "every account has its own personal space"
}

# Exceptions that are a plan's product name, not the group concept.
LABEL_ALLOWED_KEYS = {
    "admin_users.modal_plan_friends",  # plan "Family & Friends"
}


def _load(locale: str) -> dict[str, str]:
    return json.loads((TRANSLATIONS / f"{locale}.json").read_text(encoding="utf-8"))


@pytest.mark.unit
@pytest.mark.parametrize("locale", ["en", "de"])
def test_translations_call_the_group_tribe(locale: str) -> None:
    problems = []
    for key, value in _load(locale).items():
        if not isinstance(value, str):
            continue
        if key not in LABEL_ALLOWED_KEYS:
            problems += [f"{key}: {value!r}" for pattern in FORBIDDEN_LABELS if pattern.search(value)]
        if key not in TEAM_ALLOWED_KEYS and TEAM.search(value):
            problems.append(f"{key}: {value!r}")
        if TRIBE_KEY.search(key) and key not in TRIBE_SYNONYM_ALLOWED_KEYS and TRIBE_SYNONYMS.search(value):
            problems.append(f"{key}: {value!r}")
    assert not problems, "Use 'Tribe' for the group concept:\n" + "\n".join(sorted(set(problems)))


@pytest.mark.unit
def test_templates_have_no_hardcoded_group_synonyms() -> None:
    problems = []
    for path in TEMPLATES.rglob("*.html"):
        text = path.read_text(encoding="utf-8")
        # Only look at visible text, not at class names such as "space-y-4".
        visible = re.sub(r"<[^>]*>|\{[{%#].*?[%}#]\}", " ", text, flags=re.DOTALL)
        for pattern in [*FORBIDDEN_LABELS, TEAM]:
            for match in pattern.finditer(visible):
                problems.append(f"{path.relative_to(ROOT)}: {match.group(0)!r}")
    assert not problems, "Use 'Tribe' for the group concept:\n" + "\n".join(sorted(set(problems)))


@pytest.mark.unit
def test_account_menu_entry_is_tribe() -> None:
    for locale in ("en", "de"):
        data = _load(locale)
        assert data["account.nav.tribes"] == "Tribe"
        assert data["nav.tribes"] == "Tribe"
        assert data["setup_hub.nav.tribes"] == "Tribe"
        assert "account.nav.teams" not in data
