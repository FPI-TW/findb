# FinDB Backend Agent 指南

本檔適用整個 `backend/`。API 權限、UTC、UUIDv7、Alembic、雙語 OpenAPI 與交付檢查依[根指南](../AGENTS.md)。

## API 與資料庫

- Handler 使用注入的 `AsyncSession`，契約驗證交給 ingress schema 與 service。變更路由時，依影響驗證 401／403、market mismatch、回應 schema 與分頁。
- 長駐程序用 `create_app_engine` 建立連線，以 TCP keepalive 和資料庫端 `statement_timeout` 限制等待。需要 client 端時限時用 `deadline_session`。避免以 `asyncio.timeout` 取消 statement，斷線時 asyncpg 可能無限等待。[Dispatcher 的等待上限](../docs/operations/ingestion.md#dispatcher-的等待上限)
- 保持 raw、registry 與 canonical 的儲存邊界，以及 `IngestionRun` 狀態、計數、時間與錯誤欄位的一致性。為 business key 與查詢路徑定義索引或唯一性約束，保留 ingest 去重約束。
- 新 model 在 `app/models/__init__.py` 匯出，維持對稱的 `back_populates`。必填欄位變更同步更新 seed 與 fixtures。Schema 變更須驗證 `init_db()` 的 revision、必要資料表及新增約束，重大變更另在計畫或 runbook 記錄 migration、部署與相容性影響。

## Admin 讀取的查詢預算

- 輪詢與列表只讀已儲存的投影、計數。只有使用者打開單一計畫明細時才可按需呼叫 `classify_plan`。可能無上限的成員、items 或 evidence 由獨立的分頁 API 提供。
- 批次載入資料，SQL 條數須固定，不隨列數、日期、成員或 scheduler 數增加。讀取 admission 或 eligibility 時，在 `admission_read_cache` 內呼叫 `prefetch_admission`，寫入路徑禁用此快取。
- 每個 Dashboard 輪詢的 Admin GET 都要用 `count_statements` 量測小、大資料集，再以 `assert_within_budget` 驗證兩者條數相同且符合上限。[測試範例](tests/test_admin_overview_query_budget.py)

## Normalizer 與交付

- 新 normalizer 實作 `BaseNormalizer.map_fields`，依[根指南的註冊步驟](../AGENTS.md#新增-normalizer)匯出並登錄。只依 schema/version 路由，HTTP 解析與認證留在 API 層。
- Dataset defaults 由 `app/services/ingress_contracts.py` 驗證，不從任意 payload metadata 推測市場、資產類別、幣別或 provider。Canonical upsert 保持冪等與來源優先順序。各版本的映射與替換範圍見[匯入契約](../docs/architecture/ingress_contracts.md)及[盤中儲存規則](../docs/architecture/intraday_storage.md)。
- Daily plan 凍結成員與期貨 sessions，重試沿用原 release。Canonical 與交付證據在同一 transaction 寫入。Minute 成員須等自身 snapshot group 的全部 sequences 完成才計入 data，`no_data` 須有持久證據。[交付計畫契約](../docs/architecture/ingress_contracts.md#frozen-universe-與-daily-plan-protocol)
- Owner start 依序鎖 environment、排序後的 datasets、calendar markets、control，再重查並凍結 scope、首次日期與 revision，同交易寫入 audit。發布 baseline 先鎖 dataset 再鎖 release。新抓取以現行 scheduler control 授權。容量修復另外驗證 Source 認證的 current enrollment 與 fresh installed ACK。[Full market 啟動契約](../docs/operations/full_market.md#啟動契約)
- Ingest 行為變更須跑 [canonical ingest 測試](tests/test_canonical_ingest_api.py)及[佇列測試](tests/test_normalization_queue.py)。變更 normalizer 時加跑對應市場的 contract 測試，涵蓋版本路由、未知版本拒絕、mapping、DQ 阻擋、canonical 寫入與冪等 rerun。
