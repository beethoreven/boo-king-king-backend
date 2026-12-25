"""簡介頁的瀏覽紀錄：誰（IP）在什麼時候看了哪一齣，先記在記憶體，搭便車寫進資料庫。

簡介頁的內容與圖片由前端站直接回（見 publish.py），這個後端不會知道有人看了。所以前端
畫完頁面之後，另外送一個不帶內容的請求過來記一筆（app.py 的 public_intro_view）。這份
紀錄是出事時追查用的，不是統計報表。

  ★ **瀏覽永遠不會叫醒資料庫。** 紀錄只放進記憶體；寫進去的時機是資料庫本來就醒著的
    時候：有人登入操作、連線已經開了（save_views 由 decorators._authenticate 呼叫，
    十分鐘最多一次），以及每日批次。
    代價：服務重新啟動、休眠時，還沒寫進去的那幾筆會遺失。這是刻意的取捨。
  ★ 每個 IP 每分鐘最多記 VIEWS_PER_MINUTE 次，暫存最多 _MAX_BUFFERED_VIEWS 筆，再多就
    丟掉新的。
  ★ 每家店一份、每個 worker 一份（tenancy.PerTenant）。

另外存 X-Forwarded-For 的原始整串（保留右邊可信的那一段），判讀規則（見 ip_limit.py）要改
也能回頭重新判讀。
"""

from __future__ import annotations

import logging
import os
import threading
import time
from datetime import datetime, timezone

import ip_limit
import tenancy
from db import intro as intro_db

log = logging.getLogger(__name__)

VIEWS_PER_MINUTE = int(os.environ.get("INTRO_RATE_PER_MINUTE", "30"))
SAVE_EVERY_SECONDS = 600.0
_MAX_BUFFERED_VIEWS = 2_000
# 存進資料庫前截短。這個欄位是使用者送來的任意字串。
_MAX_HEADER_CHARS = 300
_MAX_ID = 2**31 - 1

_lock = threading.Lock()


class _Views:
    __slots__ = ("rows", "dropped", "saved_at")

    def __init__(self) -> None:
        self.rows: list[tuple] = []
        self.dropped = 0
        self.saved_at = time.monotonic()


_limiters = tenancy.PerTenant(ip_limit.Limiter)
_views = tenancy.PerTenant(_Views)


def check_rate(ip: str) -> int | None:
    """記一次請求。被擋時回傳建議的重試秒數，否則 None。"""
    return ip_limit.check(_limiters.get(), ip, "view", VIEWS_PER_MINUTE)


def record_view(mmg_id: int, ip: str, chain: str, user_agent: str) -> None:
    """記一筆瀏覽（只放在記憶體）。"""
    if not 0 < mmg_id <= _MAX_ID:
        return
    v = _views.get()
    row = (mmg_id, ip, chain or None, (user_agent or "")[:_MAX_HEADER_CHARS] or None,
           datetime.now(timezone.utc))
    with _lock:
        if len(v.rows) >= _MAX_BUFFERED_VIEWS:
            v.dropped += 1
        else:
            v.rows.append(row)


def take_views() -> list[tuple]:
    """把目前這家店暫存的瀏覽紀錄全部拿出來（交給 db/intro.insert_views 寫入）。"""
    v = _views.get()
    with _lock:
        rows, v.rows = v.rows, []
        v.saved_at = time.monotonic()
    return rows


def give_back(rows: list[tuple]) -> None:
    """寫入失敗時放回去，下一次再試（超過上限的部分丟掉）。"""
    v = _views.get()
    with _lock:
        room = _MAX_BUFFERED_VIEWS - len(v.rows)
        v.rows[:0] = rows[:max(0, room)]
        v.dropped += max(0, len(rows) - room)


def save_views(conn) -> None:
    """用別人已經開好的連線，把暫存的寫進去。沒有東西、或離上次不到 SAVE_EVERY_SECONDS
    就什麼都不做。★ 呼叫端自己的交易要先 commit；失敗只記 log，不影響那個請求。"""
    v = _views.get()
    with _lock:
        if not v.rows or time.monotonic() - v.saved_at < SAVE_EVERY_SECONDS:
            return
    rows = take_views()
    try:
        with conn.cursor() as cur:
            intro_db.insert_views(cur, rows)
        conn.commit()
    except Exception as exc:  # noqa: BLE001 - 觀測用的旁支
        conn.rollback()
        give_back(rows)
        log.warning("簡介頁瀏覽紀錄寫入失敗：%s", type(exc).__name__)


def stats() -> dict:
    """目前這家店的暫存狀況（給 /internal/idle-gap-stats）。不碰資料庫。"""
    v = _views.get()
    with _lock:
        local = {"buffered_views": len(v.rows), "dropped_views": v.dropped}
    return {**local, **ip_limit.stats(_limiters.get())}
