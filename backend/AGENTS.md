# FinDB Backend Agent 指南

先套用root `AGENTS.md`，再套用本檔。本檔涵蓋整個`backend/`，不再於API、models或
normalize子目錄維護個別規則。

## API v1

`app/api/v1/`是HTTP邊界：Source負責ingest write path，Serve只提供canonical read path，
Admin負責已認證的營運、修正與治理操作。

| 任務 | 位置 | 邊界 |
| --- | --- | --- |
| Router掛載 | `app/main.py` | 掛載`/api/v1/*`與health endpoints |
| Source ingest | `app/api/v1/source.py` | Auth、idempotency、run建立與rerun |
| Serve query | `app/api/v1/serve.py` | 唯讀filter、pagination與response shaping |
| Admin operations | `app/api/v1/admin.py` | DQ、EOD修正、raw查詢、bulk rerun與cache管理 |
| API auth | `app/api/deps.py` | Source、Serve、Admin認證、client IP與rate limit；Source IP allowlist由nginx負責 |
| DB dependency | `app/dependencies.py` | Async session injection |

### 規則

- Handler保持薄層，business logic放在services；contract validation留在ingress schema／service。
- Source是ingest／rerun write path；Serve永遠唯讀（唯一例外：盤中下載清單在`intraday_download_usage`扣每日額度）；Admin correction／maintenance必須通過
  Admin認證。
- 使用dependency-injected `AsyncSession`，不得在handler建立ad hoc engine。
- 回應使用`app/schemas/source.py`、`serve.py`及`admin.py`的typed schemas，不直接回傳raw
  ORM object。
- 保持versioned contract ingest與rerun的idempotency行為。
- Error payload不得洩漏secret、internal trace或敏感設定；不得繞過受保護endpoint的認證。

### Admin 讀取的查詢預算

Dashboard 每 60 秒輪詢的 Admin 讀取，成本會乘上輪詢次數，曾讓概況頁每次重新整理要 300 條以上 SQL。

- 輪詢或列表用的 Admin GET 只讀已存的投影或計數，例如 `DailyDeliveryPlanSummary`、分區計數、
  `missing_delivery_alert`。不得呼叫 `reconcile_plan`、`classify_plan` 重新分類整個計畫；
  只有使用者點開單一計畫的明細才可以按需分類。
- SQL 條數不得隨列數、日數、成員數或 scheduler 數成長：不可以在迴圈內逐列查詢。要先批次載入，
  例如用 `IN`／`tuple_().in_()`、`VALUES` join、`DISTINCT ON`，再在記憶體中組合。
  需要 admission 或 eligibility 的讀取，先開 `admission_read_cache` 並呼叫 `prefetch_admission`；
  寫入路徑不得開這個快取。
- 列表回應不得內嵌無上限的巢狀陣列，例如每列附全部成員、items 或 evidence；明細改為另一支分頁 API。
- 每個 Dashboard 會輪詢的 Admin GET 都要有 query budget 測試：用 `tests/query_budget.py` 的
  `count_statements` 量測小資料與大資料各一次，以 `assert_within_budget` 要求兩者條數相同，
  且不超過上限（範例見 `tests/test_admin_overview_query_budget.py`）。

### 驗證

- 依變更範圍更新`tests/test_source_routes.py`、`test_canonical_ingest_api.py`、
  `test_serve_api.py`或`test_admin_api.py`。
- 驗證`401`／`403`、market mismatch、response schema及pagination wrapper。
- Ingest行為改變時，同時執行`test_canonical_ingest_api.py`與
  `test_normalization_queue.py`。

## Models

`app/models/`定義canonical entities、ingestion registry及`raw.market_payload`。

| 任務 | 位置 | 邊界 |
| --- | --- | --- |
| Engine／session | `app/models/base.py` | Async engine、sessionmaker與revision／table驗證 |
| Engine 建立 | `app/db_engine.py` | `create_app_engine`：TCP keepalive、`application_name`與選用的`statement_timeout`；`deadline_session`：有client端上限的session |
| Canonical tables | `app/models/canonical.py` | Instrument、calendar、EOD、minute、盤中分區索引、交易所官方行情、corporate action、macro與futures |
| 其他 canonical tables | `app/models/index_reference.py`、`institutional_flow.py`、`correction.py` | 恒指成分股文件、三大法人表、Admin 修正紀錄 |
| Registry tables | `app/models/registry.py` | Dataset、universe、daily plan、scheduler、run、job、outbox與DQ state |
| Provider work | `app/models/provider_work.py`、`calendar_closure.py` | Provider work FIFO、owner、prepared 與 receipts |
| Raw payload | `app/models/raw.py` | `raw` schema短期保存與ingest idempotency scope |

### 規則

- Datetime欄位使用`DateTime(timezone=True)`及UTC-aware values；primary identifier依root
  規則使用UUIDv7。
- Business key與query path使用明確`Index`或`UniqueConstraint`；不得移除保障ingest
  idempotency的constraint。
- `IngestionRun`的status、counts、timestamps及error欄位語意必須一致。
- 保持`raw` schema隔離，不把registry語意混入canonical entity tables。
- Relationship名稱遵循既有`back_populates`對稱關係。
- 新增model時更新`app/models/__init__.py`；required field變更同步更新seed與fixtures。
- Schema變更只透過Alembic；驗證`init_db()` revision／required-table檢查及新constraint測試。
- 長時間執行的程序以`create_app_engine`建立engine，不直接呼叫`create_async_engine`；asyncpg
  預設沒有TCP keepalive，對端消失時statement不會失敗也不會返回（#894）。
- 不用`asyncio.timeout`或取消task限制資料庫statement：連線已斷時，取消會讓asyncpg無限期等
  伺服器回覆。上限交給keepalive與資料庫端`statement_timeout`；需要client端上限時用
  `app/db_engine.py`的`deadline_session`。見`docs/operations/ingestion.md`的
  「Dispatcher 的等待上限」。
- 重大schema變更需在相關plan／runbook記錄migration、rollout與compatibility影響。

## Normalize

`app/services/normalize/`只處理provider-neutral versioned contracts。目前正式路徑為：

- `market_eod.v1` -> `MarketEODContractNormalizer`
- `market_eod.v2` -> `MarketEODV2ContractNormalizer`；僅將 OHLC 關係移至逐列 DQ，保留
  v1 結構限制與原 provider 設定。`completed_with_errors` 不代表 FIFO／historical 已完整完成。
- `market_minute.v1` -> `MarketMinuteContractNormalizer`
- `futures_eod.v1` -> `FuturesEODContractNormalizer`，依實際產品／到期契約／交易日期／交易時段寫入
  `futures_contract_eod`；不得由契約價格產生 continuous 或產品層級 latest close。
  到期識別保留實際 `YYYYMM`、`YYYYMMW1..W5` 或 `YYYYMMF1..F5`，不得接受價差或連續合約。
- `intraday_partition.v1` -> `IntradayPartitionContractNormalizer`（`normalize/intraday.py`）；資料列在
  Raw R2 的物件裡，已由 Fetcher 轉成契約發布的欄位。整天驗證、整天替換，寫成 Canonical R2 的日檔並更新
  `intraday_partition` 索引；不解析 provider 專屬欄位，不寫 PostgreSQL 行情表。規則見
  `docs/architecture/intraday_storage.md`。
- `intraday_partition.v2` -> `IntradayMonthContractNormalizer`；只用於盤中整月回補，一檔一個月直接寫成月檔。
- `exchange_daily_quote.v1` -> `ExchangeDailyQuoteNormalizer`（`normalize/exchange_quote.py`）；寫入交易所官方表與
  報表歸檔，港股同日列由官方值逐欄修正 `market_data_eod`（`normalize/exchange_overlay.py`）。
- `institutional_flow_summary.v1`／`institutional_flow_stock.v1` -> `InstitutionalFlowSummaryNormalizer`／
  `InstitutionalFlowStockNormalizer`（`normalize/institutional_flow.py`）；整張表驗證、整張替換。
- `index_constituents.v1`／`index_constituent_changes.v1` -> `IndexConstituentsNormalizer`／`IndexChangesNormalizer`
  （`normalize/index_reference.py`）。

Full market 的 universe 與 daily plan 核心由 `app/services/full_market.py` 管理。Source credentials 必須同時
符合 provider 與 dataset scope；每日成員凍結後，以 `fp1:<part UUID hex>` 連結 ingestion run。
EOD 逐批寫入後可立即查詢；minute canonical bars 可逐 sequence 查詢，但成員完整性須等待
該 canonical row 所屬的 sequenced snapshot group 完成，同 part 的其他群組不會帶過部分交付。
`expected = data + no_data + missing + blocked + unavailable` 只依 canonical
寫入證據（`delivery_member_evidence`，與 normalization 同 transaction）及持久化官方 no-data 證據計算，空批次或 quota failure 不代表正常無資料。

Execution profile 只剩 `full_market`（Pilot 已退役，DB CHECK 限定）；日計畫凍結完整 published cohort，期貨保留其 sessions，成員不可因重試或 universe 更新而改寫。
Full market 只依 Owner scheduler admission 與 Source 授權（`FULL_MARKET_ENABLED` 已退役）；啟動只要求 published baseline；日曆缺少時依市場 `weekend_days` 預設（內建市場預設週六日休市），
新抓取不要求 readiness/enrollment/expiry/capacity proof，保留 API 認證、平台配額與資料驗證。
registry `is_active` 保持普通 dataset acceptance，不能代替 running control。部分 ready feeds 可 start，
stopped→running transaction 以 environment→sorted datasets→calendar markets→control lock order 重查並凍結 scope/first dates/revision/audit。Baseline publish 先鎖 dataset 再 release。
容量 repair 必須經 Source-authenticated 唯讀 current enrollment verification 與 fresh installed ACK，
不能信任任意檔案的 UUID/hash；此 proof check 獨立於 acquisition/Owner stopped，且 GET 不寫 audit/control。
Ingest 啟動不調整 controls；緊急停止由 `scripts/emergency_stop_controls.py` 寫 audit，Serve/GET 不寫狀態。既有 prepared
`fp1` delivery/normalization 繼續完成；新 acquisition 不得用 cached desired-state 授權。
Source 實際交付仍拒絕未来 trade date、超過五分鐘 fetched_at skew，並要求已過市場收盤；
TAIFEX after_hours 採 attributed trade_date 當地05:00，regular 採 published close 或13:45。
Migration 保留合法 legacy activation_date，malformed legacy 日期在首次 start 時以 immutable first date 修正；啟動後只补首日後 gaps。
詳細 current contracts 與 local/deployed 操作見 `docs/operations/full_market.md`。

`app/services/ingestion.py`的`CONTRACT_NORMALIZER_MAP`是唯一dispatch來源，只能依明確
`(schema_id, schema_version)`選擇normalizer；缺少或不支援的metadata必須fail closed。

### 規則

- 新normalizer繼承`BaseNormalizer`並實作`map_fields`，再依root指南完成export、routing、
  registry與contract測試。
- Dataset defaults由`app/services/ingress_contracts.py`驗證；不得從任意payload metadata推測
  market、asset class、currency或provider。
- Canonical write前先評估DQ error，並保持idempotent upsert及source precedence行為。
- Trade timestamps必須UTC-aware；所有writes使用async SQLAlchemy session。
- 不得恢復dataset-key／provider-aware legacy routing、direct-format payload或legacy direct
  normalizer modules。
- Normalizer不得處理HTTP parsing或credential authorization。

### 驗證

- 新增或修改normalizer時覆蓋schema routing、mapping、DQ阻擋、canonical persistence、
  idempotent rerun及不支援version fail-closed測試。
- 至少執行對應market contract／canonical ingest測試與`tests/test_normalization_queue.py`。
