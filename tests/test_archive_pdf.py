"""Filed copies as PDF/A with a time stamp inside: what a person sees and copies must stay the same."""

import io
import shutil
import subprocess
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pikepdf
import pypdfium2
import pytest
from fontTools import agl
from fontTools.misc import eexec
from fontTools.misc.psCharStrings import T1CharString
from fpdf import FPDF
from fpdf.enums import TextMode
from pikepdf import pdfa
from PIL import Image, ImageDraw, ImageFont

from app.config import Settings, settings
from app.models import FileRecord
from app.tasks import embed_metadata_into_pdf as embed
from app.utils import archive_pdf, arrival_stamp
from app.utils.pdf_delivery import shrink_pdf
from app.utils.signed_pdf import is_signed
from tests.test_arrival_stamp import NOW, Authority
from tests.test_arrival_stamp import authority as authority  # noqa: PLC0414 - a fixture

FONT = Path(__file__).parents[1] / "app/data/letter/fonts/Inter-Regular.ttf"
TEXT = ["Stadtwerke Köln GmbH", "Ihre Kundennummer: 4711-0815", "Abschlag in Höhe von 84,20 EUR bis 15.02.2026"]

pytestmark = pytest.mark.unit
needs_ghostscript = pytest.mark.skipif(
    shutil.which("gs") is None or shutil.which("ocrmypdf") is None, reason="needs Ghostscript and OCRmyPDF"
)


def _pdfium_text(path: Path, _deadline: float) -> list[list[str]]:
    with pypdfium2.PdfDocument(path) as pdf:
        return [page.get_textpage().get_text_range().split() for page in pdf]


@pytest.fixture(autouse=True)
def _reader(monkeypatch: pytest.MonkeyPatch) -> None:
    """Let PDFium stand in for Poppler where that is not installed, as on the CI runners."""
    if shutil.which("pdftotext") is None:
        monkeypatch.setattr(archive_pdf, "_poppler_text", _pdfium_text)


@pytest.fixture()
def stamps(monkeypatch: pytest.MonkeyPatch, authority: Authority) -> Authority:
    monkeypatch.setattr(arrival_stamp, "_take_turn", lambda _wait: None)
    monkeypatch.setattr(arrival_stamp.requests, "post", authority.post)
    monkeypatch.setattr(settings, "arrival_stamp_enabled", True)
    authority.mode = "good"
    authority.requests.clear()
    return authority


def _letter(path: Path, *, embedded: bool = True, scan: bool = False) -> Path:
    """A letter; as a *scan* it is a picture with an invisible text on top."""
    pdf = FPDF(unit="pt")
    pdf.add_page(format=(595, 842))
    if embedded:
        pdf.add_font("Letter", fname=FONT)
    pdf.set_font("Letter" if embedded else "Helvetica", size=12)
    if scan:
        picture = Image.new("RGB", (1240, 1754), "white")
        font = ImageFont.truetype(str(FONT), 25)
        for number, line in enumerate(TEXT):
            ImageDraw.Draw(picture).text((100, 100 + number * 60), line, font=font, fill="black")
        pdf.image(picture, 0, 0, 595, 842)
        pdf.text_mode = TextMode.INVISIBLE
    for number, line in enumerate(TEXT):
        pdf.text(48, 60 + number * 28.8, line)
    pdf.output(path)
    return path


def _copied(path: Path) -> list[str]:
    with pypdfium2.PdfDocument(path) as document:
        return document[0].get_textpage().get_text_range().splitlines()


def _is_pdfa(path: Path) -> bool:
    with pikepdf.open(path) as document:
        # pikepdf does not judge forms, and the field with our time stamp is one. veraPDF accepts it (last test).
        findings = pdfa.check(document, "2b").findings
    return all(finding.rule == "pikepdf:schema-Catalog" and "/AcroForm" in finding.where for finding in findings)


def test_off_by_default() -> None:
    assert Settings.model_fields["archive_pdf_enabled"].default is False


@pytest.mark.parametrize("scan", [False, True])
def test_only_the_formal_parts_are_added(tmp_path: Path, scan: bool, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(archive_pdf, "_rebuild", lambda *_args: pytest.fail("no need to write the PDF anew"))
    source, target = _letter(tmp_path / "in.pdf", scan=scan), tmp_path / "out.pdf"
    archive_pdf.make_archive_pdf(source, target)
    assert _is_pdfa(target)
    assert _copied(target) == TEXT  # every line, every word, every space


@needs_ghostscript
@pytest.mark.parametrize("scan", [False, True])
def test_a_missing_font_is_embedded_and_the_text_stays(tmp_path: Path, scan: bool) -> None:
    source, target = _letter(tmp_path / "in.pdf", embedded=False, scan=scan), tmp_path / "out.pdf"
    archive_pdf.make_archive_pdf(source, target)
    assert _is_pdfa(target)
    assert _copied(target) == TEXT


@pytest.mark.skipif(not archive_pdf._FONT_FOLDER.is_dir(), reason="needs the free standard fonts")
def test_a_standard_font_is_embedded_without_ghostscript(tmp_path: Path) -> None:
    source, target = _letter(tmp_path / "in.pdf", embedded=False), tmp_path / "out.pdf"
    assert archive_pdf._add_formal_parts(source, target)
    archive_pdf._compare(source, target, time.monotonic() + 60)


def _tiny_type1(path: Path) -> None:
    """Write a Type 1 font that knows the WinAnsi letters as plain boxes, for machines without the free fonts."""
    outline = T1CharString(program=[0, 556, "hsbw", 100, "hmoveto", 300, "hlineto", 500, "vlineto", -300, "hlineto"])
    outline.program += ["closepath", "endchar"]
    outline.compile()
    code = eexec.encrypt(b"\0\0\0\0" + outline.bytecode, 4330)[0]
    names = [".notdef", *sorted({agl.UV2AGL[ord(c)] for c in bytes(range(32, 127)).decode()} | {"odieresis"})]
    glyphs = b"".join(b"/%s %d RD %s ND\n" % (name.encode(), len(code), code) for name in names)
    private = (
        b"dup /Private 8 dict dup begin\n/RD {string currentfile exch readstring pop} executeonly def\n"
        b"/ND {noaccess def} executeonly def\n/NP {noaccess put} executeonly def\n/BlueValues [] def\n"
        b"/password 5839 def\n/Subrs 1 array\ndup 0 %d RD %s NP\nND\n2 index /CharStrings %d dict dup begin\n%send\nend\n"
        b"readonly put\nnoaccess put\ndup /FontName get exch definefont pop\nmark currentfile closefile\n"
    ) % (len(code), code, len(names), glyphs)
    head = (
        b"%!PS-AdobeFont-1.0: Tiny 1.0\n9 dict begin\n/FontInfo 1 dict dup begin\n/ItalicAngle 0 def\nend readonly def\n"
        b"/FontName /Tiny def\n/PaintType 0 def\n/FontType 1 def\n/FontBBox {0 0 600 600} readonly def\n"
        b"/FontMatrix [0.001 0 0 0.001 0 0] readonly def\n/Encoding StandardEncoding def\ncurrentdict end\n"
        b"currentfile eexec\n"
    )
    tail = (b"0" * 64 + b"\n") * 8 + b"cleartomark\n"
    path.write_bytes(head + eexec.encrypt(b"\0\0\0\0" + private, 55665)[0] + tail)


@pytest.mark.parametrize("known", [True, False])
def test_only_a_standard_font_with_a_free_twin_is_embedded(
    tmp_path: Path, known: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(archive_pdf, "_FONT_FOLDER", tmp_path)
    if known:
        _tiny_type1(tmp_path / "NimbusSans-Regular.t1")
    target = tmp_path / "out.pdf"
    assert archive_pdf._add_formal_parts(_letter(tmp_path / "in.pdf", embedded=False), target) is known
    if known:
        assert _is_pdfa(target)
        with pikepdf.open(target) as pdf:
            (font,) = pdf.pages[0].Resources.Font.values()
            assert list(font.Widths)[:3] == [556, 556, 556]
            file = font.FontDescriptor.FontFile
            assert file.Length1 + file.Length2 + file.Length3 == len(file.read_bytes())


def test_entries_without_meaning_do_not_stop_the_light_way(tmp_path: Path) -> None:
    source, target = _letter(tmp_path / "in.pdf"), tmp_path / "out.pdf"
    with pikepdf.open(source, allow_overwriting_input=True) as pdf:
        page = pdf.pages[0].obj
        page.Trans, page.PieceInfo = pikepdf.Dictionary(S=pikepdf.Name.Fade), pikepdf.Dictionary()
        page["/AAPL:PPK"] = True
        for item in pdf.objects:
            if isinstance(item, pikepdf.Dictionary) and item.get("/Type") == "/FontDescriptor":
                item.CIDSet = pdf.make_stream(b"\xff")
        pdf.save(source)
    assert archive_pdf._add_formal_parts(source, target)
    assert _is_pdfa(target)
    archive_pdf._compare(source, target, time.monotonic() + 60)


def test_another_order_counts_only_when_both_readers_see_it(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path, copy = _letter(tmp_path / "a.pdf"), _letter(tmp_path / "b.pdf")
    texts = {path: [["Betrag", "12,50"]], copy: [["12,50", "Betrag"]]}
    monkeypatch.setattr(archive_pdf, "_poppler_text", lambda file, _deadline: texts[file])
    archive_pdf._compare(path, copy, time.monotonic() + 60)
    texts[copy] = [["Betrag", "12", ",50"]]
    with pytest.raises(archive_pdf.ArchiveError, match="words or spaces"):
        archive_pdf._compare(path, copy, time.monotonic() + 60)


def _with_pattern(path: Path) -> Path:
    """Fill a box with a pattern: allowed in PDF/A, but pikepdf cannot judge it."""
    with pikepdf.open(path, allow_overwriting_input=True) as pdf:
        pattern = pikepdf.Stream(pdf, b"0 0 10 10 re f")
        for key, value in {"Type": "/Pattern", "PatternType": 1, "PaintType": 1, "TilingType": 1}.items():
            pattern[f"/{key}"] = pikepdf.Name(value) if isinstance(value, str) else value
        pattern.BBox, pattern.XStep, pattern.YStep, pattern.Resources = [0, 0, 10, 10], 10, 10, pikepdf.Dictionary()
        page = pdf.pages[0]
        page.Resources.Pattern = pikepdf.Dictionary(P=pdf.make_indirect(pattern))
        page.contents_add(b"q /Pattern cs /P scn 50 50 100 100 re f Q")
        pdf.save(path)
    return path


@pytest.mark.parametrize("broken", [False, True])
def test_only_a_violation_refuses_what_ghostscript_wrote(
    tmp_path: Path, broken: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    written = tmp_path / "written.pdf"
    assert archive_pdf._add_formal_parts(_letter(tmp_path / "in.pdf"), written)
    _with_pattern(_letter(written, embedded=False) if broken else written)
    monkeypatch.setattr(archive_pdf.shutil, "which", lambda _name: "ocrmypdf")
    monkeypatch.setattr(
        archive_pdf.subprocess,
        "run",
        lambda command, **_options: SimpleNamespace(returncode=0, copied=shutil.copy(written, command[-1])),
    )
    target = tmp_path / "out.pdf"
    if broken:
        with pytest.raises(archive_pdf.ArchiveError, match="not valid PDF/A"):
            archive_pdf._rebuild(written, target, time.monotonic() + 60)
        assert not target.exists()
    else:
        archive_pdf._rebuild(written, target, time.monotonic() + 60)
        assert target.read_bytes() == written.read_bytes()


@pytest.mark.parametrize("change", ["spaces", "word", "look", "page"])
def test_a_result_that_differs_is_refused(tmp_path: Path, change: str, monkeypatch: pytest.MonkeyPatch) -> None:
    source, target = _letter(tmp_path / "in.pdf"), tmp_path / "out.pdf"
    lines = {"spaces": [TEXT[0].replace("Köln", "K öln"), *TEXT[1:]], "word": TEXT[:2]}.get(change, TEXT)

    def convert(_source: Path, result: Path) -> bool:
        pdf = FPDF(unit="pt")
        pdf.add_page(format=(595, 842))
        pdf.add_font("Letter", fname=FONT)
        pdf.set_font("Letter", size=12)
        if change == "look":
            pdf.set_text_color(255, 255, 255)
        for number, line in enumerate(lines):
            pdf.text(48, 60 + number * 28.8, line)
        if change == "page":
            pdf.add_page()
        pdf.output(result)
        return True

    monkeypatch.setattr(archive_pdf, "_add_formal_parts", convert)
    with pytest.raises(archive_pdf.ArchiveError, match="after the conversion"):
        archive_pdf.make_archive_pdf(source, target)
    assert not target.exists()


def test_the_stamp_lies_inside_and_the_file_is_still_pdfa(tmp_path: Path, stamps: Authority) -> None:
    path = _letter(tmp_path / "letter.pdf")
    done, note = archive_pdf.archive_in_place(path, wait=0)
    assert done and note == f"Filed as PDF/A with a time stamp of {NOW:%Y-%m-%d %H:%M:%S} UTC"
    assert _is_pdfa(path) and _copied(path) == TEXT
    assert len(stamps.requests) == 1
    assert [item.name for item in tmp_path.iterdir()] == ["letter.pdf"]

    from pyhanko.pdf_utils.reader import PdfFileReader

    (stamp,) = PdfFileReader(io.BytesIO(path.read_bytes())).embedded_timestamp_signatures
    assert stamp.compute_integrity_info() is None and stamp.docmdp_level is None
    token = stamp.signed_data["encap_content_info"]["content"].parsed
    assert token["message_imprint"]["hashed_message"].native == stamp.compute_digest()


def test_a_service_that_does_not_answer_does_not_stop_the_filing(tmp_path: Path, stamps: Authority) -> None:
    path = _letter(tmp_path / "letter.pdf")
    stamps.mode = "down"
    done, note = archive_pdf.archive_in_place(path, wait=0)
    assert done and "without a time stamp" in note
    assert _is_pdfa(path) and _copied(path) == TEXT


def test_no_request_while_time_stamps_are_off(
    tmp_path: Path, stamps: Authority, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "arrival_stamp_enabled", False)
    assert archive_pdf.archive_in_place(_letter(tmp_path / "letter.pdf"), wait=0) == (True, "Filed as PDF/A")
    assert not stamps.requests


def test_signed_files_forms_and_broken_files_stay_as_they_are(tmp_path: Path, stamps: Authority) -> None:
    signed = _letter(tmp_path / "signed.pdf")
    signed.write_bytes(signed.read_bytes() + b"\n% /ByteRange [0 1 2 3] /Contents <00>")
    form = _letter(tmp_path / "form.pdf")
    with pikepdf.open(form, allow_overwriting_input=True) as pdf:
        pdf.Root.AcroForm = pikepdf.Dictionary(Fields=[pdf.make_indirect(pikepdf.Dictionary(T="name", FT="/Tx"))])
        pdf.save(form)
    broken = tmp_path / "broken.pdf"
    broken.write_bytes(b"%PDF-1.4 nothing")
    for path in (signed, form, broken):
        before = path.read_bytes()
        done, _note = archive_pdf.archive_in_place(path, wait=0)
        assert not done and path.read_bytes() == before
    assert not stamps.requests


def test_our_own_stamp_is_no_signature_of_a_person(tmp_path: Path, stamps: Authority) -> None:
    """Such a copy may be made again, but one that somebody signed afterwards may not."""
    path = _letter(tmp_path / "letter.pdf")
    archive_pdf.archive_in_place(path, wait=0)
    assert b"/ByteRange" in path.read_bytes() and not is_signed(path)
    path.write_bytes(path.read_bytes() + b"\n% /ByteRange [0 1 2 3] /Contents <00>")
    assert is_signed(path)


@needs_ghostscript
def test_a_smaller_copy_carries_no_broken_stamp(tmp_path: Path, stamps: Authority) -> None:
    path = _letter(tmp_path / "letter.pdf", scan=True)
    archive_pdf.archive_in_place(path, wait=0)
    smaller = shrink_pdf(str(path), 10_000_000)
    assert smaller and b"/ByteRange" not in smaller


def test_split_parts_carry_no_broken_stamp(tmp_path: Path, stamps: Authority) -> None:
    from app.utils.file_splitting import split_pdf_by_size

    path = _letter(tmp_path / "letter.pdf")
    archive_pdf.archive_in_place(path, wait=0)
    for part in split_pdf_by_size(str(path), 10_000_000):
        assert b"/ByteRange" not in Path(part).read_bytes()


def test_requests_keep_their_distance(monkeypatch: pytest.MonkeyPatch) -> None:
    taken = iter([True, False, False, True])
    client = SimpleNamespace(set=lambda *_args, **options: next(taken) if options["px"] == 15000 else None)
    monkeypatch.setattr(arrival_stamp.redis.Redis, "from_url", lambda *_args, **_options: client)
    monkeypatch.setattr(arrival_stamp.time, "sleep", lambda _seconds: None)
    arrival_stamp._take_turn(0)
    with pytest.raises(arrival_stamp.NotYet):
        arrival_stamp._take_turn(0)
    arrival_stamp._take_turn(60)


@pytest.mark.parametrize("enabled", [True, False])
def test_the_filed_copy_is_the_archive_copy(
    tmp_path: Path, stamps: Authority, db_session, monkeypatch: pytest.MonkeyPatch, enabled: bool
) -> None:
    from sqlalchemy.orm import sessionmaker

    monkeypatch.setattr(settings, "workdir", str(tmp_path))
    monkeypatch.setattr(settings, "archive_pdf_enabled", enabled)
    monkeypatch.setattr(embed, "SessionLocal", sessionmaker(bind=db_session.get_bind()))
    (tmp_path / "tmp").mkdir()
    (tmp_path / "original").mkdir()
    working = _letter(tmp_path / "tmp" / "work.pdf")
    original = Path(shutil.copy(working, tmp_path / "original" / "original.pdf"))
    before = original.read_bytes()
    db_session.add(
        FileRecord(
            id=1,
            filehash="1",
            original_filename="scan.pdf",
            local_filename=str(working),
            original_file_path=str(original),
            file_size=1,
        )
    )
    db_session.commit()
    metadata = {"filename": "2026-01-07_Abschlag", "absender": "Stadtwerke Köln", "tags": ["Strom"]}
    with patch.object(embed.finalize_document_storage, "delay") as finalize:
        embed.embed_metadata_into_pdf.run(str(working), " ".join(TEXT), metadata, file_id=1)
    filed = Path(finalize.call_args.args[1])
    assert _is_pdfa(filed) is enabled
    assert (b"DocuElevateArrival" in filed.read_bytes()) is enabled
    assert original.read_bytes() == before
    with pikepdf.open(filed) as pdf:
        assert str(pdf.docinfo["/Author"]) == "Stadtwerke Köln"
    assert _copied(filed) == TEXT


@pytest.mark.skipif(shutil.which("verapdf") is None, reason="needs veraPDF")
@pytest.mark.parametrize("rebuilt", [False, pytest.param(True, marks=needs_ghostscript)])
def test_verapdf_agrees(tmp_path: Path, stamps: Authority, rebuilt: bool) -> None:
    path = _letter(tmp_path / "letter.pdf", scan=True)
    if rebuilt:
        _with_pattern(path)
    assert archive_pdf.archive_in_place(path, wait=0)[0]
    command = ["verapdf", "--format", "text", "--flavour", "2b", str(path)]
    assert subprocess.run(command, capture_output=True, check=False).stdout.startswith(b"PASS")  # noqa: S603, S607
