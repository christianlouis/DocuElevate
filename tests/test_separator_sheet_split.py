"""Separator sheets split a stack scan exactly where they lie, without heuristics or AI."""

import json
from unittest.mock import patch

import pytest

from app.utils.document_boundaries import propose_separator_split

BODY = "Lorem ipsum dolor sit amet, consectetur adipiscing elit, sed do eiusmod tempor incididunt. " * 5


def _ranges(proposal) -> list[tuple[int, int]]:
    return [(p.start_page, p.end_page) for p in proposal.parts]


@pytest.mark.unit
class TestProposeSeparatorSplit:
    def test_no_separator_returns_none(self):
        assert propose_separator_split([BODY, BODY]) is None

    def test_splits_only_at_separators(self):
        # Page 3 looks like a new letter, but there is no separator before it: it stays with page 2.
        letter = f"Sehr geehrte Damen und Herren,\n{BODY}"
        pages = [BODY, BODY, "TRENNBLATT", BODY, letter, "TRENNBLATT", BODY]
        proposal = propose_separator_split(pages)
        assert _ranges(proposal) == [(0, 1), (3, 4), (6, 6)]
        assert proposal.skipped_pages == [2, 5]
        assert proposal.confidence == 1.0 and not proposal.needs_review
        assert [p.reason for p in proposal.parts] == ["first_page", "separator_sheet", "separator_sheet"]

    def test_duplex_backsides_and_leading_separator_are_dropped(self):
        # Duplex: every separator has a blank back; the stack starts with a separator.
        pages = ["TRENNBLATT", "", BODY, "", BODY, "TRENNBLATT", " ", BODY]
        proposal = propose_separator_split(pages)
        assert _ranges(proposal) == [(2, 4), (7, 7)]
        assert proposal.parts[0].pages == [2, 4]
        assert proposal.parts[0].reason == "separator_sheet"

    def test_trailing_separator_gives_a_single_document(self):
        proposal = propose_separator_split([BODY, BODY, "TRENNBLATT", ""])
        assert _ranges(proposal) == [(0, 1)]
        assert not proposal.is_split


@pytest.mark.unit
def test_analyse_pdf_trusts_separators_and_skips_ai(tmp_path):
    from app.tasks.document_split import analyse_pdf

    (tmp_path / "x.pdf").write_bytes(b"%PDF")
    pages = [BODY, "TRENNBLATT", BODY, "TRENNBLATT", BODY]
    with (
        patch("app.tasks.document_split.extract_page_texts", return_value=pages),
        patch("app.tasks.document_split.ai_split") as ai,
    ):
        values = analyse_pdf(str(tmp_path / "x.pdf"), use_ai=True, owner_allows_ai=True, ai_votes=2)
    ai.assert_not_called()
    assert values["status"] == "proposed"
    assert values["detail"] == "separator_sheets"
    assert values["confidence"] == 1.0
    parts = json.loads(values["parts"])["parts"]
    assert [(p["start_page"], p["end_page"]) for p in parts] == [(0, 0), (2, 2), (4, 4)]
