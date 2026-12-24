"""Tests for scripts/translate_texts.py. No test calls an AI service."""

import importlib.util
import json
import sys
from pathlib import Path

import pytest

_SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "translate_texts.py"
_spec = importlib.util.spec_from_file_location("translate_texts", _SCRIPT)
assert _spec and _spec.loader
script = importlib.util.module_from_spec(_spec)
sys.modules["translate_texts"] = script  # dataclasses look their module up there
_spec.loader.exec_module(script)

ENGLISH = {
    "a.save": "Save",
    "a.count": "{count} letters for your Tribe",
    "a.more": " and more",
    "b.bye": "Goodbye",
}
FRENCH = {"Save": "Enregistrer", "{count} letters for your Tribe": "{count} lettres pour votre Tribe"}
FRENCH |= {" and more": "et plus", "Goodbye": "Au revoir"}
LANGUAGE = {"code": "fr", "name": "French", "native": "Français"}


@pytest.fixture()
def directory(tmp_path: Path) -> Path:
    script.save(tmp_path / "en.json", ENGLISH)
    script.save(tmp_path / "de.json", {"a.save": "Speichern"})
    script.save(tmp_path / "fr.json", {"b.bye": "Salut", "old.key": "Ancien"})
    script.save(tmp_path / "translation_state.json", {"fr": {"b.bye": script.fingerprint("Goodbye")}})
    return tmp_path


def fake_ask(texts: dict[str, str], requests: list[dict] | None = None, cost: float = 0.0):
    def ask(system: str, user: str):
        request = json.loads(user)
        if requests is not None:
            requests.append(request)
        answer = {number: texts[item["en"]] for number, item in request["translate"].items()}
        return json.dumps(answer), script.Usage(10, 5, cost)

    return ask


def run(directory: Path, ask, keys: list[str], max_cost: float = 1.0):
    return script.translate_all(directory, [LANGUAGE], {"fr": keys}, ask, max_cost=max_cost)


@pytest.mark.unit
def test_new_texts_arrive_and_existing_ones_stay(directory: Path) -> None:
    keys = script.open_keys(ENGLISH, script.load(directory / "fr.json"), {})
    results, usage, stopped = run(directory, fake_ask(FRENCH), keys)
    french = script.load(directory / "fr.json")
    assert french["a.save"] == "Enregistrer"
    assert french["a.more"] == " et plus"  # the space in front joins two sentences
    assert french["b.bye"] == "Salut"
    assert french["old.key"] == "Ancien"
    assert list(french)[:4] == list(ENGLISH)
    assert results["fr"].written == 3
    assert not stopped
    assert usage.input_tokens == 10
    state = script.load(directory / "translation_state.json")["fr"]
    assert state["a.save"] == script.fingerprint("Save")
    assert script.open_keys(ENGLISH, french, state) == []


@pytest.mark.unit
def test_changed_english_text_is_renewed_only_on_request() -> None:
    state = {"b.bye": script.fingerprint("Bye")}
    translated = dict.fromkeys(ENGLISH, "x")
    assert script.open_keys(ENGLISH, translated, state) == []
    assert script.open_keys(ENGLISH, translated, state, changed=True) == ["b.bye"]


@pytest.mark.unit
@pytest.mark.parametrize(
    ("source", "translation", "usable"),
    [
        ("{count} letters", "{count} lettres", True),
        ("{count} letters", "{nombre} lettres", False),
        ("Page {a} of {b}", "{b} pages, page {a}", True),
        ("Delete __NAME__?", "Supprimer ?", False),
        ("Your Tribe", "Votre famille", False),
        ("One\ntwo", "Un deux", False),
        ("Choose image…", "Choisir une image\x0206", False),
        ("Save", "<b>Enregistrer</b>", False),
        ("Save", " ", False),
        ("Save", None, False),
        ("Save", "Enregistrer " * 20, False),
    ],
)
def test_unusable_translations_are_found(source: str, translation: object, usable: bool) -> None:
    assert (script.find_problem(source, translation) is None) is usable


@pytest.mark.unit
def test_rejected_text_is_asked_once_more_and_then_left_out(directory: Path) -> None:
    requests: list[dict] = []
    wrong = FRENCH | {"{count} letters for your Tribe": "lettres pour votre famille"}
    results, _, _ = run(directory, fake_ask(wrong, requests), ["a.save", "a.count"])
    assert [len(request["translate"]) for request in requests] == [2, 1]
    assert results["fr"].rejected == {"a.count": "placeholders differ"}
    assert "a.count" not in script.load(directory / "fr.json")


@pytest.mark.unit
def test_german_answer_is_asked_again_without_the_german_text(directory: Path) -> None:
    requests: list[dict] = []
    results, _, _ = run(directory, fake_ask({"Save": "Speichern"}, requests), ["a.save"])
    assert requests[0]["translate"]["1"]["de"] == "Speichern"
    assert "de" not in requests[1]["translate"]["1"]
    # Asked without the German text, the same word counts as the model's own answer ("Profil" in Polish).
    assert results["fr"].written == 1


@pytest.mark.unit
def test_answer_in_another_language_is_recognised() -> None:
    vocabulary = script.load_vocabulary(script.TRANSLATIONS)
    finnish = [
        "Vahvistetut tositteesi ladataan tiedostona, joten tarkista päivämäärä, summa ja asiakirja ennen kuin jatkat"
    ]
    swedish = ["Dina dokument sparas i mappen som du har valt, och du kan ändra den när som helst i inställningarna"]
    assert script.wrong_language("sv", finnish, vocabulary) == "fi"
    assert script.wrong_language("sv", swedish, vocabulary) is None
    good = {"x": finnish[0]}
    assert script.drop_wrong_language("sv", good, {"x": "Your receipts"}, {}, vocabulary)
    assert good == {}


@pytest.mark.unit
def test_answer_that_is_not_json_writes_nothing(directory: Path) -> None:
    results, _, _ = run(directory, lambda system, user: ("Sorry", script.Usage()), ["a.save"])
    assert results["fr"].written == 0
    assert "a.save" not in script.load(directory / "fr.json")


@pytest.mark.unit
def test_run_stops_at_the_cost_limit_and_keeps_finished_texts(directory: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(script, "BATCH_SIZES", (1, 1))
    results, usage, stopped = script.translate_all(
        directory,
        [LANGUAGE],
        {"fr": ["a.save", "a.count", "a.more"]},
        fake_ask(FRENCH, cost=0.6),
        max_cost=1,
        workers=1,
    )
    assert stopped
    assert usage.cost == pytest.approx(1.2)
    assert results["fr"].written == 2
    assert "a.more" not in script.load(directory / "fr.json")


@pytest.mark.unit
def test_failed_request_keeps_the_other_answers(directory: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(script, "BATCH_SIZES", (1, 1))

    def ask(system: str, user: str):
        if "Save" in json.loads(user)["translate"]["1"]["en"]:
            raise OSError("no connection")
        return fake_ask(FRENCH)(system, user)

    with pytest.raises(SystemExit, match="no connection"):
        run(directory, ask, ["a.save", "a.count"])
    assert "a.count" in script.load(directory / "fr.json")


@pytest.mark.unit
def test_prompt_carries_german_and_examples(directory: Path) -> None:
    system, user = script.build_prompt(
        LANGUAGE, ["a.save", "a.more"], ENGLISH, {"a.save": "Speichern"}, {"b.bye": "Salut"}
    )
    request = json.loads(user)
    assert "French" in system and "{count}" in system
    assert request["translate"]["1"] == {"key": "a.save", "en": "Save", "de": "Speichern"}
    assert "de" not in request["translate"]["2"]
    assert request["examples"] == [{"en": "Goodbye", "fr": "Salut"}]


@pytest.mark.unit
@pytest.mark.parametrize("code", ["de", "en", "xx"])
def test_handwritten_and_unknown_languages_are_refused(code: str) -> None:
    with pytest.raises(SystemExit):
        script.choose_languages(code)


@pytest.mark.unit
def test_german_is_never_part_of_a_run() -> None:
    assert not {"de", "en"} & {language["code"] for language in script.choose_languages("")}


@pytest.mark.unit
def test_report_and_check_make_no_request(
    directory: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(script, "make_ask", lambda *_: pytest.fail("no request expected"))
    assert script.main(["--languages", "fr"], directory) == 0
    assert "3 texts in 1 languages" in capsys.readouterr().out
    assert script.main(["--languages", "fr", "--check"], directory) == 1
    assert script.main(["--languages", "fr", "--check", "--prefix", "b."], directory) == 0


@pytest.mark.unit
def test_apply_needs_a_key(directory: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("TRANSLATION_API_KEY", raising=False)
    with pytest.raises(SystemExit, match="TRANSLATION_API_KEY"):
        script.main(["--languages", "fr", "--apply"], directory)


@pytest.mark.unit
def test_apply_writes_the_files(directory: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TRANSLATION_API_KEY", "test")
    monkeypatch.setattr(script, "make_ask", lambda *_: fake_ask(FRENCH))
    assert script.main(["--languages", "fr", "--apply"], directory) == 0
    assert script.load(directory / "fr.json")["a.count"] == "{count} lettres pour votre Tribe"


@pytest.mark.unit
def test_other_model_needs_a_price() -> None:
    with pytest.raises(SystemExit):
        script.parse_arguments(["--model", "other"])


@pytest.mark.unit
def test_files_of_the_repository_keep_their_format() -> None:
    """The script rewrites whole files, so its format must be the one of the repository."""
    for name in ("fr.json", script.STATE_FILE):
        path = script.TRANSLATIONS / name
        raw = path.read_text(encoding="utf-8")
        assert json.dumps(json.loads(raw), ensure_ascii=False, indent=2) + "\n" == raw


@pytest.mark.unit
def test_english_copies_are_only_open_on_request() -> None:
    """A text filled in with the English original counts as open with copies=True, unless German is equal too."""
    english = {"a.save": "Save", "a.name": "DocuElevate"}
    german = {"a.save": "Speichern", "a.name": "DocuElevate"}
    assert script.open_keys(english, dict(english), {}, german) == []
    assert script.open_keys(english, dict(english), {}, german, copies=True) == ["a.save"]


@pytest.mark.unit
def test_files_of_the_iphone_app_keep_their_sections(tmp_path: Path) -> None:
    """The app keeps one object per section; new texts land there in the order of en.json."""
    script.save(tmp_path / "en.json", {"tabs": {"files": "Files", "upload": "Upload"}, "qr": {"cancel": "Cancel"}})
    script.save(tmp_path / "fr.json", {"tabs": {"upload": "Envoyer"}})
    english = script.load_texts(tmp_path / "en.json")
    script.store(tmp_path, english, {"fr": {"qr.cancel": "Annuler", "tabs.files": "Fichiers"}})
    french = script.load(tmp_path / "fr.json")
    assert french == {"tabs": {"files": "Fichiers", "upload": "Envoyer"}, "qr": {"cancel": "Annuler"}}
    assert list(french["tabs"]) == ["files", "upload"]


@pytest.mark.unit
@pytest.mark.parametrize("code", ["de", "es", "fr", "it", "pt", "nl", "pl", "cs", "da", "sv", "fi"])
def test_iphone_app_texts_are_complete(code: str) -> None:
    """Every text of the iPhone app exists in every language it offers, with the same placeholders."""
    english = script.load_texts(script.MOBILE_TRANSLATIONS / "en.json")
    translated = script.load_texts(script.MOBILE_TRANSLATIONS / f"{code}.json")
    assert set(english) == set(translated)
    problems = {key: script.find_problem(text, translated[key]) for key, text in english.items()}
    assert not {key: problem for key, problem in problems.items() if problem}
