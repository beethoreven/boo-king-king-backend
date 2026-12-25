"""擋下一個請求要比服務一個請求便宜，而且一家店忙起來不能拖住別家店。"""

from __future__ import annotations

import base64
import hashlib
import hmac
import threading
import time

import psycopg
import pytest

A, B = "/v/shop-a", "/v/shop-b"


def _auth(token, store="shop-a"):
    return {"Authorization": f"Bearer {token}", "Origin": f"https://{store}.example.test"}


@pytest.fixture()
def person(app_module, tokens, pg_cluster):
    """一位只給這個檔案用的玩家。"""
    import tenancy
    from auth_utils import burst, guard, sessions, whitelist

    url = pg_cluster["shop_a"]
    burst.reset()
    with tenancy.use("shop-a"), psycopg.connect(url) as conn, conn.cursor() as cur:
        cur.execute("INSERT INTO users (email, name, role) VALUES ('cheap@shop.test', '某人', 3) RETURNING id")
        user_id = cur.fetchone()[0]
        token = sessions.create_session(cur, "cheap@shop.test")
        conn.commit()

    class Person:
        id, email = user_id, "cheap@shop.test"

        def __init__(self):
            self.token, self.url = token, url

        def rows(self, sql, *params):
            with psycopg.connect(url) as conn:
                return conn.execute(sql, params).fetchall()

    yield Person()
    with psycopg.connect(url) as conn:
        for sql in ("DELETE FROM abuse_log WHERE user_id = %s", "DELETE FROM audit_log WHERE actor_id = %s",
                    "DELETE FROM users WHERE id = %s"):
            conn.execute(sql, (user_id,))
        conn.execute("DELETE FROM sessions WHERE email = 'cheap@shop.test'")
    burst.reset()
    with tenancy.use("shop-a"):
        whitelist.invalidate()
        guard.reset_rate()


@pytest.fixture()
def connections(monkeypatch):
    """數這段期間開了幾條資料庫連線。"""
    opened = []
    real = psycopg.connect

    def counting(*args, **kwargs):
        opened.append(1)
        return real(*args, **kwargs)

    from db import connection
    monkeypatch.setattr(connection.psycopg, "connect", counting)
    return opened


# ── 被擋下的請求不會每一次都開連線 ───────────────────────────────


def test_over_the_rate_limit(client, person, connections, monkeypatch):
    from auth_utils import guard
    monkeypatch.setattr(guard, "RATE_LIMIT_PER_MINUTE", 1)
    assert client.get(f"{A}/api/me", headers=_auth(person.token)).status_code == 200
    connections.clear()
    for _ in range(50):
        assert client.get(f"{A}/api/me", headers=_auth(person.token)).status_code == 429
    assert len(connections) < 5


def test_not_allowed(client, person, connections):
    client.get(f"{A}/api/me", headers=_auth(person.token))
    connections.clear()
    for _ in range(50):
        assert client.get(f"{A}/api/admin/users", headers=_auth(person.token)).status_code == 403
    assert len(connections) < 5


def test_signed_out_token(client, person, connections):
    assert client.post(f"{A}/auth/logout", headers=_auth(person.token)).status_code == 200
    connections.clear()
    for path, method in ((f"{A}/api/me", client.get), (f"{A}/auth/status", client.get)):
        for _ in range(50):
            assert method(path, headers=_auth(person.token)).status_code == 401
    assert len(connections) <= 1


def test_signing_out_again_and_again(client, person, connections):
    codes = [client.post(f"{A}/auth/logout", headers=_auth(person.token)).status_code for _ in range(50)]
    assert codes[0] == 200 and codes[-1] == 429
    assert len(connections) <= 2


def test_a_new_sign_in_is_not_confused_with_an_old_token(client, app_module, person):
    """舊的那一張記成「不在了」，新發的照常能用。"""
    import tenancy
    from auth_utils import sessions

    client.post(f"{A}/auth/logout", headers=_auth(person.token))
    assert client.get(f"{A}/api/me", headers=_auth(person.token)).status_code == 401
    with tenancy.use("shop-a"), psycopg.connect(person.url) as conn, conn.cursor() as cur:
        fresh = sessions.create_session(cur, person.email)
        conn.commit()
    assert client.get(f"{A}/api/me", headers=_auth(fresh)).status_code == 200


# ── 次數最後要對，加點不能少 ─────────────────────────────────────


def test_counts_are_written_when_someone_looks(client, tokens, person):
    client.get(f"{A}/api/me", headers=_auth(person.token))
    for _ in range(7):
        client.get(f"{A}/api/bookings/mine/tab/booked?start=abc", headers=_auth(person.token))
    assert person.rows("SELECT hits FROM abuse_log WHERE user_id = %s", person.id) == [(1,)]
    r = client.get(f"{A}/api/admin/abuse?user_id={person.id}", headers=_auth(tokens["a_admin"]))
    assert [i["hits"] for i in r.get_json()["items"]] == [7]
    assert person.rows("SELECT abuse_point FROM users WHERE id = %s", person.id) == [(2,)], "一陣只加一次點"


def test_counts_left_over_ride_along_with_the_next_request(client, tokens, person, monkeypatch):
    import tenancy
    from auth_utils import burst, whitelist

    client.get(f"{A}/api/me", headers=_auth(person.token))
    for _ in range(4):
        client.get(f"{A}/api/bookings/mine/tab/booked?start=abc", headers=_auth(person.token))
    monkeypatch.setattr(burst, "WINDOW_SECONDS", 0.0)      # 這一陣過去了
    with tenancy.use("shop-a"):
        whitelist.invalidate()                              # 讓下一個請求真的去查身分
    client.get(f"{A}/api/me", headers=_auth(tokens["a_admin"]))
    assert person.rows("SELECT hits FROM abuse_log WHERE user_id = %s", person.id) == [(4,)]


def test_going_on_past_the_window_is_a_new_offence(app_module, person):
    """不間斷地持續超過 5 分鐘：開新的一列、再加一次點（窗口看第一次發生的時間）。"""
    import tenancy
    from auth_utils import guard

    with tenancy.use("shop-a"), psycopg.connect(person.url) as conn, conn.cursor() as cur:
        try:
            first, row = guard.record(cur, person.id, guard.KIND_RATE_LIMIT, "/x", None)
            assert first["total"] == 1
            assert guard.record(cur, person.id, guard.KIND_RATE_LIMIT, "/x", None) == (None, row)
            cur.execute("UPDATE abuse_log SET first_at = first_at - interval '5 minutes' WHERE id = %s", (row,))
            again, new_row = guard.record(cur, person.id, guard.KIND_RATE_LIMIT, "/x", None)
            assert again["total"] == 2 and new_row != row
        finally:
            conn.rollback()


def test_the_window_starts_after_the_row_is_written(app_module, person, monkeypatch):
    """記憶體這邊的 5 分鐘到了，資料庫那一列一定也滿 5 分鐘：起算點是寫好之後。"""
    import tenancy
    from auth_utils import burst

    with tenancy.use("shop-a"):
        clock = [1000.0]
        monkeypatch.setattr(burst.time, "monotonic", lambda: clock[0])
        assert burst.absorb("abuse_log", person.id, "rate_limit", {}) is False
        clock[0] += 8                                       # 連線很慢，8 秒後才寫好
        burst.opened("abuse_log", person.id, "rate_limit", 1)
        clock[0] += burst.WINDOW_SECONDS - 1
        assert burst.absorb("abuse_log", person.id, "rate_limit", {"path": None, "detail": None}) is True
        clock[0] += 1
        assert burst.absorb("abuse_log", person.id, "rate_limit", {}) is False


def test_a_failed_write_is_not_retried_by_every_request(client, person, monkeypatch):
    from admin_utils import audit

    client.get(f"{A}/api/me", headers=_auth(person.token))
    tries = []

    class _Down:
        def connection(self):
            tries.append(1)
            raise psycopg.OperationalError("連不上")

    monkeypatch.setattr(audit, "pool", _Down())
    for _ in range(20):
        assert client.get(f"{A}/api/admin/users", headers=_auth(person.token)).status_code == 403
    assert len(tries) == 1


# ── 一家店忙起來不影響別家店 ─────────────────────────────────────


def test_a_slow_store_leaves_room_for_the_others(client, app_module, tokens, monkeypatch):
    from db import mmg

    release, inside = threading.Event(), threading.Semaphore(0)
    real = mmg.list_active

    def slow(cur):
        import tenancy
        if tenancy.current().id == "shop-a":
            inside.release()
            release.wait(10)
        return real(cur)

    monkeypatch.setattr(mmg, "list_active", slow)
    codes = []
    workers = [threading.Thread(target=lambda: codes.append(app_module.app.test_client().get(
        f"{A}/api/mmg", headers=_auth(tokens["a_admin"])).status_code)) for _ in range(3)]
    try:
        [w.start() for w in workers]
        for _ in workers:
            assert inside.acquire(timeout=10)

        started = time.monotonic()
        refused = client.get(f"{A}/api/mmg", headers=_auth(tokens["a_admin"]))
        assert refused.status_code == 503 and refused.get_json()["code"] == "busy"
        assert refused.headers["Retry-After"] == "1"
        assert refused.headers["Access-Control-Allow-Origin"] == "https://shop-a.example.test"
        assert client.options(f"{A}/api/mmg", headers={
            "Origin": "https://shop-a.example.test", "Access-Control-Request-Method": "GET"}).status_code == 200
        assert client.get(f"{B}/api/mmg", headers=_auth(tokens["b_owner"], "shop-b")).status_code == 200
        assert client.get("/api/health").status_code == 200
        assert time.monotonic() - started < 3
    finally:
        release.set()
        [w.join() for w in workers]
    assert codes == [200, 200, 200]
    assert client.get(f"{A}/api/mmg", headers=_auth(tokens["a_admin"])).status_code == 200, "名額要還回來"


def test_callers_that_never_send_again_still_get_in(client, app_module, monkeypatch):
    """LINE 與排程收到 503 不會重送，名額滿了也要接。證明不了身分的照樣擋下。"""
    import tenancy
    from line_utils import images

    monkeypatch.setattr(app_module.jobs, "run_weekly", lambda _pool: {})
    raw = b'{"events": []}'

    def webhook(secret):
        signature = base64.b64encode(hmac.new(secret, raw, hashlib.sha256).digest()).decode()
        return client.post(f"{A}/line/webhook", data=raw, headers={
            "X-Line-Signature": signature, "Content-Type": "application/json"}).status_code

    def weekly(token):
        return client.post(f"{A}/api/jobs/weekly", headers={"X-Job-Token": token}).status_code

    picture = images.sign("d20310105", "line-secret-a")
    with tenancy.use("shop-a"):
        slots = app_module._in_flight.get()
    taken = [slots.acquire(blocking=False) for _ in range(3)]
    try:
        assert all(taken) and not slots.acquire(blocking=False)
        assert webhook(b"line-secret-a") == 200
        assert client.get(f"{A}/line/img/{picture}.png").status_code == 200
        assert weekly("job-token-a") == 200

        assert webhook(b"line-secret-b") == 503
        assert client.get(f"{A}/line/img/{picture[:-1]}x.png").status_code == 503
        assert weekly("job-token-b") == 503
        assert client.get(f"{A}/api/me").status_code == 503
    finally:
        [slots.release() for _ in range(3)]


def test_slots_are_returned_even_when_the_request_fails(client, tokens, monkeypatch):
    from db import mmg
    monkeypatch.setattr(mmg, "list_active", lambda cur: 1 / 0)
    for _ in range(10):
        assert client.get(f"{A}/api/mmg", headers=_auth(tokens["a_admin"])).status_code == 500


def test_no_free_connection_is_a_503_not_a_crash(client, tokens, monkeypatch):
    import app as app_mod
    from db.connection import DatabaseBusy

    class _Full:
        def connection(self):
            raise DatabaseBusy("滿了")

    client.get(f"{A}/api/me", headers=_auth(tokens["a_admin"]))
    monkeypatch.setattr(app_mod, "pool", _Full())
    r = client.get(f"{A}/api/profile", headers=_auth(tokens["a_admin"]))
    assert r.status_code == 503 and r.get_json()["code"] == "db_busy"


# ── 記憶體用量有上限 ─────────────────────────────────────────────


def test_caches_do_not_grow_with_whatever_the_request_asks_for(app_module, monkeypatch):
    import tenancy
    from auth_utils import guard, sessions, whitelist
    from db import slot_cache

    for module, name in ((slot_cache, "_MAX_ENTRIES"), (sessions, "_MAX_ENTRIES"),
                         (whitelist, "_MAX_ENTRIES"), (guard, "_MAX_TRACKED_USERS")):
        monkeypatch.setattr(module, name, 20)

    class _Nobody:
        rowcount = 0
        def execute(self, *a): pass
        def fetchone(self): return None

    with tenancy.use("shop-a"):
        for n in range(100):
            slot_cache.put((1, f"2031-01-{n}", "14:00"), {"n": n})
            whitelist.get_user(_Nobody(), f"nobody{n}@shop.test")
            guard.check_rate(900_000 + n)
            sessions._remember_gone(f"hash{n}")
        sizes = [len(slot_cache._state.get().entries), len(whitelist._cache.get()),
                 len(guard._hits.get()), len(sessions._tokens.get().gone)]
        slot_cache.clear()
        whitelist.invalidate()
        guard.reset_rate()
    assert all(0 < n <= 20 for n in sizes), sizes


def test_expired_entries_go_first(app_module):
    from bounded import make_room
    entries = {n: (n < 8) for n in range(10)}        # True 代表過期
    make_room(entries, 10, bool)
    assert entries == {8: False, 9: False}
    make_room(entries, 2, bool)
    assert entries == {}, "都還有效也不能超過上限"
