"""管理員的內部備註（booking_record.note）不回給預訂的玩家。

玩家下單時不會寫這一欄，只有管理員在後台填，內容可能是只給店家看的事。
玩家看得到自己預約的地方有三個，都不能帶著它：

  - 「我預訂的場次」的頁籤清單、行事曆某一天的清單
  - 預約細節（/api/bookings/<id>/detail）：預訂者本人讀得到這一支
  - 送出預約的回應：重送同一個 request_id 時，回的是已經存在的那一筆

管理員與被指定的主持人照舊看得到。檢查方式是在整個回應的原文裡找備註的文字，
不只是看 note 這個鍵——換個欄位名字帶出去一樣算外流。
"""

from __future__ import annotations

import uuid

import psycopg
import pytest

NOTE = "只給店家看的內部備註"
DAY = "2031-06-06"


def _auth(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


def _user(url: str, email: str, role: int) -> tuple[int, str]:
    """B 店新建（或重設）一個聯絡資料齊全的帳號，回傳 (編號, 登入憑證)。"""
    import tenancy
    from auth_utils import sessions

    with tenancy.use("shop-b"), psycopg.connect(url) as conn, conn.cursor() as cur:
        cur.execute(
            "INSERT INTO users (email, name, role, line_id, phone) VALUES (%s, %s, %s, 'line', '0900') "
            "ON CONFLICT (email) DO UPDATE SET role = EXCLUDED.role, status = 'active' RETURNING id",
            (email, email.split("@")[0], role),
        )
        uid = cur.fetchone()[0]
        token = sessions.create_session(cur, email)
        conn.commit()
    return uid, token


@pytest.fixture(scope="module")
def booking(tokens, pg_cluster) -> dict:
    """B 店（指定主持人模式）一筆管理員寫了備註的預約。整個檔案共用這一筆。"""
    url = pg_cluster["shop_b"]
    gm, gm_token = _user(url, "note-gm@shop.test", 2)
    player, player_token = _user(url, "note-player@shop.test", 3)
    request_id = str(uuid.uuid4())
    with psycopg.connect(url) as conn:
        bid = conn.execute(
            "INSERT INTO booking_record (mmg_id, player_id, session_date, session_time, day_type,"
            " status, gm1_user_id, gm1_confirmed, request_id, note)"
            " VALUES (1, %s, %s, '15:00', 'weekday', 'gm_confirm', %s, false, %s, %s) RETURNING id",
            (player, DAY, gm, request_id, NOTE),
        ).fetchone()[0]
        capacity = conn.execute("SELECT waitlist_limit FROM mmg WHERE id = 1").fetchone()[0]
        conn.commit()
    return {"id": bid, "request_id": request_id, "gm": gm, "gm_token": gm_token,
            "player_token": player_token, "capacity": capacity}


def _assert_no_note(response):
    assert response.status_code == 200, response.get_json()
    assert NOTE not in response.get_data(as_text=True)


def test_player_lists_leave_the_note_out(client, booking):
    r = client.get(f"/v/shop-b/api/bookings/mine/date/{DAY}", headers=_auth(booking["player_token"]))
    _assert_no_note(r)
    (item,) = [i for i in r.get_json()["items"] if i["id"] == booking["id"]]
    assert "note" not in item
    # 拿掉一欄會讓後面每一欄的位置往前移，順便確認其他欄位沒有錯位。
    assert item["session_time"] == "15:00"
    assert item["position"] == 1
    assert item["gm_names"] == ["note-gm"]
    assert item["waitlist_limit"] == booking["capacity"]
    assert item["day_type"] == "weekday"

    r = client.get("/v/shop-b/api/bookings/mine/tab/gm_confirm", headers=_auth(booking["player_token"]))
    _assert_no_note(r)
    assert any(i["id"] == booking["id"] for i in r.get_json()["items"])


def test_detail_hides_the_note_from_the_booker_but_not_from_staff(client, tokens, booking):
    path = f"/v/shop-b/api/bookings/{booking['id']}/detail"

    r = client.get(path, headers=_auth(booking["player_token"]))
    _assert_no_note(r)
    body = r.get_json()
    assert "note" not in body
    assert body["player"]["name"] == "note-player"   # 自己的資料照常看得到

    for token in (booking["gm_token"], tokens["b_owner"]):   # 被指定的主持人、管理員
        r = client.get(path, headers=_auth(token))
        assert r.status_code == 200, r.get_json()
        assert r.get_json()["note"] == NOTE


def test_resubmitting_a_booking_does_not_return_the_note(client, booking, monkeypatch):
    """重送同一個 request_id：後端回的是已經存在、管理員寫過備註的那一筆。

    真的重送要先有一個開放預約的時段（排程、上架），這裡直接讓 create_booking
    回報「這個 request_id 先前就成功過」，其餘照正式的路徑走。
    """
    from db import bookings as bookings_db

    monkeypatch.setattr(bookings_db, "create_booking", lambda cur, **kw: bookings_db.BookingResult(
        id=booking["id"], position=1, already_existed=True, capacity=booking["capacity"]))
    r = client.post("/v/shop-b/api/bookings", headers=_auth(booking["player_token"]), json={
        "request_id": booking["request_id"], "mmg_id": 1, "session_date": DAY,
        "session_time": "15:00", "gm_user_ids": [booking["gm"], None, None, None],
    })
    _assert_no_note(r)
    body = r.get_json()
    assert body["id"] == booking["id"] and body["already_existed"] is True
    assert "note" not in body
