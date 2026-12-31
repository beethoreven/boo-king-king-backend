"""訂場的規則：每位玩家的上限、最遠可以訂到哪天、時間的精度、訂金收足時的撞期。

用自己的劇本與玩家（結束時全部刪掉），不動其他測試共用的那一齣。
"""

from __future__ import annotations

import datetime as dt
import threading
import uuid
from types import SimpleNamespace

import psycopg
import pytest

A = "/v/shop-a"
ORIGIN = {"Origin": "https://shop-a.example.test"}
TIMES = ["10:00", "12:00", "14:00", "16:00", "18:00", "20:00"]


def _auth(token):
    return {**ORIGIN, "Authorization": f"Bearer {token}"}


@pytest.fixture()
def shop(app_module, client, tokens, pg_cluster):
    """A 店（唯一主持人）加一齣每天都開、不收訂金的戲，以及兩位填好資料的玩家。"""
    import tenancy
    from auth_utils import guard, sessions, whitelist
    from db import functions, slot_cache

    url = pg_cluster["shop_a"]
    with tenancy.use("shop-a"), psycopg.connect(url) as conn, conn.cursor() as cur:
        cur.execute("SELECT key, value FROM functions")
        original = dict(cur.fetchall())
        cur.execute(
            "INSERT INTO mmg (name, period, booking_cost, booking_cost_holiday, waitlist_limit,"
            " gm1_name, start_booking) VALUES ('上限測試', 1, 0, 0, 3, '主持', '2020-01-01') RETURNING id"
        )
        mmg = cur.fetchone()[0]
        for weekday in range(7):
            cur.execute("INSERT INTO mmg_weekly_slot (mmg_id, weekday, times) VALUES (%s, %s, %s)",
                        (mmg, weekday, TIMES))
        people = {}
        for key in ("one", "two"):
            cur.execute(
                "INSERT INTO users (email, name, role, line_id, phone) "
                "VALUES (%s, %s, 3, 'line.id', '0912345678') RETURNING id",
                (f"limit-{key}@shop.test", f"玩家{key}"),
            )
            people[key] = SimpleNamespace(
                id=cur.fetchone()[0], token=sessions.create_session(cur, f"limit-{key}@shop.test"))
        conn.commit()
        functions.invalidate()

    def setting(**values):
        with psycopg.connect(url) as conn:
            for key, value in values.items():
                conn.execute("UPDATE functions SET value = %s WHERE key = %s", (str(value), key))
        with tenancy.use("shop-a"):
            functions.invalidate()
            slot_cache.clear()

    def book(person, day, time, *, request_id=None, token=None, **extra):
        return client.post(f"{A}/api/bookings", headers=_auth(token or person.token), json={
            "request_id": request_id or str(uuid.uuid4()), "mmg_id": mmg,
            "session_date": day.isoformat(), "session_time": time, **extra})

    def rows(player_id=None):
        with psycopg.connect(url) as conn:
            return conn.execute(
                "SELECT count(*) FROM booking_record WHERE mmg_id = %s AND (%s::int IS NULL OR player_id = %s)",
                (mmg, player_id, player_id)).fetchone()[0]

    yield SimpleNamespace(url=url, mmg=mmg, one=people["one"], two=people["two"],
                          setting=setting, book=book, rows=rows, client=client)

    setting(**original)
    ids = [p.id for p in people.values()]
    with psycopg.connect(url) as conn:
        conn.execute("DELETE FROM booking_record WHERE mmg_id = %s OR player_id = ANY(%s)", (mmg, ids))
        conn.execute("DELETE FROM mmg WHERE id = %s", (mmg,))
        conn.execute("DELETE FROM sessions WHERE email LIKE 'limit-%%'")
        conn.execute("DELETE FROM abuse_log WHERE user_id = ANY(%s)", (ids,))
        conn.execute("DELETE FROM audit_log WHERE actor_id = ANY(%s)", (ids,))
        conn.execute("DELETE FROM users WHERE id = ANY(%s)", (ids,))
    with tenancy.use("shop-a"):
        whitelist.invalidate()
        guard.reset_rate()
        slot_cache.clear()


def _day(n):
    """n 天之後（台北時間）。"""
    return (dt.datetime.now(dt.timezone(dt.timedelta(hours=8))) + dt.timedelta(days=n)).date()


# ── 每位玩家的上限 ───────────────────────────────────────────────


def test_a_player_can_hold_only_a_few_upcoming_bookings(shop):
    shop.setting(player_max_open=3, player_max_per_hour=50)
    for n in range(3):
        assert shop.book(shop.one, _day(2 + n), "14:00").status_code == 201
    r = shop.book(shop.one, _day(9), "14:00")
    assert r.status_code == 409 and "上限" in r.get_json()["error"]
    assert shop.rows(shop.one.id) == 3, "被拒絕的那一次不能留下東西"
    assert shop.book(shop.two, _day(9), "14:00").status_code == 201, "別人不受影響"


def test_cancelled_and_past_bookings_do_not_count_as_upcoming(shop):
    shop.setting(player_max_open=1, player_max_per_hour=50)
    assert shop.book(shop.one, _day(2), "14:00").status_code == 201
    with psycopg.connect(shop.url) as conn:
        conn.execute("UPDATE booking_record SET status = 'cancelled' WHERE player_id = %s", (shop.one.id,))
    assert shop.book(shop.one, _day(3), "14:00").status_code == 201
    with psycopg.connect(shop.url) as conn:
        conn.execute("UPDATE booking_record SET session_date = '2026-01-05' WHERE player_id = %s "
                     "AND status <> 'cancelled'", (shop.one.id,))
    assert shop.book(shop.one, _day(4), "14:00").status_code == 201


def test_a_player_can_book_only_so_often(shop):
    shop.setting(player_max_open=50, player_max_per_hour=2)
    assert shop.book(shop.one, _day(2), "14:00").status_code == 201
    assert shop.book(shop.one, _day(3), "14:00").status_code == 201
    r = shop.book(shop.one, _day(4), "14:00")
    assert r.status_code == 409 and "一個小時" in r.get_json()["error"]
    assert shop.rows(shop.one.id) == 2


def test_the_same_slot_is_booked_once_per_player(shop):
    assert shop.book(shop.one, _day(2), "14:00").status_code == 201
    r = shop.book(shop.one, _day(2), "14:00")
    assert r.status_code == 409 and "已經預約過" in r.get_json()["error"]
    assert shop.rows(shop.one.id) == 1
    assert shop.book(shop.two, _day(2), "14:00").status_code == 201, "別人照樣可以排在後面"


def test_calendar_and_booking_agree_on_the_last_day(shop):
    shop.setting(booking_max_days=20)
    assert shop.book(shop.one, _day(20), "14:00").status_code == 201
    r = shop.book(shop.one, _day(21), "14:00")
    assert r.status_code == 409 and "20 天內" in r.get_json()["error"]
    av = shop.client.get(f"{A}/api/mmg/{shop.mmg}/availability", headers=_auth(shop.one.token),
                         query_string={"from": _day(0).isoformat(), "to": _day(60).isoformat()}).get_json()
    assert av["last_date"] == _day(20).isoformat() == max(av["days"])
    slot = shop.client.get(f"{A}/api/mmg/{shop.mmg}/slot", headers=_auth(shop.one.token),
                           query_string={"session_date": _day(21).isoformat(), "session_time": "14:00"})
    assert slot.get_json()["is_open"] is False


def test_retrying_the_same_request_returns_the_first_booking(shop):
    shop.setting(player_max_open=1, player_max_per_hour=1)
    key = str(uuid.uuid4())
    first = shop.book(shop.one, _day(2), "14:00", request_id=key)
    again = shop.book(shop.one, _day(2), "14:00", request_id=key)
    assert first.status_code == 201
    assert again.status_code == 200 and again.get_json()["id"] == first.get_json()["id"]
    assert again.get_json()["already_existed"] is True
    assert shop.rows() == 1


def test_a_request_key_belongs_to_the_player_who_made_it(shop):
    key = str(uuid.uuid4())
    mine = shop.book(shop.one, _day(2), "14:00", request_id=key).get_json()
    r = shop.book(shop.two, _day(3), "14:00", request_id=key)
    assert r.status_code == 409
    assert str(mine["id"]) not in r.get_data(as_text=True) and "玩家one" not in r.get_data(as_text=True)
    assert shop.rows() == 1
    assert shop.book(shop.two, _day(3), "14:00", request_id="不是 UUID").status_code == 400


def test_simultaneous_requests_from_one_player_cannot_slip_past_the_limit(shop):
    import tenancy
    from db import bookings

    shop.setting(player_max_open=1, player_max_per_hour=50)
    ready, results = threading.Barrier(4), []

    def one(n):
        with tenancy.use("shop-a"), psycopg.connect(shop.url) as conn, conn.cursor() as cur:
            ready.wait()
            try:
                bookings.create_booking(
                    cur, mmg_id=shop.mmg, player_id=shop.one.id, session_date=_day(2 + n),
                    session_time=dt.time(14, 0), gm_user_ids=[None] * 4)
                conn.commit()
                results.append("ok")
            except bookings.BookingError:
                conn.rollback()
                results.append("refused")

    threads = [threading.Thread(target=one, args=(n,)) for n in range(4)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert sorted(results) == ["ok", "refused", "refused", "refused"]
    assert shop.rows(shop.one.id) == 1


def test_position_follows_who_got_the_slot_first(shop):
    """先開始、但比較晚輪到的那一筆排在後面，不會跟先訂到的人都說自己是第 1 序位。"""
    import tenancy
    from db.bookings import create_booking

    day = _day(3)
    with tenancy.use("shop-a"), psycopg.connect(shop.url) as conn, conn.cursor() as cur:
        cur.execute("SELECT now()")  # 這筆交易從這裡開始，還沒輪到
        first = shop.book(shop.one, day, "14:00")
        assert (first.status_code, first.get_json()["position"]) == (201, 1)
        late = create_booking(cur, mmg_id=shop.mmg, player_id=shop.two.id, session_date=day,
                              session_time=dt.time(14), gm_user_ids=[None] * 4)
        assert late.position == 2


def test_a_confirmed_slot_takes_no_more_bookings(shop):
    """有一組成立之後，容量還有剩也不再收，後台代訂也一樣；那一組取消了才能再訂。"""
    import tenancy
    from admin_utils import bookings_admin
    from db.bookings import REASON_SAME_TIME, BookingError

    def confirmed(status):
        with psycopg.connect(shop.url) as conn:
            conn.execute("UPDATE booking_record SET status = %s WHERE player_id = %s", (status, shop.one.id))

    day = _day(3)
    assert shop.book(shop.one, day, "14:00").status_code == 201
    confirmed("booked")
    r = shop.book(shop.two, day, "14:00")
    assert r.status_code == 409 and "已經被預約" in r.get_json()["error"]
    with tenancy.use("shop-a"), psycopg.connect(shop.url) as conn, conn.cursor() as cur:
        with pytest.raises(BookingError, match="已經被預約") as refused:
            bookings_admin.create(cur, {
                "mmg_id": shop.mmg, "player_id": shop.two.id, "session_date": day,
                "session_time": dt.time(14, 0), "gm_user_ids": [1, None, None, None]})
        assert refused.value.reason == REASON_SAME_TIME
    assert shop.rows() == 1

    confirmed("cancelled")
    assert shop.book(shop.two, day, "14:00").status_code == 201


def test_the_store_itself_is_not_limited(shop, tokens):
    """後台代訂、店家人員用網站或 LINE 訂場，都不套玩家的上限，也不看最遠幾天。"""
    import tenancy
    from admin_utils import bookings_admin
    from line_utils import handler

    shop.setting(player_max_open=1, player_max_per_hour=1, booking_max_days=5)
    with tenancy.use("shop-a"), psycopg.connect(shop.url) as conn, conn.cursor() as cur:
        for n in range(3):          # 後台替同一位客人連訂三場
            bookings_admin.create(cur, {
                "mmg_id": shop.mmg, "player_id": shop.one.id, "session_date": _day(30 + n),
                "session_time": dt.time(14, 0), "status": "gm_reviewed", "gm_user_ids": [1, None, None, None],
                "gm_confirmed": [True, False, False, False]})
        cur.execute("UPDATE users SET line_user_id = 'U-limit-staff' WHERE id = 1")
        for n in range(3):          # LINE：全部掛在下指令的人名下
            reply, result = handler.handle_command(
                cur, f"預訂 上限測試 {_day(40 + n):%Y/%m/%d} 14:00", f"01LIMIT{n}", sender="U-limit-staff")
            assert result is not None, reply
        cur.execute("UPDATE users SET line_user_id = NULL WHERE id = 1")
        conn.commit()
    with psycopg.connect(shop.url) as conn:
        conn.execute("UPDATE users SET line_id = 'x', phone = '0912345678' WHERE id = 1")
    for n in range(3):
        r = shop.book(None, _day(50 + n), "14:00", token=tokens["a_admin"])
        assert r.status_code == 201, r.get_json()


# ── 時間的精度 ───────────────────────────────────────────────────


@pytest.mark.parametrize("bad", ["14:00:30", "14:00:00.5", "14:00+08:00", "14:00Z", "1400", "14", "24:00", 1400])
def test_only_whole_minutes_are_accepted(shop, bad):
    slot = {"session_date": _day(2).isoformat(), "session_time": bad}
    assert shop.book(shop.one, _day(2), bad).status_code == 400
    for path, extra in ((f"{A}/api/mmg/{shop.mmg}/slot", {}),
                        (f"{A}/api/bookings/check-gm", {"mmg_id": shop.mmg, "user_id": 1})):
        r = shop.client.get(path, headers=_auth(shop.one.token), query_string={**slot, **extra})
        assert r.status_code == 400, path
    assert shop.rows() == 0


def test_the_table_itself_refuses_seconds(shop):
    with psycopg.connect(shop.url) as conn, pytest.raises(psycopg.errors.CheckViolation):
        conn.execute(
            "INSERT INTO booking_record (mmg_id, player_id, session_date, session_time, day_type, request_id) "
            "VALUES (%s, %s, '2031-01-01', '14:00:30', 'weekday', %s)",
            (shop.mmg, shop.one.id, str(uuid.uuid4())))


def test_an_old_row_that_breaks_a_new_rule_does_not_stop_the_service(shop, capsys):
    """補上約束之前就有不符合的資料：照樣開得起來，並且說得出是哪張表、幾筆。"""
    import tenancy
    from db import schema

    with tenancy.use("shop-a"), psycopg.connect(shop.url) as conn, conn.cursor() as cur:
        try:
            cur.execute("ALTER TABLE booking_record DROP CONSTRAINT booking_record_whole_minute")
            cur.execute(
                "INSERT INTO booking_record (mmg_id, player_id, session_date, session_time, day_type, request_id) "
                "VALUES (%s, %s, '2031-01-01', '14:00:30', 'weekday', %s)",
                (shop.mmg, shop.one.id, str(uuid.uuid4())))
            schema.ensure_schema(cur)
            cur.execute("SELECT count(*) FROM pg_constraint WHERE conname = 'booking_record_whole_minute'")
            assert cur.fetchone()[0] == 0
            out = capsys.readouterr().out
            assert "shop-a" in out and "booking_record 有 1 筆" in out

            cur.execute("UPDATE booking_record SET session_time = '14:00' WHERE mmg_id = %s", (shop.mmg,))
            schema.ensure_schema(cur)
            cur.execute("SELECT count(*) FROM pg_constraint WHERE conname = 'booking_record_whole_minute'")
            assert cur.fetchone()[0] == 1, "資料修好之後，下一次開機就會加上"
        finally:
            conn.rollback()


# ── 訂金收足時的撞期 ─────────────────────────────────────────────


def _awaiting_deposit(cur, shop, player, day, time):
    from db import bookings
    r = bookings.create_booking(
        cur, mmg_id=shop.mmg, player_id=player.id, session_date=day, session_time=time,
        gm_user_ids=[None] * 4)
    assert bookings.get_booking(cur, r.id)["status"] == "gm_reviewed"
    return r.id


@pytest.mark.parametrize("second_time, reason", [
    (dt.time(16, 0), "已經有《上限測試》"),        # 同一位主持人，前一場還沒收完
    (dt.time(14, 0), "這個時段已經有成立的預約"),   # 同一個時段的第二組
])
def test_a_paid_deposit_does_not_confirm_a_clashing_session(shop, second_time, reason):
    import tenancy
    from admin_utils import bookings_admin
    from db import bookings
    from tests.test_admin_transitions import _admin_data

    with tenancy.use("shop-a"), psycopg.connect(shop.url) as conn, conn.cursor() as cur:
        cur.execute("UPDATE mmg SET booking_cost = 500, booking_cost_holiday = 500, period = 3 WHERE id = %s",
                    (shop.mmg,))
        first = _awaiting_deposit(cur, shop, shop.one, _day(6), dt.time(14, 0))
        second = _awaiting_deposit(cur, shop, shop.two, _day(6), second_time)

        notices = []
        bookings_admin.update(cur, first, _admin_data(cur, first, deposit=500), notices=notices)
        assert bookings.get_booking(cur, first)["status"] == "booked" and notices == []

        bookings_admin.update(cur, second, _admin_data(cur, second, deposit=500), notices=notices)
        after = bookings.get_booking(cur, second)
        assert after["status"] == "gm_reviewed", "撞到已經成立的場次，不能自動成立"
        assert after["deposit"] == 500, "錢是真的收到的，要記下來"
        assert len(notices) == 1 and reason in notices[0]

        # 管理員看過之後自己決定讓它成立
        bookings_admin.update(cur, second, _admin_data(cur, second, status="booked"))
        assert bookings.get_booking(cur, second)["status"] == "booked"
        conn.rollback()


def test_the_admin_is_told_why_it_was_not_confirmed(shop, tokens):
    from tests.test_admin_transitions import _admin_data
    import tenancy

    with psycopg.connect(shop.url) as conn:
        conn.execute("UPDATE mmg SET booking_cost = 500, booking_cost_holiday = 500 WHERE id = %s", (shop.mmg,))
    ids = [shop.book(p, _day(6), "14:00").get_json()["id"] for p in (shop.one, shop.two)]
    for n, booking_id in enumerate(ids):
        with tenancy.use("shop-a"), psycopg.connect(shop.url) as conn, conn.cursor() as cur:
            data = _admin_data(cur, booking_id, deposit=500)
        data.update(session_date=data["session_date"].isoformat(), session_time=data["session_time"].strftime("%H:%M"))
        r = shop.client.put(f"{A}/api/admin/bookings/{booking_id}", headers=_auth(tokens["a_admin"]), json=data)
        body = r.get_json()
        assert r.status_code == 200
        assert (body["item"]["status"], len(body["notices"])) == (("booked", 0) if n == 0 else ("gm_reviewed", 1))


# ── 取消某人所有未開演的預約 ─────────────────────────────────────


def test_an_admin_can_cancel_everything_a_player_has_upcoming(shop, tokens):
    shop.setting(player_max_open=10, player_max_per_hour=10)
    for n in range(3):
        assert shop.book(shop.one, _day(2 + n), "14:00").status_code == 201
    assert shop.book(shop.two, _day(2), "14:00").status_code == 201
    with psycopg.connect(shop.url) as conn:
        conn.execute("UPDATE booking_record SET session_date = '2026-01-05' "
                     "WHERE player_id = %s AND session_date = %s", (shop.one.id, _day(4)))

    path = f"{A}/api/admin/users/{shop.one.id}/cancel-bookings"
    assert shop.client.post(path, headers=_auth(shop.two.token)).status_code == 403
    r = shop.client.post(path, headers=_auth(tokens["a_admin"]))
    assert r.status_code == 200 and r.get_json() == {"cancelled": 2}, "已經過去的那一場不動"
    with psycopg.connect(shop.url) as conn:
        live = conn.execute("SELECT player_id FROM booking_record WHERE mmg_id = %s AND status <> 'cancelled' "
                            "AND session_date > '2026-06-01'", (shop.mmg,)).fetchall()
        assert live == [(shop.two.id,)]
        assert conn.execute("SELECT target FROM audit_log WHERE action = 'booking.cancel_all' AND result = 'ok' "
                            "ORDER BY id DESC LIMIT 1").fetchone() == (str(shop.one.id),)
    assert shop.client.post(path, headers=_auth(tokens["a_admin"])).get_json() == {"cancelled": 0}
    assert shop.client.post(f"{A}/api/admin/users/999999/cancel-bookings",
                            headers=_auth(tokens["a_admin"])).status_code == 400
