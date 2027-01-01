"""The text render mode each string of a PDF page is drawn with."""

from typing import Any

INVISIBLE = 3


def modes_of_strings(operations: list[tuple[list[Any], bytes]]) -> list[int]:
    """Return the render mode in force at every ``Tj``, however often a library sets or resets it in between."""
    mode, saved, found = 0, [], []
    for args, operator in operations:
        if operator == b"q":
            saved.append(mode)
        elif operator == b"Q":
            mode = saved.pop()
        elif operator == b"Tr":
            mode = int(args[0])
        elif operator == b"Tj":
            found.append(mode)
    return found
