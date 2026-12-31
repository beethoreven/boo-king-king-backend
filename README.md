# 中文

## boo-king-king-backend — 後端 API

劇本殺預約系統的後端 API（Flask），一個服務可以同時服務好幾家店。這份文件分成兩個獨立的部分，請依需求閱讀:

- **[專案報告](#專案報告)**：這個後端做什麼、為什麼設計成這樣、刻意的取捨與已知限制
- **[架設 SOP](#架設-sop)**：從零在本機跑起來、測試、部署到 Render 的步驟

這兩部分刻意分開，不要交叉閱讀；報告是背景知識，SOP 是操作手冊。

---

## 專案報告

### 這是什麼

劇本殺店的預約後端：玩家預約場次，主持人確認，管理員管理劇本、場次與使用者。另外有公開的劇本簡介頁、通知信（Brevo）、LINE bot（在群組裡下指令訂場、查行事曆），以及每日與每週的批次整理。前端在 `boo-king-king-web`，所有 API 都掛在 `/v/<店家識別>/api/...` 底下。

角色有三種：1 管理員、2 主持人、3 一般玩家。自己註冊的帳號一律是 3。

### 系統架構

```
boo-king-king/                 ← meta repo（不部署）
├── boo-king-king-backend/     ← 這個 repo：Flask API，部署到 Render
└── boo-king-king-web/         ← 前端靜態站，部署到 Cloudflare Workers
```

```
瀏覽器 ──▶ Cloudflare（前端靜態檔）
   │
   └─ API ──▶ Render：gunicorn + Flask ──▶ 依 /v/<店家識別> 選資料庫 ──▶ 那家店的 Neon（Singapore）
                 ▲                │
   cron-job.org ─┘                └──▶ Brevo（通知信）、LINE（bot 回覆）
   （每日、每週批次）
```

登入：Google 只在 `/auth/login` 驗一次身分，換成這個系統自己簽發的 session token，之後每個請求都帶它。資料庫只存 token 的 SHA-256，資料庫外流也不能直接拿來登入。每個帳號第一次登入時記下 Google 帳號的編號，之後 email 對了、編號也要一樣才能登入，所以 email 換了主人（例如公司信箱發給別人）也登不進原本那個帳號。記下的那一刻，這個 email 原本在其他裝置上的登入會一起登出（那些登入沒比對過 Google 帳號），本人再登入一次即可。session 閒置 `SESSION_IDLE_DAYS` 天才失效，每次使用重新計時。帳號狀態與角色則是每個請求都重查（快取 `AUTH_CACHE_TTL_SECONDS` 秒），所以停用帳號幾十秒內就生效，不靠 token 早點過期。

### 一個服務服務好幾家店

每個請求依網址前綴 `/v/<店家識別>` 連那一家店自己的 Neon 資料庫；店與店的資料完全分開，差異（店名、功能組態、通知信範本）也放在各店自己的資料庫裡。設定有兩種寫法：單店（`VARIANT`，demo 與本機用）與多店家（`TENANTS` 加每店一組有前綴的變數），細節在 `.env.example` 與 `tenancy.py` 開頭。

為什麼共用一個服務：Render 免費方案每月 750 小時是整個 workspace 共用的，全天候保活一個服務就用掉 744 小時。每家店一個服務的話，每加一家店就要多一個服務、多一份保活時數；共用之後加店不會增加服務數。

越權的防線有兩道：

- **登入憑證存在各店自己的資料庫。** A 店簽發的 session token 在 B 店的資料庫裡查不到。
- **行程內的狀態一律按店家分開。** 快取、計數、旗標只要是跨請求共用的，都要用 `tenancy.PerTenant` 或 `tenancy.TableCache`；每店的設定一律從 `tenancy.current()` 讀，不直接讀 `os.environ`。`tests/test_tenant_state.py` 掃整個後端，出現沒按店家分開的狀態就失敗；`tests/test_cross_tenant.py` 用兩家測試店驗證結果分得開。

刻意的取捨：一次部署、一次環境變數修改會同時打到所有正式店家。所以 demo 另外跑一個服務、push 就自動部署，當測試站用；共用服務關掉自動部署，在 demo 確認過才手動部署。每家店同時最多 3 條資料庫連線、最多處理 3 個請求（gunicorn 的執行緒數減一，`MAX_REQUESTS_PER_TENANT`），免得一家店開賣搶位時把整台機器的名額用光，其他店連登入都卡住。超過的請求馬上回 503 與 `Retry-After`，前端會自己等一下再送。

### 每次請求各自開連線，機房必須跟資料庫同區

`db/connection.py` 讓每個請求各自開一條連線，用號誌當上限：每個 gunicorn worker 最多 `DB_MAX_CONCURRENT` 條（預設 5），每家店最多 3 條。

★ 這裡刻意不用連線池。psycopg 的 `ConnectionPool` 靠背景執行緒維護連線，Render 免費方案的容器凍結再恢復之後，那些執行緒不會跟著恢復，整個池子會永久卡死。完整理由在檔案開頭的註解。

每次請求都新開連線，代表每個請求都要付一次建立連線的成本（TCP、TLS、密碼驗證，來回好幾趟）。所以 Render 與 Neon 必須開在同一區（Singapore）：跨區時每一趟都要多付一次跨區延遲，一次連線加查詢要一秒以上；同區只要幾十毫秒。這是前提，不是效能微調。

### 防超賣：先鎖場次，再數容量

- 建立預約時先拿這個場次的 advisory lock（鍵是「劇本＋日期＋時間」），拿到之後才數容量。容量是 `mmg.waitlist_limit` 組。已經有一組成立的時段不再收新的預約，不管容量還剩多少。主持人撞期另有一把 per-GM 的鎖；要拿好幾把鎖時一律依排序取得，避免死鎖。實作在 `db/bookings.py` 的 `_lock_slot` / `_lock_gms`。
- 冪等鍵：`UNIQUE (request_id)` 加 `ON CONFLICT DO NOTHING`。前端在「按下送出」那一刻產生一組 UUID；日期、時間、主持人任一改變就換新的，否則改了日期再送會被當成同一筆。
- 重試只在應用層做、以 `request_id` 為鍵。連線層或連線池層的自動重試會在不知道上一次有沒有成功的情況下再送一次，製造超賣。
- 場次時間一律是整分。畫面與信件只講到分，鎖、容量與序位也要是同一個精度；收參數時擋一次，資料表的約束再擋一次。

### 名額有限，每位玩家也有上限

玩家自己訂場時，同時有幾筆還沒開演的、一小時內建立幾筆、最遠訂到幾天後都有上限，同一個時段一個人一筆。數字在各店的 `functions` 表（`player_max_open`、`player_max_per_hour`、`booking_max_days`），用 SQL 改。後台代訂、LINE 訂場、店家人員自己用網站訂場都不套用：看的是誰在操作，不是場次掛在誰名下。日曆、時段查詢與訂場用同一個最遠日期（`db/schedule.py`），畫面才不會選得到卻訂不下去。

登記訂金收足時會自動變成已成立，前提是這時候沒有撞到別的成立場次。撞到的話錢照記、狀態不動，原因回給畫面，由管理員決定。

### 每日與每週批次從外面觸發

`jobs.py` 的每日批次一次請求做這幾件事，各自跑在自己的交易裡，一件失敗不會回捲其他已經做完的：

| 步驟 | 做什麼 | 沒跑會怎樣 |
|---|---|---|
| `ended` | 已成立、而且場次時間加劇本時長已過 → 標成已結束 | 玩過的場次永遠停在「已成立」 |
| `cancelled` | 日期已過卻還沒走完流程的預約 → 取消 | 待辦愈積愈多，容量計算會把作廢的組別繼續算進去 |
| `waitlist_expired` | 候補掛超過 3 天、而且正選還在 → 取消 | 同時段已經有別組成立，剩下的幾組卻一直掛在等待中 |
| `listing` | 劇本上下架狀態落地 | 只影響管理員看到的欄位；玩家端每次查詢即時算 |
| `audit_purged` | 刪掉超過 180 天的管理操作紀錄 | 紀錄留超過說好的保留期限 |
| `intro_views_saved`／`intro_views_purged` | 簡介頁瀏覽紀錄寫進資料庫、刪掉超過 90 天的 | 暫存在記憶體的紀錄要等有人登入操作才寫；舊的留超過隱私權政策寫的 90 天 |
| `published` | 公開的簡介內容跟前端站比對，補上差別 | 直接用 SQL 改的價錢、功能組態，要等下一次有人存檔才會反映到簡介頁 |

- **為什麼從外面觸發：** Render 免費方案會讓服務休眠，睡著的行程裡沒有計時器會醒來，所以由 cron-job.org 打 HTTP。
- **為什麼塞進同一次請求：** 每次請求都可能要付一次冷啟動，拆成好幾支排程就要把服務叫醒好幾次。這幾件事不是幾個排程。
- **重跑安全是刻意的：** 每一步都是「把符合條件的列改成某個狀態」，改完就不再符合條件。排程服務的重試只保證至少送達一次，管理員按幾次「場次整理」也不該有差別。這裡也不自己做重試迴圈，排程服務本來就有。
- **漏跑看得出來：** 排程版只往回看兩天；管理員介面的「場次整理」做同一件事，但處理今天以前的全部場次。回應裡的 `stale_booked` 是健康指標，正常永遠是 0，不是 0 就代表漏跑過。
- ★ **冷啟動會撞上逾時：** 免費方案冷啟動約 30 秒，cron-job.org 免費方案等 30 秒就斷線，連續失敗超過 25 次還會自動停用那個工作。服務在 00:00 是睡著的話，每晚都會逾時，大約 25 天後排程就被安靜地關掉。服務醒著時整批在零點幾秒內跑完，所以要解的不是「任務太慢」，是「別在它睡著時打它」：保活窗口包住 00:00，或不保活的服務在 23:55 先叫醒。這兩件事都由前端站的 Worker 做，它等得到後端醒來。逾時的那一次一律當作沒跑：客戶端斷線之後 Render 會不會照送那個請求，沒有證據。

每週批次（`/api/jobs/weekly`）是另一支端點，因為頻率不同。它把每個人的異常點數減 1，並把已到期的停權落地。異常點數是 `auth_utils/guard.py` 的累進停權：每個帳號各自限流，違規就記點（不間斷地持續時每 5 分鐘再記一次），點數對照 `abuse_rule` 表決定停權多久。點數只增不減的話，偶爾誤觸的老客人遲早會被封，所以要每週遞減。這一支漏跑沒關係（點數多留一週，下次補回來），但這正是要把它排在最便宜時間的理由：排在保活窗口外會撞冷啟動、多叫醒一次服務，換到的東西是零。

### 公開的劇本簡介頁：存檔時推到前端站

`/mmg/<id>` 不用登入，網址會拿去打廣告，誰都能一直重新整理。內容從這裡送的話，每一次瀏覽都用到這台機器的流量，還可能叫醒資料庫；而這些內容只有店家存檔時才會變。所以存檔時就把內容與圖片推一份到前端站（Cloudflare 的 Workers KV），瀏覽全部由那邊回，這個後端休眠時也看得到。

- **推哪些靠比對。** `publish.py` 每次都拿「該公開的」（`db/intro.py` 的 `public_objects`）跟「已經放上去的」（`published_object` 表）比，補上差別。漏掉的下一次會自己補，下架的劇本與刪掉的圖也會跟著從前端站消失。跑的時機是管理員存檔後、服務啟動時、每日批次；同一家店同時只有一個在推。
- **兩邊不共用金鑰。** 推的請求帶一張這家店自己簽的票券，綁定動作、名字與內容的雜湊，兩分鐘過期。前端站的 Worker 拿票券回來問 `/api/publish/verify`（純運算），說是才收。
- **推不成功不影響存檔。** 修改已經存好了，回應裡的 `published` 是 `false`，畫面會說公開頁面還沒更新。狀況看 `/internal/idle-gap-stats` 的 `publish` 欄位。
- **只有部署環境才推。** Render 會設 `RENDER=true`；本機與測試不推，要改用 `PUBLISH_INTRO=on` 或 `off`。

瀏覽紀錄由前端另外送一個不帶內容的請求來記（`/api/public/mmg/<id>/view`），先放在記憶體，等有人登入操作、資料庫本來就醒著時才寫進 `intro_view`（一家店一天最多 1,000 筆），保留 90 天，跟隱私權政策寫的同一個數字。

店家上傳的圖一律用 Pillow 重新編碼（`admin_utils/cover_image.py`），清掉 EXIF 與 GPS；先縮小再處理、同時只轉一張，免得一張大圖吃光所有店共用的記憶體。

### 來源 IP 與限流

登入、註冊、狀態查詢、登出、簡介頁的瀏覽紀錄都依 IP 限流，短時間內被擋太多次的 IP 會封鎖一段時間；已登入的 API 另外有每個帳號與每個 IP 的總量上限。讀法與計數在 `ip_limit.py`。★ `X-Forwarded-For` 要從右邊往左、照固定的代理層數讀：最左邊那幾段是使用者自己寫的。

擋下一個請求要比服務一個請求便宜：查過已經不在的登入憑證、同一個人重複的「被拒」紀錄都先記在記憶體，不是每一次都開資料庫連線。

### 管理操作紀錄

管理員與主持人的權限操作（改角色、停用帳號、改劇本設定、上下架、取消或修改別人的預約…）跟操作本身在同一個交易裡記進 `audit_log`：誰、哪家店、動作代碼、對象編號、成功或被拒。操作失敗、交易回捲，紀錄也跟著消失；紀錄寫不進去，操作也不會生效。

- 權限不足被擋下的在 `require_role` 那一關記。`require_role` 一定要給動作代碼，沒給或打錯，import 就失敗。
- 不記使用者寫的內容、秘密與 IP；資料表的形狀檢查（CHECK）也擋，對象欄位只收編號與日期。
- 同一個人短時間內連續被拒的併成一列、累計次數，免得被灌爆。
- 保留 180 天，由每日批次清掉。後台「操作紀錄」只能看，沒有刪改的路。

規則在 `admin_utils/audit.py` 開頭。

### 通知信：寄不出去也不能影響預約

十封信，寄的時機與收件人都寫死在規則裡，不需要介面設定：

| 代號 | 主旨前綴 | 什麼時候寄 | 寄給誰 |
|---|---|---|---|
| `gm_assigned` | 【指定通知】 | 某人這次新被指定為主持人 | 那位主持人（一人一封） |
| `gm_reconfirm` | 【重新確認】 | 場次從別的狀態改回 `gm_confirm`，主持人的確認全部取消 | 原本就指定的主持人（一人一封） |
| `admin_reviewed` | 【場次確認通知】 | 狀態轉成 `gm_reviewed`（主持人全數確認） | 全部管理員 |
| `player_booked` | 【預約成功】 | 狀態轉成 `booked` | 預訂的玩家 |
| `admin_booked` | 【場次成立通知】 | 狀態轉成 `booked` | 全部管理員 |
| `busy_day_set` | 【忙碌日提醒】 | 已經有場次的日子被設成店家忙碌日 | 全部管理員 |
| `busy_day_booking` | 【忙碌日提醒】 | 店家忙碌日被排進場次（新增，或改期到那一天） | 全部管理員 |
| `busy_day_gm` | 【忙碌日提醒】 | 同上 | 被指定的主持人（一人一封） |
| `abuse_point` | 【異常行為通知】 | 有人被記點，但還沒到停權門檻 | 全部管理員 |
| `abuse_banned` | 【停權通知】 | 有人因記點被自動停權 | 全部管理員 |

跨過停權門檻的那一次只發 `abuse_banned`、不發 `abuse_point`：同一個事件寄兩封講同一件事的信，只是製造兩倍的信。只有一位主持人的店不寄 `gm_assigned` 與 `busy_day_gm`：主持人就是店主本人，他已經收到給管理員的那一封。

信裡的日期與時間一律是台灣時間。伺服器與資料庫連線的時區是 UTC，格式化之前要先換。

寄信的第一原則是失敗不能影響主要流程，所以三件事一起成立：組信在交易裡、送出在 commit 之後、實際的 HTTP 呼叫在背景執行緒。順序反過來的話，一筆最後被回捲的預約會留下一封「預約成功」的信，而信收不回來。

★ 組信要讀範本與收件人，所以跑在呼叫端的交易裡。PostgreSQL 的交易只要有一句 SQL 出錯，之後的 commit 不會拋例外，而是直接變成 rollback；只用 try/except 把組信的例外吞掉，會變成 API 回「預約成功」、預約卻根本不存在。所以每一支組信函式都包在 SAVEPOINT 裡（`notify_events.safe`），失敗就退回組信之前的狀態。任何在別人的交易裡跑、又不想影響對方的旁支邏輯（記 log、寫統計）都有同樣的問題。

其他設計：

- **改信件內容不必重新部署。** 主旨與內文在 `notification_template` 表，站名與網址在 `settings` 表，用 SQL 改，最多 10 分鐘生效（快取）。把範本的某一列刪掉，下次啟動會從 `db/default_templates.py` 補回預設內容；只補不存在的列，不會蓋掉改過的內容。
- **開關有兩層，回答不同的問題：** `roles.email_notification` 是這個角色要不要收信（例：主持人一律不收），`notification_template.enabled` 是這封信要不要發（例：記點通知太吵）。
- **沒設 `BREVO_API_KEY` 就整個停用，**其他功能完全不受影響，本機開發也不會誤寄信給真人。啟動時會印一行說明目前是開還是關，因為「沒寄信」是一種沉默的失敗：變數名打錯時所有請求照常成功，只是信永遠不會寄出去，而這件事沒有人會回報。
- **每家店的名稱、網址與寄件人沒有預設值。** `settings` 的 `site_name`（信尾的店名）、`site_url`（信裡按鈕的目標）、`sender_name`、`sender_email`（寄件人的名稱與信箱）新店家一定要自己填；任何一個沒填，這家店的通知信一律不寄，啟動時與每次該寄信時都會印出缺哪一個、怎麼補。預設值不放任何一家店的值：忘了改的新店家會掛著別家的名字、網址與信箱照樣寄出去，而且不會有任何錯誤。

### 啟動時自動建表

每家店的資料庫第一次被連到時，`ensure_schema()` 會建好所有資料表、補上缺的欄位，不需要先手動建表。預設資料（店家資料、功能組態、通知信範本）一律用 `ON CONFLICT DO NOTHING`：沒有才給預設值，不會在每次啟動時把店家調過的設定蓋回去。`import app` 就會觸發建表，所以本機的 `.env` 不能指到正式店家的資料庫。

★ 正式環境用 gunicorn 開好幾個 worker，那是好幾個獨立的行程。只用 `threading.Lock` 保護建表的話，兩個 worker 會同時對同一張表下 `ALTER TABLE`、互相死結，服務根本起不來。所以在那把鎖裡面再加一把跨行程的交易層級 advisory lock：第二個 worker 等第一個建完才進去，發現該有的都有了。冪等的 DDL 本身不是保護：`CREATE TABLE IF NOT EXISTS` 的存在檢查與後面的 `ALTER` 是兩道分開的語句，中間就是競態。

`VARIANT`（多店家是 `TENANTS`）與 `DATABASE_URL` 沒設定時，服務刻意直接起不來。給預設值的話，新店家忘了設定會安靜地接受別家店的前綴、拒絕自己的；那種只在某些情境才壞的問題，上線前測不出來。

### CORS 白名單

只接受 `ALLOWED_ORIGINS` 列出的前端來源。多店家寫法每家店都必填。單店寫法沒設定時，刻意放行全部並在啟動時印警告，而不是全擋：全擋的話，本機開發會在沒有提示的情況下壞掉，症狀只有瀏覽器主控台裡的 CORS 錯誤，最難從畫面追回原因。

這道設定在本系統擋掉的風險其實很小：CORS 主要防的是瀏覽器自動附上 cookie，而這裡的登入憑證存在前端的 `localStorage`、由前端明確帶上，惡意網站讀不到。CORS 也擋不住請求抵達伺服器，只擋呼叫方讀取回應；擋濫用的是限流。保留它是因為零成本，而且哪天改用 cookie 就會立刻變重要。

### 套件鎖版本與雜湊

直接相依寫在 `requirements.in`（正式環境）與 `requirements-dev.in`（開發用，含前者），每一行附上為什麼需要。實際安裝的是由它們產生的 `requirements.txt` 與 `requirements-dev.txt`：鎖住每一個套件（包括間接相依）的版本與檔案雜湊。有雜湊的鎖檔會讓 pip 自動檢查下載到的每個檔案，PyPI 上同一個版本號被換成別的檔案也裝不進來。開發用的鎖檔以正式環境的鎖檔為約束產生，所以本機測過的就是 Render 會裝的那一份。

產生鎖檔之後要確認 Render（Linux x86_64）上每個套件都有現成的安裝包：沒有的話 pip 會改從原始碼編譯，那需要系統裝有編譯器與函式庫的開發檔，部署不該押在那上面。

### 檔案結構

| 路徑 | 負責 |
|---|---|
| `app.py` | Flask 進入點與所有路由 |
| `tenancy.py` | 店家設定的兩種寫法、`/v/<店家識別>` 前綴、`PerTenant` / `TableCache` |
| `jobs.py` | 每日與每週批次 |
| `publish.py` | 把公開的簡介內容推到前端站 |
| `intro_public.py`、`ip_limit.py` | 簡介頁的瀏覽紀錄；每個 IP 的讀法、計數與封鎖 |
| `bounded.py`、`redact.py` | 行程內快取的筆數上限；寫進 log 之前遮掉密碼 |
| `notifications.py`、`notify_events.py` | 通知信的寄送佇列；各事件的組信 |
| `auth_utils/` | Google 登入與 session、權限檢查（`require_role`）、使用者名單與帳號狀態、每個帳號的限流與累進停權（`guard.py`）、登入與註冊的 IP 限流 |
| `admin_utils/` | 管理員的劇本、場次、使用者操作；封面圖重新編碼；管理操作紀錄（`audit.py`） |
| `db/connection.py` | 每次請求開連線、連線數上限 |
| `db/schema.py` | 建表與補欄位（`ensure_schema`）、預設資料 |
| `db/bookings.py` | 預約與防超賣的鎖 |
| `db/` 其他 | 劇本、排程、忙碌日、上下架、功能組態、角色、簡介頁、通知信與 LINE 範本的資料存取；`idle_gap.py` 量資料庫的閒置間隔；`seed_demo.py`、`verify_schema.py` 是寫入示範資料、檢查 schema 的工具 |
| `line_utils/` | LINE bot：簽章驗證、指令、行事曆圖片（含字型） |
| `tests/` | pytest |

### 已知限制

- **Render 免費方案閒置 15 分鐘會休眠，**冷啟動約 30 秒，閒置後的第一個請求會很慢。保活要打 `/api/health`（不碰資料庫），不能打 `/api/ready`，那會叫醒 Neon、燒掉運算時數。
- **Neon 免費方案的用量取決於營業時段內最長的無人存取間隔。** Neon 閒置 5 分鐘就讓 compute 休眠：間隔常常超過 5 分鐘的話用量很寬鬆，沒超過的話會一路醒著、貼著每月上限。`GET /v/<店家識別>/internal/idle-gap-stats`（要帶 `X-Job-Token`）回報量到的間隔；量測只存在記憶體，寫資料庫會讓 compute 一直醒著，破壞要量的東西。
- **共用服務一次部署、一次改環境變數，會同時影響所有正式店家**（改環境變數會重新啟動服務，所有店家斷線幾十秒）。
- **行程重啟會掉還沒寄出的信。** 寄送走的是行程內的背景執行緒，不是外部工作佇列。以通知這個用途可以接受：掉一封的後果是有人晚點才知道，不是資料錯。★ 哪天通知變成不能掉的東西（例如寄付款連結），這個取捨要重新做。
- **Brevo 免費方案每天 300 封，所有店共用。**每家店自己一天的上限在 `functions` 表的 `mail_max_per_day`（預設 200，一封信寄給三個人算三封）。寄送結果只看得到 `/internal/idle-gap-stats` 的 `notifications` 欄位（`sent` / `failed` / `dropped` / `over_quota` / `queued`）。

---

# 架設 SOP / Setup Guide

後端要跟前端、Google OAuth 互相填網址，完整的上線步驟（Neon、Google OAuth、Render 服務、排程、驗證）在 meta repo（`boo-king-king`）README 的「上線 SOP」。這裡寫後端自己的部分：本機跑起來、測試、部署設定與環境變數。

## Part A. 本機開發

### 1. 需要的工具

- **Python**：版本照 repo 裡的 `.python-version`，跟正式環境同一個小版本。用 pyenv 的話，進到這個資料夾它會自己挑對的版本。
- **PostgreSQL 的伺服器程式**（`initdb`、`pg_ctl`）：只有跨店測試需要，它會自己起一個臨時的本機資料庫。macOS 可以用 Homebrew 裝 `postgresql@18`。沒有的話那一批測試會略過並說明原因，其他測試照樣跑。
- **一個開發用的 Neon 資料庫**：建法見 meta repo README 的 Part B。★ 不要用任何一家正式店家的資料庫：`import app` 就會對它跑建表。

### 2. 建虛擬環境、裝套件

虛擬環境是這個專案自己的一份 Python 與套件，裝在 `.venv/`，不會動到系統的 Python：

```bash
python3 -m venv .venv
./.venv/bin/pip install -r requirements-dev.txt
```

之後的指令都直接用 `.venv` 裡的直譯器，不需要先 `activate`。

### 3. 設定 `.env`

`.env` 是放本機設定的檔案，啟動時會自動讀進來，不進 git：

```bash
cp .env.example .env
```

本機用單店寫法，至少填：

- `VARIANT`：跟前端 `index.html` 的 `__BOO_KING_KING_VARIANT__` 一樣，否則前端會收到 404「找不到這家店」
- `DATABASE_URL`：步驟 1 那個開發用資料庫的直連字串
- `GOOGLE_CLIENT_ID`：本機測試用的 Google 用戶端，跟前端網址 `?googleClientId=` 帶的是同一個（建法見 meta repo README 的 Part C「本機測試用的用戶端」）。不要用正式店家的用戶端，正式用戶端不列 localhost

`ALLOWED_ORIGINS` 本機可以留空（會放行全部並印警告）；其他變數的說明寫在 `.env.example` 裡。

### 4. 啟動

```bash
./.venv/bin/python app.py
```

跑在 **5001**，前端在 localhost 上預設就打這個 port。不用 5000 是因為 macOS 的 AirPlay 接收器佔用 5000，而且回的是 403 而不是拒絕連線，看起來會像應用程式自己壞了。

確認起來了：

```bash
curl -s localhost:5001/api/health
```

預期 `{"status":"ok"}`。前端怎麼起見 `boo-king-king-web` 的 README。

### 5. 跑測試

```bash
./.venv/bin/python -m pytest
```

不碰任何 Neon 專案。其中兩支是多店家規則的防線，改完後端一定要全部通過：

- `tests/test_tenant_state.py`：掃整個後端，出現沒按店家分開的狀態就失敗。真的不該分開的才加進它的 `ALLOWED`，而且要寫理由。
- `tests/test_cross_tenant.py`：用兩家測試店（臨時的本機 Postgres）驗證結果分得開。

## Part B. 部署到 Render

Render 服務的建法（逐欄填什麼、兩個服務的差別）在 meta repo README 的 Part D。後端自己的設定：

| 欄位 | 值 |
|---|---|
| Region | **Singapore**（跟 Neon 同區） |
| Build Command | `pip install -r requirements.txt` |
| Start Command | `gunicorn --workers 2 --threads 4 --timeout 60 --bind 0.0.0.0:$PORT app:app` |

★ Start Command 要用 gunicorn，`python app.py` 是開發用的伺服器。

部署後確認：

1. `curl <後端網址>/api/health` 回 `{"status":"ok"}`
2. Render 服務的 **Logs** 分頁裡，啟動時每家店印一行 `[info] 店家 <店家識別>：接受 /v/<店家識別>/... ｜ Google client 已設定 ｜ 排程 token 已設定 ｜ LINE …`。有任何一項是「未設定」，就是那家店的環境變數漏了
3. 同一個分頁裡印的是 `[info] 通知信已啟用（Brevo）`。沒設 `BREVO_API_KEY` 的話會印一行警告說通知信停用，那代表一封信都不會寄

## Part C. 環境變數總覽

店家設定兩種寫法擇一（細節見 `.env.example` 與 `tenancy.py` 開頭）：

- **單店**：設 `VARIANT`，下表的變數都不加前綴。
- **多店家**：不設 `VARIANT`，改設 `TENANTS`（逗號分隔的店家識別）。標「每家店」的變數每家店各一組，名稱前面加前綴：店家識別轉大寫、連字號換底線、後面接兩個底線（例如 `STORE_A__DATABASE_URL`）。沒前綴的那幾個一個都不能留。

★ Render 上的值不要加引號（例如 `"postgresql://..."`）：Render 不會拿掉引號，服務會拒絕啟動。本機 `.env` 加引號沒關係。

| 變數 | 必填 | 每家店 | 說明 |
|---|---|---|---|
| `VARIANT` | 單店 ✅ | | 店家識別，決定後端接受哪個 `/v/<店家識別>` 前綴 |
| `TENANTS` | 多店家 ✅ | | 這個服務服務哪幾家店 |
| `DATABASE_URL` | ✅ | ✅ | Neon 直連字串（主機名稱沒有 `-pooler`） |
| `GOOGLE_CLIENT_ID` | ✅ | ✅ | Google OAuth 用戶端 ID。沒設定的話 `/auth/login` 一律回 401 |
| `ALLOWED_ORIGINS` | ✅ | ✅ | 前端來源，逗號分隔、含 `https://`、不帶路徑（結尾的斜線會自動拿掉），格式不對服務會起不來。單店留空會放行全部並印警告 |
| `JOB_TOKEN` | ✅ | ✅ | 排程端點、`/api/ready`、`/internal/idle-gap-stats` 的通行證（標頭 `X-Job-Token`）。沒設定的話這幾支一律回 503 |
| `LINE_CHANNEL_SECRET` | ⬜ | ✅ | LINE Developers Console → Messaging API channel →「Basic settings」分頁 |
| `LINE_CHANNEL_ACCESS_TOKEN` | ⬜ | ✅ | 同一個 channel →「Messaging API」分頁最下面按 Issue。兩個 LINE 變數都設才啟用 LINE bot |
| `BREVO_API_KEY` | ⬜ | | Brevo → SMTP & API → API Keys。沒設定就不寄通知信 |
| `PYTHON_VERSION` | ⬜ | | Python 版本，跟 `.python-version` 一致 |
| `SESSION_IDLE_DAYS` | ⬜ | | 預設 90。session 閒置多久失效（每次使用重新計時） |
| `AUTH_CACHE_TTL_SECONDS` | ⬜ | | 預設 30。權限查詢的快取秒數，停用帳號後最慢這麼久生效 |
| `SESSION_CACHE_TTL_SECONDS` | ⬜ | | 預設 3。session 解析結果的快取秒數，設太長會延後停權生效 |
| `ROLE_CACHE_TTL_SECONDS` | ⬜ | | 預設 600。`roles` 表的快取秒數 |
| `FUNCTION_CACHE_TTL_SECONDS` | ⬜ | | 預設 600。`functions` 表（每家店的功能組態）的快取秒數 |
| `SLOT_CACHE_TTL_SECONDS` | ⬜ | | 預設 3。可預約時段的快取秒數 |
| `NOTIFY_CACHE_TTL_SECONDS` | ⬜ | | 預設 600。`settings` 與 `notification_template` 的快取秒數 |
| `NOTIFY_QUEUE_MAX` | ⬜ | | 預設 200。待寄信件的佇列上限，滿了丟掉最新的那封 |
| `BREVO_TIMEOUT_SECONDS` | ⬜ | | 預設 10。Brevo 單次呼叫的逾時秒數 |
| `DB_MAX_CONCURRENT` | ⬜ | | 預設 5。每個 worker 同時最多幾條資料庫連線 |
| `DB_MAX_CONCURRENT_PER_TENANT` | ⬜ | | 每家店同時最多幾條。預設：只有一家店時等於 `DB_MAX_CONCURRENT`，好幾家時是 3 |
| `MAX_REQUESTS_PER_TENANT` | ⬜ | | 每家店同時最多處理幾個請求。預設：只有一家店時不限（0），好幾家時是 3。超過的回 503，前端會自己重送；LINE 與排程不會重送，所以不受這個上限影響。改 Start Command 的 `--threads` 時要跟著改成執行緒數減一 |
| `INTRO_RATE_PER_MINUTE` | ⬜ | | 預設 30。簡介頁的瀏覽紀錄，每個 IP 每分鐘最多幾次 |
| `PUBLISH_INTRO` | ⬜ | | `on` 或 `off`。預設：在 Render 上是 `on`，其他地方是 `off` |
| `LINE_TIMEOUT_SECONDS` | ⬜ | | 預設 5。呼叫 LINE API 的逾時秒數 |
| `LINE_QUEUE_MAX` | ⬜ | | 預設 100。推播佇列上限 |
| `LINE_TEMPLATE_CACHE_TTL_SECONDS` | ⬜ | | 預設 600。`line_template` 的快取秒數 |

產 `JOB_TOKEN`：

```bash
python3 -c "import secrets; print(secrets.token_hex(32))"
```

## Part D. 改了套件之後重新產生鎖檔

改了 `requirements.in` 或 `requirements-dev.in` 之後，兩份鎖檔都要重新產生（指令也寫在兩個 `.in` 檔的開頭）。下面是「全部升到最新正式版」的版本；拿掉 `--upgrade` 就是只補新加的套件、已鎖的版本盡量不動：

```bash
./.venv/bin/uv pip compile requirements.in --universal --generate-hashes --python-version 3.15 --upgrade -o requirements.txt
./.venv/bin/uv pip compile requirements-dev.in --universal --generate-hashes --python-version 3.15 -c requirements.txt --upgrade -o requirements-dev.txt
./.venv/bin/uv pip sync requirements-dev.txt --python .venv/bin/python
./.venv/bin/python -m pytest
```

★ `--python-version` 要跟 `.python-version` 一致。

確認 Render（Linux x86_64）上每個套件都有現成的安裝包、雜湊也對得上：

```bash
./.venv/bin/pip download -r requirements.txt --only-binary=:all: \
  --platform manylinux_2_28_x86_64 --platform manylinux_2_17_x86_64 --platform manylinux2014_x86_64 \
  --python-version 3.15 --implementation cp --abi cp315 --abi abi3 --abi none -d "$(mktemp -d)"
```

全部下載成功就代表 Render 不需要從原始碼編譯任何套件。

---

# English

## boo-king-king-backend — Backend API

The backend API (Flask) of a booking system for script-murder game venues; one service can serve several venues at once. This document has two independent parts; read whichever you need:

- **[Project Report](#project-report)**: what this backend does, why it is designed this way, its deliberate trade-offs and known limitations
- **[Setup Guide](#setup-guide)**: steps to run it locally from scratch, test it and deploy it to Render

The two parts are deliberately separate; do not read them interleaved. The report is background knowledge, the guide is an operating manual.

---

## Project Report

### What This Is

The booking backend for script-murder venues: players book sessions, game masters confirm them, and admins manage scripts, sessions and users. It also serves a public script intro page, notification emails (Brevo), a LINE bot (book a session or look up the calendar by command inside a group chat), and daily and weekly batch jobs. The frontend is `boo-king-king-web`; every API lives under `/v/<venue id>/api/...`.

There are three roles: 1 admin, 2 game master, 3 player. A self-registered account is always 3.

### Architecture

```
boo-king-king/                 ← meta repo (not deployed)
├── boo-king-king-backend/     ← this repo: Flask API, deployed to Render
└── boo-king-king-web/         ← static frontend, deployed to Cloudflare Workers
```

```
Browser ──▶ Cloudflare (static frontend files)
   │
   └─ API ──▶ Render: gunicorn + Flask ──▶ pick database by /v/<venue id> ──▶ that venue's Neon (Singapore)
                 ▲                │
   cron-job.org ─┘                └──▶ Brevo (emails), LINE (bot replies)
   (daily and weekly batches)
```

Sign-in: Google verifies the user's identity once, at `/auth/login`, in exchange for a session token issued by this system, which every later request carries. The database stores only each token's SHA-256, so a leaked copy of the database cannot be used to sign in. Each account records its Google account ID at first sign-in, and later sign-ins must match it as well as the email, so an email address that changes hands (a company mailbox reassigned to someone else, say) cannot sign in to the original account. When the ID is recorded, the email's existing sign-ins on other devices are signed out (they were never checked against a Google account); the owner just signs in again. A session expires after `SESSION_IDLE_DAYS` idle days, the clock restarting on every use. Account status and role, by contrast, are re-checked on every request (cached for `AUTH_CACHE_TTL_SECONDS` seconds), so deactivating an account takes effect within seconds instead of relying on tokens expiring early.

### One Service, Many Venues

Each request connects to its venue's own Neon database, chosen by the `/v/<venue id>` URL prefix; venues' data never mixes, and per-venue differences (name, feature configuration, email templates) also live in each venue's own database. Configuration comes in two formats — single-venue (`VARIANT`, used by the demo and locally) and multi-venue (`TENANTS` plus one prefixed set of variables per venue) — detailed in `.env.example` and at the top of `tenancy.py`.

Why share one service: Render's free plan gives 750 hours a month to the whole workspace, and keeping one service awake around the clock uses 744 of them. With a service per venue, every new venue would add a service and another round-the-clock keep-alive; sharing means adding a venue adds no service.

Two lines of defence keep venues apart:

- **Sign-in credentials live in each venue's own database.** A session token issued by venue A does not exist in venue B's database.
- **In-process state is always split per venue.** Any cache, counter or flag shared across requests must use `tenancy.PerTenant` or `tenancy.TableCache`, and per-venue settings are always read through `tenancy.current()`, never straight from `os.environ`. `tests/test_tenant_state.py` scans the whole backend and fails on any state not split per venue; `tests/test_cross_tenant.py` checks with two test venues that results stay apart.

The deliberate trade-off: one deploy, or one change to an environment variable, hits every live venue at once. So the demo runs as a separate service that deploys on every push and serves as staging, while the shared service has auto-deploy off and is deployed by hand once the demo checks out. Each venue may hold at most 3 database connections and have at most 3 requests in progress (gunicorn's thread count minus one, `MAX_REQUESTS_PER_TENANT`), so one venue's ticket rush cannot use up the whole machine and leave other venues unable even to sign in. Requests beyond that get an immediate 503 with `Retry-After`, and the frontend waits and resends on its own.

### A Connection per Request, So the Server Must Share a Region with the Database

`db/connection.py` opens a fresh connection for every request, capped by semaphores: at most `DB_MAX_CONCURRENT` per gunicorn worker (default 5) and 3 per venue.

★ There is deliberately no connection pool. psycopg's `ConnectionPool` maintains connections from background threads, and after Render's free plan freezes and resumes the container those threads do not come back, leaving the pool stuck for good. The full reasoning is in the comment at the top of the file.

A fresh connection per request means every request pays the cost of establishing one (TCP, TLS, password authentication — several round trips). So Render and Neon must sit in the same region (Singapore): cross-region, every round trip pays the cross-region latency and one connection plus a query takes over a second; same-region it takes tens of milliseconds. This is a precondition, not a performance tweak.

### No Overselling: Lock the Session, Then Count

- Creating a booking first takes the session's advisory lock (keyed by script + date + time) and only then counts capacity. Capacity is `mmg.waitlist_limit` groups. A slot with a confirmed group takes no further bookings, however much capacity is left. Game-master double-booking has its own per-GM lock; whenever several locks are needed they are taken in sorted order, so they cannot deadlock. See `_lock_slot` / `_lock_gms` in `db/bookings.py`.
- Idempotency key: `UNIQUE (request_id)` with `ON CONFLICT DO NOTHING`. The frontend generates a UUID the moment "submit" is pressed, and a new one whenever the date, time or game master changes — otherwise resubmitting with a different date would count as the same booking.
- Retries happen only at the application level, keyed by `request_id`. Automatic retries at the connection or pool level resend without knowing whether the first attempt succeeded, which is how overselling happens.
- Session times are always whole minutes. Screens and emails only speak in minutes, so locks, capacity and queue positions must use the same precision; it is checked once when parameters arrive and again by a table constraint.

### Places Are Limited, and So Is Each Player

When players book for themselves there is a cap on how many upcoming bookings they hold, how many they create per hour and how many days ahead they can book, and one person gets one entry per slot. The numbers live in each venue's `functions` table (`player_max_open`, `player_max_per_hour`, `booking_max_days`) and are changed with SQL. Bookings made from the back office, through LINE, or by staff using the site themselves are exempt: what matters is who is acting, not whose name the booking is under. The calendar, slot lookups and booking share one furthest date (`db/schedule.py`), so nobody can pick a day that then refuses to book.

Recording a full deposit confirms the booking automatically, provided it does not clash with another confirmed session at that moment. If it does, the money is still recorded, the status stays put, and the reason is returned to the screen for the admin to decide.

### Daily and Weekly Batches Are Triggered from Outside

The daily batch in `jobs.py` does the following in one request, each step in its own transaction, so one failing does not roll back the others:

| Step | What it does | If it never runs |
|---|---|---|
| `ended` | Confirmed sessions whose time plus the script's duration has passed → mark ended | Sessions already played stay "confirmed" forever |
| `cancelled` | Bookings whose date has passed without completing the flow → cancel | The to-do list keeps growing, and capacity still counts groups that are long void |
| `waitlist_expired` | Waitlist entries older than 3 days while the confirmed group still stands → cancel | Another group already has the slot, yet the remaining ones stay pending indefinitely |
| `listing` | Persist the listed/delisted status | Only affects a column admins see; the player side computes it live on every query |
| `audit_purged` | Delete admin audit-log entries older than 180 days | Entries are kept past the promised retention period |
| `intro_views_saved` / `intro_views_purged` | Write buffered intro-page views to the database; delete those older than 90 days | Buffered views wait in memory until someone signs in; old ones outlive the 90 days the privacy policy states |
| `published` | Compare public intro content with the frontend site and fill in the difference | Prices or features changed directly with SQL only reach the intro page the next time someone saves |

- **Why the trigger comes from outside:** a free Render service spins down when idle, and a sleeping process has no timer that will wake up, so cron-job.org calls it over HTTP.
- **Why one request:** every request may pay a cold start, and separate schedules would wake the service once each. Several tasks are not several schedules.
- **Re-running is deliberately safe:** every step moves rows matching a condition into a state that no longer matches it. A scheduler's retry only guarantees at-least-once delivery, and pressing the admin "場次整理" (tidy sessions) button twice should make no difference. Nor is there a retry loop here — the scheduler already has one.
- **A missed run is visible:** the scheduled run only looks back two days; the admin "tidy sessions" button does the same job across every session before today. `stale_booked` in the response is a health signal that is always 0 in normal operation; anything else means a run was missed.
- ★ **Cold starts collide with the timeout:** a cold start on the free plan takes about 30 seconds, cron-job.org's free plan hangs up after 30, and it deactivates a job after more than 25 consecutive failures. If the service is asleep at 00:00, the call times out every night and the schedule is quietly switched off about 25 days later. Awake, the whole batch finishes in a fraction of a second — so the thing to fix is not "the task is slow" but "don't call it while it is asleep": a keep-alive window that covers 00:00, or, for a service not kept awake, a wake-up call at 23:55. The frontend site's Worker makes both kinds of call, because it waits until the backend is up. A timed-out run is always treated as not having run: there is no evidence about whether Render still forwards the request after the client hangs up.

The weekly batch (`/api/jobs/weekly`) is a separate endpoint because it runs at a different frequency. It lowers everyone's abuse points by one and lands expired suspensions. Abuse points belong to the escalating suspension in `auth_utils/guard.py`: each account has its own rate limit, violations earn points (again every 5 minutes while they continue), and the point total is looked up in the `abuse_rule` table to decide how long a suspension lasts. If points only ever rose, a long-standing customer who misfires now and then would eventually be banned, hence the weekly decay. Missing a run is harmless (points stay a week longer and the next run catches up) — which is exactly why it should be scheduled at the cheapest time: outside the keep-alive window it meets a cold start and wakes the service once more, in exchange for nothing.

### The Public Script Intro Page: Pushed to the Frontend Site on Save

`/mmg/<id>` needs no sign-in, its URL is used in advertising, and anyone can keep reloading it. Served from here, every view would use this machine's bandwidth and might wake the database — yet the content only changes when a venue saves. So saving pushes a copy of the content and images to the frontend site (Cloudflare Workers KV), which answers every view, even while this backend is asleep.

- **What to push is decided by comparison.** `publish.py` compares what should be public (`public_objects` in `db/intro.py`) with what is already there (the `published_object` table) and fills in the difference. Anything missed is caught up next time, and delisted scripts and deleted images disappear from the site as well. It runs after an admin saves, when the service starts, and in the daily batch; only one push per venue runs at a time.
- **The two sides share no key.** Each push carries a ticket signed by the venue itself, bound to the action, the name and a hash of the content, valid for two minutes. The frontend's Worker brings it back to `/api/publish/verify` (pure computation) and only accepts the content if the answer is yes.
- **A failed push never fails the save.** The change is stored; `published` in the response is `false` and the screen says the public page has not caught up yet. See the `publish` field of `/internal/idle-gap-stats`.
- **Only deployments push.** Render sets `RENDER=true`; local runs and tests do not push. Override with `PUBLISH_INTRO=on` or `off`.

Page views are recorded by a separate, empty request from the frontend (`/api/public/mmg/<id>/view`), kept in memory and written to `intro_view` when someone is signed in and the database is awake anyway, at most 1,000 a day per venue. They are kept for 90 days — the same number the privacy policy states.

Images uploaded by a venue are always re-encoded with Pillow (`admin_utils/cover_image.py`), stripping EXIF and GPS data; they are shrunk before anything else and converted one at a time, so one large picture cannot use up the memory every venue shares.

### Source IPs and Rate Limits

Sign-in, registration, status checks, sign-out and intro-page view records are rate limited per IP, and an IP blocked too often in a short time is shut out for a while; signed-in API calls have their own caps per account and per IP. Reading and counting live in `ip_limit.py`. ★ `X-Forwarded-For` must be read from the right, counting a fixed number of proxies: the leftmost entries are whatever the user wrote.

Turning a request away should cost less than serving one: credentials already known to be gone and repeated "denied" records from the same person are kept in memory instead of opening a database connection every time.

### Admin Audit Log

Privileged actions by admins and game masters (changing roles, deactivating accounts, editing script settings, listing or delisting, cancelling or changing someone else's booking, …) are written to `audit_log` in the same transaction as the action itself: who, which venue, an action code, the target's id, and whether it succeeded or was denied. If the action fails and its transaction rolls back, the entry goes with it; if the entry cannot be written, the action does not take effect.

- Attempts blocked for insufficient role are recorded at `require_role`. `require_role` must be given an action code; a missing or misspelt one fails at import.
- No user-written content, secrets or IPs are recorded, and the table's shape checks (CHECK constraints) enforce it — the target column accepts only ids and dates.
- Repeated denials of the same person within a short window are merged into one row with a count, so the log cannot be flooded.
- Entries are kept for 180 days and purged by the daily batch. The admin "操作紀錄" (audit log) view is read-only; there is no way to delete or edit entries.

The rules are documented at the top of `admin_utils/audit.py`.

### Notification Emails: Failing to Send Must Not Affect a Booking

Ten emails, whose timing and recipients are fixed in code — no settings screen needed:

| Code | Subject prefix | Sent when | Sent to |
|---|---|---|---|
| `gm_assigned` | 【指定通知】 (assignment) | Someone is newly assigned as game master | That game master (one email each) |
| `gm_reconfirm` | 【重新確認】 (confirm again) | A session is moved back to `gm_confirm`, which clears every confirmation | The game masters already assigned (one email each) |
| `admin_reviewed` | 【場次確認通知】 (session confirmed) | Status becomes `gm_reviewed` (every game master confirmed) | All admins |
| `player_booked` | 【預約成功】 (booking confirmed) | Status becomes `booked` | The booking player |
| `admin_booked` | 【場次成立通知】 (session booked) | Status becomes `booked` | All admins |
| `busy_day_set` | 【忙碌日提醒】 (busy day) | A day that already has sessions is marked as a venue busy day | All admins |
| `busy_day_booking` | 【忙碌日提醒】 (busy day) | A session lands on a venue busy day (created, or moved there) | All admins |
| `busy_day_gm` | 【忙碌日提醒】 (busy day) | Same as above | The assigned game masters (one email each) |
| `abuse_point` | 【異常行為通知】 (abuse notice) | Someone earns points but has not reached a suspension | All admins |
| `abuse_banned` | 【停權通知】 (suspension notice) | Someone is suspended automatically for points | All admins |

Crossing the suspension threshold sends only `abuse_banned`, not `abuse_point`: two emails about the same event only double the mail. Venues with a single game master skip `gm_assigned` and `busy_day_gm`: the game master is the owner, who already gets the admin copy.

Dates and times in emails are always Taiwan time. The server and the database session run in UTC, so convert before formatting.

The first rule of sending is that failure must not affect the main flow, so three things hold together: the email is composed inside the transaction, sent after the commit, and the actual HTTP call happens on a background thread. In the other order, a booking that is finally rolled back would leave behind a "booking confirmed" email — and an email cannot be recalled.

★ Composing reads templates and recipients, so it runs inside the caller's transaction. In PostgreSQL, once any statement in a transaction fails, the later commit raises nothing and silently becomes a rollback; merely swallowing the composer's exception with try/except would have the API answer "booking confirmed" for a booking that does not exist. So every composer runs inside a SAVEPOINT (`notify_events.safe`) and, on failure, returns to the state before composing. Any side logic that runs inside someone else's transaction and must not affect it (logging, statistics) has the same problem.

Other design points:

- **Changing an email needs no redeploy.** Subjects and bodies live in the `notification_template` table and the site name and URL in `settings`; edit them with SQL and they take effect within 10 minutes (cache). Delete a template row and the next start re-inserts the default from `db/default_templates.py` — only missing rows are filled, edited ones are never overwritten.
- **Two switches answering different questions:** `roles.email_notification` decides whether a role receives email (e.g. game masters never do), `notification_template.enabled` whether an email is sent at all (e.g. abuse notices are too noisy).
- **Without `BREVO_API_KEY` the whole feature is off,** everything else is unaffected, and local development can never email a real person. Startup prints one line saying whether it is on, because "no email sent" is a silent failure: with the variable name misspelt every request still succeeds, the emails just never go out, and nobody reports it.
- **Each venue's name, URL and sender have no defaults.** A new venue must fill in `site_name` (the venue name in the email footer), `site_url` (where the email button points), `sender_name` and `sender_email` (the sender's name and address) in `settings`; while any of them is empty, that venue sends no email at all, and both startup and every would-be email log which one is missing and how to fill it. The defaults hold no venue's values: a new venue that forgot to change them would keep sending under another venue's name, URL and address, without any error.

### Tables Are Created at Startup

The first time a venue's database is reached, `ensure_schema()` creates every table and adds any missing column — no manual setup needed. Default data (venue details, feature configuration, email templates) always uses `ON CONFLICT DO NOTHING`: defaults are filled only where nothing exists, so a restart never overwrites what a venue has tuned. Merely running `import app` triggers this, which is why the local `.env` must never point at a live venue's database.

★ In production gunicorn runs several workers, which are separate processes. With only a `threading.Lock` guarding schema creation, two workers issue `ALTER TABLE` on the same table at once, deadlock each other, and the service never comes up. So inside that lock there is a second, transaction-scoped advisory lock that works across processes: the second worker waits for the first to finish, then finds everything already in place. Idempotent DDL is not protection on its own: the existence check in `CREATE TABLE IF NOT EXISTS` and the following `ALTER` are separate statements, with a race between them.

When `VARIANT` (`TENANTS` in the multi-venue format) or `DATABASE_URL` is missing, the service deliberately refuses to start. With a default, a new venue that forgot to set it would silently accept another venue's prefix and reject its own — the kind of problem that only breaks in some situations and cannot be caught before going live.

### CORS Allowlist

Only the frontend origins listed in `ALLOWED_ORIGINS` are accepted. In the multi-venue format every venue must set it. In the single-venue format, leaving it unset deliberately allows every origin and prints a warning at startup rather than blocking everything: blocking would break local development with no signal beyond a CORS error in the browser console, about the hardest failure to trace back from the screen.

The risk this actually removes here is small. CORS mainly guards against browsers attaching cookies automatically, while this system's credential lives in the frontend's `localStorage` and is attached explicitly, where a hostile site cannot read it. CORS also cannot stop a request reaching the server — it only stops the caller reading the response; rate limiting is what stops abuse. It stays because it costs nothing and would matter immediately if sign-in ever moved to cookies.

### Pinned Versions with Hashes

Direct dependencies are listed in `requirements.in` (production) and `requirements-dev.in` (development, including the former), each with a note on why it is needed. What actually gets installed is the generated `requirements.txt` and `requirements-dev.txt`, which pin every package — transitive ones included — to an exact version and file hash. A hashed lock file makes pip check every downloaded file, so even if the same version number on PyPI were swapped for another file, it would not install. The development lock file is generated constrained by the production one, so what is tested locally is exactly what Render installs.

After generating the lock files, confirm every package has a ready-made build for Render (Linux x86_64): otherwise pip falls back to compiling from source, which needs a compiler and library headers on the system, and a deploy should not depend on that.

### File Layout

| Path | Responsibility |
|---|---|
| `app.py` | Flask entry point and every route |
| `tenancy.py` | The two configuration formats, the `/v/<venue id>` prefix, `PerTenant` / `TableCache` |
| `jobs.py` | Daily and weekly batches |
| `publish.py` | Pushes public intro content to the frontend site |
| `intro_public.py`, `ip_limit.py` | Intro-page view records; reading, counting and blocking IPs |
| `bounded.py`, `redact.py` | Size limits for in-process caches; redacting passwords before anything is logged |
| `notifications.py`, `notify_events.py` | The email sending queue; composing each event's email |
| `auth_utils/` | Google sign-in and sessions, role checks (`require_role`), the user list and account status, per-account rate limits and escalating suspension (`guard.py`), IP rate limits for sign-in and registration |
| `admin_utils/` | Admin operations on scripts, sessions and users; cover image re-encoding; the admin audit log (`audit.py`) |
| `db/connection.py` | A connection per request, connection caps |
| `db/schema.py` | Creating tables and adding columns (`ensure_schema`), default data |
| `db/bookings.py` | Bookings and the anti-overselling locks |
| other `db/` modules | Data access for scripts, schedules, busy days, listing, feature configuration, roles, intro pages, email and LINE templates; `idle_gap.py` measures database idle gaps; `seed_demo.py` and `verify_schema.py` are tools that write demo data and check the schema |
| `line_utils/` | The LINE bot: signature checks, commands, calendar images (fonts included) |
| `tests/` | pytest |

### Known Limitations

- **A free Render service sleeps after 15 idle minutes;** a cold start takes about 30 seconds, so the first request after idling is slow. Keep-alive must call `/api/health` (no database), never `/api/ready`, which would wake Neon and burn compute hours.
- **Neon free-plan usage depends on the longest gap between accesses during business hours.** Neon suspends compute after 5 idle minutes: if gaps often exceed 5 minutes usage stays comfortable; if not, compute stays awake all day and runs close to the monthly cap. `GET /v/<venue id>/internal/idle-gap-stats` (requires `X-Job-Token`) reports the measured gaps; the measurements live only in memory, since writing them to the database would keep compute awake and destroy what is being measured.
- **On the shared service, one deploy or one environment-variable change affects every live venue at once** (changing environment variables restarts the service, dropping every venue for tens of seconds).
- **A process restart loses emails not yet sent.** Sending runs on an in-process background thread, not an external job queue. For notifications that is acceptable: losing one means someone learns a little later, not that data is wrong. ★ If notifications ever become something that must not be lost (payment links, say), this trade-off has to be revisited.
- **Brevo's free plan allows 300 emails a day, shared by every venue.** Each venue's own daily cap is `mail_max_per_day` in the `functions` table (200 by default; one email to three people counts as three). Delivery results are only visible in the `notifications` field of `/internal/idle-gap-stats` (`sent` / `failed` / `dropped` / `over_quota` / `queued`).

---

# Setup Guide

The backend and the frontend and Google OAuth each need the others' URLs, so the full go-live procedure (Neon, Google OAuth, the Render services, scheduling, verification) lives in the "Setup Guide" of the meta repo's (`boo-king-king`) README. This guide covers the backend's own part: running locally, testing, deployment settings and environment variables.

## Part A. Local development

### 1. Tools you need

- **Python**: the version in the repo's `.python-version`, the same minor version as production. With pyenv, it picks the right version automatically inside this folder.
- **PostgreSQL server binaries** (`initdb`, `pg_ctl`): only the cross-venue tests need them; they start a temporary local database of their own. On macOS, install `postgresql@18` with Homebrew. Without them those tests are skipped with an explanation and the rest still run.
- **A Neon database for development**: see Part B of the meta repo's README. ★ Never use a live venue's database: `import app` alone creates tables in it.

### 2. Create a virtual environment and install packages

A virtual environment is this project's own copy of Python and its packages, kept in `.venv/`, leaving the system Python untouched:

```bash
python3 -m venv .venv
./.venv/bin/pip install -r requirements-dev.txt
```

Every later command calls the interpreter inside `.venv` directly; no need to `activate` first.

### 3. Set up `.env`

`.env` holds local settings; it is read automatically at startup and never committed:

```bash
cp .env.example .env
```

Locally, use the single-venue format and fill in at least:

- `VARIANT`: the same as `__BOO_KING_KING_VARIANT__` in the frontend's `index.html`, or the frontend gets 404 "venue not found"
- `DATABASE_URL`: the direct connection string of the development database from step 1
- `GOOGLE_CLIENT_ID`: the local test Google client, the same one the frontend gets through `?googleClientId=` (see "The local test client" in Part C of the meta repo README). Not a live venue's client; live clients do not list localhost

`ALLOWED_ORIGINS` can stay empty locally (every origin is allowed, with a warning); the other variables are explained in `.env.example`.

### 4. Start

```bash
./.venv/bin/python app.py
```

It listens on **5001**, which is where the frontend on localhost points by default. Not 5000, because macOS's AirPlay receiver holds 5000 and answers with 403 rather than refusing the connection, which looks as if the application itself were broken.

Check that it is up:

```bash
curl -s localhost:5001/api/health
```

Expect `{"status":"ok"}`. For starting the frontend, see the `boo-king-king-web` README.

### 5. Run the tests

```bash
./.venv/bin/python -m pytest
```

No Neon project is touched. Two of the tests guard the multi-venue rules, and every backend change must pass them:

- `tests/test_tenant_state.py`: scans the whole backend and fails on any state not split per venue. Only state that genuinely must not be split goes into its `ALLOWED`, with a reason.
- `tests/test_cross_tenant.py`: checks with two test venues (a temporary local Postgres) that results stay apart.

## Part B. Deploying to Render

How to create the Render services (every field, and how the two services differ) is in Part D of the meta repo's README. The backend's own settings:

| Field | Value |
|---|---|
| Region | **Singapore** (same as Neon) |
| Build Command | `pip install -r requirements.txt` |
| Start Command | `gunicorn --workers 2 --threads 4 --timeout 60 --bind 0.0.0.0:$PORT app:app` |

★ The start command must use gunicorn; `python app.py` is the development server.

After deploying, check:

1. `curl <backend URL>/api/health` returns `{"status":"ok"}`
2. On the service's **Logs** tab, startup prints one line per venue: `[info] 店家 <venue id>：接受 /v/<venue id>/... ｜ Google client 已設定 ｜ 排程 token 已設定 ｜ LINE …` (venue, accepted prefix, Google client set, job token set, LINE on/off). Any item reading 未設定 ("not set") means that venue is missing an environment variable
3. The same tab shows `[info] 通知信已啟用（Brevo）` (notification emails enabled). Without `BREVO_API_KEY` it prints a warning that emails are disabled, meaning not a single email will be sent

## Part C. Environment variables

Pick one of the two configuration formats (details in `.env.example` and at the top of `tenancy.py`):

- **Single-venue**: set `VARIANT`; none of the variables below take a prefix.
- **Multi-venue**: no `VARIANT`; set `TENANTS` instead (comma-separated venue ids). Variables marked "per venue" are set once per venue under a prefix: the venue id uppercased, hyphens turned into underscores, followed by two underscores (e.g. `STORE_A__DATABASE_URL`). None of the unprefixed ones may remain.

★ Do not wrap values on Render in quotes (e.g. `"postgresql://..."`): Render keeps them, and the service refuses to start. Quotes in a local `.env` are fine.

| Variable | Required | Per venue | Notes |
|---|---|---|---|
| `VARIANT` | Single ✅ | | Venue id; decides which `/v/<venue id>` prefix the backend accepts |
| `TENANTS` | Multi ✅ | | Which venues this service serves |
| `DATABASE_URL` | ✅ | ✅ | Neon direct connection string (no `-pooler` in the host name) |
| `GOOGLE_CLIENT_ID` | ✅ | ✅ | Google OAuth client ID. Missing means `/auth/login` always returns 401 |
| `ALLOWED_ORIGINS` | ✅ | ✅ | Frontend origins; comma-separated, include `https://`, no path (a trailing slash is removed automatically); a malformed value stops the service from booting. Left empty in the single-venue format, every origin is allowed with a warning |
| `JOB_TOKEN` | ✅ | ✅ | Credential (header `X-Job-Token`) for the scheduled-job endpoints, `/api/ready` and `/internal/idle-gap-stats`. Unset, those endpoints always return 503 |
| `LINE_CHANNEL_SECRET` | ⬜ | ✅ | LINE Developers Console → your Messaging API channel → "Basic settings" tab |
| `LINE_CHANNEL_ACCESS_TOKEN` | ⬜ | ✅ | Same channel → bottom of the "Messaging API" tab, press Issue. The LINE bot is enabled only when both LINE variables are set |
| `BREVO_API_KEY` | ⬜ | | Brevo → SMTP & API → API Keys. Unset, no notification email is sent |
| `PYTHON_VERSION` | ⬜ | | Python version; keep it the same as `.python-version` |
| `SESSION_IDLE_DAYS` | ⬜ | | Default 90. How long an idle session lasts (the clock restarts on every use) |
| `AUTH_CACHE_TTL_SECONDS` | ⬜ | | Default 30. Cache lifetime of permission lookups; the longest delay before a deactivation takes effect |
| `SESSION_CACHE_TTL_SECONDS` | ⬜ | | Default 3. Cache lifetime of resolved sessions; too long delays suspensions taking effect |
| `ROLE_CACHE_TTL_SECONDS` | ⬜ | | Default 600. Cache lifetime of the `roles` table |
| `FUNCTION_CACHE_TTL_SECONDS` | ⬜ | | Default 600. Cache lifetime of the `functions` table (each venue's feature configuration) |
| `SLOT_CACHE_TTL_SECONDS` | ⬜ | | Default 3. Cache lifetime of available time slots |
| `NOTIFY_CACHE_TTL_SECONDS` | ⬜ | | Default 600. Cache lifetime of `settings` and `notification_template` |
| `NOTIFY_QUEUE_MAX` | ⬜ | | Default 200. Cap on queued emails; when full, the newest is dropped |
| `BREVO_TIMEOUT_SECONDS` | ⬜ | | Default 10. Timeout of one Brevo call |
| `DB_MAX_CONCURRENT` | ⬜ | | Default 5. Most database connections one worker holds at a time |
| `DB_MAX_CONCURRENT_PER_TENANT` | ⬜ | | Most connections one venue holds at a time. Default: equal to `DB_MAX_CONCURRENT` with one venue, 3 with several |
| `MAX_REQUESTS_PER_TENANT` | ⬜ | | Most requests one venue has in progress at a time. Default: unlimited (0) with one venue, 3 with several. Requests over the limit get a 503, which the frontend retries by itself; LINE and the scheduler never retry, so the limit does not apply to them. When `--threads` in the start command changes, set this to the thread count minus one |
| `INTRO_RATE_PER_MINUTE` | ⬜ | | Default 30. Intro-page view records per minute per IP |
| `PUBLISH_INTRO` | ⬜ | | `on` or `off`. Default: `on` on Render, `off` everywhere else |
| `LINE_TIMEOUT_SECONDS` | ⬜ | | Default 5. Timeout of one LINE API call |
| `LINE_QUEUE_MAX` | ⬜ | | Default 100. Cap on the push queue |
| `LINE_TEMPLATE_CACHE_TTL_SECONDS` | ⬜ | | Default 600. Cache lifetime of `line_template` |

Generate a `JOB_TOKEN`:

```bash
python3 -c "import secrets; print(secrets.token_hex(32))"
```

## Part D. Regenerating the lock files after changing packages

After editing `requirements.in` or `requirements-dev.in`, regenerate both lock files (the commands are also at the top of each `.in` file). Below is the "upgrade everything to the latest release" form; without `--upgrade` it only adds new packages and keeps already-pinned versions where it can:

```bash
./.venv/bin/uv pip compile requirements.in --universal --generate-hashes --python-version 3.15 --upgrade -o requirements.txt
./.venv/bin/uv pip compile requirements-dev.in --universal --generate-hashes --python-version 3.15 -c requirements.txt --upgrade -o requirements-dev.txt
./.venv/bin/uv pip sync requirements-dev.txt --python .venv/bin/python
./.venv/bin/python -m pytest
```

★ `--python-version` must match `.python-version`.

Confirm that every package has a ready-made build for Render (Linux x86_64) and that the hashes match:

```bash
./.venv/bin/pip download -r requirements.txt --only-binary=:all: \
  --platform manylinux_2_28_x86_64 --platform manylinux_2_17_x86_64 --platform manylinux2014_x86_64 \
  --python-version 3.15 --implementation cp --abi cp315 --abi abi3 --abi none -d "$(mktemp -d)"
```

If every download succeeds, Render will not need to compile any package from source.
