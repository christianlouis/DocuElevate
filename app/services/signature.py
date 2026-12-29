"""The picture of a person's signature for own letters (#2061).

A photo or scan becomes ink on a clear background: the paper is taken out, the picture is cut to the writing and gets a
natural size by itself. It is stored encrypted, belongs to one person and is printed only where that person chose it.
"""

from __future__ import annotations

import base64
import io
from dataclasses import dataclass

from PIL import Image, ImageChops, ImageFilter, ImageOps, ImageStat
from sqlalchemy.orm import Session

from app.models import LetterSignature
from app.utils.encryption import decrypt_value, encrypt_value, is_encryption_available

NONE, PICTURE, SPACE = "none", "picture", "space"
#: What stands above the typed name: nothing, the picture, or free space to sign by hand.
CHOICES = (NONE, PICTURE, SPACE)
WIDTH_MM = 50
MAX_HEIGHT_MM = 22
MIN_WIDTH_MM, MAX_WIDTH_MM = 15, 80
MAX_BYTES = 10 * 1024 * 1024
MAX_PIXELS = 50_000_000
_FORMATS = ("PNG", "JPEG", "WEBP")
_WORK = 1600
_STORED = (900, 450)
#: Paper is never quite even: what is less than this darker than its surroundings is no ink.
_NOISE = 28


class SignatureError(Exception):
    """The picture cannot be used. ``key`` names the text ``signature.error_<key>``."""

    def __init__(self, key: str) -> None:
        super().__init__(key)
        self.key = key


@dataclass(frozen=True)
class Signature:
    """The picture as PNG and how wide it is printed."""

    png: bytes
    width_mm: int


def _open(data: bytes) -> Image.Image:
    try:
        with Image.open(io.BytesIO(data), formats=_FORMATS) as image:
            if image.width * image.height > MAX_PIXELS:
                raise SignatureError("size")
            image.draft("RGB", (_WORK, _WORK))
            picture = ImageOps.exif_transpose(image).convert("RGBA")
    except SignatureError:
        raise
    except Exception as exc:  # noqa: BLE001 - Pillow raises many kinds of errors for broken files
        raise SignatureError("image") from exc
    picture.thumbnail((_WORK, _WORK), Image.Resampling.LANCZOS)
    paper = Image.new("RGBA", picture.size, "white")
    paper.alpha_composite(picture)
    return paper.convert("RGB")


def clean(data: bytes) -> tuple[bytes, int]:
    """Return the signature as ink on a clear background, and the width in millimetres that suits it.

    Raises:
        SignatureError: This is no picture, or there is no writing on light paper in it.
    """
    picture = _open(data)
    grey = ImageOps.grayscale(picture)
    # The paper around each spot: strokes vanish in the brightest of their surroundings, shadows stay.
    small = grey.resize((max(1, grey.width // 8), max(1, grey.height // 8)), Image.Resampling.BOX)
    paper = small.filter(ImageFilter.MaxFilter(15)).filter(ImageFilter.GaussianBlur(6)).resize(grey.size)
    darker = ImageChops.subtract(paper, grey)
    strokes = darker.filter(ImageFilter.MedianFilter(3)).point(lambda value: 255 if value > _NOISE else 0)
    box = strokes.getbbox()
    share = ImageStat.Stat(strokes).mean[0] / 255
    if box is None or not 0.0005 < share < 0.4 or box[2] - box[0] < 20 or box[3] - box[1] < 8:
        raise SignatureError("empty")
    strongest = max(60, round(ImageStat.Stat(darker, strokes).median[0]))
    alpha = darker.point(lambda value: max(0, min(255, round((value - _NOISE) * 255 / (strongest - _NOISE)))))
    middle = darker.point(lambda value: 255 if value >= strongest * 0.9 else 0)  # the edges are half paper
    red, green, blue = (round(value) for value in ImageStat.Stat(picture, middle).mean)
    ink = Image.new("RGBA", picture.size, (red, green, blue, 0))
    ink.putalpha(alpha)
    ink = ink.crop((max(0, box[0] - 4), max(0, box[1] - 4), box[2] + 4, box[3] + 4))
    ink.thumbnail(_STORED, Image.Resampling.LANCZOS)
    out = io.BytesIO()
    ink.save(out, "PNG", optimize=True)
    width = min(WIDTH_MM, round(MAX_HEIGHT_MM * ink.width / ink.height))
    return out.getvalue(), max(MIN_WIDTH_MM, width)


def _row(db: Session, owner_id: str) -> LetterSignature | None:
    return db.query(LetterSignature).filter_by(owner_id=owner_id).one_or_none()


def load(db: Session, owner_id: str) -> Signature | None:
    """Return the signature of a person."""
    row = _row(db, owner_id)
    if row is None:
        return None
    try:
        png = base64.b64decode(decrypt_value(str(row.picture_encrypted)) or "", validate=True)
    except ValueError:  # the key of the instance changed
        return None
    return Signature(png, int(row.width_mm))


def exists(db: Session, owner_id: str) -> bool:
    """Return whether a person has stored a signature."""
    return db.query(LetterSignature.id).filter_by(owner_id=owner_id).first() is not None


def store(db: Session, owner_id: str, data: bytes) -> Signature:
    """Clean the picture and keep it instead of the one before. The caller commits.

    Raises:
        SignatureError: The picture cannot be used, or the instance cannot encrypt it.
    """
    if not is_encryption_available():
        raise SignatureError("encryption")
    png, width = clean(data)
    row = _row(db, owner_id)
    if row is None:
        row = LetterSignature(owner_id=owner_id)
        db.add(row)
    row.picture_encrypted, row.width_mm = encrypt_value(base64.b64encode(png).decode()), width
    db.flush()
    return Signature(png, width)


def resize(db: Session, owner_id: str, width_mm: int) -> bool:
    """Set the printed width. Return whether there is a signature. The caller commits."""
    row = _row(db, owner_id)
    if row is None:
        return False
    row.width_mm = width_mm
    return True


def remove(db: Session, owner_id: str) -> None:
    """Delete the picture. The caller commits."""
    db.query(LetterSignature).filter_by(owner_id=owner_id).delete(synchronize_session=False)
