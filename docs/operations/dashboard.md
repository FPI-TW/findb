# 資料導入營運台

Dashboard 透過具名 session 與 Admin API 提供監控及授權操作，不直接連線資料庫。
既有頁面 URL 保持相容，營運台依下列責任分組：

| 分組 | 頁面 |
| --- | --- |
| 營運監控 | 營運概況、資料完整性、缺漏告警、供應商佇列、資料品質 |
| 營運操作 | 排程控制、歷史回補、Universe 名單 |
| 資料稽核 | 修正稽核、改代號、原始資料 |
| 系統管理 | 交易日曆、API 憑證、管理者使用者 |

桌機可收合側欄。手機可直接切到概況或缺漏告警，其他功能從選單進入。頁首顯示環境、主題與重新整理，帳號選單提供角色資訊及登出。

## 營運概況與排程控制

- `/dashboard/operations` 先列出排程、當期交付及佇列異常，再按市場顯示各供應商的實況和交付狀態。
  「查看排程」展開對應排程，「查看缺口」選取資料完整性矩陣中的資料集和交易日。
  等待下一輪、未到期、預定自動補缺和正常停止本身不列為異常。查詢失敗時先看最後成功時間。
- `/dashboard/operations/schedulers` 每個排程一列。依序核對實際狀態、Owner 設定及最近一輪。
  選取排程名稱可展開多列，比對心跳、受阻原因、各 feed 時間與交付進度。網址可用 `scheduler` 指定初始展開的排程。
  只有 Owner 可使用右側啟停及批次控制。部署前展開部署檢查，確認所有排程的設定與實況均已停止。

## 公開查詢

`/dashboard/lookup` 預設開啟「資料集時間範圍」，可按市場、資料集篩選或清除條件。
「標的」支援搜尋、排序、分頁與匯出符合條件的 CSV。點代號複製 `MARKET:SYMBOL`，右側箭頭開啟商品明細。
明細提供端點資料範圍、適用的期貨合約與可展開的 API 範例，可直接複製網址或 curl。
「恆生指數成分股」提供指數和 HSICS 代碼。Lookup 使用 Serve API，與營運台的管理員權限分開。

## 資料完整性

入口為 `/dashboard/operations/completeness`，是追蹤每個資料集每日是否完整的主畫面。

- **矩陣**：每個 full-market feed 一列（資料集、供應商、市場），每個交易所當地交易日一格。
  - 預設顯示到今天為止的 28 天，可指定起迄日，最多 62 天。
  - 可依市場篩選，或只顯示有缺口的資料集。
  - 每 60 秒更新，納入頁首的「重新整理」。
- **每格狀態**：
  - ● 完整：data + no_data + unavailable = expected
  - ◑ 未完成：尚未逾時
  - ◐ 逾時：過了期限仍有缺漏或受阻
  - ○ 尚未到期
  - ✕ 已到期但沒有計畫
  - · 休市或依設定略過
  - ◷ 待補缺（`pending_complement`）：美股個股已過 FMP 交付期限，等 Twelve Data 補缺結算。明細與新鮮度顯示預定時間 `complement_at`（交易日次日台北 18:00），保留缺口計數，暫不計入延遲。
    - 港股 FMP 在啟用逐檔告警後，只有全部缺漏都在等待 T+3 才使用 ◷。若同時有正式缺漏，保留逾期狀態並分列兩種筆數。標有「試算」時，原告警仍有效。港股時間以香港時間顯示。
    - 港股缺漏明細可篩選 T+3 待補或正式缺漏，查看原因，並匯出當頁 CSV。
  - ◆ 已回補：沒有每日計畫的日期（首次抓取日之前或已到期卻沒有計畫），由回補完成
  - ◇ 回補部分完成：同上，但回補只完成部分，仍算缺口，可再帶入回補
  - 空白：首次抓取日之前
  - 有每日計畫的日期，回補寫入會直接更新該計畫的計數，格子照計畫狀態顯示。

  數字是缺漏＋受阻檔數。黃框表示已存計數還在同步，數字可能落後，由系統自動補正。

- **讀取方式**：矩陣只讀已存的計畫摘要、分區計數、日曆決策、Twelve Data 補缺請求狀態、已結束的回補 items 與未關閉告警，不在讀取時重新分類計畫
  （API 見 [API 使用指南](../api/api_usage_guide.md)）。
- **所選格子**：點選後在側欄顯示計數、完成期限、是否逾時與未關閉告警。
  - 「載入缺口明細」按下才讀 `/delivery-plans/{plan_id}/summary`，可依缺漏、受阻、無法取得篩選，每頁 200 筆。
  - operator／owner 可「帶入回補」，帶著供應商、資料集與日期開啟歷史回補分頁。草稿以 URL 參數 `seed` 傳遞，
    填入表單後立即從 URL 移除，重新載入不會再填一次；仍需預覽、確認與送出才會建立回補。
- **URL 參數**：`from`、`to`、`market`、`gaps` 與所選格子（`dataset`、`provider`、`date`）。
  營運概況的 feed 連結帶這三個欄位，直接選取該 feed 的預期日期。
- **說明**：`expected = data + no_data + missing + blocked + unavailable`。正常無資料依後端持久化證據判定；
  無法取得（例如供應商未收錄）不算缺口；清單外有資料是 provider 有提供、但不在凍結清單上的標的，
  已寫入，不計入預期。

## 缺漏告警、Universe 名單與歷史回補

三個側欄入口共用 `/dashboard/operations/deliveries`，依 `tab` 切換，預設開啟缺漏告警。
viewer 不顯示歷史回補。舊的計畫分頁連結（`tab=plans`）會帶著 `dataset`、`date` 導向資料完整性頁。
頁面只呈現 Full market，沒有執行模式分頁；Dashboard 所有請求固定帶 `execution_profile=full_market`。

- 歷史回補預設先顯示紀錄。按「新增回補」或「帶入回補」才展開表單、載入可選範圍。
- 歷史回補列表只讀各請求的狀態件數（`include_items=false`）；展開某一列時才分頁載入該請求的日期項目，
  每個日期另列出該日期寫入的清單外代碼。
- 選擇可選成員的資料集（生成的 `INTRADAY_DATASETS` 與 `DAILY_SELECTION_DATASETS`，TAIFEX 以外）時多一個
  「成員範圍」：只補缺口（預設），`SYMBOL_SELECTION_DATASETS` 另有指定代號（TWSE／TPEx 沒有），日線另有
  全部重抓（#827）。指定代號時填代號清單，以空白、逗號或換行分隔，
  空白、格式錯誤或超過 200 個時不能預覽。預覽會列出每個日期要抓的成員數（缺口、指定代號或全部成員），
  沒有成員可抓的日期在建立時直接結束。
- 盤中資料集另有「回補方式」：逐日回補（預設）或整月大量回補（#731）。整月時起訖改選月份，送出月初與月底；
  成員範圍只有缺口與指定代號。預覽列出每個月份要抓的交易日數與每月成員數，沒有要抓的交易日的月份在建立時
  直接結束。列表的日期範圍顯示月份並標「整月」，展開後每列是一個月份。規則見
  [整月大量回補](full_market.md#整月大量回補)。
- 缺漏告警追蹤資料集／日期層級的交付；「帶入回補」僅切換分頁並填入條件。
  operator／owner 仍需預覽交易日、確認與送出，才會建立回補。
- TAIFEX 同日 universe 候選超過交付截止仍未發布時，告警顯示「Universe 等待發布」與候選數，
  不提供無效的歷史回補捷徑。
- Universe 名單分頁上方列出每個可更新名單的資料集：目前發布的名單（生效日、成員數、發布時間與發布者）、
  較新的待發布候選，以及最近一次手動更新的狀態、要求者與失敗代碼。Owner 可按「手動更新」排入一次名單更新；
  確認對話框說明手動更新等同核准（取得的名單直接發布，不受 2% 門檻限制，尚無 baseline 時成為第一份 baseline），
  並要求填寫至少 5 個字的原因。同一資料集有未結束的手動更新時按鈕停用；viewer 與 operator 只看得到狀態。
  規則見 [Full market](full_market.md)。
- 同一分頁下方唯讀列出待發布版本，並可檢視相對最近 published release 的新增、移除、欄位變更與未變更成員數；
  個別候選的發布仍由既有 Owner API 治理。
- 在缺漏告警、Universe 名單與歷史回補之間切換會保留回補草稿；重新載入頁面不保留未提交草稿。
  手動與定期更新不改寫草稿、預覽或確認狀態；修改參數或帶入新的告警會取消先前預覽與確認，
  較晚完成的舊預覽也不能授權目前草稿。建立後由回補紀錄刷新顯示已建立請求。

URL 的 `tab=alerts|candidates|backfills`、告警 `p/ps`、Universe 名單分頁的候選清單 `cp/cps`、回補 `bp/bps`
各自獨立。切換分頁、篩選及換頁可用瀏覽器上一頁／下一頁還原；新篩選會將該清單頁碼重設為 1。
舊連結帶的 `profile` 參數會被忽略，不報錯也不切換內容。
完整性矩陣與告警都是唯讀核對，不會啟動抓取，也不會自動建立回補；排程操作集中在「排程控制」。

## 改代號

入口為 `/dashboard/operations/symbol-changes`（#919），所有角色可檢視，只有 Owner 能確認或駁回候選。

- **改代號候選**：名單發布時找到的「只改代號」組合，列出兩邊的代號與證券名稱、交易所、來源名單與偵測時間；可切換待確認、已確認、已駁回。
  - 確認時帶入偵測摘要當依據，Owner 補上交易所公告或公司申報文件的網址後送出，以候選的生效日登記紀錄。
  - 新代號寫入第一筆資料前沒有 instrument，「確認」不能按；駁回不受影響。
  - 比對規則見 [Full market 操作指南](full_market.md)。
- **改代號紀錄**：有效紀錄（含 FMP 清單自動登記的 `system:symbol-change-list`），可依新或舊代號查詢，勾選後一併列出已撤銷的紀錄。撤銷仍經 Admin API。
- 兩個區塊不輪詢，以頁首的「重新整理」更新；確認或駁回後兩個區塊都會重新讀取。

## 原始資料查詢

在 `/dashboard/operations/raw-payloads` 展開「資料集」，可用中文名稱或代碼搜尋，英文不分大小寫。
搜尋包含已退役的資料集。若歷史代碼未收錄，可輸入完整代碼並選擇「使用代碼」。
方向鍵切換選項，Enter 選取，Esc 取消。選擇「全部資料集」可清除篩選。
搜尋與選取只更新本機草稿。按「查詢」後才將代碼寫入網址及 Admin 查詢條件，並回到第一頁。

## 載入、更新與失敗

初次載入顯示骨架，不提前顯示「無資料」。更新時保留最後成功結果，包括成功查得的空集合，
並在固定高度狀態列顯示更新進度。失敗顯示錯誤、最後成功時間與重試；失敗請求不推進成功時間。
新篩選無快取時使用骨架，避免把上一條件的資料誤當成新結果。

頁首「重新整理」只刷新目前頁面／分頁與必要的選項查詢。概況、排程控制、供應商佇列、資料完整性、DQ、缺漏告警、Universe 名單與候選及
回補紀錄每 60 秒更新；隱藏分頁及瀏覽器背景停止輪詢，重新可見時只有超過 60 秒的資料才補刷新。
稽核、交易日曆、使用者與憑證不定時輪詢，使用手動刷新及操作後失效重取。

更新保留排序、頁碼、展開狀態與捲動；實際資料增減仍會改變列內容。概況部分來源失敗由既有
固定高度狀態列公告，不另插入提示推動卡片、操作列或佇列。查詢、mutation 或直接操作偵測到
認證失效時，立即隱藏受保護內容、取消未完成查詢並清除 operations／calendar／admin 快取，
只導向登入頁一次。後端 401 與既有 `Invalid admin credential` 403 契約會使 session cookie 失效；
一般角色不足、密碼更新要求及業務錯誤仍維持原處理。排程、日曆及回補的後端授權、revision／CAS、預覽與確認機制保持有效。

概況的 freshness 讀取持久化 plan 摘要；資料變更與摘要同交易更新，頁面刷新不重新核對歷史
成員或分鐘 K 線。既有資料初始化期間會顯示 `delivery_summary_pending`，操作與部署驗收見
[Freshness 摘要維運](full_market.md#freshness-的持久化完整度摘要)。

### 讀取成本

輪詢讀取的 SQL 條數固定，不隨 scheduler、feed、天數或成員數成長，由 query budget 測試把關：

| 端點                                                  | SQL 條數（含認證） |
| ----------------------------------------------------- | ------------------ |
| `market-freshness`                                    | 18                 |
| `schedulers`                                          | 11                 |
| `queue/health`                                        | 10                 |
| `completeness`（完整性矩陣）                          | 14 以內            |
| `historical-backfills`（一頁，`include_items=false`） | 6 以內             |

規則見 `backend/AGENTS.md`「Admin 讀取的查詢預算」。

- **admission 與 eligibility**：同一請求內只載入一次，所有 scheduler 共用。
- **各 feed 的應有日期、計畫摘要與未關閉告警**：全部 feed 一起查詢。
- **計畫列表與矩陣**：只讀已存的計畫摘要與分區計數，不重新分類。計數未同步時標示 `counts_synced=false`，
  不在讀取時重算。
- **明細按需載入**：計畫缺口（`/{plan_id}/summary`）是唯一會即時分類成員的讀取，只在展開時載入，且支援依狀態
  篩選與分頁。回補列表不帶證據與日曆快照，單一請求的 items 另有分頁 API。
- **`queue/health` 的 `counts`**：只統計 queued、retrying、processing、failed，不再統計已完成的 job。
- **outbox 與重試耗盡的計數**：outbox 只計算 pending／publishing；重試耗盡的 run 走部分索引
  `idx_run_retry_exhausted`。

## 前端維護契約

- 側邊欄依路徑與交付功能的 `tab` 標示目前頁面，不將 profile、篩選或分頁等查詢參數納入選取比對；
  營運概況只精確匹配 `/operations`，進入其他營運子頁時不會同時選取概況。
- `OperationsRefreshProvider` 管理可見查詢的 exact keys；資料元件透過
  `useRegisterOperationsQuery(key, enabled)` 註冊，隱藏分頁同時停用查詢及註冊。
  可見性註冊只限制頁首刷新；認證監看涵蓋所有 operations／calendar／admin 查詢，
  已停用或取消註冊的請求晚到認證失效仍立即清除受保護內容，公開及其他查詢不觸發此處理。
  頁首刷新使用 `cancelRefetch: false`，與既有 in-flight 請求合併。直接操作的 catch 必須透過
  `useOperationsRefresh().reportError(error)` 回報認證錯誤；mutation 由共用 MutationCache 監看。
  Server Functions 使用 `withDashboardAuthentication` 清除 upstream 拒絕的 cookie，避免登入守衛反向導回。
- `liveQueryOptions` 統一定時更新與可見性策略；其餘查詢維持手動更新。
- 資料集名稱從 [Backend 詞彙表生成](../architecture/provider_metadata.md#生成與檢查)。選取值與提示以
  `datasetLabel` 顯示中文名（例如「美股日K（FMP）」）。下拉選項與表格以 `DatasetLabel` 在名稱下方顯示代碼，
  明細加上 `copyable` 供複製。未知代碼只顯示一次。資產類別沿用 `中文名(key)`（例如 `指數(index)`）。
  篩選值、URL、API 請求與 CSV 匯出仍使用原 key。
- `QueryStatus` 使用固定高度呈現首次載入、背景更新、錯誤及最後成功時間；
  `hasData` 根據是否有成功 response，不能以資料列數判斷。
- 表格初次載入使用共用欄位骨架；已有外部 QueryStatus 時傳入 `refreshingState={null}`，避免重複提示。
  `errorState={null}` 可將錯誤公告交給外部狀態列。表格使用穩定業務 ID，不因輪詢重設展開或頁碼。
- 概況保留聚合查詢，以具名來源保存各自的錯誤及成功時間；交付功能與供應商佇列各自查詢，不因任一分頁失敗
  而覆蓋其他分頁的有效結果。未顯示的回補編輯器保留本地草稿但停止查詢。
- 新增非同步頁面時，同步測試空集合重整失敗、快取隔離、隱藏查詢及錯誤恢復。

測試方式見 [testing.md](testing.md)；全市場交付判定與操作邊界見 [full_market.md](full_market.md)。

Overview、freshness、schedulers、plans、alerts 的 Admin API 請求固定帶 `execution_profile=full_market`。
排程控制和營運概況共用 overview 查詢。批次控制顯示「N 已啟用 · M 抓取中」，可展開部署檢查及被略過的原因。
Revision、cycle 原始時間、poll 間隔、凍結範圍、feed readiness 與環境收在「技術詳細資料」。
本次凍結範圍、Feed 就緒狀態、已啟用範圍與尚未納入抓取範圍都可直接複製資料集代碼。
尚未納入抓取範圍的 feed
若有 blocker，顯示實際原因；沒有 blocker 則顯示「尚未啟用」，不視為日曆缺漏或資料缺漏。
啟停成功後，排程列先套用 scheduler 回應，再重新取得 freshness；freshness 的 activation 只對其計算時的
revision 有效，因此重新取得前不會把「已要求執行但尚未啟用」判為設定錯誤。重新取得後若同一
revision 仍未啟用，才顯示設定錯誤。

FactSet 的排程明細、批次啟動跳過提示與確認視窗把 `full_market_baseline_missing` 顯示為
「尚無已發布的 FactSet HKEX baseline」；操作順序見 [FactSet 港股環境啟用](factset_hk.md#環境啟用)。
其他供應商使用一般 baseline 訊息。

### 有效日曆與依設定略過

日曆管理同時顯示可編輯修訂與「抓取使用的日曆」來源；published revision 優先，未設定日期標示
依市場`weekend_days`顯示預設日期（內建市場預設週六日休市）且 revision 為空，draft 不影響抓取。日曆 API 查詢不寫入或自動發布。
資料完整性矩陣把「依設定略過」與休市日顯示為休市格（·），不混入 expected、missing、blocked 或 no_data。
人工回補的 skipped_calendar 顯示「依設定略過」，不算成功 Source run。

「供應商佇列」頁（`/dashboard/operations/provider-work`）顯示跨每日抓取／historical／maintenance／rerun 的 provider owner、
FIFO 位置、等待原因、round、not_before、started_at 與 heartbeat。依供應商分頁，各頁標示工作數並只列出該供應商的工作，
保留原 FIFO 順序；固定分頁來自生成 catalog 的 Source providers（`SOURCE_PROVIDERS`，目前八個現役供應商），
即使 API 沒有回傳該供應商的未結算工作，仍顯示 `(0)` 與空清單提示。預設選取 `twelve_data`。
API 回傳的其他供應商仍可動態補入；同一清單也供 Source 憑證表單使用（各供應商的 dataset 來自
`SOURCE_PROVIDER_DATASETS`，例如 FactSet 僅對應 `hk_equity_eod`）。
定期或手動更新保留目前選取的供應商。
資料來自唯讀 Admin `/provider-work`，不包含 lease token；
初次回應前顯示 loading，使用既有 operations query refresh 註冊與 session query scope。

每列另顯示最近已結算批次成員數與耗時、完成／待處理／人工處理數，以及最近實際失敗原因（整月回補按時讓出執行線不算失敗）；有每日抓取窗口時
另顯示下次開窗時間（現役供應商都沒有 provider-wide 每日窗口）；historical 延後重試另附延後原因、供應商錯誤類別與 HTTP status
（見 [Full market](full_market.md) 的診斷段落）。`第 N 次執行` 是 provider work 的 queue attempt 序號（FIFO 輪替），停止／恢復、Source 錯誤或批次讓出
都會開始新的一次；它不是成員失敗重試，也不是 no-data 重試輪數（後者含首輪最多 5 輪，記在 Fetcher）。
「每日抓取窗口外」與「等待共用帳號配額或冷卻」是等待狀態。
批次統計是 Fetcher checkpoint 的執行證據，最終資料完整性以交付計畫 canonical evidence 為準。
「最早可執行」是目前這一次執行的 `not_before`：第 1 次是建立工作時算出的資料可取得時間（交易日收盤與 catalog 排定時間取較晚者，
每日抓取另取 Fetcher 要求的時間），之後每次是該輪的重試時間。它只是可領取的下限，實際何時執行由 FIFO 決定，
所以歷史回補的最早可執行常是數週前的收盤時間。已領取的這一次另顯示「開始執行」（`started_at`），排隊中的沒有這一行。
最早可執行、開始執行、下次開窗與心跳都以瀏覽器所在時區顯示到秒，並附時區名稱（例如 `2026/12/03 06:30:00 [GMT+8]`），
心跳另附相對時間；API 原值保留在 `<time dateTime>`。
這些時間只在瀏覽器取得資料後渲染，不經 SSR，所以不會因伺服器時區不同而不一致。

### 市場排程顯示

營運概況依 market 分組，排程控制依 scheduler key 排序，使用 Backend 發布的逐 feed 時間與時區；FinLab equity／ETF
維持同一 control。Slot 不再顯示或參與分組，API 舊欄位維持相容。
缺少已發布排程時顯示「尚無發布排程」，不把舊 card-level 時間當作替代設定。
新 Source credential 的 provider／dataset 選項來自生成 catalog；退役 provider（Shioaji）的 credential
仍可讀取歷史紀錄，但不提供新的建立選項。
