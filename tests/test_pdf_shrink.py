"""Bounded Ghostscript work and dedicated-queue delivery copies."""

import subprocess
from pathlib import Path
from unittest.mock import Mock, patch

import pytest

from app.tasks.prepare_delivery_copy import prepare_delivery_copy
from app.utils.pdf_delivery import shrink_pdf


@pytest.mark.parametrize(("sizes", "expected"), [([50], 50), ([120, 75], 75), ([120, 110], 0)])
def test_profiles_share_deadline(tmp_path: Path, sizes: list[int], expected: int) -> None:
    source = tmp_path / "input.pdf"
    source.write_bytes(b"x" * 250)
    attempts = iter(sizes)

    def convert(command: list[str], **kwargs) -> subprocess.CompletedProcess:
        assert all(arg in command for arg in ["-dSAFER", "-dQUIET", "-dBATCH", "-dNOPAUSE", "-sDEVICE=pdfwrite"])
        target = next(arg.split("=", 1)[1] for arg in command if arg.startswith("-sOutputFile="))
        Path(target).write_bytes(b"y" * next(attempts))
        return subprocess.CompletedProcess(command, 0)

    with (
        patch("app.utils.pdf_repair.subprocess.run", side_effect=convert) as run,
        # Only the name in this module: on the real clock, a thread of another test may take one of the three values.
        patch("app.utils.pdf_delivery.time", Mock(monotonic=Mock(side_effect=[0, 1, 150]))),
    ):
        result = shrink_pdf(str(source), 100)
    assert result == (b"y" * expected or None)
    assert source.read_bytes() == b"x" * 250
    assert [c.kwargs["timeout"] for c in run.call_args_list] == [239, 90][: len(sizes)]
    assert [c.args[0][2] for c in run.call_args_list] == ["-dPDFSETTINGS=/ebook", "-dPDFSETTINGS=/screen"][: len(sizes)]


@pytest.mark.parametrize("error", [FileNotFoundError(), subprocess.TimeoutExpired("gs", 240)])
def test_tool_failure(tmp_path: Path, error: Exception) -> None:
    source = tmp_path / "file.pdf"
    source.write_bytes(b"x" * 401)
    with patch("app.utils.pdf_repair.subprocess.run", side_effect=error) as run:
        assert shrink_pdf(str(source), 100) is None
        run.assert_called_once()
        assert "-dPDFSETTINGS=/screen" in run.call_args.args[0]


def test_short_remaining_budget(tmp_path: Path) -> None:
    source = tmp_path / "file.pdf"
    source.write_bytes(b"sample")
    with (
        patch("app.utils.pdf_repair.subprocess.run", return_value=subprocess.CompletedProcess([], 0)) as run,
        patch("app.utils.pdf_delivery.time", Mock(monotonic=Mock(side_effect=[0, 0, 211]))),
    ):
        assert shrink_pdf(str(source), 100) is None
        run.assert_called_once()


def test_pdf_tools_policy() -> None:
    assert prepare_delivery_copy.soft_time_limit == 270
    assert prepare_delivery_copy.time_limit == 300
    assert prepare_delivery_copy.acks_late
    assert prepare_delivery_copy.max_retries == 0
    assert prepare_delivery_copy.app.conf.task_routes[prepare_delivery_copy.name]["queue"] == "pdf_tools"


@pytest.mark.parametrize(("sizes", "expected"), [([180, 120], 120), ([300, 260], 0), ([180, 200], 180)])
def test_best_effort_keeps_smallest_copy(tmp_path: Path, sizes: list[int], expected: int) -> None:
    """A copy above the target is still returned for split delivery when it beats the source."""
    source = tmp_path / "input.pdf"
    source.write_bytes(b"x" * 250)
    attempts = iter(sizes)

    def convert(command: list[str], **kwargs) -> subprocess.CompletedProcess:
        target = next(arg.split("=", 1)[1] for arg in command if arg.startswith("-sOutputFile="))
        Path(target).write_bytes(b"y" * next(attempts))
        return subprocess.CompletedProcess(command, 0)

    with patch("app.utils.pdf_repair.subprocess.run", side_effect=convert):
        assert shrink_pdf(str(source), 100) is None
    attempts = iter(sizes)
    with patch("app.utils.pdf_repair.subprocess.run", side_effect=convert):
        assert shrink_pdf(str(source), 100, best_effort=True) == (b"y" * expected or None)
