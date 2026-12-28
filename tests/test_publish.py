"""公開的簡介內容怎麼推到前端站（publish.py）。

假的前端站照 web 的 worker/index.js 做同一件事：收到一份內容，帶著票券回來問這個後端，
說是才收下。
"""

from __future__ import annotations

import hashlib
import io
import json
import threading
import time
from types import SimpleNamespace

import psycopg
import pytest
import requests
from PIL import Image

A = "/v/shop-a"


def _auth(token):
    return {"Authorization": f"Bearer {token}", "Origin": "https://shop-a.example.test"}


def _png(color=(10, 120, 200)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (60, 40), color).save(buf, "PNG")
    return buf.getvalue()


class Site:
    """https://shop-a.example.test 的 Worker 與它的 KV。"""

    def __init__(self, app):
        self.app, self.files, self.log = app, {}, []
        self.down = False
        self.busy = self.most_at_once = 0
        self.delay = 0.0
        self.lock = threading.Lock()

    def request(self, method, url, *, data, headers, **_):
        assert url.startswith("https://shop-a.example.test/_publish/")
        with self.lock:
            self.busy += 1
            self.most_at_once = max(self.most_at_once, self.busy)
        try:
            time.sleep(self.delay)
            if self.down:
                raise requests.ConnectionError("連不上")
            name = url.split("/_publish/", 1)[1]
            answer = self.app.test_client().post(f"{A}/api/publish/verify", json={
                "method": method, "name": name, "digest": hashlib.sha256(data).hexdigest(),
                "ticket": headers["X-Publish-Ticket"]})
            if answer.status_code != 204:
                return SimpleNamespace(status_code=403)
            self.log.append(f"{method} {name}")
            if method == "PUT":
                self.files[name] = data
            else:
                self.files.pop(name, None)
            return SimpleNamespace(status_code=204)
        finally:
            with self.lock:
                self.busy -= 1

    def get(self, url, **_):
        name = url.removeprefix("https://shop-a.example.test/")
        return SimpleNamespace(status_code=200 if name in self.files else 404)


@pytest.fixture()
def site(app_module, tokens, pg_cluster, monkeypatch):
    import publish

    url = pg_cluster["shop_a"]

    def clean():
        with psycopg.connect(url) as conn:
            conn.execute("UPDATE mmg SET status = 'active', period = 4, intro_synopsis = NULL, "
                         "cover_image = NULL WHERE id = 1")
            conn.execute("DELETE FROM mmg_character")
            conn.execute("DELETE FROM published_object")

    clean()
    fake = Site(app_module.app)
    monkeypatch.setattr(publish, "_ENABLED", True)
    monkeypatch.setattr(publish, "_RETRY_AFTER_SECONDS", 0.0)
    monkeypatch.setattr(publish.requests, "request", fake.request)
    monkeypatch.setattr(publish.requests, "get", fake.get)
    yield fake
    clean()


def _sync(**kw):
    import publish
    import tenancy
    with tenancy.use("shop-a"):
        return publish.sync(**kw)


def _page(site):
    return json.loads(site.files["intro/1.json"])


# ── 推什麼 ───────────────────────────────────────────────────────


def test_the_first_run_puts_up_everything_and_the_second_does_nothing(client, tokens, site, pg_cluster, monkeypatch):
    """部署前就有的內容，跑一次就全部補上去。"""
    import publish
    h = _auth(tokens["a_admin"])
    monkeypatch.setattr(publish, "_ENABLED", False)
    client.put(f"{A}/api/admin/mmg/1/cover", headers=h, data=_png())
    client.put(f"{A}/api/admin/mmg/1/intro", headers=h, json={"synopsis": "舊的", "characters": [{"name": "甲"}]})
    assert site.log == []

    monkeypatch.setattr(publish, "_ENABLED", True)
    assert _sync() == 2
    page = _page(site)
    assert page["synopsis"] == "舊的"
    assert Image.open(io.BytesIO(site.files[page["cover_path"][1:]])).size == (60, 40)
    assert site.log[-1] == "PUT intro/1.json", "內容最後才放，訪客才不會先看到還沒上去的圖"
    assert _sync() == 0


def test_saving_updates_only_what_changed(client, tokens, site):
    h = _auth(tokens["a_admin"])
    client.put(f"{A}/api/admin/mmg/1/cover", headers=h, data=_png())
    old_cover = _page(site)["cover_path"][1:]

    site.log.clear()
    r = client.put(f"{A}/api/admin/mmg/1/intro", headers=h, json={"synopsis": "新的"})
    assert r.get_json()["published"] is True
    assert site.log == ["PUT intro/1.json"] and _page(site)["synopsis"] == "新的"

    site.log.clear()
    client.put(f"{A}/api/admin/mmg/1/cover", headers=h, data=_png((1, 2, 3)))
    new_cover = _page(site)["cover_path"][1:]
    assert site.log == [f"PUT {new_cover}", "PUT intro/1.json", f"DELETE {old_cover}"], "舊圖最後才拿掉"
    assert set(site.files) == {"intro/1.json", new_cover}


def test_a_character_and_its_picture_come_and_go_together(client, tokens, site):
    h = _auth(tokens["a_admin"])
    cid = client.post(f"{A}/api/admin/mmg/1/characters", headers=h, json={"name": "偵探"}).get_json()["id"]
    client.put(f"{A}/api/admin/mmg/1/characters/{cid}/image", headers=h, data=_png())
    path = _page(site)["characters"][0]["image_path"][1:]
    assert path in site.files
    client.put(f"{A}/api/admin/mmg/1/intro", headers=h, json={"characters": []})
    assert path not in site.files and _page(site)["characters"] == []


def test_taking_a_script_off_the_shelf_takes_its_page_down(client, tokens, site):
    h = _auth(tokens["a_admin"])
    client.put(f"{A}/api/admin/mmg/1/cover", headers=h, data=_png())
    item = next(m for m in client.get(f"{A}/api/admin/mmg", headers=h).get_json()["items"] if m["id"] == 1)
    assert client.put(f"{A}/api/admin/mmg/1", headers=h, json={**item, "status": "inactive"}).status_code == 200
    assert site.files == {}
    assert client.put(f"{A}/api/admin/mmg/1", headers=h, json={**item, "status": "active"}).status_code == 200
    assert len(site.files) == 2


# ── 出問題的時候 ─────────────────────────────────────────────────


def test_a_failed_push_never_fails_the_save_and_is_caught_up_later(client, tokens, site, caplog):
    h = _auth(tokens["a_admin"])
    site.down = True
    r = client.put(f"{A}/api/admin/mmg/1/intro", headers=h, json={"synopsis": "先存起來"})
    assert r.status_code == 200 and r.get_json()["synopsis"] == "先存起來"
    assert r.get_json()["published"] is False
    assert "沒有更新到前端站" in caplog.text
    site.down = False
    r = client.post(f"{A}/api/jobs/daily", headers={"X-Job-Token": "job-token-a"})
    assert r.status_code == 200 and r.get_json()["published"] == 1
    assert _page(site)["synopsis"] == "先存起來"


def test_the_daily_job_reports_a_push_that_keeps_failing(client, site):
    site.down = True
    r = client.post(f"{A}/api/jobs/daily", headers={"X-Job-Token": "job-token-a"})
    assert r.status_code == 500 and r.get_json()["errors"] == ["published: PublishError"]


def test_a_site_that_never_answers_does_not_keep_the_admin_waiting(client, tokens, site, monkeypatch, caplog):
    import publish
    import tenancy

    asked = []

    def silent(method, url, *, timeout, **_):
        asked.append(timeout)
        time.sleep(timeout[1])
        raise requests.ReadTimeout()

    monkeypatch.setattr(publish.requests, "request", silent)
    started = time.monotonic()
    with tenancy.use("shop-a"):
        assert publish.after_change(within=0.4) is False
    assert time.monotonic() - started < 3 and len(asked) == 1
    assert "ReadTimeout" in caplog.text, "要看得出是為什麼沒放成功"

    def answering(method, url, *, timeout, **kw):
        asked.append(timeout)
        return site.request(method, url, **kw)

    monkeypatch.setattr(publish.requests, "request", answering)
    r = client.put(f"{A}/api/admin/mmg/1/intro", headers=_auth(tokens["a_admin"]), json={"synopsis": "好了"})
    assert r.get_json()["published"] is True and _page(site)["synopsis"] == "好了"
    assert asked[-1][1] <= publish.WAIT_SECONDS, "存檔走的是有時限的那一條"


def test_everything_is_put_back_when_the_site_was_replaced(site):
    assert _sync() == 1
    site.files.clear()                      # 換了一個新的前端站：紀錄還在，那邊是空的
    assert _sync() == 0, "平常不為了確認多跑一趟"
    assert _sync(check_site=True) == 1 and "intro/1.json" in site.files


def test_two_at_once_take_turns_and_end_up_with_the_newest(client, tokens, site, pg_cluster):
    site.delay = 0.3
    _run = [threading.Thread(target=_sync) for _ in range(2)]
    [t.start() for t in _run]
    time.sleep(0.1)
    with psycopg.connect(pg_cluster["shop_a"]) as conn:
        conn.execute("UPDATE mmg SET intro_synopsis = '最新的' WHERE id = 1")
    [t.join() for t in _run]
    assert site.most_at_once == 1
    assert _page(site)["synopsis"] == "最新的", "推的途中有人存檔，那一份也要補上"


# ── 票券 ─────────────────────────────────────────────────────────


def _verify(client, store="shop-a", **over):
    import publish
    import tenancy
    with tenancy.use("shop-a"):
        given = publish.ticket("PUT", "intro/1.json", b"{}")
    body = {"method": "PUT", "name": "intro/1.json", "digest": hashlib.sha256(b"{}").hexdigest(),
            "ticket": given, **over}
    return client.post(f"/v/{store}/api/publish/verify", json=body).status_code


def test_a_ticket_is_good_for_exactly_one_thing(client, app_module, monkeypatch):
    import publish
    from db.connection import pool

    def boom(*_a, **_k):
        raise AssertionError("驗票券不該連資料庫")

    monkeypatch.setattr(pool, "connection", boom)
    assert _verify(client) == 204
    assert _verify(client, method="DELETE") == 403
    assert _verify(client, name="intro/2.json") == 403
    assert _verify(client, name="../index.html") == 403
    assert _verify(client, digest=hashlib.sha256(b"other").hexdigest()) == 403
    assert _verify(client, ticket="9999999999." + "0" * 64) == 403
    assert _verify(client, ticket=None) == 403
    assert _verify(client, store="shop-b") == 403, "別家店的後端不認得"
    monkeypatch.setattr(publish, "TICKET_SECONDS", -1)
    assert _verify(client) == 403, "過期"
    for body in ("[]", "null", "不是 JSON"):
        r = client.post(f"{A}/api/publish/verify", data=body.encode(), content_type="application/json")
        assert r.status_code == 403


def test_checking_a_ticket_does_not_wait_for_a_free_place(client, app_module, monkeypatch):
    """存檔的那個請求正在等這個答案。跟它搶名額的話，幾個人同時存檔就會互相等。"""
    import tenancy
    with tenancy.use("shop-a"):
        slots = app_module._in_flight.get()
    taken = [slots.acquire(blocking=False) for _ in range(3)]
    try:
        assert taken == [True, True, True]
        assert client.get(f"{A}/api/me").status_code == 503
        assert _verify(client) == 204
    finally:
        [slots.release() for ok in taken if ok]


def test_nothing_is_pushed_outside_the_deployment(app_module):
    """本機開發與測試不該動到真的前端站。"""
    import publish
    import tenancy
    with tenancy.use("shop-a"):
        assert publish.enabled() is False and publish.sync() == 0 and publish.after_change() is True
