"""Bounded validation of untrusted avatar bytes, never MIME-only sniffing."""
from io import BytesIO
import warnings

from PIL import Image, UnidentifiedImageError

MAX_AVATAR_BYTES = 2 * 1024 * 1024
MAX_AVATAR_DIMENSION = 4096
MAX_AVATAR_PIXELS = 16 * 1024 * 1024  # cumulative decoded animation budget
MAX_AVATAR_FRAMES = 100
FORMAT_MIMES = {"PNG": "image/png", "JPEG": "image/jpeg",
                "WEBP": "image/webp", "GIF": "image/gif"}


def validated_mime(blob, declared_mime):
    """Return the actual supported MIME after full bounded decoding.

    Header checks alone miss corrupt/truncated compressed data. Verify the
    container then decode each frame within dimension/frame/pixel budgets.
    Original bytes are retained, so supported small animations keep working.
    """
    if not blob or len(blob) > MAX_AVATAR_BYTES:
        raise ValueError("Invalid image")
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(BytesIO(blob), formats=list(FORMAT_MIMES)) as image:
                mime = FORMAT_MIMES.get(image.format or "")
                if mime is None or mime != declared_mime:
                    raise ValueError("Image type mismatch")
                _check_dimensions(image)
                image.verify()
            with Image.open(BytesIO(blob), formats=list(FORMAT_MIMES)) as image:
                pixels = 0
                for frame in range(MAX_AVATAR_FRAMES + 1):
                    try:
                        image.seek(frame)
                    except EOFError:
                        break
                    if frame == MAX_AVATAR_FRAMES:
                        raise ValueError("Too many frames")
                    _check_dimensions(image)
                    pixels += image.width * image.height
                    if pixels > MAX_AVATAR_PIXELS:
                        raise ValueError("Image pixel budget exceeded")
                    image.load()
            return mime
    except (UnidentifiedImageError, OSError, SyntaxError, EOFError,
            Image.DecompressionBombError, Image.DecompressionBombWarning) as exc:
        raise ValueError("Invalid image") from exc


def _check_dimensions(image):
    if not (0 < image.width <= MAX_AVATAR_DIMENSION
            and 0 < image.height <= MAX_AVATAR_DIMENSION):
        raise ValueError("Image dimensions exceeded")
