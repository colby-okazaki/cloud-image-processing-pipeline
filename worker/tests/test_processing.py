import struct

import cv2
import numpy as np
import pytest

from app import processing
from app.processing import PermanentError


def make_image(w, h, channels=3):
    rng = np.random.default_rng(0)
    return rng.integers(0, 256, size=(h, w, channels), dtype=np.uint8)


def encoded(img, ext):
    ok, buf = cv2.imencode(ext, img)
    assert ok
    return buf.tobytes()


@pytest.mark.parametrize("ext", [".jpg", ".png", ".webp"])
def test_resize_fits_within_bounds_and_keeps_aspect(ext):
    out = processing.run("resize", {"max_width": 400, "max_height": 400}, encoded(make_image(2000, 1000), ext), ext)
    h, w = processing.decode(out).shape[:2]
    assert (w, h) == (400, 200)


def test_never_upscales():
    img = make_image(100, 50)
    assert processing.resize(img, 1000, 1000) is img


def test_tall_image_limited_by_height():
    assert processing.resize(make_image(300, 3000), 500, 600).shape[:2] == (600, 60)


def test_png_alpha_channel_preserved():
    out = processing.run("resize", {"max_width": 50, "max_height": 50}, encoded(make_image(200, 200, 4), ".png"), ".png")
    assert processing.decode(out).shape == (50, 50, 4)


def test_deterministic_output():
    data = encoded(make_image(800, 600), ".jpg")
    params = {"max_width": 300, "max_height": 300}
    assert processing.run("resize", params, data, ".jpg") == processing.run("resize", params, data, ".jpg")


def test_corrupt_input_is_permanent_error():
    with pytest.raises(PermanentError):
        processing.run("resize", {}, b"not an image", ".png")


def test_unknown_operation_is_permanent_error():
    with pytest.raises(PermanentError):
        processing.run("sharpen", {}, encoded(make_image(10, 10), ".png"), ".png")


def test_image_over_pixel_limit_is_permanent_error():
    # 9000 x 8000 = 72 MP of one flat color: a PNG of well under 1 MB that would need
    # over 200 MB of memory to decode as RGB. It must fail cleanly, not exhaust memory.
    ok, buf = cv2.imencode(".png", np.zeros((8000, 9000, 3), dtype=np.uint8))
    assert ok and len(buf) < 1024 * 1024
    with pytest.raises(PermanentError, match="over 64 megapixels"):
        processing.run("resize", {}, buf.tobytes(), ".png")


def test_jpeg_over_pixel_limit_is_permanent_error():
    # Decoding at 1/8 scale would fit under OpenCV's limit, so the real size must be checked.
    data = encoded(np.zeros((8000, 9000, 3), dtype=np.uint8), ".jpg")
    with pytest.raises(PermanentError, match="over 64 megapixels"):
        processing.run("resize", {"max_width": 100, "max_height": 100}, data, ".jpg")


def smooth_image(w, h):
    """Photo-like gradients. Random noise would not survive any resize."""
    x, y = np.meshgrid(np.linspace(0, 6, w), np.linspace(0, 4, h))
    channels = [np.sin(x + y), np.cos(x - y), np.sin(x * y / 3)]
    return (np.dstack(channels) * 120 + 128).astype(np.uint8)


def with_orientation(jpeg, orientation):
    """Insert an EXIF block holding only the orientation tag (0x0112)."""
    tiff = b"II*\0" + struct.pack("<IHHHIHHI", 8, 1, 0x0112, 3, 1, orientation, 0, 0)
    exif = b"Exif\0\0" + tiff
    return jpeg[:2] + b"\xff\xe1" + struct.pack(">H", len(exif) + 2) + exif + jpeg[2:]


# 1/1, 1/2, 1/4 and 1/8 decodes, odd sizes that do not divide evenly, and uneven bounds.
@pytest.mark.parametrize("w, h, max_w, max_h", [
    (800, 600, 700, 700), (1601, 1203, 800, 800), (1600, 1200, 400, 400), (2049, 1537, 201, 333),
    (1203, 1601, 150, 900), (1002, 1001, 250, 125),
])
def test_reduced_jpeg_decode_matches_full_decode(w, h, max_w, max_h):
    data = encoded(smooth_image(w, h), ".jpg")
    full = processing.resize(processing.decode(data), max_w, max_h)
    fast = processing.decode_and_resize(data, max_w, max_h)
    assert fast.shape == full.shape
    assert cv2.PSNR(fast, full) > 35


@pytest.mark.parametrize("w, h", [(3000, 7), (7, 3000), (3000, 1), (9, 9), (1, 1)])
def test_tiny_and_thin_jpegs_keep_their_size_rules(w, h):
    data = encoded(smooth_image(w, h), ".jpg")
    full = processing.resize(processing.decode(data), 100, 100)
    assert processing.decode_and_resize(data, 100, 100).shape == full.shape


@pytest.mark.parametrize("scale", [1, 2, 4, 8])
@pytest.mark.parametrize("orientation, undo", [
    (1, lambda i: i),
    (2, lambda i: cv2.flip(i, 1)),
    (3, lambda i: cv2.rotate(i, cv2.ROTATE_180)),
    (4, lambda i: cv2.flip(i, 0)),
    (5, cv2.transpose),
    (6, lambda i: cv2.rotate(i, cv2.ROTATE_90_COUNTERCLOCKWISE)),
    (7, lambda i: cv2.rotate(cv2.transpose(i), cv2.ROTATE_180)),
    (8, lambda i: cv2.rotate(i, cv2.ROTATE_90_CLOCKWISE)),
])
def test_jpeg_orientation_is_applied(orientation, undo, scale):
    # What a phone does: stores the sensor's pixels turned, plus a tag saying how to view them.
    upright = smooth_image(1200, 800)
    data = with_orientation(encoded(undo(upright), ".jpg"), orientation)
    params = {"max_width": 1200 // scale, "max_height": 2000}
    out = processing.decode(processing.run("resize", params, data, ".jpg"))
    expected = processing.resize(upright, 1200 // scale, 2000)
    assert out.shape == expected.shape
    assert cv2.PSNR(out, expected) > 30


def test_grayscale_jpeg_stays_grayscale():
    data = encoded(smooth_image(800, 600)[:, :, 0], ".jpg")
    assert processing.decode_and_resize(data, 100, 100).shape == (75, 100)


@pytest.mark.parametrize("data", [b"\xff\xd8", b"\xff\xd8\xff", b"\xff\xd8" + b"\xff" * 50, b"\xff\xd8\xff\xe1\0\0" * 5])
def test_broken_jpeg_header_is_permanent_error(data):
    assert processing.jpeg_size(data) is None
    with pytest.raises(PermanentError):
        processing.run("resize", {}, data, ".jpg")
