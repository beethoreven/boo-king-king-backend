"""
管理員介面「場次管理」的資料存取層。

子頁籤按 status 分（跟主持人介面按「我自己確認了沒」分不同——那是
站在某位主持人的視角，這裡是全站視角）。因為頁籤本身就是狀態，
所以列表不顯示 status、篩選器也沒有 status 這一項；要改狀態是在
編輯單筆時做。

分頁與篩選都只作用於當前子頁籤，沿用主持人介面定下來的原則。
"""

from __future__ import annotations

from datetime import date

from db import busy, functions, slot_cache
from db.bookings import (
    AWAITING_DEPOSIT,
    DAY_TYPES,
    DUE_SQL,
    MONEY_MAX,
    TAB_LABEL,
    VALID_STATUSES,
    BookingError,
    create_booking,
    default_day_type,
    derive_status,
    filter_clauses,
    paged,
    pending_gm_count,
    reachable_tabs,
    record_deposit,
    unreachable_statuses,
    require_deposit_set,
)

# 子頁籤 = status，順序即畫面上的順序（跟著流程走）。
#
# ★ 中文跟玩家那邊共用同一份（db.bookings.TAB_LABEL），理由見那裡。
#   這裡原本自己寫了一份比較精簡的說法，結果同一個狀態在兩個畫面上叫
#   不同的名字。
TABS = TAB_LABEL

# 已結束與已取消看最近的，其餘看最早的——待處理的事情要先做舊的，
# 已經完結的則是最近的比較常查。
_DESC_TABS = ("ended", "cancelled")


# 全站視角的一筆場次。場次管理的子頁籤清單與場次行事曆的某一天共用這一份
# SELECT 與 _item()——兩個畫面顯示的是同一張卡片，各寫一份遲早會講不一樣多。
#
# {where} 由呼叫端填自己的條件（頁籤是狀態、行事曆是日期），{order} 填排序。
# booking_cost 是這一筆該收的訂金，依場次類型取——見 DUE_SQL。
_SELECT = f"""
        SELECT b.id, b.mmg_id, m.name, m.url, b.player_id, u.name,
               b.session_date, b.session_time, b.deposit, {DUE_SQL}, b.note,
               b.gm1_user_id, b.gm2_user_id, b.gm3_user_id, b.gm4_user_id,
               b.gm1_confirmed, b.gm2_confirmed, b.gm3_confirmed, b.gm4_confirmed,
               m.gm1_name, m.gm2_name, m.gm3_name, m.gm4_name,
               b.day_type, b.status
          FROM booking_record b
          JOIN mmg m   ON m.id = b.mmg_id
          JOIN users u ON u.id = b.player_id
         WHERE 1 = 1
           {{where}}
         ORDER BY {{order}}
         LIMIT %(limit)s OFFSET %(offset)s
"""


def _item(r):
    return {
        "id": r[0], "mmg_id": r[1], "mmg_name": r[2], "mmg_url": r[3],
        "player_id": r[4], "player_name": r[5],
        "session_date": r[6].isoformat(), "session_time": r[7].strftime("%H:%M"),
        "deposit": r[8], "booking_cost": r[9], "note": r[10],
        "gm_user_ids": list(r[11:15]),
        "gm_confirmed": list(r[15:19]),
        "gm_names": list(r[19:23]),
        "day_type": r[23],
        # ★ status 是後來補的（2026-09-18）。子頁籤清單本來不需要它——頁籤
        #   本身就是狀態——但場次行事曆的一天混著各種狀態，每一筆得自己講。
        #   編輯畫面也該用這一欄判斷「狀態有沒有被改」，而不是拿當前頁籤比：
        #   行事曆上沒有「當前頁籤」這個東西。
        "status": r[24],
        "status_label": TAB_LABEL.get(r[24], r[24]),
    }


def list_tab(cur, tab: str, *, start: int = 1, filters: dict | None = None) -> dict:
    if tab not in TABS:
        raise BookingError(f"未知的頁籤「{tab}」")

    # status 由頁籤決定，篩選器不該再有一個——傳了就忽略，避免出現
    # 「在待收訂金頁籤篩 booked」這種必然空集合的組合。
    effective = {k: v for k, v in (filters or {}).items() if k != "status"}
    where, fp = filter_clauses(effective)
    order = (
        "b.session_date DESC, b.session_time DESC"
        if tab in _DESC_TABS
        else "b.session_date, b.session_time"
    )

    return paged(
        cur,
        _SELECT.format(where=f"AND b.status = %(tab)s\n           {where}", order=order),
        {"tab": tab, "offset": start - 1, **fp},
        _item,
    )


def list_date(cur, session_date, *, start: int = 1) -> dict:
    """場次行事曆點某一天：全店那天的場次，**不分狀態、已取消的也列**。

    跟子頁籤清單共用同一份查詢與同一張卡片，差別只有條件是日期不是狀態。

    ★ 點不畫已取消、清單全部列出——三份行事曆同一條規則。
    """
    return paged(
        cur,
        _SELECT.format(where="AND b.session_date = %(date)s",
                       order="b.session_time, b.created_at"),
        {"date": session_date, "offset": start - 1},
        _item,
    )


def month_days(cur, year: int, month: int) -> dict[str, list[str]]:
    """場次行事曆上的點：全店這個月每一天有哪些場次的狀態，依開始時間排序。

    回傳 {'2026-09-05': ['gm_confirm', 'booked']}——一場一個值，不是計數，
    因為點要照開始時間由左往右畫，順序本身就是資料。

    ★ 不含已取消：那天有非取消的場次才畫點。

    ★ 半開區間 [這個月 1 號, 下個月 1 號)：閏年與大小月不必自己判斷。
    """
    first = date(year, month, 1)
    nxt = date(year + 1, 1, 1) if month == 12 else date(year, month + 1, 1)
    cur.execute(
        """
        SELECT session_date, status
          FROM booking_record
         WHERE status <> 'cancelled'
           AND session_date >= %(first)s
           AND session_date < %(next)s
         ORDER BY session_date, session_time, created_at
        """,
        {"first": first, "next": nxt},
    )
    days: dict[str, list[str]] = {}
    for d, status in cur.fetchall():
        days.setdefault(d.isoformat(), []).append(status)
    return days


def overview(cur) -> dict:
    """初次載入：畫面上會出現的每一個子頁籤各第一頁。

    ★ 跟著 reachable_tabs 走，不是固定五個：抓一個畫面上不存在的頁籤
      只是白跑一趟查詢，而且回來的空清單沒有任何地方會顯示。
    """
    return {tab: list_tab(cur, tab) for tab in reachable_tabs(cur)}


_REQUIRED = (("mmg_id", "劇本"), ("player_id", "預訂者"), ("session_date", "日期"), ("session_time", "時間"))


def require_filled(data: dict) -> None:
    """新增與編輯都要有的四項。缺了就一次說出是哪幾項。"""
    missing = [label for key, label in _REQUIRED if not data.get(key)]
    if missing:
        raise BookingError(f"還沒有填{'、'.join(missing)}")


def _deposit(cur, data: dict) -> int:
    """取出訂金：0 以上、最多 7 位數的整數，沒填算 0。

    ★ 不收訂金的店一律 0，收到什麼都不理。那種店畫面上沒有這個欄位，
      值只可能來自手打 API——而 record_deposit 在那種店本來就不會跑，
      放行只會在紀錄裡留下一個沒有人收過、也不會影響任何流程的金額。
    """
    if not functions.deposit_required(cur):
        return 0
    value = data.get("deposit") or 0
    # bool 是 int 的子類別，JSON 的 true 會混進來變成 1。
    if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= MONEY_MAX:
        raise BookingError("訂金必須是 0 以上、最多 7 位數的整數")
    return value


def create(cur, data: dict, *, notices: list | None = None) -> int:
    """管理員手動建立一筆場次（電話預約之類的）。回傳新的 id。notices 見 update。

    刻意走 create_booking() 而不是自己 INSERT：那支帶著 advisory lock、
    容量檢查與撞期檢查。繞過去等於讓管理員這條路做得出玩家那條路會被
    擋下來的事——超賣、把同一位主持人排進兩場重疊的戲。管理員真的要
    覆寫的話，建立完再進編輯畫面改，那裡才是人工介入的地方。

    request_id 這裡自己產生（create_booking 沒收到就會自己給一組）：
    冪等保護是為了「玩家網路不穩重按送出」而存在的，管理員在後台一筆
    一筆建，沒有那個情境。

    建立之後再套一次 update()，把狀態、訂金、備註、確認勾這些
    create_booking() 不收的欄位寫進去。

    ★ 這句話一度是假的：程式碼同時也在 create_booking() 那一步傳了訂金與
      備註，同一個值寫兩次（update() 比對之後發現沒變，就什麼都不做）。
      2026-09-12 那兩個參數從 create_booking() 拿掉了，現在這條路是唯一
      的——也是唯一會跑轉態規則與應收金額檢查的那一條。
    """
    gm_user_ids = data.get("gm_user_ids") or [None] * 4
    if len(gm_user_ids) != 4:
        raise BookingError("gm_user_ids 需要剛好 4 個元素")

    result = create_booking(
        cur,
        mmg_id=data.get("mmg_id"),
        player_id=data.get("player_id"),
        session_date=data.get("session_date"),
        session_time=data.get("session_time"),
        gm_user_ids=list(gm_user_ids),
        # 管理員要看得到是什麼撞到才處理得了；玩家那條路走預設值。
        detailed_conflict=True,
        # 場次管理新增不受排期限制：可以補登過去的場次、開不在常態內的場。
        # 只放掉排期這一道，容量與撞期照樣擋（見上方 docstring 的理由）。
        allow_closed_slot=True,
        # 每人上限是給玩家自己訂場用的；店家替客人訂，訂幾筆由店家決定。
        player_limits=False,
        # 管理員可能當場就指定場次類型（國定假日的週三）。沒指定就依日期推。
        # 在建立時就寫對，而不是先寫預設值、再靠下面的 update() 改——
        # 應收訂金的檢查在建立那一刻就要看對的類型。
        day_type=data.get("day_type") or None,
    )
    # 狀態預設是 gm_confirm；管理員若指定了別的（或勾了確認），補一次更新。
    update(cur, result.id, data, creating=True, notices=notices)
    return result.id


def update(cur, booking_id: int, data: dict, *, creating: bool = False,
           notices: list | None = None) -> bool:
    """編輯一筆場次。回傳是否真的改到任何欄位。

    notices：有給的話，「存好了，但有一件事要讓管理員知道」的話會加進去（目前是訂金
    收足卻因為撞期沒有自動成立，見 record_deposit）。

    可編輯：劇本、預訂者、日期、時間、場次類型、狀態、訂金、備註，以及
    各角色的主持人與「是否已確認」。

    訂金沿用 record_deposit() 的自動轉態（gm_reviewed + 金額足額 →
    booked），但**手動指定的狀態優先**：管理員在這個畫面同時改了狀態和
    訂金時，以他選的狀態為準。理由是這個介面存在的目的就是人工介入，
    自動規則不該覆蓋掉管理員的明確意圖。

    場次類型改了不會回頭動狀態：已成立的場次改成假日場、應收變多了，
    也不會退回待收訂金——那會讓一筆玩家已經收到「預約成立」的場次突然
    變回未成立。差額由畫面上的「訂金不足額／超收訂金」提示管理員處理。
    """
    cur.execute(
        """
        SELECT mmg_id, player_id, session_date, session_time, status, deposit, note,
               gm1_user_id, gm2_user_id, gm3_user_id, gm4_user_id,
               gm1_confirmed, gm2_confirmed, gm3_confirmed, gm4_confirmed,
               day_type
          FROM booking_record WHERE id = %s
        """,
        (booking_id,),
    )
    row = cur.fetchone()
    if row is None:
        raise BookingError(f"預約 id={booking_id} 不存在")

    current = {
        "mmg_id": row[0], "player_id": row[1],
        "session_date": row[2], "session_time": row[3],
        "status": row[4], "deposit": row[5], "note": row[6],
        "gm_user_ids": list(row[7:11]), "gm_confirmed": list(row[11:15]),
        "day_type": row[15],
    }

    status = data.get("status")
    if status not in VALID_STATUSES:
        raise BookingError(f"未知的狀態「{status}」")
    # 這家店的流程推導不出來的狀態，管理員也不能把場次「改成」它。
    #
    # ★ 2026-09-18 在 eli 的組態下抓到：新增場次的表單預設帶 gm_confirm（她的
    #   下拉裡根本沒有這個選項，畫面顯示的是「已成立」），而新增是「先推導、
    #   再用表單的狀態覆蓋」——於是每一筆都被存成一個她的店走不到、也沒有人會
    #   去確認的狀態，沒有任何錯誤。前端的預設值已經修了，這裡是讓同一類錯誤
    #   **在後端就看得見**：不是默默寫進去，而是回一句說得出原因的話。
    #
    # ★ 只擋「改成」，不擋「本來就是」：設定可能是後來才改的，改之前留下的
    #   那些場次要能照常改備註、改日期——那是 reachable_tabs 保留頁籤的同一個
    #   理由（救援路徑不能斷）。
    #
    # 新增也走這裡（create 建完會套一次 update），擋下時整個交易 rollback，
    # 那一筆不會留下來。
    if status != current["status"] and status in unreachable_statuses(cur):
        raise BookingError(
            f"這家店的流程沒有「{TABS.get(status, status)}」這個狀態，"
            f"不能把場次改成它"
        )

    gm_user_ids = data.get("gm_user_ids") or [None] * 4
    gm_confirmed = data.get("gm_confirmed") or [False] * 4
    if len(gm_user_ids) != 4 or len(gm_confirmed) != 4:
        raise BookingError("gm_user_ids 與 gm_confirmed 都需要剛好 4 個元素")
    # 沒有指派主持人的角色不可能「已確認」——放著會讓
    # confirm_gm() 的「全員確認了嗎」判斷得到錯誤結果。
    gm_confirmed = [bool(c) and u is not None for c, u in zip(gm_confirmed, gm_user_ids)]

    # 從別的狀態改回「待主持確認」→ 主持人的確認全部取消。
    #
    # ★ 不清的話，「待主持確認」配上「全員已確認」是一個流程走不出來的組合：
    #   主持人按不了確認（系統說他確認過了），而下一次只是改個備註存檔，
    #   自動轉態就會把它默默推回「待收訂金」並再寄一次信給管理員
    #   （2026-11-10 用臨時資料庫實際跑出來的）。改回去代表要主持人重新點頭，
    #   所以就真的讓他重新點頭——系統會寄「請重新確認」給他們（notify_events ⑩）。
    #
    # 新增不算：create 建完會套一次 update，那時的「原本的狀態」是剛推導出來的，
    # 不是管理員要退回的東西。
    if not creating and status == "gm_confirm" and current["status"] != "gm_confirm":
        gm_confirmed = [False] * 4

    new = {
        "mmg_id": data.get("mmg_id"), "player_id": data.get("player_id"),
        "session_date": data.get("session_date"), "session_time": data.get("session_time"),
        "status": status,
        "deposit": _deposit(cur, data),
        "note": (data.get("note") or "").strip() or None,
        "gm_user_ids": list(gm_user_ids), "gm_confirmed": gm_confirmed,
    }

    # 場次類型。有送就用送來的；沒送（還沒更新的舊前端）就看日期有沒有動：
    # 沒動就保留現值——那可能是管理員先前手動改過的，例如國定假日的週三；
    # 動了就依新日期重推，不讓一筆改到週三的場次還掛著週六推出來的假日場。
    # 空字串跟沒送同一件事：新增場次的表單在還沒選日期之前送的就是空的。
    day_type = data.get("day_type") or None
    if day_type is None:
        moved = new["session_date"] not in (None, current["session_date"])
        day_type = default_day_type(new["session_date"]) if moved else current["day_type"]
    elif day_type not in DAY_TYPES:
        raise BookingError(f"未知的場次類型「{day_type}」")
    new["day_type"] = day_type

    if all(new[k] == current[k] for k in current):
        return False

    # 主持人忙碌日：**硬擋，管理員也不能放行**。
    #
    # ★ 只在「指定這件事真的變了」時擋：這一天新指定了誰，或整筆被搬到
    #   另一天。既有的那些照樣可以改備註、改訂金——一位主持人事後把某天
    #   標成忙碌，不該讓管理員連善後都做不了，而善後正是他這時候要做的事。
    when = new["session_date"] or current["session_date"]
    moved_day = new["session_date"] not in (None, current["session_date"])
    added = [u for u in new["gm_user_ids"]
             if u and (moved_day or u not in current["gm_user_ids"])]
    blocked = busy.busy_gm_ids(cur, added, when)
    if blocked:
        cur.execute("SELECT name FROM users WHERE id = %s", (blocked[0],))
        row2 = cur.fetchone()
        who = (row2[0] if row2 else None) or f"id={blocked[0]}"
        raise BookingError(
            f"{who}這天不開放指定任何劇本，請選擇其他主持人或改期。"
        )

    # 劇本、場次類型、狀態，這三樣決定「這一筆還要不要收訂金、收多少」。
    # 任何一樣改了、而且改完之後這筆還在等訂金，那個金額就必須有設定——
    # 否則之後收訂金時 record_deposit 找不到金額可比。
    #
    # 三樣都沒動就不查：這筆本來就在等同一個金額，查了也只會擋下跟這次
    # 修改無關的存檔（例如只是改備註）。
    if new["status"] in AWAITING_DEPOSIT and any(
        new[k] != current[k] for k in ("mmg_id", "day_type", "status")
    ):
        require_deposit_set(cur, new["mmg_id"], new["day_type"], creating=False)

    cur.execute(
        """
        UPDATE booking_record SET
            mmg_id = %s, player_id = %s, session_date = %s, session_time = %s,
            day_type = %s, status = %s, deposit = %s, note = %s,
            gm1_user_id = %s, gm1_confirmed = %s,
            gm2_user_id = %s, gm2_confirmed = %s,
            gm3_user_id = %s, gm3_confirmed = %s,
            gm4_user_id = %s, gm4_confirmed = %s
         WHERE id = %s
        """,
        (
            new["mmg_id"], new["player_id"], new["session_date"], new["session_time"],
            new["day_type"], new["status"], new["deposit"], new["note"],
            new["gm_user_ids"][0], new["gm_confirmed"][0],
            new["gm_user_ids"][1], new["gm_confirmed"][1],
            new["gm_user_ids"][2], new["gm_confirmed"][2],
            new["gm_user_ids"][3], new["gm_confirmed"][3],
            booking_id,
        ),
    )

    # ── 自動轉態。兩條規則同一個前提：管理員沒有自己動狀態。動了的話
    #    以他選的為準（見 docstring）。順序不能顛倒，理由見第二條。

    # 1) 主持人全數確認 → gm_reviewed。
    #
    # ★ 這條原本沒有，是個實測抓到的洞：主持人自己按確認會轉態
    #   （db/bookings.py 的 confirm_gm），但管理員在後台勾「已確認」不會。
    #   結果是兩位主持人都確認了、狀態卻停在 gm_confirm，那筆預約卡在那裡
    #   直到有人手動改狀態——而且管理員收不到「待收訂金」的通知信。
    #
    # 「全數確認」的定義跟 confirm_gm 一致：沒指派人的角色不算數，而且
    # 一位都沒指派時不算全員確認（否則一筆還沒排主持人的預約會自己往前跳）
    # ——這兩條現在都在 pending_gm_count 裡，三個轉移點共用同一份。
    #
    # 下一個狀態也是推導的：收訂金的店是「待收訂金」，不收的店直接成立。
    pending = pending_gm_count(
        new["gm_user_ids"], new["gm_confirmed"], mode=functions.gm_mode(cur)
    )
    if new["status"] == current["status"] == "gm_confirm" and pending == 0:
        cur.execute(
            "UPDATE booking_record SET status = %s "
            "WHERE id = %s AND status = 'gm_confirm'",
            (derive_status(cur, pending=0), booking_id),
        )

    # 2) 訂金收足 → booked。
    #
    # ★ 放在第一條之後，是為了讓「同一次存檔裡既勾完主持人、又填滿訂金」
    #   能一路走到底：第一條把狀態推到 gm_reviewed，record_deposit 從資料庫
    #   讀狀態（不是讀 current），所以看得到剛剛那一步的結果，再推到 booked。
    #   順序顛倒的話這種存檔只會走一半。
    # 不收訂金的店沒有這條規則——那些店的預約不會停在「待收訂金」，
    # 訂金欄位在畫面上也不存在。
    if (
        functions.deposit_required(cur)
        and new["status"] == current["status"]
        and new["deposit"] != current["deposit"]
    ):
        record_deposit(cur, booking_id, new["deposit"], notices=notices)

    # ★ 這條路沒有走 db/bookings.py 的寫入函式（它自己下 UPDATE），所以
    #   /slot 的快取失效不會自動涵蓋到它——2026-09-13 補上。改日期、時間、
    #   劇本、狀態（含改成已取消）每一樣都會改變某些時段的答案。
    #
    #   只清得掉自己這個行程那一份：正式環境是 gunicorn 兩個 worker，另一個
    #   worker 仍然靠 TTL 收尾。加了這一行不代表快取一定是準的。
    slot_cache.clear()
    return True




# ── 存檔前的確認對話框要用的資料（2026-11-10）────────────────────
#
# 這幾支只讀不寫。管理員在後台改狀態本來就是人工介入、可以做任何事；
# 前端在送出之前用它們把「這次改動會牽動到誰」列給他看，讓他知道自己
# 在做什麼，而不是事後才發現。


def revive_preview(cur, booking_id: int) -> dict:
    """把一筆已取消的預約改回來，它會排在第幾序位、誰會因此往後移。

    序位是 created_at 算的（見 schema.py），所以改回來的那一筆回到它當初的
    位置，排在它後面建立的那幾組都往後移一位。

        position  改回來之後是第幾序位
        moved     往後移的那幾組：{from, to, player_name, status, status_label}
        booked    這個時段裡已經成立的那幾組（不論前後）：{position, player_name}
    """
    cur.execute(
        "SELECT mmg_id, session_date, session_time, created_at "
        "FROM booking_record WHERE id = %s",
        (booking_id,),
    )
    row = cur.fetchone()
    if row is None:
        raise BookingError(f"預約 id={booking_id} 不存在")
    mmg_id, d, t, mine = row
    cur.execute(
        """
        SELECT u.name, b.status, b.created_at
          FROM booking_record b JOIN users u ON u.id = b.player_id
         WHERE b.mmg_id = %s AND b.session_date = %s AND b.session_time = %s
           AND b.status <> 'cancelled' AND b.id <> %s
         ORDER BY b.created_at, b.id
        """,
        (mmg_id, d, t, booking_id),
    )
    others = cur.fetchall()
    position = 1 + sum(1 for _n, _s, created in others if created < mine)
    moved, booked = [], []
    for i, (name, status, created) in enumerate(others):
        now_at = i + 1
        if created >= mine:
            moved.append({
                "from": now_at, "to": now_at + 1, "player_name": name,
                "status": status, "status_label": TABS.get(status, status),
            })
        if status == "booked":
            booked.append({
                "position": now_at + 1 if created >= mine else now_at,
                "player_name": name,
            })
    return {"position": position, "moved": moved, "booked": booked}


def cancel_future_of_player(cur, user_id: int) -> int:
    """取消這個人預訂的、還沒開演的所有場次，回傳取消了幾筆。

    只動他**預訂**的，不動他主持的：主持的那些要改派別人，不是取消（別的客人已經
    訂好了）。範圍跟 future_bookings 的 as_player 是同一個條件——畫面先列給管理員看，
    按下去取消的就是那幾筆。
    """
    cur.execute(
        """
        UPDATE booking_record
           SET status = 'cancelled'
         WHERE player_id = %s
           AND status NOT IN ('cancelled', 'ended')
           AND (session_date + session_time) >= (NOW() AT TIME ZONE 'Asia/Taipei')
        """,
        (user_id,),
    )
    slot_cache.clear()
    return cur.rowcount


def future_bookings(cur, *, mmg_id: int | None = None, user_id: int | None = None) -> dict:
    """還沒開演、也還沒取消或結束的場次。下架劇本、停用帳號之前列給管理員看。

    mmg_id 給的是這齣戲的；user_id 給的是這個人的，分成他主持的與他預訂的
    （同一個人兩種身分都可能有）。
    """
    base = """
        SELECT b.id, m.name, u.name, b.session_date, b.session_time, b.status
          FROM booking_record b
          JOIN mmg m ON m.id = b.mmg_id
          JOIN users u ON u.id = b.player_id
         WHERE b.status NOT IN ('cancelled', 'ended')
           AND (b.session_date + b.session_time) >= (NOW() AT TIME ZONE 'Asia/Taipei')
           AND {cond}
         ORDER BY b.session_date, b.session_time, b.created_at
    """

    def fetch(cond: str, params: tuple) -> list[dict]:
        cur.execute(base.format(cond=cond), params)
        return [{
            "id": r[0], "mmg_name": r[1], "player_name": r[2],
            "session_date": r[3].isoformat(), "session_time": r[4].strftime("%H:%M"),
            "status": r[5], "status_label": TABS.get(r[5], r[5]),
        } for r in cur.fetchall()]

    if mmg_id is not None:
        return {"bookings": fetch("b.mmg_id = %s", (mmg_id,))}
    return {
        "as_gm": fetch(
            "%s IN (b.gm1_user_id, b.gm2_user_id, b.gm3_user_id, b.gm4_user_id)",
            (user_id,),
        ),
        "as_player": fetch("b.player_id = %s", (user_id,)),
    }
