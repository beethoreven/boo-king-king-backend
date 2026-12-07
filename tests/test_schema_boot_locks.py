"""開機時 ensure_schema 不能拿會擋住請求的表鎖（db/schema.py）。

每個 worker、每家店第一次連資料庫都會跑一次 ensure_schema。schema 已經是最新的時候，
它只該讀目錄、補缺的預設資料；如果照樣下 ALTER TABLE、CREATE INDEX，就會拿到
ACCESS EXCLUSIVE 或 SHARE 鎖，部署或 worker 重啟時把正在進來的請求整個擋住，
甚至跟請求互相等成死結。

測法：在已經建好 schema 的資料庫上再跑一次，交易還沒結束前看這個連線拿了哪些
表鎖。讀（AccessShare）、一般寫入（RowExclusive）、SELECT … FOR UPDATE（RowShare）
都不會擋到別人的讀寫；比這些強的都不該出現。
"""

from __future__ import annotations

import psycopg
import pytest

_HARMLESS = ("AccessShareLock", "RowShareLock", "RowExclusiveLock")


@pytest.mark.parametrize("store, db", [("shop-a", "shop_a"), ("shop-b", "shop_b")])
def test_rerunning_ensure_schema_takes_no_blocking_table_locks(tokens, pg_cluster, store, db):
    import tenancy
    from db import schema

    with tenancy.use(store), psycopg.connect(pg_cluster[db]) as conn, conn.cursor() as cur:
        try:
            schema.ensure_schema(cur)
            cur.execute(
                """
                SELECT c.relname, l.mode
                  FROM pg_locks l JOIN pg_class c ON c.oid = l.relation
                 WHERE l.pid = pg_backend_pid()
                   AND l.locktype = 'relation'
                   AND l.mode <> ALL(%s)
                 ORDER BY 1, 2
                """,
                (list(_HARMLESS),),
            )
            held = cur.fetchall()
        finally:
            conn.rollback()

    assert held == [], f"schema 已經是最新的，重跑卻拿了這些鎖：{held}"


def test_an_old_constraint_is_replaced_once_then_left_alone(tokens, pg_cluster):
    """這個做法之前建的 CHECK 約束沒有註解：第一次開機換一次，之後就不再動它。"""
    import tenancy
    from db import schema

    url = pg_cluster["shop_b"]
    with psycopg.connect(url) as conn:
        conn.execute("COMMENT ON CONSTRAINT mmg_listing_order ON mmg IS NULL")

    with tenancy.use("shop-b"), psycopg.connect(url) as conn, conn.cursor() as cur:
        schema.ensure_schema(cur)
        cur.execute(
            "SELECT obj_description(oid, 'pg_constraint') FROM pg_constraint "
            "WHERE conname = 'mmg_listing_order'"
        )
        assert cur.fetchone()[0] == "end_booking IS NULL OR end_booking > start_booking"

    with tenancy.use("shop-b"), psycopg.connect(url) as conn, conn.cursor() as cur:
        try:
            schema.ensure_schema(cur)
            cur.execute(
                "SELECT c.relname, l.mode FROM pg_locks l JOIN pg_class c ON c.oid = l.relation "
                "WHERE l.pid = pg_backend_pid() AND l.mode <> ALL(%s)",
                (list(_HARMLESS),),
            )
            assert cur.fetchall() == []
        finally:
            conn.rollback()
