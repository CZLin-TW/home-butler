# Home Butler：HA 主動連接 HomeButler

Hub 2 的變化由 SwitchBot 直接通知 HA（2026-10-25 起，經家中主機的 Tailscale Funnel，HA 內建 SwitchBot Cloud 整合自己註冊與接收）；
不再經過 HomeButler（`home_butler` 1.10.0 拿掉 Hub 訂閱）。夜燈規則在 HA，詳見 [Hub 光照](hub-light.md)。

Hub 2 光照可透過獨立 [光照等級整合](hub-light.md) 補入 HA；其 1～20 級不是 lux，
目前不加入本整合的 illuminance 同步通道。

若 Apple Home 的空調室溫固定 21°C，使用獨立本機整合 [空調室溫配對](room-temperature.md)
補入可手動更換的溫度感測器。它不依賴本頁的 Render 連線，也不恢復回饋補償。

同步選定存在／亮度感測器；1.1.0 可額外允許 HomeButler 操作已遷移的原生 SwitchBot Cloud 空調。
1.4.0 新增 [感測器配對與 Hue 控制](sensors-and-hue.md)，保留原歷史與 Hue 區域 UUID；必須完成兩端設定才切換來源。
1.2.0 可額外勾選 [IR 電扇按鈕](ir-buttons.md)，只接受 switchbot_ir_buttons 平台的明確選取。
適用 HA OS；開發目標 Core 2026.9.2，實機驗證狀態見 [驗證紀錄](../docs/verification.md)。
不需要 Aqara 開發者帳號、不需要把 HA 的 8123 port 對外開放，也不用重新配對 FP2。

## 安裝

1. 先部署支援本整合的 home-butler 後端，再部署 Dashboard v1.46.0。
2. 在 Render 新增環境變數 `HOME_ASSISTANT_API_KEY`：使用獨立隨機金鑰（至少 32 字元）。
   可用密碼管理器產生 64 位英數密碼，或在本機 Python 執行
   `python -c "import secrets; print(secrets.token_urlsafe(48))"`。
   這不是 HA 長期存取權杖；不可沿用 owner、Siri、Homebridge key。不要貼到聊天、repo 或 URL。
3. HA「設定 → Apps（應用程式；部分介面稱附加元件）」檢查已安裝清單。
   若沒有 **Terminal & SSH**，從 App Store 安裝官方版本。若找不到，先到個人資料開啟進階模式。
   啟動後選「開啟網頁介面」。本機網頁終端即可，不必對外開 SSH port。
4. 取得通過 CI 的 home-butler 完整 commit SHA，將下面 `COMMIT_SHA` 換掉，再在 HA 終端執行：

   ```sh
   curl -fL https://raw.githubusercontent.com/CZLin-TW/home-butler/COMMIT_SHA/homeassistant/install.sh -o /tmp/install-home-butler.sh
   sh /tmp/install-home-butler.sh COMMIT_SHA
   ```

   安裝器只替換 `/config/custom_components/home_butler`，若已有舊版會先備份到
   `/config/home_butler-backup-日期-程序編號`。不改 configuration.yaml、HomeKit Bridge 或 FP2 配對。
   若偏好手動：把 repo 的 `homeassistant/custom_components/home_butler` 整個資料夾放入
   HA 的 `/config/custom_components/`。File editor 單檔上傳不適合大量套件檔案。
5. 重新啟動 **Home Assistant**（不是只重載 YAML），「設定 → 裝置與服務 → 新增整合」找 **Home Butler**。
6. 輸入 Render HTTPS 網址、同一把專用金鑰，勾選 FP2 的區域存在與亮度感測器。
   網址只填 HTTPS origin，不加 /api 或 HA 內網網址。
7. Dashboard → 裝置 →「空間感測」檢查有人／無人與 lx。
   後續在 HA 整合的「設定」修改勾選清單；清空可停止分享所有讀值。

## 新舊後端（1.9.0 起）

整合先試重寫後的 HomeButler（`/v2/home-assistant/health`、`/v2/home-assistant/ws`，金鑰用 `Authorization: Bearer`，協定 2），
回 404 才改用舊的（`/api/home-assistant/...`，協定 1）。協定 2 會在每個觀測、空調、IR 按鈕、環境感測器（以及空調指令結果）
附上 HA 的區域名稱與樓層 ID，新後端以樓層決定戶別；協定 1 不附，因為舊後端會拒絕不認得的欄位。
切換到新後端時只需在整合裡換成新後端發的 HA 金鑰（重新驗證流程），網址不變。

## 更新、金鑰變更與復原

使用新 commit 重跑安裝器並重啟 HA，原整合設定保留。
換 key 時先更新 Render，再於 HA 重新驗證；若連線尚未觸發重新驗證，可重新載入整合。
刪除 HA 的 Home Butler 整合即可停止連線，既有 FP2／HomeKit Bridge 繼續運作。
要復原套件，將目前 home_butler 資料夾移到備份位置，再把安裝器留下的前一版備份移回原路徑並重啟 HA。
後端 key 可另外刪除停用端點；Dashboard 先回退、後端後回退。

## 驗收順序

- 人進出每個選定區域：HA 與 Apple Home 先變，Dashboard 約下一次 5 秒更新跟上。
- 沒人時為「無人」，不是「未知」；零亮度顯示 0 lx。
- 暫時停用 **Home Butler 整合**：Dashboard 下一次更新顯示未知，Apple Home 的 FP2 仍可使用。
- 重新啟用：只顯示當下快照，不補播離線事件。
- 改區域名稱／entity ID：穩定 registry ID 保留對應；刪除來源顯示未知；取消勾選則移除卡片。
- FP2 本身離線：要等 HA 原整合判定 unavailable；HomeButler 的心跳不是額外的實體探測。

## API 與界線

| 入口 | 權限 | 用途 |
| --- | --- | --- |
| GET /api/home-assistant/health | 專用 HA key | 協定版本／能力 |
| WSS /api/home-assistant/ws | 首個 hello frame 的專用 HA key | HA 主動連入，同步選定觀測／空調／IR 按鈕可用性並接收限定命令 |
| GET /api/home-assistant/observations | HB owner key（Dashboard 伺服器持有） | 最新可用性與選定觀測 |

快照每 30 秒更新、90 秒過期；斷線立即未知。狀態改變約 0.2 秒合併後推送。
Snapshot 含遞增 sequence；重連重設，由 server 隔離舊連線。每 frame 上限 128 KiB，最多 128 個來源。
來源時間為 HA last_updated；received_at／age_seconds 只描述傳輸的新鮮程度。
觀測不存歷史、不呼叫 Sheets；空調下行只接受以下明確選取與白名單能力，不接受任意 HA service call。
單一 HA 對單一 HB process／worker；多副本部署前需要另設共享狀態協調。

離線 backend tests 在 repo 根目錄執行 unittest；真實 HA 框架 tests 在 Linux：
`pip install homeassistant==2026.10.2 pytest-homeassistant-custom-component` 後於本目錄 `pytest -q`。
測試不連家庭 HA，也不代替上述實機驗收。

## 自動化記錄（Home Butler 1.8.0，選配）

讓 Dashboard 裝置頁的「自動化」區塊看得到 HA 有哪些自動化、最近哪一條執行過，家人不必進 HA 就知道「為什麼它自己動了」。

- **預設關閉。** 在整合的「設定」勾選「分享自動化清單與最近的執行記錄（唯讀）」才會送出；取消勾選後下一次快照就不再帶這份資料，後端也隨即清掉。
- 送出的內容只有：每條自動化的實體 ID、名稱、是否啟用、上次執行時間，以及最近 30 次執行（時間、哪一條、HA 給的觸發來源說明）。不含條件、動作或任何設備狀態。
- **純顯示。** 這條通道沒有啟用、停用、修改或觸發自動化的指令；後端與 Dashboard 的對應端點只有 GET。
- 只有實際執行（條件通過、開始跑動作）才會記錄；被觸發但條件不符的不會出現，那要看 HA 自己的追蹤記錄。
- 最近執行清單只放在 HA 的記憶體，HA 重啟後從空的開始；每條自動化的「上次執行」來自 HA 還原的狀態，重啟後仍在。
- 需要後端宣告 `automation_log` 能力才會送：舊後端會拒絕不認得的快照欄位而中斷整條連線，所以整合遇到舊後端就安靜地不送。
- 送出前逐欄檢查（實體 ID 格式、名稱長度、時間為有限非負數），不合格的項目直接略過。一筆被後端拒絕的快照會讓連線重連，而空調控制走同一條連線。

## 劇院功能開關（Home Butler 1.7.0，選配）

新增獨立的 **Theater Agent 1.0.0** 本地整合，提供 KEF 連動、電視畫面自動恢復、
電視與 AVR 電源同步三個 switch。HA 直接讀寫 Agent 的功能旗標，Render／HB 斷線時仍可操作。
設備連動仍由 theater-agent 執行；不在 HA 重建同一套規則。

建議路徑：`Dashboard → HB → HA Home Butler → HA Theater Agent → theater-agent`。
HA 開關與 HB 共用控制器、狀態回讀及互斥鎖。金鑰只需填在本地 Theater Agent 整合。
先加入本地整合並確認三個開關讀值，再於 Home Butler 選取該整合，最後才切換
Render 的 `THEATER_VIA_HA=true`。完整[安裝、驗證及復原步驟](theater-agent.md)。

舊的劇院網址／金鑰設定仍可維持 1.6.0 的直連中繼；選取本地整合後會清除這兩欄。
選定的本地整合失聯、停用或移除時會拒絕操作，**不會自動切回舊中繼或 PC agent**。
`THEATER_VIA_HA=false` 仍明確選擇 PC agent 路徑。

只允許 summary 與三個已知布林旗標，不提供任意 HA service 或 HTTP proxy。
劇院仍有獨立指令車道，不與空調共用。寫入結果未知時不重送，只能重新讀取確認。


## 空調遷移

1. HA 加入原生 **SwitchBot Cloud**（Token／Secret 只填 HA），確認空調的開關、冷暖／除濕／送風、整數溫度與風速可用。HA 新匯入的初始狀態不可當作實機已驗證。
2. 部署本版 HB 與 Dashboard，再用通過 CI 的完整 commit SHA 更新本整合並重啟 HA。
3. 確認 HA 原生空調顯示名稱與 Sheet 的設備名稱完全一致。例如「客廳空調」。
4. HA → Home Butler → 設定，保留原 FP2 勾選，另勾選要交給 HA 的原生空調。
   第一次勾選時固定 registry ID 與 HB 名稱；後續改 HA entity ID／名稱仍保留對應。
   若要改 HB 對應名稱，取消勾選保存，再以新名稱重新勾選；不要同時產生同名來源。
5. Render 設 `HOME_ASSISTANT_AC_NAMES` 為 JSON 名稱陣列，先一台或明確選定全部：
   `["客廳空調", "主臥空調", "次臥空調"]`。此設定是控制權切換，即使 HA 失聯也不退回舊 IR。
6. 檢查 Dashboard 顯示「由 HA 管理」：整數調溫、HA 模式／風速、HA 斷線未知；回饋介面退出；v1.55.0 可在 Dashboard 建立經 HA 執行的一次性手動排程。
   在 HA 手動操作後確認 Dashboard 與 LINE 查詢跟著更新，再測 Dashboard → HA。
7. 在 HA HomeKit Bridge 明確匯出選定 climate，確認 Apple Home 操作及狀態。
   遷移後使用新 HA 配件；舊 Homebridge 不列入相容驗收（HA 關機沒有模式，舊插件可能顯示無回應）。新配件驗證後再移除舊空調配件，避免重複。
   HA HomeKit 投影的除濕／送風 UI 及 Siri 功能須另外驗證，不假設與舊 Homebridge 模式開關完全相同。

到期關機由 HB 依 Sheet「自動關機小時數」產生「自動（HA）」排程
（計時與排程列都在 HB，不建立 HA 自動化，[說明](../docs/ac-auto-off.md)）；沒有明確 HA 手動標記的舊排程到期取消。
v1.55.0 起新建或明確編輯的手動排程會標記「使用者（HA）」並經 HA 執行；殘留的舊來源列不能轉換。
每日重複或條件式自動化仍建議在 HA 設定，Dashboard 的一次性排程由 HB 管理。舊 Sheet 設定與歷史保留但不作目前狀態來源，不能以空值回退舊讀值。
Dashboard／LINE 的半度輸入會 half-up 歸整；HA 原生實體步幅由 SwitchBot 整合決定。
已移轉後若要撤回，先停止該空調的 HA 自動化與新 HomeKit 配件，再明確清理舊排程／回饋設定，
最後才移除 Render 名稱白名單並重新建立舊後端狀態；單純 revert 程式不等於安全撤回控制權。

### 通道契約與限制

連線仍使用 protocol 1，以 `climate_control` 能力協商保持舊觀測客戶端相容。
完整 snapshot 另含至多 20 個選定 climate 的穩定 ID、固定 HB 名稱、可用性、模式、溫度及風速。
後端使用獨立 Render 名稱白名單限制發送；HA 再依本機來源白名單限制目標，不接受外部 entity ID、
任意 domain／service／attributes。HA 登記平台必須是 switchbot_cloud，避免 HB→HA→Homebridge→HB 循環。
命令只在當前已認證連線執行，有效期 15 秒；HA 動作期限 20 秒、HB 等待 25 秒。
單一命令可能需數次原生 climate 服務呼叫，部分成功／超時回 unknown，不自動重送。
**風速併在同一個紅外線裡**（`home_butler` 1.12.1，2026-11-07）：Dashboard 每次都送整組設定，以前在「溫度＋模式」之後另送風速，
只改風速冷氣也嗶兩聲。現在先把風速放到原生空調上（不送出），再送溫度＋模式，一個紅外線全部到位；失敗就把風速改回。
做法與限制同[室溫配對的固定自動風速](room-temperature.md#日後更換-sensor-或設定配對風速)（靠 HA 內建 SwitchBot 整合的內部欄位，找不到時退回分開送）。
「自動」模式交給配對時、以及關機中只帶溫度（先 `turn_on`）時，仍是兩個紅外線。
HA 對最近 256 個 request ID 去重；命令不持久化、不離線重播，斷線立即使待處理結果未知。
HA 回覆成功還必須與請求設定一致；狀態來源依然只是整合觀察，不保證 IR 實體收到。
兩邊都以原生 HA 狀態為準，收到較舊的 snapshot 不覆蓋較新的命令回覆。

## 空調的「自動」（`home_butler` 1.12.0，2026-10-29）

空調指令的模式是自動（`heat_cool`）時，不送給原生空調（SwitchBot 沒有這個模式），改送給同一台空調的[室溫配對](room-temperature.md#自動模式1202026-10-29)，由它依室溫決定冷氣或暖氣；回報成功的條件是最後在冷氣或暖氣。沒有配對就失敗、不送指令。

## HA 自己的系統健康（`home_butler` 1.13.0，2026-11-07）

HA 的管理程式（Supervisor）判定系統「不健康」時，HA 會在「設定 → 修復」列出 `hassio` 的 `unhealthy_system_<原因>`。
整合把這些原因（只有原因名稱）附在快照的 `unhealthy` 裡轉給 HB（HB 有 `system_health` 能力才送；舊後端不收未知欄位），
修復清單一變就重送。HB 持續 30 分鐘不健康就發 LINE，恢復時再發一次（`homebutler/jobs/health.py`）。
起因：2026-10-29 Supervisor 自動更新時當掉、退回舊版，HA 標成不健康，之後九天所有自動更新都停住，HA 照常運作所以沒人發現。
不讀 Supervisor 的其他資訊，也不會自己去修；處理方式見上層的 `CLAUDE.md`「HA 核心啟動時會隨機當掉」。

## 區域狀態（`home_butler` 1.15.0，2026-12-26）

每個 HA 區域自己的溫度、濕度、CO₂ 與有沒有人，附在快照的 `areas` 裡轉給 HB（區域 ID、名稱、樓層、讀值；後端有 `areas` 能力才送）。整合沒有選項要填，全在 HA 設定：

- **溫度、濕度**：「設定 → 區域」裡替該區域指定的溫度與濕度感測器。
- **CO₂、有沒有人**：貼上標籤「區域狀態」（ID `qu_yu_zhuang_tai`）的實體。種類看 device_class（`carbon_dioxide`；`occupancy` 或 `presence`），屬於哪個區域看實體的區域，沒設就看裝置的。同一區域同一種有兩個時，取實體 ID 排序第一個。其他種類（例如亮度）忽略。
- 一個區域有好幾個感測器時，在 HA 建群組，把群組指定給區域或貼標籤；之後增減感測器只改群組成員。
- 一種都沒有的區域不送。感測器讀不到時種類還在、值是 null。

Hue 清單的每個房間／區域也會帶 `area`：它在 HA 的哪個區域（看 Hue 整合替它建的燈）。「全家」在 HA 沒有燈，是空字串。

## 區網電腦的監控（`home_butler` 1.11.0，2026-10-27）

選項「要轉給 HomeButler 的區網電腦」一行一台：`名稱=http://<位址>:<埠>/metrics`（只收私有位址）。整合每 60 秒讀一次，附在快照的 `computers` 裡轉給 HB；HB 依名稱記錄，第一次收到時接手同位址的舊卡片，歷史延續。讀不到只記一次警告；超過 5 分鐘沒有新樣本就不再轉送，卡片會變灰。對方是 `agent/mac_metrics_server.py`，只回答 HA 的位址。

## 電子相框（`home_butler` 1.14.0，2026-12-25，選配）

BLOOMIN8 13.3 吋彩色電子墨水相框（直放）。HB 畫圖、決定更新時間；這個整合先把圖抓好放在記憶體，相框自己定時醒來跟 HA 拿。HB 不知道相框在哪，相框也不連外網。

- **選項**「電子相框的區網位址」：在路由器綁定固定位址後填入，留空就是沒有。相框沒有任何驗證方式，所以只回答這個位址，其他來源一律 404。
- **每 10 分鐘問一次 HB**（`GET /v2/home-assistant/frame`）：設定與今天那張圖的版本；版本變了才下載。讀不到只記一次警告，沿用上次的設定（存在 HA，重啟不會不見）與圖；圖不存檔，重啟後馬上重抓。
- **相框來拿時**：有今天的圖就給，沒有（或已關閉）就回 204、相框保留原畫面。不論哪一種都告訴它下一次何時來。
- **15 分鐘後再來確認一次**（1.15.1）：已顯示就回 204、睡到下個更新時間；沒顯示就再給一次圖，每次更新最多來三次。2026-12-27 早上相框拿了回答卻沒有回報，也不會自己重試，要等 12 小時後的下一次。這段來回只在 HA 與相框之間，回報給 HB 的 `next_at` 仍是下個更新時間。
- 給了圖卻沒回報顯示時，下次來會在 HA 記錄留警告（搜 `never said it was shown`），並寫明它有沒有來下載圖檔。
- 上次來、上次顯示成功、下次何時來、電量，附在快照的 `frame` 轉給 HB；後端沒有 `frame` 能力時不送。

### 相框的協定與限制（韌體 1.8.46 實測）

- 醒來後 `GET <upstream_url>/eink_pull?device_id&pull_id&cron_time&battery`。一律回 HTTP 200 的 JSON：有圖 `{"status":200,"type":"SHOW","data":{"next_cron_time":"…Z","image_url":"…"}}`，沒圖 `{"status":204,"data":{"next_cron_time":"…Z"}}`。顯示完成後再 `GET <upstream_url>/eink_signal?pull_id&success=1`，約在下載後 20～30 秒。
- **`next_cron_time` 不能是空的**（它會從此不再來），也不能是過去的時間（會一直重來）。時間誤差約 ±30 秒，可能提早，所以「下一次」從 10 分鐘後算起。
- **`image_url` 的檔名每次都要不同**，重複的檔名會顯示它自己存著的舊圖。結尾要是 `_P.jpg`（直放）。
- 圖是 1200×1600 的 baseline JPEG。1.3 MB 失敗、0.87 MB 成功，這裡上限設 1 MB（目前的版面約 150～180 KB）。回應要有 Content-Length，不能壓縮或轉址。
- 連不上伺服器時它會自己一直重試，恢復就馬上來拿；已經拿到回答、之後才失敗的不會重試（2026-12-27）。電量讀數會上下跳幾 %。
- 相框的本地 API 沒有驗證，不要讓它對外網開放。

### 第一次接上

HA 裝好、選項填好後，用手機 App 叫醒相框，在它醒著的一兩分鐘內從同一個網路執行（`cron_time` 是 UTC，填幾分鐘後；過去的時間會讓它一直重來）：

```sh
curl -X PUT http://<相框位址>/upstream/pull_settings -H 'Content-Type: application/json' \
  -d '{"upstream_on": true, "upstream_url": "http://<HA 位址>/api/home_butler/frame", "token": "", "cron_time": "<YYYY-MM-DDTHH:MM:SSZ>"}'
```

`GET` 同一個路徑可以讀回設定。之後的時間都由 HA 告訴它，HA 換位址時才要重做。停用時把 `upstream_on` 設成 `false`。
