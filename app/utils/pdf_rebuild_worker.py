"""Rebuild the page list of a PDF whose end or directory is lost. Runs as its own process.

A PDF keeps its table of contents (cross-reference table, catalogue, page tree) at the end. A download or a mail
that broke off loses exactly that, while most pages are still in the file. qpdf and Ghostscript both need the page
tree, so they give up. This script looks at the objects themselves: it collects every page that is still there,
unpacks objects that lie in object streams, and writes a new PDF with a new page tree.

Usage: ``python -I pdf_rebuild_worker.py SOURCE TARGET``. Prints ``{"pages": n, "expected": m | null}``;
``expected`` is the page count the document once had, when that is known and higher.
No imports from ``app``: the file is hostile input, and the process gets no settings and no credentials.
"""

from __future__ import annotations

import io
import json
import re
import sys
from typing import Any

import pikepdf

MAX_SOURCE_BYTES = 300 * 1024 * 1024
MAX_EXPANDED_BYTES = 200 * 1024 * 1024
MAX_PAGES = 5000
MAX_MEMORY_BYTES = 3 * 1024 * 1024 * 1024
_MAX_OBJECT_NUMBER = 8_000_000
_MAX_TREE_DEPTH = 50
_A4 = [0, 0, 595, 842]
_INHERITED = ("/Resources", "/MediaBox", "/CropBox", "/Rotate")

_OBJECT = re.compile(rb"(?<!\d)(\d{1,7})[ \t\r\n\f\0]+(\d{1,5})[ \t\r\n\f\0]+obj(?![A-Za-z])")
_LINEARIZED_PAGES = re.compile(rb"/Linearized\b[^>]{0,200}?/N[ \t\r\n]+(\d{1,6})\b")
_SHOWS_TEXT = re.compile(rb"(?:Tj|TJ|['\"])\s")

ObjGen = tuple[int, int]


class CannotRebuildError(Exception):
    """The file holds no page that could be saved."""


def _open(data: bytes, extra: bytes, base: int) -> pikepdf.Pdf:
    """Open *data* as if it ended properly. The blank page only satisfies qpdf, which refuses a file without pages."""
    tail = (
        b"\nendstream\nendobj\n" + extra + b"%d 0 obj\n<</Type/Catalog/Pages %d 0 R>>\nendobj\n" % (base, base + 1)
        + b"%d 0 obj\n<</Type/Pages/Count 1/Kids[%d 0 R]>>\nendobj\n" % (base + 1, base + 2)
        + b"%d 0 obj\n<</Type/Page/Parent %d 0 R/MediaBox[0 0 9 9]>>\nendobj\n" % (base + 2, base + 1)
        + b"trailer\n<</Root %d 0 R/Size %d>>\nstartxref\n0\n%%%%EOF\n" % (base, base + 3)
    )  # fmt: skip
    return pikepdf.Pdf.open(io.BytesIO(data + tail), attempt_recovery=True, suppress_warnings=True)


def _packed_objects(pdf: pikepdf.Pdf, offsets: dict[int, int]) -> tuple[bytes, dict[int, int]]:
    """Write objects out of object streams as plain objects; the later version of an object wins."""
    newest: dict[int, tuple[int, bytes]] = {}
    total = 0
    for stream in pdf.objects:
        if not isinstance(stream, pikepdf.Stream) or stream.get("/Type") != "/ObjStm":
            continue
        try:
            raw = stream.read_bytes()
            count, first = int(stream.N), int(stream.First)
            header = [int(value) for value in raw[:first].split()[: 2 * count]]
        except (pikepdf.PdfError, ValueError, TypeError, AttributeError):
            continue  # this stream is damaged, the others may be fine
        total += len(raw)
        if total > MAX_EXPANDED_BYTES:
            raise CannotRebuildError
        host = offsets.get(stream.objgen[0], 0)
        pairs = list(zip(header[::2], header[1::2], strict=False))
        for index, (number, start) in enumerate(pairs):
            end = pairs[index + 1][1] if index + 1 < len(pairs) else len(raw) - first
            known = newest.get(number)
            if 0 < number < _MAX_OBJECT_NUMBER and host > offsets.get(number, -1) and (not known or host >= known[0]):
                newest[number] = (host, raw[first + start : first + end])
    parts = [b"%d 0 obj\n%s\nendobj\n" % (number, body) for number, (_host, body) in newest.items()]
    return b"".join(parts), {number: host for number, (host, _body) in newest.items()}


def _is(obj: Any, kind: str) -> bool:
    return isinstance(obj, pikepdf.Dictionary) and obj.get("/Type") == kind


def _tree_pages(node: pikepdf.Object, seen: set[ObjGen], depth: int = 0) -> list[pikepdf.Object]:
    """Return the pages below a surviving node of the page tree, in reading order."""
    pages: list[pikepdf.Object] = []
    kids = node.get("/Kids")
    if depth > _MAX_TREE_DEPTH or not isinstance(kids, pikepdf.Array):
        return pages
    for kid in kids:
        if not isinstance(kid, pikepdf.Dictionary) or kid.objgen in seen or kid.objgen == (0, 0):
            continue
        seen.add(kid.objgen)
        if _is(kid, "/Page"):
            pages.append(kid)
        elif _is(kid, "/Pages"):
            pages += _tree_pages(kid, seen, depth + 1)
    return pages


def _ordered_pages(pdf: pikepdf.Pdf, base: int, offsets: dict[int, int]) -> tuple[list[pikepdf.Object], int | None]:
    """Return the surviving pages in reading order and the page count the document once stated."""
    nodes = [obj for obj in pdf.objects if _is(obj, "/Pages") and obj.objgen[0] < base]
    loose = {obj.objgen: obj for obj in pdf.objects if _is(obj, "/Page") and obj.objgen[0] < base}
    node_ids = {node.objgen for node in nodes}

    def is_top(node: pikepdf.Object) -> bool:
        parent = node.get("/Parent")
        return not isinstance(parent, pikepdf.Dictionary) or parent.objgen not in node_ids

    def stated(node: pikepdf.Object) -> int:
        count = node.get("/Count")
        return count if isinstance(count, int) and 0 < count < 1_000_000 else 0

    seen: set[ObjGen] = set()
    groups: list[list[pikepdf.Object]] = []
    expected = 0
    for node in filter(is_top, nodes):
        pages = _tree_pages(node, seen)
        # A node without a parent is the root. Complete: pages outside it are older versions, not lost ones.
        if "/Parent" not in node:
            expected = max(expected, stated(node))
            if pages and len(pages) >= stated(node) > 0:
                return pages, len(pages)
        if pages:
            groups.append(pages)
    grouped = {page.objgen for pages in groups for page in pages}
    groups += [[page] for objgen, page in loose.items() if objgen not in grouped]
    # Without the page tree the order in the file is the best order there is.
    groups.sort(key=lambda pages: min(offsets.get(page.objgen[0], 0) for page in pages))
    return [page for pages in groups for page in pages], expected or None


def _has_content(page: pikepdf.Object) -> bool:
    """Return False when what the page shows was in the lost part of the file."""
    contents = page.get("/Contents")
    if contents is None:
        # pikepdf gives None both for "no entry" and for a reference into the lost part.
        return False
    streams = list(contents) if isinstance(contents, pikepdf.Array) else [contents]  # type: ignore[call-overload]
    drawn = b""
    for stream in streams:
        if isinstance(stream, pikepdf.Stream):
            try:
                drawn += stream.read_bytes() + b"\n"
            except pikepdf.PdfError:
                # The renderer copes with more damage than qpdf: keep the page.
                return True
    if not drawn.strip():
        return False
    if _SHOWS_TEXT.search(drawn):
        return True
    resources = page.get("/Resources")
    pictures = resources.get("/XObject") if isinstance(resources, pikepdf.Dictionary) else None
    if not isinstance(pictures, pikepdf.Dictionary) or not len(pictures.keys()):
        return True
    return any(isinstance(pictures.get(name), pikepdf.Stream) for name in pictures.keys())


def _adopt_inherited(page: pikepdf.Object) -> None:
    """Copy what the page inherited from its old parents, because it gets a new one."""
    node = page.get("/Parent")
    for _ in range(_MAX_TREE_DEPTH):
        if not isinstance(node, pikepdf.Dictionary):
            break
        for key in _INHERITED:
            if key not in page and node.get(key) is not None:
                page[key] = node[key]
        node = node.get("/Parent")
    if not isinstance(page.get("/MediaBox"), pikepdf.Array):
        page["/MediaBox"] = pikepdf.Array(_A4)


def rebuild(data: bytes) -> tuple[pikepdf.Pdf, int, int | None]:
    """Return a new PDF with the surviving pages, their number and the number the document once had."""
    if b"%PDF-" not in data[:1024] or b"/Encrypt" in data:
        raise CannotRebuildError  # without its directory an encrypted file cannot be decrypted
    offsets = {int(match[1]): match.start() for match in _OBJECT.finditer(data)}
    if not offsets:
        raise CannotRebuildError
    base = max(offsets) + 1
    with _open(data, b"", base) as first:
        extra, packed = _packed_objects(first, offsets)
    offsets |= packed
    base = max(offsets) + 1
    source = _open(data, extra, base)
    pages, expected = _ordered_pages(source, base, offsets)
    if linearized := _LINEARIZED_PAGES.search(data[:2048]):
        expected = max(expected or 0, int(linearized[1]))

    target = pikepdf.Pdf.new()
    for page in pages[:MAX_PAGES]:
        _adopt_inherited(page)
        if _has_content(page):
            for key in ("/Annots", "/B", "/StructParents"):  # may lead back to the whole old document
                if key in page:
                    del page[key]
            target.pages.append(pikepdf.Page(page))
    count = len(target.pages)
    if not count:
        raise CannotRebuildError
    return target, count, expected if expected and expected > count else None


def main(source: str, target: str) -> int:
    """Rebuild *source* into *target*; exit code 3 means that there is nothing to save."""
    try:
        import resource

        resource.setrlimit(resource.RLIMIT_AS, (MAX_MEMORY_BYTES, MAX_MEMORY_BYTES))
    except (ImportError, OSError, ValueError):
        pass  # not available on this system; the caller's timeout still applies
    with open(source, "rb") as handle:
        data = handle.read(MAX_SOURCE_BYTES + 1)
    if len(data) > MAX_SOURCE_BYTES:
        return 3
    try:
        pdf, pages, expected = rebuild(data)
        pdf.save(target)
    except (CannotRebuildError, pikepdf.PdfError, MemoryError, RecursionError):
        return 3
    print(json.dumps({"pages": pages, "expected": expected}))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1], sys.argv[2]))
