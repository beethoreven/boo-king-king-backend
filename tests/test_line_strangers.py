"""LINE：不是店家人員的訊息不開資料庫連線（line_utils/staff.py），店家人員照常。"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json

import psycopg
import pytest

STAFF = "U-staff-of-a"


@pytest.fixture()
def line(client, tokens, pg_cluster, monkeypatch):
    from db import connection
    from line_utils import client as line_client
    from line_utils import staff

    url = pg_cluster["shop_a"]
    with psycopg.connect(url) as conn:
        conn.execute("UPDATE users SET line_user_id = %s WHERE id = 1", (STAFF,))
    staff.reset()
    replies, opened = [], []
    monkeypatch.setattr(line_client, "reply", lambda token, message: replies.append(message) or True)
    real = connection.psycopg.connect
    monkeypatch.setattr(connection.psycopg, "connect", lambda *a, **k: opened.append(1) or real(*a, **k))

    class Line:
        def __init__(self):
            self.replies, self.opened, self.url, self._n = replies, opened, url, 0

        def say(self, text, sender, *, group=False):
            self._n += 1
            message = {"type": "text", "text": text}
            source = {"type": "user", "userId": sender}
            if group:
                source = {"type": "group", "groupId": "G1", "userId": sender}
                message = {"type": "text", "text": f"@bot {text}",
                           "mention": {"mentionees": [{"index": 0, "length": 4, "isSelf": True}]}}
            raw = json.dumps({"events": [{"type": "message", "message": message, "source": source,
                                          "replyToken": f"r{self._n}", "webhookEventId": f"01EVENT{self._n}"}]}).encode()
            signature = base64.b64encode(hmac.new(b"line-secret-a", raw, hashlib.sha256).digest()).decode()
            r = client.post("/v/shop-a/line/webhook", data=raw, headers={
                "X-Line-Signature": signature, "Content-Type": "application/json"})
            assert r.status_code == 200

    yield Line()
    with psycopg.connect(url) as conn:
        conn.execute("UPDATE users SET line_user_id = NULL WHERE id = 1")
    staff.reset()


@pytest.mark.parametrize("group", [False, True])
def test_strangers_are_answered_from_memory(line, group):
    line.say("哈囉", "U-stranger-0", group=group)       # 第一次要讀名單
    line.opened.clear()
    for n in range(30):
        line.say("預訂 A店的劇本 2031/1/5 14:00", f"U-stranger-{n}", group=group)
    assert line.opened == []
    assert len(line.replies) == 31 and all("沒有權限" in r for r in line.replies)


def test_one_stranger_is_not_answered_endlessly(line):
    from line_utils import staff
    for _ in range(30):
        line.say("哈囉", "U-chatty")
    line.say("我的ID", "U-chatty")
    assert len(line.replies) == staff.REPLIES_PER_MINUTE


def test_strangers_cannot_keep_the_database_awake_all_day(line, monkeypatch):
    from line_utils import staff
    monkeypatch.setattr(staff, "REFRESH_SECONDS", 0.0)       # 每一則都遇到名單過期
    for n in range(staff.REFRESHES_PER_DAY + 40):
        line.say("哈囉", f"U-{n}")
    assert len(line.opened) == staff.REFRESHES_PER_DAY


def test_staff_still_works_and_is_checked_against_the_database(line):
    line.say("2026/8行事曆", STAFF)
    assert isinstance(line.replies[-1], list) and line.replies[-1][0]["type"] == "image"
    # 名單裡還有他，但資料庫說他已經不是店家人員：以資料庫為準
    with psycopg.connect(line.url) as conn:
        conn.execute("UPDATE users SET role = 3 WHERE id = 1")
    try:
        line.say("2026/8行事曆", STAFF)
        assert "沒有權限" in line.replies[-1]
    finally:
        with psycopg.connect(line.url) as conn:
            conn.execute("UPDATE users SET role = 1 WHERE id = 1")


def test_someone_just_bound_gets_in_after_the_list_is_reread(line, monkeypatch):
    from line_utils import staff
    line.say("哈囉", "U-stranger")
    with psycopg.connect(line.url) as conn:
        conn.execute("INSERT INTO users (email, name, role, line_user_id) "
                     "VALUES ('newgm@shop.test', '新主持', 2, 'U-new-gm')")
    try:
        line.say("2026/8行事曆", "U-new-gm")
        assert "沒有權限" in line.replies[-1]
        monkeypatch.setattr(staff, "REFRESH_SECONDS", 0.0)
        line.say("2026/8行事曆", "U-new-gm")
        assert isinstance(line.replies[-1], list)
    finally:
        with psycopg.connect(line.url) as conn:
            conn.execute("DELETE FROM users WHERE email = 'newgm@shop.test'")


def test_a_broken_reply_text_does_not_undo_what_staff_just_did(line, monkeypatch, caplog):
    """「沒有權限」那句被改壞了：店家人員的指令照樣做完，只是名單這次沒更新。"""
    from db import line_template
    from line_utils import handler, staff

    line.say("哈囉", "U-stranger")

    def rename(cur, *_a, **_k):
        cur.execute("UPDATE users SET name = '改過了' WHERE id = 1")
        return "好", None

    real = line_template.render

    def broken(cur, key, **values):
        if key == "no_permission":
            raise line_template.LineTemplateError("展不開")
        return real(cur, key, **values)

    monkeypatch.setattr(handler, "handle_command", rename)
    monkeypatch.setattr(staff.line_template, "render", broken)
    try:
        line.say("2026/8行事曆", STAFF)
        assert line.replies[-1] == "好"
        with psycopg.connect(line.url) as conn:
            assert conn.execute("SELECT name FROM users WHERE id = 1").fetchone()[0] == "改過了"
        assert "名單更新失敗" in caplog.text
    finally:
        with psycopg.connect(line.url) as conn:
            conn.execute("UPDATE users SET name = 'A管理員' WHERE id = 1")
