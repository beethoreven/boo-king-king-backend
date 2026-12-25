"""
誰可以使用這個系統——以 users 資料表為準。

用資料庫而不是環境變數：環境變數要重新部署才會生效，資料表則是管理員在
後台改完就即時生效。這個專案本來就有 users 表（帶 status 與 role），
不需要再另外維護一份名單。

授權判斷是「這個 email 在 users 表裡，且 status = 'active'」。
停用帳號只要把 status 改掉，不用刪資料——這也是 mmg.gm{n}_user 敢用陣列
存 user id 的前提（帳號列永遠留著，id 永遠有效）。

★ 這個檢查必須「每次請求都查」，不能在登入時查一次就把結果寫進 session。
   兩者的差別在於撤銷權限多久生效：查一次的話，被停用的帳號會一直用到
   session 自然過期為止（可能是好幾十天）；每次查則是快取 TTL 之內就失效。
   這正是我們敢讓 session token 活很久的原因——安全性由「當下的權限狀態」
   保證，不是靠 token 本身早點過期。

★ 多店家：權限快取是每家店一份。同一個 email 在 A 店是管理員、在 B 店是
   一般玩家（或根本沒註冊）是正常的；快取全行程共用的話，B 店的請求會讀到
   A 店的角色與使用者編號。
"""

from __future__ import annotations

import enum
import logging
import os
import threading
import time

import tenancy
from auth_utils import contact
from auth_utils.user_status import effective_status_sql
from bounded import make_room

log = logging.getLogger(__name__)

# 快取存活秒數。這個查詢會出現在每一個受保護的請求上，沒有快取的話
# 每次請求都要多一次資料庫往返。30 秒是「撤銷權限多快生效」與
# 「省下多少往返」之間的取捨——夠短到管理員停用帳號後幾乎立刻有感，
# 又夠長到把輪詢類的重複查詢吸收掉。
#
# 註：快取不是為了省連線時間。Render 與 Neon 跨區時單次連線＋查詢實測
# 1.2-1.6 秒，同區只要約 30ms，而這裡的部署都在 ap-southeast-1——快取留著是為了省 Neon 免費方案的
# 連線數與 CU 用量，不是為了省那 1.5 秒。要調 TTL 之前請先量現況。
_CACHE_TTL_SECONDS = int(os.environ.get("AUTH_CACHE_TTL_SECONDS", "30"))

# email -> (到期時間戳, 使用者資料 dict 或 None)，每家店一份
_cache = tenancy.PerTenant(dict)
_cache_lock = threading.Lock()
_MAX_ENTRIES = 5_000


def _fetch_user(cur, email: str) -> dict | None:
    """讀一個帳號。★ status 回傳的是**當下生效的**狀態，不是資料庫裡存的字。

    停權是有期限的，而到期那一刻不會有人跑來把狀態改回去（那需要一個每分鐘
    醒來的排程，而那會讓 Neon 永遠不休眠——理由見 db/listing.py）。所以這裡
    直接在 SQL 裡算：banned 但時間已過就等於 active（算式在 auth_utils/user_status.py，
    全後端共用同一條）。

    資料庫裡那個字什麼時候才會被改回來？每週的排程順手做（guard.decay_points）。
    那只是為了讓管理員在使用者清單上看到對的東西，不影響任何判定。
    """
    cur.execute(
        f"""
        SELECT id, email, name, role,
               {effective_status_sql()} AS effective_status,
               banned_until,
               abuse_point
          FROM users WHERE lower(email) = %s
        """,
        (email.lower().strip(),),
    )
    row = cur.fetchone()
    if row is None:
        return None
    uid, mail, name, role, status, banned_until, points = row
    return {
        "id": uid, "email": mail, "name": name, "role": role, "status": status,
        # 停權到期時間要帶出來——被擋下來的人要看到「停到什麼時候」，
        # 只說「你被停權了」會讓他不知道該等還是該打電話。
        "banned_until": banned_until,
        "abuse_point": points,
    }


def get_user(cur, email: str, *, fresh: bool = False) -> dict | None:
    """查使用者資料，帶短期快取。查不到回傳 None。

    fresh=True 會跳過快取直接查資料庫，並順便把結果寫回快取。

    什麼時候該用 fresh：**會佔用稀缺資源的寫入路徑**。快取的代價是
    「帳號被停用後，最多 _CACHE_TTL_SECONDS 秒內仍會被視為有效」。
    對唯讀查詢來說那個窗口無所謂；但對「搶下一個場次名額」這種寫入，
    在窗口內成立的預約會真的佔住位子，而停用帳號並不會把它吐回來——
    要另外人工取消。

    預約是單一短交易，沒有「啟動後跑很久、中途不再檢查授權」的長流程；
    但「窗口內取得的東西撤銷不回來」跟流程長短無關，而且預約的資源
    有庫存、會被搶。

    成本很低，值得用在預約寫入上：多一次索引查詢（同區約 4ms），
    而預約的頻率是平時每天個位數、尖峰每分鐘幾十筆。
    """
    key = (email or "").lower().strip()
    if not key:
        return None

    cache = _cache.get()
    now = time.monotonic()
    if not fresh:
        with _cache_lock:
            hit = cache.get(key)
            if hit and hit[0] > now:
                return hit[1]

    # 刻意在鎖外面查資料庫。鎖只保護那個 dict 的讀寫，不能包住網路操作——
    # 一旦把資料庫查詢放進鎖裡，任何一次連線變慢都會讓所有等著查權限的
    # 請求一起卡住，整個站看起來就像凍結了。
    user = _fetch_user(cur, key)

    with _cache_lock:
        make_room(cache, _MAX_ENTRIES, lambda hit: hit[0] <= now)
        cache[key] = (now + _CACHE_TTL_SECONDS, user)
    return user


# peek 用的哨兵（公開，require_auth 要用）。快取裡「查過、確認這個 email 沒註冊」存的就是 None，
# 跟「沒查過」是兩回事——用 None 當作「沒查過」會讓未註冊的人每次請求都
# 重新查一次資料庫，而那正是最該被擋下來的那種流量。
MISS = object()


def peek(email: str):
    """只查快取，不碰資料庫。沒查過就回 MISS，查過就回使用者資料或 None。

    給 require_auth 用：跟 sessions.resolve_cached 搭配，兩層都命中的請求
    完全不需要開連線。★ 不要拿這支做授權判斷以外的事——它不會續期，
    也不會在快取過期時自己去補。
    """
    key = (email or "").lower().strip()
    if not key:
        return MISS
    cache = _cache.get()
    now = time.monotonic()
    with _cache_lock:
        hit = cache.get(key)
        if hit is not None and hit[0] > now:
            return hit[1]
    return MISS


def is_permitted_user(cur, email: str, *, fresh: bool = False) -> bool:
    """這個 email 現在可以使用系統嗎。

    預約寫入路徑請傳 fresh=True，理由見 get_user。
    """
    user = get_user(cur, email, fresh=fresh)
    return bool(user and user["status"] == "active")


def invalidate(email: str | None = None) -> None:
    """清掉快取（目前這家店的）。改動使用者權限後呼叫，讓變更立即生效而不用等 TTL。"""
    cache = _cache.get()
    with _cache_lock:
        if email is None:
            cache.clear()
        else:
            cache.pop(email.lower().strip(), None)


class Binding(enum.Enum):
    """bind_google_account 的結果。"""

    FIRST = "first"   # 這個帳號還沒記下 Google 帳號，這次記下了
    SAME = "same"     # 本來記的就是這個 Google 帳號
    OTHER = "other"   # 不是這個帳號綁定的 Google 帳號


def bind_google_account(cur, user: dict, google_sub: str) -> Binding | None:
    """登入時：這個帳號第一次登入就記下 Google 帳號的編號，之後要一樣才算數。

    回傳 Binding，或 None：讀到帳號之後、記下之前，管理員剛好把這個帳號的 email
    改掉了。呼叫端要分得出 FIRST 與 SAME：第一次記下時，這個 email 名下原本的
    session 都沒比對過 Google 帳號，要全部撤銷（見 app.py 的 login）。

    為什麼要多這一道、什麼時候清掉重記，見 db/schema.py 的 google_sub。

    ★ 先鎖住這一列再讀（FOR UPDATE）：兩個不同的 Google 帳號同時第一次登入，第二個
      要等第一個 commit，讀到的是第一個記下的編號，被擋下。沒有這把鎖的話，兩個都
      讀到「還沒記」、都以為自己是第一次，後寫的蓋掉先寫的。
    ★ 不自動改綁：編號不一樣就是不同的 Google 帳號，就算 email 一樣。
    ★ 除了 id，email 也要還是登入時讀到的那一個。管理員改 email 會清空綁定；只比 id
      的話，等列鎖的這一句會在改完之後執行，把舊 email 的 Google 帳號記到這個已經
      換了 email 的帳號上，新 email 的主人反而登不進來。
    """
    cur.execute(
        "SELECT google_sub FROM users WHERE id = %s AND lower(email) = lower(%s) FOR UPDATE",
        (user["id"], user["email"]),
    )
    row = cur.fetchone()
    if row is None:
        return None
    if row[0] is None:
        cur.execute("UPDATE users SET google_sub = %s WHERE id = %s", (google_sub, user["id"]))
        return Binding.FIRST
    return Binding.SAME if row[0] == google_sub else Binding.OTHER


# ── 一家店新增帳號的總量上限 ─────────────────────────────────
#
# 任何有 Google 帳號的人都能自己註冊，每個帳號各有每分鐘 guard.RATE_LIMIT_PER_MINUTE 次
# 的額度。同一個 IP 的總量有 ip_guard 擋，但換 IP（手機網路、VPN）一直開新帳號，每多
# 一個帳號就多一份額度。這裡不看 IP，看的是這家店最近新增了幾個帳號：開帳號的速度
# 有上限，額度就不能無限疊上去。
#
# 數字怎麼訂的：這是一家小店的預約系統，正常一天新增的玩家是個位數，開賣當天一小時
# 湧進十幾個人就算很多了。超過上限的人看到「請稍後再試或聯絡店家」，不是永久被擋。
#
# ★ 數的是資料庫裡的 users.created_at，不是記憶體裡的計數：每個 worker、每次重啟都
#   看得到同一個數字，而且自然是每家店一份（每家店自己的資料庫）。
# ★ 管理員在後台新增的帳號也算在裡面（一樣有 created_at）。那種一次只加一兩個，
#   影響不到上限。
REGISTRATIONS_PER_HOUR = 30
REGISTRATIONS_PER_DAY = 100


class RegistrationsFull(Exception):
    """這家店最近新增的帳號已經到上限。"""


def _check_registration_budget(cur) -> None:
    # 兩個人同時註冊時，各自數到 29 再各自寫進去就會超過。用交易層級的鎖排隊，
    # commit 或 rollback 時自動放掉；只有註冊會拿這把鎖，不影響其他請求。
    cur.execute("SELECT pg_advisory_xact_lock(hashtext('boo-king-king:register'))")
    cur.execute(
        "SELECT count(*) FILTER (WHERE created_at > NOW() - interval '1 hour'), "
        "       count(*) FILTER (WHERE created_at > NOW() - interval '1 day') "
        "  FROM users WHERE created_at > NOW() - interval '1 day'"
    )
    last_hour, last_day = cur.fetchone()
    if last_hour >= REGISTRATIONS_PER_HOUR or last_day >= REGISTRATIONS_PER_DAY:
        log.warning(
            "註冊被擋：這家店最近一小時新增 %s 個、一天新增 %s 個帳號，到上限了",
            last_hour, last_day,
        )
        raise RegistrationsFull("現在註冊的人太多，請過一陣子再試，或直接聯絡店家。")


def register_self(cur, email: str, data: dict, *, google_sub: str | None = None) -> dict:
    """使用者自己填完聯絡資料、建立帳號。回傳新建的使用者。

    ★ email 一律取自呼叫端傳進來的「session 裡那個」，不是使用者送上來的
      欄位。前端的 email 欄位是唯讀的顯示用途，就算有人改了它、或直接打
      API 帶別的 email，也影響不到這裡——身分只由 Google 驗過的那一個決定。

    ★ google_sub 是他登入那一刻的 Google 帳號（存在那張 session，見
      sessions.pending_google_sub），一起記下來，下次登入就要對得上。
      這一版之前登入、還沒註冊的人沒有它，傳 None，下次登入時才記。

    ★ 角色寫死 3（一般玩家）。開放讓呼叫端指定，等於讓任何人自己註冊成
      管理員。

    ★ 已經在名單裡就拒絕，不論狀態。這條是給停權用的：如果被停權的人
      可以重新註冊一次把自己變回 active，停權就完全沒有意義了。
    """
    email = (email or "").strip().lower()
    if not email:
        raise ValueError("缺少 email")

    # 先看填的東西對不對，再碰資料庫：填錯的人看到的是哪一格要改，也不佔用註冊的名額。
    name, line_id, phone = (contact.text(data, k) for k in contact.CONTACT_FIELDS)
    missing = [contact.LABELS[k] for k in contact.CONTACT_FIELDS if not contact.text(data, k)]
    if missing:
        raise ValueError("以下欄位不能空白：" + "、".join(missing))
    errors = contact.validate(data)
    if errors:
        raise contact.ContactInvalid(errors)

    cur.execute("SELECT status FROM users WHERE lower(email) = %s", (email,))
    row = cur.fetchone()
    if row is not None:
        raise ValueError("這個帳號已經註冊過了")

    _check_registration_budget(cur)

    cur.execute(
        "INSERT INTO users (email, name, role, status, line_id, phone, google_sub) "
        "VALUES (%s, %s, 3, 'active', %s, %s, %s) "
        "RETURNING id, email, name, role, status",
        (email, name, line_id, phone, google_sub),
    )
    uid, mail, nm, role, status = cur.fetchone()
    invalidate(email)
    return {"id": uid, "email": mail, "name": nm, "role": role, "status": status}
