"""一家店新增帳號的總量上限（auth_utils/whitelist.py 的 REGISTRATIONS_PER_HOUR／PER_DAY）。

換 IP 一直開新帳號，每個帳號各有一份每分鐘的額度；看 IP 的限流擋不住。這裡驗證
不管從哪裡來，這家店最近新增的帳號到上限就不能再註冊，而既有帳號（沒有建立時間）
不會被算進去。
"""

from __future__ import annotations

import psycopg
import pytest

_FORM = {"name": "新玩家", "line_id": "line", "phone": "0900000000"}


def _fill(cur, n: int, age: str) -> None:
    cur.execute(
        "INSERT INTO users (email, name, role, created_at) "
        "SELECT 'bulk' || g || '-' || %s || '@shop.test', '灌的', 3, NOW() - %s::interval "
        "FROM generate_series(1, %s) g",
        (age.replace(" ", ""), age, n),
    )


def _register(cur, email: str):
    from auth_utils import whitelist

    return whitelist.register_self(cur, email, dict(_FORM))


@pytest.fixture()
def shop_b(tokens, pg_cluster):
    import tenancy

    with tenancy.use("shop-b"), psycopg.connect(pg_cluster["shop_b"]) as conn, conn.cursor() as cur:
        try:
            yield cur
        finally:
            conn.rollback()


def test_new_accounts_get_a_creation_time(shop_b):
    user = _register(shop_b, "fresh@shop.test")
    shop_b.execute("SELECT created_at IS NOT NULL FROM users WHERE id = %s", (user["id"],))
    assert shop_b.fetchone()[0]


def test_registration_stops_at_the_hourly_cap(shop_b):
    from auth_utils import whitelist

    # 前面的測試與 conftest 建的帳號也有建立時間，先扣掉，補到只差一個。
    shop_b.execute("SELECT count(*) FROM users WHERE created_at > NOW() - interval '1 hour'")
    already = shop_b.fetchone()[0]
    _fill(shop_b, whitelist.REGISTRATIONS_PER_HOUR - 1 - already, "10 minutes")
    _register(shop_b, "last-one@shop.test")          # 第 30 個還可以
    with pytest.raises(whitelist.RegistrationsFull):
        _register(shop_b, "one-too-many@shop.test")


def test_registration_stops_at_the_daily_cap(shop_b):
    from auth_utils import whitelist

    # 都在一小時以前，每小時的上限不會觸發，只有每天的會。
    _fill(shop_b, whitelist.REGISTRATIONS_PER_DAY, "3 hours")
    with pytest.raises(whitelist.RegistrationsFull):
        _register(shop_b, "late@shop.test")


def test_old_accounts_and_accounts_from_yesterday_do_not_count(shop_b):
    from auth_utils import whitelist

    # 部署前就有的帳號沒有建立時間；昨天以前的不在窗口裡。
    shop_b.execute(
        "INSERT INTO users (email, name, role, created_at) "
        "SELECT 'old' || g || '@shop.test', '舊的', 3, NULL FROM generate_series(1, %s) g",
        (whitelist.REGISTRATIONS_PER_DAY,),
    )
    _fill(shop_b, whitelist.REGISTRATIONS_PER_DAY, "2 days")
    _register(shop_b, "welcome@shop.test")


def test_the_route_answers_429_with_a_readable_message(client, tokens, pg_cluster, monkeypatch):
    from auth_utils import whitelist

    def full(cur):
        raise whitelist.RegistrationsFull("現在註冊的人太多，請過一陣子再試，或直接聯絡店家。")

    monkeypatch.setattr(whitelist, "_check_registration_budget", full)
    # b_same_email 的 email 在 shop-b 已經是會員，換一張還沒註冊的 session。
    import tenancy
    from auth_utils import sessions

    with tenancy.use("shop-b"), psycopg.connect(pg_cluster["shop_b"]) as conn, conn.cursor() as cur:
        token = sessions.create_session(cur, "nobody-yet@shop.test")
        conn.commit()

    resp = client.post("/v/shop-b/auth/register", json=_FORM,
                       headers={"Authorization": f"Bearer {token}"})
    assert resp.status_code == 429
    assert resp.get_json()["code"] == "registrations_full"
