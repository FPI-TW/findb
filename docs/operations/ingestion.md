# Durable Ingestion Runbook

## Durable承諾與正常路徑

RabbitMQ是單節點、可重建的delivery layer，不是durable truth。Source接受工作時，在同一
PostgreSQL transaction保存：

- `raw.market_payload`
- `ingestion_run`
- `normalization_job`
- `normalization_outbox`

Commit後才回`202`；`ingestion_attempt`另記錄通過auth／rate-limit gate的每次canonical
呼叫，包括contract rejection。

```text
Source commit
  -> dispatcher publishes outbox
  -> RabbitMQ findb.normalize.v1
  -> Celery worker late ack
  -> normalization + DQ + canonical transaction
  -> run/job terminal state
```

同dataset以PostgreSQL advisory lock串行；不同dataset可並行。鎖被占用時，worker先在
PostgreSQL鎖佇列依序等待最多`NORMALIZATION_LOCK_WAIT_MS`（預設10秒；`0`改回立即嘗試），
逾時才建立一筆延後5～15秒的新delivery；取得鎖後重新讀取job／run，若重複delivery已由前一個
持有者結算即直接放鎖返回。等待只在取鎖的短transaction內生效，取得後即commit，不延伸到後續
statement。Consumer timeout必須高於Celery hard time limit及graceful shutdown所需時間。

### 正規化 Worker 的連線生命週期

Celery prefork 子程序收到第一筆工作時才建立自己的 asyncio event loop 與 SQLAlchemy Engine。
每個子程序最多保留一條 PostgreSQL 連線，取用前以 `pool_pre_ping` 檢查閒置連線。
單一 SQL 的 `statement_timeout` 取自 `NORMALIZATION_TASK_SOFT_TIME_LIMIT`（預設 1,800 秒）。
同一子程序可沿用編譯與 prepared statement 快取。每筆 delivery 都建立獨立的 AsyncSession 和
Python context，仍會核對 delivery ID、取得 dataset lock，再重查一次。

Session advisory lock 跨 commit 保留。Worker 檢查 `pg_advisory_unlock` 的回傳值，無法確認解鎖或
工作異常離開連線區段時，丟棄該連線。若例外傳到 Celery wrapper，會清理該子程序的執行環境，
下筆工作再重建。正常關閉子程序時也會釋放連線與 event loop。重送已結案的 delivery 仍沿用
原本的去重檢查。監測時分開比對取用連線、等鎖、正規化與結算時間，詳見
[正規化取樣](monitoring.md#normalization-sampling)。

## Scheduler operation

`scheduler_control`與`scheduler_dataset`是排程時間、timezone、dataset mapping與desired
state的唯一權威。Fetcher container保持常駐並輪詢Source control endpoint：

- `running`只允許reviewed workload建立新cycle；
- `stopped`完成目前cycle後不啟動下一輪；
- control API失聯、scope／revision／mapping不符時fail closed；
- deployment不得覆寫desired state；Owner透過Dashboard變更。

排程時間調整時，同步檢查scheduler definition、dataset delivery expectation與missing
deadline。Market calendar必須有完整published year；休市、`settlement_only`、缺少年度或
API failure都不得enqueue。

### Scheduler 啟動資格

Dashboard 導入概況與 Scheduler 面板只顯示 Full market controls（`execution_profile=full_market`），
提供單筆與「全部啟動／全部停止」控制，只有 Owner 可操作。
Admin API 以 `start_allowed`／`start_blockers` 回報啟動資格。「全部啟動」只更新符合資格且
尚未 running 的 controls，確認視窗顯示實際更新數量與跳過原因；單筆啟動套用相同資格。
全市場啟動須至少一個 feed 同時具備 published baseline；缺日曆依市場`weekend_days`預設，
內建市場預設週六日休市；其餘
readiness／enrollment／expiry／capacity 條件不再列為啟動 gate。stopped→running
凍結 ready scope；新 ready sibling 須停止再啟動，running 重複 start 不改 scope。首次日期由交易所
當地今天決定並永久保留。停止不受 start blockers 限制；緊急停止全部 controls 使用
[emergency stop CLI](full_market.md#緊急停止)，之後仍需 Owner 手動 start，GET 不寫 control。
平台限制與治理資料清單見
[Full market runbook](full_market.md)。舊連結的 `profile` 參數會被忽略。
部署前須停止所有 controls 並確認 desired／observed state 均為 stopped。Dashboard 卡片的
「Owner 設定」對應 desired、「Runtime 實況」對應 observed 與心跳推導結果；批次控制區顯示
「N 已啟用 · M 抓取中」，並在全部 control 均為 desired／observed stopped 時顯示「可部署」，
否則列出尚未停好的 control 與其實況。判讀規則見
[Full market runbook](full_market.md#scheduler-scope-與有效抓取範圍)。

## 上線前檢查

- `predeploy_db_check.py`通過，DB revision、connection headroom與long transaction正常。
- RabbitMQ EBS、topology、DLQ與consumer timeout正常。
- Worker ping成功，dispatcher／worker heartbeat沒有持續惡化。
- Unpublished outbox、queued oldest age與expired lease沒有持續上升。
- Raw retention未在事故、recovery或migration期間誤刪必要payload。
- Source client的provider與dataset scope正確。
- Scheduler definition、published calendar、reviewed universe與desired state一致。

## RabbitMQ runtime credential rotation

此程序只輪替`findb/staging/findb/rabbitmq/runtime`，不輸出secret值，也不以刪除
`AWSPREVIOUS`取代舊值失效驗證。先停止所有 provider 的 scheduler controls，避免rotation期間建立新
delivery；保留RabbitMQ persistent volume、node name、vhost與topology。持久化volume存在時，
`RABBITMQ_DEFAULT_PASS`環境變數只用於首次bootstrap，**不會**更新既有internal user的password。

1. 記錄目前Secrets Manager version IDs與stages；停止所有 scheduler controls 後，先確認queue／DLQ、
   unpublished outbox與active delivery處於安全狀態，並確認既有broker container/node仍在運行、管理context持有
   舊cookie。若任一前提不成立，立即中止，保持schedulers停止，不得刪除或改動persistent volume。
2. 僅在仍運行、持有舊cookie的既有broker container/node context內，安全地只將新的`AWSCURRENT` password
   傳給既有internal user的in-broker `rabbitmqctl change_password`（或同等、可稽核的broker管理操作）。此步驟
   不得source、替換或注入新的`RABBITMQ_ERLANG_COOKIE`；立即以新password驗證auth成功，並確認舊password被
   broker拒絕。若舊cookie precondition或管理命令失敗，立即中止，保持schedulers停止，不得刪除或改動persistent volume。
3. 完成password變更與新auth驗證後，才以protected `main` deploy重新載入runtime-secret consumer，重建rabbit、policy、dispatcher與worker；
   不刪volume、不重建node identity，也不在persistent host env寫入broker credential。official RabbitMQ
   container在此重建時以新的`RABBITMQ_ERLANG_COOKIE`更新cookie。
4. 在相同image、network、指定node `rabbit@findb-rabbitmq`與完全相同的probe command下，以current與
   previous cookie各執行兩次differential probe。current必須兩次成功；previous必須兩次明確非零，且診斷
   證明為authentication／cookie rejection。不得把任何固定exit code視為可重用runbook契約。
5. 驗證rabbit healthy、policy exit code為0、worker healthy，並確認新password auth成功、舊password收到
   broker拒絕。驗證queue與DLQ為0，且DB-authoritative queue health的expired leases、missing deliveries、
   unpublished outbox均為0，worker heartbeat正常；確認volume、node、vhost及topology存在。
6. 使用protected `main`的既有accepted image執行一次FinDB manual deployment／health驗收，保存workflow
   SHA、image SHA及上述結果。未通過時保持provider schedulers停止，收集不含secret的診斷後forward fix。
7. 所有broker驗收通過後才由 Owner 恢復 scheduler controls，記錄running、restart count與image SHA。
   scheduler恢復本身不等同於完成原生provider cycle；該時間gate須另有cycle evidence。

Differential probe 的非零 exit code（例如 cookie authentication rejection）只是單次結果，不是runbook契約。
舊 secret version 不刪除，保留為`AWSPREVIOUS`。

## Bounded end-to-end acceptance

Staging驗收完整功能，不累積資料量；啟動範圍依
[Full market 設定與啟動](full_market.md#設定與啟動)一次只啟動一個provider。執行前記錄
image／config、bounded identity、日期／row上限、credits與pre-run counts。

基礎檢查：

在 staging，以下 queue-health command 必須在 runtime-secret wrapper 的 child command 內執行，且
wrapper 必須以 `--consumer compose` 載入後清理 runtime secrets。不得在 host persistent `.env` 寫入或
`export` `CELERY_BROKER_URL`；以 `docker exec -e` 只把它短暫傳給該次 ingest process。

```bash
docker compose -f docker-compose.prod.yml exec -T rabbitmq rabbitmq-diagnostics -q ping
docker compose -f docker-compose.prod.yml exec -T rabbitmq rabbitmqctl list_queues -p /findb name messages durable arguments
docker compose -f docker-compose.prod.yml exec -T worker celery -A app.task_queue inspect ping --timeout=10
sudo /opt/findb/runtime-secrets/runtime_secret_command.sh \
  --catalog /opt/findb/runtime-secrets/findb.json \
  --region ap-southeast-1 \
  --consumer compose \
  -- docker exec -e CELERY_BROKER_URL findb-ingest \
  python /app/scripts/check_queue_health.py
```

以固定bounded identity送出一筆受控delivery並確認：

1. Provider raw R2 reference、checksum與delivery內容一致。
2. Source回`202`及attempt／run IDs。
3. Run／job進入預期terminal state；outbox已published且無active delivery殘留。
4. DQ、canonical values與row counts符合預期。
5. Serve、Admin與Dashboard顯示相同lineage。
6. 相同內容重送不增加canonical row；相同key不同內容回`409`。
7. 保存post-run counts、queue／DLQ及實際credits。

## Delivery completeness

Delivery expectation描述資料日期、mode、count、freshness、coverage及missing policy，
不控制scheduler執行時間。Policy先以`warn`校準；沒有真實baseline前不得切`reject`。

EOD checkpoint catch-up使用`delivery_mode=backfill`及成對coverage dates。Incremental
expectation可由同日incremental或明確覆蓋預期日期的backfill補齊；rerun不是新arrival，
缺少完整coverage的歷史raw也不能推導補齊證據。

`market_minute`（已退役的 Shioaji 分 K）使用`sequenced_snapshot`；解讀其保留證據時，只有相同`snapshot_id + daily_update_id`、相同
資料日與`sequence_count`的非rerun成功runs完整涵蓋`1..sequence_count`，才算fresh並解除
missing alert。不同snapshot不得拼接；partial、failed或identity缺失都維持未完成。診斷時
查run保存的sequence identity、job、outbox與terminal state，不依賴有限期raw JSON。

## Full-market daily reconciliation

Full-market plan 以官方 published universe 與 exchange calendar 凍結 expected 成員；activation
之前不建立 plan，也不將舊 canonical 資料當成本次 delivery。每日查詢
`GET /api/v1/admin/delivery-plans` 與 `/{plan_id}/summary`，核對
`expected = data + no_data + missing + blocked + unavailable`，並保留 release digest、part／work item、raw
reference、run／job 與 canonical lineage。

`data` 來自成功 canonical persistence；`no_data` 僅接受可稽核停牌／無成交來源 evidence。
空 payload、權限失敗、provider response 錯誤或超限列為 missing／blocked。不得用 subset
清單替換原 plan，或把缺資料補為零。某 part 成功不阻擋其 canonical 查詢，但全日需
`data + no_data + unavailable = expected` 且 missing／blocked 均為零才 complete；unavailable 是 provider 無法提供的
已知情境（無 mapping）。

每條 feed 的 deadline 都是排程開始後 6 小時（逐 feed 的台北時間見
[Catalog 排程與 frozen deadline](full_market.md#catalog-排程與-frozen-deadline)）；Source 202、provider fetch
成功、container running 都不能取代 canonical completion。API 權限、mapping、平台 quota 或資料驗證
失敗仍保留缺口；不以 readiness、expiry 或 capacity proof 阻擋新抓取，也不縮小 universe。

故障後沿 activation-forward plan 查缺口：prepared raw 先保存於 R2 與 durable checkpoint，
重啟只重送穩定 request／idempotency identity，不再耗 provider quota 重新下載已準備的 response。
日後新增 universe release 只影響新 plan；補既有缺口仍使用當日 frozen release。
TAIFEX exact-date universe 尚未可用時屬 prerequisite wait，不是 provider failure；SQLite prerequisite
與 PostgreSQL provider-work 使用相同的一小時 retry boundary。只在期限到達後重新 claim，避免
60 秒 queue retry 放大 attempts。合法的到期換倉由 bounded forward-only 結構規則自動發布；既有
candidate 的預覽與修復命令見 [Full market runbook](full_market.md#治理資料明確需求)。

## 監控

最低告警：

- RabbitMQ restart／unhealthy、DLQ與EBS free space；
- dispatcher／worker exit及worker heartbeat age；
- unpublished outbox、queued／retrying job oldest age與expired leases；
- retry exhausted、missing expected delivery及schema／provider payload drift；
- DB connection headroom、long transaction與delivery terminal failure；
- scheduler heartbeat、desired／observed mismatch及raw已抓取但normalization未完成。

Market freshness必須分開呈現provider fetch、normalization completion與feed policy。
Raw存在但canonical未完成時沿run／job／outbox／queue診斷，不要誤判為provider未送達。

Full market Scheduler 卡片呈現環境、baseline／calendar blockers、frozen admitted scope 與 first dates。
Freshness 只 aggregate running admission 的 feeds，pending sibling 保留 blocker 明細。Registry/contract
market、asset、frequency 與 schema v1 必須符合實際 runtime；malformed scope 仍回報 configuration error。
Feed raw/canonical 更新可能來自 historical 回補或 retained-raw rerun，不能證明 Full runtime 已部署、被授權或
回報自己的 heartbeat。All-start skip blockers 見 [runbook](full_market.md)。

## 常見診斷

| 現象 | 優先檢查 |
| --- | --- |
| Source 429 | Client quota、IP bucket、`Retry-After`與重試identity |
| Source 409 | Idempotency key是否對應不同內容或contract |
| Source 422 | Attempt error code與published schema |
| Run pending過久 | Outbox、queue depth、worker heartbeat |
| Run processing過久 | Lease、dataset lock、worker logs、DB pressure |
| Canonical缺資料 | Terminal state、DQ error、source precedence |
| Missing delivery | Scheduler definition、calendar、provider fetch與expected date |
| Raw存在但無canonical | Job state、DQ、normalizer transaction |
| Outbox 停止發布 | Dispatcher log 的 `made no progress`（watchdog 傾印各 task 等在哪裡）、container `RestartCount`、RabbitMQ 是否回應 |
| `full_market_no_enabled_datasets` | `full_market` control desired state、dataset `full_market.enabled`、readiness／activation、runtime profile；`is_active` 單獨不足以證明已啟用 |

不要只看HTTP`202`或單一Dashboard card判斷完成。

## Dispatcher 的等待上限

Dispatcher 的每個等待都有上限。2026-12-08 一條對端已消失的資料庫連線讓發布停了 10.5 小時，程序沒有
結束、也沒有寫任何 log（#894）。

| 等待 | 上限 | 到期後 |
| --- | --- | --- |
| 資料庫連線的對端消失 | TCP keepalive：閒置 60 秒後每 10 秒探測一次，3 次沒有回應就中斷，約 90 秒 | 等待中的 statement 失敗 |
| 單一 statement | `DISPATCHER_STATEMENT_TIMEOUT_SECONDS`（60），由 PostgreSQL 執行 | 資料庫取消該 statement 並回報錯誤 |
| 發布到 RabbitMQ | `OUTBOX_PUBLISH_TIMEOUT_SECONDS`（10），送出與等待 confirm 各自計算 | 換新連線重試；仍失敗就把該列退回 pending 並延後 |
| 發布迴圈沒有進展 | `DISPATCHER_STALL_EXIT_SECONDS`（180） | 印出每個 task 與 thread 等在哪裡，以 exit code 1 結束 |

- 發布迴圈遇到資料庫錯誤或 watchdog 到期都會結束程序，由 Docker 的 `restart: unless-stopped` 重啟。
  Dispatcher 重啟 1 次就有告警（其他 container 是累計 3 次）。Watchdog 是最後一層，涵蓋前三項沒有擋住的情況。
- 最舊未發布 outbox 列的年齡達 600 秒、連續兩個 5 分鐘週期時告警；有列在等待發布而 dispatcher 沒有發布時，
  約 15–20 分鐘內通知。正常時這個年齡不到 2 分鐘。以目前的重試設定，重試的列最多延後 5 分鐘才到期，
  不會觸發。兩個告警見 [monitoring.md](monitoring.md#custom-alarms)。
- Stale delivery 修復（`reconcile_stale_jobs`）是獨立 task：啟動時立即跑一輪，之後每
  `OUTBOX_RECONCILE_SECONDS` 一輪。它變慢或失敗只影響那一輪，不影響發布。
- Keepalive 與 `application_name` 由 `app/db_engine.py` 的 `create_app_engine` 設定，serve、ingest、worker、
  dispatcher 與 raw-cleanup 都使用。`pg_stat_activity.application_name` 是 `findb-serve`、`findb-ingest`、
  `findb-worker`、`findb-dispatcher` 等，可以分辨連線屬於哪個程序。一次性的維運 script 沒有套用。
- 不要用 `asyncio.timeout` 或取消 task 來限制資料庫 statement。連線已斷時，取消會讓 SQLAlchemy 嘗試正常關閉
  連線，asyncpg 則無限期等伺服器回覆被取消的 statement；之後連線被重置也不會返回。修復與發布的 statement
  沒有 client 端逾時，上限來自上表前兩項。
- 需要 client 端上限時用 `app/db_engine.py` 的 `deadline_session`：到期先中止連線，再取消工作，所以連線
  已斷也會結束。它整輪固定用同一條連線，commit 之後也不換，中止時不會波及其他 task 正在用的連線。
- Delivery monitor（`DELIVERY_MONITOR_TIMEOUT_SECONDS`，30 秒）與 summary backfill（30 秒）用
  `deadline_session` 限制整輪時間。逾時會丟棄那條連線，下一輪重新連線。連線還活著時，資料庫不會收到取消，
  被放棄的 statement 會跑到 `DISPATCHER_STATEMENT_TIMEOUT_SECONDS` 為止（#898）。

## RabbitMQ volume全毀

1. 暫停所有schedulers，停止RabbitMQ、dispatcher與worker。
2. 確認PostgreSQL raw／job／outbox完整，不刪除它們。
3. 清空或更換RabbitMQ EBS，以相同node name與vhost啟動。
4. 啟動worker，從版本控制設定重新宣告exchange、queue與DLQ。
5. 啟動dispatcher；startup reconciliation重設expired processing並補建delivery。
6. 觀察DB queue health直到backlog下降，再逐一恢復scheduler。

不要對運行中的RabbitMQ message directory做filesystem snapshot restore。Broker短暫中斷時，
late ack、topology probe、lease與idempotency應讓delivery安全重試。

Control-plane rebuild 與 active backlog（worker 取得 delivery 後被 SIGKILL）都已在 staging 演練：late ack 與
`task_reject_on_worker_lost=true` 讓同一 message 回到 ready，恢復後 queue／DLQ 歸零、沒有 duplicate canonical
rows。演練不取代完整 RDS failover 演練。舊 broker 資料目錄先搬開保留，不直接刪除。

## Pause與failure recovery

1. 將scheduler desired state切為`stopped`，停止`ingest`、`dispatcher`、`worker`、
   `raw-cleanup`及其他writers。
2. 保留raw、run、job、outbox、SQLite、broker volume與logs。
3. 修復後先恢復queue與單一bounded smoke，再逐一啟用provider。

Schema migration後不直接回退到不認得目前Alembic head的image；採forward fix。禁止以
舊route、舊provider identity、volume deletion或大範圍資料刪除作為recovery。

Staging provider onboarding 與 production 一樣以 Full daily 驗收。新 provider 必須提供 supported versioned schema、最小 Source credential scope、
catalog feed、startup fixture、durable replay 與 Source→raw→terminal canonical→Serve live evidence。TAIFEX
以獨立 `TAIFEX` 官方 calendar 判定交易日，不啟用 continuous；歷史回補見 [資料維護](data_maintenance.md)。
