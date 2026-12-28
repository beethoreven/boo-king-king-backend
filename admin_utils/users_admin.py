"""
管理員介面「使用者管理」的資料存取層。

「有沒有真的改到東西」由這一層判斷（同 mmg_admin 的說明）。
"""

from __future__ import annotations

import re

from auth_utils import guard, sessions, whitelist
from auth_utils.contact import LABELS
from auth_utils.user_status import effective_status_sql, is_last_active_admin
from db import roles
from db.bookings import BookingError

EDITABLE = ("email", "name", "role", "status", "line_id", "phone")
# 管理員在編輯畫面能選的狀態。
#
# ★ "banned" 一定要在裡面，即使它主要是系統判定的結果。
#   不放的話，一個已經被停權的帳號在編輯畫面上無法存檔——下拉裡沒有
#   對應的選項，畫面會顯示「啟用」（說謊），而送出去的仍是 banned，
#   後端回一句「未知的狀態」。管理員連改個電話都做不到，而且看不出原因。
#
#   開放之後也多了一個實際用途：店家自己看到有人在亂搞，可以直接掛上
#   「因異常行為停權」那個對外訊息，而不必等系統累積到門檻。
#
# ★ "deactive" 與 "banned" 是兩件事，標籤上也要分得開：
#     deactive  店家的決定。沒有到期這回事。
#     banned    異常行為。系統判的有到期時間，人工判的沒有（見 update）。
SELECTABLE_STATUSES = ("active", "deactive", "banned")

# 稱呼、LINE ID、電話最多幾個字，跟資料表的約束同一個數字（db/schema.py 的
# users_contact_length）。後台不管格式（客人留的可能是市話、分機），只看長度。
CONTACT_MAX = 100

# ★ 角色名稱不再寫在這裡，改由 db/roles.py 從 roles 表讀（帶快取）。
#   原本這裡、schema 的 CHECK、seed_demo、前端下拉各有一份，改一個地方要
#   記得改另外三個，而漏掉的那個不會報錯，只會讓同一個角色在不同畫面上
#   顯示不一樣的字。


def _check_lengths(data: dict) -> None:
    for key, label in LABELS.items():
        if len(str(data.get(key) or "").strip()) > CONTACT_MAX:
            raise BookingError(f"{label}最多 {CONTACT_MAX} 個字")


# 只看大概的樣子，擋的是打錯。這個信箱能不能用，要等對方用它的 Google 帳號登入才知道。
_EMAIL_SHAPE = re.compile(r"[^@\s]+@[^@\s]+\.[^@\s]+")


def _email(cur, data: dict, *, user_id: int | None = None) -> str:
    """取出登入用的 email：必填、像信箱、不能跟別人重複。user_id 是正在修改的那一位。"""
    email = (data.get("email") or "").strip().lower()
    if not email:
        raise BookingError("email 不能空白")
    if not _EMAIL_SHAPE.fullmatch(email):
        raise BookingError(f"「{email}」不是信箱的格式")
    cur.execute("SELECT 1 FROM users WHERE lower(email) = %s AND id IS DISTINCT FROM %s", (email, user_id))
    if cur.fetchone():
        raise BookingError(f"email {email} 已經存在")
    return email


def _row_to_dict(cur, row) -> dict:
    return {
        "id": row[0], "email": row[1], "name": row[2],
        "role": row[3], "role_label": roles.label(cur, row[3]),
        "status": row[4], "line_id": row[5], "phone": row[6],
        # 停權相關。管理員的清單要在名字旁邊標「因異常行為停權至 X 月 X 日」，
        # 沒有到期時間就顯示不出「還要多久」，管理員會不必要地手動解除。
        "banned_until": row[7].isoformat() if row[7] else None,
        "abuse_point": row[8],
    }


# status 是**當下生效的**狀態（停權到期就是 active），不是欄位裡存的字。
# 直接讀欄位的話，到期的人在清單上仍標「異常停權」、編輯時「啟用 → 停用」
# 也認不出來（踢不下線），見 auth_utils/user_status.py。
_COLUMNS = (
    f"id, email, name, role, {effective_status_sql()}, line_id, phone, "
    "banned_until, abuse_point"
)


def list_all(cur) -> list[dict]:
    cur.execute(f"SELECT {_COLUMNS} FROM users ORDER BY id")
    return [_row_to_dict(cur, r) for r in cur.fetchall()]


def get(cur, user_id: int) -> dict | None:
    cur.execute(f"SELECT {_COLUMNS} FROM users WHERE id = %s", (user_id,))
    row = cur.fetchone()
    return _row_to_dict(cur, row) if row else None


def update(cur, user_id: int, data: dict) -> bool:
    """更新一個使用者。回傳這次呼叫是否真的改到任何欄位。

    email 是登入身分：Google 登入回傳的 email 拿來比對 users.email，
    改掉之後那個人就登不進來，而且他自己無法修復（要再找管理員改回去）。
    後端這裡不擋——管理員有正當理由要改（例如對方換了 Google 帳號）——
    但前端必須在欄位下方常駐提示，並在儲存時跳對話框二次確認。
    """
    current = get(cur, user_id)
    if current is None:
        raise BookingError(f"使用者 id={user_id} 不存在")

    _check_lengths(data)
    email = _email(cur, data, user_id=user_id)
    # 合法的角色由 roles 表決定，不寫死。往 roles 加一列新角色就會自動被
    # 接受——不用回來改這裡（漏改的症狀是「資料庫說可以、程式說不行」）。
    if data.get("role") not in roles.all_roles(cur):
        raise BookingError(f"未知的角色「{data.get('role')}」")
    if data.get("status") not in SELECTABLE_STATUSES:
        raise BookingError(f"未知的狀態「{data.get('status')}」")

    new = {
        "email": email,
        "name": (data.get("name") or "").strip() or None,
        "role": data["role"],
        "status": data["status"],
        "line_id": (data.get("line_id") or "").strip() or None,
        "phone": (data.get("phone") or "").strip() or None,
    }
    if all(new[k] == current[k] for k in EDITABLE):
        return False
    if (new["role"], new["status"]) != (1, "active") and is_last_active_admin(cur, user_id):
        raise BookingError("他是唯一一位啟用中的管理員，不能降級、停用或停權。請先讓另一個人成為管理員")

    cur.execute(
        "UPDATE users SET email = %s, name = %s, role = %s, status = %s, "
        "line_id = %s, phone = %s WHERE id = %s",
        (new["email"], new["name"], new["role"], new["status"],
         new["line_id"], new["phone"], user_id),
    )

    # 改了登入 email：Google 帳號的綁定清掉，新舊兩個 email 名下的 session 都撤銷。
    #
    # ★ 綁定要清：新的 email 通常是另一個 Google 帳號（管理員改它最常見的理由就是
    #   對方換了 Google 帳號），不清的話他用新 email 登入會因為編號對不上被擋下。
    #   新的 email 下次登入時再記（見 db/schema.py 的 google_sub）。
    # ★ 舊 email 的 session 要撤銷：那幾張解析出來是舊 email，已經沒有對應的帳號，
    #   前端會把他當成還沒註冊、給他註冊表單。之後只要舊 email 又有了帳號（他自己
    #   再註冊一次，或那個信箱換了主人、新主人來註冊），那幾張 session 就直接變成
    #   那個帳號的，連 Google 都不用再登入一次。
    # ★ 新 email 的 session 也要撤銷：那幾張是新 email 還沒有帳號時登入拿到的，登入的
    #   不一定是這個帳號的主人；不撤銷的話，它們現在就是這個帳號的 session，完全沒比對
    #   過 Google 帳號。撤銷之後要重新登入，那時記下的才是這個帳號的 Google 帳號。
    # ★ 比的是轉成小寫的 email：資料庫裡存的有大寫（不是經過這裡存的）的話，這次存檔
    #   會順手改成小寫，那不算換了 email。
    if new["email"] != current["email"].strip().lower():
        cur.execute("UPDATE users SET google_sub = NULL WHERE id = %s", (user_id,))
        sessions.delete_sessions_for_email(cur, current["email"])
        sessions.delete_sessions_for_email(cur, new["email"])

    # 帳號從啟用轉成停用時，主動撤銷它名下所有 session。
    #
    # 光刪 session
    # 是無效的，對方可以立刻重新登入。/auth/login 走的是同一支有 30 秒
    # 快取的權限查詢，命中時仍然回「active」，於是又拿到新 session、
    # 繞回原點。兩件事一定要一起做：
    #   1. 刪 session —— 把人踢下線
    #   2. 清授權快取 —— 否則他立刻就能重新登入
    #
    # （boo-king-king 的 /auth/login 另外用 fresh=True 跳過快取，本身
    # 已經擋得住這條路；這裡清快取是第二層保險，也讓其他讀快取的
    # 路徑立即反映停用。）
    #
    # 只在「active -> deactive」這個轉換上做，不是「只要 status 是
    # deactive 就做」——後者會讓管理員每次編輯一個早就停用的帳號
    # （改個名字之類）都重跑一次無意義的 DELETE。也不對所有 update
    # 做：改名字、升級角色不該把人踢下線（降級另外處理，見最後一段）。
    # 管理員把系統判定的停權改回「啟用」＝解除停權。
    #
    # ★ 點數一定要一起歸零。只改狀態的話，對方下一次違規會立刻跳回門檻
    #   以上被重新停權——管理員會覺得解了個寂寞，而且找不到原因。
    if current["status"] == "banned" and new["status"] == "active":
        guard.clear_points(cur, user_id)

    # 管理員手動掛上停權。
    #
    # ★ 一律是無限期（banned_until = NULL）。「幾分鐘後自動解除」是累進
    #   機制的概念——人工判斷沒有那個東西，解除的時機就是管理員自己決定
    #   要解的時候。判定端把 NULL 當成永不到期（見 whitelist._fetch_user）。
    #
    # ★ 只在「不是 banned → banned」這個轉換上做。已經是 banned 的帳號被
    #   編輯（改個電話之類）不能走到這裡，否則會把系統原本排定的到期時間
    #   洗成 NULL，把一個五分鐘的停權變成永久的。
    if current["status"] != "banned" and new["status"] == "banned":
        cur.execute("UPDATE users SET banned_until = NULL WHERE id = %s", (user_id,))
        sessions.delete_sessions_for_email(cur, new["email"])
        whitelist.invalidate(new["email"])
        whitelist.invalidate(current["email"])

    if current["status"] == "active" and new["status"] == "deactive":
        sessions.delete_sessions_for_email(cur, new["email"])
        # 舊 email 跟新 email 都要清：快取是用 email 當鍵，這次呼叫
        # 如果同時改了 email，只清一個會漏掉另一個。
        whitelist.invalidate(new["email"])
        whitelist.invalidate(current["email"])
    elif new["email"] != current["email"] or new["role"] != current["role"]:
        # 改了 email 或角色，快取裡的舊資料要作廢，否則最多 30 秒內
        # 權限判斷還是用舊值。
        whitelist.invalidate(new["email"])
        whitelist.invalidate(current["email"])

    # 降級（角色的數字變大＝權限變小）：把他名下的 session 全部刪掉，要重新登入。
    #
    # ★ 只清權限快取不夠：快取是每個 gunicorn worker 各一份，上面只清得到處理這個
    #   請求的那一個，別的 worker 最多還會用舊的角色 30 秒（whitelist 的快取時間）——
    #   被拿掉管理員權限的人，這段時間裡在別的 worker 上仍然是管理員。session 刪掉
    #   之後，別的 worker 最慢在 token 的解析快取過期時（3 秒，見 sessions.py）就查
    #   不到這張 token；重新登入時查的是資料庫，拿到的就是新的角色。
    # ★ 只對降級做。升級晚幾十秒生效沒有風險，不必讓人重新登入。
    if new["role"] > current["role"]:
        sessions.delete_sessions_for_email(cur, current["email"])
        if new["email"] != current["email"]:
            sessions.delete_sessions_for_email(cur, new["email"])

    return True


def create(cur, data: dict) -> int:
    """管理員從管理介面新增使用者，回傳新 id。

    玩家也可以自己註冊（app.py 的 /auth/register）；這裡給的是店家要先把人加進來、
    或要直接指定角色的情況。
    """
    _check_lengths(data)
    email = _email(cur, data)
    # 合法的角色由 roles 表決定，不寫死。往 roles 加一列新角色就會自動被
    # 接受——不用回來改這裡（漏改的症狀是「資料庫說可以、程式說不行」）。
    if data.get("role") not in roles.all_roles(cur):
        raise BookingError(f"未知的角色「{data.get('role')}」")
    status = data.get("status", "active")
    if status not in SELECTABLE_STATUSES:
        raise BookingError(f"未知的狀態「{status}」")

    cur.execute(
        "INSERT INTO users (email, name, role, status, line_id, phone) "
        "VALUES (%s, %s, %s, %s, %s, %s) RETURNING id",
        (
            email,
            (data.get("name") or "").strip() or None,
            data["role"],
            status,
            (data.get("line_id") or "").strip() or None,
            (data.get("phone") or "").strip() or None,
        ),
    )
    user_id = cur.fetchone()[0]
    # 這個 email 在還沒有帳號時登入拿到的 session 全部撤銷：登入的不一定是管理員要開
    # 帳號給的那個人，不撤銷的話它們現在就是這個帳號的 session，沒比對過 Google 帳號
    # （理由見 auth_utils/sessions.py 的「帳號有了主人之後」）。本人的話再登入一次就好。
    sessions.delete_sessions_for_email(cur, email)
    return user_id
