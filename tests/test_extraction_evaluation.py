"""Tests for the extraction evaluation harness and the shared metadata prompt helpers."""

import json
import re
from pathlib import Path

import pytest

from app.models import MetadataCorrection
from app.utils import extraction_evaluation, metadata_learning
from app.utils.extraction_evaluation import (
    DEFAULT_DATASET,
    KNOWN_NAMES_DATASET,
    LEARNING_DATASET,
    ChatReply,
    evaluate_examples,
    extract_for_case,
    field_matches,
    load_dataset,
    main,
    render_markdown,
    run_model,
    split_model_spec,
    title_matches,
)
from app.utils.known_names import KnownNames
from app.utils.metadata_prompt import (
    build_metadata_messages,
    build_metadata_prompt,
    filename_date,
    has_placeholder_date,
    normalize_metadata,
    strip_placeholder_date,
)

pytestmark = pytest.mark.unit


def test_evaluation_reports_field_and_complete_example_metrics():
    report = evaluate_examples(
        [
            {
                "id": "one",
                "expected": {"type": "Invoice", "sender": "ACME"},
                "actual": {"type": "invoice", "sender": "ACME"},
            },
            {
                "id": "two",
                "expected": {"type": "Contract", "sender": "Beta"},
                "actual": {"type": "Invoice", "sender": "Beta"},
            },
        ]
    )

    assert report["field_exact_match"] == 0.75
    assert report["complete_example_rate"] == 0.5
    assert report["field_accuracy"] == {"sender": 1.0, "type": 0.5}
    assert report["details"][1]["mismatches"] == {"type": {"expected": "Contract", "actual": "Invoice"}}


# --- placeholder dates -------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("filename", "expected"),
    [
        ("0000-00-00_Vereinsnachrichten", "Vereinsnachrichten"),
        ("YYYY-MM-DD_Werbung_Sofas", "Werbung_Sofas"),
        ("XXXX-XX-XX_Notiz", "Notiz"),
        ("2026-13-45_Rechnung", "Rechnung"),
        ("0001-01-01_Brief", "Brief"),
        ("2026-11-03_Rechnung_Stadtwerke", "2026-11-03_Rechnung_Stadtwerke"),
        ("Rechnung_Stadtwerke", "Rechnung_Stadtwerke"),
        ("0000-00-00", ""),
    ],
)
def test_strip_placeholder_date(filename, expected):
    assert strip_placeholder_date(filename) == expected


def test_filename_date_and_placeholder_detection():
    assert filename_date("2026-02-28_Brief") == "2026-02-28"
    assert filename_date("2026-02-30_Brief") is None
    assert filename_date("Brief_2026-02-28") is None
    assert filename_date(None) is None
    assert has_placeholder_date("0000-00-00_Brief")
    assert not has_placeholder_date("2026-02-28_Brief")
    assert not has_placeholder_date("Brief")
    assert not has_placeholder_date(None)


def test_normalize_metadata_only_touches_string_filenames():
    assert normalize_metadata({"filename": "0000-00-00_Notiz"})["filename"] == "Notiz"
    assert normalize_metadata({"filename": None}) == {"filename": None}
    assert normalize_metadata({"title": "x"}) == {"title": "x"}


def test_prompt_forbids_placeholder_dates():
    prompt = build_metadata_prompt("Hallo")
    assert "0000-00-00" in prompt
    assert "without any date prefix" in prompt
    assert prompt.rstrip().endswith("Return only valid JSON with no additional commentary.")


# --- field comparison --------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("field", "expected", "actual", "ok"),
    [
        ("correspondent", "Stadtwerke Musterstadt", "Stadtwerke Musterstadt GmbH", True),
        ("correspondent", "Bäckerei Korn", "BÄCKEREI KORN", True),
        ("correspondent", "Musterbank", "Finanzamt", False),
        ("correspondent", ["Ordnungsamt", "Stadt Musterstadt"], "Stadt Musterstadt", True),
        ("reference_number", "SW-2026-104577", "SW 2026 104577", True),
        ("reference_number", "SW-2026-104577", "SW-2026-104578", False),
        ("reference_number", None, "Unknown", True),
        ("reference_number", None, "", True),
        ("reference_number", None, "R-1", False),
        ("language", "de", "DE", True),
        ("kommunikationsart", "Rechnung", None, False),
        ("date", None, None, True),
        ("date", "2026-11-03", "2026-11-03", True),
    ],
)
def test_field_matches(field, expected, actual, ok):
    assert field_matches(field, expected, actual) is ok


def test_date_is_derived_from_filename_and_placeholders_are_counted():
    report = evaluate_examples(
        [
            {"id": "a", "expected": {"date": "2026-11-03"}, "actual": {"filename": "2026-11-03_Rechnung"}},
            {"id": "b", "expected": {"date": None}, "actual": {"filename": "0000-00-00_Notiz"}},
            {
                "id": "c",
                "expected": {"date": None},
                "actual": {"filename": "Notiz"},
                "raw_filename": "0000-00-00_Notiz",
            },
            {"id": "d", "expected": {"date": None}, "actual": None},
        ]
    )
    assert [row["complete"] for row in report["details"]] == [True, True, True, False]
    assert report["placeholder_date_count"] == 2
    assert report["json_failure_rate"] == 0.25


def test_confidence_calibration_error():
    report = evaluate_examples(
        [
            {"id": "a", "expected": {"x": "1"}, "actual": {"x": "1", "confidence_score": 90}},
            {"id": "b", "expected": {"x": "1"}, "actual": {"x": "2", "confidence_score": 0.8}},
            {"id": "c", "expected": {"x": "1"}, "actual": {"x": "1", "confidence_score": "high"}},
        ]
    )
    assert report["confidence_calibration_error"] == pytest.approx((0.1 + 0.8) / 2)


# --- live runs with a fake provider ------------------------------------------------------------------


def _fake_chat(answers):
    calls = []

    def chat(messages, model):
        calls.append((model, messages))
        answer = answers[len(calls) - 1] if isinstance(answers, list) else answers
        if isinstance(answer, Exception):
            raise answer
        return answer

    chat.calls = calls
    return chat


def test_extract_for_case_reasks_once_and_normalizes():
    chat = _fake_chat(["not json", '{"filename": "0000-00-00_Notiz", "language": "de"}'])
    metadata, raw = extract_for_case(chat, "m", "text")
    assert metadata == {"filename": "Notiz", "language": "de"}
    assert raw == "0000-00-00_Notiz"
    assert len(chat.calls) == 2
    assert chat.calls[1][1][-1]["role"] == "user"


def test_extract_for_case_gives_up_after_two_invalid_answers():
    chat = _fake_chat(["nope", "still nope"])
    assert extract_for_case(chat, "m", "text") == (None, None)


def test_run_model_records_errors_without_stopping():
    cases = [
        {"id": "a", "text": "x", "expected": {"language": "de"}},
        {"id": "b", "text": "y", "expected": {"language": "de"}},
    ]
    chat = _fake_chat([RuntimeError("boom"), '{"language": "de"}'])
    results = run_model(chat, "m", cases)
    assert results[0]["actual"] is None and "boom" in results[0]["error"]
    assert results[1]["actual"] == {"language": "de"}
    report = evaluate_examples(results)
    assert report["field_exact_match"] == 0.5
    assert "latency_s" in report


def test_prompt_says_when_a_letter_is_not_sonstiges() -> None:
    """#1855: letters from organisations came back as Sonstiges because the prompt only listed the types."""
    prompt = build_metadata_prompt("Dear Alex")
    rule = next(line for line in prompt.splitlines() if line.startswith("- **Kommunikationsart**"))
    listed = re.search(r"\*\*kommunikationsart\*\*: One of \[([^\]]+)\]", prompt)
    assert listed is not None
    types = set(listed[1].split(", "))
    named = {"Behoerdlicher_Brief", "Gewerbliche_Korrespondenz", "Privater_Brief", "Einladung", "Sonstiges"}
    assert named <= types
    assert all(name in rule for name in named)


def test_type_cases_cover_letters_and_real_sonstiges() -> None:
    """The counter-checks keep the clearer rule from pushing everything out of Sonstiges."""
    expected = {case["id"]: case["expected"].get("kommunikationsart") for case in load_dataset(DEFAULT_DATASET)}
    assert expected["type-club-key-return-en"] == "Gewerbliche_Korrespondenz"
    assert expected["type-registry-visit-de"] == "Behoerdlicher_Brief"
    assert expected["type-manual-de"] == expected["type-recipe-en"] == "Sonstiges"


def test_bundled_dataset_is_valid():
    cases = load_dataset(DEFAULT_DATASET)
    assert len(cases) >= 20
    ids = [case["id"] for case in cases]
    assert len(ids) == len(set(ids))
    for case in cases:
        assert case["text"].strip()
        assert case["expected"]
    assert sum(1 for case in cases if case["expected"].get("date", "") is None) >= 3


def test_learning_dataset_has_realistic_sender_histories() -> None:
    """Every correction could be selected by production and has a corresponding gold field."""
    cases = load_dataset(LEARNING_DATASET)
    assert len(cases) == len({case["id"] for case in cases}) == 12
    assert sum(case["negative"] for case in cases) >= 2
    senders = set()
    for case in cases:
        corrections = case["corrections"]
        assert 0 < len(corrections) <= metadata_learning.MAX_EXAMPLES
        keys = {metadata_learning.normalise(item["correspondent"]) for item in corrections}
        assert len(keys) == 1
        sender = keys.pop()
        assert len(sender) >= 3 and sender in metadata_learning.normalise(case["text"])
        senders.add(sender)
        expected = case["expected"]
        if case["negative"]:
            assert "document_type" in expected
        assert set(expected) == {
            "title_keywords" if item["field"] == "title" else item["field"] for item in corrections
        }
        for item in corrections:
            assert item["field"] in metadata_learning.LEARNED_FIELDS
            assert item["ai_value"] != item["user_value"]
            if item["field"] == "document_type":
                copied = field_matches("document_type", expected["document_type"], item["user_value"])
                assert copied is not case["negative"]
            if item["field"] == "title":
                assert expected["title_keywords"]
                assert not title_matches(expected["title_keywords"], item["user_value"])
    assert len(senders) == 4


def test_cli_learning_uses_production_prompts_once_per_model_spec(tmp_path: Path) -> None:
    """Both passes use the same text and model settings, with only the production section added."""
    chat = _fake_chat("{}")
    models = ["m?max_tokens=300", "m?max_tokens=600"]
    output = tmp_path / "report.json"
    args = ["--model", models[0], "--model", models[1], "--runs", "2", "--output", str(output), "--no-known-names"]
    assert main(args, chat=chat) == 0
    payload = json.loads(output.read_text(encoding="utf-8"))
    assert list(payload["models"]) == models + [f"{model} #2" for model in models]
    assert list(payload["learning"]) == models
    cases = load_dataset(LEARNING_DATASET)
    for model in models:
        calls = [messages for name, messages in chat.calls if name == model]
        assert len(calls) == 2 * len(load_dataset(DEFAULT_DATASET)) + 24
        without, corrected = calls[-24:-12], calls[-12:]
        for case, before, after in zip(cases, without, corrected, strict=True):
            section = metadata_learning.prompt_section([MetadataCorrection(**item) for item in case["corrections"]])
            assert section and section not in before[1]["content"]
            assert before == build_metadata_messages(case["text"])
            assert after == build_metadata_messages(case["text"], corrections=section)
            assert after[1]["content"].count(section) == 1


@pytest.mark.parametrize(("language", "exit_code"), [("en", 0), ("de", 1)])
def test_cli_learning_scores_are_separate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, language: str, exit_code: int
) -> None:
    """Copying earlier values helps some types but misses the new title details and the different kinds."""
    dataset = tmp_path / "main.json"
    dataset.write_text(json.dumps([{"id": "main", "text": "Test", "expected": {"language": "en"}}]), encoding="utf-8")
    monkeypatch.setattr(extraction_evaluation, "DEFAULT_DATASET", dataset)
    cases = load_dataset(LEARNING_DATASET)
    titles = [json.dumps({"title": " ".join(case["expected"].get("title_keywords", []))}) for case in cases]
    copied = [json.dumps({item["field"]: item["user_value"] for item in case["corrections"]}) for case in cases]
    chat = _fake_chat([json.dumps({"language": language}), *titles, *copied])
    output, markdown, saved = tmp_path / "report.json", tmp_path / "report.md", tmp_path / "saved.json"
    args = [
        "--no-known-names",
        "--model",
        "m",
        "--output",
        str(output),
        "--markdown",
        str(markdown),
        "--save-results",
        str(saved),
        "--fail-under",
        "1",
    ]
    assert main(args, chat=chat) == exit_code
    payload = json.loads(output.read_text(encoding="utf-8"))
    answers = json.loads(saved.read_text(encoding="utf-8"))
    assert list(answers) == ["m"]
    assert [row["id"] for row in answers["m"]] == ["main"]
    assert payload["dataset"] == str(dataset)
    assert payload["models"] == {"m": evaluate_examples(answers["m"])}
    comparison = payload["learning"]["m"]
    assert comparison["examples"] == 12
    # Ten types (four different kinds) and eight titles. Missing gold fields never enter the denominator.
    assert comparison["field_accuracy"] == {
        "document_type": {"without": 0.0, "with": 0.6, "difference": 0.6},
        "title_keywords": {"without": 1.0, "with": 0.0, "difference": -1.0},
    }
    assert comparison["field_exact_match"] == pytest.approx({"without": 8 / 18, "with": 6 / 18, "difference": -2 / 18})
    text = markdown.read_text(encoding="utf-8")
    assert "## Learning from corrections" in text
    assert "| m | All fields | 44.4% | 33.3% | -11.1 |" in text
    assert "| m | `document_type` | 0.0% | 60.0% | +60.0 |" in text
    assert "| m | `title_keywords` | 100.0% | 0.0% | -100.0 |" in text


@pytest.mark.parametrize("mode", ["--cases", "positional", "--no-learning"])
def test_cli_skips_learning(mode: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Skipped comparisons neither read the extra dataset nor change either report."""
    monkeypatch.setattr(extraction_evaluation, "LEARNING_DATASET", tmp_path / "missing.json")
    monkeypatch.setattr(extraction_evaluation, "KNOWN_NAMES_DATASET", tmp_path / "missing.json")
    dataset = tmp_path / "custom.json"
    dataset.write_text('[{"id": "a", "text": "Test", "expected": {"language": "en"}}]', encoding="utf-8")
    options = {
        "--cases": ["--cases", str(DEFAULT_DATASET)],
        "positional": [str(dataset)],
        "--no-learning": [mode, "--no-known-names"],
    }
    output, markdown = tmp_path / "report.json", tmp_path / "report.md"
    chat = _fake_chat("{}")
    args = [*options[mode], "--model", "m", "--output", str(output), "--markdown", str(markdown)]
    assert main(args, chat=chat) == 0
    assert len(chat.calls) == (1 if mode == "positional" else len(load_dataset(DEFAULT_DATASET)))
    assert set(json.loads(output.read_text(encoding="utf-8"))) == {"dataset", "models"}
    assert "Learning from corrections" not in markdown.read_text(encoding="utf-8")


def test_known_names_dataset_has_matching_and_unsuitable_options() -> None:
    """Even on a negative case, the distractor correspondent must pass the production text filter."""
    cases = load_dataset(KNOWN_NAMES_DATASET)
    assert len(cases) == len({case["id"] for case in cases}) == 12
    assert sum(case["negative"] for case in cases) >= 4
    for case in cases:
        candidates, expected = case["candidates"], case["expected"]
        assert candidates.keys() == expected.keys() == {"correspondent", "document_type", "tags"}
        text = metadata_learning.normalise(case["text"])
        assert any(metadata_learning.normalise(c) in text for c in candidates["correspondent"])
        for field, names in candidates.items():
            wanted = expected[field] if field == "tags" else [expected[field]]
            assert names and wanted
            for name in wanted:
                assert (name in names) is not case["negative"]


def test_cli_known_names_maps_spelling_and_counts_tokens(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Both passes see identical lowercase answers. Only the production mapping restores the eight known sets."""
    dataset = tmp_path / "main.json"
    dataset.write_text('[{"id": "test", "text": "Test", "expected": {"language": "en"}}]', encoding="utf-8")
    monkeypatch.setattr(extraction_evaluation, "DEFAULT_DATASET", dataset)
    cases = load_dataset(KNOWN_NAMES_DATASET)
    answers = [json.dumps(case["expected"], ensure_ascii=False).lower() for case in cases]
    chat = _fake_chat(
        ['{"language":"en"}'] * 2
        + [ChatReply(answer, input_tokens=100) for answer in answers]
        + [ChatReply(answer, input_tokens=150 + index) for index, answer in enumerate(answers)]
    )
    output, markdown, saved = tmp_path / "out.json", tmp_path / "out.md", tmp_path / "raw.json"
    model = "m?max_tokens=300"
    args = [
        "--no-learning",
        "--model",
        model,
        "--runs",
        "2",
        "--output",
        str(output),
        "--markdown",
        str(markdown),
        "--save-results",
        str(saved),
        "--fail-under",
        "1",
    ]
    assert main(args, chat=chat) == 0
    assert [name for name, _ in chat.calls] == [model] * 26
    for case, (_, without), (_, with_names) in zip(cases, chat.calls[2:14], chat.calls[14:], strict=True):
        names = KnownNames()
        for field, values in case["candidates"].items():
            for name in values:
                names.add(field, name)
        section = names.prompt_section(case["text"])
        assert section and section not in without[1]["content"]
        assert without == build_metadata_messages(case["text"])
        assert with_names == build_metadata_messages(case["text"], known_names_section=section)
    payload = json.loads(output.read_text(encoding="utf-8"))
    assert "learning" not in payload and list(payload["known_names"]) == [model]
    comparison = payload["known_names"][model]
    assert comparison["examples"] == 12
    score = {"without": 0.0, "with": 8 / 12, "difference": 8 / 12}
    assert comparison["field_exact_match"] == score
    assert comparison["field_accuracy"] == dict.fromkeys(["correspondent", "document_type", "tags"], score)
    assert comparison["extra_prompt_tokens_per_document"] == 55.5
    assert comparison["token_source"] == "provider"
    text = markdown.read_text(encoding="utf-8")
    assert "## Prefer existing names" in text
    assert f"| {model} | All fields | 0.0% | 66.7% | +66.7 |" in text
    assert f"| {model} | 55.5 | Provider |" in text
    for results in json.loads(saved.read_text(encoding="utf-8")).values():
        assert [row["id"] for row in results] == ["test"]


def test_cli_known_names_estimates_tokens_and_penalizes_copying(tmp_path: Path) -> None:
    """A provider without usage still gets a labelled estimate, separate from the learning comparison."""
    cases = load_dataset(KNOWN_NAMES_DATASET)
    baseline = [json.dumps(case["expected"]) for case in cases]
    copied = []
    for case in cases:
        actual = case["expected"]
        if case["negative"]:
            candidates = case["candidates"]
            actual = {
                "correspondent": candidates["correspondent"][0],
                "document_type": candidates["document_type"][0],
                "tags": actual["tags"] + candidates["tags"],
            }
        copied.append(json.dumps(actual))
    count = len(load_dataset(DEFAULT_DATASET)) + 2 * len(load_dataset(LEARNING_DATASET))
    chat = _fake_chat(["{}"] * count + baseline + copied)
    output, markdown = tmp_path / "out.json", tmp_path / "out.md"
    assert main(["--model", "m", "--output", str(output), "--markdown", str(markdown)], chat=chat) == 0
    payload = json.loads(output.read_text(encoding="utf-8"))
    assert "learning" in payload
    comparison = payload["known_names"]["m"]
    assert comparison["field_exact_match"] == pytest.approx({"without": 1.0, "with": 8 / 12, "difference": -4 / 12})
    assert comparison["extra_prompt_tokens_per_document"] > 0
    assert comparison["token_source"] == "estimate"
    assert "Estimate for 12 of 12 documents" in markdown.read_text(encoding="utf-8")


def test_load_dataset_supports_jsonl(tmp_path):
    path = tmp_path / "cases.jsonl"
    path.write_text('{"id": "a", "expected": {}}\n\n{"id": "b", "expected": {}}\n', encoding="utf-8")
    assert [case["id"] for case in load_dataset(path)] == ["a", "b"]


def test_load_dataset_rejects_non_list(tmp_path):
    path = tmp_path / "bad.json"
    path.write_text('{"foo": 1}', encoding="utf-8")
    with pytest.raises(ValueError):
        load_dataset(path)


def test_cli_scores_stored_results(tmp_path, capsys):
    dataset = tmp_path / "d.json"
    dataset.write_text(json.dumps([{"id": "a", "expected": {"x": "1"}, "actual": {"x": "1"}}]), encoding="utf-8")
    assert main([str(dataset)]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["field_exact_match"] == 1.0
    assert "learning" not in report and "models" not in report and "known_names" not in report


def test_cli_runs_models_and_writes_reports(tmp_path):
    dataset = tmp_path / "d.json"
    dataset.write_text(
        json.dumps([{"id": "a", "text": "Rechnung", "expected": {"date": None, "language": "de"}}]),
        encoding="utf-8",
    )
    answers = {
        "good": '{"filename": "Rechnung", "language": "de", "confidence_score": 95}',
        "bad": '{"filename": "0000-00-00_Rechnung", "language": "en"}',
    }

    def chat(messages, model):
        return answers[model]

    output, markdown, saved = tmp_path / "r.json", tmp_path / "r.md", tmp_path / "s.json"
    code = main(
        [
            str(dataset),
            "--model",
            "good",
            "--model",
            "bad",
            "--output",
            str(output),
            "--markdown",
            str(markdown),
            "--save-results",
            str(saved),
            "--fail-under",
            "0.9",
        ],
        chat=chat,
    )
    assert code == 1  # "bad" is below 90 %
    report = json.loads(output.read_text(encoding="utf-8"))
    assert report["models"]["good"]["field_exact_match"] == 1.0
    assert report["models"]["bad"]["placeholder_date_count"] == 1
    # The placeholder is stripped before scoring, so the date field itself is still right for "bad".
    assert report["models"]["bad"]["field_accuracy"] == {"date": 1.0, "language": 0.0}
    text = markdown.read_text(encoding="utf-8")
    assert "| Metric | good | bad |" in text
    assert "Mismatches: bad" in text
    assert json.loads(saved.read_text(encoding="utf-8"))["bad"][0]["raw_filename"] == "0000-00-00_Rechnung"


def test_render_markdown_without_mismatches():
    report = evaluate_examples([{"id": "a", "expected": {"x": "1"}, "actual": {"x": "1"}}])
    text = render_markdown({"m": report}, "d.json")
    assert "Mismatches" not in text
    assert "| `x` | 100% |" in text


# --- dates the text does not support ------------------------------------------------------------------


@pytest.mark.parametrize(
    ("iso_date", "text", "supported"),
    [
        ("2026-11-03", "Rechnungsdatum: 03.11.2026", True),
        ("2023-10-01", "Muster-Widerrufsformular ohne Datum", False),
        ("2015-10-31", "Datum 31-10-15", True),
        ("2015-10-31", "Datum 31.10.15", True),
        ("2006-03-08", "Anhang 06-03-08_Bekanntmachung.doc", True),
        ("2023-12-25", "Frohe Weihnachten! Kundennummer 202301", False),
        ("2015-10-31", "Seite 15 von 20", False),
    ],
)
def test_date_supported_by_text(iso_date, text, supported):
    from app.utils.metadata_prompt import date_supported_by_text

    assert date_supported_by_text(iso_date, text) is supported


def test_normalize_metadata_drops_invented_date_only_with_text():
    metadata = {"filename": "2023-10-01_Widerrufsformular"}
    assert normalize_metadata(dict(metadata))["filename"] == "2023-10-01_Widerrufsformular"
    assert normalize_metadata(dict(metadata), "   ")["filename"] == "2023-10-01_Widerrufsformular"
    assert normalize_metadata(dict(metadata), "Widerrufsformular ohne Datum")["filename"] == "Widerrufsformular"
    kept = normalize_metadata({"filename": "2026-11-03_Rechnung"}, "Datum 03.11.2026")
    assert kept["filename"] == "2026-11-03_Rechnung"


def test_invented_dates_are_counted_and_stripped_in_runs():
    cases = [{"id": "a", "text": "AGB ohne Datum", "expected": {"date": None}}]
    chat = _fake_chat('{"filename": "2023-10-01_AGB"}')
    results = run_model(chat, "m", cases)
    assert results[0]["actual"]["filename"] == "AGB"
    report = evaluate_examples(results)
    assert report["invented_date_count"] == 1
    assert report["field_exact_match"] == 1.0


@pytest.mark.parametrize(
    "keywords, title, ok",
    [
        (["Kfz-Steuer", "2025"], "KFZ Steuerbescheid 2025", True),
        (["Rechnung"], "Invoice March", False),
        ([["Rechnung", "Invoice"]], "Invoice March", True),
        ("Telekom", "Telekom Mobilfunk", True),
        (["Telekom"], None, False),
        (["Telekom"], "Unknown", False),
    ],
)
def test_title_matches(keywords, title, ok):
    assert title_matches(keywords, title) is ok


def test_title_keywords_field_is_scored_against_title():
    report = evaluate_examples(
        [
            {"id": "a", "expected": {"title_keywords": ["Strom"]}, "actual": {"title": "Stromrechnung Mai"}},
            {"id": "b", "expected": {"title_keywords": ["Strom"]}, "actual": {"title": "Gasrechnung"}},
        ]
    )
    assert report["field_accuracy"] == {"title_keywords": 0.5}
    assert report["details"][1]["mismatches"]["title_keywords"]["actual"] == "Gasrechnung"


def test_split_model_spec():
    assert split_model_spec("openai/gpt-6-luna") == ("openai/gpt-6-luna", {})
    assert split_model_spec("m?reasoning_effort=low&max_tokens=900&top_p=0.5&stream=false") == (
        "m",
        {"reasoning_effort": "low", "max_tokens": 900, "top_p": 0.5, "stream": False},
    )


def test_usage_and_latency_percentiles_are_reported(tmp_path):
    cases = [{"id": str(i), "text": "x", "expected": {"language": "de"}} for i in range(4)]
    replies = iter(
        [
            ChatReply("not json", input_tokens=100, output_tokens=5, cost_usd=0.001),
            ChatReply('{"language": "de"}', input_tokens=120, output_tokens=10, cost_usd=0.002),
            ChatReply('{"language": "de"}', input_tokens=100, output_tokens=10, cost_usd=0.002),
            ChatReply('{"language": "de"}', input_tokens=100, output_tokens=10),
            ChatReply('{"language": "en"}', input_tokens=100, output_tokens=10, cost_usd=0.002),
        ]
    )
    results = run_model(lambda messages, model: next(replies), "m", cases)
    # The re-ask of case 0 is added to that case's usage.
    assert results[0]["input_tokens"] == 220 and results[0]["cost_usd"] == pytest.approx(0.003)
    report = evaluate_examples(results)
    assert report["usage"]["input_tokens_mean"] == 130
    assert report["usage"]["cost_usd_total"] == pytest.approx(0.007)
    assert report["usage"]["cost_usd_per_1000_docs"] == pytest.approx(0.007 / 3 * 1000)
    assert set(report["latency_s"]) == {"mean", "median", "p95", "max"}
    text = render_markdown({"m": report}, "d.json")
    assert "| Cost per 1,000 documents | $2.33 |" in text
    assert "| p95 latency |" in text


def test_cli_cases_option_and_repeated_runs(tmp_path):
    dataset = tmp_path / "private.jsonl"
    dataset.write_text(json.dumps({"id": "a", "text": "t", "expected": {"language": "de"}}) + "\n", encoding="utf-8")
    output = tmp_path / "r.json"
    code = main(
        ["--cases", str(dataset), "--model", "m", "--runs", "2", "--output", str(output)],
        chat=lambda messages, model: '{"language": "de"}',
    )
    assert code == 0
    report = json.loads(output.read_text(encoding="utf-8"))
    assert list(report["models"]) == ["m", "m #2"]
    assert main([str(dataset), "--cases", str(dataset)]) == 2


def test_cli_base_url_needs_key(tmp_path, monkeypatch, capsys):
    monkeypatch.delenv("EVAL_AI_API_KEY", raising=False)
    assert main(["--model", "m", "--base-url", "https://gateway.invalid/v1"]) == 2
    assert "--api-key-env" in capsys.readouterr().err


def test_gateway_chat_reads_usage_and_cost(monkeypatch):
    import httpx
    import openai

    calls = []

    class FakeRaw:
        headers = {"x-litellm-response-cost": "0.0042"}

        def parse(self):
            usage = type("U", (), {"prompt_tokens": 321, "completion_tokens": 45})()
            message = type("M", (), {"content": '{"language": "de"}'})()
            choice = type("C", (), {"message": message})()
            return type("R", (), {"usage": usage, "choices": [choice]})()

    class FakeCompletions:
        def __init__(self):
            self.with_raw_response = self

        def create(self, **kwargs):
            calls.append(kwargs)
            if "temperature" in kwargs:
                response = httpx.Response(400, request=httpx.Request("POST", "https://gateway.invalid/v1"))
                raise openai.BadRequestError("temperature is not supported", response=response, body=None)
            return FakeRaw()

    class FakeClient:
        def __init__(self, **kwargs):
            self.chat = type("Chat", (), {"completions": FakeCompletions()})()

    monkeypatch.setattr(openai, "OpenAI", FakeClient)
    chat = extraction_evaluation.gateway_chat("https://gateway.invalid/v1", "fake-key-test")
    reply = chat([{"role": "user", "content": "x"}], "anthropic/claude-x?max_tokens=800")
    assert reply == ChatReply('{"language": "de"}', 321, 45, 0.0042)
    assert calls[0]["temperature"] == 0 and calls[0]["max_tokens"] == 800
    assert "temperature" not in calls[1]
    # The model is remembered, so the next request skips temperature at once.
    chat([{"role": "user", "content": "x"}], "anthropic/claude-x?max_tokens=800")
    assert "temperature" not in calls[2]


def test_load_dataset_jsonl_keeps_unicode_line_separators(tmp_path):
    path = tmp_path / "d.jsonl"
    path.write_text(
        json.dumps({"id": "a", "text": "Zeile 1\u2028Zeile 2\x85Ende"}, ensure_ascii=False) + "\n", encoding="utf-8"
    )
    assert load_dataset(path)[0]["text"] == "Zeile 1\u2028Zeile 2\x85Ende"
