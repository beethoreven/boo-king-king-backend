"""簡介頁的封面圖與角色圖：收到上傳的檔案 → 驗證 → 縮小 → 轉成 WebP。

## 為什麼一律重新編碼，不直接存原檔

  1. **擋掉偽裝成圖片的檔案。** 只看副檔名或 Content-Type 擋不住「前面是圖片、
     後面藏別的東西」的檔案。重新編碼之後存下來的只有像素，原檔的其他內容
     全部丟掉。
  2. **清掉照片的中繼資料。** 手機拍的照片帶著 EXIF，裡面常有 GPS 座標——
     店家拍店裡的劇本盒，就等於把店的位置（或家裡的位置）公開出去。
     重新編碼時不帶任何 EXIF。
  3. **大小可控。** 原檔可能是 8MB 的相機原圖，每個看簡介的人都要下載一次。
     縮到最長邊 1200px、轉成 WebP 之後通常一兩百 KB。

## 尺寸：不裁切

只限制最大寬度與最大高度，等比例縮進去。直的、橫的、方的都照原比例，
不會被切掉任何一部分（裁哪裡應該是店家自己決定的事，不該由程式猜）。

## 記憶體用量要有上限

所有店共用同一台機器，而 Render 免費方案只有 512MB：一張圖把記憶體吃光，每家店都會
一起中斷。

  - 先只讀表頭的尺寸，超過上限直接拒絕，根本不解碼像素（一張幾 KB 的 PNG 可以宣告
    自己是 50000×50000）。
  - 一律**先縮小、再做其他處理**（轉正、轉色彩）。JPEG 在解碼時就能直接縮到二分之一
    到八分之一，所以相機的原圖再大，用到的記憶體也差不多。
  - PNG、WebP、GIF 與漸進式 JPEG 一定要整張解開才縮得了，像素上限另外訂得比較低。
  - 同一個 worker 同時只轉一張。

## 只讓收的那四種格式的解析器上場

Image.open() 預設會拿每一種它認得的格式（XBM、TIFF、PSD、EPS…幾十種）去試，
認出來就交給那一種格式的解析器讀表頭——**在我們檢查格式之前**。所以就算最後
因為「格式不支援」而拒絕，那個解析器已經跑過一次了，而它的弱點也就打得到：
例如 XBM 的解析有一個 512 位元組就能卡住 CPU 好幾分鐘的檔案、TIFF 的標籤解析
有一個 144 KB 就要吃掉 1.6 GB 記憶體的檔案（Pillow 13.0.0 之前的版本）。
Image.open(formats=...) 讓其他格式的解析器根本不會被叫到。正式店家共用同一個
後端行程，任何一家店的管理員上傳一個這種檔案，所有店會一起停擺。
"""

from __future__ import annotations

import io
import threading
import warnings

from PIL import Image, ImageOps

# 上傳檔案的大小上限（位元組）。app.py 的上傳路由用同一個數字放寬請求大小。
MAX_UPLOAD_BYTES = 5 * 1024 * 1024

# 縮圖之後的最大寬、高（等比例縮進這個框，不裁切）。
MAX_WIDTH = 1200
MAX_HEIGHT = 1600
# 角色圖：平常是縮圖，點開放大最多跟封面一樣大（手機上不到 400px 寬），
# 800 寬在兩倍密度的螢幕上也夠清楚，檔案只有封面的一半左右。
CHARACTER_MAX = (800, 1200)

# 原圖最多幾個像素才肯解開。4000 萬 ≈ 8000×5000，比任何手機或相機的原圖都大，
# 但遠小於「解開來會撐爆記憶體」的尺寸（見檔案開頭）。
MAX_SOURCE_PIXELS = 40_000_000
# 一定要整張解開的那幾種（見檔案開頭）。1600 萬 ≈ 4600×3450，解開約 64 MB。
MAX_FULL_DECODE_PIXELS = 16_000_000

# 同時只轉一張。等不到就請店家再試一次，不要讓請求一直排著。
_converting = threading.Lock()
_CONVERT_WAIT_SECONDS = 30

# 收哪幾種格式。手機的 HEIC 不在裡面：Pillow 沒有外掛讀不了，而 iPhone 從
# 網頁上傳照片時本來就會轉成 JPEG。
#
# 同一份清單也交給 Image.open(formats=...)：只有這幾種格式的解析器會被叫到
# （理由見檔案開頭「只讓收的那四種格式的解析器上場」）。
ACCEPTED_FORMATS = ("JPEG", "PNG", "WEBP", "GIF")

WEBP_QUALITY = 82

# EXIF 裡「照片要怎麼轉才是正的」那一欄。
_ORIENTATION = 0x0112


class CoverError(ValueError):
    """上傳的檔案不能用。訊息直接給店家看。"""


def _plain(img: Image.Image) -> Image.Image:
    """有透明度的轉成 RGBA（WebP 支援），其餘轉成 RGB。已經是的話原樣回去：convert 到
    同一種模式也會多複製一份。"""
    has_alpha = img.mode in ("RGBA", "LA") or (img.mode == "P" and "transparency" in img.info)
    wanted = "RGBA" if has_alpha else "RGB"
    return img if img.mode == wanted else img.convert(wanted)


def to_webp(raw: bytes, max_size: tuple[int, int] = (MAX_WIDTH, MAX_HEIGHT)) -> bytes:
    """驗證並轉檔，等比例縮進 max_size。不合格就拋 CoverError。"""
    if not _converting.acquire(timeout=_CONVERT_WAIT_SECONDS):
        raise CoverError("現在有別的圖片正在處理，請過幾秒再試一次")
    try:
        return _to_webp(raw, max_size)
    finally:
        _converting.release()


def _to_webp(raw: bytes, max_size: tuple[int, int]) -> bytes:
    if not raw:
        raise CoverError("沒有收到圖片")
    if len(raw) > MAX_UPLOAD_BYTES:
        raise CoverError(f"圖片太大（上限 {MAX_UPLOAD_BYTES // (1024 * 1024)} MB）")

    with warnings.catch_warnings():
        # Pillow 對「大但還沒到兩倍上限」的圖只發警告不拋例外，這裡一律當錯誤。
        warnings.simplefilter("error", Image.DecompressionBombWarning)
        try:
            img = Image.open(io.BytesIO(raw), formats=ACCEPTED_FORMATS)
            fmt = img.format
            width, height = img.size          # 只讀表頭，還沒解開像素
        except (Image.DecompressionBombError, Image.DecompressionBombWarning):
            # 尺寸大到 Pillow 在讀表頭時就自己拒絕（超過它內建上限的兩倍）。
            raise CoverError("圖片的像素太多，請先縮小再上傳") from None
        except Exception:  # noqa: BLE001 - 讀不出來就是不是圖片，原因不重要
            raise CoverError("這不是圖片檔，或格式不支援（可用 JPG、PNG、WebP、GIF）") from None

        # ★ 上面的 formats 擋不到這一種：JPEG 的解析器遇到多張圖的 MPO（部分相機與
        #   手機的照片）會回報成 MPO 而不是 JPEG。多影格的檔案不收，維持原本的規則。
        if fmt not in ACCEPTED_FORMATS:
            raise CoverError("格式不支援（可用 JPG、PNG、WebP、GIF）")
        shrinks_while_decoding = fmt == "JPEG" and not img.info.get("progressive")
        limit = MAX_SOURCE_PIXELS if shrinks_while_decoding else MAX_FULL_DECODE_PIXELS
        if width * height > limit:
            raise CoverError("圖片的像素太多，請先縮小再上傳")

        # 色彩描述檔（ICC）先記下來，下面轉檔時帶回去：iPhone 的照片是廣色域，
        # 少了它顏色會變淡。它只描述顏色，不含任何隱私資訊。
        icc_profile = img.info.get("icc_profile")
        try:
            # 手機照片常常是「存成橫的、靠 EXIF 說要轉 90 度」。縮小在轉正之前做，
            # 所以這種圖的框也要跟著橫過來，轉正之後才剛好塞得進 max_size。
            sideways = img.getexif().get(_ORIENTATION) in (5, 6, 7, 8)
            box = (max_size[1], max_size[0]) if sideways else max_size
            if img.mode in ("P", "1") or img.mode.startswith("I"):
                # 這幾種模式直接縮會走樣（縮圖只能挑最近的點），先轉成一般色彩。
                img = _plain(img)
            # ★ 請 JPEG 解碼器直接解成小張的（其他格式這一行沒有作用），一定要在解開之前。
            #   留兩倍的餘裕給後面的縮圖，畫質才不會變差。thumbnail 自己也會這樣做，但它
            #   拿整個框去算倍率：橫的照片配直的框時，算出來是「不用縮」。
            ratio = min(box[0] / width, box[1] / height, 1)
            img.draft(None, (round(width * ratio * 2), round(height * ratio * 2)))
            img.thumbnail(box, Image.Resampling.LANCZOS)
            # 照 EXIF 轉正，再丟掉 EXIF，不然丟掉之後圖會變成躺著的。
            img = ImageOps.exif_transpose(img)
        except Exception:  # noqa: BLE001 - 檔案壞掉、或解開時才發現是炸彈
            raise CoverError("圖片檔損壞，讀不出來") from None

    img = _plain(img)

    out = io.BytesIO()
    # ★ exif 明確給空的：不同版本的 Pillow 對「沒給 exif 時要不要沿用原圖的」
    #   行為不一樣，不能靠預設值。
    save_args = {"format": "WEBP", "quality": WEBP_QUALITY, "method": 4, "exif": b""}
    if icc_profile:
        save_args["icc_profile"] = icc_profile
    img.save(out, **save_args)
    return out.getvalue()
