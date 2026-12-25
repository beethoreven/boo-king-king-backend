"""不開資料庫連線，就先認出「不是店家人員」的 LINE 訊息。

bot 只有綁定過 LINE 的店家人員能用，但任何人加了好友都能傳訊息，群組裡也有客人。每一則
都去查資料庫的話，這家店的 Neon 就得一直醒著，而那幾則的答案永遠是同一句。所以把「有
哪些店家人員」記在記憶體裡：

    在名單裡    照常往下走。★ 能不能用仍然由 handler.is_staff 當場查資料庫決定，這裡放行
                不算數——被停用、被改成一般玩家的人立刻就失效，不用等這份名單更新。
    不在名單裡  直接回「沒有權限」那句，不碰資料庫。

名單什麼時候更新：每一則店家人員的訊息都會順手更新（反正連線已經開了）。只有陌生人在傳
的時候，隔 REFRESH_SECONDS 才重讀一次，一天最多 REFRESHES_PER_DAY 次——剛綁定的人第一次
傳訊息時不在名單裡，靠的就是這幾次。用完之後照舊名單回答，隔天恢復。

★ 每家店一份、每個 worker 一份。
"""

from __future__ import annotations

import logging
import threading
import time
from datetime import datetime, timedelta, timezone

import ip_limit
import tenancy
from auth_utils.user_status import active_sql
from db import line_template
from db.connection import pool

log = logging.getLogger(__name__)

REFRESH_SECONDS = 600.0
REFRESHES_PER_DAY = 10
# 同一個人每分鐘最多回幾句「沒有權限」。每回一次就是一個對外的請求。
REPLIES_PER_MINUTE = 5

_TAIPEI = timezone(timedelta(hours=8))
_lock = threading.Lock()


class _Known:
    __slots__ = ("ids", "denied_text", "loaded_at", "day", "used")

    def __init__(self) -> None:
        self.ids: frozenset[str] = frozenset()
        self.denied_text = ""
        self.loaded_at: float | None = None
        self.day = None
        self.used = 0


_known = tenancy.PerTenant(_Known)
_replies = tenancy.PerTenant(ip_limit.Limiter)


def refresh_after(conn) -> None:
    """店家人員的指令處理完之後，用同一條連線順手更新名單。

    ★ 呼叫端要先 commit，而且這裡的失敗只記 log：場次已經訂好了，不能因為名單讀不出來
      （例如有人把那句回覆的大括號改壞了）就連訂好的一起回捲。
    """
    try:
        with conn.cursor() as cur:
            _load(cur)
        conn.commit()
    except Exception as exc:  # noqa: BLE001 - 見上面
        conn.rollback()
        log.warning("LINE 店家人員名單更新失敗：%s", exc)


def _load(cur) -> None:
    from line_utils import handler      # handler 也要用 db.bookings，放在這裡避免繞成一圈

    cur.execute(
        "SELECT line_user_id FROM users "
        f"WHERE line_user_id IS NOT NULL AND role <= 2 AND {active_sql()}"
    )
    ids = frozenset(r[0] for r in cur.fetchall())
    text = line_template.render(cur, "no_permission", owner_name=handler.owner_name(cur))
    state = _known.get()
    with _lock:
        state.ids, state.denied_text, state.loaded_at = ids, text, time.monotonic()


def _may_reload() -> bool:
    """名單舊了、今天的次數還沒用完，才值得為陌生人開一次連線。回 True 就算用掉一次。"""
    state = _known.get()
    today = datetime.now(_TAIPEI).date()
    with _lock:
        if state.loaded_at is not None and time.monotonic() - state.loaded_at < REFRESH_SECONDS:
            return False
        if state.day != today:
            state.day, state.used = today, 0
        if state.used >= REFRESHES_PER_DAY:
            return False
        state.used += 1
        return True


def denial(sender: str | None) -> str | None:
    """要不要直接回絕這個人：回 None 代表他可能是店家人員，往下走；否則回要回他的那句話
    （空字串代表太頻繁了，什麼都不回）。"""
    state = _known.get()
    if sender and sender in state.ids:
        return None
    if _may_reload():
        with pool.connection() as conn, conn.cursor() as cur:
            _load(cur)
        if sender and sender in state.ids:
            return None
    return "" if too_often(sender) else state.denied_text


def too_often(sender: str | None) -> bool:
    """這個人這一分鐘已經回過太多次了嗎。"""
    return ip_limit.check(_replies.get(), sender or "-", "line", REPLIES_PER_MINUTE,
                          block=False) is not None


def reset() -> None:
    """全部店家都清掉。只給測試用。"""
    _known.reset()
    _replies.reset()
