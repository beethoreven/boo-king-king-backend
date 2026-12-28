"""
管理員介面「劇本管理」的資料存取層。

「有沒有真的改到東西」由這一層判斷，不是前端自己比對：存檔前先撈現值
逐欄比對，只有真的有差異才下 UPDATE，並回傳 changed，讓前端決定要跳
「已儲存」還是「無任何修改」。比對放在後端，是因為前端手上的是開表單那一刻
的快照，可能已經過時；以資料庫現值為準才不會誤報。
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from auth_utils.user_status import active_sql
from db import functions, slot_cache
from db.bookings import MONEY_MAX, BookingError, instant_booking

# 台北是固定的 UTC+8，沒有日光節約，所以不需要 zoneinfo（那在某些精簡的
# 部署環境沒有時區資料庫可讀）。全系統一律以台北時間解讀日期。
_TAIPEI = timezone(timedelta(hours=8))


def _now_taipei() -> str:
    """現在（台北），精確到分。秒數對「上架時刻」沒有意義，留著只會讓
    管理員看到 14:03:27 這種讀不出用意的值。"""
    return datetime.now(_TAIPEI).strftime("%Y-%m-%dT%H:%M")

# 可編輯的欄位。id 不在裡面——主鍵不給改，改了等於換一齣劇本，
# 而所有 booking_record 都還指著舊的 id。
# 逐欄比對「有沒有真的改到東西」時要看哪些欄位。
#
# ★ 新增可編輯欄位時務必同步加進來。漏掉的欄位不會報錯，只會讓改動被
#   判定成「無任何修改」而不寫入——使用者改了、按了儲存、看到提示，
#   資料卻沒變。ready/reset/room_id 就是這樣漏過一次。
EDITABLE = (
    "name", "url", "period", "ready_time_cost", "reset_time_cost",
    "price", "price_holiday", "booking_cost", "booking_cost_holiday", "players",
    "extra_note", "waitlist_limit", "status", "room_id",
    # 上下架日期。排期判斷的第 0 層，絕對外框——見 db/schedule.py。
    "start_booking", "end_booking",
)

# 售價與訂金，平日／假日各一。畫面上的欄位名，錯誤訊息用。
MONEY_LABEL = {
    "price": "售價（平日）", "price_holiday": "售價（假日）",
    "booking_cost": "訂金（平日）", "booking_cost_holiday": "訂金（假日）",
}


def _money(data: dict, key: str) -> int | None:
    """取出一個金額：空（沒設定）或 0 以上、最多 7 位數的整數。

    ★ 空與 0 是兩件事：0 是「免訂金」，空是「沒設定」——訂金空著的日子
      類型不能開放（見 db/bookings.py 的 check_deposit_coverage）。所以
      這裡不能把空字串之類的東西順手轉成 0。
    """
    value = data.get(key)
    if value is None:
        return None
    # bool 是 int 的子類別，JSON 的 true 會混進來變成 1。
    if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= MONEY_MAX:
        raise BookingError(f"{MONEY_LABEL[key]}必須是 0 以上、最多 7 位數的整數，或留空")
    return value


HOURS_LABEL = {"period": "時長", "ready_time_cost": "佈置時間", "reset_time_cost": "還原時間"}


def _hours(data: dict, key: str, default: float | None = None) -> float:
    """取出一段時間（小時），算到小數點後一位。時長要大於 0，佈置與還原可以是 0。

    ★ 三個都不能空：撞期看的是「開場減佈置」到「開場加時長加還原」這一段
      （db/bookings.py 的 _OCCUPY_START、_OCCUPY_END），其中一個是空的，整段就是空的，
      同一位主持人、同一間包廂在同一個時間會排得進兩場，場次也永遠不會標成已結束。
    ★ 先取到小數一位再比範圍：欄位只放得下兩位整數，99.96 存進去會變成 100，寫不進去。
    """
    value = data.get(key, default)
    positive = key == "period"
    hours = None if isinstance(value, bool) or not isinstance(value, (int, float)) else round(value, 1)
    if hours is None or not 0 <= hours < 100 or (positive and hours == 0):
        raise BookingError(f"{HOURS_LABEL[key]}必須填{'大於 0' if positive else ' 0 以上'}、小於 100 的小時數")
    return hours


def _capacity(cur, data: dict, default: int | None = None) -> int:
    """序位上限（waitlist_limit）：這個時段最多幾組，含已成立的那一組。

    ★ 0 不合法。0 的意思是「任何時段都已額滿」——玩家看到的是每一個時間都
      「本時段已額滿」，跟時間完全無關，而管理員那邊看不出任何異狀，只會以為
      是別的 bug（2026-10-24 正式版實際發生：一人店把它填成 0，大概是以為
      這一格是「候補幾組」）。要讓一齣戲不能訂，用狀態下架，不是把容量設 0。
    ★ 資料庫的 CHECK 仍是 >= 0，沒有一起收緊：既有資料庫裡可能已經有 0，
      收緊的話 ensure_schema 在啟動時就會失敗，整個服務起不來。
    ★ 一建立就成立的店（不收訂金＋唯一主持人）只能是 1。
      那種店沒有人工關卡，第二組會跟第一組一樣直接成立，理由見
      db/bookings.instant_booking。擋在存檔這裡，而不是默默改成 1：店家
      填 2 的時候心裡想的是「要排候補」，那個念頭要被當場告訴做不到。
    """
    instant = instant_booking(cur)
    value = data.get("waitlist_limit", 1 if instant else default)
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise BookingError("序位上限至少要 1（1＝一個時段只收一組，不排候補）")
    if instant and value != 1:
        raise BookingError(
            "這家店不收訂金、主持人也不需要確認，預約一送出就成立，"
            "所以一個時段只能收一組：序位上限請填 1"
        )
    return value


# 額外註記的長度上限。它跟時長、人數擠在同一排小標籤裡，手機上一個標籤
# 太長會自己佔滿一整行，看起來像版面壞掉——要寫長的說明請放劇本簡介。
EXTRA_NOTE_MAX = 30


def _extra_note(data: dict) -> str | None:
    """額外註記：空白一律存成 NULL，讓「沒有註記」只有一種表示法（同 url）。"""
    value = data.get("extra_note")
    if value is None:
        return None
    if not isinstance(value, str):
        raise BookingError("額外註記必須是文字")
    value = value.strip()
    if len(value) > EXTRA_NOTE_MAX:
        raise BookingError(f"額外註記最多 {EXTRA_NOTE_MAX} 個字（目前 {len(value)} 個）")
    return value or None


# preparing＝尚未上架。玩家的清單只列上架中的，preparing 與 inactive
# 都看不到（見 db/listing.py）。上架時刻到了會自動轉成 active，
# 下架時刻到了會自動轉成 inactive。
SELECTABLE_STATUSES = ("preparing", "active", "inactive")


def _row_to_dict(row) -> dict:
    (mid, name, url, period, ready, reset, price, cost, players, wl, status, room_id,
     start_booking, end_booking,
     n1, u1, n2, u2, n3, u3, n4, u4,
     price_holiday, cost_holiday, extra_note) = row
    return {
        "id": mid,
        "name": name,
        # 劇本簡介的外部連結。空字串一律存成 NULL，讓「沒有連結」只有
        # 一種表示法——否則前端要同時判斷 null 與 ""。
        "url": url,
        # NUMERIC 在 psycopg 是 Decimal，JSON 序列化不了
        "period": float(period) if period is not None else None,
        # 佈置與還原時間。包廂的佔用區間是 [開始-ready, 開始+period+reset]，
        # 衝突判定比的是這個，不是 period 本身。
        "ready_time_cost": float(ready) if ready is not None else 0.0,
        "reset_time_cost": float(reset) if reset is not None else 0.0,
        # 沒有後綴的是平日。兩個一樣時畫面只顯示一個。
        "price": price,
        "price_holiday": price_holiday,
        "booking_cost": cost,
        "booking_cost_holiday": cost_holiday,
        "players": players,
        "extra_note": extra_note,
        "waitlist_limit": wl,
        "status": status,
        # 場次衝突比對的是包廂被佔用，不是同一齣戲被排兩場——見
        # db/bookings.py 的 has_room_conflict()。
        "room_id": room_id,
        # 上下架日期。None 代表那一側沒有限制；填一個很遠的真實日期
        # 效果完全相同，不要當成 magic value 特別處理。
        # datetime-local 吃的是 'YYYY-MM-DDTHH:MM'，多了秒數有些瀏覽器
        # 會整個不顯示。
        "start_booking": start_booking.strftime("%Y-%m-%dT%H:%M") if start_booking else None,
        "end_booking": end_booking.strftime("%Y-%m-%dT%H:%M") if end_booking else None,
        # 四個角色一律回傳，包含名稱為 NULL 的——管理員介面要能編輯
        # 「這個劇本原本沒有第 3 個角色，現在要加一個」，所以不能只回
        # 有名字的那幾個。名稱為 None 代表這個角色不存在，前端據此
        # 禁用對應的主持人名單區塊。
        "gm_slots": [
            {"slot": 1, "name": n1, "user_ids": list(u1 or [])},
            {"slot": 2, "name": n2, "user_ids": list(u2 or [])},
            {"slot": 3, "name": n3, "user_ids": list(u3 or [])},
            {"slot": 4, "name": n4, "user_ids": list(u4 or [])},
        ],
    }


_COLUMNS = (
    "id, name, url, period, ready_time_cost, reset_time_cost, "
    "price, booking_cost, players, waitlist_limit, status, room_id, "
    "start_booking, end_booking, "
    "gm1_name, gm1_user, gm2_name, gm2_user, gm3_name, gm3_user, gm4_name, gm4_user, "
    # 假日的兩個與額外註記接在最後，不動既有欄位的位置。
    "price_holiday, booking_cost_holiday, extra_note"
)


def list_all(cur) -> list[dict]:
    """全部劇本，含停用的——管理員要看得到才能重新啟用。"""
    cur.execute(f"SELECT {_COLUMNS} FROM mmg ORDER BY id")
    return [_row_to_dict(r) for r in cur.fetchall()]


def get(cur, mmg_id: int) -> dict | None:
    cur.execute(f"SELECT {_COLUMNS} FROM mmg WHERE id = %s", (mmg_id,))
    row = cur.fetchone()
    return _row_to_dict(row) if row else None


def list_rooms(cur) -> list[dict]:
    """所有包廂。給管理員編輯劇本時選用。

    ★ 不看包廂的店（functions 表 conflict_room=off）回空的。

      那種店的「包廂」不是一個少了幾間的清單，而是**這個概念不存在**——
      rooms 表裡那一列只是因為 mmg.room_id 是 NOT NULL 外鍵而必須存在的
      佔位（見 db/schema.py 的 _ensure_rooms），不是一間真的包廂。把它
      端出去讓店家選，她會以為自己在設定一件有意義的事。

      回空陣列而不是不回這個鍵：呼叫端不必分辨「沒有包廂」與「這個欄位
      不見了」，前者用一個空清單就表達得完整。
    """
    if not functions.room_conflict_on(cur):
        return []
    cur.execute("SELECT id, name FROM rooms ORDER BY id")
    return [{"id": r[0], "name": r[1]} for r in cur.fetchall()]


def _room_id(cur, data: dict) -> int:
    """這次寫入要用哪一間包廂。

    ★ 不看包廂的店一律 1，收到什麼都不理。理由同 list_rooms：那種店沒有
      「選包廂」這個動作，畫面上也沒有這個欄位，收到的值只可能來自手打
      API 或是別家店的前端。全部落在同一間，也讓這個開關哪天被打開時，
      「所有戲共用一間」這個事實立刻就是對的。
    """
    if not functions.room_conflict_on(cur):
        return 1
    return data.get("room_id") or 1


def list_gm_candidates(cur) -> list[dict]:
    """能被指派為主持人的使用者：role <= 2（主持人與管理員）且啟用中。

    停用的不列出來——不該讓管理員把一個已經停用的帳號指派成新場次的
    主持人。已經被指派的停用帳號仍會留在 gm{n}_user 陣列裡（那是歷史
    事實），只是不會出現在「新增」的選項中。

    ★ single 模式回空的，理由同 list_rooms。那種店沒有「挑主持人」這個
      動作——主持人是系統依組態填的（見 db/bookings.create_booking）。
      端一份名單出去，等於告訴店家有一個她做不到、也不該做的選擇。
    """
    if functions.gm_mode(cur) == "single":
        return []
    cur.execute(
        "SELECT id, name, email, role FROM users "
        f"WHERE role <= 2 AND {active_sql()} ORDER BY role, name"
    )
    return [{"id": r[0], "name": r[1], "email": r[2], "role": r[3]} for r in cur.fetchall()]


def _validate_slots(gm_slots: list[dict]) -> None:
    """檢查四個角色的名稱與名單是否自洽。

    這條規則資料庫也有 CHECK 約束擋（gm{n}_slot_consistent），但在這裡
    先擋一次是為了給得出人看得懂的訊息——直接讓資料庫拋
    CheckViolation，管理員只會看到一串英文約束名稱，不知道是哪個角色
    出問題。
    """
    if len(gm_slots) != 4:
        raise BookingError("gm_slots 需要剛好 4 個角色（沒有的角色 name 給 null）")
    for i, s in enumerate(gm_slots, start=1):
        name = (s.get("name") or "").strip() or None
        users = s.get("user_ids") or []
        if name is None and users:
            raise BookingError(f"角色 {i} 沒有名稱，不能指派主持人")
        if len(set(users)) != len(users):
            raise BookingError(f"角色 {i} 的主持人名單有重複")


def _validate_listing(start: str, end: str | None) -> None:
    """上架必須早於下架。

    ★ 一個結束早於開始的區間，代表它從來不曾開放過——那不是一種設定，
      是一筆壞資料。在這裡擋是為了回一句看得懂的話；資料庫的
      mmg_listing_order 約束是最後一道。
    """
    if not end:
        return
    if _parse_dt(end) <= _parse_dt(start):
        raise BookingError("下架時間必須晚於上架時間")


def _parse_dt(value: str) -> datetime:
    """接受 'YYYY-MM-DD' 與 'YYYY-MM-DDTHH:MM'（前端 datetime-local 的格式）。

    只有日期時補 00:00——那正是「那一天開始」的意思，跟舊資料的語意一致。
    """
    text = str(value).strip().replace(" ", "T")
    try:
        return datetime.fromisoformat(text)
    except ValueError:
        raise BookingError(f"時間格式錯誤「{value}」") from None


def _start_for_create(data: dict) -> str:
    """新增時的上架日期。

    ★ 「沒有這個欄位」與「這個欄位是空的」要分開處理，兩者是不同的意圖：
        沒帶  → 呼叫端根本沒管這件事，套用預設值＝今天（台北）。
                規則「新劇本預設為建置當天」就是這一條。
        空字串 → 使用者把它清掉了，那是明確的「我不填」，要拒絕。

      合成同一件事的話，前端表單清空後按下新增會靜靜地得到今天，
      而使用者以為自己成功地把它留白了。
    """
    if "start_booking" not in data:
        return _now_taipei()
    return _require_start(data)


def _require_start(data: dict) -> str:
    """取出上架日期，空的就拒絕。

    ★ 一齣連上架日期都掛不出來的劇本，代表它還沒有真的要賣，那它就不該
      出現在玩家可以預訂的清單裡。允許留空的話，「先把資料建進去，哪天
      再說」的劇本會一直躺在那裡可以被訂走。
      資料庫那一層也是 NOT NULL，這裡先擋是為了回一句看得懂的話，而不是
      讓使用者收到一個 psycopg 的約束錯誤。
    """
    value = (data.get("start_booking") or "").strip()
    if not value:
        raise BookingError("上架時間不能空白")
    _parse_dt(value)   # 格式先驗，錯了要在這裡講，不是丟給 psycopg
    return value


def update(cur, mmg_id: int, data: dict) -> bool:
    """更新一齣劇本。回傳這次呼叫是否真的改到任何欄位。

    主持人名單跟其他欄位在同一次呼叫、同一個交易裡更新——前端的編輯
    畫面是「改完一起按儲存」，不是加一個人就送一次，所以這裡也不拆成
    兩支 API。
    """
    current = get(cur, mmg_id)
    if current is None:
        raise BookingError(f"劇本 id={mmg_id} 不存在")

    gm_slots = data.get("gm_slots")
    if gm_slots is None:
        raise BookingError("缺少 gm_slots")
    _validate_slots(gm_slots)

    if data.get("status") not in SELECTABLE_STATUSES:
        raise BookingError(f"未知的狀態「{data.get('status')}」")
    if not (data.get("name") or "").strip():
        raise BookingError("劇本名稱不能空白")

    names = [(s.get("name") or "").strip() or None for s in gm_slots]
    user_ids = [list(s.get("user_ids") or []) for s in gm_slots]

    new = {
        "name": data["name"].strip(),
        "url": (data.get("url") or "").strip() or None,
        "period": _hours(data, "period"),
        "ready_time_cost": _hours(data, "ready_time_cost"),
        "reset_time_cost": _hours(data, "reset_time_cost"),
        "price": _money(data, "price"),
        "booking_cost": _money(data, "booking_cost"),
        # ★ 假日的兩個「沒送」就保留現值，不是清空。還沒更新的舊前端不知道
        #   有這兩欄，照 data.get() 寫的話它每存一次檔就把假日金額清掉——
        #   而清掉之後，有開週末的劇本會被 check_deposit_coverage 擋下，
        #   舊前端卻沒有欄位可以補，等於那段期間劇本完全存不了。
        #   跟 app.py 的 _save_schedule「沒有 schedule 這個鍵就不動排期」
        #   是同一個理由。
        "price_holiday": (_money(data, "price_holiday")
                          if "price_holiday" in data else current["price_holiday"]),
        "booking_cost_holiday": (_money(data, "booking_cost_holiday")
                                 if "booking_cost_holiday" in data
                                 else current["booking_cost_holiday"]),
        "players": data.get("players"),
        # ★ 沒送就保留現值，理由同上面的假日價：還沒更新的舊前端不知道有這一欄，
        #   照 data.get() 寫的話它每存一次檔就把註記清掉。
        "extra_note": _extra_note(data) if "extra_note" in data else current["extra_note"],
        "waitlist_limit": _capacity(cur, data),
        "status": data["status"],
        "room_id": _room_id(cur, data),
        # ★ 上架日期不可為空，見下方 _require_start 的說明。
        "start_booking": _require_start(data),
        # 下架日期可以留空 → NULL ＝ 沒有上限。日期輸入框清空時送過來的
        # 是 ""，直接塞進 DATE 欄位會噴型別錯誤，所以要轉成 None。
        "end_booking": (data.get("end_booking") or "").strip() or None,
    }

    _validate_listing(new["start_booking"], new["end_booking"])

    # 逐欄比對，但有兩種欄位不能直接比字面值：
    #
    #   period / ready / reset —— Decimal vs float，直接比會誤判成有變動。
    #
    #   start_booking / end_booking —— 同一個時刻有多種等價寫法。資料庫
    #     回來的是 '2999-12-31T00:00'，而呼叫端可能送 '2999-12-31'。
    #     ★ 比字串會讓這兩者永遠不相等：每次儲存都判定成有變動、下一次
    #       無謂的 UPDATE，而且永遠跳「已儲存」而不是「無任何修改」。
    #       兩邊都 parse 成 datetime 再比。
    def same(k):
        a, b = new[k], current[k]
        if k in ("period", "ready_time_cost", "reset_time_cost"):
            return float(a) == float(b) if a is not None and b is not None else a == b
        if k in ("start_booking", "end_booking"):
            if a is None or b is None:
                return a == b
            return _parse_dt(a) == _parse_dt(b)
        return a == b

    unchanged = all(same(k) for k in EDITABLE)
    slots_unchanged = all(
        names[i] == current["gm_slots"][i]["name"]
        and user_ids[i] == current["gm_slots"][i]["user_ids"]
        for i in range(4)
    )
    if unchanged and slots_unchanged:
        return False

    cur.execute(
        """
        UPDATE mmg SET
            name = %s, url = %s, period = %s, ready_time_cost = %s, reset_time_cost = %s,
            price = %s, price_holiday = %s, booking_cost = %s, booking_cost_holiday = %s,
            players = %s, extra_note = %s, waitlist_limit = %s, status = %s, room_id = %s,
            start_booking = %s, end_booking = %s,
            gm1_name = %s, gm1_user = %s,
            gm2_name = %s, gm2_user = %s,
            gm3_name = %s, gm3_user = %s,
            gm4_name = %s, gm4_user = %s
         WHERE id = %s
        """,
        (
            new["name"], new["url"], new["period"],
            new["ready_time_cost"], new["reset_time_cost"],
            new["price"], new["price_holiday"], new["booking_cost"], new["booking_cost_holiday"],
            new["players"], new["extra_note"], new["waitlist_limit"], new["status"], new["room_id"],
            new["start_booking"], new["end_booking"],
            names[0], user_ids[0],
            names[1], user_ids[1],
            names[2], user_ids[2],
            names[3], user_ids[3],
            mmg_id,
        ),
    )
    # /slot 回的是「這個時段的容量、開不開放、劇本叫什麼」，這一句改得動
    # 其中每一樣（序位上限、上下架、名稱），所以要清（2026-09-13 補）。
    slot_cache.clear()
    return True


def create(cur, data: dict) -> int:
    """新增一齣劇本，回傳新的 id。"""
    gm_slots = data.get("gm_slots") or [{"name": None, "user_ids": []} for _ in range(4)]
    _validate_slots(gm_slots)
    if not (data.get("name") or "").strip():
        raise BookingError("劇本名稱不能空白")

    names = [(s.get("name") or "").strip() or None for s in gm_slots]
    user_ids = [list(s.get("user_ids") or []) for s in gm_slots]

    start = _start_for_create(data)
    end = (data.get("end_booking") or "").strip() or None
    _validate_listing(start, end)

    price, cost = _money(data, "price"), _money(data, "booking_cost")
    # 假日的兩個沒送（呼叫端不知道有這兩欄）就跟平日一樣——跟既有劇本遷移
    # 時的回填同一個意思：只有一種價錢的店家，兩欄本來就該相同。
    # 有送、而且是空的，就是真的空（「只填其中一個」是合法的）。
    price_holiday = _money(data, "price_holiday") if "price_holiday" in data else price
    cost_holiday = (_money(data, "booking_cost_holiday")
                    if "booking_cost_holiday" in data else cost)

    cur.execute(
        """
        INSERT INTO mmg
            (name, url, period, ready_time_cost, reset_time_cost,
             price, price_holiday, booking_cost, booking_cost_holiday,
             players, extra_note, waitlist_limit, status, room_id,
             start_booking, end_booking,
             gm1_name, gm1_user, gm2_name, gm2_user,
             gm3_name, gm3_user, gm4_name, gm4_user)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
                %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
        RETURNING id
        """,
        (
            data["name"].strip(), (data.get("url") or "").strip() or None,
            _hours(data, "period"),
            _hours(data, "ready_time_cost", 0.5), _hours(data, "reset_time_cost", 0.5),
            price, price_holiday, cost, cost_holiday,
            data.get("players"), _extra_note(data),
            _capacity(cur, data, default=3), data.get("status", "active"),
            _room_id(cur, data),
            start, end,
            names[0], user_ids[0],
            names[1], user_ids[1],
            names[2], user_ids[2],
            names[3], user_ids[3],
        ),
    )
    slot_cache.clear()  # 同 update()：新劇本也可能佔用同一間包廂的時段
    return cur.fetchone()[0]
