# FinDB Agent 指南

## 專案概覽

FinDB 是一個 monorepo，包含以 FastAPI 建置的金融資料後端，以及用於監控資料導入、複查資料品質與查詢稽核資料的 TanStack Dashboard。

核心堆疊：Python 3.13、FastAPI、SQLAlchemy async、PostgreSQL、Alembic、uv、pytest、TypeScript、React、TanStack Start、pnpm。

整體資料流程是 Fetch -> Source -> durable queue -> Normalize -> Serve：

- Fetch layer：`fetcher/` 是 monorepo內的獨立 application，已有 Twelve Data、FactSet、FinLab、TAIFEX、HKEX、FMP、TWSE、TPEx 八個隔離的 provider runtime、durable scheduler/checkpoint、contract validation 與 delivery client。Fetcher 先將 provider payload 轉成 versioned ingress contract，再 POST 到 Source API。
- Source API：`backend/app/api/v1/source.py`，負責驗證、冪等去重，並在同一 transaction 寫入 raw、run、normalization job 與 outbox。
- Durable queue：dispatcher 將 outbox 發布到 RabbitMQ，Celery worker 執行 normalization；RabbitMQ 可重建，PostgreSQL 是 durable truth。
- Normalize layer：`backend/app/services/normalize/`，把 contract/raw payload 映射到 canonical models，執行 DQ 檢查並 upsert canonical layer。
- Serve API：`backend/app/api/v1/serve.py`，只讀取 canonical layer，必須保持唯讀；唯一例外是盤中下載清單在 `intraday_download_usage` 記錄每把 key 的每日用量（見 `docs/api/api_usage_guide.md`）。

## 專案結構

```text
findb/
|- backend/                  # FastAPI 後端套件與開發工具
|  |- app/                   # API、services、models、schemas、utils、static pages
|  |  |- api/v1/             # Source ingest、Serve query、Admin routers
|  |  |- services/normalize/ # 市場別 normalizers 與 mapping logic
|  |  |- models/             # canonical、raw、registry ORM models
|  |  |- schemas/            # Pydantic request/response models
|  |  `- static/             # static mount、generated data cache
|  |- migrations/            # Alembic migration scripts
|  |- configs/               # YAML configs，例如 partial_dump.yaml
|  |- tests/                 # async API/service integration tests 與 unit tests
|  |- scripts/               # dev.py、seed scripts、partial dump、cleanup、cache gen、render nginx confs
|  |- seed/                  # local development partial dump data
|  `- pyproject.toml         # uv deps + ruff/mypy/pytest settings
|- dashboard/                # TanStack Start 營運台；監控導入、DQ 與稽核查詢
|- fetcher/                  # Provider adapter、contract validation 與 delivery client；不得 import backend/ 或連 FinDB DB
|- contracts/                # 由 backend contract registry 確定性產生的 versioned JSON Schema
|- docs/                     # 現行架構、API、維運與 backlog；索引見 docs/README.md
|- infra/nginx/              # 生產環境 nginx 設定（HTTPS、Source allowlist、Serve API key 注入）
|- docker-compose.yml        # local app + postgres + pgadmin stack
|- docker-compose.prod.yml   # 生產環境 stack；serve/ingest/dispatcher/worker/RabbitMQ/Dashboard/nginx
`- Makefile                  # monorepo workflow shortcuts，包裝 backend/scripts/dev.py
```

## 資料層

| 層級                | 儲存位置                                                                                                                                                                                           | 保存規則                                                                      |
| ------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ----------------------------------------------------------------------------- |
| Raw                 | `raw.market_payload`，JSONB 原始 payload                                                                                                                                                           | 由 `RAW_RETENTION_ENABLED` 控制；預設啟用，期限設定為 `RAW_RETENTION_DAYS=30` |
| Canonical           | `instruments`、`instrument_identifiers`、`trading_calendar`、`market_data_eod`、`corporate_action`、`macro_series`、`macro_observation`、`roll_rule`、`futures_contract`、`futures_continuous_eod` | 長期保存                                                                      |
| Canonical（盤中）   | Canonical R2 的 Parquet 物件（1 分 K、逐筆成交），索引在 `intraday_partition`；見 `docs/architecture/intraday_storage.md`                                                                             | 長期保存                                                                      |
| Workflow / Registry | `dataset_registry`、`ingestion_attempt`、`ingestion_run`、`normalization_job`、`normalization_outbox`、`dq_issue`                                                                                  | 長期保存                                                                      |

## 主要流程

1. Source API 收到 contract/raw payload，依 `idempotency_key` 去重，原子寫入 raw、run、job 與 outbox。
2. Dispatcher 發布 outbox，RabbitMQ 將 delivery 交給 Celery worker。
3. Worker 僅依 versioned schema/version 路由 contract normalizer，執行 DQ 與 canonical upsert，更新 terminal state。
4. Serve API 只讀 canonical tables，回傳查詢結果與 pagination wrapper。

## 優先查看位置

| 任務                     | 位置                                                                                                                                                  | 備註                                                                                                                                                                                                     |
| ------------------------ | ----------------------------------------------------------------------------------------------------------------------------------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| App 啟動與生命週期       | `backend/app/main.py`                                                                                                                                 | FastAPI app、lifespan DB init、router mounts、health endpoints                                                                                                                                           |
| Source 寫入流程          | `backend/app/api/v1/source.py`                                                                                                                        | auth、idempotency、versioned contract ingestion 與 contract-only rerun                                                                                                                                   |
| Serve 查詢流程           | `backend/app/api/v1/serve.py`                                                                                                                         | read-only query endpoints、filters、pagination                                                                                                                                                           |
| Admin API                | `backend/app/api/v1/admin.py`                                                                                                                         | admin-only registry、run、raw payload 查詢與管理                                                                                                                                                         |
| API dependencies         | `backend/app/api/deps.py`                                                                                                                             | `verify_source_api_key`、`verify_serve_api_key`、client IP 取得、rate limiting；IP allowlist 由 nginx 負責                                                                                               |
| DB dependency            | `backend/app/dependencies.py`                                                                                                                         | async session injection                                                                                                                                                                                  |
| 設定                     | `backend/app/config.py`                                                                                                                               | 所有設定由 env 與 `get_settings()` 載入                                                                                                                                                                  |
| Ingestion orchestration  | `backend/app/services/ingestion.py`                                                                                                                   | dataset/provider scope validation、run lifecycle、contract-only rerun、`CONTRACT_NORMALIZER_MAP`                                                                                                         |
| Normalizer 基底          | `backend/app/services/normalize/base.py`                                                                                                              | `BaseNormalizer`，所有 normalizer 的基底                                                                                                                                                                 |
| 市場資料標準化           | `backend/app/services/normalize/`                                                                                                                     | 市場別 mapping、DQ checks、canonical writes                                                                                                                                                              |
| DQ 規則                  | `backend/app/services/dq/validators.py`                                                                                                               | `severity="error"` 會阻擋寫入，`warning` 不會                                                                                                                                                            |
| ORM/data model           | `backend/app/models/`                                                                                                                                 | raw schema、canonical tables、registry tables                                                                                                                                                            |
| API schemas              | `backend/app/schemas/`                                                                                                                                | request/response contracts                                                                                                                                                                               |
| Instrument cache         | `backend/app/services/instrument_cache.py` + `backend/scripts/generate_instrument_cache.py`                                                           | Admin 維護與 generated JSON cache；公開查詢頁為 Dashboard `/dashboard/lookup`                                                                                                                            |
| 營運 Dashboard           | `dashboard/`                                                                                                                                          | TanStack Start 前端；子目錄規則見 `dashboard/AGENTS.md`                                                                                                                                                  |
| 測試與 fixtures          | `backend/tests/` + `backend/tests/conftest.py`                                                                                                        | AsyncClient、ASGITransport、DB dependency overrides                                                                                                                                                      |
| Alembic migrations       | `backend/alembic.ini` + `backend/migrations/`                                                                                                         | schema-as-code；`init_db()` 只驗證 revision，不自動建表                                                                                                                                                  |
| 開發工作流               | `backend/scripts/dev.py` + `Makefile`                                                                                                                 | cross-platform local commands                                                                                                                                                                            |
| Partial dump tooling     | `backend/scripts/partial_dump.py` + `backend/configs/partial_dump.yaml`                                                                               | export/import partial production data for local dev                                                                                                                                                      |
| Seed upsert              | `backend/scripts/seed_upsert.py`                                                                                                                      | 將 partial dump CSVs 載入 local DB，支援 upsert/truncate                                                                                                                                                 |
| Instrument name backfill | `backend/scripts/backfill_instrument_names.py`（TW）+ `backend/scripts/backfill_world_names.py`（US/HK/CN/FX/indices）                                | 從 TWSE/TPEX、NASDAQ Trader、HKEX、Tencent 等公開來源補 `instruments.name` 與 `currency`；預設 dry-run，`--apply` 才寫入；TW backfill 支援 `--overwrite-existing` 清理舊版 Big5 解碼亂碼；皆為可重複執行 |
| Instrument routing 維護  | `backend/scripts/cleanup_stale_instruments.py`                                                                                                        | 清理舊 ingest 路由錯誤殘留的 instrument 紀錄（asset_class / market 錯放、重複等）                                                                                                                        |
| 緊急停止 controls        | `backend/scripts/emergency_stop_controls.py`                                                                                                          | 取代已退役 `FULL_MARKET_ENABLED` kill switch；預設 dry-run，`--apply` 才停止所有非 retired controls 並寫 audit；RDS snapshot restore 後須先執行                                                          |
| 文件                     | `docs/README.md`                                                                                                                                      | 唯一文件入口；只保存現行架構、契約、維運規則與未完成 backlog，歷史決策由 Git history 追溯                                                                                                                |
| Nginx 設定樣板           | `infra/nginx/nginx.conf`、`infra/nginx/source-allowlist.conf`、`infra/nginx/cloudflare-real-ip.conf`、`infra/nginx/serve-key.conf`                    | 生產 nginx 主設定與三段由 deploy workflow 渲染的子設定（Source allowlist、Cloudflare real-IP、Serve API key 注入）                                                                                       |
| Nginx render 腳本        | `backend/scripts/render_nginx_source_allowlist.py`、`backend/scripts/render_nginx_cloudflare_real_ip.py`、`backend/scripts/render_nginx_serve_key.py` | instance role 在 host 從 AWS 設定與 secrets 渲染 `*.conf`；本機為安全 fallback                                                                                                                     |
| CI/CD 流程               | `.github/workflows/findb-ci.yml`、`.github/workflows/findb-cd.yml`、`.github/workflows/fetcher-ci.yml`、`.github/workflows/fetcher-cd.yml`            | 兩環境共用 AWS 設定與部署流程，main-ref OIDC；production 人工 promotion staging accepted digests                                                                                                             |

## 子目錄指南

先套用本檔，再依工作目錄套用對應指南：

- `backend/AGENTS.md`：整個backend的API、models與normalize規則。
- `dashboard/AGENTS.md`：Dashboard開發規則。

若本檔與子目錄指南衝突，優先採用子目錄指南；若仍不確定，先詢問。

## 專案慣例

- 時間戳一律使用 UTC-aware datetime；使用 `app.utils.utc_now()` 與 `ensure_utc()`，ORM 欄位使用 `DateTime(timezone=True)`。
- 主鍵 UUID 使用 UUIDv7：`app.utils.uuid7()`；不得無明確需求改用 UUIDv4。
- DB access 一律 async：`AsyncSession`、`await`、明確 `commit()`。
- ORM 查詢使用 `select()`；raw SQL 必須包在 `sqlalchemy.text()`。
- Router handlers 保持薄層；business logic 放在 services。
- Source API 是 write-path ingest；Serve API 是 read-only query path。
- Pydantic v2 model 需要 ORM hydration 時使用 `from_attributes=True`。
- 環境身份以 `APP_ENVIRONMENT=local|staging|production` 為唯一正式輸入，須匹配已驗證 runtime/deployment；immutable `deployment_target` JSON／CLI 契約維持。schema-v4 單次部署（v3 兩段式協定已退役）與 rollback 下限見 `docs/operations/deployment.md`。
- secrets/config 一律經由 `app.config.Settings` 與 env 載入；不可 hardcode。
- Source provider names 正規化為穩定 lowercase，例如 `twelve_data`、`finlab`、`shioaji`。
- Dependencies 由 `uv` 管理，來源是 `backend/pyproject.toml` 與 `backend/uv.lock`。
- Schema 變更一律透過 Alembic migrations；runtime `init_db()` 只檢查 Alembic revision 與 required tables，不執行 `create_all()`。
- 後端保留 `/static` mount 供 generated instrument cache 使用；公開查詢頁位於 Dashboard 的 `/dashboard/lookup`。
- OpenAPI（`/openapi.json`、`/docs`）的每條 summary 與 description 一律英文在前、繁體中文在後，並列於同一份文件：description 的中文自成段落，接在全部英文段落之後（以空行分隔）；單行 summary 寫成 `English / 繁中`，每個路由都要明確設定 `summary=`。來源包含路由 `summary=`／`description=`、路由函式與 Pydantic model／Enum 的 docstring、`Field`／`Query`／`Path` 的 `description=` 與 `responses` 說明。Serve 的英文是外部 LLM agent 產生 tool 的依據，補中文時不改既有英文措辭。格式見 `backend/app/openapi_text.py`，`backend/tests/test_openapi_bilingual.py` 檢查整份文件。

## 專案反模式

- 新增或修改 OpenAPI summary／description 時只寫單一語言，或把中文放在英文之前。
- 在 Serve endpoints 加入寫入行為（`intraday_download_usage` 的下載額度記帳是唯一例外，不得擴及其他表）。
- 使用 naive datetime 或非 UTC timestamp。
- 未經明確需求使用 UUIDv4 作為 primary identifier。
- ingestion 寫入前跳過 dataset existence/registry checks。
- 將 DQ `severity="error"` 視為可寫入。
- 把大量 normalization 或 DB business logic 寫進 route handler。
- 直接回傳 raw ORM objects 而不經 schema shaping。
- 在 API error payload 洩漏 secrets、internal traces 或敏感設定。
- 繞過受保護 Source/Admin endpoints 的 API key dependencies。

## 專案特性

- Raw payload persistence 使用 PostgreSQL schema `raw`，核心 table 是 `raw.market_payload`。
- Normalizer routing 明確集中在 `backend/app/services/ingestion.py` 的 `CONTRACT_NORMALIZER_MAP`；缺少或不支援 schema/version 時一律 fail closed。
- Source API 只接受 versioned provider-neutral contracts；不提供 market-specific、provider-specific 或 `.../direct` compatibility routes。
- Daily acquisition 只有 Full market 一種 execution profile；Pilot profile 與 `FULL_MARKET_ENABLED` 已退役（migration `a7c3e1f9d2b4`）；現行 rollback 下限為 Backend migration `e28706e77614`（TWSE／TPEx）、Fetcher `fetcher-v0.1.62` 與 bundle v10（十八個 consumers；v8 加入 FinLab 盤中執行線、v9 加入 TWSE 與 TPEx、v10 讓每條執行線都有自己的 historical consumer；host preflight 只接受 v10），見 `docs/operations/deployment.md` 的「現行 rollback 下限」。Production 執行 Full daily；staging 平時 controls 停止，只在測試改動時一次啟動一個 provider；Twelve Data 兩環境共用同一帳號與 API key，staging 抓取直接消耗 production 配額。新抓取只受 scheduler control（Owner start／stop）與 Source 授權（credential scope、每日窗口、平台配額／account governor、資料驗證）約束；Owner start 只要求 published baseline；日曆缺少時依市場 `weekend_days` 預設（內建市場預設週六日休市；catalog `calendar_required` 的 feed 例外，缺日曆的日期等待重試），凍結 ready feeds 與 immutable exchange-local 首次日期。所有環境的新抓取不要求 readiness/enrollment/expiry/capacity proof。Maintenance（universe sync）只依 Source credential 綁定授權，首份 baseline 前即可執行。帳號 governor 保留用量與 cooldown，不設跨環境預算；舊 capacity history 不作新抓取 gate。Ingest 啟動不調整 controls，GET 唯讀；緊急停止全部 controls 使用 `backend/scripts/emergency_stop_controls.py`（預設 dry-run，任何 RDS snapshot restore 後須在啟動 Fetcher 前執行）；prepared frozen deliveries 可完成。`expected = data + no_data + missing + blocked + unavailable`，no_data 需 durable evidence（FactSet 港股缺列可引用 HKEX 官方日線同日的停牌紀錄）；unavailable 是供應商無法提供的已知情境（無 provider mapping、新掛牌尚未交易），不算受阻，plan 不缺其他成員即為完整；僅補首日後 gaps。操作見 `docs/operations/full_market.md`。
- Full market 使用 `backend/configs/provider_catalog.v1.json` 的二十四條 feeds（五條日線、HKEX 官方港股日線與 HSIL 恒指成分股名單、成分股變動兩條參考資料、FMP 港股、美股與美元指數三條指數日線、只走回補的 FMP 美股互補日線（`us_equity_fmp_eod`，補 Twelve Data 缺口，不在每日排程與 control 範圍內）、TWSE 加權指數與 TPEx 櫃買指數兩條官方指數日線、TWSE 與 TPEx 各兩張三大法人表（市場彙總與個股），FinLab 的 TW 股票／ETF 1 分 K 與逐筆共四條盤中 feed，加上 FinLab 的兩條每日面板表 feed（`tw_market_panel_early`、`tw_market_panel_late`，契約 `panel_table.v1`，成員是欄位字典 `backend/configs/panel_dictionary.v1.json` 的表）；盤中與面板 dataset 要等 Owner 手動更新名單、發布它自己的 baseline 後才會納入抓取）與單一 `findb-fetch-runtime` CLI（`--execution-profile` 只接受 `full_market`）；每 provider 部署 `findb-full-market-*` 與 `findb-historical-*` 兩個 consumers，FinLab 另有盤中執行線的 `findb-full-market-intraday-finlab` 與 `findb-historical-intraday-finlab`（共十八個 consumers；四條盤中 feed 在 `intraday` lane，日 K 與面板表在 `default`，historical 跟著 feed 的 lane），共用同環境 account governor。Backend 消費生成 metadata 並發布 Source execution-config；Fetcher 每輪讀取 Backend 排程快照，image 只含非排程 descriptors 與 bootstrap；API 失敗停止新日期規劃，既有 prepared recovery 與 historical 不依賴新快照。Shioaji 已退出 Source scope 與 execution catalog；兩條 TW 分 K dataset 仍 active 供歷史查詢，credentials 撤銷、controls retired，既有 canonical、raw（依原 TTL）、plans、work、receipts 與 archive 證據保留。Daily plan 凍結完整 published cohort，期貨保留 product／contract 的 sessions；成員凍結。API 的 `execution_profile` 參數只接受 `full_market`。新增 feed 須同步 schema、fixtures 與 Source → raw → queue → canonical → Serve 驗收。
- Instrument lookup data 可產生為`backend/app/static/data/instruments.json`；不再產生macro cache，generated cache不是source-of-truth data。
- 生產環境 nginx 透過 `infra/nginx/serve-key.conf`（由 `backend/scripts/render_nginx_serve_key.py` 在 deploy workflow 渲染）以 exact-host Referer regex 比對，對 Dashboard `/dashboard/lookup` 觸發的 `/api/v1/serve/*` 請求自動注入 `X-API-Key`；其它來源仍 passthrough 使用者帶入的 header。
- Source allowlist、Cloudflare real-IP、Serve key 注入三組 `*.conf` 都是 deploy time 渲染；本機開發不會跑 nginx，FastAPI 自身只負責 API key、rate limit、ingest 邏輯。
- Test suite 大量使用 async fixtures、ASGITransport 與 dependency overrides。
- Rate limit state 在測試間會自動 reset。

## 新增 Normalizer

1. 在 `backend/app/schemas/ingress.py` 定義 provider-neutral versioned request schema，並發布 deterministic JSON Schema artifact。
2. 在 `backend/app/services/normalize/contracts.py` 建立 `BaseNormalizer` subclass，實作 contract mapping 與 DQ/canonical 寫入。
3. 從 `backend/app/services/normalize/__init__.py` export，並在 `backend/app/services/ingestion.py` 的 `CONTRACT_NORMALIZER_MAP` 依 schema/version 註冊。
4. 在 `backend/scripts/seed_data.py` 新增具 `allowed_sources`、defaults 與 delivery policy 的 dataset definition。
5. 在 ingress contract、canonical ingest 與市場別 test file 新增 schema、routing、rerun、DQ 與 persistence 測試。

## 安全性

- Source API：需要 DB-backed Source client 的 `X-API-Key` header。
- Admin API：需要具名 user session、DB-backed Admin machine key，或僅供復原的 break-glass key。
- Serve API：auth 可選，由 `SERVE_REQUIRE_AUTH` 控制；即使啟用 auth，Serve layer 仍必須保持唯讀。
- IP allowlist：`SOURCE_ALLOWLIST_CIDRS` 是 CIDR comma-separated list，只由 deploy 渲染成 nginx 的 `source-allowlist.conf`（loopback 一律加入），保護經 nginx 的 `/api/v1/source/*`；FastAPI 不讀取此設定、不做 CIDR 比對，直連 ingest 不受 allowlist 保護。
- Rate limiting：in-process，keyed by API key + client IP；process restart 後狀態會重置。

## 測試環境

- 任何修改交付前，必須完整執行全專案的 format check、lint check、type check；若包含程式碼或
  workflow 變動，另須執行與影響範圍相符的測試；修正既有測試失敗時，至少重跑原失敗測試與
  相關 test suite。靜態檢查不能取代測試執行；若受環境限制無法執行，必須明確記錄未執行項目
  與原因，不得宣稱測試通過。
- 預設測試連線設定是 `postgresql+asyncpg://findb:findb@localhost:5435/findb_test`，可用
  `TEST_DATABASE_URL` 覆蓋；只使用其 server、credentials 與連線選項，不修改指定基底 DB。
- `backend/tests/conftest.py` 為每個 pytest session／xdist worker 建立唯一的暫存 ORM database；
  schema 建立一次，結束時只刪除該 session 自行建立的 DB。帳號需具有 `CREATEDB` 權限。
- 一般測試以外層 transaction rollback 隔離；直接要求 `test_engine` 的測試則在結束後
  以 DELETE 清空該 session 專屬 DB 的 ORM tables 並重設 sequences。Migration tests 繼續使用各自的 immutable templates／clones。
- 並行與失敗清理驗證、環境限制見 `docs/operations/testing.md`。
- 測試 fixture 會在需要時建立 DB-backed Source/Admin credentials；`DEBUG=true`。
- Repo-wide preferred test runner 是 `pnpm test` 或 `make test`，會涵蓋 contracts、Backend、
  Fetcher、Infra 與 Dashboard 的 unit／browser／e2e 測試；只跑 Backend 時使用
  `pnpm test:backend` 或 `make test-backend`，會先確保 DB container 已啟動。
- Backend runner 的非 migration tests 預設使用兩個 xdist workers 與 worksteal，migration
  tests 另以序列 session 執行；`test-db --workers 0` 可切回序列。`pnpm test:infra` 同樣使用
  Backend pytest 的兩個 workers，無 PostgreSQL dependency。`pnpm test:fetcher` 也使用兩個 xdist
  workers。直接 pytest 不隱含平行 flags。
- `pnpm test:parallel`／`make test-parallel` 同時執行 `pnpm test` 的全部層級（contracts、Backend、
  migration、Infra、Fetcher、Dashboard unit／browser／e2e），各套件輸出寫入各自的 log，只印出失敗套件
  的輸出與總表。`--workers`（Backend、Infra 與 Fetcher 各自的 worker 數，預設 2）與 `--jobs`（同時執行的套件數）
  控制 CPU 負載，`--only`／`--skip` 選擇套件；已啟動測試 PostgreSQL 時可加 `--no-start-db`。
  實測耗時與負載見 `docs/operations/testing.md`。
- `pnpm check`／`make check` 僅執行全 repo 的 lint、type check 與 format check；改動完成後及
  commit 前必須執行。Git pre-commit 與 pre-push 皆只執行 `check`，不執行測試。

## 常用命令

```bash
# 安裝 dependencies
pnpm setup

# local development
make up        # migrate + seed + build + 完整啟動
make start     # Docker daemon 重啟後，以既有 images 完整啟動
make restart   # 完整停止並重啟核心 containers
make down

# iteration
make build
make migrate
make seed
make up-server
make up-db

# seed local DB from partial dump
uv --directory backend run python scripts/dev.py seed-upsert
uv --directory backend run python scripts/dev.py seed-upsert --truncate

# verification (check 不包含 tests 或 build)
make format
make check
make test

# Git hooks 安裝與手動執行
pnpm setup:hooks
pnpm hook:pre-commit
pnpm hook:pre-push

# direct quality commands
uv --directory backend run ruff format app tests scripts migrations
uv --directory backend run ruff check app tests scripts migrations
uv --directory backend run mypy app

# tests
pnpm test
pnpm test:parallel
pnpm test:parallel --workers 4
pnpm test:backend
pnpm test:fetcher
pnpm test:infra
pnpm test:dashboard
uv --directory backend run pytest
uv --directory backend run pytest tests/test_source_routes.py tests/test_canonical_ingest_api.py
uv --directory backend run pytest tests/test_canonical_ingest_api.py::test_unknown_contract_schema_returns_404
uv --directory backend run pytest -k "market_eod or market_minute"
uv --directory backend run pytest --cov=app
uv --directory backend run python scripts/dev.py test-db
uv --directory backend run python scripts/dev.py test-db --workers 0

# dashboard
pnpm dev:dashboard
pnpm container:dashboard
pnpm check:dashboard
pnpm test:dashboard
pnpm test:dashboard:unit
pnpm test:dashboard:browser
pnpm test:dashboard:e2e
pnpm build:dashboard
make dashboard-install
make dashboard-dev
make dashboard-test
make dashboard-check
make dashboard-build

# Alembic
uv --directory backend run alembic current
uv --directory backend run alembic upgrade head
uv --directory backend run alembic revision --autogenerate -m "describe change"
uv --directory backend run alembic downgrade -1
```

## 基礎設施

| Container                           | 說明                                           | Port                            |
| ----------------------------------- | ---------------------------------------------- | ------------------------------- |
| `findb-app`                         | 本機 `APP_ROLE=all` FastAPI app                | `8080` by default               |
| `findb-postgres`                    | PostgreSQL 16                                  | host `5435` -> container `5432` |
| `findb-rabbitmq`                    | 本機 durable delivery broker                   | container network only          |
| `findb-dashboard`                   | 本機 Dashboard（TanStack Start）               | `3333`                          |
| `findb-dispatcher` / `findb-worker` | 本機 outbox dispatcher 與 normalization worker | n/a                             |
| `findb-raw-cleanup`                 | daily raw TTL 與暫存副本清理，profile: `tools` | n/a                             |
| `findb-pgadmin`                     | pgAdmin UI，profile: `tools`                   | `5056` -> `80`                  |

App container 連線 DB 使用 `db:5432`；local host 連線 DB 使用 `localhost:5435`。
Production 不使用 `findb-app` 單一角色，而是依 `docker-compose.prod.yml` 拆為
`serve`、`ingest`、`dispatcher` 與 `worker`。

## Git 行為

- 禁止在本地 merge `main`；需要整合時提 PR。
- 永遠禁止使用 `--no-verify`。
- 分支命名格式：`<type>/<summary-kebab-case>`，例如 `feat/platform-command-split`、`fix/auth-refresh-bug`。
- commit 訊息格式：`<type>: <summary>`，例如 `feat: split package scripts by platform`、`fix: guard renderer process access`。
- 發 PR 時，PR 標題、描述、變更摘要與測試說明使用繁體中文。
- `type` 建議使用：`feat`、`fix`、`refactor`、`docs`、`test`、`chore`、`build`、`ci`。

## 維護原則

- 本檔保持 repo-level 高階指南；domain/module 細節放在最接近的子目錄 `AGENTS.md`。
- 更新本檔時先確認內容符合目前 repo 結構、Makefile、scripts、tests 與 Docker 設定。
- `docs/dev/`只保存未完成的開發文件。功能完成時，必須在同一個PR將仍有效的架構、契約、
  API與維運知識整併至`docs/`對應的現行文件，並移除完成的開發文件與backlog項目；不建立
  archive，歷史由Git追溯。
- 若從其他 agent 文件整併內容，移除重複並修正過期資訊；遇到實質衝突先詢問再合併。
