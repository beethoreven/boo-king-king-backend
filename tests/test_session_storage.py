"""登入 session 在資料庫裡只存 token 的雜湊（auth_utils/sessions.py、db/schema.py）。

資料庫的備份、匯出或查詢結果外流時，拿到的值不能直接拿來登入。升級前發出去的
token 照樣有效：遷移把每一列原地換成雜湊，閒置期限也照舊。
"""

from __future__ import annotations

import datetime as dt
import secrets
import threading

import psycopg
import pytest
from psycopg import sql

IP = {"X-Forwarded-For": "203.0.113.77"}


def _auth(token: str) -> dict:
    return {"Authorization": f"Bearer {token}", **IP}


def _tables_containing(url: str, needle: str) -> list[str]:
    """這個資料庫裡，哪幾張表有任何一列、任何一欄含有 needle。"""
    with psycopg.connect(url) as conn:
        tables = [r[0] for r in conn.execute(
            "SELECT table_name FROM information_schema.tables "
            "WHERE table_schema = 'public' AND table_type = 'BASE TABLE' ORDER BY table_name"
        ).fetchall()]
        return [
            t for t in tables
            if conn.execute(
                sql.SQL("SELECT EXISTS (SELECT 1 FROM {t} WHERE strpos(row_to_json({t})::text, %s) > 0)")
                .format(t=sql.Identifier(t)),
                (needle,),
            ).fetchone()[0]
        ]


def test_the_database_never_holds_the_raw_token(client, app_module, pg_cluster, monkeypatch):
    from auth_utils import sessions
    from auth_utils.google_auth import GoogleIdentity

    email = "raw-token-check@shop.test"
    monkeypatch.setattr(app_module, "verify_google_id_token", lambda t: GoogleIdentity(email, "sub-raw"))
    token = client.post("/v/shop-a/auth/login", json={"id_token": "x"}, headers=IP).get_json()["session_token"]
    assert client.get("/v/shop-a/auth/status", headers=_auth(token)).status_code == 200

    url = pg_cluster["shop_a"]
    assert _tables_containing(url, token) == [], "token 原文不能出現在資料庫的任何一張表"
    assert _tables_containing(url, sessions.hash_token(token)) == ["sessions"], \
        "存的是它的雜湊（不然上面那一條什麼都沒驗到）"


def test_a_signed_out_or_evicted_token_stops_working_at_once(client, app_module, pg_cluster, monkeypatch):
    """行程內的解析快取用雜湊當鍵。登出、被擠掉的那一張要立刻失效，不能靠快取
    再撐幾秒——放進快取與清掉快取用的鍵對不上，就清不掉。"""
    import tenancy
    from auth_utils import sessions

    monkeypatch.setattr(sessions, "_RESOLVE_TTL_SECONDS", 60.0)   # 整個測試期間都還在快取裡
    email = "cache-check@shop.test"
    with tenancy.use("shop-a"), psycopg.connect(pg_cluster["shop_a"]) as conn, conn.cursor() as cur:
        cur.execute(
            "INSERT INTO users (email, name, role) VALUES (%s, %s, 3) ON CONFLICT (email) DO NOTHING",
            (email, "快取測試"),
        )
        signed_out, evicted = sessions.create_session(cur, email), sessions.create_session(cur, email)
        conn.commit()
    for token in (signed_out, evicted):
        assert client.get("/v/shop-a/api/me", headers=_auth(token)).status_code == 200   # 進了快取

    assert client.post("/v/shop-a/auth/logout", headers=_auth(signed_out)).status_code == 200
    from auth_utils.google_auth import GoogleIdentity
    monkeypatch.setattr(app_module, "verify_google_id_token", lambda t: GoogleIdentity(email, "sub-cache"))
    for _ in range(sessions.MAX_SESSIONS_PER_EMAIL):   # 擠掉最久沒用的那一張
        assert client.post("/v/shop-a/auth/login", json={"id_token": "x"}, headers=IP).status_code == 200

    assert client.get("/v/shop-a/api/me", headers=_auth(signed_out)).status_code == 401, "登出的那張"
    assert client.get("/v/shop-a/api/me", headers=_auth(evicted)).status_code == 401, "被擠掉的那張"


# ── 升級前發的 token ────────────────────────────────────────────


def _empty_db(pg_cluster, name: str) -> str:
    """臨時叢集裡一個全新、還沒建任何表的資料庫。"""
    base = pg_cluster["shop_a"]   # postgresql://postgres@/shop_a?host=…&port=…
    with psycopg.connect(base.replace("/shop_a?", "/postgres?", 1), autocommit=True) as conn:
        conn.execute(sql.SQL("DROP DATABASE IF EXISTS {}").format(sql.Identifier(name)))
        conn.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
    return base.replace("/shop_a?", f"/{name}?", 1)


def _old_token() -> str:
    """升級前發的 token 長得一模一樣（隨機字串＋這家店的簽章），只是原文直接存進
    資料庫。要在 tenancy.use("shop-a") 裡呼叫。"""
    from auth_utils import sessions

    random_part = secrets.token_hex(20)
    return random_part + sessions._tag(random_part)


def _legacy_db(pg_cluster, name: str, rows: dict) -> str:
    """升級前的資料庫：sessions 表的欄位叫 token、存原文。
    rows 是 token → (email, created_at, last_seen_at)。"""
    url = _empty_db(pg_cluster, name)
    with psycopg.connect(url) as conn, conn.cursor() as cur:
        cur.execute("""
            CREATE TABLE sessions (
                token TEXT PRIMARY KEY,
                email TEXT NOT NULL,
                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                last_seen_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            )
        """)
        cur.executemany(
            "INSERT INTO sessions (token, email, created_at, last_seen_at) VALUES (%s, %s, %s, %s)",
            [(token, *row) for token, row in rows.items()],
        )
        conn.commit()
    return url


def _boot(url: str) -> None:
    """新版的一次開機：對這個資料庫跑一次建表與遷移。要在 tenancy.use 裡呼叫。"""
    from db.schema import ensure_schema

    with psycopg.connect(url) as conn, conn.cursor() as cur:
        ensure_schema(cur)
        conn.commit()


def _stored(url: str) -> dict:
    with psycopg.connect(url) as conn:
        rows = conn.execute("SELECT token_hash, email, created_at, last_seen_at FROM sessions").fetchall()
    return {h: (e, c, s) for h, e, c, s in rows}


def test_sessions_issued_before_the_upgrade_keep_working(app_module, pg_cluster):
    import tenancy
    from auth_utils import sessions

    now = dt.datetime.now(dt.timezone.utc).replace(microsecond=0)
    with tenancy.use("shop-a"):
        active, idle = _old_token(), _old_token()
        before = {
            active: ("still-here@shop.test", now - dt.timedelta(days=30), now - dt.timedelta(days=1)),
            idle: ("long-gone@shop.test", now - dt.timedelta(days=200),
                   now - dt.timedelta(days=sessions.SESSION_IDLE_DAYS + 10)),
        }
        url = _legacy_db(pg_cluster, "legacy_sessions", before)

        for boot in ("升級後第一次開機", "第二次開機"):   # 第二次不能把雜湊再雜湊一次
            _boot(url)
            assert _stored(url) == {sessions.hash_token(t): row for t, row in before.items()}, \
                f"{boot}：每一列原地換成雜湊，其他欄位原封不動"
            assert _tables_containing(url, active) == [] and _tables_containing(url, idle) == []

        with psycopg.connect(url) as conn, conn.cursor() as cur:
            assert sessions.resolve_session(cur, active) == "still-here@shop.test", "已經登入的人不用重新登入"
            assert sessions.resolve_session(cur, idle) is None, "閒置期限照舊"
            conn.commit()


def test_old_code_still_running_during_the_switch_gets_an_error_not_a_miss(app_module, pg_cluster):
    """部署切換的那幾十秒，還沒停的舊行程照舊用 token 欄位查、寫。要直接出錯（前端
    看到 500，存著的登入憑證留著），不能查不到（回 401，前端會清掉憑證、把人登出），
    也不能寫進一筆原文。這是遷移刻意把欄位改名的理由。"""
    import tenancy

    with tenancy.use("shop-a"):
        token = _old_token()
        now = dt.datetime.now(dt.timezone.utc)
        url = _legacy_db(pg_cluster, "legacy_switch", {token: ("switching@shop.test", now, now)})
        _boot(url)
    with psycopg.connect(url) as conn:
        with pytest.raises(psycopg.errors.UndefinedColumn):
            conn.execute("SELECT email FROM sessions WHERE token = %s", (token,))
    with psycopg.connect(url) as conn:
        with pytest.raises(psycopg.errors.UndefinedColumn):
            conn.execute("INSERT INTO sessions (token, email) VALUES (%s, %s)", ("0" * 64, "x@shop.test"))


def test_workers_booting_at_once_hash_each_token_exactly_once(app_module, pg_cluster):
    """正式環境好幾個 worker 同時開機、同時跑遷移。只能換一次：換兩次的話，
    所有人一起被登出。"""
    import tenancy
    from auth_utils import sessions

    with tenancy.use("shop-a"):
        token = _old_token()
    now = dt.datetime.now(dt.timezone.utc).replace(microsecond=0)
    row = ("many-workers@shop.test", now, now)
    url = _legacy_db(pg_cluster, "legacy_workers", {token: row})

    start, errors = threading.Barrier(4), []

    def worker():
        try:
            with tenancy.use("shop-a"):
                start.wait()
                _boot(url)
        except Exception as exc:   # noqa: BLE001 - 收起來在主執行緒裡斷言
            errors.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=60)
    assert errors == []
    assert _stored(url) == {sessions.hash_token(token): row}


def test_a_copy_of_the_old_table_in_another_schema_is_left_alone(app_module, pg_cluster):
    """部署前有人手動備份一份舊的 sessions 表到別的 schema（裡面還是 token 欄位）。
    之後的每一次開機都不能把它當成這張表，否則遷移會對已經換好的表再跑一次而開不起來。"""
    import tenancy
    from auth_utils import sessions

    with tenancy.use("shop-a"):
        token = _old_token()
    now = dt.datetime.now(dt.timezone.utc).replace(microsecond=0)
    row = ("backed-up@shop.test", now, now)
    url = _legacy_db(pg_cluster, "legacy_backup", {token: row})
    with psycopg.connect(url) as conn:
        conn.execute("CREATE SCHEMA backup")
        conn.execute("CREATE TABLE backup.sessions AS TABLE public.sessions")
        conn.commit()
    with tenancy.use("shop-a"):
        _boot(url)
        _boot(url)
    assert _stored(url) == {sessions.hash_token(token): row}
