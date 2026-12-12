"""Image helpers for the SolvisRemote display (blocking, run in the executor)."""

from __future__ import annotations

from io import BytesIO
from pathlib import Path

from PIL import Image, ImageChops, UnidentifiedImageError

from .exceptions import SolvisImageError

# A pixel differs when one colour channel deviates by more than this.
CHANNEL_THRESHOLD = 32
# Default share of differing pixels that still counts as a match.
DEFAULT_TOLERANCE = 0.01


def decode(data: bytes) -> Image.Image:
    """Decode an image (BMP from the SolvisRemote or a PNG reference) to RGB."""
    try:
        with Image.open(BytesIO(data)) as image:
            return image.convert("RGB")
    except (UnidentifiedImageError, OSError) as err:
        raise SolvisImageError(f"invalid image: {err}") from err


def load(path: Path) -> Image.Image:
    """Load a reference image from disk."""
    try:
        return decode(path.read_bytes())
    except FileNotFoundError as err:
        raise SolvisImageError(f"reference {path.name} not found") from err


def to_png(image: Image.Image) -> bytes:
    """Encode an image as PNG."""
    buffer = BytesIO()
    image.save(buffer, format="PNG")
    return buffer.getvalue()


def bmp_to_png(data: bytes) -> bytes:
    """Convert the display BMP to PNG."""
    return to_png(decode(data))


def save_png(image: Image.Image, path: Path) -> None:
    """Write an image as PNG, creating the folder if needed."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(to_png(image))


def crop(image: Image.Image, x: int, y: int, width: int, height: int) -> Image.Image:
    """Cut a region out of the display image."""
    if width < 1 or height < 1:
        raise SolvisImageError("region is empty")
    if x < 0 or y < 0 or x + width > image.width or y + height > image.height:
        raise SolvisImageError(
            f"region {width}x{height} at ({x}, {y}) exceeds the display "
            f"({image.width}x{image.height})"
        )
    return image.crop((x, y, x + width, y + height))


def difference(display: Image.Image, reference: Image.Image, x: int, y: int) -> float:
    """Return the share (0..1) of pixels in which the display deviates from the reference.

    The reference is placed with its top left corner at (x, y) of the display.
    """
    region = crop(display, x, y, reference.width, reference.height)
    # Per pixel the largest channel deviation, then a mask of the differing pixels.
    red, green, blue = ImageChops.difference(region, reference).split()
    largest = ImageChops.lighter(ImageChops.lighter(red, green), blue)
    mask = largest.point(lambda value: 255 if value > CHANNEL_THRESHOLD else 0)
    differing = mask.histogram()[255]
    return differing / (reference.width * reference.height)
