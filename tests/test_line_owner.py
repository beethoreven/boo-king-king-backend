"""LINE 訂的場掛在下指令的那位店家人員名下，不是寫死的 users.id = 1（line_utils/handler.py）。"""

from __future__ import annotations

import psycopg


def test_a_line_booking_belongs_to_the_staff_member_who_sent_it(tokens, pg_cluster, monkeypatch):
    import tenancy
    from line_utils import handler

    captured = {}

    class _Booked:
        already_existed = False

    def fake_create_booking(cur, **kwargs):
        captured.update(kwargs)
        return _Booked()

    monkeypatch.setattr(handler, "create_booking", fake_create_booking)

    with tenancy.use("shop-a"), psycopg.connect(pg_cluster["shop_a"]) as conn, conn.cursor() as cur:
        try:
            cur.execute(
                "INSERT INTO users (email, name, role, line_user_id) "
                "VALUES ('gm-line@shop.test', 'A主持人', 2, 'U-line-gm') RETURNING id"
            )
            gm_id = cur.fetchone()[0]
            cur.execute("SELECT name FROM mmg ORDER BY id LIMIT 1")
            mmg_name = cur.fetchone()[0]

            reply, result = handler.handle_command(
                cur, f"預訂 {mmg_name} 2030/1/5 14:00", "01TESTEVENT", sender="U-line-gm"
            )

            assert result is not None, reply
            assert gm_id != 1
            assert captured["player_id"] == gm_id, "要掛在下指令的人名下，不是 1 號帳號"
        finally:
            conn.rollback()


def test_someone_not_bound_to_a_staff_account_cannot_book(tokens, pg_cluster, monkeypatch):
    import tenancy
    from line_utils import handler

    def must_not_book(cur, **kwargs):
        raise AssertionError("沒綁定的人不該走到訂場")

    monkeypatch.setattr(handler, "create_booking", must_not_book)

    with tenancy.use("shop-a"), psycopg.connect(pg_cluster["shop_a"]) as conn, conn.cursor() as cur:
        try:
            reply, result = handler.handle_command(
                cur, "預訂 A店的劇本 2030/1/5 14:00", "01TESTEVENT2", sender="U-nobody"
            )
            assert result is None
        finally:
            conn.rollback()
