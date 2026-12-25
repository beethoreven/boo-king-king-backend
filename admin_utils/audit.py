"""
管理操作紀錄：店家人員做了哪些特權操作，以及沒有權限卻去試的。

## 每一筆記什麼

時間、哪一家店、誰（帳號編號）、動作代碼、對象（編號或日期）、結果（ok 成功／
denied 被拒）。

★ 不記使用者寫的內容（備註、簡介、姓名與聯絡資料的值）、秘密、token、IP。表本身
  也擋：對象只收編號或日期的形狀、動作代碼只收「英文.英文」（見 db/schema.py 的
  _ensure_audit_log）。哪天程式不小心把一段文字傳進來，寫入會直接失敗，不會默默存下。
★ 名字不存。列表時才照編號去查（list_page），所以帳號改名或刪除之後，看到的是
  現在的樣子；編號本身不會變。

## 成功的操作：跟操作同一個交易

record() 用路由自己的 cursor 寫：操作回捲，紀錄跟著回捲；紀錄寫不進去，操作也
不成立。所以呼叫要放在**所有可能提早回錯誤的檢查之後**、commit 之前——
pool.connection() 正常離開就會 commit（見 db/connection.py），先記一筆再回 404
的話，那一筆會被留下來，記到一件沒發生的事。

★ 沒有真的改到東西就不記（存檔時什麼都沒改、把本來就是忙碌日的日子再設一次）。
  紀錄要回答的是「誰改了什麼」，不是「誰按了儲存」。
★ 一次存檔改了好幾種東西（例如同時改角色與狀態），每一種各記一列：每一列只回答
  一件事，查「誰停用了這個帳號」時不必去猜某一列裡包含了什麼。

## 被拒的：權限不足

在 require_role 擋下（auth_utils/decorators.py），路由根本沒有執行，沒有交易可以
搭，所以 record_denied() 自己開一條連線寫。寫失敗只記 log、不影響回應：擋下這件事
本身已經成立。

登入時 Google 帳號跟這個帳號綁定的不同（app.py 的 login）也記成被拒。那裡手上已經
有交易，用 record_denied_in_tx() 寫在同一個交易裡。

★ 短時間內同一個人重複試同一個動作，併成一列（hits 加一、時間與對象換成最新的），
  不一直插新列。任何人都能自己註冊成玩家，而每個帳號每分鐘可以送 240 個請求
  （auth_utils/guard.py）——每被擋一次就插一列的話，一個帳號一天能塞進幾十萬列，
  把這家店的資料庫空間吃光。併起來之後，一個人每 5 分鐘每種動作最多一列。
★ 合併不看對象：換著編號一個一個試正是最常見的試法，把對象算進去就併不起來。
  列表上的對象是最後一次試的那一個，規模看次數。

## 保留 180 天

每日排程清掉更舊的（jobs.run_batch，跟簡介頁瀏覽紀錄同一個時機），不另外開排程。

★ 這張表沒有刪改的路，管理員也沒有。異常紀錄可以清（那是給人看的線索，見
  guard.clear_log），這一張是事後追查用的軌跡——能刪的話，最需要被追查的人就能
  把自己做過的事刪掉。清除異常紀錄這個動作本身也會記在這裡。
"""

from __future__ import annotations

import logging
import re
from datetime import date

import tenancy
from auth_utils import burst
from db.connection import pool

log = logging.getLogger(__name__)

# 保留天數。超過的由每日排程刪掉（purge）。
RETENTION_DAYS = 180

# 被拒的請求併成一列的窗口，跟異常紀錄同一個長度（guard.MERGE_WINDOW_SECONDS）。
MERGE_WINDOW_SECONDS = 300

OK = "ok"
DENIED = "denied"

# 動作代碼 → (畫面上的說法, 對象是哪一種)。
#
# 對象的種類決定列表時要去哪裡查名字：user 查 users、mmg 查劇本、booking 查場次；
# date 與 None 照原樣顯示。
#
# ★ 每一組受權限保護的路由都要有一個代碼（require_role 的 action），權限不足時記的
#   就是它；成功時記的可能是更細的代碼（改角色、停用帳號……），由路由依實際改到
#   什麼決定。用得到的代碼一律先列在這裡：require_role 在 import 時就會檢查，
#   record() 寫入前也會檢查，打錯字不會變成一筆查不到意思的紀錄。
# ★ 說法放在這裡、跟著列表一起回，不是寫在前端：代碼有三十幾個，而少一個說法的話
#   畫面只會印出英文代碼——放在同一個檔案裡，測試才查得到每一個都有。
ACTIONS: dict[str, tuple[str, str | None]] = {
    # 使用者
    "user.view": ("查看使用者資料", "user"),
    "user.create": ("新增使用者", "user"),
    "user.update": ("修改使用者", "user"),
    "user.email": ("改登入 email", "user"),
    "user.role": ("改角色", "user"),
    "user.activate": ("恢復啟用帳號", "user"),
    "user.deactivate": ("停用帳號", "user"),
    "user.ban": ("停權", "user"),
    "user.profile": ("改姓名或聯絡資料", "user"),
    # 有人用這個帳號的 email 登入，Google 帳號卻不是這個帳號綁定的那一個（見 app.py 的
    # login）。記在被冒用的帳號名下：試的人是誰無從得知，他手上只有這個帳號的 email。
    "user.google_mismatch": ("登入被拒：不是這個帳號綁定的 Google 帳號", None),
    # 劇本
    "mmg.view": ("查看劇本管理", "mmg"),
    "mmg.create": ("新增劇本", "mmg"),
    "mmg.update": ("修改劇本設定", "mmg"),
    "mmg.list": ("上架劇本", "mmg"),
    "mmg.delist": ("下架劇本", "mmg"),
    "mmg.prepare": ("改成尚未上架", "mmg"),
    "mmg.intro": ("修改劇本簡介", "mmg"),
    "mmg.image": ("更換劇本圖片", "mmg"),
    # 場次
    "booking.view": ("查看場次", "booking"),
    "booking.create": ("新增場次", "booking"),
    "booking.update": ("修改場次", "booking"),
    "booking.cancel": ("取消預約", "booking"),
    "booking.cancel_all": ("取消某人所有未開演的預約", "user"),
    "booking.status": ("改預約狀態", "booking"),
    "booking.gm_confirm": ("主持人確認場次", "booking"),
    "booking.tidy": ("場次整理", None),
    # 店家忙碌日
    "busy.view": ("查看店家忙碌日", "date"),
    "busy.set": ("設定店家忙碌日", "date"),
    "busy.clear": ("取消店家忙碌日", "date"),
    # 主持人自己的頁面（成功不記：那是他自己的排班；只記玩家來試的）
    "gm.view": ("查看主持人頁面", None),
    "gm.busy": ("設定主持人忙碌日", "date"),
    # 異常紀錄與這份紀錄本身
    "abuse.view": ("查看異常紀錄", None),
    "abuse.clear": ("清除某人的異常紀錄", "user"),
    "abuse.clear_all": ("清除全部異常紀錄", None),
    "audit.view": ("查看操作紀錄", None),
    "admin.ping": ("管理員連線測試", None),
}

# 新的狀態 → 記哪一個代碼。跟管理介面下拉選單的選項一一對應。
_USER_STATUS_ACTION = {"active": "user.activate", "deactive": "user.deactivate", "banned": "user.ban"}
_MMG_STATUS_ACTION = {"active": "mmg.list", "inactive": "mmg.delist", "preparing": "mmg.prepare"}

# 場次除了狀態以外，會被管理員改到的欄位（get_booking 回傳的那幾個）。
_BOOKING_FIELDS = (
    "mmg_id", "player_id", "session_date", "session_time", "day_type",
    "deposit", "note", "gm_user_ids",
)

# 對象的形狀：編號，或日期（YYYY-MM-DD）、月份（YYYY-MM）。資料表的 CHECK 是同一條。
_TARGET_SHAPE = re.compile(r"[0-9]{1,18}|[0-9]{4}-[0-9]{2}(-[0-9]{2})?")

_NOUN = {"user": "使用者", "mmg": "劇本", "booking": "預約"}


def check_action(action: str) -> None:
    """不認得的代碼直接拋，不讓它變成一筆查不到意思的紀錄。"""
    if action not in ACTIONS:
        raise ValueError(f"未知的操作紀錄代碼「{action}」：先加進 admin_utils/audit.py 的 ACTIONS")


def _target(value) -> str | None:
    """對象轉成要存的字：編號或日期，其他一律拒絕（見檔案開頭「不記使用者寫的內容」）。"""
    if value is None:
        return None
    if isinstance(value, bool):          # bool 是 int 的子類別，True 會混成 1
        raise ValueError("操作紀錄的對象不能是布林值")
    text = value.isoformat() if isinstance(value, date) else str(value)
    if not _TARGET_SHAPE.fullmatch(text):
        raise ValueError(f"操作紀錄的對象只能是編號或日期：{text!r}")
    return text


def target_from_url(view_args: dict | None) -> str | None:
    """被擋下的請求要記的對象：網址上的第一個參數，是編號或日期才記。

    ★ 其他的一律不記。網址上的字串是呼叫端自己填的（/api/admin/busy/<任何字>），
      照單全收等於把別人寫的內容存進來。請求本體更是完全不看。
    """
    if not view_args:
        return None
    try:
        return _target(next(iter(view_args.values())))
    except ValueError:
        return None


def record(cur, actor_id: int, action: str, target=None) -> None:
    """記一筆成功的操作，用呼叫端的交易（呼叫的位置見檔案開頭）。"""
    check_action(action)
    target = _target(target)
    cur.execute(
        "INSERT INTO audit_log (tenant, actor_id, action, target, result) "
        "VALUES (%s, %s, %s, %s, %s)",
        (tenancy.current().id, actor_id, action, target, OK),
    )


def record_denied(actor_id: int, action: str, target=None) -> None:
    """記一筆權限不足被擋下的嘗試。自己開連線、自己 commit。

    ★ 呼叫端手上不能還拿著連線（例如在 with pool.connection() 裡面呼叫）：同時
      持有兩條，尖峰時會把連線上限用光而互相等死（理由見 decorators._authenticate）。
    ★ 失敗只記 log。log 只寫例外的類別，不寫原文：連線錯誤的原文有時會帶出連線字串。
    ★ 同一個人一直試同一個動作時，不是每一次都開連線（見 auth_utils/burst.py）。
    """
    check_action(action)
    if burst.absorb("audit_log", actor_id, action, {"target": _target(target)}):
        return
    try:
        with pool.connection() as conn:
            burst.flush(conn)
            with conn.cursor() as cur:
                row_id = _merge_denied(cur, actor_id, action, target)
                conn.commit()
        burst.opened("audit_log", actor_id, action, row_id)
    except Exception as exc:  # noqa: BLE001 - 擋下已經成立，紀錄失敗不該把 403 變成 500
        burst.failed("audit_log", actor_id, action)
        log.warning("操作紀錄（被拒）寫入失敗：%s", type(exc).__name__)


def record_denied_in_tx(cur, actor_id: int, action: str, target=None) -> None:
    """跟 record_denied 一樣記成被拒、一樣合併，差別是用呼叫端的交易。

    給在路由裡、手上已經有交易時才擋下的情況（目前是登入時 Google 帳號對不上，見
    app.py 的 login）。呼叫端擋下之後要自己 commit：寫不進去的話整個請求 500，
    不會變成「擋下了卻沒留紀錄」。
    """
    _merge_denied(cur, actor_id, action, target)


def _merge_denied(cur, actor_id: int, action: str, target) -> int:
    """同一個人、同一個動作在窗口內已經有一列就併進去，沒有才新增。回傳那一列的編號。

    ★ 先下 advisory lock 再做「找不到就新增」，理由同 guard.record：一波併發進來
      會有好幾個執行緒同時查到「沒有」而各自新增，同一陣嘗試被拆成好幾列。
    """
    check_action(action)
    target = _target(target)
    cur.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (f"audit|{actor_id}|{action}",))
    cur.execute(
        """
        UPDATE audit_log
           SET hits = hits + 1, last_at = NOW(), target = %s
         WHERE id = (
             SELECT id FROM audit_log
              WHERE actor_id = %s AND action = %s AND result = %s
                AND last_at > NOW() - (%s::int * interval '1 second')
              ORDER BY last_at DESC LIMIT 1
         )
        RETURNING id
        """,
        (target, actor_id, action, DENIED, MERGE_WINDOW_SECONDS),
    )
    row = cur.fetchone()
    if row is None:
        cur.execute(
            "INSERT INTO audit_log (tenant, actor_id, action, target, result) "
            "VALUES (%s, %s, %s, %s, %s) RETURNING id",
            (tenancy.current().id, actor_id, action, target, DENIED),
        )
        row = cur.fetchone()
    return row[0]


def purge(cur) -> int:
    """刪掉超過保留天數的紀錄，回傳刪了幾列。每日排程呼叫（jobs.run_batch）。"""
    cur.execute(
        "DELETE FROM audit_log WHERE last_at < NOW() - make_interval(days => %s)",
        (RETENTION_DAYS,),
    )
    return cur.rowcount


# ── 一次存檔改到了什麼 → 記哪幾個代碼 ─────────────────────────────
#
# 都是拿存檔前後各讀一次的資料來比，不看請求送了什麼：送來的值可能跟現值一樣，
# 也可能被自動轉態改掉（主持人全數確認 → 待收訂金），資料庫裡的結果才是事實。


def user_changes(before: dict, after: dict) -> list[str]:
    """users_admin.get 的前後比對。"""
    actions = []
    if after["email"] != before["email"]:
        actions.append("user.email")
    if after["role"] != before["role"]:
        actions.append("user.role")
    if after["status"] != before["status"]:
        actions.append(_USER_STATUS_ACTION.get(after["status"], "user.update"))
    if any(after[k] != before[k] for k in ("name", "line_id", "phone")):
        actions.append("user.profile")
    return actions


def mmg_changes(before: dict, after: dict, *, schedule_changed: bool) -> list[str]:
    """mmg_admin.get 的前後比對；排期另外看（它不在 get 的結果裡）。"""
    def rest(d: dict) -> dict:
        return {k: v for k, v in d.items() if k != "status"}

    actions = []
    if after["status"] != before["status"]:
        actions.append(_MMG_STATUS_ACTION.get(after["status"], "mmg.update"))
    if rest(after) != rest(before) or schedule_changed:
        actions.append("mmg.update")
    return actions


def booking_changes(before: dict, after: dict, *, changed: bool) -> list[str]:
    """bookings_db.get_booking 的前後比對。

    changed 是 bookings_admin.update 的回傳值：只勾了主持人「已確認」而狀態沒動時，
    get_booking 的欄位裡看不出差別（它不回確認勾），要靠這個知道確實改了。
    """
    actions = []
    if after["status"] != before["status"]:
        actions.append("booking.cancel" if after["status"] == "cancelled" else "booking.status")
    if any(after[k] != before[k] for k in _BOOKING_FIELDS) or (changed and not actions):
        actions.append("booking.update")
    return actions


# ── 管理介面的列表 ──────────────────────────────────────────────


def list_page(cur, *, start: int = 1, limit: int = 50) -> dict:
    """紀錄清單，最新的在前，一次一頁（start 從 1 起算）。"""
    cur.execute(
        """
        SELECT a.id, a.tenant, a.actor_id, u.name, u.email, a.action, a.target,
               a.result, a.hits, a.first_at, a.last_at
          FROM audit_log a JOIN users u ON u.id = a.actor_id
         ORDER BY a.last_at DESC, a.id DESC
         LIMIT %(limit)s OFFSET %(offset)s
        """,
        {"limit": limit + 1, "offset": start - 1},
    )
    rows = cur.fetchall()
    page = rows[:limit]
    labels = _target_labels(cur, [(r[5], r[6]) for r in page])
    return {
        "items": [
            {
                "id": r[0], "tenant": r[1],
                "actor_id": r[2], "actor_name": r[3], "actor_email": r[4],
                "action": r[5],
                # 不認得的代碼（例如之後拿掉的）照原樣顯示，不讓整頁壞掉。
                "action_label": ACTIONS.get(r[5], (r[5], None))[0],
                "target": r[6], "target_label": labels.get((r[5], r[6])),
                "result": r[7], "hits": r[8],
                "first_at": r[9].isoformat(), "last_at": r[10].isoformat(),
            }
            for r in page
        ],
        "has_more": len(rows) > limit,
    }


def _target_labels(cur, pairs: list[tuple[str, str | None]]) -> dict:
    """(動作, 對象) → 畫面上的對象，例如「使用者 #7 王小明」。

    一頁最多三次查詢（使用者、劇本、場次各一次），不是每一列各查一次。查不到
    （劇本被刪了之類）就只寫編號。
    """
    wanted: dict[str, set[int]] = {kind: set() for kind in _NOUN}
    for action, target in pairs:
        kind = ACTIONS.get(action, ("", None))[1]
        if kind in wanted and target and target.isdigit():
            wanted[kind].add(int(target))

    names: dict[str, dict[int, str]] = {kind: {} for kind in _NOUN}
    if wanted["user"]:
        cur.execute("SELECT id, name, email FROM users WHERE id = ANY(%s)", (sorted(wanted["user"]),))
        names["user"] = {i: (n or e) for i, n, e in cur.fetchall()}
    if wanted["mmg"]:
        cur.execute("SELECT id, name FROM mmg WHERE id = ANY(%s)", (sorted(wanted["mmg"]),))
        names["mmg"] = {i: f"《{n}》" for i, n in cur.fetchall()}
    if wanted["booking"]:
        cur.execute(
            "SELECT b.id, m.name, b.session_date, b.session_time "
            "FROM booking_record b JOIN mmg m ON m.id = b.mmg_id WHERE b.id = ANY(%s)",
            (sorted(wanted["booking"]),),
        )
        names["booking"] = {
            i: f"《{n}》{d.isoformat()} {t.strftime('%H:%M')}" for i, n, d, t in cur.fetchall()
        }

    labels = {}
    for action, target in pairs:
        if target is None:
            continue
        kind = ACTIONS.get(action, ("", None))[1]
        if kind in names and target.isdigit():
            name = names[kind].get(int(target))
            labels[(action, target)] = f"{_NOUN[kind]} #{target}" + (f" {name}" if name else "")
        else:
            labels[(action, target)] = target
    return labels
