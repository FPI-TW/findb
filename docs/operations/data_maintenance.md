# Data Maintenance

所有維護程式使用獨立one-off container或工作資源，不在serve process執行。預設先
dry-run；修改staging前確認target、停止相關writers、建立backup並保存輸出。

## Partial dump與local seed

設定與工具：

```text
backend/configs/partial_dump.yaml
backend/scripts/partial_dump.py
backend/scripts/seed_upsert.py
```

```bash
uv --directory backend run python scripts/dev.py seed-upsert
uv --directory backend run python scripts/dev.py seed-upsert --truncate
```

- Seed package pin明確artifact/version，不使用會漂移的`latest`。
- 只匯出必要schema與抽樣資料；raw／敏感欄位需明確納入並匿名化。
- `--truncate`只可用於local development DB。
- Schema改變後重生package並驗證manifest、row counts與FK順序。
- 完整參數以script `--help`為準。

## Instrument名稱與routing

寫入時自動帶入的名稱一律只補空白、不覆寫既有名稱：

- 指數：`app/services/index_names.py`的固定名稱表。
- 期交所期貨商品：`app/services/futures_names.py`的固定名稱表（TX、MTX、TMF、TE、TF）。
- TW股票與ETF：FinLab日線不帶名稱；TWSE／TPEx三大法人個股表寫入時，以表上的證券名稱補上已對應
  instrument的空白名稱（權證等沒有instrument的代號不會建立instrument）。只出現在當天表上的證券
  會被補上。
- HK股票：港交所官方日報寫入時帶入。
- US股票：Twelve Data不帶名稱，目前沒有自動來源，需以下列腳本回補。

```text
backend/scripts/backfill_instrument_names.py
backend/scripts/backfill_world_names.py
backend/scripts/cleanup_stale_instruments.py
```

1. 確認candidate image包含預期script並建立RDS snapshot。
2. 以one-off container執行dry-run，保存candidate、unmatched、reclassified與deleted摘要。
3. 核對child rows與市場routing後才使用`--apply`。
4. 執行Serve與資料完整性檢查，再重生instrument cache。

TW舊Big5亂碼只有在候選集合已確認時才使用`--overwrite-existing`。Routing cleanup可能
搬移或刪除重複instrument，不得跳過FK與下游影響檢查。

## Generated cache

下列JSON是generated artifacts，不是source of truth：

```text
backend/app/static/data/instruments.json
```

Canonical data改變後使用`backend/scripts/generate_instrument_cache.py`重生。Generator以每頁100筆
讀取`/api/v1/serve/instruments`的nested coverage，不再逐商品補查EOD，也不再產生macro cache；每次
執行會先移除舊`macro-series.json`。Cache失敗時修正canonical data或generator，不直接編輯JSON。

## Staging data reset

Reset可移除mutable canonical、workflow與PostgreSQL raw，建立bounded空白基線；
它不是rollback。必須使用`backend/scripts/reset_staging_legacy_data.py`的兩階段安全流程：

1. 確認database／host是staging，記錄Alembic revision、image SHA與protected tables。
2. 將scheduler desired state切為`stopped`，停止`ingest`、`dispatcher`、`worker`、
   `raw-cleanup`，確認queue、DLQ與active tasks為空。
3. 以同一target connection執行唯讀盤點，保存counts與connection fingerprint。
4. 核對範圍後使用script要求的staging confirmation及writer-stopped assertion執行apply。
5. 驗證mutable targets為零、protected tables不變且lineage無orphan。
6. 同步重置provider ingestion SQLite checkpoint（含 Full frozen/prepared plan state），重生cache並執行bounded acceptance；保留獨立 provider-account governor 的 quota／usage，不能退款或歸零。

`dataset_registry`、source／API credentials及`alembic_version`屬設定／schema state，必須
保留。Full 的 `full_market_environment`、`full_market_enrollment` 安裝 authority 與
`full_market_dataset_state` 永久首次日期同樣保留；`full_market_admission`／`full_market_admission_feed`
和被引用的 baseline、calendar、plan 一起清除。重建 published baseline、取得有效
installed runtime ACK 後，Owner 才能重新手動啟動並建立新 admission；first date 不重設。
Provider queue 的 work／attempt／receipt 及綁定 work 的 Shioaji repair／ACK 稽核屬 mutable workflow，一起清除；owner slots 的 installed inode
與 monotonic fencing generation 保留。任何 active owner 都拒絕 reset，即使 heartbeat 已過期。
為保留 owner→attempt 的 FK，先明確刪除 repair ACK／repair／receipt／attempt／work，再在同一 transaction explicit
`TRUNCATE` 其餘 targets（包含 receipt 與 ingestion run）；禁止 `CASCADE`，未列出的 FK fail closed。
Reset 後 owner 留下 `mutable_reset_requires_verified_cutover` blocker；停止 consumers，備份並重置
provider-work journal、各 profile／historical mutable checkpoints，保留 shared lock inodes 和獨立
account governor quota／usage。重新執行完整 host preflight 與具名 Owner cutover 後才能 claim；
不能以舊 journal／prepared bytes 對新空白 DB 基線重播，也不能刪 governor 來退款用量。
`market_data_eod.run_id`、raw run ID與DQ run ID沒有完整DB FK／cascade，不能假設
只刪run即可清乾淨。

R2 raw不屬PostgreSQL reset，維持既有lifecycle與bucket lock。舊SQLite或prepared raw refs
不得跨bucket、environment或新空白基線重用。

## Raw retention

- R2 是 provider 原始 bytes 的主要保存處。Staging 與 production 的 raw bucket 由 Cloudflare
  lifecycle 在物件滿 90 天後刪除，由控制台管理。應用程式不主動刪除物件。
- Production raw 全桶的 bucket lock 保護前 7 天。Staging 的 7 天鎖定套用於
  `acceptance/raw_lock_probe/`。
- PostgreSQL `raw.market_payload` 保存 Source ingress payload 30 天，由
  `RAW_RETENTION_ENABLED`／`RAW_RETENTION_DAYS` 控制每日清理。Contract-only rerun
  依賴仍在 PostgreSQL 的 raw。R2 的 90 天窗口保留 provider bytes 供稽核及重新映射。
- Fetcher SQLite journal 與 checkpoint 是供工作重啟與恢復使用的暫存，清理規則見下方
  [已結案工作的本機保留](#已結案工作的本機保留)。
- 事故、queue recovery 或 migration 期間，先保留需要的 R2 證據，並暫停相關
  PostgreSQL cleanup，以保留 rerun 能力。Canonical 資料依獨立規則保存。

## Account governor保留

共用帳號governor每日由Full worker清理一次，同主機以`account_ledger_retention`記錄下次時間，
多個consumer不重複執行；失敗只輸出`account_ledger_retention`診斷，不阻擋抓取。

- 只刪`completed_at`超過7天的`finalized`／`cancelled` intent與其usage樣本。
- 只刪7天前、`blocked_until`已過的`full_quota` window；當日window與未到期cooldown保留。
- `armed`／`unknown` intent一律保留，用量不退款；Shioaji帳號全部保留。退役 provider 的本機清除（見下節）同樣不處理帳號。
- 熱路徑以`acquisition_intent_status(account,status,completed_at)`查armed recovery與unknown liability。
- Schema初始化（含既有大帳本補建index）以`temp_store=MEMORY`排序；consumer rootfs唯讀、`/tmp`
  僅16 MiB，排序溢出到`/tmp`會以`database or disk is full`讓每次受治理的抓取失敗。
- 刪除後依[歸還空間](#sqlite-檔歸還空間)把釋放的頁還給硬碟，`account_ledger_retention` 另帶 `released_bytes`
  與 `unreleased_free_bytes`。governor由主機上全部consumer共用，而部署是逐個consumer輪流更新，沒有全部停止的時段，
  所以不在部署中VACUUM；`LocalStateLargestFileBytes`告警（任一本機SQLite檔連同WAL達2 GiB，見
  [監控](monitoring.md)）出現時，才在所有provider的controls停止後停掉主機上的全部consumer，再原地VACUUM。

## SQLite 檔歸還空間

SQLite 刪除資料後只把頁留給之後重用，檔案不會自己縮小（#754 PR G2）。Fetcher 本機的 provider-work journal、
account governor、Full checkpoint 與 TAIFEX historical checkpoint 都改用 `auto_vacuum=INCREMENTAL`：

- 新建的檔案在建立時就開啟（`sqlite_space.prefer_incremental_vacuum`）；只對還沒有任何頁的檔案設定，既有檔案
  不會在每次連線時等待寫入鎖。
- 每次每日清理結束後（journal、Full checkpoint、governor、TAIFEX historical checkpoint），
  `sqlite_space.release_free_pages` 以短 write transaction 逐批歸還，每批 `RELEASE_BATCH_PAGES`（1024 頁，約 4 MiB），
  每個檔每次最多 `RELEASE_SECONDS`（60 秒），剩下的下次清理再還。WAL 檔每批之後以 passive checkpoint 寫回，
  所以 WAL 只有約一批的大小；passive checkpoint 不等待讀取中的連線，被擋住時檔案留到之後的 checkpoint 才縮小。
- 2026-11 以前建立的檔案沒有這個模式：清理只回報 `unreleased_free_bytes`，要在維護窗口轉換一次，之後就由上述
  每日清理處理。轉換用主機腳本 `infra/deploy/compact_fetcher_state.py`，以 root 在 Fetcher 主機執行：
  `python3 compact_fetcher_state.py --environment <staging|production>`（預設 dry-run，加 `--apply` 才轉換）。
  - 找出 `/var/lib/findb-account/<environment>`、`/var/lib/findb-full-market`、`/var/lib/findb-*-fetcher/historical`
    之下的 SQLite 檔（略過 `cache` 目錄、symlink 與非 SQLite 檔），逐檔列出大小、可歸還空間與模式。
  - 只在以下條件都成立時才轉換，否則 `--apply` 以 `fetcher_state_compaction=refused` 結束、不改任何檔：
    沒有部署進行中（與 image 維護相同，持有 `/opt/fetcher/transactions/lock`）、沒有 `findb-*` container 在跑、
    沒有任何程序開著這些檔或它們的 WAL／shm（以 `/proc` 比對 device 與 inode）、可用空間至少是最大檔的兩倍加 1 GiB。
  - 每個檔以 root 執行 `quick_check`、`PRAGMA auto_vacuum=INCREMENTAL`、`VACUUM`、再一次 `quick_check`，
    WAL 檔寫回清空；暫存檔放在檔案旁的 `.compact-<檔名>` 目錄（不用 consumer 只有 16 MiB 的 `/tmp`），完成後刪除。
    不能切換成檔案擁有者執行：資料目錄的上層（例如 `/var/lib/findb-full-market`）是 root 0700，只有 container
    的掛載能直接進入。VACUUM 原地重寫，檔案的 inode、擁有者與權限不變（有變就報錯）；SQLite 以 root 建立的
    WAL、shm 與 rollback journal 會交給資料庫檔的擁有者，腳本之後再逐一核對，不符就改回（輸出 `sidecars_chowned`）。
  - 已是 INCREMENTAL 而且可歸還空間不到 1 MiB 的檔案略過；腳本不刪除任何檔。可重複執行。

## 已結案工作的本機保留

Full worker 每日對自己的 provider 清理一次已結案工作的本機狀態；同一 provider 的 consumers 以
`work_retention`（journal）與 `checkpoint_retention`（Full checkpoint）記錄下次時間，不重複執行。
清理失敗只輸出 `closed_work_retention` 診斷，不阻擋抓取：內容是例外類別名稱，SQLite 的錯誤另帶結果代碼
（例如 `{"failed": "OperationalError", "code": "SQLITE_BUSY"}`），不含錯誤訊息。Journal 的清理先以短
transaction 登記當天的執行，登記提交後才掃描整個 journal 的工作清單（WAL 下讀取不擋其他 consumer 的寫入）；
刪除時每個 transaction 最多刪 `CLOSED_WORK_PRUNE_DELETE_BATCH`（64）列，manifest 最後刪，中途失敗時這筆工作仍留在
manifest，下一次會再找到並刪完。失敗時已清掉的工作維持清除，下一次嘗試提前到一小時後
（`CLOSED_WORK_PRUNE_RETRY_SECONDS`），不等到隔天。每個 provider 的 daily 與 historical 共用自己的
journal（`provider-work-<provider>.sqlite3`）；所有 journal 連線與 Full checkpoint 一樣等待其他寫入最多 30 秒
（`JOURNAL_BUSY_SECONDS`）。清理依檔案各自登記：先清自己 provider 的檔，再清仍在排空的主機共用檔
（`provider-work.sqlite3`，見下方）。

- 是否結案由 Source 判定：Fetcher 以 `POST /api/v1/source/provider-work/closed` 查詢（唯讀，
  依 Source credential 的 provider／dataset scope 回答，一次最多 500 筆）；仍在進行、未知或越權的
  工作不會出現在回應中，一律保留。Source 尚未提供此 API 時查詢失敗，等同不清理。
- 只清 Source `completed_at` 已超過 7 天的工作。R2 保存 provider bytes 90 天，本機只保留恢復所需。
- Provider-work journal（各 provider 的 `provider-work-<provider>.sqlite3`，以及仍在排空的主機共用
  `provider-work.sqlite3`）：刪除 `work_delivery`、`work_job`、
  `work_budget`、`work_cooldown`、`work_source_error`，以及 `work_response`、`work_response_observation`
  與 `work_manifest`。所有 provider 都一樣，回應的 R2 副本有兩種來源：
  - Twelve Data、HKEX、FMP、TWSE、TPEx 抓取時就把 journal 裡的回應原樣寫入 Raw R2，直接刪除。
  - FinLab、FactSet、TAIFEX 的 journal 回應（SDK dataset、FactSet 回應與 catalogue、TAIFEX 報表，以及
    `member-historical:*`、`factset-eod:*` 等本機重播狀態）沒有原樣副本。刪除前先把這筆工作的回應、觀測與
    manifest 封存到 Raw R2，寫入成功後才刪除。封存物件是 gzip 的 JSON lines，key 為
    `<provider>/provider_work_journal/<work 的 digest>/<sha256>.jsonl.gz`。第一行是 header（`format`
    `findb_provider_work_journal`、`version`、`provider`、`work_key`、`part`、`parts`），之後每列一行，
    `table` 標示來源表，`body` 是 base64。物件超過 `CLOUDFLARE_R2_MAX_OBJECT_BYTES` 時分成多個 part；
    單一列就超過上限時，這筆工作的回應與 manifest 留在 journal（`archive_oversized` 計數），重播狀態照常刪除。
    內容固定，重跑會寫出相同物件。上傳失敗時這筆工作整筆保留，本次清理以失敗結束，一小時後重試。
    封存在 Full worker 的迴圈內、抓取前執行，每次最多封存 `CLOSED_WORK_ARCHIVE_PER_PASS`（300）筆工作；
    剩下的計入 `archive_deferred`，一小時後再清下一批，所以第一次上線時累積的舊工作會分幾個小時清完。
    封存物件和其他 raw 一樣依 R2 lifecycle 保存 90 天。
  - 官方名單快照（`work_response` 的 `official_snapshot:*`）在下載的同一次呼叫內就寫入 R2，不重複封存。
  任一 delivery 缺 receipt 的工作整筆保留。只寫過回應、沒有 manifest 或 delivery 的工作同樣納入清理。
- 主機共用的 `provider-work.sqlite3` 只保留 fetcher-v0.1.51 之前開始的工作：已在其中的工作繼續使用它到結束，
  新工作一律寫入自己 provider 的檔，所以共用檔在這些工作結案並清理後就不再有寫入。檔案本身不會自動刪除；
  確認所有 provider 都沒有列（`work_manifest`、`work_budget`、`work_delivery`、`work_job`、`work_cooldown`、
  `work_response` 皆無資料）後，可在部署停止窗口內連同 sidecars 備份後移除。
- Full checkpoint：以 `daily:full_market:<dataset>:<trade_date>` 對應 plan，刪除該 plan 的
  `full_work` 及其 receipt、diagnostic、empty outcome、member repair，以及 plan、reconcile、outage、
  no-data trip／round 與 schedule 列。仍有 prepared body 但沒有 receipt 的 plan 整筆保留。
- 已結案的工作不會再被領取，因此沒有路徑會再讀這些列；`full_cursor` 與 account governor 不在此範圍。
- 刪除後依[歸還空間](#sqlite-檔歸還空間)把釋放的頁還給硬碟。`closed_work_retention` 的
  `journal.file_bytes` 與 `journal.free_bytes` 是清理後的檔案大小與其中尚未歸還的部分，`released_bytes` 是這次
  還給硬碟的大小，`journal.responses` 是這次刪除的回應列數，`journal.archived` 是這次寫入 R2 的封存物件數；
  `plans` 一項同樣帶 `released_bytes`。
- Journal 的清理連線設定 `secure_delete=OFF`。Image 內的 SQLite 預設會把釋放的每一頁覆寫為零，同一句刪除
  還會把這些頁的原內容暫存到 `/tmp`；單筆工作的官方名單快照約 20 MB，超過 consumer 的 16 MiB `/tmp`，清理會以
  `SQLITE_FULL` 失敗。關閉後釋放的頁不再重寫，不佔 `/tmp`，也不會把刪掉的內容再寫進 WAL 一次。
- 退役 provider 沒有執行中的程序，Source credential 也已撤銷，上述清理不會處理它；改用下節的一次性清除。

### 退役 provider 的本機資料

Provider 退役後，它在 journal 與 Full checkpoint 的列只是 Fetcher 的副本：work、attempt、plan、receipt、
repair、raw 與 canonical 都在 Backend。以兩個工具清除，不另外封存：

- `backend/scripts/retired_provider_works.py --provider <provider>`：在 `findb-ingest` 內以唯讀交易列出該
  provider 在本環境的所有 work ID 與排序後的 SHA-256。該 provider 仍在 catalog、有未退役的 control、
  有非 terminal 的 work 或未 settled 的 attempt，或 owner 仍握有 attempt 時拒絕。
- `findb-fetch-retired-purge --provider <provider> --works <上一步的 JSON> --journal <provider-work.sqlite3> --state <checkpoint>`：
  預設 dry-run，逐表列出要刪的列數、位元組數與保留的列數，另列沒有 receipt 的本機 body 數（`unreceipted`，一併刪除）。
  加 `--apply` 才刪除，`--vacuum` 再原地縮小檔案（inode、擁有者與權限不變）。Provider 仍在 image 的 metadata 內、
  JSON 的 provider 或 SHA-256 不符、清單中的 work manifest 寫明其他 provider，或另一個連線正在寫入時拒絕。
- 刪除範圍：journal 中清單 work 的 manifest、delivery、job、budget、cooldown、source error、回應與觀測，
  該 provider 專屬的 `work_<provider>_*` 表整表清空；checkpoint 中該 provider 的 plan、work 與其 receipt、
  diagnostic、empty outcome、member repair、reconcile、outage、no-data trip／round、schedule，以及
  `full_refresh`、`full_cursor`、`full_date_prerequisite`、`full_universe_refreshed`、`checkpoint_retention` 的該 provider 列。
  Account governor（quota、usage、intent、identity、capacity）一律不動。
- 每個檔案在一個交易內刪除，提交前核對目標列為 0、其他列數不變，提交後執行 `integrity_check`。

步驟（先 staging 再 production）：

1. 在 Backend 執行 `retired_provider_works.py`，保存輸出的 JSON。
2. Owner 停止該主機所有 Fetcher controls，確認沒有進行中的 historical 或 maintenance，再 `docker stop` 全部
   consumers 並確認 exit 0。Controls 停止後 consumers 仍會寫入 journal 與 checkpoint，所以一定要停 container。
3. 把兩個檔案連同 `-wal`／`-shm` 複製到 `/var/backups/findb-retired-purge/<env>-<UTC>/`（root 0700），
   只供這次操作失敗時還原，驗證通過並重新啟動後刪除。
4. 以 Fetcher image 起一次性 container，先 dry-run 核對數字，再加上 `--apply --vacuum` 執行同一個指令：

   ```bash
   docker run --rm --network none --read-only --tmpfs /tmp:rw,size=16m --user 10001:10001 \
     -e SQLITE_TMPDIR=/var/lib/findb-account/<env> \
     -v /var/lib/findb-account/<env>:/var/lib/findb-account/<env> \
     -v <checkpoint 目錄>:<checkpoint 目錄> -v <works.json 所在目錄>:/purge:ro \
     --entrypoint /app/.venv/bin/findb-fetch-retired-purge <現役 FinLab image> \
     --provider <provider> --works /purge/works.json \
     --journal /var/lib/findb-account/<env>/provider-work.sqlite3 --state <checkpoint 目錄>/state.sqlite3
   ```

   Checkpoint 目錄：staging 是 `/var/lib/findb-full-market/staging`，production 是 `/var/lib/findb-full-market`。
   `--state` 是該 provider 列所在的檔：主機共用的 `state.sqlite3`；該 provider 在
   [Full checkpoint 分檔](deployment.md#full-checkpoint-分檔)後才退役時，改用它自己的 `state-<provider>.sqlite3`。
   `SQLITE_TMPDIR` 必須用 `-e` 從 process 環境帶入：SQLite 在模組載入時就決定暫存目錄，工具啟動後才設定不會生效，
   VACUUM 會寫到 16 MiB 的 `/tmp` 而以 `database or disk is full` 失敗。沒有設定時 `--vacuum` 在刪除前就拒絕。
   VACUUM 需要與檔案大小相當的可用磁碟。工具可以重複執行：已刪除的列不會再出現，只會核對後縮小檔案。
5. 刪除該 provider 舊的 runtime 目錄（例如 `/var/lib/findb-shioaji-fetcher/`），lock 檔不動。
6. 兩個檔案的 `PRAGMA integrity_check` 為 ok、consumers `docker start` 後健康，Owner 重新啟動 controls，刪除第 3 步的備份。

## PostgreSQL 暫存副本保留

以下三類 server-side 資料由常駐的 `raw-cleanup` 服務每日清理，在 raw TTL 之後執行。保存期限由 Owner 決定（#494），
設定在 `Settings`，每一項都必須至少 1 天。

| 資料 | 內容 | 恢復／稽核用途 | 保存期限（設定） |
| --- | --- | --- | --- |
| `provider_work_prepared.body` | Fetcher 交付的完整 body，和 raw TTL 無關 | Recovery、retry 與 drain 會重送原始 bytes。終態 work 不會再被領取，但 descriptor、digest 與 receipt 是永久證據 | 結案後 7 天（`PREPARED_BODY_RETENTION_DAYS`） |
| `calendar_import_batch` | 匯入預覽與 `candidate_rows` | `previewed` 在 30 分鐘後拒絕套用；`applied` 會在重放套用與列表中被讀取 | `previewed` 過期後 1 天（`CALENDAR_IMPORT_PREVIEW_RETENTION_DAYS`）；`applied` 永久保留 |
| `admin_session` | 已過期或已撤銷的 session | 讀取時已過濾；稽核需要時看 security event 與 audit，不依賴 session 列 | 結束後 30 天（`ADMIN_SESSION_RETENTION_DAYS`） |

`backend/scripts/retention.py`：

- `inspect`：唯讀。依 provider、work 狀態、結案年齡，以及是否仍可能重送，統計 prepared body 的
  bytes；另外統計 import batch 與 session 的狀態。
- `cleanup`：預設 dry run，加上 `--apply` 才會寫入。每一類都必須明確給天數
  （`--prepared-body-days`、`--import-batch-days`、`--session-days`）；CLI 不讀上表的設定，
  用於臨時盤點或手動清理。每日服務呼叫 `scheduled_cleanup`，以上表設定直接套用。
  - prepared：只把 body 設為 NULL，不刪除列，保留 descriptor、digest 與 receipt。條件是 work 已結案
    （completed、partial、failed、cancelled、calendar_closed）且結案超過 N 天、沒有未結算的 attempt，
    而且**每一筆** delivery 都有 terminal run 的 receipt。任何一筆未被接受或是人工 waiver 時，
    整個 work 的 body 都保留。`prepared_map` 已能處理 NULL body。
  - import batch：只刪除過期超過 N 天的 `previewed`，`applied` 保留。
  - session：只刪除過期或撤銷超過 N 天的列。
  - 可以重複執行；不做 VACUUM。body 清為 NULL 後空間由 autovacuum 回收再利用，資料檔不會縮小。

在 ingest container 內執行：`python scripts/retention.py inspect`。每日服務的結果記在
`findb-raw-cleanup` 的 log（`Retention cleanup completed: {...}`）。

2026-11-11 staging 以相同期限手動 `--apply`：prepared body 7,940 列（8.53 MiB）清為 NULL、刪除
1 筆 previewed batch 與 61 筆 session；再執行一次 dry run，三類皆為 0。Production 盤點共 343 MiB
prepared body，其中約 316 MiB 已超過 7 天；兩環境盤點數據見 #494。

## Production universe與historical backfill

Historical capability 現由 provider catalog 推導；Source execution-config 是 daily 設定發布，
不作 historical request／claim／acquisition 的額外 gate。四個 historical runners 與 production
planner 改讀 image 隨附的 `execution_descriptors.v1.json`，不讀 daily schedule／full-market config；
FinLab `tw_etf_eod` historical 已開放（`executable`，沒有靜態 universe descriptor）。PR4 已移除 image／build／release 的舊排程檔；daily 改讀 Backend 快照，historical 不依賴該 API。

Twelve Data 與 FinLab 的 historical request 不使用靜態清單：每個日期凍結該日 Full plan 的 release
（沒有 plan 時為該日以前最新 published release）中已上市的 mapped 成員，另外補查之後才發布的清單多出的成員
（有資料就記為清單外，不列入 expected），Fetcher 以 Full daily adapter 逐成員抓取，結果可為 `partial` 並附逐成員 evidence；規則見
[以 historical 回補 Full 缺漏](full_market.md#以-historical-回補-full-缺漏twelve-datafinlab)。沒有 cohort 的舊 request
已全部結束，舊 executor 與靜態 reviewed universe 已移除（2026-11-27）。

Production EOD historical control plane允許最近366個calendar days；catalog 的 `historical_lookback_days`
可為個別 feed 延長（見 [Provider metadata](../architecture/provider_metadata.md)；除了 HKEX 官方港股日線與
FinLab 四條盤中 feed，所有 historical feed 都已延長），但一筆 request 最多 366 個 calendar days。Shioaji 已停止新申請，既有 minute request 的 31 天視窗語意保留。
日期視窗以 provider 日曆市場的當地今天計算（Twelve Data 為紐約、FinLab／TAIFEX 為台北、FactSet 為香港），
建立、preview、claim 與過期判定共用同一個邊界。休市日是否略過，所有 provider 都跟 daily 使用同一個
`*_SKIP_NON_TRADING_DAYS`；preview 與建立 request 套用相同規則。
仍依published market calendar與 provider policy 建立
open-day work items；逐成員交付沿用raw-first、immutable idempotency與Source terminal驗證。
Twelve Data historical與daily同樣以`adjust=none`抓取
實際成交價；回補可依較新的`fetched_at`覆寫同來源舊列，但不會把拆股調整價寫入canonical。
本變更前以`adjust=splits`完成的回補列，若之後已有拆股，可能與實際成交價不同，須依原raw
與拆股日期個別核對後重跑，不得整批覆寫。切換前已保存回應或prepared body但尚未完成的
historical work會保留原bytes並以manual review結束，處理方式見[價格基準切換與舊回應快取](full_market.md#價格基準切換與舊回應快取)。Shioaji 舊 `tw_equity_minute` 與 `tw_etf_minute` 的 manifest／receipts 由 Backend 保留供查核，不再提供新回補；Fetcher 本機副本依[退役 provider 的本機資料](#退役-provider-的本機資料)清除。
建立正式
request前先使用`findb-fetch-backfill-plan --provider ... --dataset-key ... --start-date ...
--end-date ...`（預設dry-run）保存日期、預估calls／rows及無效日期；只有核對計畫後才加
`--deliver`，需要等待terminal state時再加`--wait`。CLI使用production Admin machine key呼叫既有
preview／create／list API，不持有provider secret；Fetcher worker只消費
已核准request。任何scheduler在backfill期間仍保持`stopped`，未驗證Raw R2、Source、outbox、DQ、
canonical與Serve前不可擴大下一批。

`APP_ENVIRONMENT=production` 是 planner 的環境前提；`--schedule-file` 已移除，
`FETCHER_HISTORICAL_SCHEDULE_FILE` 不再被 runner 或 planner 使用，沒有舊檔 fallback。
Planner 不讀 universe 檔：Admin preview 對每個有效日期回傳 `members`，也就是現在建立 request 時該日期會凍結的
成員數（`dated_release` 為該日 release 已上市的 mapped 成員，早於第一份 release 的日期用最早那份，`current_release` 為今天的 release；之後清單多出、
會一併請求的成員不計入）。逐成員計費的 Twelve Data 以成員數估算呼叫與筆數，任一日期缺少成員數就拒絕估算；
FinLab 每日固定 5 次 SDK 呼叫，筆數為成員數；TAIFEX 的成員由當日報表決定，preview 沒有成員數，筆數為 `null`。

移除排程檔依賴不會擴大日期、權限或歷史 scope。新 Twelve Data／FinLab historical payload 的
`delivery.scheduled_for` 為 request 交易日 UTC 00:00 的日期標記；request/job keys、target date、
重試／等待參數、frozen universe 與 attempt 不改算，已有 prepared bytes 保持原樣。
Daily API 失敗不阻擋 historical 啟動，但 Source claim／lease／acquisition／quota／calendar 與
原 cutoff 檢查仍須成功。Source unavailable 時依既有等待／復原流程保留 prepared delivery。

### Shioaji 股票／ETF 分鐘回補

Shioaji historical consumer 已移除，Backend 的新申請 capability 也已移除。即使 dataset 仍為
active、保留 scheduler／Source scope，scopes API 也不再列出 `tw_equity_minute` 或 `tw_etf_minute`
的 Shioaji 選項；有效日期的 preview 回報 `provider_dataset_unsupported`，新 request 回傳 HTTP 422。
Dashboard 使用同一 scopes API，因此不需另維護退役選項清單。TW 分 K 改由 FinLab 盤中 feed（`tw_equity_bar_1m`、
`tw_etf_bar_1m`，2026-11-18 起）提供；舊 dataset 10/13–11/17 的缺口不回補。

Backend 的 requests／items、frozen manifest、prepared bytes、receipts、repair／ACK 與 canonical 分 K 均保留；
Fetcher 本機的 journal 與 checkpoint 副本依[退役 provider 的本機資料](#退役-provider-的本機資料)清除。
Admin 歷史列表／分頁、既有取消操作與 Serve 分 K 查詢維持原有權限與語意。
相同 request key、scope 與仍在原日期視窗內的重送只回傳原 request，不重開 failed work 或新增工作。
歷史 request 的台北日期與 31 天視窗仍用於原證據解讀及收尾，不代表恢復抓取能力。

關閉新回補申請時未改寫既有 claim／交付收尾協定；Source credentials 之後已撤銷（見
[Shioaji 退役的 rollback 下限](deployment.md#shioaji-退役的-rollback-下限)）。無現行 Shioaji executor，不可將保留 API 當作重新啟用授權。

現行 providers 的 Historical CLI 收到`SIGTERM`／`SIGINT`後立即停止新日期claim，完成當前日期的raw-first交付與
terminal回報；idle時立即退出。部署停止期限為90秒，執行中的日期可能較久，應先等待request
terminal且沒有running item；scheduler停止狀態不代表historical worker已排空。若程序被強制終止，
原 provider owner 與 running item 保留；heartbeat 到期不釋放 owner，也不將 item 改為 pending。
只有重新取得相同 shared host-lock inode、確認原 child／descendants 已停止後，才可旋轉
generation／token 並恢復原 work。先排空原 prepared／accepted runs；需要重試時安全 close／
settle 至 FIFO 尾端，保留原日期 scope、immutable identity、checkpoint、receipts、budgets 與 cooldown。
日期僅保證首次由早到晚入列；延遲 retry 不阻擋同 request 的後續 runnable 日期，
因此完成日期可能不連續。請以每個 item／work 的 terminal evidence 判斷完成，不能只看最後日期。
不要手動刪除 raw／SQLite 或縮短 lease 來跳過此恢復邊界。僅已確認staging舊historical映像有exit `137`過渡例外，範圍與digest
見[部署流程](deployment.md)；新historical worker、日常scheduler、OOM或Docker Error仍fail closed。

維護 historical backfill API 與 service 測試時，涉及日期視窗或 claim／lease 的案例應明確使用
test-local、UTC-aware 固定 service clock，並由同一時鐘建立交易日期與 calendar fixtures；
claim 成功後須確認實際 item 與非空 lease token，再驗證 terminal state。固定時鐘僅限選用的
測試，不套用全域 autouse patch；日期邊界、provider 當地日期與過期案例仍須保留各自的時間設定。

## TAIFEX futures EOD 回補

`taifex / tw_futures_eod` 支援 TX、MTX、TMF、TE、TF 全部官方實際月／週／F 契約與
regular／after_hours；production 依 catalog 可回到 2000 年前後（一筆 request 最多 366 天），local／staging 最近 31 天。
每個日期只抓、只要求**當天已上市**的商品（#754 PR D）：TX 1998-07-21、TE 與 TF 1999-07-21、MTX 2001-04-09、
TMF 2024-07-29 起。這些日期已用 `futDataDown` 實測：上市前一個交易日只回標題列，上市當天就有資料。
Fetcher（`findb_fetcher.providers.taifex`）與 Backend（`app.schemas.historical_backfill`）各有一份上市日表，
Backend 測試核對兩份相同。Daily 一律抓五個商品。
日期邊界採 Asia/Taipei；日曆使用 TAIFEX published revision，缺少日期採 weekday default，
建立時凍結 snapshot；`TAIFEX_SKIP_NON_TRADING_DAYS=true`（預設）時已知休市日為 skipped_calendar，避免把無報表誤報 no-data。當日必須已過 snapshot 收盤且至少 17:00 才能 claim／新抓取。
年度 ZIP、多年建庫、價差及 continuous 不在此路徑。

日常 Full runtime 持續依 first dates 與 frozen plans 補抓缺漏；指定歷史區間
使用既有 Admin／Dashboard「歷史回補」與 `findb-fetch-backfill-plan`，不建立或結清
daily plan。Historical 完成後，恢復的日常 runtime 仍自行交付／對帳。

1. 確認環境已完成 provider-work cutover、shared inode attestation 與 Source credential scope。
   Historical 與 daily 共用 owner，不要求停止 TAIFEX Full control。
2. 預覽 production CLI，檢查 scope、日期與 calendar source；預設不下載 provider。
   正常下載預估為每有效日期五次，rows 為 `null`（未知），實際重試可能增加 calls。
3. 加 `--deliver` 建立 request；可加 `--wait` 等待結果。Historical consumer 獨立於 daily control，
   仍需有效 Source credential、owner fence、已收盤日期與 account governor。
4. 驗證 raw manifest、全部 Source receipts／outbox、DQ、canonical 與 Serve。

Request 長時間 queued 時，先唯讀檢查 provider-work projection 的 FIFO head、scope、not_before、
owner heartbeat／recovery_reason 與 attested inode，並核對 consumer 存活。Historical item 的
lease 欄位只是 queue owner 投影，TTL 到期不能證明原 child 已死，也不會自動重派。

```bash
findb-fetch-backfill-plan --provider taifex --dataset-key tw_futures_eod \
  --start-date 2026-10-01 --end-date 2026-10-02
# 核對上述 dry-run 後，使用相同參數加 --deliver --wait。
```

CLI 與 runner 讀取生成的非排程 metadata；daily 與 historical 均已移除
`FETCHER_FULL_MARKET_CONFIG` 及舊 schedule manifest 的 runtime／build 依賴。Daily 每輪向
Backend 取得排程；historical 直接使用 request 日期、frozen scope 與原有 acquisition authorization，
不要求 daily schedule API 成功或 daily controls 為 running。
Staging／local 亦可直接使用 Admin preview／create 及
`findb-fetch-historical-backfill --provider taifex --run-forever`。

每日期按商品下載指定日 CSV，exact CP950 bytes以`.csv`及`text/csv; charset=big5`先存 R2 再解析；整日 manifest 凍結 item／request、
trade date、fetched_at、五商品 raw ref／SHA-256 與完整契約／時段 observations。
Historical completion 接受商品報表的 content-addressed `.csv` 引用，並相容既有 `.json`
報表 checkpoint；整日 manifest 仍只接受 `.json`。兩類引用都驗證 SHA-256 檔名、大小限制與
dataset 範圍，manifest 另核對完整證據的 SHA-256 與實際大小。
若 item 顯示 `COMPLETION_EVIDENCE_INVALID` 且沒有 run 關聯，應另查 checkpoint
receipt 與 Source run；最後結算失敗不代表抓取或 canonical 寫入失敗。修正後依下述規則另建
request key 重跑，保留原 failed item 與 checkpoint，不直接改寫完成狀態。
部署完成證據驗證的相容性修正不會自動重試 terminal failed request；新 request 應僅涵蓋
未完成區間，並再次驗證 data／no-data 證據與 Source terminal 結果。
有官方觀測值的列以單一 `futures_eod.v1` backfill batch 經 Source → raw → outbox → worker →
canonical；重新抓取沿用 source precedence／fetched_at upsert，可更新官方修正值。
所有 OHLC／settlement／open interest 皆空且 volume 明確為零才是 no-data，保存官方列與
報表 references，不建立零價格行情。空回應、缺商品、未知格式或未知成交量不得算 no-data。
完成驗證要求 expected = data + no_data；有 data 時核對 run identity、raw manifest、成功筆數
與 canonical keys，全日皆為已證明 no-data 時不建立空 Source run。
完成證據另存 PostgreSQL historical item，獨立於 Source ingress raw 的 30 天保存期。
官方 CSV 與 manifest 依 R2 物件的 90 天 lifecycle 保存。R2 物件到期刪除後，historical item
仍保留完成證據摘要，原 CSV 與 manifest 的 bytes 隨物件刪除。

`findb-historical-taifex` 使用 `/var/lib/findb-taifex-fetcher/historical/state.sqlite3`，與日常
checkpoint 隔離並共用 account governor。Source 接受某日期的完成（操作紀錄中 `completion` 為 `success`）滿 7 天後，
該日期的列由 historical worker 每日清理一次（`prune_completed`，在日期之間執行；有日期正在跑、持有 checkpoint
鎖時延到下一輪），輸出 `historical_checkpoint_retention`，失敗只記例外類別，不阻擋抓取。未完成的日期保留供重試。
原始 CSV 與 manifest 在 Raw R2，不受影響。商品 bytes／references、manifest、prepared body、
receipt 與重試狀態跨重啟／fenced owner recovery 保留；不得刪檔重置工作。Source key／origin／environment
改變時 checkpoint fail closed，應在排空後另建 request／checkpoint，保留原檔供稽核。
429、transport、5xx 與暫時 R2／Source 故障最多三次，預設等待 30／120 秒且遵守較晚的
平台 cooldown。授權期限不足時停止新 I/O、保存原狀態，安全 close／drain／settle 後將
下一 attempt 排至 FIFO 尾端，依 not_before 與原 account cooldown 再領取；不等待 TTL 到期重派。
若 heartbeat／程序狀態無法確認，保留 owner，依相同 shared inode 的 fenced recovery 處理。
格式、契約、大小限制、DQ 錯誤或重試耗盡會停止 request，保留已完成日期並取消後續日期；
修復後另建 request key 重跑未完成區間。取消／失效 lease 禁止新抓取，舊 token 不得完成。

## Full-market universe maintenance

Full-market 清單與既有 reviewed bounded manifests 分開。官方 US、HKEX、TWSE／TPEx 與 TAIFEX
快照保留不可變原始來源 checksum、effective date、分類、provider symbol／contract mapping；
不得在 runtime 靜默改集合。第一份完整 baseline 先由 Owner 依官方證據發布；之後相對已
published release 異動超過 2% 時需明確 exception approval，未通過的 candidate 不改
既有 plan。

TW ordinary equity 與各種 ETF 分開 dataset，ETF 不限 0050／0056 等 pilot；US ADR 與多股類，
HK GEM，以及 TAIFEX 實際月／週合約都需列入官方 expected。Mapping 不支援時保存 gap，
不能濾除。Futures expected 以 product／expiry／session 計數，日盤和盤後不合併；settlement
與 open interest 缺失保持 null。

Rollback 停止新 full-market scope，恢復前一 accepted bounded runtime及其 versioned universe；保留 canonical、
raw、prepared checkpoint 與原 daily gaps。不可刪除 gap 或改寫舊 plan 達成 complete；已有
schema migration 仍採 forward fix。Full-market 只補 activation 後缺口，不建立 continuous
futures 或 historical backfill 工作；既有 bounded EOD historical workflow 維持獨立操作。

## EOD 年度分區範圍

`market_data_eod` 的年度分區由 migration 建立，目前涵蓋 2000～2031：
- 原始分區建了 2026～2031。
- Migration `e0649188f071` 補上 2000～2025。Owner 於 2026-11-27 決定歷史回補最遠到 2000 年（#754）。

回補或匯入更早的日期，會在 normalization 以 `EOD_PARTITION_UNAVAILABLE` 失敗，要先用新的 migration 建立該年度分區。2032 年以後的分區也要在跨年前用 migration 補上。

## EOD default partition recovery

`market_data_eod_default`正常必須為空；application在寫入前會確認目標年度的
migration-owned partition。Staging monitoring以一筆為告警門檻，因此不要等待累積到較大
數量才處理。告警後：

1. 保存alarm時間、row count、distinct年份、目前Alembic revision與image digest；不要輸出價格資料。
2. 停止`ingest`、`dispatcher`與`worker`，建立RDS snapshot，確認沒有進行中的normalization job。
3. 由Alembic建立缺少的年度partition；不得從application runtime執行DDL。
4. 在transaction內將該年份資料由default partition搬至年度partition。先在clone驗證row count、
   primary key、`run_id` lineage與query plan，正式執行時設定bounded lock/statement timeout。
5. 驗證default partition歸零、年度partition count與搬移前相同、lineage orphan為零，再恢復writers。

不要直接detach或drop非空default partition，也不要用手寫大範圍DELETE清除告警。

## 執行紀錄與回復

每次維護保存image SHA、target、參數、開始／結束時間、pre／post counts、驗證與operator。
不把`DATABASE_URL`或secret貼入文件、log或shell history。不使用未pin外部結果直接覆寫
資料。回復優先採RDS snapshot或script明確提供的可逆流程，不手寫大範圍DELETE。

## Provider work 模式的 historical／raw rerun

所有環境須完成 [provider-work cutover](deployment.md#provider-work-切換)。
TAIFEX stopped-controls 維護窗口與獨立 historical TTL lease 已退役；
可在 Full desired running 時提交所有既有支援 scope 的回補。
它們依同 provider FIFO 排隊；日期由早到晚入列，daily／request 決策與證據不互相覆蓋。
可用 scope 以後端 capability matrix 與 active scheduler scope 為準；現行為 Twelve Data US EOD、
FinLab TW equity EOD、TAIFEX futures EOD、FactSet HK EOD。Shioaji minute 已停止新申請，
TW ETF EOD 仍不支援 historical。

Twelve Data／FinLab historical 會保存 frozen universe、native response、immutable prepared jobs 與所有 receipts；
Shioaji 保存全部 minute sequences，TAIFEX 保存五報表與 whole-day manifest。Queue retry 重用原 scope／budget，
不重新抓取已持久化的 prepared work。TAIFEX completion 依 durable actual canonical-write evidence，後續 upsert
改寫 canonical 最新 run_id 不會抹除原證據；格式／DQ error 保留 failed／manual，不當作正常 no_data。

Source／Admin 單筆與 bulk retained-raw rerun 都建立新的 audited run／work，維持原 raw body 與失敗 receipt；
排到 provider owner 後才 dispatch normalization。不能以 receipt replay 重設 terminal failed run，或繞過同 provider
的 active daily work。Dashboard「交付監控」的 provider queue 可查看等待順位、active work、retry time 與 heartbeat。

清理舊 compatibility protocol 留下的 queued 投影時，先核對 request／item 終態與原 daily plan，
不可僅由工作日期判定失效。經 Owner 指定取消的舊工作，須在同 provider transaction lock 下重查
owner idle、controls stopped、沒有在途 run，且 queued attempt 未開始、沒有 prepared delivery／receipt。
符合條件時，已結束的 historical 投影同步原 item 終態；經授權不再執行的舊 daily 投影標記 cancelled，
attempt 標記 settled 並保存 outcome。逐筆記錄具名 operator、原因、變更前後狀態與 audit，保留
request／item、daily plan、checkpoint、raw 與 canonical 資料；有待交付證據的工作須走原 drain 流程。
