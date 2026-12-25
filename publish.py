"""把公開的劇本簡介（內容與圖片）放到這家店的前端站，訪客不必經過這個後端。

簡介頁不用登入、網址會拿去打廣告，誰都能一直重新整理。內容從這裡送的話，每一次瀏覽都
用到這台機器的流量與運算，快取沒有時還要叫醒資料庫。這些內容只有店家存檔時才會變，所以
改成存檔時就推一份到前端站（Cloudflare 的 Workers KV），之後的瀏覽全部由那邊回。

## 怎麼推

    後端 ── PUT /_publish/<名字>，附內容與票券 ──▶ 前端站的 Worker（web 的 worker/）
    後端 ◀── POST /api/publish/verify：這張票券是你發的嗎 ── Worker
    後端 ── 是（純運算，不碰資料庫）──▶ Worker 才寫進 KV

票券是用這家店自己的秘密簽的（從資料庫連線字串導出，同登入憑證的作法），綁定動作、名字
與內容的雜湊，兩分鐘就過期。兩邊因此不需要共用任何金鑰：Worker 只相信它設定檔裡寫的那個
後端，而那個後端認得自己簽的東西。

## 推哪些：比對出差別，補齊

不是「改了什麼就推什麼」，而是每次都拿「該公開的」（db/intro.public_objects）跟「已經放上
去的」（published_object 表）比，補上差別：少的放、多的拿掉。所以

  - 中途失敗、部署到一半、漏掉一次，下一次跑都會自己補回來；
  - 下架劇本、刪掉圖片，前端站上的那一份也會跟著消失；
  - 第一次上線時什麼都還沒放，跑一次就是把既有的全部放上去。

跑的時機：管理員存檔之後（after_change）、服務啟動時（start_boot_sync）、每日批次。

★ 同一家店同時只有一個在推（資料庫的 advisory lock）。兩個同時推同一個名字的話，先讀到
  舊內容的那一個可能後送到，把新的蓋掉。
★ 只有部署環境才推。本機開發與測試沒有那個前端站，也不該動到真的那一個。
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import os
import re
import threading
import time

import psycopg
import requests

import tenancy
from db import intro as intro_db
from db import published as published_db
from db.connection import pool
from redact import redact_secrets

log = logging.getLogger(__name__)

# Render 會在每個服務設 RENDER=true。要在別的地方打開（或整個關掉）就設 PUBLISH_INTRO。
_ENABLED = os.environ.get("PUBLISH_INTRO", "on" if os.environ.get("RENDER") else "off") == "on"

TICKET_SECONDS = 120
_TIMEOUT = (5, 20)            # 連線、等回應
# 有人在等的時候（管理員存檔、場次整理、排程）整件事最多花多久。前端站不回應時，每個檔案
# 都等滿的話要將近一分鐘；時間到了就先回，剩下的之後補（見 after_change）。
WAIT_SECONDS = 15.0
_RETRY_AFTER_SECONDS = 1.0
# 一輪推完之後再比一次：推的途中有人存檔的話，那一份也要補上。
_MAX_ROUNDS = 3
# 啟動之後隔多久試一次，成功就停。部署切換的那一段，收到驗票請求的可能還是舊的那一台。
_BOOT_DELAYS = (5, 60, 180, 420)

# 前端站上的檔案名字。worker/index.js 用同一個形狀把關，兩邊要一致。
NAME = re.compile(
    r"intro/[0-9]{1,9}\.json|img/[0-9]{1,9}/(?:cover|character-[0-9]{1,9})-[0-9]{1,9}\.webp"
)
_DIGEST = re.compile(r"[0-9a-f]{64}")
_TICKET = re.compile(r"([0-9]{10})\.([0-9a-f]{64})")


class PublishError(RuntimeError):
    """沒有放成功。下一次跑會自己補，訊息給 log 看。"""


class _Status:
    __slots__ = ("last_ok", "last_error")

    def __init__(self) -> None:
        self.last_ok: float | None = None
        self.last_error: str | None = None


_status = tenancy.PerTenant(_Status)


# ── 票券 ─────────────────────────────────────────────────────────


def _signature(method: str, name: str, digest: str, expires: str) -> str:
    key = hmac.new(
        tenancy.current().database_url.encode(), b"boo-king-king/publish/v1", hashlib.sha256
    ).digest()
    message = "\n".join((method, name, digest, expires)).encode()
    return hmac.new(key, message, hashlib.sha256).hexdigest()


def ticket(method: str, name: str, body: bytes) -> str:
    expires = str(int(time.time()) + TICKET_SECONDS)
    return f"{expires}.{_signature(method, name, hashlib.sha256(body).hexdigest(), expires)}"


def verify(method, name, digest, given) -> bool:
    """這張票券是不是這家店簽的、還沒過期，而且簽的就是這個動作、這個名字、這份內容。"""
    if not all(isinstance(v, str) for v in (method, name, digest, given)):
        return False
    m = _TICKET.fullmatch(given)
    if not (m and method in ("PUT", "DELETE") and NAME.fullmatch(name) and _DIGEST.fullmatch(digest)):
        return False
    expires, signature = m.groups()
    if int(expires) < time.time():
        return False
    return hmac.compare_digest(signature, _signature(method, name, digest, expires))


# ── 推 ───────────────────────────────────────────────────────────


def _site() -> str | None:
    """這家店的前端站（ALLOWED_ORIGINS 裡第一個 https 的）。沒有就不推。"""
    return next((o for o in tenancy.current().allowed_origins if o.startswith("https://")), None)


def enabled() -> bool:
    return _ENABLED and _site() is not None


def _timeout(deadline: float | None) -> tuple[float, float]:
    """下一個請求最多等多久。有期限的話不超過剩下的時間，已經到了就拋例外。"""
    if deadline is None:
        return _TIMEOUT
    left = deadline - time.monotonic()
    if left <= 0:
        raise PublishError("時間到了，剩下的之後再補")
    return min(_TIMEOUT[0], left), min(_TIMEOUT[1], left)


def _send(method: str, name: str, body: bytes, deadline: float | None) -> None:
    problem = ""
    for attempt in range(2):
        if attempt:
            time.sleep(_RETRY_AFTER_SECONDS)
            if deadline is not None and time.monotonic() >= deadline:
                break               # 沒時間再試，照第一次的原因回報
        timeout = _timeout(deadline)
        try:
            r = requests.request(
                method, f"{_site()}/_publish/{name}", data=body, timeout=timeout, allow_redirects=False,
                headers={"X-Publish-Ticket": ticket(method, name, body),
                         "Content-Type": "application/octet-stream"},
            )
        except requests.RequestException as exc:
            problem = type(exc).__name__
            continue
        if r.status_code == 204:
            return
        problem = f"HTTP {r.status_code}"
    raise PublishError(f"{method} {name}：{problem}")


def _site_is_empty(have: dict[str, str], deadline: float | None) -> bool:
    """紀錄說放過了，前端站上卻沒有：換了一個新的站，或那邊的資料被清掉了。"""
    name = next((n for n in sorted(have) if n.startswith("intro/")), None)
    if name is None:
        return False
    try:
        return requests.get(f"{_site()}/{name}", timeout=_timeout(deadline)).status_code == 404
    except requests.RequestException:
        return False


def _round(conn, *, check_site: bool, deadline: float | None) -> int:
    """比對一次、補上差別，回傳動了幾個。每一句 SQL 之後都 commit：送出去的那幾秒不能
    留著開著的交易。"""
    with conn.cursor() as cur:
        # 內容與圖片是分好幾句讀的。同一個快照裡讀，才不會內容寫著第 3 版的圖、清單裡卻
        # 只有剛換上的第 4 版。
        cur.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
        wanted = intro_db.public_objects(cur)
        have = published_db.fingerprints(cur)
        conn.commit()
        if check_site and _site_is_empty(have, deadline):
            published_db.forget_all(cur)
            conn.commit()
            have = {}

        changed = 0
        # 圖先放、內容後放：內容裡寫著圖的網址，反過來的話訪客會先看到破圖。
        for name in sorted((n for n in wanted if have.get(n) != wanted[n].fingerprint),
                           key=lambda n: (n.startswith("intro/"), n)):
            body = wanted[name].body
            if body is None:
                body = intro_db.image_bytes(cur, wanted[name])
                conn.commit()
                if body is None:
                    continue        # 剛剛被換掉了，下一輪會看到新的
            _send("PUT", name, body, deadline)
            published_db.mark(cur, name, wanted[name].fingerprint)
            conn.commit()
            changed += 1
        for name in sorted(set(have) - set(wanted)):
            _send("DELETE", name, b"", deadline)
            published_db.forget(cur, name)
            conn.commit()
            changed += 1
    return changed


def sync(*, check_site: bool = False, within: float | None = WAIT_SECONDS) -> int:
    """把目前這家店該公開的都放上去，回傳動了幾個檔案。失敗拋例外（下一次會接著補）。

    within 是最多花幾秒，None 是不限（沒有人在等的時候）。放好的每一個當場就記下來，
    時間到了也不會白做。

    ★ 鎖是連線層級的，連線關掉就放開，行程中途死掉也不會卡住。因此資料庫一定要用直連的
      端點：經過 -pooler 的話，連線關掉時鎖不會跟著放開。
    """
    if not enabled():
        return 0
    total = 0
    deadline = None if within is None else time.monotonic() + within
    with pool.connection() as conn:
        try:
            with conn.cursor() as cur:
                cur.execute("SELECT set_config('lock_timeout', %s, true)",
                            (f"{20_000 if within is None else int(within * 1000)}ms",))
                cur.execute("SELECT pg_advisory_lock(hashtext('boo-king-king:publish'))")
            conn.commit()
        except psycopg.errors.LockNotAvailable:
            conn.rollback()
            raise PublishError("另一個更新還在進行") from None
        for n in range(_MAX_ROUNDS):
            changed = _round(conn, check_site=check_site and n == 0, deadline=deadline)
            total += changed
            if not changed:
                break
    _status.get().last_ok = time.time()
    _status.get().last_error = None
    return total


def after_change(*, check_site: bool = False, within: float | None = WAIT_SECONDS) -> bool:
    """改了會公開的東西、commit 之後呼叫。回傳前端站是不是已經是最新的。

    ★ 失敗不拋：店家的修改已經存好了，差的只是前端站晚一點更新（下一次存檔、重新啟動或
      每日批次會補上）。畫面看這個回傳值決定要不要說一聲。
    """
    try:
        sync(check_site=check_site, within=within)
        return True
    except Exception as exc:  # noqa: BLE001 - 見上面
        reason = f"{type(exc).__name__}：{redact_secrets(str(exc))}"
        _status.get().last_error = reason
        log.warning("簡介頁沒有更新到前端站，之後會再試：%s", reason)
        return False


def start_boot_sync() -> None:
    """服務啟動時在背景跑一次，把部署前就有的、上次沒放成功的補上去。"""
    if _ENABLED:
        threading.Thread(target=_boot_sync, name="publish-boot", daemon=True).start()


def _boot_sync() -> None:
    waiting = list(tenancy.all_tenants())
    for delay in _BOOT_DELAYS:
        time.sleep(delay)
        failed = []
        for tenant in waiting:
            with tenancy.use(tenant):
                if not after_change(check_site=True, within=None):
                    failed.append(tenant)
        waiting = failed
        if not waiting:
            return


def stats() -> dict:
    """目前這家店的發布狀況（給 /internal/idle-gap-stats）。不碰資料庫。"""
    s = _status.get()
    return {
        "enabled": enabled(),
        "last_ok_seconds_ago": round(time.time() - s.last_ok) if s.last_ok else None,
        "last_error": s.last_error,
    }
