"""Until when a contract has to be cancelled (#2139): the computation alone."""

import datetime as dt

import pytest

from app.utils.contract_terms import Result, Terms, add_months, compute, withdraw_until

D = dt.date


@pytest.mark.unit
@pytest.mark.parametrize(
    ("terms", "today", "expected"),
    [
        # 12 months from 1 October, three months' notice: has to arrive by 30 June, ends on 30 September.
        (Terms(D(2026, 10, 1), 12, 3, "month", 12), D(2027, 1, 1), Result(D(2027, 6, 30), D(2027, 9, 30))),
        # The last day itself still counts, the day after belongs to the next year.
        (Terms(D(2026, 10, 1), 12, 3, "month", 12), D(2027, 6, 30), Result(D(2027, 6, 30), D(2027, 9, 30))),
        (Terms(D(2026, 10, 1), 12, 3, "month", 12), D(2027, 7, 1), Result(D(2028, 6, 30), D(2028, 9, 30))),
        # Without a renewal it runs on and can be cancelled at any time after the first term.
        (Terms(D(2024, 1, 15), 24, 1, "month"), D(2025, 6, 1), Result(D(2025, 12, 14), D(2026, 1, 14))),
        (Terms(D(2024, 1, 15), 24, 1, "month"), D(2026, 6, 1), Result(None, None, any_time=True)),
        (Terms(None, 0, 1, "month"), D(2027, 1, 1), Result(None, None, any_time=True)),
        (Terms(D(2027, 1, 1), 1, 2, "week", 1), D(2027, 1, 1), Result(D(2027, 1, 17), D(2027, 1, 31))),
        (Terms(D(2027, 1, 1), 1, 14, "day", 1), D(2027, 1, 1), Result(D(2027, 1, 17), D(2027, 1, 31))),
        # A start at the end of a month does not drift with every renewal.
        (Terms(D(2026, 1, 31), 1, 0, "day", 1), D(2026, 3, 15), Result(D(2026, 3, 30), D(2026, 3, 30))),
        # Not enough to compute anything.
        (Terms(D(2027, 1, 1), 12, None, None, 12), D(2027, 1, 1), None),
        (Terms(None, 12, 1, "month"), D(2027, 1, 1), None),
        (Terms(D(9999, 1, 1), 600, 1, "month"), D(2027, 1, 1), None),
    ],
)
def test_compute(terms, today, expected):
    assert compute(terms, today) == expected


@pytest.mark.unit
def test_months_and_withdrawal():
    assert add_months(D(2027, 1, 31), 1) == D(2027, 2, 28)
    assert add_months(D(2027, 3, 31), -1) == D(2027, 2, 28)
    assert withdraw_until(D(2027, 1, 1)) == D(2027, 1, 15)
    assert withdraw_until(None) is None
