"""管理操作紀錄（admin_utils/audit.py），用兩家測試店的臨時資料庫實際打一次：

  - 管理員改了東西就有一筆：哪家店、誰、什麼動作、對象；沒改到東西不記
  - 跟操作同一個交易：操作被退回就沒有紀錄，紀錄寫不進去操作也不成立
  - 權限不足被擋下的也記；同一個人連續試同一個動作併成一列
  - 只有管理員看得到列表；主持人、玩家來看會被擋，那一次本身也被記下來
  - 超過 180 天的由每日排程清掉，沒超過的留著
  - 兩家店各記各的
  - 不記使用者寫的內容（資料表本身也擋）
  - 每一支 /api/admin/、/api/gm/ 路由都經過權限檢查，程式裡用到的代碼都有說法

★ 測試共用同一個臨時資料庫，別的測試也會留下紀錄，所以每個測試只看自己動手之後
  新增的那幾列（_since），會被擋的帳號也各自新建——被拒的嘗試在 5 分鐘內會併成
  一列，共用帳號的話會併進別的測試的那一列。
"""

from __future__ import annotations

import ast
import uuid
from pathlib import Path

import psycopg
import pytest

from tests.conftest import STORES

DB = {"shop-a": "shop_a", "shop-b": "shop_b"}


@pytest.fixture(autouse=True)
def _seeded(tokens):
    """兩家店的基本資料先就位（tokens 在 conftest.py）。"""


def _auth(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


def _exec(url: str, query: str, params=()):
    with psycopg.connect(url) as conn:
        cur = conn.execute(query, params)
        row = cur.fetchone() if cur.description else None
        conn.commit()
    return row


def _rows(url: str, query: str, params=()) -> list[tuple]:
    with psycopg.connect(url) as conn:
        return conn.execute(query, params).fetchall()


def _marker(url: str) -> int:
    return _exec(url, "SELECT COALESCE(MAX(id), 0) FROM audit_log")[0]


def _since(url: str, marker: int) -> list[tuple]:
    """marker 之後新增的紀錄：(店家, 誰, 動作, 對象, 結果, 次數)。"""
    return _rows(url, "SELECT tenant, actor_id, action, target, result, hits FROM audit_log "
                      "WHERE id > %s ORDER BY id", (marker,))


def _user_id(url: str, email: str) -> int:
    return _exec(url, "SELECT id FROM users WHERE email = %s", (email,))[0]


@pytest.fixture()
def urls(pg_cluster) -> dict[str, str]:
    """店家 → 那家店臨時資料庫的連線字串。"""
    return {store: pg_cluster[db] for store, db in DB.items()}


def _new_user(urls: dict, store: str, email: str, role: int = 3) -> tuple[int, str]:
    """新建（或重設）一個帳號並發一張這家店的登入憑證，回傳 (編號, token)。"""
    import tenancy
    from auth_utils import sessions

    with tenancy.use(store), psycopg.connect(urls[store]) as conn, conn.cursor() as cur:
        cur.execute(
            "INSERT INTO users (email, name, role) VALUES (%s, %s, %s) "
            "ON CONFLICT (email) DO UPDATE SET role = EXCLUDED.role, status = 'active' RETURNING id",
            (email, email.split("@")[0], role),
        )
        uid = cur.fetchone()[0]
        token = sessions.create_session(cur, email)
        conn.commit()
    return uid, token


def _user_body(email: str, **over) -> dict:
    body = {"email": email, "name": email.split("@")[0], "role": 3, "status": "active",
            "line_id": None, "phone": None}
    body.update(over)
    return body


# ── 成功的操作 ─────────────────────────────────────────────────


def test_admin_changes_are_recorded_with_store_actor_and_target(client, tokens, urls):
    url = urls["shop-a"]
    admin = _user_id(url, "admin@shop.test")
    host, _ = _new_user(urls, "shop-a", "audit-host@shop.test", role=2)

    marker = _marker(url)
    r = client.put(f"/v/shop-a/api/admin/users/{host}", headers=_auth(tokens["a_admin"]),
                   json=_user_body("audit-host@shop.test", role=3, status="deactive", name="改了名字"))
    assert r.status_code == 200, r.get_json()
    # 一次存檔改了三種東西，各記一列。
    assert _since(url, marker) == [
        ("shop-a", admin, "user.role", str(host), "ok", 1),
        ("shop-a", admin, "user.deactivate", str(host), "ok", 1),
        ("shop-a", admin, "user.profile", str(host), "ok", 1),
    ]

    # 原樣再存一次：什麼都沒改，不記。
    marker = _marker(url)
    r = client.put(f"/v/shop-a/api/admin/users/{host}", headers=_auth(tokens["a_admin"]),
                   json=_user_body("audit-host@shop.test", role=3, status="deactive", name="改了名字"))
    assert r.get_json()["changed"] is False
    assert _since(url, marker) == []


def test_rejected_operation_leaves_no_record(client, tokens, urls):
    url = urls["shop-a"]
    uid, _ = _new_user(urls, "shop-a", "audit-rejected@shop.test")
    marker = _marker(url)
    r = client.put(f"/v/shop-a/api/admin/users/{uid}", headers=_auth(tokens["a_admin"]),
                   json=_user_body("audit-rejected@shop.test", role=1, status="不存在的狀態"))
    assert r.status_code == 400
    assert _since(url, marker) == []
    assert _exec(url, "SELECT role FROM users WHERE id = %s", (uid,))[0] == 3


def test_operation_does_not_happen_if_its_record_cannot_be_written(client, tokens, monkeypatch, urls):
    from admin_utils import audit

    url = urls["shop-a"]
    uid, _ = _new_user(urls, "shop-a", "audit-rollback@shop.test")

    def cannot_write(*_args, **_kwargs):
        raise RuntimeError("紀錄寫不進去")

    monkeypatch.setattr(audit, "record", cannot_write)
    r = client.put(f"/v/shop-a/api/admin/users/{uid}", headers=_auth(tokens["a_admin"]),
                   json=_user_body("audit-rollback@shop.test", role=1))
    assert r.status_code == 500
    assert _exec(url, "SELECT role FROM users WHERE id = %s", (uid,))[0] == 3, "升級不該成立"


def test_script_status_and_settings_are_recorded_separately(client, tokens, urls):
    url = urls["shop-a"]
    saved = _exec(url, "SELECT status, extra_note FROM mmg WHERE id = 1")
    try:
        items = client.get("/v/shop-a/api/admin/mmg", headers=_auth(tokens["a_admin"])).get_json()["items"]
        item = next(i for i in items if i["id"] == 1)
        marker = _marker(url)
        r = client.put("/v/shop-a/api/admin/mmg/1", headers=_auth(tokens["a_admin"]),
                       json={**item, "status": "inactive"})
        assert r.status_code == 200, r.get_json()
        assert [row[2:4] for row in _since(url, marker)] == [("mmg.delist", "1")]

        marker = _marker(url)
        r = client.put("/v/shop-a/api/admin/mmg/1", headers=_auth(tokens["a_admin"]),
                       json={**item, "status": "active", "extra_note": "改一個設定"})
        assert r.status_code == 200, r.get_json()
        assert [row[2:4] for row in _since(url, marker)] == [("mmg.list", "1"), ("mmg.update", "1")]
    finally:
        _exec(url, "UPDATE mmg SET status = %s, extra_note = %s WHERE id = 1", saved)


def test_intro_edit_is_recorded(client, tokens, urls):
    url = urls["shop-a"]
    intro = client.get("/v/shop-a/api/admin/mmg/1/intro", headers=_auth(tokens["a_admin"])).get_json()
    marker = _marker(url)
    # 原樣存回去：簡介是整份覆蓋，存一次就是寫一次。
    r = client.put("/v/shop-a/api/admin/mmg/1/intro", headers=_auth(tokens["a_admin"]), json=intro)
    assert r.status_code == 200, r.get_json()
    assert [row[2:4] for row in _since(url, marker)] == [("mmg.intro", "1")]


def test_store_busy_day_is_recorded_only_when_it_changes(client, tokens, urls):
    url = urls["shop-a"]
    day = "2031-03-03"
    marker = _marker(url)
    assert client.post("/v/shop-a/api/admin/busy", headers=_auth(tokens["a_admin"]),
                       json={"date": day}).get_json()["added"]
    # 已經是忙碌日了，再設一次什麼都沒變。
    assert not client.post("/v/shop-a/api/admin/busy", headers=_auth(tokens["a_admin"]),
                           json={"date": day}).get_json()["added"]
    assert client.delete(f"/v/shop-a/api/admin/busy/{day}",
                         headers=_auth(tokens["a_admin"])).get_json()["removed"]
    assert [row[2:4] for row in _since(url, marker)] == [("busy.set", day), ("busy.clear", day)]


def test_booking_cancel_and_gm_confirm_are_recorded(client, tokens, urls):
    """B 店是「指定主持人」模式：主持人確認一筆，管理員再把它取消。"""
    url = urls["shop-b"]
    owner = _user_id(url, "owner@shop.test")
    gm, gm_token = _new_user(urls, "shop-b", "audit-b-gm@shop.test", role=2)
    player, player_token = _new_user(urls, "shop-b", "audit-b-player@shop.test")
    other, other_token = _new_user(urls, "shop-b", "audit-b-other@shop.test")
    booking = _exec(
        url,
        "INSERT INTO booking_record (mmg_id, player_id, session_date, session_time, day_type, status,"
        " gm1_user_id, gm1_confirmed, request_id)"
        " VALUES (1, %s, '2031-04-04', '15:00', 'weekday', 'gm_confirm', %s, false, %s) RETURNING id",
        (player, gm, str(uuid.uuid4())),
    )[0]

    marker = _marker(url)
    r = client.post(f"/v/shop-b/api/bookings/{booking}/confirm", headers=_auth(gm_token))
    assert r.status_code == 200, r.get_json()
    assert _since(url, marker) == [("shop-b", gm, "booking.gm_confirm", str(booking), "ok", 1)]

    # 別的玩家想看這一筆的聯絡方式：被擋，記一筆。
    marker = _marker(url)
    assert client.get(f"/v/shop-b/api/bookings/{booking}/detail",
                      headers=_auth(other_token)).status_code == 403
    assert _since(url, marker) == [("shop-b", other, "booking.view", str(booking), "denied", 1)]
    # 預訂者本人看自己的：照常，不記。
    marker = _marker(url)
    assert client.get(f"/v/shop-b/api/bookings/{booking}/detail",
                      headers=_auth(player_token)).status_code == 200
    assert _since(url, marker) == []

    item = client.get("/v/shop-b/api/admin/bookings/date/2031-04-04",
                      headers=_auth(tokens["b_owner"])).get_json()["items"]
    assert any(i["id"] == booking for i in item)
    marker = _marker(url)
    r = client.put(f"/v/shop-b/api/admin/bookings/{booking}", headers=_auth(tokens["b_owner"]), json={
        "mmg_id": 1, "player_id": player, "session_date": "2031-04-04", "session_time": "15:00",
        "day_type": "weekday", "status": "cancelled", "deposit": 0, "note": None,
        "gm_user_ids": [gm, None, None, None], "gm_confirmed": [True, False, False, False],
    })
    assert r.status_code == 200, r.get_json()
    assert _since(url, marker) == [("shop-b", owner, "booking.cancel", str(booking), "ok", 1)]


def test_tidy_is_recorded_before_it_runs(client, tokens, monkeypatch, urls):
    import jobs

    url = urls["shop-a"]
    marker = _marker(url)
    seen = []

    def fake_run_full(_pool):
        seen.append([row[2] for row in _since(url, marker)])
        return {}

    monkeypatch.setattr(jobs, "run_full", fake_run_full)
    r = client.post("/v/shop-a/api/admin/bookings/tidy", headers=_auth(tokens["a_admin"]), json={})
    assert r.status_code == 200
    assert seen == [["booking.tidy"]], "整理開始跑的時候，紀錄要已經寫進去了"


def test_clearing_someones_abuse_log_is_recorded(client, tokens, urls):
    url = urls["shop-b"]
    noisy, _ = _new_user(urls, "shop-b", "audit-noisy@shop.test")
    _exec(url, "INSERT INTO abuse_log (user_id, kind) VALUES (%s, 'bad_request')", (noisy,))
    marker = _marker(url)
    r = client.delete(f"/v/shop-b/api/admin/abuse?user_id={noisy}", headers=_auth(tokens["b_owner"]))
    assert r.get_json()["removed"] == 1
    assert [row[2:4] for row in _since(url, marker)] == [("abuse.clear", str(noisy))]


# ── 權限不足 ───────────────────────────────────────────────────


def test_denied_attempts_are_recorded_and_merged(client, tokens, urls):
    url = urls["shop-a"]
    prober, token = _new_user(urls, "shop-a", "audit-prober@shop.test")
    victim, _ = _new_user(urls, "shop-a", "audit-victim@shop.test")

    marker = _marker(url)
    for _ in range(3):
        r = client.put(f"/v/shop-a/api/admin/users/{victim}", headers=_auth(token), json={"role": 1})
        assert r.status_code == 403
    assert client.get("/v/shop-a/api/admin/users", headers=_auth(token)).status_code == 403
    # 網址上的字串不是日期就不記（那是呼叫端自己填的字）。
    assert client.delete("/v/shop-a/api/admin/busy/<script>", headers=_auth(token)).status_code == 403
    # 同一陣裡第二次以後的次數先記在記憶體，管理員打開紀錄頁時補寫（auth_utils/burst.py）。
    assert client.get("/v/shop-a/api/admin/audit", headers=_auth(tokens["a_admin"])).status_code == 200

    assert _since(url, marker) == [
        ("shop-a", prober, "user.update", str(victim), "denied", 3),   # 三次併成一列
        ("shop-a", prober, "user.view", None, "denied", 1),
        ("shop-a", prober, "busy.clear", None, "denied", 1),
    ]
    assert _exec(url, "SELECT role FROM users WHERE id = %s", (victim,))[0] == 3


def test_only_admins_can_read_the_log(client, tokens, urls):
    gm, gm_token = _new_user(urls, "shop-a", "audit-reader-gm@shop.test", role=2)
    player, player_token = _new_user(urls, "shop-a", "audit-reader@shop.test")
    for token in (gm_token, player_token):
        assert client.get("/v/shop-a/api/admin/audit", headers=_auth(token)).status_code == 403

    r = client.get("/v/shop-a/api/admin/audit", headers=_auth(tokens["a_admin"]))
    assert r.status_code == 200
    data = r.get_json()
    assert data["retention_days"] == 180
    tried = {i["actor_id"]: i for i in data["items"] if i["action"] == "audit.view"}
    for who in (gm, player):
        assert tried[who]["result"] == "denied"
        assert tried[who]["action_label"] == "查看操作紀錄"
    # 只能看：這一支之外沒有別的方法。
    assert client.delete("/v/shop-a/api/admin/audit", headers=_auth(tokens["a_admin"])).status_code == 405


def test_list_is_newest_first_paged_and_names_the_targets(client, tokens, urls):
    url = urls["shop-b"]
    owner = _user_id(url, "owner@shop.test")
    # 55 列，時間一列比一列早，最上面那一列是改角色、對象是 B 店管理員自己。
    for i in range(55):
        _exec(url, "INSERT INTO audit_log (tenant, actor_id, action, target, result, first_at, last_at) "
                   "VALUES ('shop-b', %s, 'busy.set', '2031-05-05', 'ok', "
                   "NOW() + make_interval(mins => %s), NOW() + make_interval(mins => %s))",
              (owner, 100 - i, 100 - i))
    _exec(url, "INSERT INTO audit_log (tenant, actor_id, action, target, result, first_at, last_at) "
               "VALUES ('shop-b', %s, 'user.role', %s, 'ok', NOW() + interval '200 minutes', "
               "NOW() + interval '200 minutes'), "
               "('shop-b', %s, 'mmg.delist', '1', 'ok', NOW() + interval '199 minutes', "
               "NOW() + interval '199 minutes')",
          (owner, str(owner), owner))

    first = client.get("/v/shop-b/api/admin/audit", headers=_auth(tokens["b_owner"])).get_json()
    assert len(first["items"]) == 50 and first["has_more"] is True
    times = [i["last_at"] for i in first["items"]]
    assert times == sorted(times, reverse=True)
    top, second = first["items"][0], first["items"][1]
    assert (top["action_label"], top["target_label"]) == ("改角色", f"使用者 #{owner} B管理員")
    assert (top["actor_name"], top["actor_email"]) == ("B管理員", "owner@shop.test")
    assert (second["action_label"], second["target_label"]) == ("下架劇本", "劇本 #1 《B店的劇本》")
    assert first["items"][2]["target_label"] == "2031-05-05"

    rest = client.get("/v/shop-b/api/admin/audit?start=51", headers=_auth(tokens["b_owner"])).get_json()
    assert rest["items"] and rest["items"][0]["last_at"] <= times[-1]
    assert not {i["id"] for i in rest["items"]} & {i["id"] for i in first["items"]}
    assert client.get("/v/shop-b/api/admin/audit?start=0",
                      headers=_auth(tokens["b_owner"])).status_code == 400


# ── 保留期限 ───────────────────────────────────────────────────


def test_daily_job_purges_records_older_than_180_days(client, monkeypatch, urls):
    from db import bookings as bookings_db
    from db import listing

    # 每日排程的其他步驟會改到別的測試留下的場次與劇本；這裡只看操作紀錄那一步。
    monkeypatch.setattr(bookings_db, "mark_ended_batch", lambda cur, **kw: 0)
    monkeypatch.setattr(bookings_db, "cancel_expired_batch", lambda cur: 0)
    monkeypatch.setattr(bookings_db, "expire_stale_waitlist_batch", lambda cur: 0)
    monkeypatch.setattr(bookings_db, "count_stale_booked", lambda cur: 0)
    monkeypatch.setattr(listing, "sync_status", lambda cur: {"listed": [], "delisted": []})

    url = urls["shop-a"]
    admin = _user_id(url, "admin@shop.test")
    insert = ("INSERT INTO audit_log (tenant, actor_id, action, result, first_at, last_at) "
              "VALUES ('shop-a', %s, 'booking.tidy', 'ok', NOW() - %s::interval, NOW() - %s::interval) "
              "RETURNING id")
    old = _exec(url, insert, (admin, "181 days", "181 days"))[0]
    kept = _exec(url, insert, (admin, "179 days", "179 days"))[0]
    # 被拒的那種會被併：第一次很久以前、最後一次在期限內，整列留著。
    merged = _exec(url, insert, (admin, "400 days", "10 days"))[0]

    r = client.post("/v/shop-a/api/jobs/daily", headers={"X-Job-Token": STORES["shop-a"]["job_token"]})
    assert r.status_code == 200, r.get_json()
    assert r.get_json()["audit_purged"] >= 1
    left = {row[0] for row in _rows(url, "SELECT id FROM audit_log WHERE id = ANY(%s)",
                                    ([old, kept, merged],))}
    assert left == {kept, merged}


# ── 兩家店、內容、代碼 ─────────────────────────────────────────


def test_each_store_keeps_its_own_log(client, tokens, urls):
    a, b = urls["shop-a"], urls["shop-b"]
    marker_a, marker_b = _marker(a), _marker(b)
    day = "2031-06-06"
    assert client.post("/v/shop-a/api/admin/busy", headers=_auth(tokens["a_admin"]),
                       json={"date": day}).get_json()["added"]
    try:
        assert [row[:1] + row[2:4] for row in _since(a, marker_a)] == [("shop-a", "busy.set", day)]
        assert _since(b, marker_b) == []
        items = client.get("/v/shop-b/api/admin/audit", headers=_auth(tokens["b_owner"])).get_json()["items"]
        assert all(i["tenant"] == "shop-b" for i in items)
    finally:
        client.delete(f"/v/shop-a/api/admin/busy/{day}", headers=_auth(tokens["a_admin"]))


def test_user_written_content_is_never_stored(client, tokens, urls):
    from admin_utils import audit

    url = urls["shop-a"]
    uid, _ = _new_user(urls, "shop-a", "audit-content@shop.test")
    words = "管理員打的一段字-7d1c"
    marker = _marker(url)
    r = client.put(f"/v/shop-a/api/admin/users/{uid}", headers=_auth(tokens["a_admin"]),
                   json=_user_body("audit-content@shop.test", name=words, phone="0912345678"))
    assert r.status_code == 200
    dumped = _rows(url, "SELECT row_to_json(a)::text FROM audit_log a WHERE id > %s", (marker,))
    assert dumped, "應該要有一筆「改姓名或聯絡資料」"
    assert not any(words in row[0] or "0912345678" in row[0] for row in dumped)

    # 程式那一層：對象不是編號或日期就拒絕。
    with pytest.raises(ValueError):
        audit.record(None, uid, "user.profile", words)
    # 資料表那一層：繞過程式直接寫，也寫不進去。
    with pytest.raises(psycopg.errors.CheckViolation):
        _exec(url, "INSERT INTO audit_log (tenant, actor_id, action, target, result) "
                   "VALUES ('shop-a', %s, 'user.profile', %s, 'ok')", (uid, words))
    with pytest.raises(psycopg.errors.CheckViolation):
        _exec(url, "INSERT INTO audit_log (tenant, actor_id, action, result) "
                   "VALUES ('shop-a', %s, %s, 'ok')", (uid, words))


def test_every_admin_and_gm_route_is_guarded_and_every_code_has_a_label(app_module):
    from admin_utils import audit

    app = app_module.app
    guarded = 0
    for rule in app.url_map.iter_rules():
        if rule.rule.startswith(("/api/admin/", "/api/gm/")):
            view = app.view_functions[rule.endpoint]
            assert getattr(view, "audit_action", None) in audit.ACTIONS, \
                f"{rule.rule} 沒有經過 require_role（權限不足時就不會留下紀錄）"
            guarded += 1
    assert guarded > 30

    # 程式裡寫死的代碼（_audit(...)、record_denied(...)、record_denied_in_tx(...)）都要在
    # ACTIONS 裡。路由沒有被測試打到的話，打錯字要等到正式環境存檔時才會 500，這裡先擋。
    used = set()
    for node in ast.walk(ast.parse(Path(app_module.__file__).read_text(encoding="utf-8"))):
        if isinstance(node, ast.Call):
            name = node.func.attr if isinstance(node.func, ast.Attribute) else getattr(node.func, "id", "")
            if name in ("_audit", "record_denied", "record_denied_in_tx"):
                used |= {a.value for a in node.args if isinstance(a, ast.Constant) and isinstance(a.value, str)}
    assert len(used) > 10
    assert used <= set(audit.ACTIONS), used - set(audit.ACTIONS)
    # 依前後比對選出來的代碼也是。
    picked = (set(audit._USER_STATUS_ACTION.values()) | set(audit._MMG_STATUS_ACTION.values())
              | {"user.email", "user.role", "user.profile", "user.update", "mmg.update",
                 "booking.cancel", "booking.status", "booking.update"})
    assert picked <= set(audit.ACTIONS)


def test_change_detection_picks_one_code_per_kind_of_change():
    from admin_utils.audit import booking_changes, mmg_changes, user_changes

    u = {"email": "a@shop.test", "role": 2, "status": "active", "name": "A", "line_id": None, "phone": None}
    assert user_changes(u, u) == []
    assert user_changes(u, {**u, "status": "banned", "email": "b@shop.test"}) == ["user.email", "user.ban"]
    assert user_changes({**u, "status": "deactive"}, u) == ["user.activate"]

    m = {"name": "X", "status": "active", "price": 100, "gm_slots": []}
    assert mmg_changes(m, m, schedule_changed=False) == []
    assert mmg_changes(m, m, schedule_changed=True) == ["mmg.update"]
    assert mmg_changes(m, {**m, "status": "preparing", "price": 200},
                       schedule_changed=False) == ["mmg.prepare", "mmg.update"]

    b = {"mmg_id": 1, "player_id": 2, "session_date": "2031-01-01", "session_time": "14:00",
         "day_type": "weekday", "deposit": 0, "note": None, "gm_user_ids": [3, None, None, None],
         "status": "gm_confirm"}
    assert booking_changes(b, b, changed=False) == []
    # 只勾了主持人「已確認」、狀態沒動：get_booking 看不出差別，靠 changed。
    assert booking_changes(b, b, changed=True) == ["booking.update"]
    assert booking_changes(b, {**b, "status": "cancelled"}, changed=True) == ["booking.cancel"]
    assert booking_changes(b, {**b, "status": "booked", "deposit": 500},
                           changed=True) == ["booking.status", "booking.update"]
