"""상점 이미지를 올릴 때 용량을 줄인다(`app/utils/image.py`)."""
import asyncio
import io
import struct
import zlib

import pytest
from fastapi import UploadFile
from PIL import Image

from app.api import admin
from app.utils import image as image_util
from app.utils.image import compress_image


def _image(mode="RGB", size=(320, 160), fmt="PNG", **options):
    """사진처럼 색이 섞여 PNG 로는 잘 줄지 않는 이미지."""
    noise = Image.effect_noise(size, 40)
    image = Image.merge("RGB", [noise, noise.rotate(90), noise.rotate(180)])
    buffer = io.BytesIO()
    image.convert(mode).save(buffer, fmt, **options)
    return buffer.getvalue()


def _open(data):
    image = Image.open(io.BytesIO(data))
    image.load()
    return image


@pytest.mark.parametrize("mode", ["RGB", "RGBA"])
def test_opaque_png_becomes_smaller_jpeg(mode):
    original = _image(mode)
    compressed = compress_image(original)

    assert _open(compressed).format == "JPEG"
    assert _open(compressed).size == _open(original).size
    assert len(compressed) < len(original)


def test_transparent_png_is_unchanged():
    image = _open(_image("RGBA"))
    image.putpixel((0, 0), (0, 0, 0, 254))
    buffer = io.BytesIO()
    image.save(buffer, "PNG")

    assert compress_image(buffer.getvalue()) == buffer.getvalue()


def test_palette_png_with_transparency_is_unchanged():
    image = Image.effect_noise((320, 160), 40).convert("P")
    buffer = io.BytesIO()
    image.save(buffer, "PNG", transparency=image.getpixel((0, 0)))
    data = buffer.getvalue()
    assert _open(data).convert("RGBA").getchannel("A").getextrema()[0] == 0

    assert compress_image(data) == data


def test_16bit_png_with_transparent_color_is_unchanged():
    """Pillow 로는 만들 수 없는 형식이라 직접 쓴다. 왼쪽 절반이 투명색이다."""
    width, height = 256, 128
    # 검정이나 흰색이면 Pillow 도 투명한 부분을 찾아내서, 중간값이어야 한다.
    transparent = b"\x12\x34" * 3
    noise = _open(_image(size=(width, height))).tobytes()
    rows = b""
    for y in range(height):
        row = noise[y * width * 3 : (y + 1) * width * 3]
        rows += b"\x00" + transparent * (width // 2)
        rows += b"".join(bytes([v, v]) for v in row[width // 2 * 3 :])

    def chunk(name, body):
        crc = zlib.crc32(name + body)
        return struct.pack(">I", len(body)) + name + body + struct.pack(">I", crc)

    data = (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 16, 2, 0, 0, 0))
        + chunk(b"tRNS", transparent)
        + chunk(b"IDAT", zlib.compress(rows))
        + chunk(b"IEND", b"")
    )
    assert "transparency" in _open(data).info

    assert compress_image(data) == data


def test_image_with_too_many_pixels_is_unchanged(monkeypatch):
    data = _image()
    monkeypatch.setattr(image_util, "MAX_PIXELS", 320 * 160 - 1)

    assert compress_image(data) == data


def test_image_that_would_grow_is_unchanged():
    buffer = io.BytesIO()
    Image.new("RGB", (8, 8), "red").save(buffer, "PNG")

    assert compress_image(buffer.getvalue()) == buffer.getvalue()


@pytest.mark.parametrize(
    "data",
    [
        _image(fmt="JPEG", quality=100),
        _image()[:200],
        b"not an image",
        b"",
    ],
    ids=["already-jpeg", "truncated", "not-an-image", "empty"],
)
def test_other_files_are_unchanged(data):
    assert compress_image(data) == data


def test_only_the_png_decoder_is_used(monkeypatch):
    data = _image()
    formats = []
    real_open = Image.open

    def spy(fp, *args, **kwargs):
        formats.append(kwargs.get("formats"))
        return real_open(fp, *args, **kwargs)

    monkeypatch.setattr(image_util.Image, "open", spy)
    compress_image(data)

    assert formats == [["PNG"]]


def test_non_png_file_is_not_logged_as_a_failure(monkeypatch):
    class Recorder:
        def __init__(self):
            self.warnings = []

        def warning(self, *args, **kwargs):
            self.warnings.append((args, kwargs))

    recorder = Recorder()
    monkeypatch.setattr(image_util, "logger", recorder)
    data = _image(fmt="JPEG", quality=100)

    assert compress_image(data) == data
    assert recorder.warnings == []


def test_16bit_grayscale_is_unchanged():
    buffer = io.BytesIO()
    Image.effect_noise((320, 160), 40).convert("I;16").save(buffer, "PNG")

    assert compress_image(buffer.getvalue()) == buffer.getvalue()


@pytest.mark.parametrize(
    "endpoint, uploader, others",
    [
        ("upload_multiple_images_to_r2", "upload_image_to_r2", "purge_cache"),
        ("upload_multiple_images_to_s3", "upload_image_to_s3", "invalidate_cloudfront"),
    ],
)
def test_upload_endpoints_send_compressed_file_with_same_name(
    monkeypatch, endpoint, uploader, others
):
    uploaded = []

    def _capture(path, name):
        with open(path, "rb") as f:
            uploaded.append((name, f.read()))

    monkeypatch.setattr(admin, uploader, _capture)
    monkeypatch.setattr(admin, others, lambda *args: None)

    file = UploadFile(file=io.BytesIO(_image()), filename="rubydust.png")
    response = asyncio.run(getattr(admin, endpoint)([file]))

    assert [r["status"] for r in response["results"]] == ["success"]
    [(name, data)] = uploaded
    assert name.endswith("rubydust.png")
    assert _open(data).format == "JPEG"
