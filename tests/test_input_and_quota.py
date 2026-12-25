"""註冊與修改資料的檢查、通知信每天的上限、排程回應、示範資料腳本。"""

from __future__ import annotations

import psycopg
import pytest

A = "/v/shop-a"
ORIGIN = {"Origin": "https://shop-a.example.test"}


def _auth(token):
    return {**ORIGIN, "Authorization": f"Bearer {token}"}


GOOD = {"name": "小明", "line_id": "ming.1-2_3", "phone": "0912345678"}


@pytest.fixture()
def newcomer(app_module, tokens, pg_cluster):
    """登入過、還沒註冊的人。"""
    import tenancy
    from auth_utils import sessions, whitelist

    url, email = pg_cluster["shop_a"], "newcomer@shop.test"
    with tenancy.use("shop-a"), psycopg.connect(url) as conn, conn.cursor() as cur:
        token = sessions.create_session(cur, email)
        conn.commit()
    yield token
    with psycopg.connect(url) as conn:
        conn.execute("DELETE FROM users WHERE email = %s", (email,))
        conn.execute("DELETE FROM sessions WHERE email = %s", (email,))
    with tenancy.use("shop-a"):
        whitelist.invalidate()


# ── 註冊與修改資料用同一份規則 ───────────────────────────────────


@pytest.mark.parametrize("field, value", [
    ("name", "長" * 31), ("name", "第一行\n第二行"), ("name", "a\u202eb"), ("name", "a\x00b"),
    ("line_id", "x" * 21), ("line_id", "有中文"), ("line_id", "a b"),
    ("phone", "0212345678"), ("phone", "091234567"), ("phone", "09123456789"), ("phone", "０９１２３４５６７８"),
])
def test_registering_and_editing_refuse_the_same_things(client, tokens, newcomer, field, value):
    body = {**GOOD, field: value}
    r = client.post(f"{A}/auth/register", headers=_auth(newcomer), json=body)
    e = client.put(f"{A}/api/profile", headers=_auth(tokens["a_player"]), json=body)
    assert r.status_code == e.status_code == 400
    assert r.get_json()["fields"] == e.get_json()["fields"]
    assert list(r.get_json()["fields"]) == [field]
    assert r.get_json()["fields"][field] in r.get_json()["error"], "訊息要說得出是哪一格"


def test_good_details_are_accepted(client, newcomer):
    body = {**GOOD, "name": "👩‍👧 林小姐"}
    r = client.post(f"{A}/auth/register", headers=_auth(newcomer), json=body)
    assert r.status_code == 201 and r.get_json()["name"] == "👩‍👧 林小姐"


def test_values_that_are_not_text_do_not_crash(client, newcomer):
    r = client.post(f"{A}/auth/register", headers=_auth(newcomer), json={**GOOD, "phone": 912345678})
    assert r.status_code == 400 and "電話" in r.get_json()["error"]


def test_the_back_office_only_checks_length(client, tokens, pg_cluster):
    person = {"email": "walkin@shop.test", "role": 3, "status": "active", "name": "王先生（市話，分機 12）",
              "line_id": "", "phone": "02-2345-6789#12"}
    try:
        r = client.post(f"{A}/api/admin/users", headers=_auth(tokens["a_admin"]), json=person)
        assert r.status_code == 201
        too_long = {**person, "name": "長" * 101}
        r = client.put(f"{A}/api/admin/users/{r.get_json()['id']}", headers=_auth(tokens["a_admin"]), json=too_long)
        assert r.status_code == 400 and "100" in r.get_json()["error"]
        with psycopg.connect(pg_cluster["shop_a"]) as conn, pytest.raises(psycopg.errors.CheckViolation):
            conn.execute("UPDATE users SET name = %s WHERE email = 'walkin@shop.test'", ("長" * 101,))
    finally:
        with psycopg.connect(pg_cluster["shop_a"]) as conn:
            conn.execute("DELETE FROM audit_log WHERE target IN (SELECT id::text FROM users WHERE email = 'walkin@shop.test')")
            conn.execute("DELETE FROM users WHERE email = 'walkin@shop.test'")


# ── 一家店一天最多寄幾封 ─────────────────────────────────────────


def test_mail_stops_at_the_daily_limit_and_other_stores_do_not_notice(app_module, tokens, pg_cluster, caplog):
    import notifications as nf
    import tenancy
    from db import functions

    to = [{"email": "x@shop.test", "name": "x"}, {"email": "y@shop.test", "name": "y"}]
    values = dict(mmg_name="M", session="s", session_short="s", player_name="p", gm_list="", deposit="")
    with tenancy.use("shop-a"), psycopg.connect(pg_cluster["shop_a"]) as a, a.cursor() as cur:
        cur.execute("UPDATE functions SET value = '5' WHERE key = 'mail_max_per_day'")
        cur.execute("UPDATE mail_usage SET sent = 0")
        functions.invalidate()
        try:
            sent = [nf.build(cur, "player_booked", to, values) is not None for _ in range(4)]
            assert sent == [True, True, False, False], "一封寄給兩個人算兩封，上限 5 只寄得出兩封"
            assert "mail_max_per_day" in caplog.text
            assert nf.build(cur, "player_booked", to[:1], values) is not None, "剩下的一封還寄得出去"
            with tenancy.use("shop-b"), psycopg.connect(pg_cluster["shop_b"]) as b, b.cursor() as other:
                assert nf.build(other, "player_booked", to, values) is not None
                b.rollback()
            cur.execute("UPDATE mail_usage SET day = day - 1")
            assert nf.build(cur, "player_booked", to, values) is not None, "隔天從頭算"
            cur.execute("SELECT count(*), max(sent) FROM mail_usage")
            assert cur.fetchone() == (1, 2)
        finally:
            a.rollback()
            functions.invalidate()


def test_a_number_that_makes_no_sense_fails_loudly(app_module, pg_cluster):
    import tenancy
    from db import functions

    with tenancy.use("shop-a"), psycopg.connect(pg_cluster["shop_a"]) as conn, conn.cursor() as cur:
        try:
            for bad in ("0", "-1", "很多", "3.5", ""):
                cur.execute("UPDATE functions SET value = %s WHERE key = 'player_max_open'", (bad,))
                functions.invalidate()
                with pytest.raises(functions.FunctionError, match="player_max_open"):
                    functions.number(cur, "player_max_open")
        finally:
            conn.rollback()
            functions.invalidate()


# ── 排程的回應 ───────────────────────────────────────────────────


def test_job_errors_name_the_step_but_not_the_connection(client, monkeypatch, caplog):
    from db import bookings, listing

    secret = "pw-in-the-error"

    def broken(*_args, **_kwargs):
        raise psycopg.OperationalError(f'invalid option "postgresql://owner:{secret}@db.example.test/x"')

    monkeypatch.setattr(listing, "sync_status", broken)
    monkeypatch.setattr(bookings, "count_stale_booked", broken)
    r = client.post(f"{A}/api/jobs/daily", headers={"X-Job-Token": "job-token-a"})
    assert r.status_code == 500
    assert r.get_json()["errors"] == ["listing: OperationalError", "stale_booked: OperationalError"]
    assert secret not in r.get_data(as_text=True) and "db.example.test" not in r.get_data(as_text=True)
    assert secret not in caplog.text and "db.example.test" in caplog.text


# ── 示範資料 ─────────────────────────────────────────────────────


def test_demo_data_needs_real_addresses(app_module):
    from db import seed_demo

    for bad in ({}, {"SEED_DEMO_EMAILS": "a@x.test"}, {"SEED_DEMO_EMAILS": "a@x.test,a@x.test,b@x.test"},
                {"SEED_DEMO_EMAILS": "a@x.test,b@x.test,不是信箱"}):
        with pytest.raises(SystemExit, match="SEED_DEMO_EMAILS"):
            seed_demo._emails(bad)
    assert seed_demo._emails({"SEED_DEMO_EMAILS": " A@x.test, b@x.test ,c@x.test"}) == [
        "a@x.test", "b@x.test", "c@x.test"]
