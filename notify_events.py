"""通知的觸發點：把「發生了什麼事」翻成「要寄哪封信給誰」。

跟 notifications.py 分開，是因為兩者變動的理由不同：那支是寄信的機制
（佇列、逾時、重試），這支是業務規則（誰該被通知）。改「主持人確認後也要
副知玩家」不該碰到寄信機制，反之亦然。

## 這裡的每一支都遵守同一個形狀

    def on_xxx(cur, ...) -> Message | list | None

**只組，不送。** 預約相關的路一律呼叫 on_booking_change()（信＋LINE 推播），
commit 之後才交給 send()。理由見 notifications.py 開頭——rollback 掉的預約
不能留下一封「預約成功」，也不能已經有人收到「訂好了」的推播。

## 為什麼整支包在 try 裡

`safe()` 把每一支都包成「出事就回 None」。組信會讀資料庫、格式化日期、
代入變數，任何一步都可能因為一個沒想到的 None 而爆掉——而那不該讓一筆
已經成立的預約回 500。少一封通知是小事，預約失敗是大事。
"""

from __future__ import annotations

import functools
import logging
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone

import notifications as nf
from db import busy, functions, line_template
from line_utils import client as line_client
from line_utils import handler as line_handler

log = logging.getLogger(__name__)

_WEEKDAY = "一二三四五六日"

# 信裡的時間一律是台灣時間。伺服器與資料庫連線的時區是 UTC，直接格式化會差 8 小時。
# 台灣是固定的 UTC+8、沒有日光節約。
_TAIPEI = timezone(timedelta(hours=8))


def _guarded(is_on):
    """組通知失敗就當作沒有東西要發，**而且不能弄髒呼叫端的交易**。

    is_on：這個管道有沒有開（信看 Brevo、LINE 看 LINE 的設定）。沒開就整支
    不跑、連資料庫都不碰。

    ## 為什麼光是 try/except 不夠（2026-09-02 實測）

    這些函式跑在呼叫端的交易裡（要 cursor 才能讀範本與收件人），而 PostgreSQL
    的交易一旦有任何一句 SQL 出錯就會進入 aborted 狀態。在那之後：

        conn.commit()   # 不會拋例外，但 Postgres 把它當成 ROLLBACK

    所以只用 try/except 把例外吞掉的話，會變成**最糟的那種壞法**：組信時有一句
    SQL 爆掉 → 例外被吞掉 → commit 悄悄變成 rollback → API 回 201「預約成功」
    → 而那筆預約根本不存在。使用者不會收到任何錯誤，只會在之後發現場次不見了。

    實測（scratchpad/poison.py）：讓 _gm_names 裡的查詢失敗，同一筆交易中先寫進去
    的 note 就消失了，而 commit() 一聲不吭。

    ## 做法

    每一支都包在 SAVEPOINT 裡。組信失敗就 ROLLBACK TO SAVEPOINT，交易回到呼叫
    這支之前的乾淨狀態，呼叫端的寫入完全不受影響。這正是 savepoint 存在的理由：
    讓交易裡的一小段可以獨立失敗。

    ★ 第一個位置參數必須是 cursor——這裡的每一支都是這個形狀。
    """
    def decorate(fn):
        @functools.wraps(fn)
        def wrapper(cur, *args, **kwargs):
            if not is_on():
                return None
            try:
                cur.execute("SAVEPOINT notify")
            except Exception as exc:  # noqa: BLE001 - 連 savepoint 都下不了就別碰交易
                log.warning("通知：無法建立 savepoint，略過 %s: %s", fn.__name__, exc)
                return None
            try:
                result = fn(cur, *args, **kwargs)
                cur.execute("RELEASE SAVEPOINT notify")
                return result
            except Exception as exc:  # noqa: BLE001
                log.warning("組通知失敗 %s: %s", fn.__name__, exc)
                try:
                    cur.execute("ROLLBACK TO SAVEPOINT notify")
                except Exception:  # noqa: BLE001 - 連線本身壞了，交易反正保不住
                    pass
                return None
        return wrapper
    return decorate


# 信：沒設定 Brevo 就不組。
safe = _guarded(lambda: nf.enabled())

# LINE：沒設定 LINE 就不組。
#
# ★ 這道開關還有一個作用：沒開 LINE 的店，資料庫裡根本沒有 line_user_id 與
#   line_template（見 db/schema.py 的 ensure_schema）。檢查一定要在碰任何
#   LINE 的表之前，否則那家店每成立一筆預約就會在這裡失敗一次、留一筆警告。
safe_line = _guarded(lambda: line_client.enabled())


# ── 格式化 ──────────────────────────────────────────────────────

def _as_date(value) -> date | None:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    try:
        return date.fromisoformat(str(value)[:10])
    except (ValueError, TypeError):
        return None


def session_text(session_date, session_time) -> tuple[str, str]:
    """回傳 (完整, 精簡)：('2026-09-05（六）19:00', '2026/9/5 19:00')。

    完整版給內文——收件人要能一眼確定是哪一天，星期幾是最容易對到自己
    行事曆的資訊。精簡版給主旨,省掉星期。

    ★ 年份**要留**。原本省掉了，理由是「信是當下寄的，年份不會有歧義」——
      那是錯的：場次可以訂在很久以後，主旨只寫「12/31」時收件人分不出是
      今年還是明年，而主旨正是他之後在信箱搜尋時看到的那一行。星期可以省
      （內文有），年份不行。
    """
    d = _as_date(session_date)
    t = str(session_time or "")[:5]
    if d is None:
        return f"{session_date} {t}".strip(), f"{session_date} {t}".strip()
    return (
        f"{d.isoformat()}（{_WEEKDAY[d.weekday()]}）{t}",
        f"{d.year}/{d.month}/{d.day} {t}",
    )


def _gm_names(cur, gm_user_ids: list[int | None]) -> str:
    """已指派的主持人名字，逗號分隔。沒有人就回「未指派」。"""
    ids = [i for i in (gm_user_ids or []) if i]
    if not ids:
        return "未指派"
    cur.execute("SELECT id, name FROM users WHERE id = ANY(%s)", (ids,))
    by_id = dict(cur.fetchall())
    # 依 gm1..gm4 的順序而不是資料庫回傳的順序——那是劇本定義的角色順序，
    # 主持人自己看得懂哪個是哪個。
    return "、".join(by_id.get(i, f"#{i}") for i in ids)


def _gm_role_name(cur, mmg_id: int, gm_user_ids: list, gm_id: int) -> str:
    """這位主持人在這個劇本裡擔任的角色名稱（gm1_name..gm4_name）。"""
    try:
        slot = [i for i in gm_user_ids].index(gm_id) + 1
    except ValueError:
        return ""
    cur.execute(f"SELECT gm{slot}_name FROM mmg WHERE id = %s", (mmg_id,))
    row = cur.fetchone()
    return (row[0] if row else "") or f"主持 {slot}"


def _booking_values(cur, booking: dict) -> dict:
    full, short = session_text(booking["session_date"], booking["session_time"])
    return {
        "mmg_name": booking["mmg_name"],
        "session": full,
        "session_short": short,
        "player_name": booking["player_name"],
        "gm_list": _gm_names(cur, booking["gm_user_ids"]),
        "deposit": (
            f"{booking['booking_cost']} 元"
            if booking.get("booking_cost")
            else "依現場規定"
        ),
    }


def _contact_text(cur, user_id: int) -> str:
    """預訂者的 LINE ID 與電話，跟使用者管理畫面同一個寫法（LINE xxx · 電話）。

    兩個都沒填就回空字串——範本裡那一列會整列拿掉，不留一行空白的「聯絡」。
    """
    cur.execute("SELECT line_id, phone FROM users WHERE id = %s", (user_id,))
    row = cur.fetchone()
    if row is None:
        return ""
    line_id, phone = ((v or "").strip() for v in row)
    parts = ([f"LINE {line_id}"] if line_id else []) + ([phone] if phone else [])
    return " · ".join(parts)


def _deposit_paid_text(cur, booking: dict) -> str:
    """已收／應收。不收訂金的店回空字串（範本裡那一列會整列拿掉）。

    ★ 看功能表，不是看金額是不是 0：收訂金的店也可能有一筆記成 0 元（管理員
      在後台直接改成預約成立），那正是管理員該在信裡看到的事。
    """
    if not functions.deposit_required(cur):
        return ""
    paid = booking.get("deposit") or 0
    due = booking.get("booking_cost")
    return f"已收 {paid} 元（應收 {due} 元）" if due is not None else f"已收 {paid} 元"


# ── ①②③⑥ 預約的狀態變化 ──────────────────────────────────────
#
# 預約相關的通知都由**同一支**函式決定，比對「動作前」與「動作後」的預約。
# 這樣寫而不是在四個路由各自插一段，是因為同一個狀態可以從好幾條路到達：
# booked 可以是玩家付了訂金自動轉的，也可以是管理員在後台直接改的；
# gm_reviewed 可以是最後一位主持人按了確認，也可以是管理員勾了確認欄。
# 每條路各插一段的話，之後新增第五條路就會安靜地不發通知——而「信沒寄」
# 這種錯不會有人回報，只會有人覺得系統怪怪的。
#
# ★ before 是 None 代表「這筆剛被建立」。

_DEAD = ("cancelled", "ended")


@safe
def on_transition(cur, before: dict | None, after: dict | None) -> list:
    """比對前後狀態，回傳這次該寄的所有信。"""
    if not after or after["status"] in _DEAD:
        return []

    out = []
    old_status = before["status"] if before else None
    old_gms = set(i for i in (before["gm_user_ids"] if before else []) if i)
    new_gms = [i for i in after["gm_user_ids"] if i and i not in old_gms]
    base = _booking_values(cur, after)

    # ① 這次新被指定到的主持人。已經被指定過的不重寄——管理員為了改備註
    #    存一次檔，不該讓所有主持人再收一封「你被指定了」。
    #
    # ★ single 模式整段跳過。那種店的主持人不是「被指定」的，是系統依組態
    #   自動填上去的店主本人——她每收到一筆預約就收一封「你被指定為主持人，
    #   請前往確認」，而信裡的按鈕連到的主持人介面在那種店根本不存在
    #   （前端沒有那個畫面）。
    #
    #   店家要知道有新預約，靠的是 ⑥「場次成立通知」（寄給管理員），不是把
    #   一封講錯對象的信留著充數。
    if functions.gm_mode(cur) != "single":
        for gm in nf.users_by_id(cur, new_gms):
            msg = nf.build(cur, "gm_assigned", [gm], {
                **base,
                "gm_name": gm["name"] or "主持人",
                "gm_role": _gm_role_name(
                    cur, after["mmg_id"], after["gm_user_ids"], gm["id"]
                ),
            })
            if msg:
                out.append(msg)

    # ⑩ 從別的狀態改回「待主持確認」→ 請被指定的主持人重新確認（2026-11-10）。
    #
    #    只有管理員改得出這個轉移（流程本身只會往前走），而改回去的同時主持人
    #    的確認已經被清掉（bookings_admin.update）。這次才新指定的人跳過——
    #    他們已經收到 ① 了，不必一次收兩封。
    #    single 模式走不到 gm_confirm（unreachable_statuses 擋著），不必特別判斷。
    if before and old_status != "gm_confirm" and after["status"] == "gm_confirm":
        again = [i for i in after["gm_user_ids"] if i and i in old_gms]
        for gm in nf.users_by_id(cur, again):
            msg = nf.build(cur, "gm_reconfirm", [gm], {
                **base,
                "gm_name": gm["name"] or "主持人",
                "gm_role": _gm_role_name(
                    cur, after["mmg_id"], after["gm_user_ids"], gm["id"]
                ),
            })
            if msg:
                out.append(msg)

    # ② 主持人全數確認 → 通知管理員去收訂金。
    if after["status"] == "gm_reviewed" != old_status:
        msg = nf.build(cur, "admin_reviewed", nf.admins(cur), base)
        if msg:
            out.append(msg)

    # ③ 預約成立 → 通知玩家。唯一一封寄給一般玩家的信，也是唯一一封
    #    結尾寫「（請勿回覆）」的：其他幾封的收件人都是店內人員。
    if after["status"] == "booked" != old_status:
        player = nf.users_by_id(cur, [after["player_id"]])
        msg = nf.build(cur, "player_booked", player, base)
        if msg:
            out.append(msg)

    # ⑥ 預約成立 → 通知所有管理員。
    #
    #    跟 ③ 同一個條件，寄給店家這一側。讓場次成立的人本身是管理員時
    #    **不排除他**——例如步經徑是管理員登記訂金收足才成立，
    #    他照樣會收到這封。
    #
    #    選填的列交給範本決定出不出現：這裡給空字串，那一列就整列拿掉。
    if after["status"] == "booked" != old_status:
        msg = nf.build(cur, "admin_booked", nf.admins(cur), {
            **base,
            "gm_list": "" if functions.gm_mode(cur) == "single" else base["gm_list"],
            "contact": _contact_text(cur, after["player_id"]),
            "deposit_paid": _deposit_paid_text(cur, after),
            "note": (after.get("note") or "").strip(),
        })
        if msg:
            out.append(msg)

    return out


# ── LINE 推播：預約成立 → 店家人員 ─────────────────────────────

@dataclass
class LinePush:
    """一則要推的 LINE 私訊。跟 notifications.Message 一樣，組好之後不再需要
    資料庫——commit 之後交給 send()。"""

    to: list[str]   # LINE userId
    text: str


@safe_line
def line_on_booked(cur, before: dict | None, after: dict | None, *,
                   actor_id: int | None) -> LinePush | None:
    """預約成立 → LINE 推播給店家人員，**排除讓它成立的那個人**。

    跟 ③⑥ 同一個條件（進 booked），網站訂場、主持人確認、後台建立或修改、
    LINE 訂場都一樣。原本只有 LINE 訂的才推，網站上成立的場店家人員收不到。

    ★ 排除的是**做這個動作的人**（actor_id），不是預約上的預訂者：後台幫別人
      建一筆時，做事的是管理員自己，他已經知道了；該被通知的是另一位。
      網站上玩家自己訂的，actor 就是玩家——他沒綁 LINE，店家人員全部收到。

    收件人規則（角色開關、綁定）見 line_handler.push_targets；文字用
    line_template 的 booked，跟 LINE 訂場的回覆是同一句。
    """
    if not after or after["status"] != "booked":
        return None
    if before and before["status"] == "booked":
        return None
    to = line_handler.push_targets(cur, exclude_user_id=actor_id)
    if not to:
        return None
    d = _as_date(after["session_date"])
    text = line_template.render(
        cur, "booked",
        mmg_name=after["mmg_name"],
        date=f"{d.year}/{d.month}/{d.day}" if d else str(after["session_date"]),
        time=str(after["session_time"])[:5],
    )
    return LinePush(to=to, text=text)


def on_booking_change(cur, before: dict | None, after: dict | None, *,
                      actor_id: int | None) -> list:
    """一筆預約變動之後要發的全部東西：信（on_transition）加上 LINE 推播。

    **每一條會改動預約的路都呼叫這一支**，commit 之後把回傳值交給 send()。
    信跟推播分開組、各自有開關：Brevo 沒設定不影響推播，LINE 沒設定也不
    影響信。
    """
    out = list(on_transition(cur, before, after) or [])
    push = line_on_booked(cur, before, after, actor_id=actor_id)
    if push:
        out.append(push)
    return out


def send(outbox) -> None:
    """★ commit 之後呼叫。信交給 notifications，推播交給 line_client，兩邊都在
    背景送出，失敗不會回頭影響請求。"""
    items = [x for x in (outbox or []) if x is not None]
    nf.dispatch([x for x in items if isinstance(x, nf.Message)])
    for push in items:
        if isinstance(push, LinePush):
            line_client.push(push.to, push.text)


# ── ⑦⑧⑨ 忙碌日 ──────────────────────────────────────────────
#
# 三封都寄給「不是按下按鈕的那個人」看：按的人畫面上已經被對話框問過一次，
# 真正需要知道的是店裡其他管理員與被指定的主持人。
#
# ★ 收件人刻意**不排除操作者**（跟 LINE 推播的規則相反）。店家可能只有一位
#   管理員，排除他等於這件事完全沒有紀錄；而這三封講的是「有人做了一個需要
#   善後的操作」，操作者自己收到一份副本不會造成困擾。


def _date_text(d) -> tuple[str, str]:
    """(完整, 精簡)：('2026-09-20（日）', '2026/9/20')。"""
    day = _as_date(d)
    if day is None:
        return str(d), str(d)
    return (f"{day.isoformat()}（{_WEEKDAY[day.weekday()]}）",
            f"{day.year}/{day.month}/{day.day}")


def _actor_name(cur, actor_id: int | None) -> str:
    if not actor_id:
        return "管理員"
    cur.execute("SELECT name FROM users WHERE id = %s", (actor_id,))
    row = cur.fetchone()
    return (row[0] if row else None) or "管理員"


@safe
def on_busy_day_set(cur, busy_date, sessions: list, *, actor_id: int | None):
    """⑦ 把有場次的日子設成忙碌日 → 通知所有管理員。

    sessions 是那天既存的非取消場次（含已結束）。空的就不寄
    ——沒有東西要善後的忙碌日是常態，不需要通知任何人。
    """
    if not sessions:
        return None
    full, short = _date_text(busy_date)
    listed = "、".join(
        f"{s['session_time']}《{s['mmg_name']}》" for s in sessions
    )
    return nf.build(cur, "busy_day_set", nf.admins(cur), {
        "admin_name": _actor_name(cur, actor_id),
        "date": full,
        "date_short": short,
        "sessions": listed,
    })


@safe
def on_busy_day_booking(cur, before: dict | None, after: dict | None, *,
                        actor_id: int | None) -> list:
    """⑧⑨ 忙碌日被排進場次 → 通知所有管理員，以及被指定的主持人。

    什麼時候算「被排進去」：這一筆是新建的，或它被改到另一天。
    只是改備註、改訂金不算——那不會讓忙碌日多出
    一場戲，每次存檔都寄一輪只會讓這封信變成雜訊。

    ★ 主持人那封（⑨）的收件人是「這次新被指定、或整筆搬過來時掛著的」
      主持人。已經在這一筆上、而且日期沒動的，不重寄。

    ★ single 模式不寄⑨：那種店的主持人就是店主本人，她已經收到⑧了。
      規則與「你被指定為主持人」那封完全相同。
    """
    if not after:
        return []
    when = after["session_date"]
    if not busy.store_busy(cur, when):
        return []

    moved = bool(before) and str(before["session_date"]) != str(when)
    if before and not moved:
        return []

    full, short = _date_text(when)
    session_full, _ = session_text(after["session_date"], after["session_time"])
    base = {
        "admin_name": _actor_name(cur, actor_id),
        "date": full,
        "date_short": short,
        "mmg_name": after["mmg_name"],
        "session": session_full,
        "player_name": after["player_name"],
    }

    out = []
    msg = nf.build(cur, "busy_day_booking", nf.admins(cur), base)
    if msg:
        out.append(msg)

    if functions.gm_mode(cur) != "single":
        old_gms = set(i for i in (before["gm_user_ids"] if before else []) if i)
        # 搬過來的話，這一筆上的每一位主持人對「這一天」而言都是新的。
        targets = [i for i in after["gm_user_ids"]
                   if i and (moved or i not in old_gms)]
        for gm in nf.users_by_id(cur, targets):
            m = nf.build(cur, "busy_day_gm", [gm], {
                **base, "gm_name": gm["name"] or "主持人",
            })
            if m:
                out.append(m)
    return out


# ── ④⑤ 異常記點與停權 ──────────────────────────────────────────

_KIND_LABEL = {
    "bad_request": "異常請求",
    "rate_limit": "請求過於頻繁",
}


def _rules_text(cur) -> str:
    cur.execute("SELECT min_point, ban_seconds FROM abuse_rule ORDER BY min_point")
    parts = []
    for min_point, secs in cur.fetchall():
        parts.append(f"{min_point} 點停權 {_duration(secs)}")
    return "、".join(parts) if parts else "未設定"


def _duration(seconds: int) -> str:
    if not seconds:
        return "無限期"
    for unit, label in ((86400, "天"), (3600, "小時"), (60, "分鐘")):
        if seconds >= unit and seconds % unit == 0:
            return f"{seconds // unit} {label}"
    return f"{seconds} 秒"


def _until_text(until) -> tuple[str, str]:
    """(完整, 主旨用的短版)。until 是 None 代表無限期。"""
    if until is None:
        return "無解除期限（需管理員手動解除）", "（無期限）"
    until = until.astimezone(_TAIPEI)
    # 主旨同樣帶年份，理由與 session_text 相同——同一套規則，不要一封有
    # 一封沒有。
    return (
        f"{until.year}-{until.month:02d}-{until.day:02d} {until.strftime('%H:%M')}",
        f"至 {until.year}/{until.month}/{until.day}",
    )


@safe
def on_abuse(cur, user_id: int, kind: str, outcome: dict):
    """寄給管理員。outcome 是 guard.record() 回傳的加點結果。

    ★ **跨過停權門檻的那一次只發 ⑤，不發 ④。**同一個事件
      同時寄「他被記點了」跟「他被停權了」兩封，第一封講的事第二封全都
      包含了，只是製造兩倍的信。
    """
    if not outcome:
        return None
    cur.execute("SELECT name, email FROM users WHERE id = %s", (user_id,))
    row = cur.fetchone()
    if row is None:
        return None
    name, email = row
    to = nf.admins(cur)
    base = {
        "user_name": name or f"#{user_id}",
        "user_email": email or "",
        "kind": _KIND_LABEL.get(kind, kind),
        "total": outcome["total"],
    }

    ban = outcome.get("ban")
    if ban:
        until, until_short = _until_text(ban.get("until"))
        return nf.build(cur, "abuse_banned", to, {
            **base, "until": until, "until_short": until_short,
        })

    now = datetime.now(_TAIPEI)
    return nf.build(cur, "abuse_point", to, {
        **base,
        "added": outcome["added"],
        "at": now.strftime("%Y-%m-%d %H:%M"),
        "rules": _rules_text(cur),
    })
