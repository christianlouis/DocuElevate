"""Which mail comes regularly and which letter is missing (#1947). All senders are invented."""

import datetime as dt
import random

import pytest

from app.utils.regular_rules import RHYTHMS, Letter, missing_letters, read_letter, rhythm_of

pytestmark = pytest.mark.unit

TODAY = dt.date(2026, 6, 20)
STEP = {name: round(rhythm.step) for name, rhythm in RHYTHMS.items()}


def _day(days_ago: int) -> dt.date:
    return TODAY - dt.timedelta(days=days_ago)


class Archive:
    """The letters of one person."""

    def __init__(self) -> None:
        self.letters: list[Letter] = []

    def add(self, days_ago: int, title: str, sender: str = "Stadtwerke Musterstadt GmbH", **metadata) -> None:
        day = _day(days_ago)
        dated = metadata.pop("dated", True)
        details = {"title": title, "correspondent": sender, **metadata}
        details["filename"] = f"{day}_{title}" if dated else title
        self.letters.append(read_letter(len(self.letters) + 1, details, day))

    def series(self, title: str, rhythm: str, count: int, last: int, sender: str = "Stadtwerke Musterstadt GmbH"):
        for number in range(count):
            self.add(last + number * STEP[rhythm], title, sender)
        return self

    def missing(self, today: dt.date = TODAY, ended: tuple[str, ...] = ()) -> list[tuple[str, str]]:
        return [(one.last.title, one.rhythm) for one in missing_letters(self.letters, today, ended)]


def _archive(title="Rechnung Strom", rhythm="monthly", count=5, last=55) -> Archive:
    archive = Archive().series(title, rhythm, count, last)
    archive.add(1, "Arztbrief", "Praxis Beispiel")  # something newer was filed
    return archive


@pytest.mark.parametrize(
    ("title", "rhythm", "count", "last"),
    [
        ("Rechnung Strom", "monthly", 4, 55),
        ("Beitragsrechnung", "quarterly", 4, 125),
        ("Vereinsbrief", "yearly", 3, 430),
        ("Nebenkostenabrechnung", "yearly", 2, 430),
        ("Jahresrechnung Strom", "yearly", 2, 430),
        ("Lohnsteuerbescheinigung 2024", "yearly", 2, 430),
    ],
)
def test_a_missing_letter_is_found(title: str, rhythm: str, count: int, last: int) -> None:
    assert _archive(title, rhythm, count, last).missing() == [(title, rhythm)]


@pytest.mark.parametrize(
    ("title", "rhythm", "count", "last"),
    [
        ("Rechnung Strom", "monthly", 3, 55),  # too few
        ("Vereinsbrief", "yearly", 2, 430),  # two letters are enough for known kinds only
        ("Rechnung Strom", "monthly", 5, 45),  # still time
        ("Rechnung Strom", "monthly", 5, 120),  # an old story
        ("Nutzungsbedingungen", "monthly", 5, 55),  # nobody waits for them
        ("Angebot Heizung", "monthly", 5, 55),
    ],
)
def test_no_hint(title: str, rhythm: str, count: int, last: int) -> None:
    assert _archive(title, rhythm, count, last).missing() == []


def test_a_bank_statement_is_not_awaited() -> None:
    archive = Archive()
    for number in range(5):
        archive.add(55 + 30 * number, "Kontoauszug", "Musterbank", document_type="Kontoauszug")
    archive.add(1, "Arztbrief", "Praxis Beispiel")
    assert archive.missing() == []


def test_nothing_newer_was_filed() -> None:
    assert Archive().series("Rechnung Strom", "monthly", 5, 55).missing() == []


def test_irregular_mail_is_no_series() -> None:
    archive = Archive()
    for days_ago in (55, 60, 130, 145, 300, 420):
        archive.add(days_ago, "Rechnung", "Handwerk Beispiel")
    archive.add(1, "Arztbrief", "Praxis Beispiel")
    assert archive.missing() == []


def test_a_skipped_letter_and_a_moved_date_do_not_break_the_rhythm() -> None:
    start = TODAY
    gaps = [30, 33, 61, 28, 31]
    days = [start]
    for gap in gaps:
        days.append(days[-1] + dt.timedelta(days=gap))
    assert rhythm_of(days, "rechnung") == "monthly"
    assert rhythm_of([days[0], days[0] + dt.timedelta(days=330), days[0] + dt.timedelta(days=760)], "x") == "yearly"


def test_a_copy_is_not_a_second_letter() -> None:
    archive = _archive()
    archive.add(54, "Rechnung Strom")
    archive.add(85, "Rechnung Strom")
    assert archive.missing() == [("Rechnung Strom", "monthly")]


@pytest.mark.parametrize(
    ("title", "sender", "extra"),
    [
        ("Rechnung Strom Mai", "Stadtwerke Musterstadt GmbH", {}),
        ("Schreiben vom Kundendienst", "Stadtwerke Musterstadt GmbH", {}),  # another title
        ("Rechnung", "Stadtwerke Musterstadt Vertrieb", {}),  # a longer name
        ("Rechnung", "Unknown", {}),  # no name at all
        ("Rechnung", "SWM", {"absender": "Stadtwerke Musterstadt GmbH"}),  # only one of the two names fits
        ("Rechnung Strom", "Stadtwerke Musterstadt GmbH", {"dated": False}),  # no date was read
    ],
)
def test_the_letter_is_there_under_another_name(title: str, sender: str, extra: dict) -> None:
    archive = _archive()
    archive.add(24, title, sender, **extra)
    assert archive.missing() == []


def test_a_similar_name_is_another_sender() -> None:
    archive = Archive().series("Grundsteuerbescheid", "yearly", 3, 430, "Stadt Musterstadt")
    archive.add(60, "Grundsteuerbescheid", "Stadt Beispielheim")
    archive.add(1, "Arztbrief", "Praxis Beispiel")
    assert archive.missing() == [("Grundsteuerbescheid", "yearly")]


def test_a_termination_or_an_ended_contract_explains_the_gap() -> None:
    archive = _archive()
    assert archive.missing(ended=("stadtwerkemusterstadt",)) == []
    archive.add(50, "Kündigungsbestätigung")
    assert archive.missing() == []


def test_a_bill_and_its_receipt_are_one_hint() -> None:
    archive = _archive().series("Zahlungsbeleg", "monthly", 5, 55)
    assert len(archive.missing()) == 1


def test_letters_of_the_future_and_an_empty_archive() -> None:
    assert missing_letters([], TODAY) == []
    archive = Archive().series("Rechnung Strom", "monthly", 5, 55)
    archive.add(-300, "Arztbrief", "Praxis Beispiel")  # a misread year is not "something newer"
    assert archive.missing() == []


def _household(rng: random.Random) -> tuple[Archive, set[str], int]:
    """Two years of invented mail with small shifts; returns the archive, the titles that stopped, and all series."""
    archive, stopped = Archive(), set()
    kinds = [("Gehaltsabrechnung", "monthly"), ("Rechnung", "monthly"), ("Beitragsrechnung", "quarterly")]
    for number, (title, rhythm) in enumerate(kinds * 2):
        sender = f"Absender{chr(97 + number)} Beispiel"
        gone = rng.random() < 0.3
        last = STEP[rhythm] + RHYTHMS[rhythm].wait + 5 if gone else rng.randint(1, STEP[rhythm])
        for count in range(730 // STEP[rhythm]):
            archive.add(last + count * STEP[rhythm] + rng.randint(-2, 2), title, sender)
        if gone:
            stopped.add(sender)
    for _ in range(60):
        archive.add(rng.randint(1, 730), rng.choice(["Rechnung", "Information"]), f"Laden{rng.randint(1, 9)} Muster")
    archive.add(0, "Arztbrief", "Praxis Beispiel")
    return archive, stopped, len(kinds) * 2


def test_invented_households() -> None:
    """Every stopped series is found, and hardly anything else is named."""
    rng = random.Random(1947)  # noqa: S311 - invented letters
    wrong = right = expected = 0
    for _ in range(40):
        archive, stopped, _all = _household(rng)
        named = {one.last.sender for one in missing_letters(archive.letters, TODAY)}
        right += len(named & stopped)
        wrong += len(named - stopped)
        expected += len(stopped)
    assert expected > 40
    assert right / expected > 0.9
    assert wrong <= 2
