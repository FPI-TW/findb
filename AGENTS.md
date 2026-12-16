# FinDB Agent 指南

本檔適用整個 monorepo。修改 Backend 或 Dashboard 時，另讀 [Backend 指南](backend/AGENTS.md) 或 [Dashboard 指南](dashboard/AGENTS.md)。規則衝突時以子目錄指南為準，仍有疑義時先確認。架構、API 與維運文件從[文件索引](docs/README.md)查找。

## 資料流與權限

- **Fetcher** 將 provider payload 轉為有版本的 provider-neutral contract，以 Source client 的 `X-API-Key` 交付。`fetcher/` 不得 import `backend/` 或直連 FinDB DB。
- **Source** 只接受 versioned contracts。寫入前驗證 dataset 與 provider scope，依 `idempotency_key` 去重，在同一 transaction 寫入 raw、run、normalization job 與 outbox。Source IP allowlist 由 nginx 在入口執行。
- **Dispatcher** 將 outbox 發布至 RabbitMQ，PostgreSQL 保存可復原的工作狀態。Celery worker 依 `CONTRACT_NORMALIZER_MAP` 的 schema/version 路由，缺少或不支援版本時拒絕處理。Canonical upsert 前執行 DQ，`error` 阻擋寫入，`warning` 可繼續。
- **Serve** 唯讀查詢 canonical layer，認證由 `SERVE_REQUIRE_AUTH` 控制。唯一寫入例外是盤中下載清單以 `intraday_download_usage` 記錄每把 key 的每日用量。
- **Admin** 操作須通過具名 session、DB-backed machine key 或僅供復原的 break-glass key 認證。所有 API 的錯誤回應均不得洩漏 secrets、內部 trace 或敏感設定。

## 開發規則

- Python 依賴用 `uv`，Dashboard 用 `pnpm`。Backend 設定與 secrets 經環境變數及 `app.config.Settings` 載入。Provider 名稱使用穩定的小寫識別字。
- 時間戳使用 UTC-aware datetime（`app.utils.utc_now()`、`ensure_utc()`），ORM 用 `DateTime(timezone=True)`。UUID 主鍵使用 `app.utils.uuid7()`。
- DB 存取使用 `AsyncSession`、`await` 與明確的 `commit()`。ORM 查詢用 `select()`，raw SQL 用 `sqlalchemy.text()`。Schema 變更走 Alembic，`init_db()` 只驗證 revision 與必要資料表。
- 商業邏輯放在 services，router 透過 Pydantic schema 回傳資料。從 ORM 載入時使用 `from_attributes=True`。
- OpenAPI 每條路由明訂 `summary="English / 繁中"`。所有 description（含 docstring、欄位、參數及 responses）先寫完整英文，再空行另寫繁中。補譯 Serve 時保留既有英文措辭。見[格式定義](backend/app/openapi_text.py)與[雙語測試](backend/tests/test_openapi_bilingual.py)。

### 新增 normalizer

1. 在 `backend/app/schemas/ingress.py` 定義版本化契約，產生 `contracts/` 的 JSON Schema。見[契約規格](docs/architecture/ingress_contracts.md)。
2. 在 `backend/app/services/normalize/` 實作並匯出 `BaseNormalizer` 子類別，在 `backend/app/services/ingestion.py` 登錄 schema/version。於 `backend/scripts/seed_data.py` 設定 dataset 的 `allowed_sources`、defaults 與 delivery policy。
3. 同步 fixtures，驗證 schema、路由、DQ、冪等 rerun 與 canonical 寫入。

新增 feed 時，以 [provider catalog](backend/configs/provider_catalog.v1.json) 維護 metadata 與排程，更新對應 schema 與 fixtures，驗收 Source → raw → queue → canonical → Serve 全流程。見[生成流程](docs/architecture/provider_metadata.md)。

## 執行與部署

- 本機供其他設備透過 SSH 開發與執行服務。安裝依賴用 `pnpm setup`，完整啟動用 `make up`，Docker 重啟後以既有 images 啟動用 `make start`。其他命令見 [Makefile](Makefile)。
- `APP_ENVIRONMENT=local|staging|production` 是唯一環境輸入，須與已驗證的 runtime/deployment 一致。維持 immutable `deployment_target` JSON／CLI 契約。Rollback 下限為 Backend migration `e28706e77614`、Fetcher `fetcher-v0.1.62` 與 bundle v10（FMP 美股執行線在兩環境 accepted 後前進為 migration `a4c6e8f0b2d5` 與 bundle v11）。見[部署與回退規則](docs/operations/deployment.md#現行-rollback-下限)。
- Daily acquisition 只用 `full_market`。Owner start 需有 published baseline，新抓取依 scheduler control 與 Source 授權。Production 執行 Full daily，staging 平時停止，測試時一次只開一個 provider。Twelve Data 兩環境共用配額。見 [Full market 操作指南](docs/operations/full_market.md)。
- RDS snapshot 還原後，須在啟動 Fetcher 或 Owner start 前，以 `emergency_stop_controls.py --apply` 停止 controls。預設為 dry-run，完整命令見[緊急停止程序](docs/operations/full_market.md#緊急停止)。

## 交付前驗證

- 任何修改在交付與 commit 前都須執行 `pnpm check`（全專案 format、lint、type check）。程式碼或 workflow 變更另跑受影響的測試。修正測試失敗時，至少重跑原失敗案例及相關 suite。受環境限制時，明列未執行項目與原因。
- 全套測試用 `pnpm test`，並行用 `pnpm test:parallel`，單一套件用 `pnpm test:backend`、`pnpm test:fetcher`、`pnpm test:infra` 或 `pnpm test:dashboard`。Backend 測試帳號需有 `CREATEDB`，fixture 只清理該 session 建立的暫存 DB，保留 `TEST_DATABASE_URL` 指定的基底 DB。見[測試指南](docs/operations/testing.md)。

## Git 與文件維護

- 整合 `main` 走 PR，禁止本地 merge `main` 或使用 `--no-verify`。分支用 `<type>/<summary-kebab-case>`，commit 用 `<type>: <summary>`。PR 標題、描述、變更摘要與測試說明使用繁體中文。
- 根指南保留跨套件規則，模組細節放在最近的子目錄指南。更新時核對實作與命令，移除重複或過期資訊。
- `docs/dev/` 只留未完成工作。功能完成時，在同一 PR 將仍有效的架構、契約、API 與操作知識整併至現行文件，移除已完成的開發文件與 backlog 項目。歷史由 Git 追溯。
