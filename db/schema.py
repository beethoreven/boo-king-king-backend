"""
全站資料庫 schema 建立/遷移，集中在這一支檔案，不要分散在各個模組裡。

建立順序有相依性，不能隨便調換：
1. users（帳號）——booking_record.player_id、gm{n}_user_id 會參照這裡
2. mmg（可提供服務的劇本）——booking_record.mmg_id 會參照這裡
3. booking_record（預訂場次）

只支援 Postgres（Neon）。冪等操作（CREATE TABLE IF NOT EXISTS、補欄位前
先檢查），但只需要在這個 process 生命週期裡成功跑過一次——第一次成功後
就把旗標打開，之後直接跳過。理由：Neon 這種每次連線
都有實質延遲的服務，重跑整段檢查的成本不能忽略。

★ 旗標是**每家店一個**。一個服務服務好幾家店時，每家都是自己的資料庫，
  「建過了」只代表那一家建過了。只有一個旗標的話，第一家被連到的店建完
  表就把它打開，其他店的資料庫永遠不會被補上新欄位。

觸發點是 db/connection.py：每家店在這個行程裡第一次連線時呼叫 ensure_ready。
所以不管哪一條路先碰到資料庫（請求、排程、腳本），表一定已經建好。

補欄位那幾處是「先查 information_schema 再 ALTER TABLE ADD COLUMN」，
中間有 TOCTOU 空隙，用每家店一把的鎖保護。這把鎖只鎖「跑不跑這段初始化」
這個判斷本身，一次性、跑完就不會再進來，不是包住每次資料庫存取的那種鎖
（那種鎖的問題見 db/connection.py 開頭的說明）。
"""

from __future__ import annotations

import re
import threading

from psycopg import sql

import tenancy
from db import default_templates
from line_utils import client as line_client


class _Ready:
    __slots__ = ("done",)

    def __init__(self) -> None:
        self.done = False


_ready = tenancy.PerTenant(_Ready)
_locks = tenancy.PerTenant(threading.Lock)


def _existing_columns(cur, table: str) -> set[str]:
    # 只看目前的 schema：別的 schema 裡有同名的表（例如手動備份的一份）時，
    # 不能把它的欄位當成這張表的。
    cur.execute(
        "SELECT column_name FROM information_schema.columns "
        "WHERE table_schema = current_schema() AND table_name = %s",
        (table,),
    )
    return {row[0] for row in cur.fetchall()}


def _column_info(cur, table: str) -> dict[str, tuple[str, bool, str | None]]:
    """欄位名 → (型別, 可不可以是 NULL, 預設值)。只看目前的 schema，理由同上。"""
    cur.execute(
        "SELECT column_name, data_type, is_nullable = 'YES', column_default "
        "FROM information_schema.columns "
        "WHERE table_schema = current_schema() AND table_name = %s",
        (table,),
    )
    return {name: (dtype, nullable, default) for name, dtype, nullable, default in cur.fetchall()}


# ── 開機時不拿會擋請求的表鎖 ─────────────────────────────────────
#
# ensure_schema 在每個 worker、每家店第一次連資料庫時都會跑。schema 已經是最新的
# 時候，它只該讀目錄；下任何 DDL 都會拿表鎖，就算那句 DDL 最後什麼都沒改：
#
#   ALTER TABLE … ADD COLUMN IF NOT EXISTS、DROP CONSTRAINT IF EXISTS、
#   ALTER COLUMN … TYPE／SET DEFAULT／SET NOT NULL     → ACCESS EXCLUSIVE（連讀都擋）
#   CREATE INDEX IF NOT EXISTS                         → SHARE（擋所有寫入）
#
# 部署或 worker 重啟時，這些鎖會跟正在進來的請求排隊，最糟互相等成死結。所以每一句
# DDL 都要「先查目錄，真的要改才下」。測試 tests/test_schema_boot_locks.py 在已經
# 建好的資料庫上重跑一次，看有沒有拿到比一般讀寫更強的鎖。


def _create_index(cur, ddl: str) -> None:
    """索引不存在才建。ddl 照常寫 CREATE [UNIQUE] INDEX IF NOT EXISTS <名稱> …。"""
    name = re.search(r"INDEX IF NOT EXISTS (\w+)", ddl).group(1)
    cur.execute(
        "SELECT 1 FROM pg_indexes WHERE schemaname = current_schema() AND indexname = %s",
        (name,),
    )
    if cur.fetchone() is None:
        cur.execute(ddl)


def _constraint_exists(cur, table: str, name: str) -> bool:
    cur.execute(
        "SELECT 1 FROM pg_constraint c JOIN pg_class t ON t.oid = c.conrelid "
        "WHERE t.relnamespace = current_schema()::regnamespace "
        "AND t.relname = %s AND c.conname = %s",
        (table, name),
    )
    return cur.fetchone() is not None


def _set_check(cur, table: str, name: str, check: str) -> None:
    """讓 CHECK 約束 name 的條件是 check。已經是了就什麼都不做。

    ★ 條件改過之後要換成新的，所以不能只看「有沒有這個約束」。比對的是建約束時
      一起寫進約束註解的條件原文，不是 pg_get_constraintdef：資料庫會把條件改寫成
      它自己的格式（加括號、型別轉換），跟程式裡的字串比不起來。沒有註解的舊約束
      （這個做法之前建的）會換一次，之後就有註解了。
    """
    cur.execute(
        "SELECT obj_description(c.oid, 'pg_constraint') "
        "FROM pg_constraint c JOIN pg_class t ON t.oid = c.conrelid "
        "WHERE t.relnamespace = current_schema()::regnamespace "
        "AND t.relname = %s AND c.conname = %s",
        (table, name),
    )
    row = cur.fetchone()
    if row is not None and row[0] == check:
        return
    cur.execute(sql.SQL("ALTER TABLE {} DROP CONSTRAINT IF EXISTS {}").format(
        sql.Identifier(table), sql.Identifier(name)))
    cur.execute(sql.SQL("ALTER TABLE {} ADD CONSTRAINT {} CHECK ({})").format(
        sql.Identifier(table), sql.Identifier(name), sql.SQL(check)))
    cur.execute(sql.SQL("COMMENT ON CONSTRAINT {} ON {} IS {}").format(
        sql.Identifier(name), sql.Identifier(table), sql.Literal(check)))


def _set_check_when_clean(cur, table: str, name: str, check: str) -> None:
    """既有資料全部符合才加上 CHECK 約束；有不符合的就先不加，把筆數印出來。

    給「資料已經在跑了才補上的規則」用。直接加的話，只要有一列舊資料不符合，
    ALTER TABLE 就會失敗，整個服務起不來。也不用 NOT VALID：那種約束照樣會檢查
    被更新到的舊列，之後每日批次只要碰到那一列，整句 UPDATE 都會失敗。

    ★ 不自己改店家的資料。印出來的那一行說得出是哪張表、幾筆，修好之後下一次
      開機就會加上。
    """
    cur.execute(
        "SELECT obj_description(c.oid, 'pg_constraint') "
        "FROM pg_constraint c JOIN pg_class t ON t.oid = c.conrelid "
        "WHERE t.relnamespace = current_schema()::regnamespace "
        "AND t.relname = %s AND c.conname = %s",
        (table, name),
    )
    row = cur.fetchone()
    if row is not None and row[0] == check:
        return
    cur.execute(sql.SQL("SELECT count(*) FROM {} WHERE NOT ({})").format(
        sql.Identifier(table), sql.SQL(check)))
    bad = cur.fetchone()[0]
    if bad:
        print(
            f"[warn] 店家 {tenancy.current().id} 的 {table} 有 {bad} 筆不符合 {name}（{check}），"
            f"約束先不加。修正那幾筆之後重新部署就會加上。",
            flush=True,
        )
        return
    _set_check(cur, table, name, check)


def ensure_ready(conn) -> None:
    """目前這家店在這個行程裡還沒建過表的話，建一次並 commit。之後只看旗標。

    ★ 旗標在 commit **之後**才打開。先打開的話，commit 失敗（連線斷掉）會
      留下「旗標說建好了、資料庫其實沒有」的狀態，直到行程重啟都不會再試。
    """
    state = _ready.get()
    if state.done:
        return
    with _locks.get():
        # 鎖內重新檢查：等鎖的期間可能已經有另一個執行緒跑完了
        # （double-checked locking），不重檢會把補欄位那幾段再跑一次。
        if state.done:
            return
        with conn.cursor() as cur:
            ensure_schema(cur)
        conn.commit()
        state.done = True


def ensure_schema(cur) -> None:
    """建表、補欄位、塞預設值。全部冪等，重跑安全。呼叫端負責 commit。

    一般不必直接呼叫：db/connection.py 每家店第一次連線時會透過 ensure_ready
    跑它。
    """
    # ★ 行程內的鎖（ensure_ready 那把）只鎖得住「同一個 process 裡的執行緒」。
    #   正式環境用 gunicorn 跑多個 worker，那是多個**行程**——它們會同時
    #   進到這裡，同時對同一張表下 ALTER TABLE，互相搶 AccessExclusiveLock
    #   而死結，兩個 worker 一起啟動失敗，服務根本起不來。
    #
    #   實測過：`gunicorn --workers 2` 直接噴
    #   `psycopg.errors.DeadlockDetected` 然後 "Worker failed to boot"。
    #   單一 process 的 Flask 開發伺服器永遠測不出這件事。
    #
    #   所以要再加一把**跨行程**的鎖。advisory lock 是交易層級的，會在
    #   呼叫端 commit 時自動釋放；第二個 worker 會擋在這一行，等第一個
    #   建完才進去，然後發現該有的都有了（這裡的每一段本來就是冪等的）。
    cur.execute("SELECT pg_advisory_xact_lock(hashtext('boo-king-king:ensure_schema'))")

    _ensure_settings(cur)
    _ensure_functions(cur)
    _ensure_mail_usage(cur)
    _ensure_notification_template(cur)
    default_templates.ensure(cur)
    # roles 要在 users 之前——users.role 有外鍵指過來。
    _ensure_roles(cur)
    _ensure_users(cur)
    # rooms 要在 mmg 之前——mmg.room_id 參照它。
    _ensure_rooms(cur)
    _ensure_mmg(cur)
    # 角色參照 mmg(id)；而且要接手 mmg.intro_characters 的舊資料（見函式說明）。
    _ensure_mmg_character(cur)
    # 排期兩張表都參照 mmg(id)，必須排在 _ensure_mmg 之後。
    _ensure_schedule(cur)
    _ensure_booking_record(cur)
    # 忙碌日參照 users(id)，必須排在 _ensure_users 之後。
    _ensure_busy_day(cur)
    _ensure_sessions(cur)
    _ensure_abuse_log(cur)
    _ensure_abuse_rule(cur)
    # 簡介頁的瀏覽紀錄參照 mmg(id)，必須排在 _ensure_mmg 之後。
    _ensure_intro_view(cur)
    _ensure_published_object(cur)
    # 操作紀錄參照 users(id)，必須排在 _ensure_users 之後。
    _ensure_audit_log(cur)

    # ★ LINE 是模組，不是每一家都有。沒設定 LINE 的店，資料庫裡就不建
    #   它的表與欄位——那家店用不到的東西不該留在它的資料庫裡。
    #   判斷用的是跟 webhook 同一支 enabled()，所以「服務
    #   說 LINE 開著」跟「資料庫有 LINE 的表」不會兜不起來。
    #
    #   之後要開：設好兩個環境變數、重新部署，開機時就會建出來。
    #   反過來把 LINE 關掉，已經建好的不會自己消失：移除是一次刻意的資料
    #   庫操作（重建搬舊資料），不是開機時順手做的事。
    if line_client.enabled():
        _ensure_line(cur)


def _ensure_line(cur) -> None:
    """LINE 模組需要的全部 schema。只有這一店有設定 LINE 才會被呼叫。"""
    # LINE Messaging API 的 userId（U 開頭 32 碼）。推播要用它當收件人，
    # 也用它判斷「傳訊息來的是不是店家人員」。
    #
    # ★ 跟 users.line_id **是兩個不同的東西，不要共用**。line_id 是
    #   使用者註冊時自己打的「LINE ID」，那是給店家人工聯絡用的字串，
    #   跟 Messaging API 完全無關——拿它去推播只會 400。
    #
    # ★ userId 是 per-channel 的：每店一個 LINE 官方帳號，各自是獨立的
    #   id 空間，跟每店獨立基礎設施的架構一致。
    if "line_user_id" not in _existing_columns(cur, "users"):
        cur.execute("ALTER TABLE users ADD COLUMN line_user_id TEXT")
    _create_index(cur,
        "CREATE UNIQUE INDEX IF NOT EXISTS users_line_user_id_key "
        "ON users (line_user_id) WHERE line_user_id IS NOT NULL"
    )
    _ensure_line_template(cur)


def _ensure_line_template(cur) -> None:
    """LINE bot 的回覆文字（群組與私訊共用）。

    跟 notification_template 分開，不是重複：那張是 email 用的
    （subject + body_html），LINE 回覆是**純文字、沒有主旨**。硬塞進去
    會讓那兩個欄位都在說謊——subject 永遠用不到，body_html 裡裝的不是
    HTML。分成兩張表，各自的欄位就都是真的。

    ★ 沒有介面，用 SQL 改（同 settings、functions、abuse_rule）：

        UPDATE line_template SET text = '好的，{date} {time} 的《{mmg_name}》排好了'
         WHERE key = 'booked';

    可用的變數見每一列的 note。用 str.format 展開，所以文字裡的大括號
    要成對——寫錯會在回覆時當場失敗，而不是默默送出一段壞掉的字。
    """
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS line_template (
            key  TEXT PRIMARY KEY,
            text TEXT NOT NULL,
            -- 給人看的說明：這句話什麼時候會出現、可以用哪些變數。
            note TEXT
        )
        """
    )
    cur.execute(
        """
        INSERT INTO line_template (key, text, note) VALUES
            ('booked',
             '✅ 已排定《{mmg_name}》{date} {time}',
             '訂場成功。變數：mmg_name、date、time'),
            ('conflict',
             '❌ 這個時間已經有場次了，請換一個時間',
             '那個開始時間已經有場（不管是哪一齣）。沒有變數'),
            ('overlap',
             '❌ 與其他場次所需時間重疊，請換一個時間',
             '跟其他場次的佔用時間（含佈置與還原）重疊，但開始時間不同。沒有變數'),
            ('not_open',
             '❌ 這個時間沒有開放',
             '該時段不在開放範圍，或已經過了。沒有變數'),
            ('bad_datetime',
             '❌ 日期時間看不懂。格式是「2026/10/5 14:00」，年份要寫',
             '日期或時間解析失敗。沒有變數'),
            ('script_not_found',
             '❌ 找不到《{name}》這齣，請確認名稱',
             '劇本名稱對不到。變數：name（使用者打的那串）'),
            ('unknown',
             '抱歉，我不知道你在說什麼',
             '店家人員傳來、但哪一種指令都不是（預訂、查某一天、查行事曆；'
             '群組 tag 或私訊）。沒有變數'),
            ('no_permission',
             '抱歉，你沒有權限透過我預訂，請聯繫{owner_name}。',
             '不是店家人員傳來的任何訊息（群組 tag 或私訊；私訊「我的ID」除外）。'
             '變數：owner_name（店主的名字，即單一主持人模式的主持人）'),
            -- ★ 預設文字**不寫死店主的名字**，用 owner_name 變數：後端是每一家
            --    店共用的程式，寫死的話這句話會被種進其他店家的資料庫。在 eli
            --    的資料庫裡它讀出來就是「eli」，顯示的結果跟寫死名字一模一樣。
            ('store_busy',
             '❌ 當天{owner_name}有其他的排程，請換一個日期。',
             '那天是店家忙碌日，整天不開放。硬要排就得走後台（管理員那條路不問排期）。'
             '變數：owner_name'),
            ('gm_busy',
             '❌ 當天{owner_name}沒有開放帶場，請換一個日期。',
             '被指定的主持人把那天標成忙碌日。一人店（single）時那個人就是店主，'
             '所以用同一個變數。變數：owner_name'),
            -- 查詢指令（「2026/8/30行事曆」查那天的場次、「2026/8行事曆」查那個月）
            -- 查得出來就回一張圖，不用文字；這兩句是查不出來的時候。
            ('bad_date',
             '❌ 沒有這個日期，請確認年月日',
             '查詢的樣子對、但日期不存在（2026/2/30行事曆、2026/13行事曆）。沒有變數'),
            ('bad_range',
             '❌ 行事曆一次最多查 {max_months} 個月，而且要由早到晚，例如「2026/8~2026/12行事曆」',
             '行事曆的範圍倒過來，或超過上限。變數：max_months（上限，寫在程式裡，'
             '見 line_utils/commands.py 的 MAX_MONTHS）'),
            -- 這段文字有換行。每一段結尾的換行字元是 Python 放進去的；
            -- 相鄰的字串常數中間隔著換行，Postgres 會把它們接成同一段。
            -- ★ 這幾行註解本身不能出現反斜線 n：整段 SQL 是 Python 字串，那會變成真的
            --   換行，把註解後半截推出去變成 SQL。
            ('bad_calendar',
             '呼叫行事曆的格式有誤，請參考下列格式：\n'
             '2026/8/30行事曆：這天的場次列表\n'
             '2026/8行事曆：這個月的行事曆\n'
             '2026行事曆：這一年的行事曆\n'
             '2026/8~2026/12行事曆：這個區間月的行事曆',
             '有「行事曆」三個字、但四種寫法都對不上（例如 8/30行事曆、行事曆、'
             '2026/8/30~2026/9/2行事曆）。沒有變數')
        ON CONFLICT (key) DO NOTHING
        """
    )


def _ensure_busy_day(cur) -> None:
    """忙碌日：店家的（整家店那天不開）與主持人的（那天不能被指定）。

    規則與擋在哪，見 db/busy.py 的開頭。這裡只解釋 schema 的三個選擇：

    ## user_id 為什麼可以是空的

    店家忙碌日不屬於任何一位管理員——任何管理員設的都是「整家店那天不開」。
    主持人忙碌日才有「是誰」。CHECK 把兩者綁死，不會出現標成 gm 卻沒有人、
    或標成 store 卻掛了人這種對不起來的列。

    ## 為什麼是兩條部分唯一索引，不是一條 UNIQUE

    一條 UNIQUE (busy_source, user_id, busy_date) 擋不住店家那幾列重複：
    它們的 user_id 是 NULL，而 Postgres 預設把兩個 NULL 當成不同的值。
    拆成兩條之後，店家看日期、主持人看「人＋日期」，各自都真的唯一。
    （PG15 起有 NULLS NOT DISTINCT，但部分索引在哪個版本都成立，而各店的
    Neon 版本不必為了這件事對齊。）

    ## 為什麼沒有 created_at／created_by

    現在沒有任何地方讀它們。設忙碌日當下要寄的信在那一刻就知道是誰按的，
    不需要回頭查。哪天真的要追「誰設的」再加——沒有人讀的欄位就是髒東西
    （原則：每家店的資料庫只放用得到的）。
    """
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS busy_day (
            id SERIAL PRIMARY KEY,

            -- 'store' 整家店；'gm' 某一位主持人
            busy_source TEXT NOT NULL CHECK (busy_source IN ('store', 'gm')),

            -- gm 才有；store 一定是空的（見下面的 CHECK）
            user_id INTEGER REFERENCES users(id),

            -- 台北時間的日期，跟 session_date 同一個約定
            busy_date DATE NOT NULL,

            CONSTRAINT busy_day_source_user CHECK (
                (busy_source = 'gm') = (user_id IS NOT NULL)
            )
        )
        """
    )
    _create_index(cur,
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_busy_day_store "
        "ON busy_day (busy_date) WHERE busy_source = 'store'"
    )
    _create_index(cur,
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_busy_day_gm "
        "ON busy_day (user_id, busy_date) WHERE busy_source = 'gm'"
    )


def _ensure_sessions(cur) -> None:
    """應用程式自己簽發的登入 session。

    這張表存在的理由，是把「Google 證明了你的身分」跟「你這次登入還有效」
    這兩件事分開。Google ID Token 大約一小時就過期，那是它的設計目的——
    它要證明的是「此刻這確實是一個 Google 認證過的身分」，不是「這個人接下來
    整段時間都有權限」。若拿 ID Token 當每次 API 呼叫的憑證，使用者會在
    登入約一小時後被無預警登出，而且所有手動測試都測不出來（測試流程通常
    幾分鐘就結束）。

    對預約系統來說，最糟的觸發時機是玩家填完資料、按下送出的那一刻。

    token 是隨機字串加上簽章（見 auth_utils/sessions.py），不是 JWT——前端
    不需要解析它的內容，只需要原樣帶回來。不可解析反而是優點：沒有人會想
    從裡面讀權限資訊，權限一律當場查資料庫。這張表只存 token 的 SHA-256
    （token_hash），不存原文，理由見 auth_utils/sessions.py 開頭。

    有效期是「滑動窗口」：每次成功查驗都更新 last_seen_at，只有連續
    SESSION_IDLE_DAYS 天完全沒有任何請求才過期，不是固定時鐘到點就失效。
    這讓「不要在使用中途登出使用者」成為結構上的保證，而不是靠額外補丁。
    """
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS sessions (
            token_hash TEXT PRIMARY KEY,
            email TEXT NOT NULL,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            last_seen_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
        """
    )
    _hash_plaintext_session_tokens(cur)
    # 「把某個使用者的所有 session 一次撤銷」會用到（停用帳號時）
    _create_index(cur, "CREATE INDEX IF NOT EXISTS idx_sessions_email ON sessions (email)")
    # 還沒註冊的人登入時的 Google 帳號編號，/auth/register 建帳號時寫進
    # users.google_sub（見 _ensure_users），寫完就清掉。已經有帳號的人登入時當場
    # 比對、記在 users，這一欄是 NULL。
    #
    # ★ 先查再加，不要寫成 ADD COLUMN IF NOT EXISTS：那一句就算欄位已經在，也要先拿到
    #   整張表最強的鎖（連 SELECT 都擋）才知道可以跳過。這段每個行程開機都會跑，同一個
    #   交易裡還鎖著別的表；一般請求是先讀 sessions 再讀別的表，兩邊各拿著一張、等對方
    #   那一張，就是死結（實測過）。
    if "google_sub" not in _existing_columns(cur, "sessions"):
        cur.execute("ALTER TABLE sessions ADD COLUMN google_sub TEXT")


def _hash_plaintext_session_tokens(cur) -> None:
    """舊版的 sessions 表直接存 token 原文（欄位叫 token）：把每一列原地換成
    雜湊，欄位改名成 token_hash。

    ★ 只換那一欄，其他欄位不動：已經登入的人不用重新登入，閒置多久過期也照舊
      （created_at、last_seen_at 原封不動）。
    ★ 欄位改名就是「換過了」的記號：只有欄位還叫 token 的表才換，所以重跑
      不會把雜湊再雜湊一次（那會讓所有人一起被登出）。換值與改名在同一個
      交易裡，不會停在換了一半；多個 worker 同時開機由 ensure_schema 開頭的
      advisory lock 排隊。
    ★ 先鎖住整張表再讀：讀完到改名之間，還沒停的舊行程不能再寫進一筆原文
      （那一筆不會被換到，原文留在表裡，那個人下一次請求就被登出）。改名本來
      就要這把鎖，只是提早拿。
    ★ 刻意改名、不沿用 token 這個欄位名：部署切換的那幾十秒，還沒停的舊行程
      找不到 token 欄位會回 500。欄位名不變的話，它會拿原文去比雜湊、回 401，
      而前端收到 401 會清掉存著的登入憑證，正在用的人全部被登出。收到 500 的話
      憑證還在：那幾十秒裡打開頁面的人會先看到登入畫面，切換完重新整理就回來了
      （那時按登入、剛好打到舊行程的話，那一次登入會失敗）。那時按登出、剛好打到
      舊行程的話，伺服器上那一列刪不掉（舊程式的 DELETE 找不到 token 欄位），前端
      照樣清掉存著的憑證；那一列沒有人拿得到對應的 token，閒置期滿後清掉。
    ★ 切換的那一刻，舊行程的請求跟這段遷移會搶 users、sessions 兩張表的鎖，
      極少數情況下會死結，Postgres 會中止其中一邊：中止的是舊行程的請求，就是
      一次 500；中止的是遷移，這次部署就開不起來（Render 會留著舊版本），再
      部署一次即可。
    ★ 換過之後不能退回這之前的版本：舊程式找不到 token 欄位，登入整個壞掉。
      真的要退，要先把欄位名改回 token，而且每個人都要重新登入一次（雜湊
      換不回原文）。
    """
    if "token" not in _existing_columns(cur, "sessions"):
        return
    # 放在函式裡 import：只有這段遷移用得到，資料層不必在載入時就依賴登入層。
    from auth_utils.sessions import hash_token

    cur.execute("LOCK TABLE sessions IN ACCESS EXCLUSIVE MODE")
    cur.execute("SELECT token FROM sessions")
    tokens = [row[0] for row in cur.fetchall()]
    cur.executemany(
        "UPDATE sessions SET token = %s WHERE token = %s",
        [(hash_token(t), t) for t in tokens],
    )
    cur.execute("ALTER TABLE sessions RENAME COLUMN token TO token_hash")
    print(
        f"[schema] 店家 {tenancy.current().id}：{len(tokens)} 筆登入 session 改成只存雜湊",
        flush=True,
    )


def _ensure_abuse_log(cur) -> None:
    """異常請求的紀錄。

    存兩種事件：
      bad_request —— 格式層的參數錯誤（start=abc、未知頁籤、日期格式壞掉）。
                     前端送不出這種東西，所以這是「有人在手動戳 API」的
                     強訊號。
      rate_limit  —— 單一帳號請求量超過門檻。訊號很弱：重整、網路重試、
                     開賣尖峰都會觸發，所以只記錄、不作為停權依據。

    ★ 為什麼不是在 users 上加一個計數欄位：計數只會告訴你「有幾次」，
      而事後真正要判斷的是「什麼時候、打哪一支、送了什麼」。少了那些，
      看到一個數字 47 也不知道該不該停權。

    ★ 同一位使用者、同一種事件在短時間內連續發生時，累加 hits 而不是
      一直插新列——被打爆的時候，寫入紀錄本身不該變成第二個壓力來源。
      合併的窗口見 auth_utils/guard.py 的 MERGE_WINDOW_SECONDS。
    """
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS abuse_log (
            id SERIAL PRIMARY KEY,
            user_id INTEGER NOT NULL REFERENCES users(id),
            kind TEXT NOT NULL,
            path TEXT,
            detail TEXT,
            hits INTEGER NOT NULL DEFAULT 1,
            first_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            last_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
        """
    )
    # 查詢一律是「某人最近發生什麼」或「最近全站發生什麼」，兩者都靠這個索引。
    _create_index(cur,
        "CREATE INDEX IF NOT EXISTS idx_abuse_log_user_time "
        "ON abuse_log (user_id, last_at DESC)"
    )
    _create_index(cur,
        "CREATE INDEX IF NOT EXISTS idx_abuse_log_time ON abuse_log (last_at DESC)"
    )


def _ensure_settings(cur) -> None:
    """每家店會不一樣的那幾個值。

    跨店家的架構是「一份程式碼、每店一套獨立的基礎設施」，而店與店的差異
    只放兩個地方：Render 的環境變數，以及這張表。環境變數放的是連線資訊
    （資料庫、金鑰），這裡放的是**會出現在使用者眼前的東西**——店名、網址、
    寄件人。分界線是「改了要不要重新部署」：這張表不用。

    ★ 沒有介面，用 SQL 改（同 abuse_rule、roles）：

        UPDATE settings SET value = '南極圈' WHERE key = 'site_name';

    ★ site_url 特別容易忘記改。它是通知信裡那顆按鈕的目標，換網域之後
      如果沒跟著改，信寄得出去、按鈕卻連到一個不存在的地方——而寄信本身
      不會失敗，所以不會有任何錯誤讓你發現。

    ★ 四個欄位都沒有預設值，每家店都要自己填（notifications.REQUIRED_SETTINGS）。
      任何一個沒填，這家店的通知信一律不寄，啟動時和每次該寄信時都會印出缺哪一個、
      怎麼補。預設值刻意不放任何一家店的值：放了的話，忘了改的新店家寄出去的信，
      寄件人與信尾掛的是別家店的名字、按鈕連到別家店的網站、寄件信箱是別人的，
      而且照樣寄得出去，沒有任何錯誤。
      ON CONFLICT DO NOTHING，已經填過的店家不受影響。
    """
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS settings (
            key   TEXT PRIMARY KEY,
            value TEXT
        )
        """
    )
    cur.execute(
        """
        INSERT INTO settings (key, value) VALUES
            ('site_name',    ''),
            ('site_url',     ''),
            ('sender_name',  ''),
            ('sender_email', '')
        ON CONFLICT (key) DO NOTHING
        """
    )


def _ensure_functions(cur) -> None:
    """這家店開了哪些功能。每一個值都會改變流程，說明見 db/functions.py。

    ★ 預設值就是步經徑現在的行為。ON CONFLICT DO NOTHING 是「沒有才給
      預設值」，不是「每次啟動都覆蓋回預設值」——後者會把店家調過的設定
      默默蓋掉（同 abuse_rule、settings）。

    ★ 新開一家店的資料庫會拿到這組預設值，然後用 SQL 改成那家店的組態。
      例如 eli：

        UPDATE functions SET value = 'off'      WHERE key = 'deposit';
        UPDATE functions SET value = 'single'   WHERE key = 'gm_mode';
        UPDATE functions SET value = 'negative' WHERE key = 'schedule_mode';
        UPDATE functions SET value = 'off'      WHERE key = 'conflict_room';
    """
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS functions (
            key   TEXT PRIMARY KEY,
            value TEXT NOT NULL,
            -- 給人看的說明。程式不讀它，但用 SQL 改設定的人需要知道
            -- 這個鍵是什麼、有哪些值可選。
            note  TEXT
        )
        """
    )
    cur.execute(
        """
        INSERT INTO functions (key, value, note) VALUES
            ('deposit',         'on',
             '收不收訂金。off：主持人確認完就直接成立，沒有「待收訂金」這個狀態'),
            ('gm_mode',         'assign',
             '主持人怎麼指定。assign 必須指定且要確認／single 固定唯一主持人、'
             '建立時就視為已確認／option 可以不指定'),
            ('schedule_mode',   'positive',
             '排期怎麼開放。positive 預設不開放、設定的時段才開／'
             'negative 預設全開、只有被關掉的時段不開'),
            ('conflict_room',   'on',  '包廂卡場（軟擋：管理員看得到撞到什麼，仍可自行處理）'),
            ('conflict_gm',     'on',  '主持人卡場（硬擋）'),
            ('conflict_script', 'off', '同一齣劇本卡場（硬擋）。★ 尚未實作，值固定 off'),
            ('player_max_open',     '3',
             '同一位玩家最多同時有幾筆還沒開演的預約。店家人員與後台代訂不受限'),
            ('player_max_per_hour', '5',
             '同一位玩家一小時內最多建立幾筆預約。店家人員與後台代訂不受限'),
            ('booking_max_days',    '90',
             '玩家最遠可以訂到幾天後。店家人員與後台代訂不受限'),
            ('mail_max_per_day',    '100',
             '這家店一天最多寄幾封通知信（寄給三個人算三封），超過的當天不寄')
        ON CONFLICT (key) DO NOTHING
        """
    )


def _ensure_mail_usage(cur) -> None:
    """這家店今天寄了幾封通知信（上限是 functions 的 mail_max_per_day）。

    記在資料庫而不是記憶體：服務重開、或換一個 worker 處理，都要看得到同一個
    數字。整張表永遠只有一列，換日時那一列從頭算起，不會愈長愈大。
    """
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS mail_usage (
            only_row BOOLEAN PRIMARY KEY DEFAULT true CHECK (only_row),
            -- 台北時間的日期
            day  DATE NOT NULL,
            sent INTEGER NOT NULL
        )
        """
    )
    cur.execute(
        "INSERT INTO mail_usage (day, sent) "
        "VALUES ((NOW() AT TIME ZONE 'Asia/Taipei')::date, 0) ON CONFLICT DO NOTHING"
    )


def _ensure_notification_template(cur) -> None:
    """通知信的主旨與內容。

    ## 為什麼放資料庫而不是程式碼或 Brevo

    放**程式碼**：改一個字要重新部署，而且每家店不能不同。
    放 **Brevo 的範本編輯器**：有視覺編輯器，但內容就住在 Brevo——沒有版本
      控制、換供應商帶不走，而且每家店要各自建一套範本，那會抵銷掉
      「email 不必每店開帳號」這個優勢。
    放**這裡**：跟著那家店自己的資料庫走，符合既有的跨店家決定；換供應商
      不影響；改字是一行 SQL。代價是沒有視覺編輯器——但這些是短通知，
      不是行銷信，用不到拖拉排版。

    ## 內容裡的變數

    用 {{name}} 這種雙大括號。代入時**值會做 HTML 逃逸**（見
    notifications.py 的 render），所以劇本名或玩家暱稱裡有 < 或 & 不會
    弄壞版面，也不會變成可以注入的地方。

    ## enabled

    單封關掉用的。roles 那邊的開關是「這個**角色**要不要收信」，這裡是
    「這**封**信要不要發」——兩個維度，例如「管理員要收信，但不要收記點
    通知」就是把這一封關掉。
    """
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS notification_template (
            key       TEXT PRIMARY KEY,
            subject   TEXT NOT NULL,
            body_html TEXT NOT NULL,
            enabled   BOOLEAN NOT NULL DEFAULT true
        )
        """
    )


def _ensure_roles(cur) -> None:
    """角色，以及每個角色要不要收通知。

    ## 為什麼是一張表而不是三個常數

    role 的名稱原本散在四個地方各有一份（後端的 ROLE_LABEL、schema 的
    CHECK、seed_demo、前端的下拉選項）。改一個地方就要記得改另外三個，
    而漏掉的那一個不會報錯，只會在某個畫面上顯示不一樣的字。

    現在這裡是唯一的來源：名稱從這裡讀，users.role 用外鍵指過來。

    ## 通知開關

    line_notification / email_notification 決定「這個角色的人要不要收
    通知」，各自對應一種情境：

        管理員    所有指定的主持人都確認完了 → 通知管理員去發付訂金通知
                  預約成立 → 場次成立通知（網站、後台、LINE 訂的都寄）
        主持人    玩家指定了他 → 通知他去點確認
        一般玩家  狀態切到 booked → 通知他預約成立

    ★ 沒有介面，用 SQL 改就好（跟 abuse_rule 同一個理由——兩三行資料，
      做介面的成本遠大於它省下的事）：

        UPDATE roles SET email_notification = true WHERE id = 2;
        UPDATE roles SET line_notification = false;   -- 全部關掉

    ★ 兩個都 false 就是這個角色完全不收通知，那是合法的設定，不是壞掉。

    ★ line_notification 目前**只有欄位，還沒有實作**。LINE 官方帳號的免費
      額度是每月 200 則，而這套流程每筆預約約 5-6 則（發給幾個人算幾則，
      同一個人下次再發還是算），一個月三十幾筆就用完，所以先走 email
      （Brevo 免費 300 封／天）。欄位先建著，等真的要接 LINE 時不用再動
      schema。
    """
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS roles (
            id                 INTEGER PRIMARY KEY,
            name               TEXT NOT NULL,
            line_notification  BOOLEAN NOT NULL DEFAULT false,
            email_notification BOOLEAN NOT NULL DEFAULT false
        )
        """
    )
    # ON CONFLICT DO NOTHING：只在沒有時給預設值，不覆蓋手動調過的設定。
    cur.execute(
        """
        INSERT INTO roles (id, name, line_notification, email_notification) VALUES
            (1, '管理員',   false, true),
            (2, '主持人',   false, true),
            (3, '一般玩家', false, true)
        ON CONFLICT (id) DO NOTHING
        """
    )


def _ensure_users(cur) -> None:
    """帳號。

    role 是數字階層，數字越小權限越高：
        1 = 管理員（含 2、3 的權限）
        2 = 主持人（含 3 的權限）
        3 = 一般玩家
    因為是階層而非互斥的角色，權限判斷一律寫成 `user.role <= 需要的等級`，
    不要寫成 `user.role == 1`——後者會讓管理員在主持人專用的功能上被擋下來。

    這裡刻意不建 permissions 表、role 也不設 FK：permissions
    表只在「每個角色有不同的 API 用量額度」這類需求下才有意義，本專案沒有這個需求，
    多一張只為了三個固定數字而存在的表沒有意義。用 CHECK 約束把值鎖死即可。
    """
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS users (
            id SERIAL PRIMARY KEY,
            email TEXT NOT NULL UNIQUE,
            name TEXT,
            role INTEGER NOT NULL REFERENCES roles(id),
            status TEXT NOT NULL DEFAULT 'active',

            -- 聯絡方式。兩者都可為空——玩家可能只留其中一種，
            -- 主持人要聯絡時挑有值的那個用。
            -- 刻意用 TEXT 不做格式驗證：LINE ID 沒有固定格式，
            -- 電話也可能是市話、分機、或帶國碼的寫法，在資料庫層
            -- 卡格式只會擋掉合法但沒預期到的輸入。
            line_id TEXT,
            phone TEXT
        )
        """
    )

    # ── 異常記點與累進停權（2026-09-01 加）────────────────────
    #
    # abuse_point   累計點數。每產生一列**新的** abuse_log 就加分
    #               （bad_request 2 分、rate_limit 1 分），每週的排程統一減 1。
    # banned_until  停權到什麼時候。只有 status = 'banned' 時有意義。
    #
    # ★ 為什麼要 banned_until，而不是只有一個 status：停權是有期限的
    #   （5 分鐘／24 小時／30 天），光有狀態就得有人在到期那一刻去解除它。
    #   存下到期時間之後，判定時當場算就好——跟劇本上架用的是同一招，
    #   不需要一個每分鐘醒來的排程（理由見 db/listing.py）。
    existing = _existing_columns(cur, "users")
    for col, ddl in (
        ("abuse_point", "INTEGER NOT NULL DEFAULT 0"),
        ("banned_until", "TIMESTAMPTZ"),
        # LINE 的 line_user_id 不在這裡：它只屬於有開 LINE 的店，見 _ensure_line。
    ):
        if col not in existing:
            cur.execute(f"ALTER TABLE users ADD COLUMN {col} {ddl}")

    # ── 帳號建立時間（2026-12 加）──────────────────────────────
    #
    # created_at    這一列什麼時候建的。用來算「這家店最近一小時、一天新增了幾個帳號」，
    #               見 auth_utils/whitelist.py 的 REGISTRATIONS_PER_HOUR。
    #
    # ★ 分兩步：先加沒有預設值的欄位，再設預設值。一步寫 DEFAULT NOW() 的話，既有的
    #   帳號全部會被填上部署那一刻，部署後的一小時、一天裡看起來像是「剛註冊了一大批」，
    #   新的人會被擋在註冊外面。既有帳號留 NULL（不知道什麼時候建的），不算進去。
    if "created_at" not in existing:
        cur.execute("ALTER TABLE users ADD COLUMN created_at TIMESTAMPTZ")
        cur.execute("ALTER TABLE users ALTER COLUMN created_at SET DEFAULT NOW()")

    # ── Google 帳號綁定（2026-12 加）──────────────────────────
    #
    # google_sub    這個帳號第一次登入時用的 Google 帳號編號（Google 給的 sub，
    #               帳號不變它就不變）。之後登入除了 email，這個編號也要對得上，
    #               見 auth_utils/whitelist.py 的 bind_google_account。
    #
    # ★ 為什麼不只看 email：同一個 email 有可能換了主人。公司或學校的網域信箱被收回
    #   再發給別人、自己的網域過期被別人買走，新主人都能用這個 email 開一個 Google
    #   帳號：email 一樣、編號不一樣。只看 email 的話，他一登入就是原本那個人。
    # ★ NULL 是「還沒記」：既有的帳號、管理員新增的帳號，第一次登入時記下。自己
    #   註冊的人在註冊那一刻就記（編號先放在他登入的那張 session，見 _ensure_sessions）。
    # ★ 管理員改 email 時清成 NULL，新的 email 下次登入再記（見 admin_utils/users_admin.py
    #   的 update）；刪除帳號時也清掉（auth_utils/profile.py 的 delete_self）。
    # ★ 換了 Google 帳號、email 卻一樣的人（例如舊的 Google 帳號刪掉，用同一個公司信箱
    #   重開）會被擋在登入。店家確認是本人之後重新綁定：清掉綁定，並撤銷這個 email 的
    #   session（不撤銷的話，舊的 Google 帳號登入過的裝置要等本人重新登入、記下新的
    #   編號時才會被登出，見 app.py 的 login）：
    #
    #       UPDATE users SET google_sub = NULL WHERE lower(email) = lower('那個人的 email');
    #       DELETE FROM sessions WHERE lower(email) = lower('那個人的 email');
    #
    #   或在管理介面把他的 email 改成別的、存檔，再改回來、存檔（改 email 本來就會做
    #   這兩件事）。
    # ★ 先查再加，理由見 _ensure_sessions 的 google_sub。
    if "google_sub" not in _existing_columns(cur, "users"):
        cur.execute("ALTER TABLE users ADD COLUMN google_sub TEXT")

    # 稱呼與聯絡方式的長度上限。這三欄會進通知信、使用者清單與操作紀錄。這裡只擋
    # 離譜的長度，不管格式（理由見上面 CREATE TABLE 的說明）；玩家自己填的另外有
    # 比較嚴的規則，見 auth_utils/contact.py。
    _set_check_when_clean(
        cur, "users", "users_contact_length",
        "char_length(coalesce(name, '')) <= 100 AND char_length(coalesce(line_id, '')) <= 100 "
        "AND char_length(coalesce(phone, '')) <= 100",
    )

    # ── role 從 CHECK 換成外鍵（2026-09-01）────────────────────
    #
    # 舊的 CHECK (role IN (1,2,3)) 把合法的角色寫死在 schema 裡，而角色現在
    # 是一張表。留著 CHECK 的話，往 roles 加一列新角色會被它擋下來——一個
    # 「資料表說可以、schema 說不行」的矛盾。
    #
    # 外鍵給的保證更強也更誠實：role 一定指得到 roles 裡真實存在的一列。
    if _constraint_exists(cur, "users", "users_role_check"):
        cur.execute("ALTER TABLE users DROP CONSTRAINT users_role_check")
    cur.execute(
        """
        DO $$
        BEGIN
            IF NOT EXISTS (
                SELECT 1 FROM pg_constraint WHERE conname = 'users_role_fkey'
            ) THEN
                ALTER TABLE users
                    ADD CONSTRAINT users_role_fkey
                    FOREIGN KEY (role) REFERENCES roles(id);
            END IF;
        END $$
        """
    )


def _split_legacy_characters(text: str) -> list[tuple[str, str | None]]:
    """舊的「角色簡介」是一整段文字，拆成 (角色名稱, 角色介紹)。

    店家原本的寫法是一行一個角色：「陳大偉（David）：男性，曾經的班長…」。
    第一個冒號前面當名稱、後面當介紹；沒有冒號的那一行整行當名稱；名稱太長
    （多半是一整段說明）就整行放進介紹、名稱寫「角色 N」，讓店家自己改。
    """
    from db import intro

    out: list[tuple[str, str | None]] = []
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        cut = min((i for i in (line.find("："), line.find(":")) if i > 0), default=-1)
        if 0 < cut <= intro.CHARACTER_NAME_MAX:
            out.append((line[:cut].strip(), line[cut + 1:].strip() or None))
        elif len(line) <= intro.CHARACTER_NAME_MAX:
            out.append((line, None))
        else:
            out.append((f"角色 {len(out) + 1}", line))
    return out


def _ensure_mmg_character(cur) -> None:
    """簡介頁的角色：一個角色一列，名稱必填，介紹與圖片可以沒有。

    ★ 2026-10-26 以前，角色簡介是 mmg.intro_characters 一整段文字。這裡第一次
      跑的時候把它拆成一列一列搬過來（_split_legacy_characters），然後把那個
      欄位拿掉——兩份資料並存的話，總有一天會有人改了其中一份。搬移跟建表在
      同一個交易裡，中途失敗什麼都不會動。
    """
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS mmg_character (
            id SERIAL PRIMARY KEY,
            mmg_id INTEGER NOT NULL REFERENCES mmg(id) ON DELETE CASCADE,
            -- 顯示順序，從 0 開始。
            position SMALLINT NOT NULL,
            -- ★ 沒有名稱就不能有介紹或圖片：名稱 NOT NULL 且不能是空白。
            name TEXT NOT NULL CHECK (btrim(name) <> ''),
            description TEXT,
            -- 角色圖（一律轉成 WebP）。版本號的用途同 mmg.cover_version：換圖就換網址。
            image BYTEA,
            image_version INTEGER NOT NULL DEFAULT 0
        )
        """
    )
    _create_index(cur,
        "CREATE INDEX IF NOT EXISTS mmg_character_mmg ON mmg_character (mmg_id, position)"
    )
    if "intro_characters" in _existing_columns(cur, "mmg"):
        cur.execute("SELECT id, intro_characters FROM mmg WHERE intro_characters IS NOT NULL")
        for mmg_id, text in cur.fetchall():
            for pos, (name, description) in enumerate(_split_legacy_characters(text)):
                cur.execute(
                    "INSERT INTO mmg_character (mmg_id, position, name, description) "
                    "VALUES (%s, %s, %s, %s)",
                    (mmg_id, pos, name, description),
                )
        cur.execute("ALTER TABLE mmg DROP COLUMN intro_characters")


def _ensure_intro_view(cur) -> None:
    """簡介頁的瀏覽紀錄：誰（IP）在什麼時候看了哪一齣。

    簡介頁不用登入就看得到，這份紀錄是出事時追查用的（誰在大量打、從哪裡來），
    不是統計報表。寫入方式與保留期限見 db/intro.py：

    ★ 不是每看一次就寫一筆，也不會為了寫它而叫醒這家店的 Neon：先記在記憶體，等
      資料庫本來就醒著的時候（有人登入操作、每天的排程）才一次寫進來。
    ★ 保留 90 天，每天的排程清掉更舊的（隱私權政策寫的就是這個天數）。
    ★ forwarded_for 存的是原始的 X-Forwarded-For 整串：哪一段才是使用者真正的
      IP 取決於 Render 的代理怎麼加這個標頭，判斷錯了的話，事後還能從原始值
      重新判讀。
    """
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS intro_view (
            id BIGSERIAL PRIMARY KEY,
            mmg_id INTEGER NOT NULL REFERENCES mmg(id) ON DELETE CASCADE,
            ip TEXT NOT NULL,
            forwarded_for TEXT,
            user_agent TEXT,
            viewed_at TIMESTAMPTZ NOT NULL
        )
        """
    )
    _create_index(cur,
        "CREATE INDEX IF NOT EXISTS intro_view_viewed_at ON intro_view (viewed_at)"
    )


def _ensure_published_object(cur) -> None:
    """簡介頁的哪些檔案已經放到前端站了、各是哪一版（用法見 publish.py 與 db/published.py）。"""
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS published_object (
            -- 前端站上的路徑，沒有開頭的 /，例如 intro/3.json、img/3/cover-2.webp
            name TEXT PRIMARY KEY,
            fingerprint TEXT NOT NULL
        )
        """
    )


def _ensure_audit_log(cur) -> None:
    """管理操作紀錄：店家人員做了哪些特權操作，以及沒有權限卻去試的。

    寫入、合併、保留期限與列表都在 admin_utils/audit.py。

    ★ 對象與動作代碼各有一條形狀檢查。紀錄的規則是不存使用者寫的內容，只存
      編號、日期與固定的代碼；程式哪天不小心把一段文字傳進來，這兩條讓寫入直接
      失敗，而不是默默存下。
    ★ tenant 存店家識別。每家店本來就是自己的資料庫，這一欄看起來多餘，但紀錄
      被匯出或貼到別處時，每一列自己說得出是哪一家店的。
    ★ first_at／last_at／hits 是給被拒的嘗試合併用的（見 admin_utils/audit.py）；
      成功的操作一列就是一次，三個欄位分別是同一個時間與 1。
    """
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS audit_log (
            id BIGSERIAL PRIMARY KEY,
            tenant TEXT NOT NULL,
            actor_id INTEGER NOT NULL REFERENCES users(id),
            action TEXT NOT NULL
                CONSTRAINT audit_log_action_shape CHECK (action ~ '^[a-z_]+\\.[a-z_]+$'),
            target TEXT
                CONSTRAINT audit_log_target_shape
                CHECK (target ~ '^([0-9]{1,18}|[0-9]{4}-[0-9]{2}(-[0-9]{2})?)$'),
            result TEXT NOT NULL
                CONSTRAINT audit_log_result CHECK (result IN ('ok', 'denied')),
            hits INTEGER NOT NULL DEFAULT 1,
            first_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            last_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
        """
    )
    # 列表（最新的在前）、合併（最近 5 分鐘內）、清除（180 天前）都是照時間找。
    _create_index(cur,
        "CREATE INDEX IF NOT EXISTS idx_audit_log_time ON audit_log (last_at DESC)"
    )


def _ensure_abuse_rule(cur) -> None:
    """幾點停權多久。

    做成資料表而不是程式裡的常數，因為這幾個數字要靠實際運作調整，而改常數
    要重新部署。直接用 SQL 改，不做管理介面——三行資料，做一個介面的
    成本遠大於它省下來的事。

        UPDATE abuse_rule SET ban_seconds = 600 WHERE min_point = 3;
        INSERT INTO abuse_rule (min_point, ban_seconds, label)
             VALUES (9, 0, 'permanent');     -- 0 = 無限期，要管理員手動解

    判定時取「min_point <= 目前點數」之中 min_point 最大的那一條，所以要加
    中間級距不必動任何程式。
    """
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS abuse_rule (
            min_point   INTEGER PRIMARY KEY,
            ban_seconds INTEGER NOT NULL,
            label       TEXT
        )
        """
    )
    # ON CONFLICT DO NOTHING：這是「沒有才給預設值」，不是「每次啟動都
    # 覆蓋回預設值」——後者會把手動調過的數字默默蓋掉。
    cur.execute(
        """
        INSERT INTO abuse_rule (min_point, ban_seconds, label) VALUES
            (3, 300,     'lower_abuse'),
            (5, 86400,   'middle_abuse'),
            (7, 2592000, 'high_abuse')
        ON CONFLICT (min_point) DO NOTHING
        """
    )


def _ensure_rooms(cur) -> None:
    """包廂。

    場次衝突的真正對象是「包廂被佔用」，不是「同一個劇本被排兩場」——
    同一間包廂裡，10:00 開演的 12 小時本會做到 22:00，20:00 就不能再開
    另一齣戲，即使那是完全不同的劇本。沒有這張表的話這件事表達不出來，
    只能退而求其次比對「同劇本」，而那會漏掉所有跨劇本的重疊。

    先只有一間。欄位也只有 id 與名字：現階段不需要容納人數、設備之類的
    屬性，那些等真的有多間、而且需要據此篩選時再加。
    """
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS rooms (
            id SERIAL PRIMARY KEY,
            name TEXT NOT NULL
        )
        """
    )
    # 至少要有一間，否則 mmg.room_id 的預設值 1 會指向不存在的列。
    #
    # ★ 這一段**刻意不看 functions.conflict_room**，跟其他碰到包廂的地方
    #   相反。那個開關管的是「要不要拿包廂當卡場條件」，這裡建的是外鍵
    #   指得到的那一列——不看包廂的店，mmg.room_id 仍然是 NOT NULL，那一
    #   列不存在的話整張 mmg 寫不進去。是結構需求，不是行為。
    cur.execute("SELECT COUNT(*) FROM rooms")
    if cur.fetchone()[0] == 0:
        cur.execute("INSERT INTO rooms (id, name) VALUES (1, %s)", ("包廂",))
        # 手動指定 id 不會推進序列，下一次 INSERT 會撞號。
        cur.execute("SELECT setval('rooms_id_seq', (SELECT MAX(id) FROM rooms))")


def _ensure_mmg(cur) -> None:
    """可提供服務的劇本。

    gm{n}_name 是「這個劇本需要幾個主持人角色、各叫什麼名字」，
    為空代表這個劇本沒有這個角色（例如只需要一位主持人的劇本，
    gm2_name ~ gm4_name 全為 NULL）。

    gm{n}_user 是「有哪些主持人會這個角色」，用 INTEGER[] 存一組 users.id。
    同一個角色可以有好幾位主持人都會，玩家預約時從中挑一位——每一場遊戲
    只會有一位主持人，不是共同擔任。

    為什麼用陣列而不是 junction table：
    陣列元素沒辦法建外鍵，理論上會有「指向不存在使用者」的風險，但這個
    專案不會真的刪除帳號——停用只是把 status 改掉並清空個資，users 那一列
    永遠留著，id 也就永遠有效。既然孤兒 id 不會發生，junction table 換來的
    保護是空的，只剩多一張表的理解成本。

    陣列反而讓一條原本表達不出來的規則變得可以強制：
    「gm{n}_name 為空時，gm{n}_user 必然為空」。這兩個欄位現在同表，
    寫成 CHECK 約束即可（見下方 _ensure_mmg_gm_constraints）；
    分成兩張表時這條規則跨表，只能靠應用層自律。
    """
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS mmg (
            id SERIAL PRIMARY KEY,
            name TEXT NOT NULL,

            -- 劇本簡介的外部連結。有值時，畫面上的劇本名稱會變成可以點的
            -- 連結（開新分頁）；沒有值就是純文字。
            --
            -- 簡介本身刻意不放在這個系統裡：那是會不斷變動、圖文並茂的
            -- 行銷內容，塞進來會讓這個資料庫變成一個它不該扮演的角色，
            -- 而且免費方案的容量要留給真正的營運資料。
            url TEXT,

            -- 這齣戲在哪一間包廂演。場次衝突比對的是包廂的佔用，不是
            -- 劇本本身——見 _ensure_rooms 的說明。
            room_id INTEGER NOT NULL DEFAULT 1 REFERENCES rooms(id),

            -- 遊戲時長（小時），允許小數點以下一位，例如 3.5
            period NUMERIC(3, 1),

            -- 開演前的場地佈置時間、散場後的還原時間，單位與精度同 period。
            -- 這兩段時間包廂一樣是被佔著的，所以一場戲實際佔用的區間是
            --   [開始 - ready_time_cost, 開始 + period + reset_time_cost]
            -- 衝突判定比的就是這個區間，不是 period 本身（見 db/bookings.py
            -- 的 has_room_conflict）。
            ready_time_cost NUMERIC(3, 1) NOT NULL DEFAULT 0.5,
            reset_time_cost NUMERIC(3, 1) NOT NULL DEFAULT 0.5,

            -- 金額與訂金，都是整數（新台幣元，不處理角）。
            --
            -- 平日／假日各一組（2026-09-12 加）。沒有後綴的那兩個是平日——
            -- 欄位名沿用舊的，理由同 waitlist_limit：它們是資料庫識別碼，
            -- 改名要遷移每一個讀它的地方，而使用者看不到欄位名。
            --
            -- 四個都可以留空：「只填其中一個」是合法的，那家店就只有一種價錢。
            -- ★ 但訂金有功能後果（record_deposit 拿它比較），所以「有開放的
            --   日子類型就必須有對應的訂金」由存檔時的檢查負責（見
            --   db/bookings.py 的 check_deposit_coverage）。空與 0 不同：
            --   0 是「這齣免訂金」，空是「沒設定」。售價純顯示，不在檢查範圍內。
            price INTEGER,
            price_holiday INTEGER,
            booking_cost INTEGER,
            booking_cost_holiday INTEGER,

            -- 遊戲人數。純顯示用字串，因為可能是「6-8 人」這種浮動描述，
            -- 不要改成數字型別——它不參與任何計算或比對。
            players TEXT,

            -- 額外註記。跟時長、人數、售價排在同一排小標籤裡顯示，給店家
            -- 寫一句這齣戲要先知道的事（例如「需自備服裝」）。純顯示用，
            -- 空的存成 NULL，前端就不顯示那一個標籤。
            extra_note TEXT,

            -- 簡介頁（/mmg/<id>，不用登入就看得到）。內容與規則見 db/intro.py。
            -- 劇本簡介是純文字（保留換行），標籤最多 8 個。角色在 mmg_character。
            intro_synopsis TEXT,
            -- 老闆的話（2026-10-26）：排在角色簡介下面，一樣是保留換行的純文字。
            intro_owner_note TEXT,
            intro_tags TEXT[] NOT NULL DEFAULT '{}',
            -- 封面圖本體（一律轉成 WebP 存）。只有一張，換圖就覆蓋。
            -- ★ 任何列劇本清單的查詢都逐欄列名，不要 SELECT * 把圖片一起撈出來。
            cover_image BYTEA,
            -- 每換一次圖（或刪掉）就加一。只給快取用：圖片網址帶著它，瀏覽器
            -- 可以放心快取一年，換圖時網址跟著變，訪客一定拿到新圖。
            cover_version INTEGER NOT NULL DEFAULT 0,

            -- 每個場次時段總共可以排幾組。設 3 就是最多 3 組，第 4 組
            -- 會被擋下——不是「第 1 序位之外還能排 3 組」。
            --
            -- 計數以「沒有取消」為準，已成立的那一組同樣佔一個位子：
            -- 容量要擋的是這個時段總共排了幾組人，一組預約不會因為成立了
            -- 就不佔位。
            --
            -- 欄位名沿用 waitlist_limit——它是資料庫識別碼，改名要遷移，
            -- 而使用者看不到欄位名；顯示層一律用「第 N 序位」。
            -- 放在 mmg 而不是全域設定，因為熱門劇本可能想放寬、冷門的想收緊。
            -- 要改成全站統一調整的話，改動這一欄的預設值即可。
            waitlist_limit INTEGER NOT NULL DEFAULT 3 CHECK (waitlist_limit >= 0),

            -- 上架／下架日期。排期判斷的第 0 層，也是唯一一層「絕對外框」：
            -- 區間外一律不開放，特定日期例外也翻不過來（下架代表這齣戲
            -- 不賣了，若要再開一場就是把區間拉長，而不是從例外戳一個洞——
            -- 否則「這齣戲什麼時候有場」要同時看兩個地方才答得出來）。
            --
            -- ★ start_booking 不可為空，預設是建立的當下。
            --
            --   一齣連開放預約時間都掛不出來的劇本，代表它還沒有真的要賣，
            --   那它就不該是可以被預訂的。允許留空的話，「先把資料建進去，
            --   哪天再說」的劇本會一直躺在玩家選得到的清單裡。
            --
            --   ★ 是 TIMESTAMP 不是 DATE：上架是一個明確的時刻。同一天
            --     14:00 上架的戲，當天 10:00 的場次不該訂得到、19:00 的
            --     該訂得到——只存日期就表達不出這件事，整個上架日會一次
            --     全開。裸值一律以台北時間解讀，與 session_date/time 同一
            --     個約定（見本檔案 _ensure_booking_record 的說明）。
            start_booking TIMESTAMP NOT NULL
                DEFAULT (NOW() AT TIME ZONE 'Asia/Taipei'),

            -- 下架時刻。可以留空＝不打算下架，那是常態，所以這一欄允許
            -- NULL 而 start_booking 不允許。判斷式寫成
            --   end_booking IS NULL OR <場次時刻> < end_booking
            -- 所以填一個很遠的真實時刻（2999-12-31 00:00）跟填 NULL 結果
            -- 完全相同——★ 不要把遙遠日期當成 magic value 特別處理，
            -- 規格要求保留「寫真實數字也 OK」的空間。
            --
            -- 與 start_booking 同樣是 TIMESTAMP：下架也是一個明確的時刻，
            -- 而且時間到了要自動把狀態切成 inactive（見 db/listing.py）。
            end_booking TIMESTAMP,

            -- 上下架時刻不能顛倒。應用層會先擋並回一句看得懂的話，這裡是
            -- 最後一道：一個區間的結束早於開始，代表它從來不曾開放過，
            -- 那不是一個有意義的設定，是一筆壞資料。
            CONSTRAINT mmg_listing_order CHECK (
                end_booking IS NULL OR end_booking > start_booking
            ),

            -- 每個主持人角色是「名稱 + 會這個角色的人」一組，刻意讓
            -- gm{n}_name 與 gm{n}_user 相鄰，直接看資料表時一眼就能
            -- 把角色跟人對起來，不用左右來回捲。
            --
            -- gm{n}_name 為 NULL 代表這個劇本沒有這個角色；
            -- gm{n}_user 是 users.id 的集合，空陣列代表還沒指派。
            gm1_name TEXT,
            gm1_user INTEGER[] NOT NULL DEFAULT '{}',
            gm2_name TEXT,
            gm2_user INTEGER[] NOT NULL DEFAULT '{}',
            gm3_name TEXT,
            gm3_user INTEGER[] NOT NULL DEFAULT '{}',
            gm4_name TEXT,
            gm4_user INTEGER[] NOT NULL DEFAULT '{}',

            status TEXT NOT NULL DEFAULT 'active'
        )
        """
    )
    # 既有資料庫補欄位。注意這條路徑補出來的欄位會排在最後面，拿不到上面
    # CREATE TABLE 的相鄰順序——Postgres 沒有調整既有欄位順序的語法，只能
    # 重建整張表。
    #
    # ★ 那種重建腳本這個專案寫過三支（mms→mmg、mmg 欄位重排、booking_record
    #   加 gm{n}_confirmed），跑完就刪掉了（2026-09-12）。理由是它們會逐欄
    #   列出「正確的欄位」，而那份清單一旦落後於 schema，再跑一次就會把後來
    #   加的欄位連資料一起洗掉——而且它自己的驗證只比對清單內的欄位，會回報
    #   成功。真的需要再排一次的話，寫一支新的、以當下的 schema 為準。
    #
    # 順序只是給人讀資料表時方便，不影響任何查詢：這個專案沒有 SELECT *，
    # 每一支查詢都逐欄列名。
    existing = _existing_columns(cur, "mmg")
    # 假日售價／假日訂金（2026-09-12）。既有的劇本假日一律沿用平日的值——
    # 兩個數字相同時畫面只顯示一個，所以既有店家的畫面完全不變。
    #
    # ★ 回填只在「欄位剛建出來」那一次跑。ensure_schema 每次開機都會執行，
    #   寫成每次都 UPDATE 的話，管理員之後把假日價改成跟平日不同，下一次
    #   部署就會被默默改回去——而且不會有任何錯誤讓人發現。
    for col, src in (("price_holiday", "price"), ("booking_cost_holiday", "booking_cost")):
        if col not in existing:
            cur.execute(f"ALTER TABLE mmg ADD COLUMN {col} INTEGER")
            cur.execute(f"UPDATE mmg SET {col} = {src}")
    for col in ("ready_time_cost", "reset_time_cost"):
        if col not in existing:
            # 既有資料一律 0.5 小時。DEFAULT 會把現有的列一起填上，
            # 不需要另外 UPDATE。
            cur.execute(
                f"ALTER TABLE mmg ADD COLUMN {col} NUMERIC(3, 1) NOT NULL DEFAULT 0.5"
            )
    if "url" not in existing:
        cur.execute("ALTER TABLE mmg ADD COLUMN url TEXT")
    # 額外註記（2026-10-24）。既有劇本一律空著，畫面完全不變。
    if "extra_note" not in existing:
        cur.execute("ALTER TABLE mmg ADD COLUMN extra_note TEXT")
    # 簡介頁（2026-10-26）。既有劇本一律空著：簡介頁照樣打得開，只顯示
    # 劇本本來就有的時長、售價等資料。
    for col, ddl in (
        ("intro_synopsis", "TEXT"),
        ("intro_tags", "TEXT[] NOT NULL DEFAULT '{}'"),
        ("cover_image", "BYTEA"),
        ("cover_version", "INTEGER NOT NULL DEFAULT 0"),
        ("intro_owner_note", "TEXT"),
    ):
        if col not in existing:
            cur.execute(f"ALTER TABLE mmg ADD COLUMN {col} {ddl}")
    for col in ("start_booking", "end_booking"):
        if col not in existing:
            cur.execute(f"ALTER TABLE mmg ADD COLUMN {col} DATE")
    # start_booking 補成 NOT NULL。分三步而不是一步 ALTER：既有的列可能
    # 已經是 NULL（這個欄位剛加進來的那一版允許留空），直接 SET NOT NULL
    # 會失敗。先補值再上約束。
    #
    # 既有劇本補「今天」而不是某個很早的日期：它們本來就沒有上架日的概念，
    # 挑今天代表「從現在起可以賣」，而不是假裝它從 2020 年就上架了。
    cur.execute(
        "UPDATE mmg SET start_booking = (NOW() AT TIME ZONE 'Asia/Taipei')::date "
        "WHERE start_booking IS NULL"
    )
    # DATE → TIMESTAMP。舊值是日期，轉過來就是那天 00:00，語意不變
    # （原本「那一天整天都開放」＝「從那天 00:00 起開放」）。
    # 預設值要先拆掉再改型別，不然 Postgres 會拒絕轉換舊的 DATE 預設。
    #
    # ★ 每一步都先看目前的樣子，已經是了就不下（理由見檔案前面「開機時不拿會擋請求
    #   的表鎖」）。
    info = _column_info(cur, "mmg")
    start_type, start_nullable, start_default = info["start_booking"]
    if start_type == "date":
        cur.execute("ALTER TABLE mmg ALTER COLUMN start_booking DROP DEFAULT")
        cur.execute(
            "ALTER TABLE mmg ALTER COLUMN start_booking TYPE TIMESTAMP "
            "USING start_booking::timestamp"
        )
        start_default = None
    if start_default is None:
        cur.execute(
            "ALTER TABLE mmg ALTER COLUMN start_booking SET DEFAULT "
            "(NOW() AT TIME ZONE 'Asia/Taipei')"
        )
    if start_nullable:
        cur.execute("ALTER TABLE mmg ALTER COLUMN start_booking SET NOT NULL")
    if info["end_booking"][0] == "date":
        cur.execute(
            "ALTER TABLE mmg ALTER COLUMN end_booking TYPE TIMESTAMP "
            "USING end_booking::timestamp"
        )
    # 既有資料可能已經有顛倒的區間（上一版沒有這個約束），所以先清乾淨
    # 再上約束，否則 ADD CONSTRAINT 會失敗、整個 ensure_schema 起不來。
    cur.execute(
        "UPDATE mmg SET end_booking = NULL "
        "WHERE end_booking IS NOT NULL AND end_booking <= start_booking"
    )
    _set_check(cur, "mmg", "mmg_listing_order",
               "end_booking IS NULL OR end_booking > start_booking")
    if "room_id" not in existing:
        # 既有資料一律歸到第一間包廂：導入這個欄位之前只有一間，
        # 所有劇本本來就都在那裡演。
        cur.execute(
            "ALTER TABLE mmg ADD COLUMN room_id INTEGER NOT NULL DEFAULT 1 "
            "REFERENCES rooms(id)"
        )
    for n in (1, 2, 3, 4):
        if f"gm{n}_user" not in existing:
            cur.execute(
                f"ALTER TABLE mmg ADD COLUMN gm{n}_user INTEGER[] NOT NULL DEFAULT '{{}}'"
            )

    _ensure_mmg_gm_constraints(cur)


def _ensure_schedule(cur) -> None:
    """排期的第 1、2 層。第 0 層（上下架日期）在 mmg 上，見 _ensure_mmg。

    ## 為什麼是兩張表而不是一張，也不是欄位

    第 2 層「每週常態」最多 7 列（週日到週六各一列），不隨時間增長：
    某個星期沒開，就是**沒有那一列**，不是存一個空陣列。這讓「常態全關、
    只靠指定日期開」不需要任何額外旗標——沒有任何一列就是那個意思。

    時段跟著星期走而不是跟著劇本走，是因為「平日只開 19:00、週末開
    10:00/14:00/19:00」是這一行最常見的形狀。把時段放在 mmg 上變成
    「星期 × 時段」的交叉相乘，就表達不出這件事，只能一天一天設特例補，
    一年就是一百多筆。

    第 1 層「特定日期例外」則是真的會一直長，所以獨立成表：
      is_open=false → 那天整天不開（臨時公休、GM 請假）
      is_open=true  → 那天開，且時段以這一筆的 times 為準（臨時加場，
                      或當天時段跟平常不一樣）

    ## 為什麼例外的優先序高於常態

    例外是「這一週跟平常不同」，常態是「每週都這樣」。週期性的差異
    （平日／週末）屬於常態層，單週的臨時變動屬於例外層——這是刻意的
    分工，也是這個模型能同時保持簡單與完整的原因。
    """
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS mmg_weekly_slot (
            mmg_id INTEGER NOT NULL REFERENCES mmg(id) ON DELETE CASCADE,

            -- 0=週日 … 6=週六，跟 Python 的 date.isoweekday()%7 與
            -- JavaScript 的 Date.getDay() 一致，兩邊都不用換算。
            weekday SMALLINT NOT NULL CHECK (weekday BETWEEN 0 AND 6),

            -- 這個星期的開場時段。空陣列沒有意義（等於沒開），所以擋掉：
            -- 「不開」的表達方式是沒有這一列，不是留一列空的。
            times TIME[] NOT NULL CHECK (array_length(times, 1) >= 1),

            PRIMARY KEY (mmg_id, weekday)
        )
        """
    )
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS mmg_schedule_exception (
            mmg_id INTEGER NOT NULL REFERENCES mmg(id) ON DELETE CASCADE,
            exception_date DATE NOT NULL,
            is_open BOOLEAN NOT NULL,

            -- is_open=false 時無意義（整天不開，沒有時段可言）；
            -- is_open=true 時是那天實際開放的時段，必須至少有一個，
            -- 否則「開放但沒有任何時段」跟「不開」是同一件事的兩種寫法。
            times TIME[] NOT NULL DEFAULT '{}',
            CHECK (NOT is_open OR array_length(times, 1) >= 1),

            -- 一天最多一筆。同一天同時有「開」跟「關」兩筆的話，哪一筆
            -- 說了算就變成看查詢順序的運氣。
            PRIMARY KEY (mmg_id, exception_date)
        )
        """
    )
    # 日曆一次要撈一個月的例外，走這個索引。
    _create_index(cur,
        "CREATE INDEX IF NOT EXISTS idx_mmg_exception_date "
        "ON mmg_schedule_exception (mmg_id, exception_date)"
    )


def _ensure_mmg_gm_constraints(cur) -> None:
    """強制「沒有這個角色，就不能有人被指派到這個角色」。

    gm{n}_name 為 NULL（劇本沒有這個角色）時，gm{n}_user 必須是空陣列。
    這條規則在 gm{n}_user 還是獨立資料表的時候跨兩張表、寫不成 CHECK；
    現在兩個欄位同表，資料庫可以自己擋下矛盾的資料。

    條件改了內容之後會換成新版本；沒改就不動（見 _set_check）。
    """
    for n in (1, 2, 3, 4):
        _set_check(cur, "mmg", f"gm{n}_slot_consistent",
                   f"gm{n}_name IS NOT NULL OR cardinality(gm{n}_user) = 0")


def _ensure_booking_record(cur) -> None:
    """預訂場次。

    時間欄位的型別選擇（這是刻意的，不要改成 TEXT）：

    created_at 用 TIMESTAMPTZ。Postgres 內部一律存 UTC，但型別本身帶時區
    資訊，讀取時用 `AT TIME ZONE 'Asia/Taipei'` 就能得到 +8 的顯示值，
    沒有任何額外負擔。這比「存一個已經 +8 過的裸時間」安全得多——後者
    一旦有跨時區的用戶端或伺服器，就再也分不出某個值到底加過沒有。

    session_date / session_time 則刻意用不帶時區的 DATE / TIME。
    場次時間是「牆上時鐘」的約定（8/30 下午兩點在店裡集合），不是一個
    UTC 瞬間；它不該隨著讀取者的時區而改變顯示。這兩者的區別是真實的，
    不是疏漏：一個是「這筆資料何時被寫入」（瞬間），一個是「大家幾點到」
    （約定）。全系統統一以台北時間解讀 session_* 欄位。

    status 目前的值：
        gm_confirm   等待主持人確認（尚有被指定的主持人還沒按確認）
        gm_reviewed  主持人已審閱（全部被指定的主持人都確認過了）
        booked       已成立（訂金已收足，見 record_deposit()）
        ended        場次已結束
        cancelled    已取消
    （原始需求寫的是 gm_comfirm，是 confirm 的拼字錯誤，這裡用正確拼法。）

    booked → ended 的轉換有兩條路：主持人／管理員手動標記，或是
    mark_ended_batch() 排程（建議每天 00:00 跑一次）自動把
    session_date+session_time+mmg.period 已經過去的 booked 場次批次
    轉掉。刻意不做成「每次查詢就即時判斷已經過了沒有」——那會讓同一筆
    資料的狀態隨著「現在幾點」而在读取當下臨時計算出不同答案，等於
    status 有兩個事實來源（欄位裡存的值，跟查詢當下算出來的值）。
    寫進資料庫的 status 才是唯一事實，批次工作負責讓它跟上時間，
    不是每次讀取都重新猜一次。

    序位刻意「不存欄位、每次由 created_at 算出來」：

        SELECT id, player_id,
               ROW_NUMBER() OVER (
                   PARTITION BY mmg_id, session_date, session_time
                   ORDER BY created_at
               ) AS position
        FROM booking_record
        WHERE mmg_id = ? AND session_date = ? AND session_time = ?
          AND status <> 'cancelled'

    position 就是序位：1 是最先預訂的那一組，其餘依序往後。

    為什麼不存一個 priority 欄位（或 waitlist_position 數字）：
    那會讓「誰是第一位」有兩個來源——created_at 的先後，和欄位裡的值——
    而兩者可以不一致。取消時要把下一位升上來，那是「改另一列」的寫入，
    必須跟取消本身在同一個交易裡；只要升位因為任何原因沒跑成功
    （交易回滾、程式 bug、升位當下剛好有新預約插進來），就會留下
    「這個時段沒有任何人是第一位」的狀態，而且看起來跟「全部取消了」
    一模一樣，不會有錯誤訊息。用算的則不可能出現這種狀態：取消就只是
    把自己的 status 改掉，順位自動遞補，沒有第二個地方需要同步。

    效能上也沒有取捨：每個 (劇本, 日期, 時間) 的分組最多只有
    waitlist_limit 列（預設 3 列，含已成立的那一組），對幾列做 ROW_NUMBER 的
    成本可以忽略，而玩家瀏覽用的熱查詢本來就走行程內的時段快取
    （db/slot_cache.py）、不會打到這裡。

    容量上限的檢查（這是真正需要小心的地方）：
    「這個時段還沒滿」這件事無法用唯一約束表達——要擋的是「第 N+1 筆」，
    而那筆資料在檢查當下還不存在，沒有東西可以鎖（典型的 phantom read）。
    正確做法是在交易一開始先取得該時段的 advisory lock：

        SELECT pg_advisory_xact_lock(
            hashtext(mmg_id::text || '|' || session_date::text || '|' || session_time::text)
        );

    這把鎖只序列化「同一個時段」的預約，不影響其他時段，並且在交易結束時
    自動釋放（xact 版本不需要手動解鎖，交易回滾也會放掉）。拿到鎖之後再
    COUNT 現有未取消的筆數、跟 mmg.waitlist_limit 比較，才 INSERT。

    刻意沒有對 (mmg_id, session_date, session_time) 建唯一約束——這一點
    很容易被後人誤判成漏了約束而「補上」，補了會直接讓排序功能失效，
    所以說清楚：

    一個劇本在同一個時段**只會開一場遊戲**，這一點沒有例外。但這張表
    允許同一個 (劇本, 日期, 時間) 存在多筆資料，因為那多筆代表的是
    同一場的多個序位在排隊，不是多場遊戲並行。
    唯一性語意在「同一時段只有第 1 序位那一組會真的開場」這件事上，
    由上面的上限檢查與順位計算負責，不是由資料庫的唯一約束負責。
    """
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS booking_record (
            id SERIAL PRIMARY KEY,

            mmg_id INTEGER NOT NULL REFERENCES mmg(id),
            player_id INTEGER NOT NULL REFERENCES users(id),

            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            session_date DATE NOT NULL,
            session_time TIME NOT NULL,

            -- 平日場或假日場，決定這一筆比對哪一個訂金（2026-09-12 加）。
            -- 建立時依日期推（週六日＝假日），之後管理員可以手動改——那是
            -- 處理國定假日、補班日的方式；系統只認得週六日，其他它無從得知。
            --
            -- ★ 刻意沒有預設值。預設成 'weekday' 的話，任何忘了寫這一欄的
            --   INSERT 會把週六的場次默默標成平日，比對到錯的訂金，而且不會
            --   有任何錯誤。沒有預設值，漏寫就是 NOT NULL 當場失敗。
            day_type TEXT NOT NULL CHECK (day_type IN ('weekday', 'holiday')),

            status TEXT NOT NULL DEFAULT 'gm_confirm',

            -- 實際支付的訂金金額。與劇本的訂金（mmg.booking_cost／
            -- booking_cost_holiday，依 day_type 取一個）分開存，因為後者是
            -- 「目前的定價」，會隨時間調整；這裡要的是「這筆預約當下收了多少」，
            -- 事後查帳不能被之後的改價影響。
            deposit INTEGER NOT NULL DEFAULT 0,

            -- 主持人／管理員的備註欄。取消原因與取消時間、改期、
            -- 特殊需求、付款狀況等都寫在這裡。
            --
            -- 刻意不為「取消時間」另開一個 cancelled_at 欄位：那個值只在
            -- status = 'cancelled' 時有意義，其餘時候永遠是 NULL，而且
            -- 一旦有了欄位就會冒出「欄位有值但 status 不是 cancelled」
            -- 這種對不起來的狀態要處理。備註是給人讀的自由文字，
            -- 不參與任何查詢或計算，放在這裡剛好。
            --
            -- 若之後真的需要「查出某段期間內被取消的場次」這類功能，
            -- 那要的是完整的狀態變更歷程（誰、何時、從什麼狀態改成什麼），
            -- 屆時應該另開一張 booking_status_log，而不是在這裡補單一欄位。
            note TEXT,

            -- 這場實際由誰主持，對應 mmg.gm{n}_name 的四個角色，以及
            -- 那位主持人是否已經確認這次指定。刻意讓 gm{n}_confirmed
            -- 緊鄰 gm{n}_user_id，跟 mmg 表 gm{n}_name／gm{n}_user 相鄰
            -- 的排列慣例一致——同一件事的兩個屬性放在一起，不用左右
            -- 對照著找。NULL 的 user_id 代表該劇本沒有這個角色或尚未
            -- 指定，此時對應的 confirmed 恆為 false，沒有意義但無害。
            --
            -- 全部被指定的角色都確認過（confirm_gm() 判斷），才會把
            -- status 從 gm_confirm 轉成 gm_reviewed。「確認」是針對
            -- 「這個人」而不是「這一列資料」——同一位主持人若同時佔了
            -- 這場的兩個角色，一次確認會把他佔的每一格都標記，見
            -- confirm_gm() 的說明。
            gm1_user_id INTEGER REFERENCES users(id),
            gm1_confirmed BOOLEAN NOT NULL DEFAULT false,
            gm2_user_id INTEGER REFERENCES users(id),
            gm2_confirmed BOOLEAN NOT NULL DEFAULT false,
            gm3_user_id INTEGER REFERENCES users(id),
            gm3_confirmed BOOLEAN NOT NULL DEFAULT false,
            gm4_user_id INTEGER REFERENCES users(id),
            gm4_confirmed BOOLEAN NOT NULL DEFAULT false,

            -- 冪等鍵。前端在玩家「按下預約」的當下產生一組 UUID，該次意圖的
            -- 所有重試都沿用同一組。寫入時搭配
            -- `ON CONFLICT (request_id) DO NOTHING RETURNING ...`：
            -- 有回傳代表首次成立，沒回傳代表這次意圖早就成功過，查出原本
            -- 那筆回給使用者（回報成功，不是失敗）。
            --
            -- 沒有這個欄位的話，網路不穩導致的重送會產生第二筆「不同但同樣
            -- 合法」的預約——資料庫層看起來完全正常，沒有任何約束被違反，
            -- 但玩家按一次卻佔了兩個名額。這是唯一性約束擋不住的那類問題：
            -- 它保護的是資料的形狀，不是使用者的意圖。
            --
            -- 對應的重試規則：自動重試只能在應用層、且只能以 request_id 為鍵。
            -- 放在連線層或連線池層的通用重試（攔到錯誤就重跑）會製造重複預約，
            -- 因為那一層無法知道交易到底提交了沒有。
            request_id UUID NOT NULL UNIQUE
        )
        """
    )
    # 場次查詢與序位計算共用這一個索引。結尾帶 created_at 是刻意的：
    # 上面那段 ROW_NUMBER 的 ORDER BY 就是 created_at，索引順序對上之後
    # 排序可以直接走索引，不需要額外的 sort 步驟。
    _create_index(cur,
        "CREATE INDEX IF NOT EXISTS idx_booking_slot "
        "ON booking_record (mmg_id, session_date, session_time, created_at)"
    )
    # 某玩家的預約紀錄
    _create_index(cur, "CREATE INDEX IF NOT EXISTS idx_booking_player ON booking_record (player_id)")

    # 既有資料庫補欄位。這裡補出來的欄位會排在最後面，拿不到上面
    # CREATE TABLE 的相鄰順序——正式環境的 gm{n}_confirmed 是用一支一次性
    # 腳本重建整張表得到相鄰順序的，那支跑完已經刪掉（理由見 _ensure_mmg
    # 的同一段）。這裡留著純粹是防呆：就算有一個資料庫沒經過那次重建，
    # 這個專案至少也不會因為缺欄位而整個壞掉。
    existing = _existing_columns(cur, "booking_record")
    for n in (1, 2, 3, 4):
        if f"gm{n}_confirmed" not in existing:
            cur.execute(
                f"ALTER TABLE booking_record ADD COLUMN gm{n}_confirmed "
                f"BOOLEAN NOT NULL DEFAULT false"
            )
    # 場次類型（2026-09-12）。分四步而不是一句 ADD COLUMN ... DEFAULT：
    # 這一欄刻意沒有預設值（理由見上方 CREATE TABLE），而既有的列需要依
    # 日期各自填值，所以先建可空的欄位 → 依日期回填 → 再上 NOT NULL 與 CHECK。
    #
    # EXTRACT(DOW) 是 0=週日 … 6=週六，跟這個專案的 weekday 慣例一致。
    #
    # ★ 同樣只在欄位剛建出來那一次跑。回填若每次開機都執行，管理員手動改過
    #   的場次類型（把補班的週六改成平日場）會在下次部署時被改回去。
    if "day_type" not in existing:
        cur.execute("ALTER TABLE booking_record ADD COLUMN day_type TEXT")
        cur.execute(
            "UPDATE booking_record SET day_type = CASE "
            "WHEN EXTRACT(DOW FROM session_date) IN (0, 6) THEN 'holiday' "
            "ELSE 'weekday' END"
        )
        cur.execute("ALTER TABLE booking_record ALTER COLUMN day_type SET NOT NULL")
        # 名稱跟 CREATE TABLE 行內 CHECK 自動取的名字一致，兩條路徑建出來的
        # 資料庫長得一樣。
        cur.execute(
            "ALTER TABLE booking_record ADD CONSTRAINT booking_record_day_type_check "
            "CHECK (day_type IN ('weekday', 'holiday'))"
        )

    # 開場時間只能是整分：畫面、信件與排期都只講到分，資料庫裡的時間也要是同一個
    # 精度，比對才會一致。app.py 收參數時會先擋、給一句看得懂的訊息；這裡是最後一道，
    # 任何一條寫入的路都一樣。
    _set_check_when_clean(cur, "booking_record", "booking_record_whole_minute",
                          "EXTRACT(SECOND FROM session_time) = 0")
