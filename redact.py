"""錯誤訊息寫進 log 之前，遮掉裡面可能夾帶的帳號密碼。

連線函式的錯誤原文有時會把連線字串整串帶出來（值的格式不對時就是），而連線字串裡有
密碼。兩個地方用它：自己要把例外寫進 log 的程式，以及 app.py 掛在根 logger 上的格式器
——後者讓每一行 log（包括套件自己印的、例外的完整堆疊）都遮過一遍，不靠每個寫 log 的
地方記得。
"""

from __future__ import annotations

import logging
import re

# 連線字串裡的帳號密碼（scheme://帳號:密碼@主機）與 password=… 這種寫法。
# ★ scheme:// 之後一路遮到最後一個 @：密碼裡可能有 /（照規定要編碼，但不能指望），
#   遮多了只是少看到主機名稱，遮少了就是密碼進 log。
_SECRET_IN_TEXT = re.compile(
    r"(?i)\b([a-z][a-z0-9+.-]*://)[^\s'\"]*@|\b(password\s*=\s*)('[^']*'|\"[^\"]*\"|\S+)"
)


def redact_secrets(text: str) -> str:
    return _SECRET_IN_TEXT.sub(
        lambda m: f"{m.group(1)}***@" if m.group(1) else f"{m.group(2)}***", text
    )


class RedactingFormatter(logging.Formatter):
    """整行組好之後（含例外的堆疊）再遮。"""

    def format(self, record: logging.LogRecord) -> str:
        return redact_secrets(super().format(record))
