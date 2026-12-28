"""使用者自己的資料：讀取、修改、刪除帳號。

跟 admin_utils/users_admin.py 分開，因為兩者能做的事不同：管理員可以改
角色與狀態、可以改別人的；這裡只能改自己的聯絡資料，而且改不到權限。
共用一支函式再用參數區分「是不是管理員」，那個參數遲早會有人傳錯。
"""

from __future__ import annotations

from auth_utils import whitelist
from auth_utils.contact import CONTACT_FIELDS, ContactInvalid, text, validate
from auth_utils.user_status import is_last_active_admin
from db import slot_cache


def has_complete_contact(user: dict) -> bool:
    return all((user.get(f) or "").strip() for f in CONTACT_FIELDS)


def get(cur, user_id: int) -> dict | None:
    cur.execute(
        "SELECT id, email, name, role, status, line_id, phone FROM users WHERE id = %s",
        (user_id,),
    )
    row = cur.fetchone()
    if row is None:
        return None
    return {
        "id": row[0], "email": row[1], "name": row[2], "role": row[3],
        "status": row[4], "line_id": row[5], "phone": row[6],
    }


def update(cur, user_id: int, data: dict) -> dict:
    """改自己的聯絡資料，回傳更新後的資料。

    ★ 只碰 name / line_id / phone。email 是登入身分、role 是權限、status
      是管理員的決定——這三個從這裡碰得到，就等於開了一條讓任何人自己
      升權、或自己解除停權的路。
    """
    errors = validate(data)
    if errors:
        raise ContactInvalid(errors)

    def clean(key):
        return text(data, key) or None

    cur.execute(
        "UPDATE users SET name = %s, line_id = %s, phone = %s WHERE id = %s",
        (clean("name"), clean("line_id"), clean("phone"), user_id),
    )
    user = get(cur, user_id)
    whitelist.invalidate(user["email"])
    return user


class DeleteRefused(Exception):
    """現在不能刪帳號。訊息是給使用者看的，code 給前端分辨。"""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


def delete_self(cur, user_id: int) -> int:
    """刪除自己的帳號，回傳順帶取消了幾筆預約。

    ★ 不是真的 DELETE 那一列。booking_record.player_id 參照 users，硬刪
      會讓既有預約的外鍵斷掉；而且店家仍然需要知道那些場次存在過。
      做法是清掉個資、把 status 改成 deleted——那一列還在，但已經不是
      一個可以登入的帳號了。

    還有 booked 場次時拒絕：那是已經談定、店家可能已經備料的場次，不該
    由使用者單方面按一個鍵就讓它變成無主的。其餘還沒定案的
    （gm_confirm / gm_reviewed）在刪除時一併取消——人都走了，沒有理由讓
    它們繼續佔著容量。ended 與 cancelled 是終點，不動。
    """
    cur.execute(
        "SELECT COUNT(*) FROM booking_record WHERE player_id = %s AND status = 'booked'",
        (user_id,),
    )
    if cur.fetchone()[0] > 0:
        raise DeleteRefused("has_active_bookings",
                            "你尚有未進行的場次，請與店家聯繫，或場次結束後再刪除")

    # 指定給他主持的也一樣：人走了，那幾場就沒有人帶，而排班畫面上看不出來。
    cur.execute(
        "SELECT EXISTS (SELECT 1 FROM booking_record "
        " WHERE %s IN (gm1_user_id, gm2_user_id, gm3_user_id, gm4_user_id) "
        "   AND status NOT IN ('ended', 'cancelled'))",
        (user_id,),
    )
    if cur.fetchone()[0]:
        raise DeleteRefused("has_gm_sessions",
                            "還有場次指定由你主持，請先找管理員改派，或等場次結束後再刪除")
    if is_last_active_admin(cur, user_id):
        raise DeleteRefused("last_admin", "你是唯一一位管理員，請先讓另一個人成為管理員")

    cur.execute(
        "UPDATE booking_record SET status = 'cancelled' "
        "WHERE player_id = %s AND status NOT IN ('booked', 'ended', 'cancelled')",
        (user_id,),
    )
    cancelled = cur.rowcount

    cur.execute("SELECT email FROM users WHERE id = %s", (user_id,))
    row = cur.fetchone()
    email = row[0] if row else None

    # Google 帳號的編號（google_sub）也一起清：已刪除的帳號登不進來，留著沒有用途。
    cur.execute(
        "UPDATE users SET name = NULL, line_id = NULL, phone = NULL, google_sub = NULL, "
        "status = 'deleted' WHERE id = %s",
        (user_id,),
    )
    # 店家人員綁定 LINE 用的編號（line_user_id）也清掉：留著的話，這個 LINE 帳號照樣收得到
    # 推播。★ 只有開過 LINE 的店才有這一欄（見 db/schema.py 的 _ensure_line），所以看的是
    #   「欄位在不在」，不是「現在開著沒」：開過又關掉的店，欄位跟值都還在，一樣要清。
    cur.execute(
        "SELECT 1 FROM information_schema.columns "
        "WHERE table_schema = current_schema() AND table_name = 'users' "
        "AND column_name = 'line_user_id'"
    )
    if cur.fetchone() is not None:
        cur.execute("UPDATE users SET line_user_id = NULL WHERE id = %s", (user_id,))
    if email:
        whitelist.invalidate(email)
    # 上面那句 UPDATE 把這個人未成立的場次全取消了，等於某些時段空出位子。
    # 這條路同樣沒有走 db/bookings.py 的寫入函式（2026-09-13 補上）。
    slot_cache.clear()
    return cancelled
