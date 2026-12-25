"""`/api/mmg/<id>/slot` 的回應快取。純記憶體，沒有額外的服務。

## 這是拿來擋什麼

開賣尖峰真正的負載不是預約筆數，是「還有沒有位子」被重複整理。實測的
形態是：一分鐘內成立 30-36 筆預約，但同一分鐘的讀取是好幾百到上千次。
兩者差一到兩個數量級，而每一次讀取都要開一條連線、跑四個查詢，並且把
Neon 從休眠叫醒（每月只有 100 CU-hours）。

擋掉的是那些讀取。寫入路徑一步都不動——精準性由 Postgres 的唯一性約束
保證，跟這裡無關。

## 為什麼不是 Redis

原本規劃用 Redis，2026-09-01 改成行程內快取。理由是這個用途下 Redis
幾乎沒有多換到東西：

  跨 worker 共用    對**限流**是必要的（120 變成 240 就是規則壞了），
                    對**快取**只影響命中率——兩個 worker 各自 miss 一次，
                    不會有任何東西算錯。
  命中率            共用一份 ~96%，每 worker 一份 ~92%。差四個百分點。
  失效紀律的成本    **完全一樣**。Redis 沒有讓那件事變便宜。

換到的四個百分點，要付的是多一個服務、每家店一份實例、一組連線失敗的
處理、以及「Redis 重啟了」這個情境。不划算。

★ 同一個專案裡已經有一份同樣形狀的東西在跑：`auth_utils/whitelist.py`
  用字典 + TTL + 鎖 + 明確失效，快取「這個帳號還有效嗎」。

## 失效是粗粒度的，而且刻意如此

任何預約寫入都清空**整份**快取，不是只清那一個時段。

看起來浪費，但算一下不是：尖峰一分鐘 1000 次讀取配 36 次寫入，等於每
一「代」快取平均服務 28 次讀取、只有第一次未命中——命中率仍然是 96%，
跟精準失效沒有差別。因為**讀取遠多於寫入，粗粒度的代價自動被攤平**。

換到的是正確性上的保證：不需要推理「這次寫入該清哪些鍵」。而那個推理
在這裡特別容易錯，因為 `has_room_conflict` 是**跨劇本、跨時間區間**的
——A 劇本 10:00 開一場 12 小時的戲，會讓同一間包廂裡 B 劇本從 10:00 到
22:30 的每一個時段都變成「撞期」。精準失效要算出那整個區間裡的所有
劇本與時段；清空不用。

規則只有一句：**會改變這個回應的寫入，寫完就清**。回應裡有六樣東西，
分別被兩類寫入改到：

    預約寫入   taken / has_booked / is_full / has_conflict
               create_booking、bookings_admin.update、record_deposit、
               confirm_gm、profile.delete_self、三支排程
    設定變更   capacity（waitlist_limit）、is_open（排期與上下架）、名稱
               mmg_admin.update / create、schedule.set_rules、
               listing.sync_status（真的有劇本到點才清）

走 db/bookings.py 那幾支寫入函式的路徑，失效寫在函式裡面、自動被涵蓋；
自己下 UPDATE 的路徑（管理員那幾支、profile.delete_self）各自補一行。

★ 2026-09-13 之前只有 create_booking 與三支排程在清，其餘六條路都沒有。
  沒有人發現是因為期限只有 3 秒：症狀是「三秒內的空位顯示落後一步」，
  而且按下去之後後端會在 advisory lock 底下重算，該擋的照樣擋。補齊之後
  期限要擋的只剩下面那兩件——那兩件是失效**結構上**做不到的。

★ 清的成本可以忽略，但這不代表可以到處清：這幾條路都是一天幾次的寫入，
  而 create_booking 本來就每筆都清。**絕對不要把 clear() 放進讀取路徑**，
  那等於把快取關掉又付了鎖的代價。

## 期限不是可選的

`_TTL_SECONDS` 是最後一道防線，擋的是失效擋不住的那些：

  1. 經典競態：讀取未命中 → 去資料庫拿到值 → **就在這個瞬間**有人寫入
     並清空快取（但快取本來就是空的，清了個寂寞）→ 讀取這時才把過期的
     值寫進快取。沒有後續的寫入會來清它。
  2. 隔壁的 worker：快取是**每個行程一份**，而正式環境是
     `gunicorn --workers 2`。任何一次 clear() 只清得掉處理那個請求的
     worker，另一個 worker 手上的舊值只有期限管得到。也就是說補不補
     clear() 決定的是「其中一個 worker 準不準」，期限多長決定的是
     「另一個 worker 最多錯多久」——**後者才是上限**。

期限把「錯到有人發現為止」壓成「最多錯 N 秒」。設 0 等於整個關掉快取，
那是出事時的第一個開關。

## 這裡不放什麼

★ 回應裡沒有任何跟使用者有關的欄位（只有 mmg_id、名稱、日期時間、容量、
  已排隊組數、幾個布林值），所以跨使用者共用是安全的。排隊清單與撞期
  細節是**刻意不回傳**的，見 app.py 裡 get_slot 的註解——真要放進來，
  這份快取就必須改成 per-user，那時整件事的效益就沒了。
"""

from __future__ import annotations

import os
import threading
import time

import tenancy
from bounded import make_room

# 一筆快取活多久。3 秒是在「省下多少查詢」與「最多錯多久」之間取的：
#
# 開賣那一分鐘值大約每 2 秒變一次，所以再長也沒有意義；而縮短的代價
# 比直覺小——1000 次讀取分佈在 60 秒裡，3 秒期限約 20 次未命中、1 秒
# 期限約 60 次，命中率從 98% 掉到 94%。**縮短期限幾乎不損失效益**，
# 所以有疑慮時往短的設。
#
# ★ 設成 0 就是整個停用（get 永遠 miss）。出事時的第一個開關。
#
# ★ 要拉長之前先讀這一段：快取是**每個行程一份**，而正式環境是
#   gunicorn --workers 2。任何一次 clear() 只清得掉處理那個請求的 worker，
#   另一個 worker 手上的舊值只有期限管得到。也就是說「有沒有補 clear()」
#   決定的是其中一個 worker 準不準，「期限多長」決定的是另一個 worker 最多
#   錯多久——後者才是上限。3 秒時兩者都無感；拉到 30 秒，店家在櫃檯取消
#   一筆之後，有一半的讀取會看到半分鐘的舊答案。
_TTL_SECONDS = float(os.environ.get("SLOT_CACHE_TTL_SECONDS", "3"))

# 每家店最多記幾個時段（見 bounded.py）。日期與時間是請求帶來的，而過期的那幾筆要等
# 有人訂場才會整份清掉。
_MAX_ENTRIES = 2_000


class _State:
    """一家店的那一份。

    ★ 每家店一份，不是把店家塞進 key。兩家店的劇本編號各自從 1 開始，
      key 只有 (劇本, 日期, 時間) 的話，A 店 1 號劇本的時段會被 B 店 1 號
      劇本的查詢讀到（劇本名稱、容量都是 A 店的）。分開放還有一個好處：
      clear() 只清這家店的，別家的快取不會因為這家店有人訂場就作廢。
    """

    __slots__ = ("entries", "hits", "misses", "clears")

    def __init__(self) -> None:
        # (mmg_id, 日期 ISO, 時間 HH:MM) -> (到期的 monotonic 時間, 回應 dict)
        self.entries: dict[tuple[int, str, str], tuple[float, dict]] = {}
        # 診斷用的計數。命中率是「這件事到底值不值得做」的唯一答案，
        # 不量的話就只能繼續用猜的。
        self.hits = 0
        self.misses = 0
        self.clears = 0


_state = tenancy.PerTenant(_State)
_lock = threading.Lock()


def enabled() -> bool:
    return _TTL_SECONDS > 0


def key(mmg_id: int, session_date, session_time) -> tuple[int, str, str]:
    """把三個值正規化成鍵。

    日期與時間一律轉成字串再當鍵：呼叫端拿到的可能是 date/time 物件、
    也可能是字串，兩種混用會讓同一個時段變成兩個鍵——那不會報錯，只會
    讓命中率安靜地砍半。
    """
    d = session_date if isinstance(session_date, str) else session_date.isoformat()
    t = session_time if isinstance(session_time, str) else session_time.strftime("%H:%M")
    return (mmg_id, d, t)


def get(k: tuple[int, str, str]) -> dict | None:
    """取一筆還沒過期的快取（目前這家店的）。沒有就回 None。"""
    if _TTL_SECONDS <= 0:
        return None
    state = _state.get()
    now = time.monotonic()
    with _lock:
        hit = state.entries.get(k)
        if hit is not None and hit[0] > now:
            state.hits += 1
            # 回複本。呼叫端拿去改（例如補上欄位）不該污染快取裡那一份。
            return dict(hit[1])
        state.misses += 1
        return None


def put(k: tuple[int, str, str], value: dict) -> None:
    """放一筆進去（目前這家店的）。"""
    if _TTL_SECONDS <= 0:
        return
    state = _state.get()
    now = time.monotonic()
    with _lock:
        make_room(state.entries, _MAX_ENTRIES, lambda hit: hit[0] <= now)
        state.entries[k] = (now + _TTL_SECONDS, dict(value))


def clear() -> None:
    """清空目前這家店的整份快取。任何預約寫入都要呼叫——理由見檔案開頭。

    ★ 這支被呼叫的位置在寫入函式**裡面**，也就是在交易 commit 之前。
      清空到 commit 之間有一個很短的窗口，落在那裡的讀取會快取到寫入前
      的值。那正是上面說的競態，由期限收尾——把失效搬到呼叫端的
      commit 之後可以縮小窗口，但代價是每個呼叫端都要記得補一行，
      而漏掉一個的後果比這個窗口嚴重得多。
    """
    state = _state.get()
    with _lock:
        state.entries.clear()
        state.clears += 1


def stats() -> dict:
    """目前這家店的命中率等統計。★ 這支不可以碰資料庫（跟 idle_gap.stats 同理）。"""
    state = _state.get()
    with _lock:
        total = state.hits + state.misses
        return {
            "enabled": _TTL_SECONDS > 0,
            "ttl_seconds": _TTL_SECONDS,
            "entries": len(state.entries),
            "hits": state.hits,
            "misses": state.misses,
            "hit_rate": round(state.hits / total, 3) if total else None,
            "clears": state.clears,
            "pid": os.getpid(),
            "note": (
                "per-process：多 worker 時每個 worker 各有一份快取，"
                "這裡的命中率是該 worker 自己的。全站命中率會略低於"
                "單一 worker 的觀測值。"
            ),
        }
