# FinDB API 使用指南

> 精確request/response model以部署版本的`/docs`、`/openapi.json`與Source contract
> endpoint為準。本文件只維護穩定的使用規則。

## API families與認證

```text
/api/v1/source   Contract ingest、delivery status與scheduler control
/api/v1/serve    Canonical唯讀查詢
/api/v1/admin    營運、credential、修正與治理
/health          Process liveness
```

Machine API使用：

```http
X-API-Key: <key>
```

Dashboard human session使用：

```http
Authorization: Bearer <admin-session>
```

| API | 認證與權限 |
| --- | --- |
| Source | 必須使用DB-backed Source client key，受`source_name`、datasets與rate limit限制 |
| Serve | 由`SERVE_REQUIRE_AUTH`控制；有帶 key 時一律驗證並套用該 key 的限制；即使開放仍保持唯讀 |
| Admin | 永遠需要具名session、DB-backed machine key或break-glass recovery key |

Rate limit 與 security event 依 client IP 分桶。Admin 登入有兩層限制，window 都是
`ADMIN_LOGIN_RATE_LIMIT_WINDOW`（預設 300 秒）：

- 「client IP + username」：`ADMIN_LOGIN_RATE_LIMIT_REQUESTS`，預設 5 次。
- 同一個 client IP 的所有 username 合計：`ADMIN_LOGIN_IP_RATE_LIMIT_REQUESTS`，預設 20 次。
  只換 username 也無法無限嘗試，或無限建立新的桶。

`POST /api/v1/admin/auth/change-password` 以 session 計算舊密碼錯誤次數。同一個 session 累計
`ADMIN_PASSWORD_CHANGE_MAX_FAILURES`（預設 5）次後，該 session 會被撤銷並回 401，必須重新登入；
同一使用者的其他 session 各自計算。每次錯誤都會寫入 `change_password_failed` admin audit
（`resource_type=admin_session`），次數由 audit 計算，所以各 worker 共用、restart 也不會歸零。
撤銷時另寫 `admin_session_revoked` security event，不記錄輸入的密碼。

Security event 的 log 是單行，欄位直接寫在訊息中，不依賴 log formatter：

- `API credential rejected credential_kind=... endpoint='...' client_ip='...'`
- `Admin session revoked reason=... session_id=... endpoint='...' client_ip='...'`

來自請求的 `endpoint` 與 `client_ip` 以引號輸出並跳脫控制字元，偽造的換行不能產生假的 log 行。
任何 log 都不包含輸入的 key 或密碼。

Source、Serve 與登入的限流狀態都存在各 process 的記憶體中，restart 後重置。每個 limiter 只保留
window 內的時間戳；過期的身分會定期清掉，追蹤數量超過 `RATE_LIMIT_MAX_TRACKED_KEYS`
（預設 10,000）時，最久未使用的身分會先被淘汰。所以一次性的訪客 IP 或輪換的 username
不會讓記憶體無限成長。代價是：來自大量不同 IP 的請求擠滿容量時，被淘汰身分的計數會重新開始。

Client IP 的信任邊界如下：

- 只有 nginx 對外開 port。nginx 對 `/api/v1/*` 與 `/dashboard/` 一律以 Cloudflare 驗證後的
  `$remote_addr` 覆寫 `X-Real-IP`／`X-Forwarded-For`，瀏覽器自帶的值不會原樣傳入。
- Dashboard 以 server-side fetch 直連 ingest，登入時只轉送 nginx 寫入的 `X-Real-IP`
  （必須是單一 IP literal），作為 `X-Forwarded-For`。
- Backend 只在 `SOURCE_TRUST_PROXY_HEADERS=true` 時採用 `X-Forwarded-For` 的第一個值。
  部署環境必須設為 `true`；否則所有經 nginx 與 Dashboard 的請求都會合併成 proxy container 的 IP，
  任何人對某個 username 失敗 5 次，就會讓所有人在 window 內無法登入該帳號。
- ingest 不對外開 port；直連 ingest 不在這個信任邊界內。

每個 provider/client 使用獨立 Source key；共用 Fetcher runtime 從 Source 取得有效執行政策，
不再注入 calendar Serve key。`ADMIN_BREAK_GLASS_API_KEY` 只供 bootstrap 與緊急復原。

## Daily 排程設定發布

```http
GET /api/v1/source/execution-config?execution_profile=full_market&schema_version=1
X-API-Key: <source-client-key>
```

`execution_profile` 必填且只接受 `full_market`（已退役的 `pilot` 回 422），`schema_version` 預設 1。
Provider 與 feeds 依 credential 的非空合法 scope 決定，不接受 provider／environment override。
回應為完整快照，含環境、profile、schema version、schedule digest、逐 feed 當地觸發時間與時區，
另列 completion deadline、bounded monitor 及發布重試窗口（由期限推算，為排程後 5.5 小時）；`Cache-Control: no-store`。
沒有／無效 credential 回 401／403，無效 scope 回 403，不支援的查詢參數回 422。
此 API 不授予抓取權限，不改 controls、first dates、plans 或 historical lease。
設定欄位、digest 與 Admin 逐 feed 投影見 [provider metadata](../architecture/provider_metadata.md#backend-排程發布)。

## Canonical ingest

```http
POST /api/v1/source/ingest
Content-Type: application/json
X-API-Key: <source-client-key>
```

最小範例：

```json
{
  "dataset_key": "tw_equity_eod",
  "schema_id": "market_eod",
  "schema_version": 1,
  "source": "finlab",
  "request_key": "finlab_tw_equity_eod_20260724_01",
  "idempotency_key": "finlab_tw_equity_eod_20260724",
  "fetched_at": "2026-07-24T08:00:00Z",
  "payload": {
    "batch": {
      "data_date": "2026-07-24",
      "delivery_mode": "full_snapshot",
      "declared_record_count": 1
    },
    "data": [{"symbol": "2330", "trade_date": "2026-07-24", "close": "1140.00"}]
  }
}
```

成功回`202`及`attempt_id`、`run_id`、schema version與初始status。`202`只代表durable
accept，不代表canonical完成；producer必須保存兩個ID並等待run進入terminal state。

完整contract見[Versioned Ingress Contract](../architecture/ingress_contracts.md)，或讀取：

```http
GET /api/v1/source/contracts/{schema_id}/versions/{schema_version}
```

## Delivery status、重試與rerun

```http
GET  /api/v1/source/attempts/{attempt_id}
GET  /api/v1/source/runs/{run_id}
POST /api/v1/source/runs/{run_id}/rerun
GET  /api/v1/source/datasets
```

- Attempt記錄通過auth／rate-limit gate的呼叫，包括contract rejection。
- Run代表已durable accept並排入normalization的工作。
- `GET /api/v1/source/runs/{run_id}` 回傳的 `precedence_rejected` 預設為 false。單列工作已完成、成功與失敗數均為 0 且有來源優先權拒寫警示時為 true。該次 run 未寫入行情。
- Rerun從仍保存的raw建立新run，不修改原run，也不算新的delivery arrival。
- 已認證 Admin 可使用 `POST /api/v1/admin/runs/{run_id}/rerun` 或既有
  `POST /api/v1/admin/runs/bulk-rerun`，每個新 run 保留原 raw 與 lineage，並原子記錄具名 audit。
  啟用 provider work 時先排入同 provider FIFO，取得自己的 fence 後才建立 normalization job；
  不會重設既有 failed run 或改寫舊 receipt。
- 冪等範圍是已認證`source_client_id + dataset_key + idempotency_key`。
- 同一範圍內的canonical payload、source及schema/version皆相同時回既有run；任一項不同
  時回`409 IDEMPOTENCY_PAYLOAD_MISMATCH`。
- Credential綁定的source與request不符時，會先回`403 SOURCE_IDENTITY_MISMATCH`。
- `request_key`、`fetched_at`與`delivery` metadata不參與內容衝突比對。
- Raw retention清除對應payload後不再保證key可去重；Source key輪替產生的新client identity
  也屬新的冪等範圍。
- Timeout、429、502、503、504重試時沿用相同key並遵守`Retry-After`。

不要只看HTTP `202`判斷資料完成，也不要因client timeout自行生成新key。

## Scheduler與calendar

Fetcher以provider-scoped Source key輪詢並回報heartbeat：

```http
POST /api/v1/source/scheduler-controls/{scheduler_key}/poll
```

回應包含provider、dataset mapping、slot、本地時間、timezone、desired state與revision。
Scope或reviewed workload不一致時consumer必須fail closed。

每次 acquisition 的最後授權使用 protected 唯讀 probes；poll／heartbeat 的 cached desired state
不能替代最後檢查：

```http
GET  /api/v1/source/scheduler-controls/{scheduler_key}/authorization
GET  /api/v1/source/scheduler-controls/{scheduler_key}/deployment-readiness
GET  /api/v1/source/full-market/authorization?consumer=full_market
GET  /api/v1/source/full-market/authorization?consumer=maintenance
POST /api/v1/source/historical-backfills/{item_id}/authorization
Content-Type: application/json

{"lease_token":"<current-item-lease-token>"}
```

Scheduler probe 綁定精確 scheduler key、provider 與完整 dataset scope；Full probe 另遵守 running
admission、每日窗口與帳號配額，maintenance 只依 Source credential 綁定的 scopes。`consumer` 只接受
`full_market`／`maintenance`，`pilot` 回 422。
Scheduler／historical 的當次 acquisition probe 必須使用 DB-backed credential 的明確非空 dataset
清單；SQL NULL、空清單、非清單、非字串成員、重複或跨 provider dataset 一律拒絕。
每次認證重新讀取 DB scope，scheduler probe 也重新載入 scheduler associations，不能沿用先前允許的清單。
Historical probe 綁定 request／item／provider／dataset、current lease token、expiry 與 cancellation；
不續租、不更改 request／item/control、heartbeat、revision 或 audit。Scope 不符拒絕，item 不存在或
不可見回 404；已取消、lease 過期或 token 已改的可見 item 回 `acquisition_allowed=false`。

成功回應包含 `acquisition_allowed`、`provider`、UTC `checked_at`、`max_age_seconds=5`；
Scheduler probe 包含 `scheduler_key`／`dataset_keys`，historical 包含 `item_id`／`request_id`／`dataset_key`
及允許時的 `lease_expires_at`。回應 header `X-FinDB-Acquisition-Checked-At` 與 body timestamp 相符，
並使用 `Cache-Control: no-store`。Fetcher 要求 server check／RTT 小於 5 秒、header receipt 起
最多 50ms 開始 provider invocation，且不能越過 current minute 或 lease expiry；過期須重新授權。
此 freshness contract 不保證遠端 stop 與 provider invocation 原子執行。

Full 每日工作在成員之間重用 5 秒內回報可抓取的結果，只有實際派送 provider 請求前一律重新詢問；停止最慢
5 秒後對不需要 provider 請求的成員步驟生效，見
[provider work](../architecture/provider_work.md)。`consumer=full_market` 的回應只計算一次 admission
投影，內容不變。

Provider work 的 `/prepared` 可帶 `identities_only=true`，回 `{"retained": {"member_keys": [...],
"job_keys": [...]}}`（保留內容可用來查詢的身分，不含 body）；`/prepare` 成功時回應多帶
`canonical_members`（該 body 交付的成員）。

Admin `GET /api/v1/admin/schedulers` 與 Owner `PATCH /api/v1/admin/schedulers/{scheduler_key}`
回應另包含 `start_allowed: boolean` 與 `start_blockers: string[]`。全市場啟動會在同一
transaction 鎖定 registry／control 並重新驗證資格；資格不符回 `409`，detail 為
`{"code":"scheduler_start_blocked","start_blockers":["full_market_no_enabled_datasets"]}`
（原因依未完成條件而異），不變更 desired state、revision 或 audit。既有 revision conflict
仍回 `409`；停止永遠保留既有 Owner 權限／revision 檢查，但不要求啟動資格。
Admin 回應也包含 `acquisition_allowed`／`acquisition_blockers`、`expected_cycle_interval_seconds`
（Dashboard 判讀心跳與 cycle 的 poll 間隔）及 `running_since`（目前 running revision 的
admission 時間，停止時為 `null`）；Source scheduler poll 回應形狀不變。

獨立查詢有效年度日曆：

```http
GET /api/v1/serve/calendar/years/{market}/{year}
```

已發布日期優先，缺少的日期依市場`weekend_days`補足；尚未建立market row的內建市場使用
週一至週五開市、週六日休市。回應逐日標示
`calendar_source` 與可空的 `calendar_revision`，預設資料不會寫入 DB 或發布。
Dashboard calendar preview、draft、publish 與 rollback 由 Admin API 處理；只有 Owner 可
publish／rollback，draft 不影響抓取。Source 依 Backend 各 provider 的 `*_SKIP_NON_TRADING_DAYS` 開關
決定新工作是否略過非交易日；各 provider 預設皆略過。

`GET /api/v1/admin/market-freshness` 保留既有 freshness／heartbeat 欄位，另回傳
`monitor_kind`（`bounded`／`full_market`）、`activation_state`（bounded 為 null；
全市場為 `not_activated`／`activated`／`deactivated`）、`active_dataset_keys`、
`pending_feeds[{dataset_key, blockers}]`、`markets`（control 涵蓋的所有市場，排序後的清單；`market` 仍是第一條
feed 的市場）、`slot_ids`（control 底下各 feed 的 slot，排序後的清單；`slot_id` 仍是 control 自己的 slot）。
`slot_id` 篩選依 `slot_ids`，一個 control 可出現在多個 slot，回傳的 `slot_id` 不一定等於篩選值。
`include_feeds=false` 仍保留待啟用前提。
`overdue` 表示 enabled 範圍內有 feed 已過完成期限仍未 fresh；Feed 明細各有自己的 `overdue`。
`status=partial` 也涵蓋 daily 仍在交付、尚未到期限的情況，CloudWatch freshness 告警只看 `overdue`。
FMP 美股個股到期仍有缺口且等待 Twelve Data 補缺時，Admin 顯示 `pending_complement`。
此時該 feed 的 `overdue=false`，不計入 `late_feed_count`，其他 feed 仍各自判定。完整性矩陣、freshness feed、
計畫列表與單日摘要以 `complement_at` 回傳預定補缺時間（美股交易日次日台北 18:00），其餘狀態為 null。
Serve 的市場摘要沿用 `partial` 表示待補缺。
Feed 明細新增 `runtime_eligible` 與 `activation_blockers`；全市場 aggregate freshness、
coverage 與 feed counts 只計入 enabled 範圍，歷史 fetched／completed 與 Feed 明細仍可查詢。
`configuration_status=ready` 不代表已啟用、已部署或通過 full-market acceptance。

## Serve API

Serve只讀canonical tables，且只公開active registry可解析的EOD／minute／futures scopes。現行路由為：

- `GET /serve/datasets`：provider-free active catalog與coverage；每筆附 `operation_id`（查這份資料要用的
  operation，如 `list_eod`）與 `volume_unit`（`share`、`lot`、`contract` 或 `provider_defined`）。舊版分 K
  只能用 `GET /serve/minute` 查歷史，不列在這份清單。
- `GET /serve/instruments`、`GET /serve/instruments/{instrument_id}`：商品、facets與分離的
  `coverage`：`eod`、`minute`（舊版分 K）、`futures`、`intraday_bars`、`intraday_ticks`、`exchange_quotes`
  （港交所官方行情）與 `institutional_flows`（三大法人個股表，依 `instrument_id` 對應），沒有資料時為 null。
  公司改代號時新舊代號是兩個商品，資料各自留在原本的商品下，不會合併；有改代號紀錄時，商品附
  `renamed_from`（改用本代號之前的商品）或 `renamed_to`（本代號改名後的商品），各含 `instrument_id`、`symbol`
  與 `effective_date`（新代號的第一個交易日），要完整序列時以生效日為界分別查兩個商品。例如 `US:UUU` 的
  `renamed_to` 是 2026-10-20 起的 `US:DCM`。同樣的欄位也出現在 `resolve` 的 `matches`。有 `q` 且沒指定 `sort_by` 時依相關度排序：
  代號完全相符、代號開頭相符、名稱開頭相符、代號包含、其他（名稱包含），同級內代號短的在前（`2330` 排在
  `23301` 前）。`q` 只在等於完整 `instrument_id` 時比對 id，不比對 UUID 的部分字串。
  清單的 `page_size` 預設 50，最多 1,000 筆，仍受個別 key 限制。Lookup 匯出 CSV 先讀第 1 頁，
  其後最多同時讀 2 頁並依頁碼合併。若 key 上限較小，依 `PAGE_SIZE_EXCEEDS_KEY_LIMIT` 回傳的
  `details.limit` 從第 1 頁重查。一般畫面維持 25、50 或 100 筆。
- `GET /serve/instruments/resolve?symbols=TW:2330,US:AAPL,HK:700`：以「市場:代號」精確查商品，最多 50 個；
  沒寫市場的值用 `market` 參數。代號不分大小寫，港股純數字代號補成 5 位（`700` → `00700`）。
  每個輸入各回一筆 `status`：`resolved`、`ambiguous`（同代號有多種資產類別，從 `matches` 選）、
  `not_found`、`not_available`（商品存在但不在 active 資料域），查不到不會讓整個請求失敗。
- `GET /serve/eod`：二擇一指定 `instruments`（最多 50 個，每個是 UUID 或 `MARKET:SYMBOL`，可跨市場，
  代號比照 resolve 的正規化）或 `market`（整個市場）。同一個 `MARKET:SYMBOL` 對到多種資產類別時回 422
  `AMBIGUOUS_INSTRUMENT`，`details.matches` 列出候選 id；查不到回 404，`details.inputs` 列出是哪幾個。
  `order=desc`（預設，最新優先）或 `asc`；cursor 綁定 `instruments`／`market`、日期與 `order`。
  回應的 `units` 說明價格未還原、日期是交易所當地日期，以及各資產類別的成交量單位（股票與 ETF 是股，
  指數是 provider 自己的數字）。每列的 `currency` 是商品的報價幣別；`source` 是整列的來源，
  `field_sources` 列出值不是 `source` 提供的欄位，例如港股以 HKEX 官方值覆寫後為
  `{"close": "hkex", "volume": "hkex", ...}`、Admin 修正後為 `{"close": "manual"}`；所有欄位都是
  `source` 自己的值時為 null。
  `flags` 是這根日線尚未解除的品質標記（目前只有美股個股），沒有時為 null：`split_unverified` 表示這天
  之後有分割生效，而存的值是在分割後才抓、且不是 FMP 的未調整值，可能已依該分割調整；`price_jump` 表示收盤
  相對前一根變動達 1.8 倍以上卻沒有分割可以解釋。美股個股日線一律存交易當時的價格，照 FMP（或補缺的
  Twelve Data）提供的值保留，之後不再有此狀況的寫入會解除標記；分割與股息請以 `/corporate-actions` 查詢（#606）。
  指數 `US:^NYA`、`US:^RUT`、`US:^RUA`、`US:^RLG`、`US:^RLV`、`US:^SPXEW`、`US:^PSE`、`US:^XAX` 只有 `close`
  可信：它們沒有可靠的官方開盤價，開高低是資料商的補值，每列都有 DQ 警告 `INDEX_OHL_UNRELIABLE`。
  台股指數 `TW:^TWII`、`TW:^TWOII` 的 `volume`（股）、`turnover`（元）與 `total_ticks`（筆數）是交易所整個市場
  的合計，不是成分股合計：`^TWII` 是全部上市證券（含鉅額交易），`^TWOII` 是全部上櫃有價證券（含權證、ETF 與
  鉅額交易），兩者範圍不同。`^TWOII` 2009-01-05 以前沒有這三欄（#928）。
- `GET /serve/eod/latest?instruments=TW:2330,US:AAPL`：每檔在 `as_of_date`（預設最新）當天或之前的最後一根
  日 K，附前一根的日期與收盤、`change` 與 `change_percent`（小數 4 位）。`missing_sessions` 是兩根之間
  該市場交易日曆上的開市日數；不是 0（缺資料或停牌）時 `change` 與 `change_percent` 為 null，避免把跨多日的
  差距當成當天漲跌；`previous_close` 仍照常回傳。答不出的輸入列在 `missing`，
  原因是 `not_found`、`ambiguous`（附 `matches`）、`not_available` 或 `no_data`，不會讓整個請求失敗。
- `GET /serve/eod/bias-ratios?instruments=TW:2330,TW:^TWII`：乖離率，(收盤 − N 日簡單平均) ÷ 平均 × 100，
  每次查詢依 canonical 收盤價即時計算，不另存。
  - 範圍：只提供 TW 股票、ETF 與指數，其他市場回 422 `DATASET_NOT_AVAILABLE`；`instruments` 最多 50 個。
  - 均線：`windows` 只能從 5、10、20、60、120、240 根日 K 中選，預設六個都算。
  - 價格：使用原始收盤價（`price_basis=unadjusted_close`），窗口跨除權息日時均線會混入不同價位。
  - 日期：
    - 不給日期時，每檔只回最新一根；只給 `end_date` 時，回當天或之前的最後一根。
    - 給 `start_date` 時，回到 `end_date`（預設 `start_date` 後 365 天）為止的每一根，最多 366 天。
    - 窗口可以往回取到範圍之前的日 K。
  - 數值：`sma` 與 `bias_percent` 都四捨五入到小數 4 位，`bias_percent` 由未進位的平均算出。
  - 值為 null 時，`reason` 說明原因：
    - `insufficient_history`：不足 N 根；
    - `missing_sessions`：窗口內有開市日沒有日 K，例如缺資料或停牌，`missing_sessions` 是缺的天數；
    - `missing_close`：窗口內有收盤價為空的日 K；
    - `calendar_unavailable`：讀不到交易日曆。
  - 排序與分頁比照 `/serve/eod`。
- `GET /serve/institutional-flows`：TWSE 與 TPEx 公布的三大法人個股買賣超股數，含權證，只供內部使用。
  - 查詢方式：
    - `instruments`：最多 50 個 TW 股票或 ETF；
    - `symbols`：最多 50 個掛牌代號，可查 FinDB 沒有 instrument 的代號，例如權證；
    - 只給 `trade_date`：回當天整張表。
  - `instruments`、`symbols` 都可以搭配 `start_date`／`end_date` 或 `trade_date`。
  - `board` 可篩選 `TWSE`／`TPEX`。
  - 排序：預設依交易日、板別、代號排序。只給 `trade_date` 時，可用 `sort` 依某個買賣超（`total_net`、
    `foreign_ex_dealer_net`、`investment_trust_net`、`dealer_total_net`）排名。
  - 每列的各類別是 `{buy, sell, net}`：
    - TWSE 沒有印外資合計，`foreign_total` 的三個值都是 null；
    - TWSE 的自營商合計只印買賣超。
  - `total_net` 是交易所自己的合計，不含外資自營商（已計入自營商）。
- `GET /serve/institutional-flows/rankings`：單一交易日的三大法人買超或賣超排行（股數），只供內部使用。
  - `trade_date` 必填；該日沒有任何板別的表時（休市或尚未公布）回 404 `FLOWS_NOT_PUBLISHED`。
  - `side`：`buy`（預設）依買超由多到少、`sell` 依賣超由多到少；沒有買超（或賣超）的證券不列入。
  - `investor`：排名依據，`total`（預設，交易所公布的 `total_net`）、`foreign`（`foreign_ex_dealer_net`）、
    `investment_trust`、`dealer`（`dealer_total_net`）。
  - 和交易所自己的排行（TWSE T86 `ALLBUT0999`、TPEx `EW`）一樣，排名權證以外的所有證券，包括 FinDB 沒有
    標的的特別股、ETN、TDR 與受益證券（這些列的 `instrument` 為 null）；權證不列入排行，要看權證請用
    `/serve/institutional-flows`。權證以代號判斷：`03`～`08` 或 `7` 開頭的 6 碼，最後一碼可以是字母。
  - 未指定 `board` 時上市與上櫃一起排名；同值時依板別、代號排序。
  - 頁碼分頁：`page_size` 為每頁檔數（預設 10，最多 100），`page` 往下翻；每列附跨頁連續的 `rank`
    與排名依據的 `net`，`pagination` 附總數與總頁數。
- `GET /serve/institutional-flows/summary`：三大法人市場彙總金額（TWD），每個板別、每天一列。
  - TWSE 沒印的外資合計與自營商合計，由 FinDB 從組成相加，並標 `reported: false`。
- `GET /serve/corporate-actions`：FMP 行事曆列出的美股個股分割、合併與現金股息，需要 `us_corporate_action` 為 active。
  - 查詢方式：`instruments`（最多 50 檔美股個股），或 `start_date` 與 `end_date`（除權息日，紐約日期）取得
    期間內所有事件；兩者同時給時限定這些標的在該期間的事件。`end_date` 可以是未來的日期。
  - `action_type` 篩選 `split`、`cash_dividend` 或 `special_cash_dividend`；同一檔同一天每種類型最多一筆。
  - `action_subtype` 篩選分割的細分，例如 `reverse_split` 只取合併、`forward_split` 只取分割；股息沒有細分，給任何值都只回傳分割。
  - 分割以 `split_numerator`／`split_denominator` 表示（一拆十為 10／1，二十併一為 1／20），`ratio` 是兩者相除；
    細分（`forward_split`、`reverse_split`、`stock_dividend` 等）在 `action_subtype`，來源可能修改。
  - `cash_amount` 是公告當時的每股金額，沒有依之後的分割調整；`/serve/eod` 的價格也沒有依這些事件調整。
  - 未來的事件仍可能修改（`asof_ts` 是目前數值的抓取時間，`first_seen_at` 是第一次收到的時間）。從行事曆消失的
    事件不刪除，只有 `include_withdrawn=true` 才回傳，並附 `withdrawn_at`。
  - 依除權息日（`order`，預設新到舊）、代號、類型排序，cursor 分頁（預設 100、最多 1,000 列）。
- 恒生指數公司（HSIL）的指數參考資料，只供內部使用；需要 `hk_index_constituents`（變動歷史需要
  `hk_index_changes`）為 active，否則回 `DATASET_NOT_AVAILABLE`：
  - `GET /serve/indexes`：HSI 與 4 個分類指數、HSCI 與 12 個 HSICS 行業指數的代碼、中英文名、父指數、行業、
    最早的變動日（`history_start`）、第一份與最新一份成分股報告日，以及目前檔數。
  - `GET /serve/indexes/{code}/constituents?as_of=`：某日的成分股、加入日（`member_since`，null 表示早於
    HSIL 最早的變動紀錄）、FinDB instrument（對得到時），以及 `as_of` 當天或之前最新一份報告的權重與收市價
    （`weights_date`）。
    - 第一份報告之後的名單與報告一致；之前由已公布的變動回推，標 `derived: true`，臨時櫃台不在變動檔內，
      可能與當時的實際名單略有差異。
    - `as_of` 省略時是香港當天；早於 `history_start` 回 `DATE_BEFORE_HISTORY`。
  - `GET /serve/indexes/{code}/changes`：HSIL 變動檔列出的已生效加入與刪除，新到舊，含當日變動後檔數；
    `start_date`／`end_date` 篩選，cursor 分頁（預設 200、最多 2,500 列）。
  - `GET /serve/classifications/hsics?as_of=&industry=&symbols=`：HSCI 成分股在某日的 HSICS 行業（12 類），
    由所屬的 HSCI 行業指數推得；只有 HSCI 成分股有分類。`symbols` 最多 50 個 HKEX 代號，前導 0 可省略。
- `GET /serve/minute`：單一`instrument_id`；明確日期需成對且最多五個曆年。省略日期時以
  最新canonical minute日期向前一個曆月，resolved range會固定在cursor內。
- `GET /serve/futures/eod`：實際到期合約與 `regular`／`after_hours` session，使用 opaque cursor；
  `product_code` 不分大小寫，`order` 同 `/eod`，回應的 `units` 說明成交量與未平倉都以口計；
  OHLC（包含 close）、volume、`settlement_price`／`open_interest` 缺漏時回傳 null；
  零成交但來源仍提供 settlement／OI 的紀錄可查詢，明確的 0 保留，不補造價格或 continuous series。
- `GET /serve/futures/contracts`：TAIFEX 各到期合約與 FinDB 有報價的第一個、最後一個交易日
  （`first_trade_date`／`last_trade_date`），依最後報價日新到舊。`active_on` 只列該交易日落在兩者之間的
  合約（例如找當天的近月合約），`contract_type` 由 `contract_month` 判斷（`monthly`、`weekly`、
  `friday_weekly`）。FinDB 不記錄到期日與最後結算日，回應沒有這兩個欄位；`last_trade_date` 只是最後一天有
  報價的日期，不等於到期日（2008-11 以前到期的契約，最後結算日是最後交易日的次一交易日）。
- `GET /serve/exchange-quotes?instruments=HK:700`：交易所官方每日報表的列，目前只有 HKEX 港股。含前收、
  官方收盤、最高、最低、收盤買賣價、`board`（`main`／`gem`）與 `trading_status`（`traded`／`no_trade`，
  停牌不在報表內所以沒有列），不含開盤價。官方收盤、最高、最低與成交量已覆寫進 `/eod`，這個端點用於前收、
  買賣價與交易狀態。參數與分頁同 `/eod` 的 `instruments`、日期、`order`、cursor；不屬於報表範圍的商品回
  `DATASET_NOT_AVAILABLE`。`/serve/datasets` 也列出這條 dataset（`data_kind=exchange_quotes`）。
- `GET /serve/intraday/bars`、`GET /serve/intraday/ticks`：盤中 1 分 K 與逐筆成交，見下方
  [盤中資料](#盤中資料)。
- `GET /serve/intraday/downloads`：研究用的 Parquet 下載清單，見 [盤中資料的大量下載](#盤中資料的大量下載)。
- `GET /serve/panels`、`GET /serve/panels/{table}`：每日面板表（融資融券、借券、外資持股、本益比等逐證券的每日統計），
  見下方 [每日面板表](#每日面板表)。
- `GET /serve/calendar`、`GET /serve/calendar/years/{market}/{year}`與
  `GET /serve/market-freshness`。

成功回應使用`{success, data}` typed envelope。Instrument list使用page pagination，EOD／minute
使用opaque cursor且不做total count。Catalog若遇到未知或矛盾的active registry config會fail closed，
不回傳provider、scheduler或credential資訊。

### Serve 錯誤格式

`/api/v1/serve/*` 的所有錯誤（含參數驗證、認證、限流與不存在的路徑）都是同一個格式，client 依 `code`
分類，不要解析 `message`：

```json
{"detail": {"code": "INVALID_PARAMETER", "message": "Invalid parameter: start_date",
            "details": {"errors": [{"location": "query", "param": "start_date", "reason": "..."}]}}}
```

`details` 只在有額外資訊時出現。Source 與 Admin 維持各自的格式。

| Status | `code` | 意義與處理 |
| --- | --- | --- |
| 400 | `PAGE_SIZE_EXCEEDS_KEY_LIMIT` | `page_size` 超過 key 的上限；`details.limit` 是上限，不會自動縮小 |
| 401 | `API_KEY_REQUIRED` | 需要 key 卻沒有帶 `X-API-Key` |
| 401 | `API_KEY_INVALID` | key 不存在、已撤銷、已過期，或不是 Serve key |
| 403 | `SCOPE_REQUIRED` | key 缺少 `details.scope`（`serve` 或 `intraday_download`） |
| 404 | `INSTRUMENT_NOT_FOUND`、`PANEL_TABLE_NOT_FOUND`、`NOT_FOUND` | 找不到商品或面板表；`NOT_FOUND` 是路徑不存在 |
| 422 | `INVALID_PARAMETER` | 參數格式或值不合法；`details.errors` 逐一列出參數與原因 |
| 422 | `QUERY_SCOPE_REQUIRED`、`INVALID_SYMBOLS`、`INVALID_DATE_RANGE`、`INVALID_CURSOR` | 查詢組合、代號、日期範圍或 cursor 不合法 |
| 422 | `AMBIGUOUS_INSTRUMENT` | `MARKET:SYMBOL` 對到多種資產類別；改用 `details.matches` 裡的 `instrument_id` |
| 422 | `DATASET_NOT_AVAILABLE` | 商品或市場存在，但不屬於 active 資料域 |
| 503 | `LOOKUP_TIMEOUT` | 資料庫取消耗時過長的查詢，請稍後重試。適用於資料集、標的清單、恆生指數清單與期貨合約清單。 |
| 429 | `RATE_LIMITED` | 超過 key 的限流；依 `Retry-After`（同 `details.retry_after_seconds`）重試；`details.bucket` 為 `serve` 或 `intraday` |
| 429 | `DOWNLOAD_QUOTA_EXCEEDED` | 下載清單的每日額度用完，`Retry-After` 為到下一個 UTC 日的秒數 |
| 503 | `SERVE_CONFIGURATION_INVALID`、`INTRADAY_READS_BUSY`、`INTRADAY_DATA_CHANGING`、`INTRADAY_STORAGE_UNAVAILABLE`、`PANEL_READS_BUSY`、`PANEL_DATA_CHANGING`、`PANEL_STORAGE_UNAVAILABLE` | 暫時無法服務，可稍後重試 |

只要請求帶了 key，即使 `SERVE_REQUIRE_AUTH=false` 也會驗證，並套用該 key 的 page-size 與限流；
無效的 key 一律回 401 `API_KEY_INVALID`。

### 給 agent 串接

其他產品的 LLM agent 以 function calling 呼叫 Serve 時，直接由部署環境的 `/openapi.json` 產生 tool。
Serve role 只掛 Serve 路由，所以該文件只含 Serve：

- 每個 operation 有固定的 `operationId`（如 `list_eod`、`list_instruments`），用來當 tool 名稱；路徑改了也不變。
- `summary` 與 `description` 寫明何時用、必填組合、日期語意、上限與分頁方式；
  每個參數與回應欄位都有說明（單位、幣別、時區、null 的意思）。
- 所有說明都是英文在前、繁體中文在後的雙語文字：`description` 的中文自成段落，接在全部英文段落之後；
  `summary` 是單行的 `English / 繁中`。只想給模型英文時，`description` 去掉含中文字的段落、
  `summary` 取最後一個 ` / ` 之前的部分即可。
- 錯誤回應都列出可能的 `code`，body 一律是 `ServeErrorResponse`。

建議的呼叫流程是 `list_datasets`（有哪些資料）→ `resolve_instruments`（已知市場與代號）或
`list_instruments`（搜尋）取得 `instrument_id` 與 `coverage` → 資料端點。只要最新收盤時直接用
`get_latest_eod`，它接受 `MARKET:SYMBOL`，一次呼叫就能回答「這幾檔最新收盤多少、漲跌多少」。由 OpenAPI 轉 tool 的作法與 LLM 供應商無關：

- tool 名稱用 `operationId`，說明用 `summary` 加 `description`。
- 參數用 query parameters 組成 JSON Schema object，`required` 照 OpenAPI。
- 執行時以 GET 帶 query 參數與 `X-API-Key`，key 留在呼叫端的後端，不放進 prompt。
- 錯誤把 `detail` 原樣回給模型，讓它依 `code` 修正參數。429 由呼叫端依回應 `Retry-After` header 指定的秒數等待。
- 有 `next_cursor` 的端點，建議在 tool 層限制最多讀幾頁，避免一次塞爆 context。

```json
{
  "name": "list_eod",
  "description": "Daily OHLCV bars. Daily bars for equities, ETFs and indices. Give exactly one scope: `instruments` ...",
  "input_schema": {
    "type": "object",
    "properties": {
      "instruments": {"type": "string", "description": "Comma-separated instruments, at most 50, each a FinDB UUID or `MARKET:SYMBOL`. Do not combine with `market`."},
      "start_date": {"type": "string", "format": "date", "description": "First exchange-local trade date to include (YYYY-MM-DD)."},
      "end_date": {"type": "string", "format": "date", "description": "Last exchange-local trade date to include (YYYY-MM-DD)."},
      "page_size": {"type": "integer", "minimum": 1, "maximum": 1000}
    }
  }
}
```

價格等 decimal 在 JSON 是字串（如 `"1300.00000000"`），日線成交量是股、盤中是張。
`backend/tests/test_serve_openapi.py` 會檢查每個 Serve operation、參數與回應欄位都有說明，新增端點沒寫說明會失敗；
`backend/tests/test_openapi_bilingual.py` 檢查整份 OpenAPI（含 Source 與 Admin）的說明都是英文在前、繁體中文在後。

Serve key的`page_size_limit`只套用於分頁路由，並以路由實際預設值檢查：instrument list為50，
EOD、minute、futures EOD與calendar為100，盤中 bars、ticks 與指數變動為200。未分頁的datasets、單筆instrument、published calendar year
與market freshness不套用page-size限制。

### Key 的限制與修改

每把 Serve key 有四個限制：`rate_limit_requests`／`rate_limit_window`（限流）、`page_size_limit`（1–5000）與
`intraday_download_daily_limit`（0–1,000,000,000）。建立 key 時的預設是每 60 秒 100 次、1000 與 5000；
production 現行的 key 統一為每 60 秒 1,000 次、`page_size_limit` 200、下載額度 1,000,000,000，
OpenAPI 的 Serve API tag 說明也寫明這組上限，改 production key 時要一併更新 `backend/app/main.py`。

`PATCH /api/v1/admin/api-keys/{key_id}`（operator 以上）修改既有 Serve key 的限制，只送要改的欄位；
key 明文不變，Serve 每次請求都從 DB 讀限制，所以立即生效。修改前後的值寫入 admin audit
（`action=update_limits`）；已撤銷的 key 回 409。限流計數存在各 process 的記憶體，production 的 serve
跑兩個 uvicorn worker，各自計數，所以同一把 key 實際可用量最多是設定值的兩倍。

### 盤中資料

FinLab 的台股與 ETF 1 分 K、逐筆成交存在 Canonical R2 的 Parquet 物件（見
[盤中資料的儲存](../architecture/intraday_storage.md)）。與 `/serve/minute`（Shioaji 時期的歷史，成交量以股計）
是不同的端點，不合併。

- **一次只查一檔**：必須指定 `instrument_id`，不提供跨標的查詢。
- **一律需要 Serve API key**，不受 `SERVE_REQUIRE_AUTH` 影響；`page_size` 仍受 key 的 `page_size_limit` 限制。
  Key 的 `page_size_limit` 最多可設 5000（逐筆單頁的上限）；production key 是 200，單頁超過 200 列要另外調高。
- **單位**：每個回應帶 `units`。成交量是**張**（與以股計的日 K 不同）、價格未還原、時間是 UTC，
  `trade_date` 是交易所當地日期（`market_timezone`）。每列附該日的 `source` 與 `source_fetched_at`。
- **順序**：依時間由舊到新；以 `pagination.next_cursor` 是否為 null 判斷是否還有資料。一頁可能少於
  `page_size`（一頁最多讀 40 個物件），仍要跟著 cursor 讀完。cursor 綁定查詢條件，條件不同時回 `INVALID_CURSOR`。

| | `/serve/intraday/bars` | `/serve/intraday/ticks` |
| --- | --- | --- |
| 參數 | `instrument_id`、`interval`（`1m`、`5m`、`15m`、`30m`、`60m`，預設 `1m`）、`start_date`／`end_date`（成對）、`cursor`、`page_size` | `instrument_id`、`trade_date`、可選的 `start_time`／`end_time`（交易所當地時間，含端點）、`cursor`、`page_size` |
| 範圍上限 | `1m`：31 個日曆日；其他刻度：366 個日曆日 | 一個交易日 |
| 省略日期 | 該標的最新一個有資料的交易日（`range.anchor = latest_available`） | 同左（`anchor = latest_available`） |
| `page_size` | 1–1000，預設 200 | 1–5000，預設 200 |
| 限流權重 | 每次 1 | 每 1,000 列 1（`page_size` 2,500 計 3） |

**彙總刻度**照 FinLab 的定義，由 1 分 K 在查詢時計算：以 09:00 起算，每個區間以結束時間標示，
跨過收盤的最後一個區間標為 13:33（例如 60 分為 10:00、11:00、12:00、13:00、13:33）。開＝第一根開、
高／低＝極值、收＝最後一根收、`volume` 加總；`trade_count` 在每根都有值時加總，否則為 null；
`vwap` 以成交量加權，任一根沒有 `vwap` 時為 null。只有有成交的分鐘才有 1 分 K，所以沒有成交的區間不產生列
（FinLab 自己的 60 分行情會保留量為 0 的列）。

**限流與保護**：盤中端點與其他 Serve 端點分開計算，使用同一把 key 的 `rate_limit_requests`／`rate_limit_window`，
超過時回 429 `RATE_LIMITED`（`details.bucket` 為 `intraday`）並帶 `Retry-After`。每個 Serve process 同時讀 R2 的數量有上限
（`INTRADAY_SERVE_MAX_CONCURRENT_READS`，預設 4），等待超過 `INTRADAY_SERVE_READ_WAIT_SECONDS`（預設 2 秒）
回 503 `INTRADAY_READS_BUSY`；最近讀過的交易日保留在記憶體（`INTRADAY_SERVE_CACHE_BYTES`，預設 64 MiB），
以物件版本為鍵，物件被取代後不會讀到舊值。

**一致性**：只讀索引表 `intraday_partition` 指派的物件版本，月檔只讀該日的 row group，不列舉 bucket。
物件在讀取時已被月底合併或重新發布取代，會重查索引一次；仍不一致時回 503 `INTRADAY_DATA_CHANGING`，
不回傳半天的資料。R2 無法使用時回 503 `INTRADAY_STORAGE_UNAVAILABLE`。

`/serve/datasets` 列出四條盤中 dataset（`data_kind` 為 `intraday_bars`／`intraday_ticks`，`interval` 為
`1m`／`tick`），coverage 取自索引表。商品的 `coverage.intraday_bars`／`coverage.intraday_ticks` 是最早與最新
有資料的交易日。

### 每日面板表

FinLab 每日更新的面板表（#904）存在 Canonical R2 的 Parquet 物件，一張表一個資料日一個物件，月份結束後合併成
月檔，索引在 `panel_partition`；儲存與讀取見[每日面板表](../architecture/panel_tables.md)，契約與正規化見
[`panel_table.v1`](../architecture/ingress_contracts.md#panel_tablev1)。
兩個 dataset 為 `tw_market_panel_early` 與 `tw_market_panel_late`。已啟用的表在首次交付前會列在清單中，`coverage` 為 `null`。

- **`GET /serve/panels`**：列出 active 面板 dataset 的表，以及每張表的欄位（名稱、型別、單位、中英文說明）
  與已儲存的日期（`coverage`；已發布但沒有資料列的日期也算）。認證規則同 `/serve/datasets`。
- **`GET /serve/panels/{table}`**：一張表的資料列，`symbol` 與 `date` 擇一：
  - `symbol=2330`：該證券各日期的資料列，最舊在前。`start_date` 與 `end_date` 須一起給，最多 366 個日曆日；
    不給時回傳最新已儲存日期（`range.anchor=latest_available`）。一頁最多 `page_size` 個日期，且最多讀 40 個物件
    （尚未合併成月檔的日期各是一個物件），超過時回 `pagination.next_cursor`。
  - `date=2026-12-08`：該日期所有代號，依代號排序。
  - `fields` 可重複帶入，只取部分欄位；回傳的 `units` 只列這些欄位。
- **一律需要 Serve API key**，與盤中查詢共用同一組限流額度（`details.bucket=intraday`）。
- **單位**：數量維持發布者的單位，各表不同（融資融券是張、借券與外資持股是股，期貨三大法人的口數是 `contract`、
  金額是新台幣千元 `thousand_twd`，指數是 `point`）。每個回應帶 `units`，跨表計算前先看單位。比率欄位名稱以
  `_pct` 結尾的是百分比。單位 `date` 的值是 `YYYY-MM-DD` 日期，`time` 的值是 UTC 時間點；`by_label` 表示單位由該列的序列名稱標明
  （例如 `上市融資交易金額` 是元、`上市融資交易張數` 是張）。價格與成交金額若會涵蓋人民幣計價的 ETF 級別，單位是
  `quote_currency`：代號以 K 結尾（例如 `00636K`）是人民幣，其餘是新台幣。
- **有值才有列**：發布者對某代號當天有值才有資料列；某欄沒有值時為 null。
- **`instrument_id`**：代號恰好對應一檔台股股票或 ETF 時才有；權證、興櫃、序列型的表與有歧義的代號為 null。
- **欄位新增**：字典新增欄位後，先前寫入的日期在重新交付前沒有該欄，回傳 null。
- 讀取先查索引：沒有索引列的日期不讀檔。物件與索引不一致時回 503 `PANEL_DATA_CHANGING`，稍後重試。
- 已合併的月份，單一代號的查詢只讀月檔中可能含該代號的部分；單一日期的查詢讀整個月檔後取出該日。

### 盤中資料的大量下載

研究用途（多年、全市場、整月逐筆）不經 JSON 分頁，改為直接下載 Canonical R2 的 Parquet 物件。
`GET /serve/intraday/downloads?instrument_id=<uuid>&kind=bars|ticks&month=YYYY-MM` 回傳一檔標的一個月的
下載清單：

- `layout`：物件的欄位（契約 `intraday_partition` v1 的 `x-findb-row-layouts`），`units` 與查詢端點相同。
- `objects`：每個物件一個預簽網址（`url`，有效到 `expires_at`，預設 15 分鐘，
  `INTRADAY_DOWNLOAD_URL_TTL_SECONDS`）、`object_layout`（`day`／`month`）、`object_etag`，以及**只能從這個物件取的
  交易日**與每日列數（`trade_dates`）。
- `quota`：這把 key 今天（UTC）的上限、已用與剩餘。

**一定要依 `trade_dates` 過濾。** 某一天在月底合併後又重新發布時，那天改由新的日檔提供，但月檔要到下一輪
合併才清掉舊列；清單會把那天列在日檔下，月檔的 `trade_dates` 不含那天。只取清單列出的日期，每天的列數
應等於 `row_count`：

```python
import io, urllib.request
import pyarrow.compute as pc
import pyarrow.parquet as pq

tables = []
for item in manifest["objects"]:
    with urllib.request.urlopen(item["url"]) as response:
        if response.headers["ETag"] != item["object_etag"]:
            raise RuntimeError("object was replaced; request a new manifest")
        table = pq.read_table(io.BytesIO(response.read()))
    for day in item["trade_dates"]:
        rows = table.filter(pc.equal(table["trade_date"], pc.strptime(day["trade_date"], "%Y-%m-%d", "s").cast("date32")))
        assert rows.num_rows == day["row_count"]
        tables.append(rows)
```

- 下載時物件已被取代（`ETag` 與 `object_etag` 不同），或日檔已在合併後刪除（404），重新取一份清單即可。
- 需要 key 同時有 `serve` 與 `intraday_download` 兩個 scope；Dashboard 查詢頁經 nginx 帶入的 key 沒有後者。
- **每日額度**：清單裡每個物件計 1，以 key 的 `intraday_download_daily_limit`（預設 5000、最多 1,000,000,000，建立 key
  時設定、可用 Admin API 修改、rotate 時沿用）為每個 UTC 日的上限。剩餘額度不足以涵蓋整份清單時回 429 `DOWNLOAD_QUOTA_EXCEEDED`，
  `Retry-After` 為到下一個 UTC 日的秒數，不會只給部分網址。用量在發出網址前原子扣減，多個 Serve process
  同時請求也不會超過上限。
- 這是 Serve 唯一會寫入的地方：只寫 `intraday_download_usage` 的每日計數，不寫任何行情資料。每次發出清單會
  記錄 log（key、dataset、代號、月份、物件數、用量）。

`/serve/lookup/*`、`/serve/eod/{instrument_id}`、corporate actions、macro與bonds已移除；期貨使用獨立 `/serve/futures/eod`。
Canonical tables仍保留，但沒有active feed的資料域不構成公開Serve contract。

範例：

```bash
curl -H "X-API-Key: $SERVE_KEY" \
  "https://<host>/api/v1/serve/eod?instruments=<uuid>&start_date=2026-07-01&end_date=2026-07-31&page_size=100"
```

## Full-market control API

Source 以自身 provider-scoped key 呼叫 universe／delivery plan v1；完整 request 型別以部署版本
OpenAPI 為準。Universe first baseline 或異動超過 2% 的 candidate，需要 Owner
呼叫 `POST /admin/universes/{release_id}/publish`，提供 `evidence_note` 與對應
`first_baseline_approved`／`threshold_exception_approved`，並留下 audit。
Viewer 可用 `GET /admin/universes?status=candidate` 列出待發布版本，並以
`GET /admin/universes/{release_id}/diff` 比較該版本與同 dataset／provider、生效日不晚於候選的
最近 published release。列表另支援 `dataset_key`、`provider`、`effective_date`、`page`、
`page_size`；兩個端點均為唯讀，不會發布候選或建立 daily plan。

`GET /admin/universes/feeds`（Viewer 以上）列出每個可更新名單的 provider／dataset：目前 published 的 release、
較新的待發布 candidate，以及最近一次手動更新的狀態。Owner 可用 `POST /admin/universes/refresh` 排入一次名單
更新，body 為 `provider`、`dataset_key` 與至少 5 個字的 `evidence_note`，回應 202 與 `work_id`。
**手動更新等同核准**：這筆更新送出的名單直接發布，不受 2% 門檻限制，沒有 baseline 時作為第一份 baseline；
`published_by` 是提出要求的 Owner，要求與發布各留一筆 audit。同一 dataset 已有未結束的手動更新時回 409；
TAIFEX 的名單由每日報表產生，不提供手動更新（404）。

Owner 使用既有 `PATCH /admin/schedulers/{scheduler_key}`，傳 `desired_state` 與
`expected_revision`。啟動資格檢查 Owner published baseline，不要求設定日曆；通過後，
凍結 ready feeds；部分 scope 可 start，重複
running PATCH 不重凍結。首次日期為交易所當地今天，合法 legacy date 保留，停止／重新啟動不重設。
舊 `/admin/feeds/{dataset_key}/activate|deactivate` 需 Owner 認證並回傳 410。
Source `POST /source/full-market/readiness` 只接受已 enrollment 的 ID/digest/runtime/scope acknowledgement；
`GET /source/full-market/authorization` 為唯讀 immediate acquisition projection，heartbeat 不延長 evidence。
`GET /source/full-market/enrollment-verification` 需要 Source key 與 `enrollment_id`、`source_client_id`、
`declaration_sha256`、`runtime_id` query；只驗證目前有效管理 enrollment 和 90 秒內 installed ACK，
回傳 typed canonical declaration、installation digest、UUID 與 ACK timestamp。Owner stopped 時
仍可核對容量修復證據；它不授權抓取，也不寫 control/audit。
Owner 停止或 Source key 撤銷／到期阻擋新 acquisition/plan，既有 frozen prepared delivery 與 normalization 可完成。
詳細管理 enrollment、平台限制與治理資料見 [runbook](../operations/full_market.md)。
所有環境的 startup 都不以日曆完整性為 gate；新抓取不要求 enrollment、readiness、expiry 或 capacity proof。
`GET /source/full-market/authorization` 仍驗證 Source key/provider/scope 與 running control；
`consumer=maintenance` 允許已認證且 Source credential 綁定的 candidate 蒐集，無須先 start、enrollment
或已發布 baseline。Authorization 與 scheduler 回應已不含 `full_market_enabled`。
未知 consumer 拒絕；舊 digest/runtime query 不再影響新抓取資格。
`GET /admin/delivery-plans` 與 `/{plan_id}/summary` 提供 expected／data／no_data／missing／blocked／unavailable、
mapping_gap、deadline、late 與 gaps（`status` 為 missing、blocked 或 unavailable）。這些 control mutation 不可使用 Serve key，也不可將 Admin key 提供給 Fetcher。

`ExecutionProfile` 只剩 `full_market`，貫穿 admission、plans、freshness、缺漏與告警；Pilot 已退役。
Source／Admin plan 列表、dataset 篩選與監控端點仍接受 `execution_profile`，但只接受 `full_market`，其他值
回 422；未指定時為 `full_market`。Canonical 最新 run 更新不得使已完成計畫倒退。
`FULL_MARKET_ENABLED` 已退役，新抓取只受 scheduler control 與 Source 授權約束。

Admin 計畫查詢支援 `dataset_key` 與 `trade_date`；指定任一 `page/page_size` 即啟用分頁（缺省值 1／25，
每頁上限 100）；回傳 `data` 及標準 `pagination`。依交易日、建立時間、plan ID 降冪穩定排序。
只使用舊 `limit` 時保持原 `{data}` 回應與預設 20 筆；`limit` 與任一分頁參數混用回傳 422。
列表加上 `summary_only=true` 時只回傳已持久化的統計，一頁只需固定幾條查詢，不會重新分類計畫：
- `summary.gaps` 與 `parts` 為空陣列；
- 每筆多一個 `counts_synced`：已存計數尚未同步時為 `false`，此時照原樣回報已存的數字，由 delivery monitor 補正；
- 還沒有已存摘要的計畫，除 `expected` 外的計數都是 0。

未指定 `summary_only` 時，每個 plan 都會重新分類全部成員並列出缺口，資料量大時每次請求要數秒；需要缺口明細時
改對單一 plan 讀 `/{plan_id}/summary`。

`GET /admin/delivery-plans/{plan_id}/summary` 是唯一會即時分類計畫成員的 Admin 讀取，Dashboard 只在使用者
展開明細時才呼叫，不會輪詢它。
- **篩選與分頁**：`gap_status`（可重複帶 missing、blocked、unavailable、pending_t3、actionable）篩選缺口，`gap_page`、`gap_page_size`
  （預設 1／1000，每頁上限 1000）分頁。
- **`gaps_total`**：篩選後的缺口總數。
- **計數**：仍是整個計畫的計數，不受篩選影響。
- **`unlisted`**：最多 1000 筆。
- **港股 FMP** 的 `hk_t3` 為可選摘要，列出 `active`、`pending_t3_count`、`actionable_gap_count`、`phase`、`retry_at`、`expires_at`、`evaluated_at`、`request_status` 及 `dispatch_wait_scans`。試算時 `active=false`，不影響原始逾期判定。已啟用且全數待補時，`complement_at` 為預定補缺時間。
- **明細** 的 `gaps[].status` 維持原值，適用時另有 `t3_pending` 及 `t3_reason`。`pending_t3` 選待補成員，`actionable` 選非待補的 missing 與 blocked。多個條件取聯集後再分頁。

`GET /admin/historical-backfills`（operator 以上）列出回補請求。
- **`item_counts`**：每筆請求依 item 狀態的件數。
- **items**：只帶摘要欄位（日期、狀態、run、失敗原因、清單外代碼）；`calendar_snapshot` 與 `result_evidence`
  一律為 null，所以一頁的大小不隨證據量成長。
- **`include_items=false`**：不帶 items，只看件數。

`POST /admin/historical-backfills`（operator 以上）建立回補請求，`POST /admin/historical-backfills/preview`
先預覽每個日期是否可執行。
- **`member_scope`**（選填：`gaps`、`symbols`、`all`）：TAIFEX 期貨以外的 feed 每個日期要抓哪些成員。
  - 不帶時是 `gaps`，只抓缺口；帶 `symbols` 清單時就是 `symbols`。
  - `all` 抓全部成員以取代已存的值，只限日線。FMP 前一交易日重抓（#680）固定用 `all`。
  - 港股 `hk_equity_fmp_eod` 僅新建的 `all` 申請可在 HKEX 核對後取代既有 FactSet 日線。人工修正仍受保護。見[港股歷史重抓](../operations/hkex.md#fmp-歷史全部重抓)。
  - 規則見 [盤中回補](../operations/full_market.md#盤中回補) 與
    [以 historical 回補 Full 缺漏](../operations/full_market.md#以-historical-回補-full-缺漏twelve-datafinlab)；
    FactSet、HKEX、FMP、TWSE／TPEx 以建立時的現行名單為準，每個日期一樣只抓該日的缺口。
  - TAIFEX 期貨的成員來自當日報表，一律抓全部，只接受不帶或 `all`。
  - TWSE／TPEx 每個日期只有一個成員，`us_corporate_action` 的成員是分割與股息兩張表，兩者都不接受 `symbols`。
  - 範圍不符時建立回 422，預覽的 `scope_reason` 依情況為：
    - `symbols_unsupported`：feed 不接受代號清單；
    - `gaps_unsupported`：feed 不能只補缺口；
    - `full_refetch_unsupported`：盤中 feed 不能全部重抓；
    - `symbols_required`：範圍是 `symbols` 卻沒有清單。
- **`symbols`**（選填，1–200 個）：只抓這些代號，不論是否已有資料。指數代號可以 `^` 開頭（例如 `^GSPC`）。
  - 任何日期名單都沒有的代號回 422。
  - 同一個 `request_key` 帶不同範圍或清單回 409。
- **預覽的 `members`**：每個日期凍結的成員數；可選成員的 feed 是實際要抓的成員數。
- **`skipped_no_members`**：沒有成員可抓的日期，建立時就以這個 item 狀態結束，與休市日的 `skipped_calendar`
  相同，不會被執行。
- **`granularity`**（選填：`date`、`month`）：`month` 是盤中 feed 的[整月大量回補](../operations/full_market.md#整月大量回補)。
  - `start_date` 必須是月初、`end_date` 必須是已結束月份的月底，一筆最多 60 個月；不受回補窗口限制。
  - 只接受 `symbols` 或不帶範圍（`member_scope: all` 回 422）。
  - 預覽不回 `days`，改回 `months`：每個月份的第一天、要抓的交易日數（`days`）與成員數（`members`）。
  - 範圍不符時預覽的 `scope_reason`：`month_unsupported`、`month_range_invalid`、`month_not_finished`、
    `month_span_exceeds_60`、`universe_unpublished`、`symbols_not_listed`。
  - 請求的 `granularity` 也出現在列表與建立的回應中。

`GET /admin/historical-backfills/{request_id}/items` 依交易日分頁列出單一請求的 items（`page`、`page_size`，
每頁上限 500）。加上 `include_evidence=true` 才會帶 `calendar_snapshot` 與 `result_evidence`；
請求不存在時回 404。

`GET /admin/completeness` 回傳完整性矩陣：每個 full-market feed 一列，每列依交易所當地交易日列出格子。
- **參數**：`date_from`、`date_to`、`dataset_key`。預設為到今天為止的 28 天，範圍最多 62 天，超過或起訖顛倒回 422。
- **每格內容**：`state`、`plan_id`、`deadline_at`、`counts`（expected、data、no_data、missing、blocked、unavailable、
  mapping_gap、unlisted_data）、`counts_synced`、`open_alert` 與 `backfill_completed_at`。
- **`state` 的值**：
  - `complete`：data + no_data + unavailable = expected
  - `incomplete`：未完成、尚未逾時
  - `late`：已過期限，仍有 missing 或 blocked
  - `not_due`：還沒到該 feed 的抓取時刻
  - `not_planned`：已到期、應有資料，卻沒有計畫
  - `closed`：休市，或依設定略過
  - `not_started`：早於首次抓取日
  - `backfilled`／`backfill_partial`：這天沒有每日計畫（早於首次抓取日，或已到期卻沒有計畫），但同一 provider／dataset
    的回補 item 已 completed／partial；兩者都有時取 completed，`backfill_completed_at` 為該狀態最晚的完成時間。
    有每日計畫的日期不使用這兩個值：回補寫入會直接重算該計畫的計數。
- **查詢成本**：只讀已存的計畫摘要、分區計數、日曆決策、已結束的回補 items 與未關閉告警，SQL 條數固定，不隨 feed、天數或成員數成長。
`GET /admin/delivery-plans/datasets` 回傳 `{"data":["dataset_key", ...]}`，由指定 profile 的全部計畫去重並排序，
不受日期或最近筆數限制。以上端點須具 viewer 以上 Admin 權限，皆為唯讀，不改交付狀態。
缺口總數使用 `missing + blocked`；`unavailable` 是 provider 無法提供的已知情境，不算缺口；`summary.gaps` 明細最多 1,000 筆。

## Admin API

Admin只供Dashboard與維運，主要能力包括：

- user session、Source／Serve／Admin credentials的簽發、輪替與撤銷；
- scheduler desired state、queue health、missing delivery與market freshness；
- DQ、raw payload、rerun、EOD correction與audit；
- instrument cache及市場日曆draft／publish／rollback。

EOD correction（`PATCH /api/v1/admin/eod/{instrument_id}/{trade_date}`）在同一 transaction 內
先鎖定該筆行情，再合併修正欄位、執行阻擋性 DQ、寫入 audit 與 stats。同一行情的並行修正會依序執行；
後到的修正以前一筆提交後的值重新驗證，合併後違反 OHLC 規則時回 422，不會把兩筆部分修正合成
未經 DQ 的值。Normalizer upsert 取得同一個 row lock，因此與修正之間也是以整列為單位依序套用。
港股修正後開盤或收盤落在最高、最低之外仍可寫入，最高低於最低則拒絕，與 ingest 的 DQ 規則相同。

人工修正優先於之後的所有 ingest。修正會把該列的 `source_priority` 設為 Admin 專用值
（int4 最小值，比任何 dataset `source_precedence` 都優先），`source` 與 `source_fetched_at`
保持原值，修正的欄位在 `field_sources` 記為 `"manual"`。之後的 rerun、同 provider 較新的 fetch、
優先度更高的 provider，或交易所官方行情的欄位層修正都不會再覆寫這一列。要再改這一列，只能送出新的修正。

改代號紀錄（`/api/v1/admin/symbol-changes`，#919）記下某檔標的自某日起改用新代號交易，例如美股 UUU
自 2026-10-20 起改為 DCM。FinDB 以市場與代號識別標的，新舊代號是兩個互不相關的 instrument，這筆紀錄是
兩者之間唯一的關聯；兩個 instrument 與其資料列都不會被搬移或合併。

- `POST /symbol-changes`（Owner）：`market`、`asset_class`（預設 `equity`）、`old_symbol`、`new_symbol`、
  `effective_date`（新代號的第一個交易日）、`evidence`（依據，例如公司申報文件或交易所公告的網址）。
  兩個代號都必須已是該市場的 instrument，代號比照 Serve 轉成大寫。
- `GET /symbol-changes`（Viewer）：依 `market`、`symbol`（比對新舊任一邊）篩選，預設只列有效紀錄，
  `include_retired=true` 連同已撤銷的一起列出。
- `POST /symbol-changes/{change_id}/retire`（Owner）：附 `reason` 撤銷。紀錄不刪除；撤銷後同一組代號可以重新登記。

有效紀錄中，一個 instrument 最多只有一個新代號與一個舊代號；連續改名（A→B→C）登記成兩筆，且後一筆的生效日
必須晚於前一筆，所以不會形成循環。違反時回 409（與有效紀錄衝突）或 422（日期順序、相同代號、空白依據）。
新增與撤銷都寫入 Admin audit（`resource_type=symbol_change`，附重算的 plan 數）。生效日起凍結了舊代號的
daily plan 會立即重算摘要，舊代號的缺口改看新代號的資料列（見
[Full market 操作指南](../operations/full_market.md)的 `symbol_changed`）；回補缺口挑選與 FMP 補缺也依紀錄
跳過；之後記錄的清單補充也略去新代號已被請求的舊代號。Serve 的商品資訊以 `renamed_from`／`renamed_to`
附上有效紀錄，資料不合併（見上方 Serve API）。

美股另由 FMP 的代號變更清單自動登記沒有疑義的紀錄（`created_by` 為 `system:symbol-change-list`，#932），
規則見 [Full market 操作指南](../operations/full_market.md)。自動登記的紀錄有誤時同樣以 retire 撤銷，
撤銷後清單不會再登記同一組代號。

改代號候選（`/api/v1/admin/symbol-change-candidates`，#919）是名單發布時找到的「只改代號」組合，規則見
[Full market 操作指南](../operations/full_market.md)。候選不會自動成為紀錄：

- `GET /symbol-change-candidates`（Viewer）：`status` 為 `open`（預設）、`confirmed` 或 `dismissed`，由新到舊最多
  200 筆。`open` 預設略過已有有效紀錄連結的組合（例如 FMP 清單之後登記了），`include_recorded=true` 一併列出並附
  `recorded_change_id`。每筆附兩邊的 instrument（新代號寫入第一筆資料後才有）與 `suggested_evidence`（偵測摘要）。
- `POST /symbol-change-candidates/{candidate_id}/confirm`（Owner）：附 `evidence`，以候選的生效日登記改代號紀錄，
  回傳候選與紀錄。兩個代號都要已是 instrument，否則 404；候選已決定過回 409。
- `POST /symbol-change-candidates/{candidate_id}/dismiss`（Owner）：附 `reason` 駁回，同一組代號之後不再列出。

確認寫入 `resource_type=symbol_change` 的 audit（附 `candidate_id`），駁回寫入
`resource_type=symbol_change_candidate`。

Instrument cache的coverage包含`eod`、`minute`，以及可空的`futures`、`intraday_bars`與`intraday_ticks`；
既有只含前兩者的cache仍可讀取，下一次Admin替換或更新時缺少的domain會正規化為null。

Credential plaintext只在簽發時顯示一次。Admin machine key不得提供給Fetcher或一般
Serve consumer；同一請求不得同時帶Bearer session與`X-API-Key`。完整端點以OpenAPI的
`Admin API` tag為準。

## Error、時間與ID

| Status | 意義 |
| --- | --- |
| `202` | Delivery已durable accept並排隊 |
| `400`／`422` | Request語意、policy或schema不合法 |
| `401`／`403` | 缺少credential、credential無效、scope或來源IP不符 |
| `409` | Idempotency或狀態衝突 |
| `413` | Request或payload超限 |
| `429` | Rate limit，依`Retry-After`重試 |
| `503` | DB或ingestion暫時不可用，可安全重試 |

### 403 從哪裡來

所有對外請求都先經過 Cloudflare，再經過 nginx，最後才到 FinDB。三層都可能回 403，用 response body 判斷是哪一層：

| 來源 | Body 特徵 | 原因與處理 |
| --- | --- | --- |
| Cloudflare | JSON 含 `"cloudflare_error": true`、`"error_code": 1010`、`"error_name": "browser_signature_banned"` | 依 User-Agent 封鎖。目前只有 Python 標準庫 `urllib` 的預設 UA（`Python-urllib/3.x`）會被擋；`requests`、`httpx`、`aiohttp` 與 curl 的預設 UA 都可以通過。用 `urllib` 時請自訂 `User-Agent`，例如 `my-app/1.0`。請求沒有到達 FinDB，不會留下 security event，也不會計入 rate limit。 |
| nginx | `{"detail":"Source API client IP not allowlisted"}` | 只出現在 `/api/v1/source/*`：來源 IP 不在 Source allowlist 中。 |
| FinDB | JSON `detail`，例如 `Invalid admin credential`、`Insufficient admin role`、`Password change required`、`Source ... scope denied`；Serve 為 `{"code": "SCOPE_REQUIRED", ...}` | credential 無效、權限不足，或 scope 不符。Serve 的無效 key 回 401，見 [Serve 錯誤格式](#serve-錯誤格式)。 |

上表的 Cloudflare 行為是 2026-11-12 在 staging 與 production 實測的結果，兩個環境相同。Cloudflare 的 security 設定不在 repo 的 IaC 內，調整後須重新實測並更新本表。

Canonical ingest error提供穩定`code`及可用時的`attempt_id`；client依code分類，不解析
人類訊息。Datetime使用含timezone的ISO 8601並正規化為UTC；業務日期用`YYYY-MM-DD`；
UUID視為opaque string；財務decimal不得轉成binary float後計算。

## 本機驗證

```bash
make up-db
make migrate
make seed
make up-server
curl http://localhost:8080/health
```

互動式schema位於`http://localhost:8080/docs`與`/openapi.json`。Staging smoke使用
專用client、bounded payload及可安全重送的固定idempotency key，並確認terminal state。
