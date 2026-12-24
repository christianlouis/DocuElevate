"""Tests for page OCR and the AI boundary decision (#1355 part 2)."""

import json
import subprocess
from unittest.mock import MagicMock, patch

import pytest

from app.models import FileRecord
from app.utils import split_ai
from app.utils.split_ai import AISplitResult, build_messages, parse_response

BODY = "Wir bestätigen den Eingang Ihrer Unterlagen und melden uns in Kürze bei Ihnen. " * 4


def _answer(docs, separators=None):
    return json.dumps({"documents": docs, "separator_pages": separators or []})


def _doc(first, last, kind="Brief", confidence=0.9):
    return {"first_page": first, "last_page": last, "kind": kind, "confidence": confidence}


@pytest.mark.unit
class TestParseResponse:
    def test_valid_answer_with_fences_and_separator(self):
        raw = "```json\n" + _answer([_doc(1, 2), _doc(4, 4, confidence=0.7)], separators=[3]) + "\n```"
        result = parse_response(raw, 4)
        assert result.parts == [(0, 1), (3, 3)]
        assert result.separator_pages == [2]
        assert result.kinds == ["Brief", "Brief"]
        assert result.confidence == 0.7

    def test_documents_are_sorted(self):
        result = parse_response(_answer([_doc(3, 3), _doc(1, 2)]), 3)
        assert result.parts == [(0, 1), (2, 2)]

    @pytest.mark.parametrize(
        "raw",
        [
            "no json here",
            _answer([_doc(1, 2)]),  # page 3 missing
            _answer([_doc(1, 2), _doc(2, 3)]),  # overlap
            _answer([_doc(1, 4)]),  # out of range
            _answer([_doc(2, 1), _doc(3, 3)]),  # reversed
            _answer([]),
        ],
    )
    def test_invalid_answers_raise(self, raw):
        with pytest.raises(ValueError):
            parse_response(raw, 3)

    def test_bad_confidence_falls_back(self):
        result = parse_response(_answer([{"first_page": 1, "last_page": 1, "confidence": "hoch"}]), 1)
        assert result.confidences == [0.5]

    def test_to_dict(self):
        result = AISplitResult(parts=[(0, 1), (2, 2)], kinds=["A"], confidences=[0.9], model="m")
        data = result.to_dict()
        assert data["decided_by"] == "ai"
        assert data["parts"][1]["pages"] == [2]
        assert data["parts"][1]["kind"] == ""
        assert data["parts"][1]["confidence"] is None
        assert AISplitResult(parts=[(0, 0)]).confidence == 1.0


@pytest.mark.unit
class TestPrompt:
    def test_build_messages_numbers_pages_and_shortens(self):
        long_page = "Kopf " * 400 + "ENDE"
        messages = build_messages(["Erste Seite", "", long_page], [(0, 1), (2, 2)])
        user = messages[1]["content"]
        assert "=== PAGE 1 ===" in user and "=== PAGE 3 ===" in user
        assert "(no text)" in user
        assert "1-2, 3-3" in user
        assert "[…]" in user and "ENDE" in user
        assert "has 3 pages" in user

    def test_build_messages_without_rule_parts(self):
        assert "suggested these documents (first-last page): none" in build_messages(["a"], [])[1]["content"]

    def test_split_model_order(self):
        with patch.object(split_ai, "settings") as s:
            s.split_ai_model, s.ai_model, s.openai_model = "special", "ai", "oa"
            assert split_ai.split_model() == "special"
            s.split_ai_model = None
            assert split_ai.split_model() == "ai"
            s.ai_model = None
            assert split_ai.split_model() == "oa"

    def test_ai_split_calls_provider(self):
        provider = MagicMock()
        provider.chat_completion.return_value = _answer([_doc(1, 1), _doc(2, 2)])
        with patch("app.utils.ai_provider.get_ai_provider", return_value=provider):
            result = split_ai.ai_split(["a", "b"], [(0, 1)], model="m1")
        assert result.parts == [(0, 0), (1, 1)]
        assert result.model == "m1"
        assert provider.chat_completion.call_args.kwargs["model"] == "m1"


@pytest.mark.unit
class TestPageOcr:
    def _pdf(self, tmp_path, pages):
        from pypdf import PdfWriter

        writer = PdfWriter()
        for _ in range(pages):
            writer.add_blank_page(width=200, height=200)
        path = tmp_path / "scan.pdf"
        with open(path, "wb") as fh:
            writer.write(fh)
        return str(path)

    def test_reads_every_page(self, tmp_path):
        path = self._pdf(tmp_path, 2)

        def fake_run(cmd, **kwargs):
            if cmd[0] == "pdftoppm":
                open(cmd[-1] + ".png", "wb").close()
                return subprocess.CompletedProcess(cmd, 0, b"", b"")
            assert kwargs["env"]["OMP_THREAD_LIMIT"] == "1"  # several scans are read side by side
            return subprocess.CompletedProcess(cmd, 0, f"Text {cmd[1].split('/')[-1]}", "")

        with patch("app.utils.split_ai.subprocess.run", side_effect=fake_run):
            texts = split_ai.ocr_page_texts(path)
        assert texts == ["Text p1.png", "Text p2.png"]

    def test_page_that_lay_upside_down_is_read_again(self, tmp_path):
        good = "Die Rechnung ist von der Firma und wir danken für den Auftrag. Bitte zahlen Sie bis zum Ende. " * 4
        answers = {"3": "uapuej xqzt vbnk plmw jhgf wxcv " * 8, "1": good}
        modes = []

        def fake_run(cmd, **kwargs):
            if cmd[0] == "pdftoppm":
                open(cmd[-1] + ".png", "wb").close()
                return subprocess.CompletedProcess(cmd, 0, b"", b"")
            modes.append(cmd[-1])
            return subprocess.CompletedProcess(cmd, 0, answers[cmd[-1]], "")

        with patch("app.utils.split_ai.subprocess.run", side_effect=fake_run):
            assert split_ai.ocr_page_texts(self._pdf(tmp_path, 1)) == [good]
            assert modes == ["3", "1"]
            modes.clear()
            answers["3"] = good  # a page that can be read costs only one run
            split_ai.ocr_page_texts(self._pdf(tmp_path, 1))
            assert modes == ["3"]

    def test_missing_image_and_errors_give_empty_text(self, tmp_path):
        path = self._pdf(tmp_path, 2)
        calls = iter([subprocess.CompletedProcess([], 1, b"", b""), subprocess.TimeoutExpired("pdftoppm", 1)])

        def fake_run(cmd, **kwargs):
            item = next(calls)
            if isinstance(item, Exception):
                raise item
            return item

        with patch("app.utils.split_ai.subprocess.run", side_effect=fake_run):
            assert split_ai.ocr_page_texts(path) == ["", ""]

    def test_too_many_pages(self, tmp_path):
        path = self._pdf(tmp_path, 3)
        with pytest.raises(ValueError, match="too_many_pages:3"):
            split_ai.ocr_page_texts(path, max_pages=2)


@pytest.mark.unit
class TestAnalyseFileWithAi:
    def _rec(self, tmp_path):
        (tmp_path / "x.pdf").write_bytes(b"%PDF")
        return FileRecord(id=7, filehash="h", file_size=1, processed_file_path=str(tmp_path / "x.pdf"))

    def _pages(self):
        return [
            f"Stadtwerke\n10115 Berlin\n03.11.2026\nSehr geehrte Damen und Herren,\n{BODY}\nMit freundlichen Grüßen",
            f"Finanzamt\n20095 Hamburg\n05.11.2026\nSehr geehrter Herr Muster,\n{BODY}\nMit freundlichen Grüßen",
        ]

    def test_ocr_fallback_then_rules(self, tmp_path):
        from app.tasks.document_split import analyse_file

        with (
            patch("app.tasks.document_split.extract_page_texts", return_value=["", ""]),
            patch("app.tasks.document_split.ocr_page_texts", return_value=self._pages()) as ocr,
        ):
            values = analyse_file(self._rec(tmp_path), use_ai=False)
        ocr.assert_called_once()
        assert values["detail"] == "page_ocr"
        assert values["part_count"] == 2

    def test_ocr_without_text(self, tmp_path):
        from app.tasks.document_split import analyse_file

        with (
            patch("app.tasks.document_split.extract_page_texts", return_value=["", ""]),
            patch("app.tasks.document_split.ocr_page_texts", return_value=["", ""]),
        ):
            assert analyse_file(self._rec(tmp_path))["detail"] == "no_text_after_ocr"

    @pytest.mark.parametrize(
        ("docs", "status", "parts"),
        [
            ([_doc(1, 1), _doc(2, 2)], "proposed", 2),
            ([_doc(1, 2)], "single", 1),
            ([_doc(1, 1, confidence=0.3), _doc(2, 2)], "needs_review", 2),
        ],
    )
    def test_ai_decides(self, tmp_path, docs, status, parts):
        from app.tasks.document_split import analyse_file

        result = parse_response(_answer(docs), 2)
        result.model = "m"
        with (
            patch("app.tasks.document_split.extract_page_texts", return_value=self._pages()),
            patch("app.tasks.document_split.ai_split", return_value=result) as ai,
        ):
            values = analyse_file(self._rec(tmp_path), use_ai=True)
        ai.assert_called_once()
        assert values["status"] == status
        assert values["part_count"] == parts
        assert values["detail"] == "ai"
        stored = json.loads(values["parts"])
        assert stored["decided_by"] == "ai" and "rules" in stored

    @pytest.mark.parametrize(
        ("second", "status", "detail"),
        [
            ([_doc(1, 1), _doc(2, 2)], "proposed", "ai"),
            ([_doc(1, 2)], "needs_review", "ai_disagree"),
            (None, "needs_review", "ai_disagree"),
        ],
    )
    def test_ai_votes_must_agree(self, tmp_path, second, status, detail):
        from app.tasks.document_split import analyse_pdf

        first = parse_response(_answer([_doc(1, 1), _doc(2, 2)]), 2)
        answers = [first, parse_response(_answer(second), 2) if second else ValueError("bad")]
        (tmp_path / "x.pdf").write_bytes(b"%PDF")
        with (
            patch("app.tasks.document_split.extract_page_texts", return_value=self._pages()),
            patch("app.tasks.document_split.ai_split", side_effect=answers) as ai,
        ):
            values = analyse_pdf(str(tmp_path / "x.pdf"), use_ai=True, owner_allows_ai=True, ai_votes=2)
        assert ai.call_count == 2
        assert values["status"] == status
        assert values["detail"] == detail
        if second:
            assert len(json.loads(values["parts"])["votes"]) == 2

    def test_ai_failure_keeps_rules_and_asks_for_review(self, tmp_path):
        from app.tasks.document_split import analyse_file

        with (
            patch("app.tasks.document_split.extract_page_texts", return_value=self._pages()),
            patch("app.tasks.document_split.ai_split", side_effect=ValueError("pages_not_covered")),
        ):
            values = analyse_file(self._rec(tmp_path), use_ai=True)
        assert values["status"] == "needs_review"
        assert values["detail"] == "ai_failed:ValueError"

    def test_ai_not_called_for_clear_single_document(self, tmp_path):
        from app.tasks.document_split import analyse_file

        pages = [
            f"Stadtwerke\n10115 Berlin\nSeite 1 von 2\nSehr geehrte Damen und Herren,\n{BODY}",
            f"Stadtwerke\nSeite 2 von 2\n{BODY}\nMit freundlichen Grüßen",
        ]
        with (
            patch("app.tasks.document_split.extract_page_texts", return_value=pages),
            patch("app.tasks.document_split.ai_split") as ai,
        ):
            values = analyse_file(self._rec(tmp_path), use_ai=True)
        ai.assert_not_called()
        assert values["status"] == "single"

    def test_setting_switches_ai_on(self, tmp_path):
        from app.tasks.document_split import analyse_file

        with (
            patch("app.tasks.document_split.extract_page_texts", return_value=self._pages()),
            patch("app.tasks.document_split.ai_split", side_effect=ValueError("x")) as ai,
            patch("app.tasks.document_split.settings") as mock_settings,
        ):
            mock_settings.split_ai_review_enabled = True
            analyse_file(self._rec(tmp_path))
        ai.assert_called_once()
