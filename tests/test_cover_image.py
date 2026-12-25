"""上傳圖（簡介頁的封面、角色圖）的把關：只有 JPEG、PNG、WebP、GIF 的解析器會被叫到。

為什麼要擋在「解析器被叫到」之前，見 admin_utils/cover_image.py 開頭。這裡不需要
資料庫，直接呼叫 to_webp()。
"""

from __future__ import annotations

import io
import struct
import time
import zlib

import pytest
from PIL import (BmpImagePlugin, EpsImagePlugin, IcoImagePlugin, Image, PcxImagePlugin,
                 PpmImagePlugin, TgaImagePlugin, TiffImagePlugin, XbmImagePlugin)

from admin_utils import cover_image


def _saved(img: Image.Image, fmt: str, **kw) -> bytes:
    buf = io.BytesIO()
    img.save(buf, fmt, **kw)
    return buf.getvalue()


def _png_header_only(width: int, height: int) -> bytes:
    """只有表頭的 PNG：宣告一個尺寸，後面幾乎沒有像素資料。讀表頭的程式只看得到尺寸。"""
    def chunk(kind: bytes, data: bytes) -> bytes:
        return (struct.pack(">I", len(data)) + kind + data
                + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF))
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr)
            + chunk(b"IDAT", zlib.compress(b"\x00")) + chunk(b"IEND", b""))


# 不收的格式：(名稱, 解析器的類別, 產生檔案的方式)。都是 Pillow 認得、而且以前會
# 先被解析一次才被「格式不支援」擋下來的。
_EPS = b"%!PS-Adobe-3.0 EPSF-3.0\n%%BoundingBox: 0 0 16 16\n%%EndComments\nshowpage\n"
REFUSED = [
    ("XBM", XbmImagePlugin.XbmImageFile, lambda: _saved(Image.new("1", (16, 16)), "XBM")),
    ("TIFF", TiffImagePlugin.TiffImageFile, lambda: _saved(Image.new("RGB", (16, 16)), "TIFF")),
    ("BMP", BmpImagePlugin.BmpImageFile, lambda: _saved(Image.new("RGB", (16, 16)), "BMP")),
    ("ICO", IcoImagePlugin.IcoImageFile, lambda: _saved(Image.new("RGBA", (16, 16)), "ICO")),
    ("PPM", PpmImagePlugin.PpmImageFile, lambda: _saved(Image.new("RGB", (16, 16)), "PPM")),
    ("PCX", PcxImagePlugin.PcxImageFile, lambda: _saved(Image.new("RGB", (16, 16)), "PCX")),
    ("TGA", TgaImagePlugin.TgaImageFile, lambda: _saved(Image.new("RGB", (16, 16)), "TGA")),
    ("EPS", EpsImagePlugin.EpsImageFile, lambda: _EPS),
]


@pytest.mark.parametrize("name, parser, make", REFUSED, ids=[r[0] for r in REFUSED])
def test_other_formats_are_refused_before_their_parser_runs(name, parser, make, monkeypatch):
    calls = []
    original = parser._open

    def spy(self):
        calls.append(name)
        return original(self)

    monkeypatch.setattr(parser, "_open", spy)
    data = make()
    with pytest.raises(cover_image.CoverError, match="格式不支援"):
        cover_image.to_webp(data)
    assert calls == [], f"{name} 的解析器不該被叫到——它的弱點在格式檢查之前就打得到"


@pytest.mark.parametrize("fmt, mode", [("JPEG", "RGB"), ("PNG", "RGBA"), ("WEBP", "RGB"), ("GIF", "P")])
def test_the_four_accepted_formats_still_convert(fmt, mode):
    out = cover_image.to_webp(_saved(Image.new(mode, (2000, 1000)), fmt))
    img = Image.open(io.BytesIO(out))
    assert img.format == "WEBP"
    assert img.size == (1200, 600), "等比例縮進 1200×1600"


def test_multi_picture_jpeg_is_still_refused():
    """JPEG 的解析器遇到 MPO（一個檔案裝好幾張圖）會回報成 MPO，formats 擋不到，
    要靠後面那一道格式檢查。"""
    first, second = Image.new("RGB", (32, 32), "red"), Image.new("RGB", (32, 32), "blue")
    data = _saved(first, "MPO", save_all=True, append_images=[second])
    with pytest.raises(cover_image.CoverError, match="格式不支援"):
        cover_image.to_webp(data)


@pytest.mark.parametrize("width, height", [
    (8000, 6000),     # 4800 萬：超過我們自己的上限（4000 萬）
    (10000, 9000),    # 9000 萬：Pillow 會先發警告，這裡當成錯誤
    (50000, 50000),   # 25 億：Pillow 讀表頭時就自己拒絕
])
def test_huge_declared_sizes_are_refused_without_decoding(width, height):
    with pytest.raises(cover_image.CoverError, match="像素太多"):
        cover_image.to_webp(_png_header_only(width, height))


def test_a_gif_with_a_huge_comment_does_not_stall():
    """Pillow 13.0.0 之前，GIF 註解是一段一段接起來的，花的時間跟檔案大小的平方成正比：
    4 MB 的註解在開發機上要 5 秒多，Render 免費方案的 CPU 只有十分之一。
    升級之後同一個檔案約 0.06 秒。上限給得很寬，只防有人把 Pillow 降回舊版。"""
    data = _saved(Image.new("P", (4, 4)), "GIF", comment=b"x" * 4_000_000)
    started = time.perf_counter()
    cover_image.to_webp(data)
    assert time.perf_counter() - started < 2


# ── 記憶體用量 ───────────────────────────────────────────────────

_MEASURE = """
import io, resource, sys
from PIL import Image
from admin_utils import cover_image
raw = open(sys.argv[1], "rb").read()
cover_image.to_webp(open(sys.argv[2], "rb").read())        # 先轉一張小的，把編碼器載進來
unit = 1 if sys.platform == "darwin" else 1024
before = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss * unit
out = Image.open(io.BytesIO(cover_image.to_webp(raw)))
after = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss * unit
print(out.size[0], out.size[1], (after - before) // (1024 * 1024))
"""


def test_a_forty_megapixel_photo_does_not_need_forty_megapixels_of_memory(tmp_path):
    """在另一個行程裡量：整張解開是 160 MB，先縮再處理只用到其中一小部分。"""
    import subprocess
    import sys
    from pathlib import Path

    big, small = tmp_path / "big.jpg", tmp_path / "small.jpg"
    Image.new("L", (8000, 5000), 90).convert("RGB").save(big, "JPEG", quality=70)
    Image.new("RGB", (64, 64), "red").save(small, "JPEG")
    out = subprocess.run([sys.executable, "-c", _MEASURE, str(big), str(small)],
                         cwd=Path(cover_image.__file__).resolve().parent.parent,
                         capture_output=True, text=True, check=True)
    width, height, grown_mb = map(int, out.stdout.split())
    assert (width, height) == (1200, 750)
    assert grown_mb < 90, f"多用了 {grown_mb} MB"


@pytest.mark.parametrize("fmt, extra", [("PNG", {}), ("WEBP", {"quality": 1, "method": 0}),
                                        ("JPEG", {"progressive": True, "quality": 20})])
def test_formats_that_must_be_fully_decoded_have_a_lower_limit(fmt, extra):
    raw = _saved(Image.new("RGB", (4100, 4000), "white"), fmt, **extra)      # 1640 萬像素
    with pytest.raises(cover_image.CoverError, match="像素太多"):
        cover_image.to_webp(raw)


@pytest.mark.parametrize("orientation, expected", [(1, (900, 675)), (6, (900, 1200)), (8, (900, 1200))])
def test_sideways_photos_fill_the_same_box_after_being_turned(orientation, expected):
    """直拍的照片存成橫的：轉正之後才是要塞進框裡的樣子，而且方向要對。"""
    img = Image.new("RGB", (4000, 3000), "blue")
    img.paste("red", (0, 0, 2000, 3000))              # 存檔的樣子：左半紅、右半藍
    exif = Image.Exif()
    exif[0x0112] = orientation
    out = Image.open(io.BytesIO(cover_image.to_webp(_saved(img, "JPEG", exif=exif), (900, 1600))))
    assert out.size == expected
    w, h = out.size
    red_at = {1: (w // 4, h // 2), 6: (w // 2, h // 4), 8: (w // 2, h * 3 // 4)}[orientation]
    r, _g, b = out.convert("RGB").getpixel(red_at)
    assert r > 200 and b < 60
    assert not dict(out.getexif())


def test_transparency_and_palettes_survive_shrinking():
    logo = Image.new("RGBA", (3000, 1000), (0, 0, 0, 0))
    logo.paste((255, 0, 0, 255), (0, 0, 1500, 1000))
    out = Image.open(io.BytesIO(cover_image.to_webp(_saved(logo, "PNG"))))
    assert out.mode == "RGBA" and out.size == (1200, 400)
    assert out.getpixel((1000, 200))[3] == 0 and out.getpixel((200, 200))[:3] > (240, 0, 0)

    gradient = Image.linear_gradient("L").resize((2400, 2400)).convert("P")
    out = Image.open(io.BytesIO(cover_image.to_webp(_saved(gradient, "GIF"))))
    assert out.size == (1200, 1200)


def test_only_one_image_is_converted_at_a_time(monkeypatch):
    monkeypatch.setattr(cover_image, "_CONVERT_WAIT_SECONDS", 0.05)
    raw = _saved(Image.new("RGB", (20, 20)), "PNG")
    with cover_image._converting:
        with pytest.raises(cover_image.CoverError, match="再試一次"):
            cover_image.to_webp(raw)
    assert cover_image.to_webp(raw), "上一張做完就輪得到"
    with pytest.raises(cover_image.CoverError):
        cover_image.to_webp(b"not an image")
    assert cover_image.to_webp(raw), "失敗也要把位子讓出來"
