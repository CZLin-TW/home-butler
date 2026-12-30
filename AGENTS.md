# HomeButler 維護入口

這份是**現況**與**不可違反的約束**。HomeButler 在 2026-10 整個重寫（分支 `v2`，`homebutler/` 套件）；
設計與每一項決定的理由在 [重構計畫](docs/refactor-plan.md)，切換步驟在 [切換清單](docs/cutover.md)。
2026-10-21 已切換上線（`main` 就是新系統）；2026-11-05 收尾時舊程式已從 repo 刪除，要看舊程式就看 git 歷史（最後還有舊程式的提交是 `a5b8350`）。重寫前的系統說明保留在 [舊系統說明](docs/legacy-agents.md)，歷次版本的決定在 [版本變更紀錄](docs/agents-history.md)；
那兩份描述的是舊程式，遇到矛盾以本檔與重構計畫為準。

**加新行為時改本檔對應的段落，不要在開頭追加新章節。**動手簡化架構之前先讀
[為什麼是 Home Assistant](docs/why-home-assistant.md)——現在的形狀是一串外部限制推出來的。
新功能放哪、元件怎麼連的原則在 [架構原則](docs/local-hub-architecture.md)；各部分在哪裡跑、怎麼部署在 [系統導覽](docs/system-overview.md)。

## 分層

- **HA 是唯一的設備層。**空調、紅外線、感測器、照明、劇院都經 HA；HB 自己不直接連任何設備。
  例外只有除濕機（`homebutler/dehumidifier/`，隔離模組，之後整個移除）。
  核心沒有 import 它，但有幾處直接寫著除濕機，移除模組時要一起改（2026-10-23 盤點，因為要淘汰所以先不整理）：
  `assistant/` 的提示詞（三個除濕機動作與用法規則；改提示詞要先問使用者）、`actions.py`（排程種類、`_missing_module`）、`pipeline.py`（`REALTIME`）、`context.py`（種類名稱）；
  `integrations/sheets_config/sync.py`（設備種類）、`jobs/backup.py`（略過的歷史表）、`api/devices_page.py`（裝置頁與歷史圖）；
  Dashboard 的 `src/lib/dehumidifier.ts`、`hb-rules.ts` 的四條規則與裝置頁的卡片。
  模組自己的歷史查詢（`service.py` 的 `history`）只用時間條件、走不到 `(name, t)` 索引；表很小，不修。
- **HB 只當大腦**：家庭資料、排程、LINE 管家、通知、Dashboard 的後端，以及 Notion、天氣、Claude 這類資料服務。
- **分工原則不變**：即時反應歸 HA；家人要事先知道、能調整的排程歸 HB 並在 Dashboard 顯示。
  同一條規則只能有一個控制主體，不要兩邊各做一份。

## 程式在哪

```
homebutler/
  settings.py        所有環境變數，啟動時讀一次；值不對就停並說出變數名（不說值）
  store/             SQLAlchemy 資料表（models.py）與 Alembic 版本（migrations/）；PostgreSQL 用 schema hb，每張表開 RLS
  domain/            規則本身（待辦、食品、設備、排程與自動關機、成員、金鑰、配對、對話）
  integrations/      外部服務（HA 連線、LINE、試算表設定同步、Notion、天氣）
  assistant/         LINE 管家：提示詞（逐字沿用舊版，改之前先問使用者）、動作、回覆規則；
                     工具式管家在 tools.py 與 tool_prompt.py（見下方「LINE 管家」）
  api/               路由：Dashboard 的 /v2、HA 的 WebSocket、LINE webhook、監控回報
  jobs/              背景工作（排程、提醒、Notion、每日推播、告警、備份、設定同步）
  frame/             電子相框：service.py 決定顯示什麼、何時算沒更新，poster.py 畫圖（見下方「電子相框」）
  dehumidifier/      除濕機隔離模組；modules.py 列出可選模組，核心不直接 import 它們
main.py              進入點（Render 執行 uvicorn main:app）
```

## 不可違反的約束

- **未知結果不自動重送。**送出後沒拿到明確結果就是「待確認」，留給人檢查設備；重啟後也不補送。
  排程送出前先在資料庫標成 claimed，所以不會送兩次。
  同時到期的排程每個間隔 10 秒送（`jobs/schedules.py` 的 `SEND_GAP_SECONDS`）：2026-11 三台冷氣都排在 07:00、相隔一秒送出時，九天裡有兩天排最後的主臥回報成功卻沒關（紅外線沒有回讀）。
- **不 fallback 到另一條路徑。**HA 斷線、設定不符就拒絕或等，不改走雲端或直接 IR。
  HA 斷線時一切設備狀態都是「未知」，不是「關」。
- **單一程序、單一 worker。**背景工作在這個程序裡跑；多 worker 會讓每個工作跑兩次。
- **每張表開 RLS**（遷移版本裡做）。新增資料表時照做。
- **已套用到正式資料庫的遷移版本檔不能刪。**資料庫停在程式不認得的版本時啟動會失敗（`Can't locate revision`）。
  退回含遷移的提交時保留版本檔，或另加新版本把結構改回去。
- **schema 用連線後的 `SET search_path` 設定**（`store/db.py`），不要改回連線參數 `options`：Supabase 的連線中繼站會悄悄丟掉它，表就會建到 `public`、撞上舊系統的同名表（2026-10-21 切換時實際發生）。
- **金鑰一個用途一把**（Dashboard、HA、每台電腦、管理），值放在環境變數，啟動時登記；換掉一把，舊的自動失效。
  Dashboard 代表某個人呼叫時，另帶一張 5 分鐘內有效的身分簽章。
- **公開 repo**：不放家裡的網路位址、對外網址、機器名稱、帳號識別或真實的區域名稱；
  測試用中性名稱（冷氣一、感測一、房間一）。這類值只放在環境變數或不進版本控制的地方。
- **不新增試算表欄位。**試算表只剩三張手動維護的分頁（家庭成員、遙控器、智能居家），由背景同步進資料庫；
  程式寫的值（管家風格、照明區域、規則進度……）都在資料庫。
- **LINE 推播額度**：免費方案每月 200 則。告警只在狀態翻轉時推播；不要加「每次檢查都推」的東西。
- **空調目標是整數 16–30°C**；半度輸入四捨五入，其餘小數拒絕。
- **禁止用家裡的實體家電做測試。**測試用假的 HA、假的雲端服務；試跑環境不送排程、不發 LINE。

## LINE 管家

兩套並存（2026-12，設計在 [管家升級計畫](docs/assistant-upgrade-plan.md)）：

- **舊的**（`pipeline.py`）：一次呼叫回 JSON 動作清單，執行後由第二次呼叫整理查詢結果。沒列在 `ASSISTANT_TOOLS_FOR` 的成員用它。
- **工具式**（`tools.py`）：Claude 把舊動作當工具呼叫、看到結果才寫回覆；對話只帶「目前這一段」（`conversation.current`：往回到第一個超過 2 小時的空檔、最多 30 則），加上 24 小時內管家最後一則自己發的訊息（提醒、每晚推播、廣播；常常隔一陣子才回），已處理完的提醒（待辦已完成或不在）不帶——2026-12-03 使用者同意，取代原本的「24 小時內最多 20 則」，只是挑選、存的東西不變；每人有「記住的事」（`member_memories`，`domain/memory.py`，上限 30 筆）。
  由環境變數 `ASSISTANT_TOOLS_FOR` 依成員名稱開啟（逗號分隔，`*` 是全部）；`ASSISTANT_EFFORT` 選填（low／medium／high，只用在工具式）。
  模型各自設定：舊的用 `ASSISTANT_MODEL`（預設 Sonnet 5），工具式用 `ASSISTANT_TOOLS_MODEL`（預設 Sonnet 5.5）。舊的那套不能直接換成 Sonnet 5.5：它的備用路徑會關掉思考，Sonnet 5.5 不接受。安全檢查拒答（`refusal`）時回一句說明。
  提示詞在 `tool_prompt.py`，使用者 2026-12-02 同意的版本（`docs/assistant-prompt-draft.md`，含上線後的修改），改之前先問。
  **不帶風格**：說話方式是記憶的一筆（沒有 `set_style`），舊的風格欄位只給舊管家與每晚推播用；換到新管家時不搬舊風格（使用者 2026-12-02 決定）。
  **對話帶時間**：給 Claude 的每則歷史訊息前面加傳送時間（［12/02 23:10］），不然昨天說的「明天」會被當成今天的明天（2026-12-03 實際發生）。存的紀錄與 LINE 上看不到。
  **提醒進對話**：⏰／⚠️ 提醒推播成功後也存進那個人的對話（執行紀錄是 `提醒的待辦 todo_id=…`），回「完成了」才對得上；對話開頭是管家的訊息時補一句「（接續之前的對話）」，不丟掉（2026-12-03 之前會丟掉，提醒、每晚推播都看不到）。
  **執行紀錄**：每則回覆另存一段簡短的工具紀錄（`conversation_messages.tool_log`，遷移 `0014`），下一則訊息時附在那則回覆後面給 Claude 看、LINE 上看不到；沒有它時，Claude 會因為對話裡找不到執行痕跡、清單裡也沒有已完成的待辦，而以為自己沒做過、主動「更正」（2026-12-02 實際發生）。
  程式保證（不靠提示詞）：同一則訊息同一台設備只送一次指令；❌ 與沒有明確成功的待辦完成／修改照處理結果原文附上；記下／忘記會在回覆最後註明；一則訊息最多 8 次請求、約 45 秒（LINE 回覆權杖約一分鐘）。
- 兩套都適用：回覆被 LINE 拒收（權杖過期）時改用推播（算額度）；「我的風格」沒有自訂時顯示預設風格的內容，並列出記住的事。
- 訊息每人各自排隊（`api/line.py`，以前是全家共用一個隊伍，工具式一則要十幾秒以上時會卡住別人）。記錄裡有每則訊息 LINE 晚了幾秒才送到、是否為重送，以及管家花了幾秒、問了 Claude 幾次（搜尋 `LINE message arrived`、`butler (`、`butler used`）。
- 2026-12-02 開啟時，effort 預設（high）一則要一分鐘左右；`ASSISTANT_EFFORT=low` 後明顯變快（使用者實測）。
- 舊的那套在工具式開給全家、穩定之後才刪。

## 待辦的結束（時段與跨日，2026-12-02）

使用者要「同一件事在 HB、LINE、Dashboard、Google、Notion 看到的時間一樣」。待辦多了可選的 `end_date`、`end_time`（遷移 `0016`），規則全在 `domain/todos/service.py`：

- `check_end`：同一天只存結束時間；跨日有開始時間時要有結束時間；沒有開始時間的跨日是全天（只存結束日期）；結束要在開始之後。
- `show_span`：14:00／14:00–16:00／22:00 → 12/10 06:00／→ 12/26。清單、LINE、每晚推播、指派通知、提醒都用它。
- 只改開始、沒給結束：結束跟著移動，長度不變（`_moved_end`）；開始時間被拿掉時結束時間也拿掉。
- 提醒：開始前提醒與燈光看開始；逾時提醒從**結束**算（14:00–16:00 的會議 14:10 不會說未完成）。
- Google「待辦」日曆：開始、結束雙向對應；沒有結束的待辦在 Google 是 30 分鐘，剛好 30 分鐘的事件（已連結、HB 這邊沒有結束時）也當成沒有結束，所以不會來回變動。
- Notion 待辦帶入 Notion 的結束；放不進規則的結束（例如比開始早）略過，待辦照樣進來。
- 重複待辦（HB 自己的規則）可以有每次的結束時間 `todo_templates.end_time`（遷移 `0017`；比開始早代表隔天，例如 22:00–06:00；不做跨好幾天的全天重複）。產生的每一筆帶著時段，摘要寫「每週一 09:00–10:00」；只改開始時結束跟著移。注意規則本身的 `end_date` 是「整個週期停止的日期」，不是每次的結束。

## 完成、刪除與復原

`reopen_todo`（`service.reopen`）：最近 7 天內標成完成的待辦改回未完成，燈光提醒、指派等設定都在；同名多筆時列出來請使用者選。
有 Google「待辦」日曆行程的：完成時記住那個行程（`todos.done_event_id`，遷移 `0020`），復原後同步把同一個行程的 ✅ 拿掉、重新連結，不會多一筆；那個行程已被刪掉時改成當新的送出去。重複待辦復原時，已經出現的下一次照留。
**刪除和完成是兩件事**（2026-12-25，Dashboard 用；LINE 管家還沒有刪除）：`service.delete` 是「不要了、打錯了」，不進最近完成，Google 行程一起拿掉；重複的只略過這一次，下一次立刻出現；Notion 帶進來的不能刪。
食品同樣分開：`DELETE /v2/food/{id}` 是用完（7 天內可 `restore`），`/remove` 才是真的刪掉。
`GET /v2/todos` 的 `done`、`GET /v2/food` 的 `used` 是 7 天內可以放回去的。

## 重複待辦與清單上那一筆

- 改規則（`templates.modify`）時，清單上現有的那一筆跟著改，但**只改這次動到的欄位**（`_follow`）：「只改這一次」改過的時間，不會因為改規則的名稱被蓋掉。
- 一般待辦可以改成重複（`PATCH /v2/todos/{id}` 的 `repeat` → `templates.repeat`）：它自己成為第一次，不會多一筆；Notion 帶進來的、Google 的重複行程、超過一天的不行。

## Google 日曆同步

設計在 [管家升級計畫](docs/assistant-upgrade-plan.md) §3–4；程式 `domain/accounts.py`（連結、加密的權杖、更新權杖）、`domain/todos/calendar.py`（同步）、`integrations/google_calendar.py`、`api/oauth.py`（登入後回來的頁面）。

- 四個環境變數一起設才開啟：`GOOGLE_OAUTH_CLIENT_ID`、`GOOGLE_OAUTH_CLIENT_SECRET`、`PUBLIC_URL`（HB 自己的 https 網址）、`ACCOUNT_KEY`（加密權杖的 Fernet 金鑰，44 字）。Google 那邊的重新導向網址是 `PUBLIC_URL` 加 `/v2/oauth/google/callback`。
- 權限只要 `calendar.app.created`：HB 自己建的「待辦」日曆可以讀寫，看不到成員的其他日曆。
- 成員在 LINE 跟工具式管家說「連結 Google 日曆」拿到 15 分鐘內有效的登入連結；取消連結會撤銷授權，「待辦」日曆留著，再連結時沿用。
- HB 的變動約 2 秒送到 Google（`nudge`）；Google 的變動靠 Google 的推送幾秒內進 HB，每 10 分鐘再對帳一次（沒登記到通知的人每 60 秒）。見「同步」一節。規則見 `calendar.py` 開頭；重點：一個 Google 重複系列在 HB 一次只有一筆；完成的事件標題前加 ✅、不會再帶回來；Notion 來的待辦與沒有日期的待辦不同步；只同步指派給本人的待辦。
- Google 拒絕授權（例如在 Google 那邊撤銷）時，帳號標成失效並用 LINE 通知本人一次（算推播額度），之後不重試。
- **「Notion（唯讀）」日曆**（`domain/notion_calendar.py`，跟 Notion 待辦同一個 `notion` 工作，每 2 分鐘；每人只讀一次 Notion，同一份結果同時更新待辦與這個日曆）：同時有 Notion 資料庫與 Google 連結的成員，HB 把自己的 Notion 項目單向複製到另一個 Google 日曆，讓任何日曆 App 都只看到自己的（Notion 日曆 App 無法只顯示自己的項目）。範圍是成員的「Notion 篩選」**去掉 `!` 排除條件**（所以休假也在，待辦照舊排除），從 30 天前起；保留 Notion 的時段與跨日；事件 id 就是 Notion 頁面 id（不用資料表），說明欄連回頁面；在 Google 改的下次會被蓋回。日曆 id 存在帳號的 `data`（`notion_calendar_id`），在 Google 刪掉會自動重建。Notion 待辦也帶入結束（見「待辦的結束」）。

## 每晚的休假對照（2026-12-02，設計在管家升級計畫 §5）

`domain/todos/leave.py`：每晚 21:00 的推播最後原樣附上「上班時間、未來 7 天、公司行事曆沒有休假的私人行程」。只給有 Notion 資料庫的成員；資料來自 Notion 工作最近一次的讀取（`app.state.notion_read`，不另外打 Notion），用只讀整合（MCP 讀不到公式）。
- 休假＝名稱分析含「休假事件」且符合成員 Notion 篩選的「是誰」條件；國定假日＝類型「國定假日」。休假不帶時間＝整天（公司慣例：標題「休假」、person 本人）。
- 算在內的行程：有時間的（沒結束算 30 分鐘），或沒時間但跨好幾天的；只有一天又沒時間的是任務，不算。上班時間平日 09:00–18:00（使用者確認）。
- 休假要蓋住行程在上班時間的整段才算有請假。成員說「○○不用請假」（`no_leave_needed`，待辦的 `leave_ok`，遷移 `0018`）就不再列。

## 經 Notion MCP 寫公司休假（2026-12-03）

只有本人、只寫休假；讀取一律走只讀整合（MCP 讀不到公式）。
- `integrations/notion_mcp.py`：不用 MCP SDK，直接打 HTTPS（2026-07-28 無狀態協定、PKCE、`resource` 參數）。HB 跟 Notion 註冊一次、client id 存 `system_state`（再註冊會讓舊授權失效）。
- `domain/notion_link.py`：LINE「連結 Notion」，用公司帳號登入；token 加密存放，**更新一次只做一個**（Notion 每次更新都換掉 refresh token，用到舊的會撤銷整個授權）；180 天上限前一週 LINE 提醒一次；被拒就標失效、LINE 通知一次。
- `domain/leave_desk.py`：`request_leave` 只產生預覽，`confirm_leave` 才寫，而且**只寫預覽的那一筆、只能在下一則訊息**（`Turn.serial`）；兩者的回覆都是程式原文，不讓模型改寫。寫法照公司慣例：標題「休假」、類型「個人休假」、person 本人、Date 不帶時間＝整天，半天帶 `+08:00` 的時間，套「休假」範本；寫完立刻讀回來比對時間。取消是移到 Notion 垃圾桶（可還原）。改時間（`action=change`，2026-12-04）改的是同一頁的 Date（`notion-update-page` 的 `update_properties`，改成整天時把 end 設成 null），那天有好幾筆時不改、請使用者先取消；HB 記住改後的時間，直到 Notion 的讀取也是新時間為止。哪些休假存在是看 Notion 工作最近一次的讀取（最多舊 2 分鐘），再加上 HB 自己剛寫的、扣掉剛取消的，所以寫完馬上取消也找得到（2026-12-03 實測時發現的漏洞）；下一次讀到 HB 寫的那筆時，確認「名稱分析」有把它算成休假，沒有就 LINE 告訴本人一次。
- 環境變數：`NOTION_LEAVE_SOURCE`（行事曆的 data source，`collection://` 那串）、`NOTION_LEAVE_TEMPLATE`（「休假」範本 id，選填）。**不寫進程式**，因為它們識別公司的工作區。沒設就沒有休假工具。

## 同步：版本號＋通知＋定時對帳（2026-12-02 使用者同意）

整個系統的同步統一用一個做法，不要各處另做一套：

- **版本號**（`store/revisions.py`）：每類資料（todos、food、schedules、devices、lighting）一個數字，任何已提交的變動都讓它加一。掛在資料庫 session 上（新增、修改、刪除與 ORM 批次更新），所以任何寫入的路徑都不會漏報；只在這個程序的記憶體裡，重啟後從啟動時間起算（讀的人看到新數字會再讀一次）。
- **通知**：變動一提交就叫醒需要的人。待辦變了 → 那個人的 Google「待辦」日曆約 2 秒後同步（`CalendarSync.nudge`，同步自己造成的變動不會再叫醒自己，同一時間只有一次同步）。Dashboard 問 `/v2/revisions`（只回這幾個數字，遙控器也可以問），哪類變了才重抓那一頁。
- **Google 推送**（2026-12-02）：每人的「待辦」日曆跟 Google 登記通知（`Accounts.keep_watching`，`calendar_watch` 工作每小時檢查，剩不到一天就換新的、停掉舊的；Google 不會自動續，一次最長一週）。Google 通知 `POST /v2/google/notify`（只說「有變動」，比對頻道與 token 雜湊後叫醒那個人的同步，不是我們的也回 200 免得 Google 一直重送）。不需要驗證網域，只要 HTTPS。
- **定時對帳只當保險**：有登記通知的人每 10 分鐘（通知官方說不保證 100% 送達），登記失敗或還沒登記的人照舊每 60 秒；Notion 每 2 分鐘（Notion 不能推送，這就是它的主要方式；原本 5 分鐘，使用者同意改 2 分鐘）。
- 刻意不做：訊息佇列或 Supabase Realtime 之類的外部服務（多一個依賴）；瀏覽器直接拿 HB 的金鑰。之後若要 Dashboard 真正推送，照「編輯區域」的作法發短效通行票、只傳「哪類變了」（SSE），畫面端不用改。

## 區域與位置（2026-12-26）

- **設備在哪、有哪些區域，都以 HA 的「區域」為準**（`Device.area`、`domain/areas.py`）。試算表的「位置」只剩除濕機用，因為它不在 HA。燈的 `room` 也跟著 HA（清單帶 `area` 時更新；1.15.0 以前的整合不帶，就保留原值）。Dashboard 與 API 都不能改燈的房間。
- `areas` 表是 HA 的鏡像，以 HA 的區域 ID 識別，改名不會斷歷史；HA 離線或整合沒送 `areas` 時都不動，不會誤刪。
- 整合送的 `readings`：**有這個鍵＝區域有這種感測器，null＝目前讀不到**。沒有感測器的種類不顯示，讀不到的顯示未知。
- 溫度、濕度、CO₂ 每 5 分鐘記一筆，留 400 天。區域的數值由 HA 算好（例如幾個感測器的平均）。感測器的讀值照 HA 的，HB 不校正；試算表的溫濕度補償已拿掉（遷移 `0023`），不要加回來。
- 有沒有人：狀態一變就記（每 5 秒比對，`OccupancyLog`），離線、讀不到、感測器移除都記成未知；只留 7 天，但每個區域保留截止點之前最新的一筆。**遙控器拿不到目前狀態與歷史**；兩張歷史表都不進每日備份。

## 電子相框（2026-12-25）

13.3 吋電子墨水相框（BLOOMIN8，直放），每天 06:00、18:00（`DEFAULT_TIMES`，Dashboard 可改）顯示天氣：氣象署鄉鎮預報 05:30、11:30、17:30、23:30 發布，半小時後就換上（預報只快取 5 分鐘，否則會拿到發布前的舊預報；相框也可能早一兩分鐘來）。分工：HB 決定內容並畫圖，HA 是唯一碰相框的地方，
相框自己定時醒來跟 HA 拿圖。協定、第一次接上的做法與硬體限制在 `homeassistant/README.md`「電子相框」。

- **版面是使用者定案的**（`frame/poster.py`，白底）：中間永遠是今天、下面永遠是明天，早晚相同；兩次更新只是換較新的數據。今天的日期後面有星期（例如 `12/30 (三)`，2026-12-30 使用者設計），明天沒有；星期用 `Week.otf`（思源黑體只留七個字，授權在 `Noto-LICENSE.txt`），要顯示其他中文字得另外加字型。改版面或配色先問。
- **今天的溫度範圍要記住**：氣象署的預報隨時間拿掉已過的時段，晚上只剩今晚。還含早上那一段時記下範圍（`system_state` 的 `frame:today`），之後與新的取最低／最高；天氣與降雨機率一律用最新的。
- **畫不出正確的就不畫**：抓不到預報、缺數字、天氣文字不認得時沒有版本，相框保留原畫面，記錄警告。不要改成猜一個圖示。
- HA 每 10 分鐘問 `GET /v2/home-assistant/frame`（設定與圖的版本），版本變了才下載；版本由畫面上的數字算出，被要圖時才畫。
- 每次給圖後相框 15 分鐘後會再來確認，沒顯示成功就再給一次，最多三次（`home_butler` 1.15.1，細節在 `homeassistant/README.md`）。
- 相框睡著時連不到，所以設定改了要等它下次醒來才生效；關掉後畫面停在最後一張。
- 「沒更新」：過了預定時間 1 小時還沒來，或來了 1 小時還沒回報顯示成功（`service.late`）；Dashboard 方塊變紅、`jobs/health.py` 發一次 LINE。電量低於 20% 也發一次，回到 30% 才算恢復（讀數會跳動）。

## 推上 `main` 會觸發哪些事

| 對象 | 什麼變動會觸發 |
| --- | --- |
| Render 後端 | 後端程式與相依檔（Render 後台的 Build Filters 排除了文件、`agent/`、`homeassistant/`、`tests/` 等）。Auto-Deploy 設為 CI 通過後才部署 |
| Mac mini 監控程式 | 不會自動安裝：`agent/mac_metrics_server.py`（給 HA 讀的小服務）由對話在家中主機手動套用。舊的自己回報、會自動更新的版本 2026-10-28 已從家中主機拆除，原始碼 2026-11-05 刪除 |
| Windows 代理程式 | 任何變動都可能讓它重啟一次（那台預定淘汰） |
| HA 自訂整合 | 不會自動安裝，要手動裝並重啟 HA |

## 測試

- 新系統：`venv/bin/python -m homebutler.tests.run`（本機用 SQLite；CI 另用真的 PostgreSQL 跑同一套）。
- HA 整合：CI 的 HA job（`homeassistant/`，pytest，HA 版本與家裡相同）。
- Mac 監控（給 HA 讀的小服務）：`venv/bin/python -m unittest discover -s agent/tests`（只用標準函式庫，CI 不另裝套件）；採樣結果符合 HB 的 `Heartbeat` 由 `homebutler/tests/test_computers.py` 檢查；HA 那端的讀取在 HA job 的 `homeassistant/tests/test_computers.py`。

## 試跑

切換用的試跑環境 `~/Services/hb-trial/`（不在 repo）2026-11-05 起已不能用：它的 `run.sh migrate` 靠的搬資料程式已刪除。
要在本機看新系統，直接用 `homebutler.tests` 的做法或另建一個空的 SQLite 試跑；不要用真實資料。

## Git push 環境差異

`git push` 認證失敗時立刻停下：不設 credential helper、不改 remote、不用 API 繞過，回報即可。
