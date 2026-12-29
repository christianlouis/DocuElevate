"""What a person can do with the text of an own letter (#2062): bold, slanted, lists and simple tables.

The text stays plain text with a few signs in it: ``**bold**``, ``*slanted*``, ``- item``, ``1. item`` and
``| cell | cell |``. This module reads the signs. The page and the PDF get blocks of data, never markup, so nothing that a
person writes or pastes can run or load anything.
"""

from __future__ import annotations

import re
from typing import Any

#: What stands in the text where a detail is missing. Every such mark keeps the letter from being filed.
GAP = re.compile(r"\[[^\[\]\n]{1,40} fehlt\]")
MAX_COLUMNS = 8

#: A piece of a line: the text, whether it is a gap, and its style: ``b``, ``i``, both or none.
Run = tuple[str, bool, str]
#: ``kind`` is ``text`` (``lines``), ``bullets`` or ``numbers`` (``items``, ``start``) or ``table`` (``head``, ``rows``).
Block = dict[str, Any]

# A sign only counts next to a word: "5 * 3 * 2" and "a*b" stay as they are.
_BOLD = re.compile(r"(?<![\w*])\*\*(?=[^\s*])(.+?)(?<=[^\s])\*\*(?![\w*])")
_SLANTED = re.compile(r"(?<![\w*])\*(?=[^\s*])([^*]+?)(?<=[^\s])\*(?![\w*])")
_BULLET = re.compile(r"[-•*][ \t]+(?=\S)")
_NUMBER = re.compile(r"(\d{1,3})[.)][ \t]+(?=\S)")
_ROW = re.compile(r"\|.*\|")
_RULE = re.compile(r"\|(\s*:?-+:?\s*\|)+")


def pieces(text: str) -> list[tuple[str, bool]]:
    """Split *text* into its words and its gaps, for a page that marks the gaps."""
    parts, at = [], 0
    for gap in GAP.finditer(text):
        parts += [(text[at : gap.start()], False), (gap.group(0)[1:-1], True)]
        at = gap.end()
    return [part for part in [*parts, (text[at:], False)] if part[0]]


def _split(text: str, pattern: re.Pattern[str], sign: str) -> list[tuple[str, str]]:
    """Return the text without the signs of *pattern*, and which parts of it stood between them."""
    parts, at = [], 0
    for found in pattern.finditer(text):
        parts += [(text[at : found.start()], ""), (found.group(1), sign)]
        at = found.end()
    return [part for part in [*parts, (text[at:], "")] if part[0]]


def runs(line: str) -> list[Run]:
    """Return a line in pieces with their style."""
    return [
        (text, gap, bold + slanted)
        for thick, bold in _split(line, _BOLD, "b")
        for thin, slanted in _split(thick, _SLANTED, "i")
        for text, gap in pieces(thin)
    ]


def _plain_line(line: str) -> str:
    return _SLANTED.sub(r"\1", _BOLD.sub(r"\1", line))


def _kinds(lines: list[str]) -> list[str]:
    """Return what each line belongs to.

    One number alone starts no list, because "1. Januar" may well begin a line. Neither does one line with bars make a
    table.
    """
    kinds = ["bullets" if _BULLET.match(line) else "table" if _ROW.fullmatch(line) else "text" for line in lines]
    numbers = [int(found.group(1)) if (found := _NUMBER.match(line)) else None for line in lines]
    for at, number in enumerate(numbers):
        if number is None or kinds[at] != "text":
            continue
        before, after = (numbers[one] if 0 <= one < len(lines) else None for one in (at - 1, at + 1))
        if before == number - 1 or after == number + 1:
            kinds[at] = "numbers"
    for at, kind in enumerate(kinds):
        if kind == "table" and "table" not in (kinds[at - 1] if at else "", "".join(kinds[at + 1 : at + 2])):
            kinds[at] = "text"
    return kinds


def _table(lines: list[str]) -> list[list[str]]:
    rows = [
        [cell.strip() for cell in line[1:-1].split("|")][:MAX_COLUMNS] for line in lines if not _RULE.fullmatch(line)
    ]
    width = max((len(row) for row in rows), default=0)
    return [row + [""] * (width - len(row)) for row in rows]


def _groups(body: str, marks: bool) -> list[tuple[str, list[str]]]:
    """Return the text as groups of lines of one kind."""
    groups: list[tuple[str, list[str]]] = []
    for part in re.split(r"\n{2,}", body.strip()):
        if not part.strip():
            continue
        lines = [line.strip() for line in part.split("\n")] if marks else part.split("\n")
        for at, (kind, line) in enumerate(zip(_kinds(lines) if marks else ["text"] * len(lines), lines, strict=True)):
            number = _NUMBER.match(line) if kind == "numbers" else None
            goes_on = at > 0 and groups[-1][0] == kind
            if goes_on and number and int(number.group(1)) != int(_NUMBER.match(groups[-1][1][-1]).group(1)) + 1:  # type: ignore[union-attr]
                goes_on = False
            if goes_on:
                groups[-1][1].append(line)
            else:
                groups.append((kind, [line]))
    return groups


def blocks(body: str, marks: bool = True) -> list[Block]:
    """Return the text of a letter as blocks. Without *marks* the signs mean nothing, as in letters from before."""
    result: list[Block] = []
    for kind, lines in _groups(body, marks):
        if kind == "table" and (table := _table(lines)):
            cells = [[runs(cell) for cell in row] for row in table]
            result.append({"kind": kind, "head": cells[0], "rows": cells[1:]})
        elif kind == "bullets":
            result.append({"kind": kind, "items": [runs(_BULLET.sub("", line, count=1)) for line in lines]})
        elif kind == "numbers":
            start = int(_NUMBER.match(lines[0]).group(1))  # type: ignore[union-attr]
            items = [runs(_NUMBER.sub("", line, count=1)) for line in lines]
            result.append({"kind": kind, "start": start, "items": items})
        elif marks:
            result.append({"kind": "text", "lines": [runs(line) for line in lines]})
        else:
            result.append({"kind": "text", "lines": [[(*piece, "") for piece in pieces(line)] for line in lines]})
    return result


def plain(body: str, marks: bool = True) -> str:
    """Return the text as somebody would read it out, for the search."""
    if not marks:
        return body
    parts = []
    for kind, lines in _groups(body, marks):
        if kind == "table":
            shown = [", ".join(cell for cell in row if cell) for row in _table(lines)]
        elif kind == "bullets":
            shown = [_BULLET.sub("- ", line, count=1) for line in lines]
        else:
            shown = lines
        parts.append("\n".join(_plain_line(line) for line in shown))
    return "\n\n".join(parts)
