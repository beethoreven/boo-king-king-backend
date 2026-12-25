"""
應用程式自己簽發的登入 session——跟 Google ID Token 完全脫鉤。

背景：Google ID Token 效期固定約 1 小時。直接把它當成前端每支 API 都要帶的
長效憑證，等於整個工作階段每小時被打斷一次；對預約系統來說，最糟的觸發時機是玩家填完資料、按下送出的那一刻。

設計：
- token 是隨機字串加上這家店的簽章（見下方「token 的形狀與簽章」），不是
  JWT，前端不需要、也不應該嘗試解析它。
- 資料庫只存 token 的 SHA-256（sessions 表的 token_hash），不存原文：資料庫
  的備份、匯出或查詢結果外流時，拿到的值不能直接拿來登入。token 有 160 位元
  的亂數，不必加鹽或用慢雜湊——那是給人選的、猜得到的密碼用的。
- 「滑動式」有效期：每次成功查驗都把 last_seen_at 更新成現在，只要使用者
  還有在用（不管多久用一次）就不會過期；連續 SESSION_IDLE_DAYS 天完全沒有
  任何請求才真的過期。這讓「不要在使用中途登出使用者」成為結構上的保證。
- 撤銷完全不靠這一層：whitelist.py 在每支受保護的路由都會即時查（30 秒
  快取）。session 有效只代表「這確實是我們發出去、還沒過期的憑證」，
  不代表這個帳號現在還有權限。兩層各司其職。

連線由呼叫端傳入 cursor：每個函式各自開連線的話，一個已登入請求光是
驗證身分就固定開兩條連線（resolve_session 一條、is_permitted_user 一條）。
require_auth 用同一條連線做完兩件事。

## ★ 多店家：行程內的兩份字典是每家店一份

token 存在各店自己的資料庫裡，A 店的 token 在 B 店的資料庫裡查不到——那是
越權的防線。下面的解析快取（token → email）如果全行程共用，A 店的 token 在
3 秒內拿去打 B 店會**直接命中**，根本不會去 B 店的資料庫查，等於用 A 店的
身分進了 B 店。所以兩份字典都放在 tenancy.PerTenant 裡。
"""

from __future__ import annotations

import hashlib
import hmac
import os
import re
import secrets
import threading
import time

import tenancy
from bounded import make_room

# 連續幾天完全沒有任何請求才讓 session 失效。90 天是針對「久久才來訂一次
# 遊戲」的玩家：隔兩個月回來還能直接用。
SESSION_IDLE_DAYS = int(os.environ.get("SESSION_IDLE_DAYS", "90"))

# last_seen_at 沒必要每次請求都真的寫一次資料庫。
#
# 節流用行程內的字典而不是寫在 SQL 條件裡：寫在 SQL 的話，被節流的請求
# （也就是絕大多數請求）會先跑一個什麼都沒更新的 UPDATE、再跑一次 SELECT，
# 變成兩次往返；用記憶體判斷則是常見情況一次往返就結束。
#
# 多個 worker 各有自己的字典，頂多讓寫入頻率比設定值高一些，不影響正確性。
_TOUCH_MIN_INTERVAL_SECONDS = 60
_touch_lock = threading.Lock()


class _TokenState:
    """一家店的三份字典（理由見檔案開頭「多店家」）。"""

    __slots__ = ("last_touched", "resolved", "gone")

    def __init__(self) -> None:
        # 三份都用 token 的雜湊當鍵（見 hash_token）。
        # 雜湊 → 上次真的寫 last_seen_at 的時間
        self.last_touched: dict[str, float] = {}
        # 雜湊 → (到期時間, email)，見下方「token → email 的解析快取」
        self.resolved: dict[str, tuple[float, str]] = {}
        # 雜湊 → 到期時間：查過、資料庫裡沒有的 token，見 worth_checking
        self.gone: dict[str, float] = {}


_tokens = tenancy.PerTenant(_TokenState)
# 每一份字典最多幾筆（見 bounded.py）。
_MAX_ENTRIES = 5_000

# ── token → email 的解析快取 ────────────────────────────────
#
# 為什麼要有：查驗身分是**每一支受保護的路由**都會做的事，而它固定要開一條
# 資料庫連線。db/connection.py 的同時連線上限是 5，開賣尖峰時那 5 個名額
# 就是瓶頸——一個被快取擋下的 /slot 查詢原本還是要為了「你是誰」開一條，
# 等於快取只把 2 條減成 1 條。加上這一層，命中的請求才真的變成 0 條。
#
# ★ 這一層快取的是「這張 token 是誰的」，**不是任何業務資料**。劇本清單、
#   場次狀態都不經過這裡，所以它不會讓任何人看到過期的畫面。
#
# ★ 它也讓速率限制變便宜。guard.check_rate 是純記憶體的，但它跑在身分查驗
#   **之後**——沒有這層快取時，一個正在被限流的攻擊者每次請求仍然會開一條
#   連線才被擋下來，防禦比服務還貴。有了它，第二次之後的請求在記憶體裡就
#   被擋掉了。
#
# TTL 取短：撤銷（登出、停用）在這個窗口內仍然有效。3 秒比 whitelist 那層
# 既有的 30 秒權限窗口小一個數量級，所以它不會是撤銷延遲的瓶頸。
# 設 0 就是停用這層快取。
_RESOLVE_TTL_SECONDS = float(os.environ.get("SESSION_CACHE_TTL_SECONDS", "3"))


# ── token 的形狀與簽章 ───────────────────────────────────────
#
# token = 40 個十六進位亂數 + 24 個十六進位的 HMAC 標籤，共 64 個小寫十六進位
# 字元（跟原本 secrets.token_hex(32) 一樣長）。
#
# ★ 為什麼要簽章（2026-10-25 加上）：查驗 token 一定要
#   連資料庫，而**連線本身**就會把那家店的 Neon 叫醒、至少醒 5 分鐘。原本只檢查
#   形狀，任何人送 64 個十六進位字元就能讓伺服器開一條連線——每 5 分鐘一發，
#   那家店的資料庫就永遠不睡，月額度（100 CU-hours）會在月底前用完、整家店停擺。
#   而且原本的形狀檢查放在連線**之後**，連亂寫的字串都會開連線。
#   有了標籤，偽造的 token 在記憶體裡就被擋下（is_authentic），連線根本不開。
#
# ★ 標籤只是一道門，不是憑證本身：token 有沒有效仍然以資料庫為準（登出、
#   過期、停權都照舊）。所以金鑰外流的代價只是「能讓伺服器多查一次」。
#
# ★ 金鑰從**這家店**的 DATABASE_URL 導出（裡面有資料庫密碼，本來就是這家店
#   的秘密），不用多設一個環境變數。附帶效果：A 店的 token 在 B 店連簽章都
#   對不上，跨店的 token 也不會開連線。換資料庫密碼會讓所有人重新登入一次。
#
# ★ 2026-10-25 之前發的 token 沒有標籤，換上這一版之後全部失效，每個人要重新
#   登入一次（當時沒有店家正式在用）。
_RANDOM_HEX = 40
_TAG_HEX = 24
_TOKEN_SHAPE = re.compile(r"^[0-9a-f]{64}$")


def _tag(random_part: str) -> str:
    key = hmac.new(
        tenancy.current().database_url.encode(), b"boo-king-king/session-token/v1", hashlib.sha256
    ).digest()
    return hmac.new(key, random_part.encode(), hashlib.sha256).hexdigest()[:_TAG_HEX]


def is_authentic(token: str | None) -> bool:
    """這張 token 是不是**這家店**簽發的。純記憶體運算，不碰資料庫。

    要決定「該不該開連線去查」的地方問 worth_checking，不是這一支。
    """
    if not token or not _TOKEN_SHAPE.match(token):
        return False
    random_part, tag = token[:_RANDOM_HEX], token[_RANDOM_HEX:]
    return hmac.compare_digest(tag, _tag(random_part))


# 查過、資料庫裡沒有的 token 記多久。
#
# ★ 可以記這麼久：token 有 160 位元的亂數，一張「現在沒有」的不可能之後才出現——新發的
#   那一張在交給使用者之前就已經寫進資料庫了。登出、被撤銷、過期也都不會復活。
_GONE_SECONDS = 3600.0


def worth_checking(token: str | None) -> bool:
    """這張 token 值不值得開連線去查：是這家店簽發的，而且不是最近才查過、已經不在的。
    純記憶體運算，不碰資料庫。

    ★ 每一條會為了查 token 而開連線的路（require_auth、/auth/status、
      /auth/register、/auth/logout）都要在開連線**之前**先問這一支。
    """
    if not is_authentic(token):
        return False
    gone = _tokens.get().gone
    with _touch_lock:
        return gone.get(hash_token(token), 0.0) <= time.monotonic()


def _remember_gone(token_hash: str) -> None:
    """記住這張不在資料庫裡。★ 只在真的查過、查不到的時候呼叫；刪除當下不要呼叫——
    那個交易還可能回捲，token 就還是有效的。"""
    gone = _tokens.get().gone
    now = time.monotonic()
    with _touch_lock:
        make_room(gone, _MAX_ENTRIES, lambda until: until <= now)
        gone[token_hash] = now + _GONE_SECONDS


def hash_token(token: str) -> str:
    """資料庫裡存、查的都是這個值，不是 token 原文（理由見檔案開頭）。

    行程內的兩份字典也用它當鍵：create_session 擠掉的那幾張，資料庫只回得出
    雜湊，鍵不一樣就清不掉。
    """
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


# 同一個 email 最多同時有幾張有效的 session。
#
# ★ 為什麼要有上限：每次登入都會多一列，舊的要閒置 SESSION_IDLE_DAYS 天才會清掉。
#   一張有效的 Google 憑證（效期約一小時）可以一直拿來換新 session，沒有上限的話
#   這張表會被一個帳號灌到幾千列。
# ★ 超過就刪「最久沒用的」那幾張（last_seen_at 最舊），不是最早發的：還在用的裝置
#   last_seen_at 一直在更新，不會被擠掉。手機、電腦、平板、幾個瀏覽器加起來也
#   遠不到 10；被擠掉的通常是早就清掉瀏覽器資料、再也不會回來的那幾張。
MAX_SESSIONS_PER_EMAIL = 10


def create_session(cur, email: str, *, google_sub: str | None = None) -> str:
    """簽發一張新的 session token。超過 MAX_SESSIONS_PER_EMAIL 張就刪掉最久沒用的。

    呼叫端（/auth/login）負責先驗證 Google ID Token 並確認授權，
    這裡不重複做那兩件事。

    google_sub 只有還沒註冊的人登入時才給：/auth/register 建帳號時要用它記下
    這個帳號的 Google 帳號（見 pending_google_sub 與 db/schema.py 的 google_sub）。
    """
    email = email.lower().strip()
    random_part = secrets.token_hex(_RANDOM_HEX // 2)
    token = random_part + _tag(random_part)
    token_hash = hash_token(token)
    cur.execute(
        "INSERT INTO sessions (token_hash, email, google_sub) VALUES (%s, %s, %s)",
        (token_hash, email, google_sub),
    )
    # 新的這張明確排除在外，其餘留最近用過的 MAX-1 張。
    # ★ 不能靠「新的這張 last_seen_at 最新」：欄位預設值是 NOW()，那是交易開始的時間，
    #   同一個交易裡發的幾張時間一模一樣，排序打平時誰被刪是隨機的。
    cur.execute(
        """
        DELETE FROM sessions WHERE token_hash IN (
            SELECT token_hash FROM sessions
             WHERE lower(email) = %(email)s AND token_hash <> %(new)s
             ORDER BY last_seen_at DESC, created_at DESC
            OFFSET %(keep)s
        )
        RETURNING token_hash
        """,
        {"email": email, "new": token_hash, "keep": MAX_SESSIONS_PER_EMAIL - 1},
    )
    for (evicted,) in cur.fetchall():
        _forget(evicted)
    return token


def resolve_cached(token: str | None) -> str | None:
    """只查快取，不碰資料庫。沒有或已過期就回 None。

    給 require_auth 用：先問這裡，命中就完全不必開連線。★ 不要用這支
    取代 resolve_session——它不會更新 last_seen_at，也不會刪掉過期的列。
    """
    if not token or _RESOLVE_TTL_SECONDS <= 0:
        return None
    key = hash_token(token)
    state = _tokens.get()
    now = time.monotonic()
    with _touch_lock:
        hit = state.resolved.get(key)
        return hit[1] if hit is not None and hit[0] > now else None


def resolve_session(cur, token: str | None) -> str | None:
    """token 有效就回傳對應的 email，並視情況更新 last_seen_at；
    無效（不存在或閒置過久）回傳 None，過期的話順便把那筆刪掉。

    兩種結果都會記著：成功的進解析快取（見上方 _RESOLVE_TTL_SECONDS），查不到的記進
    worth_checking 用的那一份，同一張再來就不必開連線。
    """
    # 呼叫端應該已經在開連線前問過 worth_checking；這裡再擋一次，萬一有新的
    # 呼叫點忘了，至少不會拿偽造的 token 去查資料庫。
    if not is_authentic(token):
        return None
    token_hash = hash_token(token)

    # 有效性判斷交給資料庫做（欄位是 TIMESTAMPTZ），不要撈回 Python 再比對——
    # 那樣得處理字串解析與時區，而且會把「現在幾點」這件事分散到兩個地方。
    cur.execute(
        """
        SELECT email, last_seen_at > NOW() - make_interval(days => %s) AS fresh
          FROM sessions WHERE token_hash = %s
        """,
        (SESSION_IDLE_DAYS, token_hash),
    )
    row = cur.fetchone()
    if row is None:
        _remember_gone(token_hash)
        return None

    email, fresh = row
    if not fresh:
        cur.execute("DELETE FROM sessions WHERE token_hash = %s", (token_hash,))
        _forget(token_hash)
        return None

    _maybe_touch(cur, token_hash)
    if _RESOLVE_TTL_SECONDS > 0:
        state = _tokens.get()
        now = time.monotonic()
        with _touch_lock:
            make_room(state.resolved, _MAX_ENTRIES, lambda hit: hit[0] <= now)
            state.resolved[token_hash] = (now + _RESOLVE_TTL_SECONDS, email)
    return email


def pending_google_sub(cur, token: str) -> str | None:
    """還沒註冊的人登入時存在這張 session 的 Google 帳號編號（見 create_session）。
    登入時就已經有帳號、或是這一版之前發的 session，回 None。

    ★ 呼叫端要先用 resolve_session 確認這張 token 有效，這裡不再檢查期限。
    """
    cur.execute("SELECT google_sub FROM sessions WHERE token_hash = %s", (hash_token(token),))
    row = cur.fetchone()
    return row[0] if row else None


# ── 帳號有了主人之後，收掉不是他的 session ─────────────────────
#
# 還沒註冊的 email 誰都可能登入過：一個 email 換過主人的話，前後兩個 Google 帳號
# 都登入得了（見 db/schema.py 的 google_sub）。那些 session 解析出來只有 email，
# 一旦這個 email 有了帳號，它們就直接是這個帳號的 session——require_auth 只比 email，
# 不會再比一次 Google 帳號。所以帳號一有主人，就要把不屬於他的那幾張撤銷：
#   - 自助註冊：revoke_others_after_register（app.py 的 register）
#   - 有帳號、但還沒記下 Google 帳號的人第一次登入（綁定上線之前就有的帳號、店家清掉
#     綁定的帳號）：那個 email 名下全部撤銷（app.py 的 login，用 delete_sessions_for_email）。
#     那些 session 都是還沒綁定時發的，看不出是誰的
#   - 已經綁定的人登入、比對通過：revoke_other_google_accounts（app.py 的 login）
#   - 管理員新增帳號、把 email 改成別的：那個 email 名下全部撤銷
#     （admin_utils/users_admin.py，用 delete_sessions_for_email）


def revoke_others_after_register(cur, email: str, google_sub: str | None, *, keep: str) -> None:
    """自助註冊建好帳號之後呼叫：這個 email 名下的其他 session，不是同一個 Google
    帳號登入的就撤銷；留下來的那幾張清掉暫放的編號。

    keep 是用來註冊的那張 token，google_sub 是它暫放的編號（寫進帳號的那一個）。

    ★ 暫放的編號是 NULL 的（這一版之前發的）看不出是誰登入的，一律撤銷。
      google_sub 本身是 NULL 的話（用這一版之前的 session 註冊），其他全部撤銷。
      撤錯的代價只是那台裝置要再登入一次。
    ★ 暫放的編號用完就清：帳號已經記下了，留著沒有用處。
    """
    email = email.lower().strip()
    cur.execute(
        """
        DELETE FROM sessions
         WHERE lower(email) = %(email)s AND token_hash <> %(keep)s
           AND (%(sub)s::text IS NULL OR google_sub IS DISTINCT FROM %(sub)s)
        RETURNING token_hash
        """,
        {"email": email, "keep": hash_token(keep), "sub": google_sub},
    )
    for (gone,) in cur.fetchall():
        _forget(gone)
    _clear_pending_google_sub(cur, email)


def revoke_other_google_accounts(cur, email: str, google_sub: str) -> None:
    """已經綁定的帳號登入、Google 帳號比對通過（google_sub 是帳號記下的那一個）之後
    呼叫：這個 email 名下還暫放著別的編號的 session 撤銷，其餘清掉暫放的編號。
    第一次記下的那一次不走這裡，那時是全部撤銷（見上面）。

    正常情況下一張都沒有：帳號有了主人的那一刻（註冊、管理員新增、改 email、第一次
    記下）就撤銷過了。剩下的只會是剛好跟那一刻同時登入、晚一步寫進來的那幾張；有帳號
    之後發的 session 不暫放編號（見 create_session），所以暫放編號是 NULL 的不動。
    """
    email = email.lower().strip()
    cur.execute(
        "DELETE FROM sessions WHERE lower(email) = %s "
        "AND google_sub IS NOT NULL AND google_sub <> %s RETURNING token_hash",
        (email, google_sub),
    )
    for (gone,) in cur.fetchall():
        _forget(gone)
    _clear_pending_google_sub(cur, email)


def _clear_pending_google_sub(cur, email: str) -> None:
    cur.execute(
        "UPDATE sessions SET google_sub = NULL WHERE lower(email) = %s AND google_sub IS NOT NULL",
        (email,),
    )


def _maybe_touch(cur, token_hash: str) -> None:
    state = _tokens.get()
    now = time.monotonic()
    with _touch_lock:
        if now - state.last_touched.get(token_hash, 0.0) < _TOUCH_MIN_INTERVAL_SECONDS:
            return
        make_room(state.last_touched, _MAX_ENTRIES,
                  lambda at: now - at >= _TOUCH_MIN_INTERVAL_SECONDS)
        state.last_touched[token_hash] = now
    cur.execute("UPDATE sessions SET last_seen_at = NOW() WHERE token_hash = %s", (token_hash,))


def _forget(token_hash: str) -> None:
    """忘掉這張 token 的所有行程內狀態（目前這家店的）。登出與過期都會走到這裡。"""
    state = _tokens.get()
    with _touch_lock:
        state.last_touched.pop(token_hash, None)
        state.resolved.pop(token_hash, None)


def delete_session(cur, token: str | None) -> None:
    """登出。找不到 token 也視為成功——呼叫端要的結果（這張憑證不再有效）
    本來就已經成立，回報失敗只會讓前端多寫一段沒意義的錯誤處理。"""
    if not is_authentic(token):
        return
    token_hash = hash_token(token)
    cur.execute("DELETE FROM sessions WHERE token_hash = %s", (token_hash,))
    if cur.rowcount == 0:
        _remember_gone(token_hash)     # 本來就不在了：再送同一張來登出，不必再開連線
    _forget(token_hash)


def delete_sessions_for_email(cur, email: str) -> int:
    """撤銷某個帳號的所有 session。停用帳號時一併呼叫，讓對方立刻登出，
    而不是等權限快取 TTL 過期。回傳撤銷了幾張。"""
    target = email.lower().strip()
    cur.execute("DELETE FROM sessions WHERE lower(email) = %s", (target,))
    # 解析快取是（token 的雜湊）→ email，所以要掃過去找出屬於這個帳號的每一張。
    # 快取很小（只有近幾秒活躍過的 token），掃描的成本可以忽略；漏掉的
    # 代價則是被停用的人在 TTL 內還能通過查驗。
    state = _tokens.get()
    with _touch_lock:
        for key in [k for k, (_exp, mail) in state.resolved.items() if mail == target]:
            state.resolved.pop(key, None)
            state.last_touched.pop(key, None)
    return cur.rowcount


def purge_expired(cur) -> int:
    """清掉已經過期的 session。不影響正確性（查驗時本來就會過濾並順手刪除），
    純粹是不要讓這張表無限長大。"""
    cur.execute(
        "DELETE FROM sessions WHERE last_seen_at <= NOW() - make_interval(days => %s)",
        (SESSION_IDLE_DAYS,),
    )
    return cur.rowcount
