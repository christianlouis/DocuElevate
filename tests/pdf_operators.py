"""Helpers for tests that read the operators of a PDF page."""

from collections.abc import Iterable
from typing import Any


def modes_of_shown_text(operators: Iterable[tuple[Any, bytes]]) -> list[int]:
    """Return the text rendering mode in force at each piece of shown text; 3 is invisible.

    Counting the ``Tr`` operators is not enough: fpdf2 2.9.1 and later switch back to 0 after each piece.
    """
    mode, saved, shown = 0, [], []
    for args, operator in operators:
        if operator == b"q":
            saved.append(mode)
        elif operator == b"Q":
            mode = saved.pop()
        elif operator == b"Tr":
            mode = int(args[0])
        elif operator in (b"Tj", b"TJ", b"'", b'"'):
            shown.append(mode)
    return shown
