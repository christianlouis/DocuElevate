"""Recommended filing structure and the {Standardablage} placeholder (#1617). Invented letters only."""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from fastapi.testclient import TestClient

from app.models import DocumentReviewItem, FileRecord, Tribe, TribeMembership, TribeSettings, UserProfile
from app.utils import default_tree as dt
from app.utils.folder_template import resolve_folder_template, validate_folder_template
from app.utils.metadata_prompt import build_metadata_prompt

FULL = dt.FilingConfig(
    enabled=True,
    has_business=True,
    properties=[{"name": "Gartenweg", "address": "Gartenweg 5, 12345 Musterstadt", "kind": "rental"}],
)

# (letter, the model's answer, file name the model suggested, expected folder)
LETTERS = [
    (
        "Haftpflicht-Police",
        {"sphere": "private", "file_kind": "permanent", "area": "insurance"},
        "2026-02-01_Police",
        "Privat/Dauerakte/Versicherungen",
    ),
    (
        "Handyvertrag",
        {"sphere": "private", "file_kind": "permanent", "area": "contracts"},
        "2025-07-15_Vertrag",
        "Privat/Dauerakte/Verträge und Abos",
    ),
    (
        "Geburtsurkunde",
        {"sphere": "private", "file_kind": "permanent", "area": "ids"},
        "1990-05-05_Urkunde",
        "Privat/Dauerakte/Ausweise und Urkunden",
    ),
    (
        "Depot-Eröffnung",
        {"sphere": "private", "file_kind": "permanent", "area": "banking"},
        "2024-01-10_Depot",
        "Privat/Dauerakte/Bank und Geldanlage",
    ),
    (
        "Arbeitsvertrag",
        {"sphere": "private", "file_kind": "permanent", "area": "work"},
        "2020-04-01_Arbeitsvertrag",
        "Privat/Dauerakte/Arbeit und Rente",
    ),
    (
        "Fahrzeugschein",
        {"sphere": "private", "file_kind": "permanent", "area": "vehicles"},
        "2022-09-09_Zulassung",
        "Privat/Dauerakte/Fahrzeuge",
    ),
    (
        "Steuerbescheid",
        {"sphere": "private", "file_kind": "year", "area": "tax"},
        "2026-08-20_Bescheid",
        "Privat/2026/Steuer",
    ),
    (
        "Handwerkerrechnung privat",
        {"sphere": "private", "file_kind": "year", "area": "receipts"},
        "2026-03-03_Rechnung",
        "Privat/2026/Rechnungen und Belege",
    ),
    (
        "Kontoauszug privat",
        {"sphere": "private", "file_kind": "year", "area": "bank"},
        "2026-04-30_Kontoauszug",
        "Privat/2026/Bank",
    ),
    (
        "Arztrechnung",
        {"sphere": "private", "file_kind": "year", "area": "health"},
        "2026-05-12_Arzt",
        "Privat/2026/Gesundheit",
    ),
    (
        "Ausgangsrechnung",
        {"sphere": "business", "file_kind": "year", "area": "invoices_out"},
        "2026-06-01_RE_0042",
        "Geschäftlich/2026/Ausgangsrechnungen",
    ),
    (
        "Eingangsrechnung Hosting",
        {"sphere": "business", "file_kind": "year", "area": "invoices_in"},
        "2026-06-02_Hosting",
        "Geschäftlich/2026/Eingangsrechnungen",
    ),
    (
        "Geschäftskonto März",
        {"sphere": "business", "file_kind": "year", "area": "bank"},
        "2026-03-31_Kontoauszug",
        "Geschäftlich/2026/Bank/03",
    ),
    (
        "Tankquittung",
        {"sphere": "business", "file_kind": "year", "area": "cash"},
        "2026-02-14_Quittung",
        "Geschäftlich/2026/Kasse und Quittungen",
    ),
    (
        "USt-Vorauszahlung",
        {"sphere": "business", "file_kind": "year", "area": "tax_office"},
        "2026-04-10_Finanzamt",
        "Geschäftlich/2026/Finanzamt",
    ),
    (
        "Kundenvertrag",
        {"sphere": "business", "file_kind": "permanent", "area": "contracts"},
        "2025-11-11_Rahmenvertrag",
        "Geschäftlich/Dauerakte/Verträge und Kunden",
    ),
    (
        "Hausgeldabrechnung",
        {"sphere": "property", "property": "gartenweg", "file_kind": "year", "area": "service_charges"},
        "2026-05-20_Hausgeld",
        "Immobilie Gartenweg/2026/Hausgeld und Nebenkosten",
    ),
    (
        "Kaufvertrag Wohnung",
        {"sphere": "property", "property": "Gartenweg", "file_kind": "permanent", "area": "purchase"},
        "2019-10-01_Kaufvertrag",
        "Immobilie Gartenweg/Dauerakte/Kauf und Grundbuch",
    ),
    (
        "Grundsteuerbescheid",
        {"sphere": "property", "property": "Gartenweg", "file_kind": "year", "area": "property_tax"},
        "2026-01-15_Grundsteuer",
        "Immobilie Gartenweg/2026/Grundsteuer und Abgaben",
    ),
    (
        "Werbung, unklare Antwort",
        {"sphere": "elsewhere", "file_kind": "forever", "area": "junk"},
        "2026-07-07_Werbung",
        "Privat/2026/Sonstiges",
    ),
]


@pytest.mark.unit
@pytest.mark.parametrize(("letter", "answer", "filename", "expected"), LETTERS, ids=[row[0] for row in LETTERS])
def test_twenty_letters_land_in_the_expected_folder(letter, answer, filename, expected) -> None:
    metadata = {"filename": filename, "ablage": dict(answer)}
    dt.normalize(metadata, FULL)
    assert dt.path_for(metadata, "de") == expected
    assert not dt.needs_date_review(metadata)


@pytest.mark.unit
def test_english_folder_names() -> None:
    metadata = {
        "filename": "2026-03-31_Statement",
        "ablage": {"sphere": "business", "file_kind": "year", "area": "bank"},
    }
    dt.normalize(metadata, FULL)
    assert dt.path_for(metadata, "en") == "Business/2026/Bank/03"


@pytest.mark.unit
class TestConstraints:
    def test_business_needs_a_business(self) -> None:
        metadata = {"filename": "2026-01-01_X", "ablage": {"sphere": "business", "file_kind": "year", "area": "cash"}}
        dt.normalize(metadata, dt.FilingConfig(enabled=True))
        assert metadata["ablage"]["sphere"] == "private"
        assert dt.path_for(metadata, "de") == "Privat/2026/Sonstiges"

    def test_unknown_property_is_private(self) -> None:
        answer = {"sphere": "property", "property": "Elsewhere", "file_kind": "year", "area": "tenants"}
        metadata = {"filename": "2026-01-01_X", "ablage": answer}
        dt.normalize(metadata, FULL)
        assert metadata["ablage"] == {"sphere": "private", "file_kind": "year", "area": "other"}

    def test_property_name_cannot_escape(self) -> None:
        config = dt.FilingConfig(enabled=True, properties=[{"name": "../etc", "address": "x"}])
        assert config.property_names() == []

    def test_structure_off_drops_the_field(self) -> None:
        metadata = {"ablage": {"sphere": "private"}}
        dt.normalize(metadata, dt.FilingConfig())
        assert "ablage" not in metadata
        assert dt.path_for(metadata, "de") is None

    @pytest.mark.parametrize("value", ["Simple", "recommended", None, ""])
    def test_clean_structure_accepts(self, value) -> None:
        assert dt.clean_structure(value) in ("simple", "recommended", None)

    def test_clean_structure_refuses(self) -> None:
        with pytest.raises(ValueError):
            dt.clean_structure("chaos")


@pytest.mark.unit
class TestPrompt:
    def test_off_keeps_todays_prompt(self) -> None:
        assert build_metadata_prompt("text", [], dt.FilingConfig()) == build_metadata_prompt("text")
        assert "ablage" not in build_metadata_prompt("text")

    def test_on_lists_spheres_areas_and_properties(self) -> None:
        prompt = build_metadata_prompt("text", [], FULL)
        assert "**ablage**" in prompt
        assert '"invoices_in"' in prompt and '"service_charges"' in prompt
        assert '"Gartenweg" (Gartenweg 5, 12345 Musterstadt)' in prompt

    def test_without_business_no_business_branch(self) -> None:
        prompt = dt.prompt_rule(dt.FilingConfig(enabled=True))
        assert "business/" not in prompt and "property/" not in prompt


@pytest.mark.unit
class TestDates:
    def test_year_file_without_date_goes_to_review_not_a_year(self) -> None:
        metadata = {
            "filename": "Rechnung_Handwerker",
            "ablage": {"sphere": "private", "file_kind": "year", "area": "receipts"},
        }
        dt.normalize(metadata, FULL)
        assert dt.needs_date_review(metadata)
        assert dt.path_for(metadata, "de") == "Privat/Ohne Jahr"

    def test_placeholder_date_counts_as_no_date(self) -> None:
        metadata = {"filename": "0000-00-00_Brief", "ablage": {"sphere": "private", "file_kind": "year", "area": "tax"}}
        assert dt.needs_date_review(metadata)

    def test_permanent_file_needs_no_date(self) -> None:
        metadata = {
            "filename": "Police",
            "ablage": {"sphere": "private", "file_kind": "permanent", "area": "insurance"},
        }
        assert not dt.needs_date_review(metadata)
        assert dt.path_for(metadata, "de") == "Privat/Dauerakte/Versicherungen"

    def test_review_item_is_created_once(self, db_session) -> None:
        record = FileRecord(owner_id="tine", filehash="h1", local_filename="/x.pdf", file_size=1)
        db_session.add(record)
        db_session.commit()
        metadata = {"filename": "Beleg", "ablage": {"sphere": "private", "file_kind": "year", "area": "receipts"}}
        assert dt.enqueue_date_review(db_session, record, metadata) is not None
        db_session.commit()
        assert dt.enqueue_date_review(db_session, record, metadata) is None
        items = db_session.query(DocumentReviewItem).filter_by(file_id=record.id).all()
        assert [item.reason for item in items] == [dt.REVIEW_REASON]
        dated = {"filename": "2026-01-01_Beleg", "ablage": metadata["ablage"]}
        assert dt.enqueue_date_review(db_session, record, dated) is None


@pytest.mark.unit
class TestPlaceholder:
    def test_placeholder_is_known(self) -> None:
        validate_folder_template("/Ablage/{Standardablage}")
        validate_folder_template("/Ablage/{default_tree}")

    def test_resolves_to_the_whole_path(self) -> None:
        stored = {"filename": "2026-03-31_Konto", "ablage": {"sphere": "business", "file_kind": "year", "area": "bank"}}
        record = SimpleNamespace(ai_metadata=json.dumps(stored), created_at=None, owner_id="tine")
        with patch("app.utils.default_tree._owner_locale", return_value="de"):
            assert resolve_folder_template("/Ablage/{Standardablage}", record) == "/Ablage/Geschäftlich/2026/Bank/03"
            assert resolve_folder_template("/Ablage/{default_tree}", record) == "/Ablage/Geschäftlich/2026/Bank/03"

    def test_without_placement_falls_back_to_the_year(self) -> None:
        record = SimpleNamespace(ai_metadata=json.dumps({"filename": "2025-02-02_Brief"}), created_at=None)
        with patch("app.utils.default_tree._owner_locale", return_value="de"):
            assert resolve_folder_template("/Ablage/{Standardablage}", record) == "/Ablage/2025"

    def test_other_templates_do_not_read_the_language(self) -> None:
        record = SimpleNamespace(ai_metadata="{}", created_at=None)
        with patch("app.utils.default_tree._owner_locale") as locale:
            resolve_folder_template("/Ablage/{Eingangsjahr}", record)
        locale.assert_not_called()


@pytest.mark.unit
@patch("app.tasks.extract_metadata_with_gpt.embed_metadata_into_pdf")
@patch("app.tasks.extract_metadata_with_gpt.log_task_progress")
@patch("app.tasks.extract_metadata_with_gpt.get_ai_provider")
def test_task_constrains_model_output(mock_get_provider, _log, _embed) -> None:
    from app.tasks.extract_metadata_with_gpt import extract_metadata_with_gpt

    provider = MagicMock()
    answer = {"filename": "2026-01-01_Brief", "ablage": {"sphere": "business", "file_kind": "year", "area": "nope"}}
    provider.chat_completion.return_value = json.dumps(answer)
    mock_get_provider.return_value = provider
    extract_metadata_with_gpt.request.id = "task-filing"
    with patch("app.tasks.extract_metadata_with_gpt.filing_config_for_file_id", return_value=FULL):
        result = extract_metadata_with_gpt.__wrapped__("doc.pdf", "Brief", 12)
    prompt = provider.chat_completion.call_args.kwargs["messages"][1]["content"]
    assert "**ablage**" in prompt
    assert result["metadata"]["ablage"] == {"sphere": "business", "file_kind": "year", "area": "other"}


@pytest.mark.unit
@patch("app.tasks.extract_metadata_with_gpt.embed_metadata_into_pdf")
@patch("app.tasks.extract_metadata_with_gpt.log_task_progress")
@patch("app.tasks.extract_metadata_with_gpt.get_ai_provider")
def test_task_without_setting_changes_nothing(mock_get_provider, _log, _embed) -> None:
    from app.tasks.extract_metadata_with_gpt import extract_metadata_with_gpt

    provider = MagicMock()
    provider.chat_completion.return_value = json.dumps({"filename": "2026-01-01_Brief", "ablage": {"sphere": "x"}})
    mock_get_provider.return_value = provider
    extract_metadata_with_gpt.request.id = "task-filing-off"
    with patch("app.tasks.extract_metadata_with_gpt.filing_config_for_file_id", return_value=dt.FilingConfig()):
        result = extract_metadata_with_gpt.__wrapped__("doc.pdf", "Brief", 13)
    prompt = provider.chat_completion.call_args.kwargs["messages"][1]["content"]
    assert "ablage" not in prompt
    assert "ablage" not in result["metadata"]


# ---------------------------------------------------------------------------
# Storage and APIs
# ---------------------------------------------------------------------------


def test_own_choice_wins_over_tribe_default(db_session) -> None:
    db_session.add(Tribe(id="t1", tenant_id="default", name="Krakau"))
    db_session.add(TribeSettings(tribe_id="t1", filing_structure="recommended"))
    db_session.add(UserProfile(user_id="julia", filing_structure="simple"))
    db_session.commit()
    assert not dt.config_for_file(db_session, SimpleNamespace(owner_id="julia", tribe_id="t1")).enabled
    assert dt.config_for_file(db_session, SimpleNamespace(owner_id="emma", tribe_id="t1")).enabled
    assert not dt.config_for_file(db_session, SimpleNamespace(owner_id="emma", tribe_id=None)).enabled


def test_config_reads_business_and_properties(db_session) -> None:
    from app.models import UserContextProfile
    from app.utils.projects import create_project

    db_session.add(UserProfile(user_id="tine", filing_structure="recommended"))
    db_session.add(UserContextProfile(owner_id="tine", has_business=True))
    create_project(db_session, "tine", "Atelier", kind="own_use", address="Hof 1")
    db_session.commit()
    config = dt.config_for_file(db_session, SimpleNamespace(owner_id="tine", tribe_id=None))
    assert config.enabled and config.has_business and config.property_names() == ["Atelier"]


def _login(monkeypatch, user: str) -> None:
    monkeypatch.setattr("app.auth.get_current_user", lambda request: {"sub": user, "preferred_username": user})
    monkeypatch.setattr("app.api.tribes.get_current_owner_id", lambda request: user)


def test_account_api_roundtrip(client: TestClient, monkeypatch) -> None:
    _login(monkeypatch, "julia")
    assert client.get("/api/account/topic-folders").json()["filing_structure"] is None
    saved = client.put("/api/account/topic-folders", json={"topics": [], "filing_structure": "recommended"})
    assert saved.status_code == 200 and saved.json()["filing_structure"] == "recommended"
    # Saving only topics keeps the choice; "" removes it.
    assert (
        client.put("/api/account/topic-folders", json={"topics": ["Auto"]}).json()["filing_structure"] == "recommended"
    )
    assert (
        client.put("/api/account/topic-folders", json={"topics": [], "filing_structure": ""}).json()["filing_structure"]
        is None
    )
    assert client.put("/api/account/topic-folders", json={"topics": [], "filing_structure": "chaos"}).status_code == 422


def test_account_choice_is_per_user(client: TestClient, monkeypatch) -> None:
    _login(monkeypatch, "julia")
    client.put("/api/account/topic-folders", json={"topics": [], "filing_structure": "recommended"})
    _login(monkeypatch, "emma")
    assert client.get("/api/account/topic-folders").json()["filing_structure"] is None


@pytest.fixture
def tribe(db_session):
    db_session.add(Tribe(id="t1", tenant_id="default", name="Krakau"))
    db_session.add(Tribe(id="t2", tenant_id="default", name="Andere"))
    db_session.add(TribeMembership(tenant_id="default", tribe_id="t1", user_id="christian", role="admin"))
    db_session.add(TribeMembership(tenant_id="default", tribe_id="t1", user_id="emma", role="member"))
    db_session.add(TribeMembership(tenant_id="default", tribe_id="t2", user_id="other", role="admin"))
    db_session.commit()
    return db_session


def test_tribe_admin_sets_default_structure(client: TestClient, tribe, monkeypatch) -> None:
    _login(monkeypatch, "christian")
    response = client.put("/api/tribes/t1/topic-folders", json={"topics": [], "filing_structure": "recommended"})
    assert response.status_code == 200 and response.json()["filing_structure"] == "recommended"
    _login(monkeypatch, "emma")
    assert client.get("/api/tribes/t1/topic-folders").json()["filing_structure"] == "recommended"


def test_member_and_other_tribe_cannot_set_structure(client: TestClient, tribe, monkeypatch) -> None:
    body = {"topics": [], "filing_structure": "recommended"}
    _login(monkeypatch, "emma")
    assert client.put("/api/tribes/t1/topic-folders", json=body).status_code == 403
    _login(monkeypatch, "other")
    assert client.put("/api/tribes/t1/topic-folders", json=body).status_code == 404
    assert client.get("/api/tribes/t1/topic-folders").status_code == 404


def test_account_page_shows_the_choice(client: TestClient, monkeypatch) -> None:
    _login(monkeypatch, "julia")
    response = client.get("/account/topic-folders")
    assert response.status_code == 200
    assert 'name="filing-structure"' in response.text
