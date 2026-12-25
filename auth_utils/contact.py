"""玩家自己填的稱呼、LINE ID、手機要長什麼樣子。註冊與修改資料用同一份規則。

店家靠這三樣找得到人，所以格式要對；它們也會出現在通知信、使用者清單與操作紀錄，所以
長度要有上限，而且只能是一行字。

★ 只管玩家自己填的這兩條路。管理員在後台填的不套用（客人留的可能是市話、分機），
  後台另外只看長度（users_admin.py）。
"""

from __future__ import annotations

import re
import unicodedata

NAME_MAX = 30
# LINE ID 官方規定 4 到 20 個字。
LINE_ID_MAX = 20

# LINE ID 允許英數字與 . - _ ——官方允許的就是這些。只認英數字會把合法的
# ID 判成錯誤，使用者會卡在一個他改不掉的紅字上。
LINE_ID_RE = re.compile(r"[A-Za-z0-9._-]+")

# 台灣手機：09 開頭、共 10 碼。
PHONE_RE = re.compile(r"09[0-9]{8}")

# 這三個欄位缺任何一個，就算聯絡資料不完整。
CONTACT_FIELDS = ("name", "line_id", "phone")
LABELS = {"name": "稱呼", "line_id": "LINE ID", "phone": "電話"}

# 換行、控制字元，以及會讓後面的字反過來顯示的方向控制字元。一般的表情符號不受影響。
_BAD_CATEGORIES = {"Cc", "Zl", "Zp"}
_DIRECTION = set("\u202a\u202b\u202c\u202d\u202e\u2066\u2067\u2068\u2069")


class ContactInvalid(ValueError):
    """聯絡資料的格式不對。fields 是 {欄位: 訊息}，跟修改資料時回的一樣。"""

    def __init__(self, fields: dict[str, str]):
        super().__init__("；".join(f"{LABELS[k]}{v}" for k, v in fields.items()))
        self.fields = fields


def text(data: dict, key: str) -> str:
    """取出一欄，去掉頭尾空白。不是文字的一律當成沒填。"""
    value = data.get(key)
    return value.strip() if isinstance(value, str) else ""


def _one_line(value: str) -> bool:
    return not any(c in _DIRECTION or unicodedata.category(c) in _BAD_CATEGORIES for c in value)


def validate(data: dict) -> dict[str, str]:
    """檢查格式，回傳 {欄位: 錯誤訊息}。全部合法就是空 dict。

    空的一律視為「不填」，不是格式錯誤：修改資料時使用者有權把聯絡資料清空，代價是
    訂不了場。註冊時不能空白，那一條在 whitelist.register_self。
    """
    errors = {}
    name, line_id, phone = (text(data, k) for k in CONTACT_FIELDS)
    if len(name) > NAME_MAX:
        errors["name"] = f"最多 {NAME_MAX} 個字"
    elif not _one_line(name):
        errors["name"] = "不能有換行或特殊的控制字元"
    if len(line_id) > LINE_ID_MAX:
        errors["line_id"] = f"最多 {LINE_ID_MAX} 個字"
    elif line_id and not LINE_ID_RE.fullmatch(line_id):
        errors["line_id"] = "只能使用英文、數字與 . - _"
    if phone and not PHONE_RE.fullmatch(phone):
        errors["phone"] = "請輸入 09 開頭的 10 碼手機號碼"
    return errors
