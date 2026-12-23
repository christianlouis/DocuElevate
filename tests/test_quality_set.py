"""The open test set for splitting and naming (#1535). No AI call and no OCR program is used here."""

import importlib.util
import json
import re

import pytest
from click.testing import CliRunner

from app.cli import cli
from app.utils import quality_set
from app.utils.extraction_evaluation import ChatReply
from app.utils.quality_set import DEFAULT_SET, load_set, render_markdown, render_stack, run_quality_set

pytestmark = pytest.mark.unit


def _page_texts(stack: dict) -> list[str]:
    """What a perfect OCR would read."""
    _pdf, ranges, ignored = render_stack(stack)
    texts = [""] * (max([ranges[-1][1], *ignored]) + 1)
    for letter, (first, _last) in zip(stack["letters"], ranges, strict=True):
        for index, lines in enumerate(letter["pages"]):
            texts[first + index] = "\n".join(lines)
    return texts


def _sample() -> list[dict]:
    """Six stacks that cover every difficulty; drawing all twenty takes half a minute."""
    keys = {"de-sheets-1", "de-plain-1", "de-duplex-1", "de-long-1", "en-sheets-1", "en-skewed-1"}
    return [stack for stack in load_set() if stack["key"] in keys]


class PerfectModel:
    """Answers both questions from the expected results."""

    def __init__(self, stacks: list[dict], wrong_sender: str | None = None, one_piece: bool = False):
        self.letters = [letter for stack in stacks for letter in stack["letters"]]
        self.wrong_sender = wrong_sender
        self.one_piece = one_piece

    def __call__(self, messages: list[dict[str, str]], model: str) -> ChatReply:
        prompt = messages[-1]["content"]
        if "=== PAGE 1 ===" in prompt:
            answer = self._split(prompt)
        else:
            letter = next(item for item in self.letters if "\n".join(item["pages"][0]) in prompt)
            expected = letter["expected"]
            answer = {
                "filename": f"{expected['date']}_Brief",
                "absender": "Someone Else" if letter["id"] == self.wrong_sender else expected["absender"],
                "kommunikationsart": expected["kommunikationsart"][0],
            }
        return ChatReply(json.dumps(answer), cost_usd=0.001)

    def _split(self, prompt: str) -> dict:
        pages = re.split(r"=== PAGE \d+ ===\n", prompt)[1:]
        if self.one_piece:
            return {"documents": [{"first_page": 1, "last_page": len(pages), "confidence": 0.9}]}
        starts = [n for n, text in enumerate(pages, 1) if re.search(r"^(Datum|Date): ", text, flags=re.M)]
        ends = [*[n - 1 for n in starts[1:]], len(pages)]
        return {
            "documents": [
                {"first_page": a, "last_page": b, "confidence": 0.9} for a, b in zip(starts, ends, strict=True)
            ]
        }


@pytest.fixture
def perfect_reading(monkeypatch):
    """Hand every stack its true text, in the order the stacks are read."""
    stacks = _sample()
    monkeypatch.setattr(quality_set, "render_sheet", _small_sheet())
    texts = iter([_page_texts(stack) for stack in stacks])
    return stacks, lambda _path: next(texts)


def _small_sheet():
    """Draw the separator sheet once; all sheets of the set are the same."""
    from app.utils.separator_codes import render_sheet

    sheet = render_sheet(quality_set.SHEET_ID, footer="DocuElevate")
    return lambda *_args, **_kwargs: sheet


def test_set_is_complete_reproducible_and_invented():
    path = DEFAULT_SET.parent / "generate.py"
    spec = importlib.util.spec_from_file_location("quality_set_generate", path)
    generator = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(generator)
    stacks = load_set()
    assert generator.build()["stacks"] == stacks
    letters = [letter for stack in stacks for letter in stack["letters"]]
    assert (len(stacks), len(letters)) == (20, 100)
    assert len({letter["id"] for letter in letters}) == 100
    assert {stack["language"] for stack in stacks} == {"de", "en"}
    assert {name for stack in stacks for name in stack["difficulties"]} >= {"sheets", "duplex", "skewed", "same_sender"}
    assert any({2, 5} <= {len(letter["pages"]) for letter in stack["letters"]} for stack in stacks)
    ibans = set(re.findall(r"DE\d{2}(?: \d{4}){4} \d{2}", DEFAULT_SET.read_text(encoding="utf-8")))
    assert ibans == {generator.TEST_IBAN}


def test_two_runs_give_the_same_report_and_a_perfect_model_gets_every_letter(monkeypatch):
    stacks = _sample()
    monkeypatch.setattr(quality_set, "render_sheet", _small_sheet())
    all_texts = [_page_texts(stack) for stack in stacks]
    reports = []
    for _ in range(2):
        texts = iter(all_texts)
        reports.append(
            run_quality_set(
                stacks,
                PerfectModel(stacks),
                "mock",
                read_pages=lambda _p, t=texts: next(t),
                clock=lambda: 0.0,
                workers=1,
            )
        )
    assert reports[0] == reports[1]
    assert render_markdown(reports[0]) == render_markdown(reports[1])
    assert reports[0]["overall"] == {"letters": 30, "correct": 30, "split_ok": 30, "naming_ok": 30}
    assert "30 of 30 letters" in render_markdown(reports[0])
    assert reports[0]["cost_usd"] >= 0.03


def test_wrong_pages_and_a_wrong_sender_each_cost_the_letter(perfect_reading):
    stacks, read_pages = perfect_reading
    chat = PerfectModel(stacks, wrong_sender="letter-001", one_piece=True)
    report = run_quality_set(stacks, chat, "mock", read_pages=read_pages, clock=lambda: 0.0, workers=1)
    # Stacks with separator sheets never ask the model, so only they are still divided.
    sheets = report["groups"]["sheets"]
    assert sheets["split_ok"] == sheets["letters"]
    assert report["groups"]["plain"]["split_ok"] == 0
    assert report["overall"]["naming_ok"] == 29
    assert report["overall"]["correct"] == sheets["letters"] - 1
    failure = next(item for item in report["failures"] if item["id"] == "letter-001")
    assert failure["split_ok"] and list(failure["wrong_fields"]) == ["absender"]


def test_failed_calls_are_counted_and_named_in_the_report():
    def broken(_messages, _model):
        raise TimeoutError

    stacks = load_set()[3:4]
    texts = _page_texts(stacks[0])
    report = run_quality_set(stacks, broken, "mock", read_pages=lambda _p: texts, clock=lambda: 0.0)
    assert report["overall"]["correct"] == 0
    assert report["failed_calls"] >= 5
    assert "calls failed** (TimeoutError)" in render_markdown(report)


def test_unreadable_pages_stop_the_run_instead_of_giving_a_zero():
    with pytest.raises(RuntimeError, match="no text"):
        run_quality_set(load_set()[3:4], lambda *_: "{}", "mock", read_pages=lambda _p: ["", ""])


def test_command_writes_both_reports(tmp_path, monkeypatch):
    stacks = load_set()[3:4]
    small = tmp_path / "set.json"
    small.write_text(json.dumps({"stacks": stacks}), encoding="utf-8")
    texts = _page_texts(stacks[0])
    monkeypatch.setattr("app.utils.extraction_evaluation.gateway_chat", lambda *_args: PerfectModel(stacks))
    monkeypatch.setattr(
        "app.utils.quality_set.run_quality_set",
        lambda chosen, chat, model, split: run_quality_set(chosen, chat, model, split, read_pages=lambda _p: texts),
    )
    monkeypatch.setenv("EVAL_AI_API_KEY", "test")
    out, markdown = tmp_path / "r.json", tmp_path / "r.md"
    args = ["eval", "quality-set", "--model", "mock", "--set", str(small), "--base-url", "https://gateway.example/v1"]
    result = CliRunner().invoke(cli, [*args, "--output", str(out), "--markdown", str(markdown)])
    assert result.exit_code == 0, result.output
    assert json.loads(out.read_text())["overall"]["correct"] == 5
    assert "5 of 5 letters" in markdown.read_text()

    def refused(_messages, _model):
        raise PermissionError

    # The report is still written, but a run with failed calls must not look like a success.
    monkeypatch.setattr("app.utils.extraction_evaluation.gateway_chat", lambda *_args: refused)
    result = CliRunner().invoke(cli, [*args, "--markdown", str(markdown)])
    assert result.exit_code == 1 and "does not count" in result.output
    assert "PermissionError" in markdown.read_text()
    monkeypatch.delenv("EVAL_AI_API_KEY")
    assert CliRunner().invoke(cli, args).exit_code == 1
