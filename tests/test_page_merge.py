"""Proposals to merge single-page scans of one document (#1394): the detection rules."""

from datetime import datetime, timedelta

import pytest

from app.utils.page_merge import NUMBERED_CONFIDENCE, WEAK_CONFIDENCE, MergeCandidate, propose_merges

_T0 = datetime(2026, 12, 1, 9, 0, 0)
_GROUP = ("anna", None, None, False, 7)
_HEAD = "Stadtwerke Musterstadt GmbH\nKundenservice Energie\nPostfach 1234 Musterstadt\n"


def _page(file_id: int, minute: int, body: str, group=_GROUP) -> MergeCandidate:
    return MergeCandidate(file_id=file_id, created_at=_T0 + timedelta(minutes=minute), group=group, text=body)


def _letter_pages() -> list[str]:
    first = (
        _HEAD + "Herrn Max Muster\nHauptstr. 1\n12345 Musterstadt\n\n01.12.2026\n\nBetreff: Jahresabrechnung\n\n"
        "Sehr geehrter Herr Muster,\n\nanbei Ihre Jahresabrechnung für den Zeitraum 2026. " * 2 + "\n\nSeite 1 von 3"
    )
    second = _HEAD + "Verbrauchsübersicht und Zählerstände für das Abrechnungsjahr. " * 6 + "\n\nSeite 2 von 3"
    third = (
        _HEAD + "Bitte überweisen Sie den Betrag bis zum 15.01.2027. " * 4 + "\n\nMit freundlichen Grüßen\n"
        "Ihre Stadtwerke\n\nSeite 3 von 3"
    )
    return [first, second, third]


@pytest.mark.unit
def test_three_numbered_pages_are_one_document_in_page_order():
    pages = _letter_pages()
    # Arrive out of order by id, in scan order by time.
    candidates = [_page(30, 0, pages[0]), _page(10, 1, pages[1]), _page(20, 2, pages[2])]
    proposals = propose_merges(candidates)
    assert len(proposals) == 1
    assert proposals[0].file_ids == [30, 10, 20]
    assert proposals[0].confidence == NUMBERED_CONFIDENCE
    assert proposals[0].reasons == ["page_numbering_continues"]


@pytest.mark.unit
def test_two_unrelated_letters_scanned_one_after_another_are_not_merged():
    one = (
        "Versicherung AG\nSchadenabteilung\nAllee 5\n\n12345 Musterstadt\n02.12.2026\nBetreff: Ihr Schaden\n\n"
        "Sehr geehrte Frau Muster,\nwir haben Ihren Schaden geprüft. "
        * 3
        + "\nMit freundlichen Grüßen\nIhre Versicherung"
    )
    two = (
        "Finanzamt Musterstadt\nSteuernummer 12/345/67890\nAmtsweg 1\n\n12345 Musterstadt\n03.12.2026\n"
        "Betreff: Bescheid\n\nSehr geehrter Herr Muster,\nIhr Bescheid liegt bei. " * 3 + "\nMit freundlichen Grüßen"
    )
    assert propose_merges([_page(1, 0, one), _page(2, 1, two)]) == []


@pytest.mark.unit
def test_other_owner_or_way_in_or_long_gap_is_never_merged():
    pages = _letter_pages()
    other = ("ben", None, None, False, 7)
    assert propose_merges([_page(1, 0, pages[0]), _page(2, 1, pages[1], group=other)]) == []
    assert propose_merges([_page(1, 0, pages[0]), _page(2, 60, pages[1])]) == []


@pytest.mark.unit
def test_unnumbered_continuation_under_the_same_letterhead_is_proposed_with_low_confidence():
    first = (
        _HEAD
        + "12345 Musterstadt\n01.12.2026\nBetreff: Vertrag\n\nSehr geehrter Herr Muster,\n"
        + "wir bestätigen die Änderung Ihres Vertrags. " * 5
    )
    second = _HEAD + "Die neuen Preise gelten ab dem 1. Januar. " * 5 + "\nMit freundlichen Grüßen\nIhre Stadtwerke"
    proposals = propose_merges([_page(1, 0, first), _page(2, 1, second)])
    assert [p.file_ids for p in proposals] == [[1, 2]]
    assert proposals[0].confidence == WEAK_CONFIDENCE


@pytest.mark.unit
def test_numbering_that_restarts_ends_the_run():
    pages = _letter_pages()
    restart = pages[0].replace("Seite 1 von 3", "Seite 1 von 2")
    proposals = propose_merges([_page(1, 0, pages[0]), _page(2, 1, restart)])
    assert proposals == []
