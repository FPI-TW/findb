# FinDB Fetcher

Fetcher 是獨立 application，不 import Backend、不連 FinDB DB；透過受保護 Source API 交付 versioned contracts。
環境身份由 `APP_ENVIRONMENT=local|staging|production` 載入，須符合 manifest 的 deployment_target。

## 現行九條 feeds

| Provider | Datasets |
| --- | --- |
| Twelve Data | `us_equity_eod`（只走回補，補 FMP 美股日線沒有的標的） |
| FMP | `us_equity_fmp_eod`（美股個股日線的每日來源，`equity` lane）與三條指數日線 |
| FactSet | `hk_equity_eod` |
| FinLab | `tw_equity_eod`、`tw_etf_eod`；盤中 `tw_equity_bar_1m`、`tw_etf_bar_1m`、`tw_equity_tick`、`tw_etf_tick` |
| TAIFEX | `tw_futures_eod` |

唯一 daily recurring runtime 是 `findb-fetch-runtime`，execution profile 只有 `full_market`；
`--execution-profile` 僅為相容保留，傳入其他值（含已退役的 `pilot`）會直接拒絕（exit 2）。
Daily runtime 使用 published universe、calendar、provider adapters、Raw R2、Source 與 retry/catchup 流程；
plan 建立後凍結，重試、重啟、補抓及 universe 發布不得改寫它。歷史回補另由 historical consumers 執行。

兩環境每個 provider 的每條執行線（lane）安裝一個 daily `full_market` consumer 與一個獨立 historical consumer
（FinLab 另有 `intraday` lane 的兩個，FMP 另有 `equity` lane 的兩個）。Twelve Data 沒有每日 feed，它的 daily consumer
只維持 control 心跳並結清佇列裡還屬於它的工作。
新抓取只受 Backend scheduler control（`full_market_<provider>_v1`）與 Source acquisition authorization 管控；
沒有本機 enable flag。部署只接受 stopped controls；Owner 操作啟停。同環境 consumers 共用帳號 governor。
provider-specific scheduler、Twelve Data one-shot、FinLab／Shioaji smoke 與 TAIFEX pilot 等舊 CLI 已移除；
Shioaji Fetcher runtime 已退役，Backend 已停止新回補申請，
歷史 scope／credentials 與資源清理仍見 [退役狀態](../docs/operations/production.md#shioaji-backend-退役部署基準)。`PROVIDER_WORK_REQUIRED` 缺省 true，明確 false 拒絕啟動。
所有新 I/O 與 prepared delivery 須持有 provider-work owner；缺少 attestation 不能 claim。
現有環境升級前依 [切換程序](../docs/operations/deployment.md#provider-work-切換) 排空與備份。
原 checkpoint、prepared bytes、receipts、budgets 與 cooldown 不會刪除或重設。

## 開發

以下本機命令皆從 `fetcher/` 執行。首次設定時，將 `.env.example` 複製為被 Git 忽略的
`.env`，再填入當前 provider 的 credentials 與專用 Source key：

```bash
cd fetcher
cp .env.example .env
uv sync --frozen
uv run pytest
uv run ruff check .
uv run ruff format --check .
uv run mypy src
```

本機 `.env` 的 `FETCHER_ACCOUNT_STATE_PATH=.state/account/governor.sqlite3` 解析為
`fetcher/.state/account/governor.sqlite3`；一般使用者可建立此目錄。所有 providers 的
daily、maintenance 與 historical 命令均須載入同一份 `.env`、使用此共用 durable
ledger。Checkpoint 可各自隔離；重啟或更新 credentials 不得清除 account pins、既有用量、
unknown liability 或 cooldown。Consumer 角色（`FETCHER_CONSUMER_PROFILE`）由各 CLI 自行設定。
若從其他工作目錄啟動，將 `FETCHER_ACCOUNT_STATE_PATH` 設為該既有檔案的絕對路徑，
並一併調整 contracts／schedule／checkpoint 的相對路徑；不要只沿用同一個相對路徑字串。

既有 `.env` 不會因更新範本而自動新增此設定。升級前先停止所有使用該 ledger 的 consumers，
確認曾使用的 governor 路徑（包括舊 `/private/tmp` 範例或 `/var/lib/findb-account/`）；
若已存在 ledger，所有本機命令應明確沿用其絕對路徑。需要搬遷時，先備份並以 SQLite
一致性備份完整移轉至使用者可寫的固定位置，再讓全部 consumers 同時切換；保留 pins、
debt、cooldown 與相關 allocation，不能以空白新檔取代已知 ledger。首次且確定無既有
ledger 時才使用範本的新路徑。本機 `.env` 僅供 local，staging／production 繼續使用各自
部署設定與 durable mounts；未明確設定路徑的 deployed fallback 維持 `/var/lib/findb-account/governor.sqlite3`。

FinLab、FactSet images 的預設命令均為 `findb-fetch-runtime --help`；
不帶覆寫命令啟動時只印出 help 並 exit 0，不載入 credentials 或抓取資料。CI 直接執行 image
預設命令，另驗證正式 runtime／historical CLI 與 optional SDK 隔離。

Image 只安裝 `findb-fetch-runtime`（與部署仍使用的別名 `findb-fetch-full-market`）、
`findb-fetch-historical-backfill`、`findb-fetch-backfill-plan` 與 `findb-fetch-retired-purge`；
舊 scheduler／smoke／staging／TAIFEX pilot／Twelve Data one-shot 命令已移除。
新抓取與 frozen delivery 恢復統一經現行 queue runtime。

從 repository root 建置：

```bash
docker build -f fetcher/Dockerfile -t findb-fetcher:local .
```

## Provider raw storage（Cloudflare R2）

Twelve Data 保存 exact HTTP bytes；FinLab 保存 deterministic SDK bundle；TAIFEX 保存官方 report 及 checksum manifest。各 provider 都在 Source delivery 前完成 raw-first persistence，
並以 `source_raw_ref` 與 `source_raw_sha256` 成對傳遞。

執行順序固定為：bounded provider fetch → R2 raw write → mapping/contract validation →
prepared request → Source delivery/terminal wait。R2 object key 由 dataset、source symbol
hash 與 content SHA-256 確定性產生；只傳 credential-free `r2://account-id/bucket/key`。
JSON payload使用`.json`與`application/json`；TAIFEX歷史報表保留原始CP950 bytes，使用`.csv`與
`text/csv; charset=big5`。既有immutable refs不改寫，新物件依實際格式建立。
Staging 與 production 的 raw object lifecycle 為 90 天。Bucket lock 的適用範圍見
[Raw retention](../docs/operations/data_maintenance.md#raw-retention)。
TAIFEX 同一日報表只寫一個內容定址物件，所有成員共用同一 `source_raw_ref`。

## Provider adapters

`findb_fetcher.provider_adapters` 是 Full daily 的 provider 邊界，每個 provider 一個模組，由
`adapter_for(provider)` 建立。`FullMarketRuntime` 保留工作所有權、account governor 與配額、
raw persistence（`_persist` 的 identity 檢查）、Source 協定、checkpoint、重試與 `full:` idempotency
identity；adapter 只透過明確的 context 取得這些能力，不讀 plan、part、owner 或 state，因此
historical runner 可用自己的 context 呼叫同一個 `acquire`。

| 介面 | 職責 |
| --- | --- |
| `build_universe(feeds, UniverseContext) -> {dataset: UniverseSnapshot}` | 抓官方名單、對照 provider catalogue，回傳 effective date、members 與官方 evidence bytes；runtime 負責持久化 evidence 與提交 Source |
| `catalogue_request`、`catalogue_rows`、`catalogue_evidence_dataset` | 選用（`catalogue_datasets`）：HTTP provider catalogue 的 request 與解析；runtime 以 adapter 宣告的 `catalogue_journal` 治理、journal 與重放 |
| `acquire(member, AcquisitionContext) -> AcquisitionResult` | 抓取一個成員並映射成 contract request 與其 raw object，或回傳 no_trade evidence；不呼叫 Source |
| `acquire_batch(members, BatchContext)`、`batch_status(evidence)` | 選用（`batch = True`）：一次原生查詢整個 cohort 再逐成員交付 |
| `dated_universe(day, AcquisitionContext) -> DatedUniverse` | 選用（catalog `universe_mode: dated` 的 feed 必須實作）：Source 要求時以當日觀察建立 universe；`dated` feed 不排 maintenance |
| `classify(exc, phase) -> ProviderFailure` | 把 provider 例外分成 `member`、`round_retry`、`work_failed`、`quota_wait` 或 `passthrough` |
| `diagnostic(exc)` | provider 例外的有界診斷欄位，不含 provider 原文 |
| `reset()`、`close()` | 清除每輪原生快取（ownership 可能轉移時）、關閉 client |

`AcquisitionContext` 提供 dataset、trade date、單一觀察時間 `fetched_at`、feed、delivery metadata、
packaged catalog 的 contract（schema id 與 current version，不寫死在 adapter）、平台 limits、HTTP client，
以及 `persist`、`observe_response`、`rate_limited`、`snapshot` 四個 runtime callable；共用一張表的
provider（FinLab）另取得凍結 cohort。`UniverseContext` 提供 Source 授權的 dataset 範圍、單一觀察時間、
Source 發布的 feed 時區，以及 governed snapshot／catalogue、persist、byte accounting、limits 重讀與
SDK pacing callable，另有 runtime 的 governed HTTP client（`http`），供需要帳號金鑰讀名單的 provider（FMP 指數清單）使用，以及 Source 發布的
`target_date_lags`（image 內的 descriptors 不含排程；FMP 美股組以此把名單生效日定為前一個紐約日）。官方 snapshot URL 對應的 raw dataset 由 `full_market_universe.official_snapshot_dataset`
決定。

Runtime 主流程不判斷 provider 名稱；`load_readiness` 的 FinLab response 上限屬 provider metadata 邊界
（#399），不在 adapter 內。

`classify` 依 phase（`member` 成員迴圈、`round` daily 輪次、`maintenance` universe refresh）回傳：

| Kind | Runtime 處理 |
| --- | --- |
| `member` | 回報該成員，同輪繼續；`no_data=True` 計入成員 no-data 預算與 breaker |
| `round_retry` | 回報該成員並結束本輪；帶 `wait="publication"` 時等待 provider 發布 target date，`wait="outage"` 時為所有成員共用的報表中斷，不扣成員預算、受 `outage_retry_seconds` 限制 |
| `work_failed` | 輪次層級的確定性失敗，settle failed |
| `quota_wait` | provider 帳號限流：account cooldown、回報 `rate_limited` 並結束本輪 |
| `passthrough` | 不是該 provider 的例外，沿用 runtime 對該 phase 的預設處理 |

輪次與 maintenance 的 failure code 由 runtime 依分類產生：`http=True` 時為
`DAILY_PROVIDER_HTTP_<status>`／`MAINTENANCE_HTTP_<status>`，否則 daily 為
`DAILY_PROVIDER_UNAVAILABLE`／`DAILY_PROVIDER_REJECTED`、maintenance 為 adapter 提供的 `code`。

FactSet 保留 `acquire_batch`：一個 cohort 只做一次 fenced 原生查詢，`FactSetEOD` 以
`factset-eod:snapshot`／`factset-eod:receipt:*` journal 重放而不再查詢；拆成逐成員抓取會使查詢數乘上
cohort 大小，並破壞既有 journal key 的重放。freeze、checkpoint 與日曆修復判斷仍由 runtime 的
`_deliver_batch_plan` 負責。

`tests/test_provider_adapter_golden.py` 以固定原生輸入與時鐘鎖定四個 provider 的 prepared body、
idempotency key、R2 物件、Source outcome 與成員結算（`tests/fixtures/provider_adapter_golden.json`）；
`tests/test_provider_universe_golden.py` 鎖定 universe refresh 的 Source body 與 R2 物件
（`tests/fixtures/provider_universe_golden.json`）。改動 adapter 時這些 golden 必須維持不變；只有刻意的
contract 變更才以 `FINDB_UPDATE_GOLDEN=1` 重產。

### 新增 provider 步驟

Fetcher 端只新增模組與註冊，不修改 runtime 的分支或 `except`：

1. Backend `backend/configs/provider_catalog.v1.json` 加入 feed、contract 與 delivery slot，重新產生
   Fetcher metadata；`execution_config._IMPLEMENTED_ADAPTERS` 加入 `(provider, dataset_key)`。
2. `providers/<provider>.py` 放原生 client、bounded response 與 contract mapping（historical 共用）。
3. `provider_adapters/<provider>.py` 繼承 `ProviderAdapter`：實作 `build_universe` 與 `acquire`（或
   `batch = True` 加 `acquire_batch`）；catalog `universe_mode` 為 `dated` 時實作 `dated_universe`；需要時宣告 `shared_response_prefix`、
   `outage_retry_seconds`、`catalogue_datasets`。時區、slot、contract 版本一律從 context 取得。
4. `classify(exc, phase)` 為該 provider 的每個例外在 `member`、`round`、`maintenance` 三個 phase
   回傳分類，其餘一律 `PASSTHROUGH`；`diagnostic` 只回傳有界欄位。
5. 在 `provider_adapters/__init__.py` 的 `ADAPTERS` 註冊。
6. 測試：在 `tests/test_provider_adapters.py` 補分類表與只依 context 的抓取（feed 取自
   `tests/fixtures/execution_config.v1.json`），並在兩個 golden 檔新增該 provider 的情境
   （只產生新 key）。
7. 平台 limits、account governor declaration、部署 inventory 與 provider-work 必要條件見
   [新增 provider 的必要條件](../docs/architecture/provider_work.md#新增-provider-的必要條件)。

## Runtime 設定

| 變數 | 必填 | 用途 |
| --- | --- | --- |
| `PROVIDER_WORK_REQUIRED` | 否 | 缺省 `true`；明確 `false` 拒絕啟動，所有 providers 須使用 queue owner |
| `SOURCE_API_URL` | 是 | FinDB Source API HTTPS origin |
| `SOURCE_CLIENT_KEY` | 是 | 當前 provider 專用 DB-backed Source client key |
| `FETCHER_CONTRACTS_DIR` | 否 | Contract manifest 目錄（container 預設 `/app/contracts`） |
| `--state-path` | 部署是 | 各 provider（每條執行線）的獨立 durable SQLite checkpoint 檔案；未指定時為 `/var/lib/findb-full-market/state-<provider>.sqlite3`，非 default lane 為 `state-<provider>-<lane>.sqlite3` |
| `--lane` | 否 | Full consumer 的執行線，缺省 `default`；只接受該 provider 在 packaged descriptors 中的 lane，見 [執行線](../docs/architecture/provider_work.md#權威範圍與排序) |
| `FETCHER_ACCOUNT_STATE_PATH` | 本機新抓取是 | 全 providers／daily／maintenance／historical 共用 durable account governor；本機範本從 `fetcher/` 使用 `.state/account/governor.sqlite3` |
| `FINLAB_API_TOKEN` | FinLab 是 | FinLab headless SDK token |
| `TWELVE_DATA_API_KEY` | Twelve Data 是 | Twelve Data runtime secret |
| `FMP_API_KEY` | FMP 是 | FMP runtime secret；只放在 `apikey` header |
| `CLOUDFLARE_R2_ACCOUNT_ID` | delivery/scheduler 是 | Cloudflare account ID |
| `CLOUDFLARE_R2_RAW_BUCKET` | delivery/scheduler 是 | Fetcher-owned private raw bucket |
| `CLOUDFLARE_R2_RAW_ACCESS_KEY_ID` | delivery/scheduler 是 | Raw bucket R2 access key |
| `CLOUDFLARE_R2_RAW_SECRET_ACCESS_KEY` | delivery/scheduler 是 | Raw bucket R2 secret |

每個 provider 使用自己的 Source key、credentials、container 與 state。Secrets 只從
該環境的 AWS Secrets Manager，由 instance role 載入，不進 log、contract、raw payload 或
Dashboard client bundle。

## 排程與持久化

`configs/full_market.<target>.v1.json` 由 Backend 共用 feed catalog 產生，環境間只有 target 不同。
首次啟動需 published baseline 與完整 published calendar；不要求 capacity readiness 證據。
獨立 checkpoint 綁定 `full_market` execution profile；已綁定退役 `pilot` 的 checkpoint 一律拒絕沿用。
Daily plan API 未指定 profile 的舊 caller 仍表示 full market；本 runtime 一律明確帶入。
canonical 更新的持久化寫入證據按 plan 保留，後續寫入不會讓已完成計畫倒退。

已設定 account state 的 consumers 共用 durable governor，沿用既有
account ID 或使用 credential fingerprint；不設跨環境分配、所有行情的日請求預算、deadline capacity proof
或 enrolled response bounds。只套用 Twelve Data 1597 credits／分鐘、FinLab API 每日 5000 MB；TAIFEX 為公開 OpenAPI，以 429 cooldown 處理。
首次升級以可用的舊 allocation account ID 建立持久化對照；完成 pin 後，證據檔變動不重設
ledger。Twelve Data fingerprint 跟隨 provider config 去除 credential 前後空白；FinLab SDK（固定 2.3.11）
的 gateway、identity 與 allocation 比對一致使用 `credential.strip()[:64]`，符合 SDK
`login(token)`／`get_token` 的前 64 字元選取。非空白長 token 的後綴不代表另一帳號，
同一有效 credential 的格式變動沿用已 pin 的用量、配額與 cooldown。所有 SDK 入口依實際傳入的 key 綁定 account，顯式 key 不受其他
environment key 覆蓋；FinLab 保留明確提供與 SDK 等值 installed token 的 raw、舊去空白、
新 SDK 等值 fingerprints，proven pins 以 literal allocation prefix 冪等合併已知 debt／cooldown。若首次 pin 前 allocation 遺失、損壞或缺少可用 account ID，無法辨識舊 ledger，
則使用 credential fingerprint 與平台實際配額，保留原匿名用量／cooldown 供稽核。
此例外接受舊用量與 cooldown 無法接續的風險，不猜測合併舊債務；升級前保留 allocation
與 governor 可維持接續。並行 pin／merge 使用 identity mutex、排序 account locks 與短 SQLite transaction。
FinLab 用量以平台 SDK API 為權威，detached bytes 不代表 network usage。Source API 自行執行 DB-backed key rate limit 與 429。
Twelve Data HTTP transport boundary 同樣使用 client 的實際 config key，環境 key 不得改寫帳號
lock／debt／cooldown。FinLab SDK 的 `login(token)` 只修改 process-global token，所有 gateways
以 process-wide SDK lock 保護 token 選取至 `data.get` 完成與 durable finalization；SDK lock
先於 account lock，拒絕授權釋放 lock，同 thread recursive dispatch 明確拒絕。
Account identity 在 login 前建立，結束 scope 還原 SDK 修改的 token environment，避免污染
installed allocation 身份；`from_env` 與 central identity 使用同一 SDK scope 的 installed
environment 快照。其他 thread 等待還原完成，同 thread authorization／finalization callback
讀取 scope 前的 installed token，避免重入鎖造成 deadlock；此還原不重設 governor 用量或 cooldown。
已 pin 的 identity callback 僅在全部已知 fingerprints 都指向同一 target 時唯讀回傳；
持有 account lock 時若仍需建立／合併 pins，明確拒絕，離開 operation 後才可執行 merge。
外部 account lock 內不允許巢狀 SDK dispatch；snapshot 不等待 SDK lock，busy 時拒絕以維持鎖順序。
Governor rollback inspection 也計入跨 UTC 換日仍有效的 unknown rolling login liability。

不因重啟或升級重設；首次 pin 無法辨識舊 ledger 的例外與風險見上文。
舊 capacity violation 不再封鎖新抓取；HTTP identity encoding、Content-Length、串流大小、
SDK／IPC／R2 bounds、schema 與 provenance 驗證保留。不合法 response 不建立成功 raw 或 prepared body。
FinLab 對 dataset/date 取得五個 OHLCV 欄位，再投影成各商品 bundle，成功 cache 供商品共用。

TAIFEX 保留 `TX/MTX/TMF/TE/TF` 實際月／週代碼，排除含 `/` 的價差合約，保留一般／盤後及
官方 attribution date、各時段 volume；不推算 expiry date、不產生 continuous series，也不以
相鄰時段差額合成成交量。實際 W1–W5 或 F1–F5 週別均照來源保存。官方一般時段為 08:45–13:45，到期日 13:30，
盤後為 15:00–翌日 05:00；manifest 的 17:00 是報表擷取 trigger。盤後 `NULL` settlement/OI
保持 null；OHLC（含 close）與 volume 缺漏也不補造。有 settlement／OI（含明確 0）、
部分 OHLC 或正成交量的 observation 交付 canonical。只有所有行情欄位缺漏且官方 volume
明確為 0 才提交具 raw evidence 的 `no_trade`；volume 未知的空行情保持 blocked。
Catchup 使用 TAIFEX 官方 CSV
逐 product、逐日查詢並核對實際日期；latest API 不匹配目標日期時不冒充歷史結果。

只建立 activation date 起、Serve 完整 published calendar 中實際開市日的 plan；以當期 deadline
優先；最新計畫的 mapping/manual 缺口不會阻擋較早獨立工作，帳號 quota 耗盡或停止控制
才結束當輪 acquisition。每個日期先透過 Source scoped 日期查詢恢復既有 frozen plan，
即使同日新 release 已發布或本機 state 重建，仍保留原 release、members 與 work item identity。新增 catchup 使用
`universes?as_of=<date>` 對應當日生效名單。EOD 成功資料使用 incremental，minute 使用穩定
snapshot/sequence identity；每次 request 限單商品、15,000 rows 與小於 1 MiB 本文。
Source plan 的完成狀態必須經 canonical 查核，queued run 不能視為完成。

空 provider 回應、rate limit 與 source error 都屬 unresolved/blocked，不自動變成 no-data；mapping gap 在 Source
plan 統計中是 unavailable，plan 不缺其他成員即完整。僅具日期、商品、session、URL/checksum、觀察時間及實質來源片段的 halted/no-trade
證據可以完成 no-data。TAIFEX 明確零 volume 且無成交價會附官方 report 證據提交 no-trade；Twelve Data 美股成員用完
最後一次 no-data 重試時，若 Nasdaq 停牌清單列出交易日前已停牌且未復牌，附該筆停牌提交 halted；
其他未能提供來源證據的商品保持缺口。八次無法恢復的 acquisition/source failure、mapping gap
或 normalization failure 轉 manual，`--health` 保留 unresolved、late 及 manual-required，交由
營運人員核實處置，不跳過後將整份 plan 宣稱完成。Health 以各原因的筆數回報失敗成員，只附少量範例；
cycle 的 health log 有單行上限且內容不變時不逐輪重複，規則見 `docs/operations/full_market.md`。

## 部署與驗收

AWS 設定、首次切換備份／drain、immutable acceptance 與 rollback 下限見
[部署文件](../docs/operations/deployment.md)；Owner 操作與缺漏判定見
[Full market runbook](../docs/operations/full_market.md)。
兩環境使用相同部署健康 gate，native provider 抓取不是日常部署 gate。
七條 feeds 的 fixtures 驗證與真實 provider／R2 驗收分開記錄，尚未解決的 native 問題保留 backlog。

### Twelve Data 日期邊界

`TwelveDataClient.fetch_daily` 的 `start_date`／`end_date` 都是包含當日的交易所本地日期。
Client 統一將上界編碼成隔日午夜；scheduler、人工回補與 daily full market runtime
不得另加一天。無法表示隔日的 `date.max` 在發出請求前拒絕。
CLI、universe 與 scheduler/runtime 的 canonical mapping 只納入要求的日期範圍；
Raw R2 保留完整原始 HTTP bytes，即使 provider 回傳額外日期也不改寫原始證據。
空回應或範圍內無資料仍按既有錯誤／重試規則處理，不直接標示成功或 no_data。

## Historical execution metadata

四個 historical runners 與 `findb-fetch-backfill-plan` 使用 package 內的
`data/execution_descriptors.v1.json`，不讀 daily／full-market 排程檔或 Source execution-config。
`findb-fetch-historical-backfill --provider ... --check` 驗證 bootstrap 與 metadata，沒有外部抓取。
成員一律來自 Backend 凍結的 cohort，沒有打包的靜態 universe；Backend request／lease、
calendar snapshot、cutoff 與 acquisition authorization 決定是否合法。

Planner 不讀任何 universe 檔：逐成員 feed 的呼叫數與筆數以 Admin preview 回傳的每日成員數估算，
缺少成員數時拒絕估算。`--universe-file` 與 `FETCHER_FINLAB_UNIVERSE_FILE` 已移除。
新 historical delivery 的 `scheduled_for` 使用 request 交易日 UTC 00:00 作日期標記；舊 prepared
bytes、job key、attempt 與 frozen members 不改寫。操作與分階段部署見
[historical runbook](../docs/operations/data_maintenance.md#production-universe與historical-backfill)。

## TAIFEX historical backfill

`findb-fetch-historical-backfill --provider taifex --run-forever` 消費 Admin 核准的逐日工作，
使用共用 `full_market.<environment>.v1.json`（`FETCHER_FULL_MARKET_CONFIG` 可覆寫）。
部署 checkpoint 為 `/var/lib/findb-taifex-fetcher/historical/state.sqlite3`；本機使用
`FETCHER_HISTORICAL_STATE_DIR` 指定可寫目錄，並沿用既有 `FETCHER_ACCOUNT_STATE_PATH`。
Raw-first 五商品報表、整日 manifest、prepared body、receipt 與有限重試均持久保存；
停止 TAIFEX daily runtime 並排空後執行，操作與驗收見
[資料維護](../docs/operations/data_maintenance.md#taifex-futures-eod-回補)。

`daily_runtime_policies` 可為 provider 設定新抓取窗口與有限批次輪替，目前沒有 provider 使用。
未完成工作保留游標、原 prepared bytes、receipts 與 retry budgets，於下個窗口續跑。
