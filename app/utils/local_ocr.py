"""Text recognition for photos with two small pinned ONNX models.

Tesseract reads clean scans well but fails on phone photos: uneven light, a
tilted page, a table in the background. The PaddleOCR mobile models read both.
They run on the CPU with ``onnxruntime``, which the lite image already has for
local embeddings, so this module adds no Python package: the work around the
models (finding text lines, cutting them out, turning scores into characters)
is done here with ``numpy`` and Pillow. The RapidOCR package does the same with
OpenCV, which alone would add more than 60 MB to the image.

Two steps per page:

1. The detection model marks text. Every connected mark becomes a box around
   one line, at whatever angle the line runs.
2. The recognition model reads each cut-out line, for all languages with Latin
   letters.

The model files come from fixed Hugging Face revisions and are checked against
pinned SHA-256 sums before they are loaded. No page leaves the machine.
"""

from __future__ import annotations

import logging
import math
import os
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from app.config import settings
from app.utils.pinned_models import ModelFile, PinnedModelError, fetch_pinned_files

if TYPE_CHECKING:
    import numpy as np
    from PIL import Image

logger = logging.getLogger(__name__)

# (repository, revision, files) of each model, licence Apache-2.0
_MODELS: dict[str, tuple[str, str, tuple[ModelFile, ...]]] = {
    "detection": (
        "PaddlePaddle/PP-OCRv5_mobile_det_onnx",
        "e6f4fa85f00e168c862bc462aebca69eef9b3d3d",
        (ModelFile("inference.onnx", "a431985659dc921974177a95adcfbb90fd9e51989a5e04d70d0b75f597b6e61d", 4826518),),
    ),
    "recognition": (
        "PaddlePaddle/latin_PP-OCRv5_mobile_rec_onnx",
        "89d3a50e2c27e2e7cceeab0e944c25c807d5db4f",
        (
            ModelFile("inference.onnx", "7888113072263cb471b93f66dd5e2ad70548dc526fa1ace760d0d973dd121498", 8042023),
            # Holds the characters the model can write, in the order of its scores.
            ModelFile("inference.yml", "0bbe984570f597af3638e50bdf2e8276f3ab26a61966096538b3b0d1849f5c84", 6817),
        ),
    ),
}

# Long side of the page for the detection model. Lines of 9 pt text on A4 stay about 20 pixels high.
_DETECT_LONG_SIDE = 1600
_DETECT_THRESHOLD = 0.3
_BOX_THRESHOLD = 0.5
_UNCLIP_RATIO = 1.6
_MIN_BOX_SIDE = 3
_MAX_BOXES = 2000
_LINE_HEIGHT = 48
_MAX_LINE_WIDTH = 3200
_LINE_BATCH = 6
_LINE_MIN_CONFIDENCE = 0.5
# Below this average the page may lie on its side or upside down; the other directions are tried.
_UPRIGHT_CONFIDENCE = 0.8

# Paper darker than this part of the brightest paper counts as shaded; a photo has at least this share of it.
_SQUARE = 20
_DARK_PAPER = 0.8
_DARK_SHARE = 0.2


class LocalOcrError(RuntimeError):
    """The local text recognition cannot be prepared or run."""


@dataclass(frozen=True)
class TextLine:
    """One recognised piece of text and where it stands on the page."""

    text: str
    confidence: float
    corners: Any  # four (x, y) points: top left, top right, bottom right, bottom left


def model_dir() -> Path:
    """Return the directory that holds the recognition models."""
    base = settings.local_ocr_dir or os.path.join(settings.workdir, "models", "ocr")
    return Path(base)


def ensure_model_files() -> Path:
    """Make sure both models are present and verified; download what is missing."""
    directory = model_dir()
    try:
        for part, (repo, revision, files) in _MODELS.items():
            fetch_pinned_files(repo, revision, files, directory / part / revision[:12])
    except PinnedModelError as exc:
        raise LocalOcrError(str(exc)) from exc
    return directory


def _label_components(mask: np.ndarray) -> list[tuple[np.ndarray, np.ndarray]]:
    """Return the pixels ``(ys, xs)`` of every connected mark in a two-dimensional mask.

    Works on horizontal runs of set pixels, so the cost follows the number of
    runs and not the number of pixels.
    """
    import numpy as np

    height, width = mask.shape
    padded = np.zeros((height, width + 2), dtype=np.int8)
    padded[:, 1:-1] = mask
    steps = np.diff(padded, axis=1)
    rows, starts = np.nonzero(steps == 1)
    _, ends = np.nonzero(steps == -1)
    count = len(rows)
    if not count:
        return []

    parent = list(range(count))

    def find(item: int) -> int:
        while parent[item] != item:
            parent[item] = parent[parent[item]]
            item = parent[item]
        return item

    first = np.searchsorted(rows, np.arange(height + 1))
    row_list, start_list, end_list = rows.tolist(), starts.tolist(), ends.tolist()
    for row in range(1, height):
        above, above_end = int(first[row - 1]), int(first[row])
        here, here_end = above_end, int(first[row + 1])
        while above < above_end and here < here_end:
            # Runs [start, end) that touch, also diagonally, belong together.
            if start_list[above] <= end_list[here] and start_list[here] <= end_list[above]:
                a, b = find(above), find(here)
                if a != b:
                    parent[max(a, b)] = min(a, b)
            if end_list[above] < end_list[here]:
                above += 1
            else:
                here += 1

    groups: dict[int, list[int]] = {}
    for run in range(count):
        groups.setdefault(find(run), []).append(run)
    components = []
    for runs in groups.values():
        ys = np.concatenate([np.full(end_list[r] - start_list[r], row_list[r]) for r in runs])
        xs = np.concatenate([np.arange(start_list[r], end_list[r]) for r in runs])
        components.append((ys, xs))
    return components


def _convex_hull(points: list[tuple[float, float]]) -> list[tuple[float, float]]:
    """Return the convex hull (monotone chain) of ``points``."""
    points = sorted(set(points))
    if len(points) < 3:
        return points

    def half(sequence: list[tuple[float, float]]) -> list[tuple[float, float]]:
        chain: list[tuple[float, float]] = []
        for p in sequence:
            while len(chain) >= 2:
                (ax, ay), (bx, by) = chain[-2], chain[-1]
                if (bx - ax) * (p[1] - ay) - (by - ay) * (p[0] - ax) > 0:
                    break
                chain.pop()
            chain.append(p)
        return chain[:-1]

    return half(points) + half(points[::-1])


def _line_box(ys: np.ndarray, xs: np.ndarray) -> tuple[np.ndarray, float, float] | None:
    """Return corners, width and height of the smallest rectangle around a mark, widened to the full letters.

    The detection model marks only the core of a line, hence the widening.
    """
    import numpy as np

    left = np.full(int(ys.max() - ys.min()) + 1, np.inf)
    right = np.full_like(left, -np.inf)
    index = ys - ys.min()
    np.minimum.at(left, index, xs)
    np.maximum.at(right, index, xs)
    top = float(ys.min())
    edge = []
    for offset, (a, b) in enumerate(zip(left.tolist(), right.tolist(), strict=True)):
        if a <= b:
            edge += [(a, top + offset), (b + 1, top + offset), (a, top + offset + 1), (b + 1, top + offset + 1)]
    hull = np.array(_convex_hull(edge), dtype=np.float64)

    best = None
    sides = np.roll(hull, -1, axis=0) - hull
    for angle in np.unique(np.round(np.arctan2(sides[:, 1], sides[:, 0]) % (math.pi / 2), 4)):
        # Let the long side of the line decide the direction later; here only the area counts.
        along = np.array([math.cos(angle), math.sin(angle)])
        across = np.array([-along[1], along[0]])
        u, v = hull @ along, hull @ across
        area = (u.max() - u.min()) * (v.max() - v.min())
        if best is None or area < best[0]:
            best = (area, along, across, u.min(), u.max(), v.min(), v.max())
    if best is None:
        return None
    _, along, across, u0, u1, v0, v1 = best
    width, height = float(u1 - u0), float(v1 - v0)
    if min(width, height) < _MIN_BOX_SIDE:
        return None
    grow = width * height * _UNCLIP_RATIO / (2 * (width + height))
    u0, u1, v0, v1 = u0 - grow, u1 + grow, v0 - grow, v1 + grow
    if _angle_is_steep(along):
        # Name the sides so that "along" points to the right of the page.
        along, across, u0, u1, v0, v1 = across * -1, along, -v1, -v0, u0, u1
    corners = np.array([along * u + across * v for u, v in ((u0, v0), (u1, v0), (u1, v1), (u0, v1))])
    return corners, float(u1 - u0), float(v1 - v0)


def _angle_is_steep(direction: np.ndarray) -> bool:
    """Tell whether a direction runs more down the page than across it."""
    return abs(float(direction[1])) > abs(float(direction[0]))


class PhotoReader:
    """Holds both models and reads page images."""

    def __init__(self, directory: Path) -> None:
        try:
            import onnxruntime as ort  # type: ignore[import-not-found,import-untyped,unused-ignore]
        except ImportError as exc:
            raise LocalOcrError(
                "The rapidocr provider needs onnxruntime. Install requirements-local-ai.txt or use the lite image."
            ) from exc
        import yaml

        options = ort.SessionOptions()
        options.log_severity_level = 3
        # Pages differ in size; the memory pool would keep the largest of each forever.
        options.enable_cpu_mem_arena = False
        if settings.local_embedding_threads:
            options.intra_op_num_threads = settings.local_embedding_threads
            options.inter_op_num_threads = 1

        def path(part: str, name: str) -> Path:
            return directory / part / _MODELS[part][1][:12] / name

        def load(part: str) -> Any:
            return ort.InferenceSession(str(path(part, "inference.onnx")), options, providers=["CPUExecutionProvider"])

        self.detector = load("detection")
        self.recogniser = load("recognition")
        description = yaml.safe_load(path("recognition", "inference.yml").read_text(encoding="utf-8"))
        # Score 0 means "no character"; the space is not in the list and comes last.
        self.characters = ["", *map(str, description["PostProcess"]["character_dict"]), " "]

    def find_lines(self, page: Image.Image) -> list[tuple[np.ndarray, float, float]]:
        """Return corners, width and height of every text line, in pixels of ``page``."""
        import numpy as np
        from PIL import Image

        scale = min(1.0, _DETECT_LONG_SIDE / max(page.size))
        width, height = (max(32, round(side * scale / 32) * 32) for side in page.size)
        small = np.asarray(page.resize((width, height), Image.Resampling.BILINEAR), dtype=np.float32)[..., ::-1]
        values = (small / 255.0 - np.array([0.485, 0.456, 0.406])) / np.array([0.229, 0.224, 0.225])
        feed = values.transpose(2, 0, 1)[None].astype(np.float32)
        scores = self.detector.run(None, {self.detector.get_inputs()[0].name: feed})[0][0, 0]

        ratio = np.array([page.width / width, page.height / height])
        boxes = []
        for ys, xs in _label_components(scores > _DETECT_THRESHOLD):
            if len(ys) < _MIN_BOX_SIDE**2 or float(scores[ys, xs].mean()) < _BOX_THRESHOLD:
                continue
            box = _line_box(ys, xs)
            if box is None:
                continue
            corners = box[0] * ratio
            boxes.append(
                (
                    corners,
                    float(np.linalg.norm(corners[1] - corners[0])),
                    float(np.linalg.norm(corners[3] - corners[0])),
                )
            )
            if len(boxes) >= _MAX_BOXES:
                logger.warning("Page has more than %d text lines; the rest is left out", _MAX_BOXES)
                break
        return boxes

    def _cut_out(self, page: Image.Image, corners: np.ndarray, width: float, height: float) -> np.ndarray:
        """Return one line, straightened and scaled to the height the recognition model expects."""
        import numpy as np
        from PIL import Image

        size = (max(1, round(width)), max(1, round(height)))
        top_left, top_right, bottom_right, bottom_left = (tuple(map(float, point)) for point in corners)
        line = page.transform(
            size,
            Image.Transform.QUAD,
            (*top_left, *bottom_left, *bottom_right, *top_right),
            Image.Resampling.BICUBIC,
        )
        target = min(_MAX_LINE_WIDTH, max(8, math.ceil(size[0] * _LINE_HEIGHT / size[1])))
        pixels = np.asarray(line.resize((target, _LINE_HEIGHT), Image.Resampling.BILINEAR), dtype=np.float32)
        return ((pixels[..., ::-1] / 255.0 - 0.5) / 0.5).transpose(2, 0, 1)

    def _read_lines(self, pieces: list[np.ndarray]) -> list[tuple[str, float]]:
        """Return text and confidence for every cut-out line."""
        import numpy as np

        results: list[tuple[str, float]] = [("", 0.0)] * len(pieces)
        order = sorted(range(len(pieces)), key=lambda i: pieces[i].shape[2])
        name = self.recogniser.get_inputs()[0].name
        for start in range(0, len(order), _LINE_BATCH):
            chosen = order[start : start + _LINE_BATCH]
            widest = max(320, *(pieces[i].shape[2] for i in chosen))
            batch = np.zeros((len(chosen), 3, _LINE_HEIGHT, widest), dtype=np.float32)
            for row, i in enumerate(chosen):
                batch[row, :, :, : pieces[i].shape[2]] = pieces[i]
            scores = self.recogniser.run(None, {name: batch})[0]
            best, certainty = scores.argmax(axis=2), scores.max(axis=2)
            for row, i in enumerate(chosen):
                # The model names the same character for several neighbouring steps; keep the first of each.
                keep = (best[row] != 0) & np.concatenate(([True], best[row][1:] != best[row][:-1]))
                if keep.any():
                    text = "".join(self.characters[c] for c in best[row][keep])
                    results[i] = (text, float(certainty[row][keep].mean()))
        return results

    def read(self, page: Image.Image) -> list[TextLine]:
        """Return the text lines of ``page`` as it lies."""
        boxes = self.find_lines(page)
        pieces = [self._cut_out(page, *box) for box in boxes]
        return [
            TextLine(text.strip(), confidence, box[0])
            for box, (text, confidence) in zip(boxes, self._read_lines(pieces), strict=True)
            if text.strip()
        ]

    def read_page(self, page: Image.Image) -> str:
        """Return the text of ``page``, also when the page lies on its side or upside down."""
        from PIL import ImageOps

        page = ImageOps.exif_transpose(page).convert("RGB")
        best = self.read(page)
        if best and _certainty(best) < _UPRIGHT_CONFIDENCE:
            for angle in (90, 270, 180):
                turned = self.read(page.rotate(angle, expand=True))
                if _certainty(turned) > _certainty(best):
                    best = turned
        return lines_to_text([line for line in best if line.confidence >= _LINE_MIN_CONFIDENCE])


def light_is_uneven(page: Image.Image) -> bool:
    """Tell whether the paper is lit unevenly, as in a photo and unlike in a scan.

    Compares the brightness of the paper between small squares of the page. The
    brightest pixels of a square are the paper; writing does not change them.
    """
    import numpy as np

    small = page.convert("L")
    small.thumbnail((640, 640))
    pixels = np.asarray(small)
    rows, columns = pixels.shape[0] // _SQUARE, pixels.shape[1] // _SQUARE
    if rows < 4 or columns < 4:
        return False
    squares = pixels[: rows * _SQUARE, : columns * _SQUARE].reshape(rows, _SQUARE, columns, _SQUARE)
    paper = np.percentile(squares.swapaxes(1, 2).reshape(rows * columns, -1), 90, axis=1)
    return bool((paper < _DARK_PAPER * np.percentile(paper, 95)).mean() > _DARK_SHARE)


def _certainty(lines: list[TextLine]) -> float:
    """Return the confidence of a page, weighted by the length of its lines."""
    characters = sum(len(line.text) for line in lines)
    return sum(line.confidence * len(line.text) for line in lines) / characters if characters else 0.0


def lines_to_text(lines: list[TextLine]) -> str:
    """Put pieces of text into reading order; pieces at the same height become one line."""
    import numpy as np

    if not lines:
        return ""
    # A tilted page has tilted lines: measure heights along the usual direction of the text.
    weights = np.array([np.linalg.norm(line.corners[1] - line.corners[0]) for line in lines])
    slopes = np.array([math.atan2(*(line.corners[1] - line.corners[0])[::-1]) for line in lines])
    order = np.argsort(slopes)
    middle = np.searchsorted(np.cumsum(weights[order]), weights.sum() / 2)
    tilt = float(slopes[order][min(int(middle), len(lines) - 1)])
    along = np.array([math.cos(tilt), math.sin(tilt)])
    across = np.array([-along[1], along[0]])
    placed = sorted(
        (
            float(line.corners.mean(axis=0) @ across),
            float(line.corners[0] @ along),
            float(np.linalg.norm(line.corners[3] - line.corners[0])),
            line.text,
        )
        for line in lines
    )
    rows: list[list[tuple[float, float, float, str]]] = []
    for piece in placed:
        if rows and piece[0] - rows[-1][-1][0] < 0.35 * min(piece[2], rows[-1][-1][2]):
            rows[-1].append(piece)
        else:
            rows.append([piece])
    return "\n".join(" ".join(piece[3] for piece in sorted(row, key=lambda p: p[1])) for row in rows)


_reader: PhotoReader | None = None
_reader_lock = threading.Lock()


def get_reader() -> PhotoReader:
    """Return the process-wide reader, loading (and fetching) the models on first use."""
    global _reader
    with _reader_lock:
        if _reader is None:
            _reader = PhotoReader(ensure_model_files())
            logger.info("Loaded the local text recognition models")
        return _reader


def reset_for_tests() -> None:
    """Drop the cached reader (tests only)."""
    global _reader
    with _reader_lock:
        _reader = None
