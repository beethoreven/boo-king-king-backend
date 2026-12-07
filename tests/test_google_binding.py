"""登入時 Google 帳號也要對得上，不是只看 email（auth_utils/whitelist.py 的
bind_google_account，理由見 db/schema.py 的 google_sub）。

同一個 email 可能換了主人（網域信箱收回再發給別人）：新主人的 Google 帳號 email 一樣、
編號不一樣，不能因此登進原本那個人的帳號。

  - 第一次登入記下編號，之後同一個 Google 帳號照常登入
  - 第一次記下時，那個 email 原本的 session（沒比對過 Google 帳號）全部撤銷；之後的
    登入只比對，不登出本人其他裝置
  - 編號不同：403、不發 session、記下的編號不變、操作紀錄記一筆（連續試併成一列）
  - 停權的帳號一樣要比對（他們拿得到 session）
  - 兩個 Google 帳號同時第一次登入，只有一個記得進去
  - 讀到帳號之後 email 剛好被改：不記、不發 session，請他重登
  - 自己註冊的人：登入時編號先放在 session，註冊時寫進帳號（只認 session 上的，
    不認請求內容），寫完清掉；同一個 email 別的 Google 帳號登入的 session 撤銷
  - 管理員新增帳號：那個 email 之前登入拿到的 session 撤銷
  - 管理員改 email：綁定清掉、新舊兩個 email 的 session 撤銷；只差大小寫不算改
  - 刪除帳號：編號清掉
  - 欄位都在之後，開機時的 schema 檢查不能鎖住 sessions
"""

from __future__ import annotations

import threading
import time

import psycopg
import pytest

IP = {"X-Forwarded-For": "203.0.113.78"}


@pytest.fixture(autouse=True)
def _seeded(tokens):
    """A 店的管理員（tokens["a_admin"]）要先就位，改 email 的測試要用。"""


@pytest.fixture()
def url(pg_cluster) -> str:
    return pg_cluster["shop_a"]


def _auth(token: str) -> dict:
    return {"Authorization": f"Bearer {token}", **IP}


def _one(url: str, query: str, params=()):
    with psycopg.connect(url) as conn:
        row = conn.execute(query, params).fetchone()
    return row[0] if row else None


def _new_user(url: str, email: str, *, status: str = "active") -> int:
    """既有的帳號（管理員新增的、或這一版之前就註冊的）：還沒有記下 Google 帳號。"""
    with psycopg.connect(url) as conn:
        uid = conn.execute(
            "INSERT INTO users (email, name, role, status) VALUES (%s, %s, 3, %s) RETURNING id",
            (email, email.split("@")[0], status),
        ).fetchone()[0]
        conn.commit()
    return uid


def _login(client, app_module, monkeypatch, email: str, sub: str):
    """用 email 是 email、編號是 sub 的 Google 帳號登入。"""
    from auth_utils.google_auth import GoogleIdentity

    monkeypatch.setattr(app_module, "verify_google_id_token", lambda t: GoogleIdentity(email, sub))
    return client.post("/v/shop-a/auth/login", json={"id_token": "x"}, headers=IP)


def _stored_sub(url: str, email: str):
    return _one(url, "SELECT google_sub FROM users WHERE email = %s", (email,))


def _session_count(url: str, email: str) -> int:
    return _one(url, "SELECT count(*) FROM sessions WHERE email = %s", (email,))


def test_the_first_login_binds_and_a_different_google_account_is_refused(client, app_module, url, monkeypatch):
    email = "bind-first@shop.test"
    uid = _new_user(url, email)
    assert _stored_sub(url, email) is None

    assert _login(client, app_module, monkeypatch, email, "owner-sub").status_code == 200
    assert _stored_sub(url, email) == "owner-sub"
    assert _login(client, app_module, monkeypatch, email, "owner-sub").status_code == 200, \
        "同一個 Google 帳號照常登入"

    sessions_before = _session_count(url, email)
    marker = _one(url, "SELECT COALESCE(MAX(id), 0) FROM audit_log")
    for _ in range(2):
        r = _login(client, app_module, monkeypatch, email, "new-owner-sub")
        assert r.status_code == 403
        assert r.get_json()["code"] == "google_account_mismatch"
        assert "session_token" not in r.get_json()
    assert _session_count(url, email) == sessions_before, "被擋下的不能多一張 session"
    assert _stored_sub(url, email) == "owner-sub", "不自動改綁"
    with psycopg.connect(url) as conn:
        rows = conn.execute(
            "SELECT tenant, actor_id, action, target, result, hits FROM audit_log "
            "WHERE id > %s ORDER BY id", (marker,),
        ).fetchall()
    assert rows == [("shop-a", uid, "user.google_mismatch", None, "denied", 2)], \
        "記在那個帳號名下，連續試的併成一列"
    with psycopg.connect(url) as conn:
        whole = conn.execute(
            "SELECT row_to_json(a)::text FROM audit_log a WHERE id > %s", (marker,),
        ).fetchone()[0]
    for kept_out in (email, "owner-sub", "new-owner-sub"):
        assert kept_out not in whole, "操作紀錄只記帳號、代碼與結果，不記 email 與 Google 帳號編號"


def test_the_first_binding_signs_out_sessions_from_before_the_account_was_bound(
        client, app_module, url, monkeypatch):
    """綁定上線之前就有的帳號：users 沒記 Google 帳號，之前發的 session 也沒暫放編號，
    看不出是誰拿到的。主人第一次登入、記下編號時，那些 session 全部撤銷；之後的登入
    只比對，不再登出本人其他裝置。"""
    import tenancy
    from auth_utils import sessions

    email = "bind-legacy@shop.test"
    _new_user(url, email)
    with tenancy.use("shop-a"), psycopg.connect(url) as conn, conn.cursor() as cur:
        before_binding = sessions.create_session(cur, email)   # 綁定上線之前發的
        conn.commit()
    assert client.get("/v/shop-a/auth/status", headers=_auth(before_binding)).status_code == 200

    first = _login(client, app_module, monkeypatch, email, "legacy-owner").get_json()["session_token"]
    assert _stored_sub(url, email) == "legacy-owner"
    assert client.get("/v/shop-a/auth/status", headers=_auth(before_binding)).status_code == 401, \
        "沒比對過 Google 帳號的 session，在帳號第一次記下編號時撤銷"

    second = _login(client, app_module, monkeypatch, email, "legacy-owner").get_json()["session_token"]
    status = {name: client.get("/v/shop-a/auth/status", headers=_auth(t)).status_code
              for name, t in (("first", first), ("second", second))}
    assert status == {"first": 200, "second": 200}, "記下之後的登入只比對，不登出本人其他裝置"


def test_a_banned_account_is_checked_too(client, app_module, url, monkeypatch):
    """停權的帳號拿得到 session（他要看得到「已停權」），所以一樣要比對。"""
    email = "bind-banned@shop.test"
    _new_user(url, email, status="banned")
    first = _login(client, app_module, monkeypatch, email, "banned-owner")
    assert first.status_code == 200 and first.get_json()["authorized"] is False
    assert _login(client, app_module, monkeypatch, email, "someone-else").status_code == 403


def test_two_google_accounts_signing_in_first_at_once_only_one_is_bound(app_module, url):
    """第一個記下編號、還沒 commit 時，第二個進來：它要等第一個 commit，讀到的是
    第一個記下的編號，被擋下——不能兩個都以為自己是第一次。"""
    from auth_utils import whitelist

    uid = _new_user(url, "bind-race@shop.test")
    holding = threading.Event()
    results = {}

    user = {"id": uid, "email": "bind-race@shop.test"}

    def first():
        with psycopg.connect(url) as conn, conn.cursor() as cur:
            results["first"] = whitelist.bind_google_account(cur, user, "sub-1")
            holding.set()
            time.sleep(0.3)
            conn.commit()

    def second():
        holding.wait(5)
        with psycopg.connect(url) as conn, conn.cursor() as cur:
            results["second"] = whitelist.bind_google_account(cur, user, "sub-2")
            conn.commit()

    threads = [threading.Thread(target=first), threading.Thread(target=second)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(10)
    assert results == {"first": whitelist.Binding.FIRST, "second": whitelist.Binding.OTHER}
    assert _stored_sub(url, "bind-race@shop.test") == "sub-1"


def test_an_email_changed_right_after_the_account_was_read_is_not_bound(
        client, app_module, url, monkeypatch):
    """登入讀到帳號之後、記下編號之前，管理員把這個帳號的 email 改掉了：不能把舊 email
    的 Google 帳號記到這個已經換了 email 的帳號上（新 email 的主人會登不進來），也不發
    session、不記操作紀錄，請他再登入一次。"""
    from auth_utils import whitelist

    old, new = "bind-moving@shop.test", "bind-moved@shop.test"
    uid = _new_user(url, old)
    real_get_user = whitelist.get_user

    def read_then_admin_changes_email(cur, email, *, fresh=False):
        user = real_get_user(cur, email, fresh=fresh)
        with psycopg.connect(url) as admin:
            admin.execute("UPDATE users SET email = %s WHERE id = %s", (new, uid))
            admin.commit()
        return user

    monkeypatch.setattr(whitelist, "get_user", read_then_admin_changes_email)
    marker = _one(url, "SELECT COALESCE(MAX(id), 0) FROM audit_log")
    r = _login(client, app_module, monkeypatch, old, "old-email-owner")
    assert r.status_code == 409
    assert "session_token" not in r.get_json()
    assert _stored_sub(url, new) is None, "不能記到換了 email 的帳號上"
    assert _session_count(url, old) == 0
    assert _one(url, "SELECT count(*) FROM audit_log WHERE id > %s", (marker,)) == 0


def _register(client, token: str, **extra):
    return client.post("/v/shop-a/auth/register", headers=_auth(token),
                       json={"name": "註冊者", "line_id": "reg-line", "phone": "0900000000", **extra})


def _hash(token: str) -> str:
    from auth_utils.sessions import hash_token

    return hash_token(token)


def _parked_sub(url: str, token: str):
    return _one(url, "SELECT google_sub FROM sessions WHERE token_hash = %s", (_hash(token),))


def test_self_registration_binds_the_account_used_to_sign_in(client, app_module, url, monkeypatch):
    email = "bind-register@shop.test"
    r = _login(client, app_module, monkeypatch, email, "registrant-sub")
    assert r.get_json()["registered"] is False
    token = r.get_json()["session_token"]
    assert _parked_sub(url, token) == "registrant-sub"

    # 請求內容夾帶別的編號：不採用，只認登入時存在伺服器上那張 session 的。
    r = _register(client, token, google_sub="picked-by-client", sub="picked-by-client")
    assert r.status_code == 201
    assert _stored_sub(url, email) == "registrant-sub", "註冊那一刻就記下，而且是 session 上的那一個"
    assert _parked_sub(url, token) is None, "寫進帳號之後，session 上暫放的編號清掉"
    assert client.get("/v/shop-a/auth/status", headers=_auth(token)).status_code == 200, \
        "註冊用的那張 session 照常可用"
    assert _login(client, app_module, monkeypatch, email, "someone-else").status_code == 403


def test_registering_signs_out_other_google_accounts_that_signed_in_with_the_email(
        client, app_module, url, monkeypatch):
    """還沒註冊的 email，前後兩個 Google 帳號都可能登入過（email 換了主人）。帳號一建好，
    不是同一個 Google 帳號的 session 都要撤銷，否則它們直接就是這個帳號的 session。"""
    email = "bind-claimed@shop.test"

    def sign_in(sub):
        r = _login(client, app_module, monkeypatch, email, sub)
        assert r.get_json()["registered"] is False
        return r.get_json()["session_token"]

    unknown = sign_in("before-this-version")
    with psycopg.connect(url) as conn:
        # 這一版之前發的 session 沒有暫放編號：看不出是誰登入的。
        conn.execute("UPDATE sessions SET google_sub = NULL WHERE token_hash = %s", (_hash(unknown),))
        conn.commit()
    earlier_owner = sign_in("earlier-owner")
    registrant, registrant_phone = sign_in("registrant"), sign_in("registrant")

    assert _register(client, registrant).status_code == 201
    status = {name: client.get("/v/shop-a/auth/status", headers=_auth(t)).status_code
              for name, t in (("earlier_owner", earlier_owner), ("unknown", unknown),
                              ("registrant", registrant), ("registrant_phone", registrant_phone))}
    assert status == {"earlier_owner": 401, "unknown": 401, "registrant": 200, "registrant_phone": 200}, \
        "別的 Google 帳號、看不出是誰的都撤銷；同一個 Google 帳號的其他裝置留著"
    assert _parked_sub(url, registrant_phone) is None
    assert _login(client, app_module, monkeypatch, email, "earlier-owner").status_code == 403


def test_registering_with_a_session_from_before_this_version_binds_at_the_next_sign_in(
        client, app_module, url, monkeypatch):
    """這一版之前登入、還沒註冊的人：session 上沒有暫放編號，註冊時寫不進去，下次登入
    才記。那張 session 照常可用；其他的看不出是誰登入的，全部撤銷。"""
    email = "bind-old-session@shop.test"
    used = _login(client, app_module, monkeypatch, email, "returning").get_json()["session_token"]
    other = _login(client, app_module, monkeypatch, email, "returning").get_json()["session_token"]
    with psycopg.connect(url) as conn:
        conn.execute("UPDATE sessions SET google_sub = NULL WHERE token_hash = %s", (_hash(used),))
        conn.commit()

    assert _register(client, used).status_code == 201
    assert _stored_sub(url, email) is None
    assert client.get("/v/shop-a/auth/status", headers=_auth(used)).status_code == 200
    assert client.get("/v/shop-a/auth/status", headers=_auth(other)).status_code == 401
    assert _login(client, app_module, monkeypatch, email, "returning").status_code == 200
    assert _stored_sub(url, email) == "returning"


def test_an_account_added_by_the_admin_signs_out_sessions_from_before_it_existed(
        client, app_module, url, monkeypatch, tokens):
    email = "bind-added@shop.test"
    before = _login(client, app_module, monkeypatch, email, "whoever").get_json()["session_token"]
    r = client.post("/v/shop-a/api/admin/users", headers=_auth(tokens["a_admin"]),
                    json={"email": email, "name": "店家新增", "role": 3, "status": "active"})
    assert r.status_code == 201
    assert client.get("/v/shop-a/auth/status", headers=_auth(before)).status_code == 401, \
        "還沒有帳號時登入拿到的 session，不能直接變成這個帳號的"
    assert _login(client, app_module, monkeypatch, email, "the-owner").status_code == 200
    assert _stored_sub(url, email) == "the-owner"


def test_signing_in_clears_sessions_left_over_from_before_the_account_had_an_owner(
        client, app_module, url, monkeypatch):
    """帳號有了主人的那一刻（註冊、新增、改 email）會撤銷別人的 session，但剛好同時登入、
    晚一步才寫進來的那幾張撤銷不到：它們還暫放著登入時的編號。主人下一次登入時收掉。"""
    import tenancy
    from auth_utils import sessions

    email = "bind-late@shop.test"
    _new_user(url, email)
    owner = _login(client, app_module, monkeypatch, email, "late-owner").get_json()["session_token"]
    with tenancy.use("shop-a"), psycopg.connect(url) as conn, conn.cursor() as cur:
        late_stranger = sessions.create_session(cur, email, google_sub="late-stranger")
        late_owner = sessions.create_session(cur, email, google_sub="late-owner")
        conn.commit()

    assert _login(client, app_module, monkeypatch, email, "late-owner").status_code == 200
    status = {name: client.get("/v/shop-a/auth/status", headers=_auth(t)).status_code
              for name, t in (("owner", owner), ("late_stranger", late_stranger),
                              ("late_owner", late_owner))}
    assert status == {"owner": 200, "late_stranger": 401, "late_owner": 200}
    assert _parked_sub(url, late_owner) is None


def test_changing_the_email_clears_the_binding_and_signs_out_both_emails(
        client, app_module, url, monkeypatch, tokens):
    old, new = "bind-old@shop.test", "bind-new@shop.test"
    uid = _new_user(url, old)
    old_token = _login(client, app_module, monkeypatch, old, "old-account").get_json()["session_token"]
    assert _stored_sub(url, old) == "old-account"
    stranger = _login(client, app_module, monkeypatch, new, "stranger").get_json()["session_token"]

    r = client.put(f"/v/shop-a/api/admin/users/{uid}", headers=_auth(tokens["a_admin"]),
                   json={"email": new, "name": "換信箱", "role": 3, "status": "active",
                         "line_id": None, "phone": None})
    assert r.status_code == 200
    assert _stored_sub(url, new) is None, "新的 email 下次登入再記"
    assert client.get("/v/shop-a/auth/status", headers=_auth(old_token)).status_code == 401, \
        "舊 email 的 session 要撤銷（留著的話，舊 email 一有帳號，這張就變成那個帳號的）"
    assert client.get("/v/shop-a/auth/status", headers=_auth(stranger)).status_code == 401, \
        "新 email 還沒有帳號時登入拿到的 session 也要撤銷，不能直接變成這個帳號的"
    assert _login(client, app_module, monkeypatch, new, "new-account").status_code == 200
    assert _stored_sub(url, new) == "new-account"


def test_saving_an_email_that_only_differs_in_case_keeps_the_binding(
        client, app_module, url, monkeypatch, tokens):
    """資料庫裡存了大寫的 email，管理員只是改個電話：存檔時 email 順手轉成小寫，
    那不是換了 email，綁定與 session 都要留著。"""
    stored, typed = "Bind-Case@Shop.test", "bind-case@shop.test"
    uid = _new_user(url, stored)
    token = _login(client, app_module, monkeypatch, typed, "case-owner").get_json()["session_token"]
    r = client.put(f"/v/shop-a/api/admin/users/{uid}", headers=_auth(tokens["a_admin"]),
                   json={"email": typed, "name": "大小寫", "role": 3, "status": "active",
                         "line_id": None, "phone": "0911111111"})
    assert r.status_code == 200
    assert _stored_sub(url, typed) == "case-owner"
    assert client.get("/v/shop-a/auth/status", headers=_auth(token)).status_code == 200


def test_deleting_the_account_clears_the_google_account_id(client, app_module, url, monkeypatch):
    email = "bind-delete@shop.test"
    _new_user(url, email)
    token = _login(client, app_module, monkeypatch, email, "leaving-sub").get_json()["session_token"]
    assert _stored_sub(url, email) == "leaving-sub"
    assert client.post("/v/shop-a/api/profile/delete", headers=_auth(token)).status_code == 200
    assert _stored_sub(url, email) is None
    r = _login(client, app_module, monkeypatch, email, "leaving-sub")
    assert r.get_json()["code"] == "deleted"
    assert _stored_sub(url, email) is None, "已刪除的帳號登入時不記"


def test_a_restart_does_not_lock_sessions_against_requests_reading_it(app_module, url):
    """欄位都在之後，每個行程開機跑的 schema 檢查不能去拿 sessions 的表鎖：正在讀它的
    請求會被擋住，跟開機那段互等就是死結（見 db/schema.py 的 _ensure_sessions）。"""
    import tenancy
    from db import schema

    with psycopg.connect(url) as request, psycopg.connect(url) as booting:
        request.execute("SELECT count(*) FROM sessions").fetchone()  # 交易開著，讀取的鎖拿著
        booting.execute("SET lock_timeout = '2s'")
        with tenancy.use("shop-a"), booting.cursor() as cur:
            schema.ensure_schema(cur)
        booting.rollback()
        request.rollback()
