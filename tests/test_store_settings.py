"""店家的必填設定（site_name、site_url、sender_name、sender_email）：預設值是空的，
沒填就不寄信。

新店家的資料庫第一次建表時，settings 裡這四個欄位都是空的，不會沾到任何一家店的
名字、網址或信箱。漏填的後果是「信不寄，而且說得出缺什麼、怎麼補」，而不是「用別家
店的值照樣寄出去」——後者寄得出去、不會有任何錯誤，只有收信的人會發現。
"""

from __future__ import annotations

import logging

import psycopg

# 每家店都要自己填的四個欄位。刻意在這裡另外列一次，不讀 notifications.REQUIRED_SETTINGS：
# 那邊少列一個的話，用它來跑的測試也跟著少測一個，看不出來。
REQUIRED = ("site_name", "site_url", "sender_name", "sender_email")
FILLED = {
    "site_name": "新店家",
    "site_url": "https://new-store.test",
    "sender_name": "新店家通知",
    "sender_email": "hello@new-store.test",
}


def _new_store_db(pg_cluster, name: str) -> str:
    """在臨時叢集裡開一個全新的資料庫並建好表，等於一家剛加進來的店。"""
    import tenancy
    from db.schema import ensure_schema

    base = pg_cluster["shop_a"]   # postgresql://postgres@/shop_a?host=…&port=…
    with psycopg.connect(base.replace("/shop_a?", "/postgres?", 1), autocommit=True) as conn:
        conn.execute(f"DROP DATABASE IF EXISTS {name}")
        conn.execute(f"CREATE DATABASE {name}")
    url = base.replace("/shop_a?", f"/{name}?", 1)
    with tenancy.use("shop-a"), psycopg.connect(url) as conn, conn.cursor() as cur:
        ensure_schema(cur)
        conn.commit()
    return url


def _settings(url: str) -> dict:
    with psycopg.connect(url) as conn:
        return dict(conn.execute("SELECT key, value FROM settings").fetchall())


def test_a_new_store_starts_with_every_setting_empty(app_module, pg_cluster):
    rows = _settings(_new_store_db(pg_cluster, "store_new"))
    assert {k: rows[k] for k in REQUIRED} == {k: "" for k in REQUIRED}
    # 這張表放的都是每家店不一樣的值（見 db/schema.py 的 _ensure_settings），
    # 所以任何一欄都不該有預設值——之後加的欄位也一樣。
    assert all(v == "" for v in rows.values()), rows


def test_filled_settings_survive_the_next_start(app_module, pg_cluster):
    import tenancy
    from db.schema import ensure_schema

    url = _new_store_db(pg_cluster, "store_filled")
    with psycopg.connect(url) as conn:
        for key, value in FILLED.items():
            conn.execute("UPDATE settings SET value = %s WHERE key = %s", (value, key))
        conn.commit()
    with tenancy.use("shop-a"), psycopg.connect(url) as conn, conn.cursor() as cur:
        ensure_schema(cur)   # 下一次開機
        conn.commit()
    rows = _settings(url)
    assert {k: rows[k] for k in REQUIRED} == FILLED


def test_startup_names_what_is_missing_and_how_to_fill_it(app_module, pg_cluster):
    import notifications
    import tenancy

    url = _new_store_db(pg_cluster, "store_startup")
    with tenancy.use("shop-a"), psycopg.connect(url) as conn, conn.cursor() as cur:
        warning = notifications.startup_warning(cur)
        assert warning is not None
        assert all(k in warning for k in REQUIRED), warning
        assert "shop-a" in warning and "UPDATE settings" in warning

        for done, key in enumerate(REQUIRED, start=1):
            cur.execute("UPDATE settings SET value = %s WHERE key = %s", (FILLED[key], key))
            warning = notifications.startup_warning(cur)
            if done < len(REQUIRED):
                assert key not in warning
                assert all(k in warning for k in REQUIRED[done:]), warning
        assert warning is None


def test_mail_is_held_back_until_the_required_settings_are_filled(
    app_module, tokens, monkeypatch, caplog
):
    import notifications
    import tenancy
    from db.connection import pool

    with tenancy.use("shop-a"), pool.connection() as conn, conn.cursor() as cur:
        notifications.invalidate()   # 不吃別的測試留下的快取，讀種好的那一份
        key = next(k for k, t in notifications.templates(cur).items() if t["enabled"])
        filled = dict(notifications.settings(cur))
        assert notifications.build(cur, key, [{"email": "to@shop.test"}], {}) is not None

        for blank in REQUIRED:
            # 只有空白也算沒填。
            monkeypatch.setattr(notifications, "settings", lambda _cur, b=blank: {**filled, b: "  "})
            caplog.clear()
            with caplog.at_level(logging.WARNING, logger="notifications"):
                assert notifications.build(cur, key, [{"email": "to@shop.test"}], {}) is None
            assert blank in caplog.text and "shop-a" in caplog.text and "UPDATE settings" in caplog.text
