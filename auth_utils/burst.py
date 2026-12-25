"""同一個人一直觸發同一種「請求被擋下」的紀錄時，每 5 分鐘最多寫一次資料庫。

異常紀錄（guard.record）與操作紀錄的被拒（audit.record_denied）本來就會把短時間內
重複的併成一列，但每併一次還是要開一條連線。擋下一個請求應該比服務一個請求便宜，
所以：

    這一陣的第一次    立刻寫，回傳那一列的編號。加點、停權都在這一次決定，不會變慢。
    之後 5 分鐘內     只在記憶體裡把次數加一（absorb 回 True）。
    5 分鐘到了        累積的次數補寫進同一列（flush）；再發生就是新的一陣，又從頭來過。

flush 不靠背景計時器，搭別的請求的便車：任何一個請求為了查身分開了連線，就順手把
到期的補進去（decorators._authenticate），管理員打開紀錄頁、每日批次時也會。

★ 每家店一份、每個 worker 一份。兩個 worker 各自寫自己的第一次，資料庫那邊仍然會
  併成同一列。服務重新啟動時，還沒補寫的次數會遺失，那一列本身還在。
"""

from __future__ import annotations

import logging
import threading
import time
from datetime import datetime, timezone

import tenancy
from bounded import make_room

log = logging.getLogger(__name__)

# 一陣多長。要跟資料庫那邊的合併窗口一樣（guard.MERGE_WINDOW_SECONDS）。
WINDOW_SECONDS = 300.0
# 第一次就寫失敗（資料庫剛好連不上）時，隔多久再試，而不是每個請求都去試一次。
RETRY_SECONDS = 30.0
MAX_KEYS = 2_000

# 補寫次數時順便換成最後一次的內容，跟當場合併的那兩支同一個規則。
_UPDATE = {
    "abuse_log": (
        "UPDATE abuse_log SET hits = hits + %(n)s, last_at = GREATEST(last_at, %(at)s), "
        "path = %(path)s, detail = %(detail)s WHERE id = %(id)s"
    ),
    "audit_log": (
        "UPDATE audit_log SET hits = hits + %(n)s, last_at = GREATEST(last_at, %(at)s), "
        "target = %(target)s WHERE id = %(id)s"
    ),
}


class _Burst:
    __slots__ = ("table", "started", "row_id", "pending", "last_at", "latest")

    def __init__(self, table: str) -> None:
        self.table = table
        self.started = time.monotonic()
        self.row_id: int | None = None
        self.pending = 0
        self.last_at: datetime | None = None
        self.latest: dict = {}

    def over(self) -> bool:
        return time.monotonic() - self.started >= WINDOW_SECONDS


class _State:
    __slots__ = ("running", "ended")

    def __init__(self) -> None:
        self.running: dict[tuple, _Burst] = {}
        # 已經結束、但還有次數沒補寫的那幾陣。
        self.ended: list[_Burst] = []


_state = tenancy.PerTenant(_State)
_lock = threading.Lock()


def absorb(table: str, user_id: int, kind: str, latest: dict) -> bool:
    """這一次只要記在記憶體就好，回 True；回 False 代表呼叫端要去寫資料庫（新的一陣）。

    回 False 之後，呼叫端寫完要呼叫 opened，寫失敗要呼叫 failed。
    """
    key = (table, user_id, kind)
    state = _state.get()
    with _lock:
        burst = state.running.get(key)
        if burst is not None and not burst.over():
            burst.pending += 1
            burst.last_at = datetime.now(timezone.utc)
            burst.latest = latest
            return True
        if burst is not None and burst.pending and burst.row_id is not None:
            state.ended.append(burst)
            del state.ended[:-MAX_KEYS]
        make_room(state.running, MAX_KEYS, _Burst.over)
        # 先把位子佔起來，同時進來的其他請求就會併進這一陣，不會每一個都去開連線。
        state.running[key] = _Burst(table)
        return False


def opened(table: str, user_id: int, kind: str, row_id: int) -> None:
    """第一次寫好了（commit 之後才呼叫）。★ 從這一刻起算 5 分鐘：起算點不能早於資料庫
    那一列的時間，否則 5 分鐘到了再寫時，資料庫會認為還在同一陣裡而不加點。"""
    with _lock:
        burst = _state.get().running.get((table, user_id, kind))
        if burst is not None:
            burst.row_id = row_id
            burst.started = time.monotonic()


def failed(table: str, user_id: int, kind: str) -> None:
    """第一次沒寫成。過 RETRY_SECONDS 再讓下一個請求試。"""
    with _lock:
        burst = _state.get().running.get((table, user_id, kind))
        if burst is not None:
            burst.started = time.monotonic() - WINDOW_SECONDS + RETRY_SECONDS


def forget(table: str, user_id: int | None = None) -> None:
    """管理員清掉紀錄之後呼叫：那幾列不在了，下一次要從新的一列開始。"""
    state = _state.get()
    with _lock:
        for key in [k for k in state.running if k[0] == table and user_id in (None, k[1])]:
            del state.running[key]


def _take(force: bool) -> list[tuple[str, dict]]:
    state = _state.get()
    out = []
    with _lock:
        candidates = state.ended + [b for b in state.running.values() if force or b.over()]
        state.ended = []
        for b in candidates:
            if b.pending and b.row_id is not None:
                out.append((b.table, {"n": b.pending, "at": b.last_at, "id": b.row_id, **b.latest}))
                b.pending = 0
    return out


def flush(conn, *, force: bool = False) -> int:
    """把累積的次數補寫進去並 commit，回傳補了幾列。沒有要補的就完全不碰資料庫。

    force=True：還沒滿 5 分鐘的也補（管理員正要看紀錄、每日批次）。
    ★ 呼叫端自己的交易要先 commit。補寫失敗只記 log：紀錄不該影響主要流程。
    """
    rows = _take(force)
    if not rows:
        return 0
    try:
        with conn.cursor() as cur:
            for table, params in rows:
                cur.execute(_UPDATE[table], params)
        conn.commit()
    except Exception as exc:  # noqa: BLE001 - 見上面
        conn.rollback()
        log.warning("補寫被擋請求的次數失敗：%s", type(exc).__name__)
        return 0
    return len(rows)


def reset() -> None:
    """全部店家都清掉。只給測試用。"""
    _state.reset()
