"""Image operations. Pure functions on bytes, so they are easy to test and deterministic:
processing the same input twice gives the same output, which keeps retries idempotent."""
import os

# Refuse to decode images over 64 megapixels. A small, highly compressed file can expand to
# gigabytes in memory and kill the worker (on every retry). OpenCV reads this limit when it
# first decodes, so it must be set before cv2 is imported. 64 MP covers any camera photo.
MAX_PIXELS = 1 << 26
os.environ.setdefault("OPENCV_IO_MAX_IMAGE_PIXELS", str(MAX_PIXELS))

import cv2  # noqa: E402
import numpy as np  # noqa: E402


class PermanentError(Exception):
    """The job can never succeed (bad input), so retrying is pointless."""


ENCODE_PARAMS = {
    ".jpg": [cv2.IMWRITE_JPEG_QUALITY, 90],
    ".png": [cv2.IMWRITE_PNG_COMPRESSION, 6],
    ".webp": [cv2.IMWRITE_WEBP_QUALITY, 90],
}


# JPEG start-of-frame markers, which carry the image size (C4, C8 and CC mean other things).
JPEG_SOF_MARKERS = set(range(0xC0, 0xD0)) - {0xC4, 0xC8, 0xCC}

# Flags that decode a JPEG at 1/2, 1/4 or 1/8 of its size. ANYCOLOR keeps grayscale images gray.
JPEG_FLAGS = {
    1: cv2.IMREAD_ANYCOLOR,
    2: cv2.IMREAD_ANYCOLOR | cv2.IMREAD_REDUCED_GRAYSCALE_2,
    4: cv2.IMREAD_ANYCOLOR | cv2.IMREAD_REDUCED_GRAYSCALE_4,
    8: cv2.IMREAD_ANYCOLOR | cv2.IMREAD_REDUCED_GRAYSCALE_8,
}


def jpeg_size(data: bytes) -> tuple[int, int] | None:
    """(width, height) as stored in a JPEG's header, or None if it cannot be read."""
    i = 2  # skip the start-of-image marker
    while i + 9 <= len(data) and data[i] == 0xFF:
        marker = data[i + 1]
        if marker == 0xFF:  # padding before a marker
            i += 1
            continue
        if marker in JPEG_SOF_MARKERS:
            height, width = int.from_bytes(data[i + 5:i + 7], "big"), int.from_bytes(data[i + 7:i + 9], "big")
            return (width, height) if width and height else None
        i += 2 + int.from_bytes(data[i + 2:i + 4], "big")
    return None


def fit_scale(w: int, h: int, max_width: int, max_height: int) -> float:
    """Scale that fits w x h inside max_width x max_height. Never above 1."""
    return min(max_width / w, max_height / h, 1.0)


def fit_size(w: int, h: int, max_width: int, max_height: int) -> tuple[int, int]:
    scale = fit_scale(w, h, max_width, max_height)
    return max(1, round(w * scale)), max(1, round(h * scale))


def imdecode(data: bytes, flags: int) -> np.ndarray:
    try:
        img = cv2.imdecode(np.frombuffer(data, dtype=np.uint8), flags)
    except cv2.error:  # raised when the image is over the pixel limit
        img = None
    if img is None:
        raise PermanentError("could not decode image (corrupt, or over 64 megapixels)")
    return img


def decode(data: bytes) -> np.ndarray:
    """Decode at full size. JPEGs are turned upright using their EXIF orientation, because the
    tag is not written to the result. Other formats are read as stored, keeping transparency."""
    return imdecode(data, JPEG_FLAGS[1] if data[:2] == b"\xff\xd8" else cv2.IMREAD_UNCHANGED)


def decode_and_resize(data: bytes, max_width: int, max_height: int) -> np.ndarray:
    """Same result size as resize(decode(data)), but a JPEG that will shrink to half its size
    or less is decoded at 1/2, 1/4 or 1/8 scale, which skips most of the work and memory."""
    size = jpeg_size(data) if data[:2] == b"\xff\xd8" else None
    if size is None:
        return resize(decode(data), max_width, max_height)
    w, h = size
    # OpenCV applies the pixel limit to the reduced size, so check the real one here.
    if w * h > MAX_PIXELS:
        raise PermanentError("could not decode image (corrupt, or over 64 megapixels)")
    # EXIF orientation may swap width and height, so allow for whichever way needs more pixels:
    # the decoded image is never smaller than the result.
    scale = max(fit_scale(w, h, max_width, max_height), fit_scale(h, w, max_width, max_height))
    factor = next((f for f in (8, 4, 2) if scale * f <= 1), 1)
    img = imdecode(data, JPEG_FLAGS[factor])
    if (img.shape[1] - img.shape[0]) * (w - h) < 0:  # turned on its side by the orientation tag
        w, h = h, w
    # Work out the size from the original dimensions, since the reduced ones are rounded up.
    return shrink(img, fit_size(w, h, max_width, max_height))


def encode(img: np.ndarray, ext: str) -> bytes:
    if ext not in ENCODE_PARAMS:
        raise PermanentError(f"unsupported output format {ext}")
    ok, buf = cv2.imencode(ext, img, ENCODE_PARAMS[ext])
    if not ok:
        raise PermanentError(f"could not encode image as {ext}")
    return buf.tobytes()


def shrink(img: np.ndarray, size: tuple[int, int]) -> np.ndarray:
    if (img.shape[1], img.shape[0]) == size:
        return img
    return cv2.resize(img, size, interpolation=cv2.INTER_AREA)


def resize(img: np.ndarray, max_width: int, max_height: int) -> np.ndarray:
    """Shrink to fit inside max_width x max_height, keeping aspect ratio. Never upscales."""
    h, w = img.shape[:2]
    return shrink(img, fit_size(w, h, max_width, max_height))


def run(operation: str, params: dict, data: bytes, ext: str) -> bytes:
    if operation != "resize":
        raise PermanentError(f"unknown operation {operation!r}")
    out = decode_and_resize(data, int(params.get("max_width", 1024)), int(params.get("max_height", 1024)))
    return encode(out, ext)
