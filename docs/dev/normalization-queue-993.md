# #993 正規化排隊的 production 分析與計畫

2026-12-26 分析，12/30 監測上線，12/31 驗證 Worker 連線重用。對應 [GitHub #993](https://github.com/FPI-TW/findb/issues/993)。
下文時間均為 UTC。22:30–23:00 對應台北隔日 06:30–07:00。Production 數據取自唯讀觀測，效能實驗使用本機隔離資料庫。

## 12/31 更新與待驗收項目

12/28、29、30 的 22:30–23:00 都只有 FMP 美股 daily，各 5,830、5,826、5,829 筆。
等待 p95 分別為 267.65、277.10、284.43 秒。12/30 平均每 184 ms 進件，開工間隔卻達 235 ms。
5,828 組相鄰工作都在前一筆結算結束前就開始取鎖。先降低相同 dataset 持鎖期間的處理成本，
維持原排程與兩個 prefork 子程序。回補分流及增加並行度留待重測後判斷。

本機以 5,849 個合成成員、117 個分組建立計畫，逐檔呼叫 Celery task，隨機交錯執行
`f40dbe71` 基準與重用版本。每組暖身 4 筆，再量 100 筆。從取鎖 SQL 回傳至送出解鎖 SQL 的
中位數由 70.2 降至 31.4 ms，兩組持鎖期間 SQL 中位數均為 52。這次沒有模擬 RabbitMQ 和
RDS 網路，也沒有跑完整市場。Staging 已驗證獨立子程序重啟與斷線、RabbitMQ 重送。
見[連線生命週期](../operations/ingestion.md#正規化-worker-的連線生命週期)。

12/31 production 對同一份 12/28 FMP 美股名單回補，04:14 的 v0.1.92 和 06:17 的 v0.1.93
各有 5,842 筆正規化工作，皆首次成功。排隊 p95 從 3.99 降到 2.48 秒，整輪從 1,183 降到
1,038 秒。兩輪仍因 FLEXV 缺上游資料而部分完成。完整 daily 及回補重疊負載另按下方門檻驗收。

新版最長等待從 5.69 增至 6.41 秒。06:19:18 有一筆 `settle_ms=5206.2`，另一筆
`lock_ms=5241.6`。當時只量到結算總耗時。下次尖峰依[分段日誌](../operations/monitoring.md#normalization-sampling)
核對同一筆的摘要、告警處理與交易提交耗時，另比對同時段其他 delivery 的等鎖時間。

## 12/26 初步判斷

**Production 連續三個交易日出現分鐘級排隊，應處理。** 12/21–23 的 FMP 美股 daily 與 FinLab 日線、盤中回補重疊，
最後一筆 daily 建立後還要 134–152 秒才全數結束。12/24 同時段沒有回補，只需 1.4 秒。主要延遲落在
outbox 記錄發布後到 worker 取得 dataset 鎖、首次開工之間。現有資料無法精確分攤 broker、worker 啟動和等鎖時間。

**維持抓取和回補時間，在現有重疊負載下驗證容量。** 高峰待開工的絕大多數是 daily 本身。少量耗時長的回補可能占住
執行名額，使連續進來的短工作累積。直接把兩個 process 固定拆成各一個，會減少 daily 可用容量。
為維持資料穩定性，排除變更抓取時間的方案。先保留現有兩個 process 做對照，再比較增加並行度及隔離回補的收益。

## 同一資料集、同一時段的對照

每天 22:30–23:00 依 job 建立時間取樣。daily 欄只計 `us_equity_fmp_eod`。等待、處理、排空均以秒計。
回補欄只計首末兩筆 FMP daily 建立之間進來的 FinLab runs，括號內為 1 分 K 與逐筆成交合計。

| 日期 | daily 筆數 | 回補（盤中） | 等待 p50 / p95 / 最大 | 等待 >60 秒 | 處理 p95 | 末筆後排空 | 已發布待開工峰值（其中 daily） |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 12/21 | 5,843 | 471（116） | 84.30 / 150.32 / 152.91 | 3,991 | 0.112 | 151.85 | 752（745） |
| 12/22 | 5,840 | 663（121） | 67.61 / 125.92 / 134.10 | 3,493 | 0.114 | 134.16 | 650（620） |
| 12/23 | 5,840 | 559（127） | 76.29 / 141.35 / 149.82 | 3,946 | 0.114 | 149.91 | 717（685） |
| 12/24 | 5,835 | 0（0） | 1.62 / 5.45 / 9.31 | 0 | 0.109 | 1.40 | 40（40） |

- 四天「建立到發布」p95 為 0.979–0.983 秒。「發布到開工」p95 依序為 149.88、125.43、140.81、4.90 秒。
  同一批 daily 在觀測範圍內皆為一次執行、一次發布。各段分位數分開計算，不能直接相加。
- 12/23 同時段進來的 127 筆盤中回補，從開工到完成累計 348.7 秒，432 筆 FinLab 日線回補共 27.0 秒，
  5,840 筆 FMP daily 共 397.4 秒。這些是逐筆時間加總，包含 I/O，可互相重疊，不能當作 CPU 秒。
  隔離環境重播時應單獨測試盤中回補。三天日線和盤中都在跑，只有一個無回補對照日，尚不能歸因到單一 feed。
- FMP 第一輪 attempt 於 12/21–23 分別在 22:54:37、22:55:33、22:54:48 結算，12/24 在 22:51:29。
  首末進件時間、來源與後續結算也有變動，不能把全部差值算作 queue 成本。12/21 work 為 completed，
  12/22–24 均在第二輪 partial，各日 `completed_with_errors` run 數為 0、1、1、16。
  無回補時也有資料錯誤，這次不把 partial 歸因於排隊。

### 另兩種延遲要分開追

1. **Daily 彼此也會排隊。** 12/24 13:00–14:00，HKEX 和 FinLab 共 4,489 筆 daily、0 筆回補。
   等待 p95 17.42 秒，933 筆超過 10 秒，全部 completed。13:00–05 只有 FinLab 時 p95 1.39 秒，
   13:10–15 兩者重疊時 17.63 秒，13:20–25 回到 1.36 秒。12/23 13:00–20 同樣無回補，p95 19.52 秒。
   分離 historical 仍會留下這種情況。反過來，12/24 09 時 FinLab 日線回補 18,856 筆，
   其中 09:00 同分鐘有 53 筆 TAIFEX daily，後者 p95 只有 2.58 秒。交付量本身不足以預測延遲。
2. **同一 provider 的同一 lane 會先等 FIFO。** 12/25 FMP equity 回補在 22:26:08–22:46:48 持有該執行線，
   22:30:19 建立的 daily 等回補與 maintenance 結束後才於 22:47:04 開始，約等 16 分 45 秒，當秒結束，
   沒有 daily 正規化樣本。這段發生在 Source 收件前。調整 RabbitMQ 不會提前取得 owner。
   應另追開始延遲，保留 [FIFO 與 fencing 規則](../architecture/provider_work.md)。

## 目前負載與資源

- **12/26 03:34**，FMP equity 正回補 07/23，07/24 排隊。RabbitMQ 主 queue 為 3 ready、2 unacked、1 consumer，
  DLQ 為 0。稍後 DB 有 3 筆未結 job，最老約 1.1 秒，1 筆未發布 outbox。兩次快照非同步。
  Worker CPU 37.76%、記憶體 496 MiB，主機可用 5,321 MiB。DB client connections 13，設定上限 400。
- **12/25 09:33:39–09:34:15**，回補中連取 8 次，ready 0–5、unacked 0–2、DLQ 皆 0，
  worker CPU 2.22–57.68%、記憶體 442–504 MiB。Docker CPU 的 100% 代表一個邏輯核心。
  這些是當時的直接量測，無法回推 12/21–23 的容器 CPU 或 RabbitMQ 深度。
- **12/25 10:00 至 12/26 03:00**，共 255,373 筆 historical，沒有 daily 進件，各小時等待 p95 1.185–1.208 秒。
  同時段以日誌輸出時間分組，FMP equity historical 的 978 筆 `delivery_timing` 共記錄 57,528 秒，
  其中 `step normalization_wait` 累計約 26 秒（0.045%）。計時涵蓋輪詢間的 sleep，未涵蓋所有在途時間。
  這段能說明回補單獨跑的表現，不能代表混合負載。
- **資源對照**，FinDB EC2 為 m7i.large，2 vCPU，與 ingest、serve 等共機。RDS 為 db.t4g.medium。
  12/21–24 各日 22:30–23:00，CloudWatch 五分鐘平均 CPU 的最高值，主機依序為 72.70%、77.85%、
  75.62%、77.44%，RDS 為 38.42%、36.62%、35.77%、28.83%。四窗 DB 連線峰值 20，
  可用記憶體最低約 1,852 MiB，CPU credit 餘額最低約 399。主機尖峰相近但等待相差很大。
  RDS credit 在 12/25 16 時至 12/26 03 時持續下降，至 03:25 約 427，長跑要看消耗趨勢。

## 量測口徑與程式核對

透過 AWS production SSM、既有 Docker stats／logs、RabbitMQ 與 CloudWatch 唯讀取樣。PostgreSQL 使用
`READ ONLY`、單連線、每句 8 秒上限、鎖等待 500 ms。大區間查詢曾逾時，已分段補查，未將逾時當成零筆。
用 UUIDv7 主鍵時間範圍縮小掃描，再按 `normalization_job.created_at` 的半開區間篩選。重測用下列定義。

| 項目 | 定義 |
| --- | --- |
| 工作分類 | 以 run_id 串接 job、ingestion_run、provider_work_receipt，再依 work_id 取 provider_work.kind。另核對 delivery_mode、is_rerun，無收據者獨立列出 |
| 等待與處理 | 首次 started_at − job.created_at，completed_at − started_at。分位數取排序後第 ceil(p × n) 筆。未開始或未完成另列，重試另分組 |
| 發布與排空 | 同 run 首次 outbox.published_at 為發布記錄時間，包含 confirm 後記帳差。排空為同組 max(completed_at) − max(job.created_at) |
| 已發布待開工 | 對窗內所有工作在首次 published_at 加一、started_at 減一，取正區間並掃描峰值。包含已取件尚未取得鎖的工作，未含窗前存量。只作 DB 估計，不能當 RabbitMQ ready |
| 營運完成 | 同看 provider_work_attempt 的 started_at、settled_at、outcome，另列可開始至取得 owner 的時間及完整 work 最終狀態 |

12/25–26 實機確認單一 `findb.normalize.v1`、prefork concurrency 2。Worker 的
[`normalization_queue.py`](../../backend/app/services/normalization_queue.py)、[`task_queue.py`](../../backend/app/task_queue.py)
及 12/26 Fetcher 的 [member_historical](../../fetcher/src/findb_fetcher/member_historical.py)、
[run_confirmation](../../fetcher/src/findb_fetcher/run_confirmation.py) 與 `origin/main` 的 `398870db` 對應檔案雜湊相符。
未逐日驗證歷史 image。以下邊界影響設計。

- Dispatcher 依 available_at、created_at 取出 outbox，以同一 routing key 發布。Celery 用 late ack、prefetch multiplier 1。
  當時每次 task 建立 pool_size 1、max_overflow 0 的 engine。取得 dataset advisory lock 並重驗 delivery 後才記 started_at。
  同 dataset 串行，鎖預設最多等 10 秒，逾時延後 5–15 秒重新交付。等待超過 10 秒本身不能證明鎖逾時。
- 逐成員 historical 和 FactSet 路徑可保留 16 筆未確認 run，超過才讀最早一筆，結尾排空。單筆讀取等待上限
  30 秒自開始確認起算。其他 daily 路徑須依實作判讀，不能假設所有 Fetcher 都每檔同步阻塞。
  詳見[回補規則](../operations/full_market.md)與[正規化復原規則](../operations/ingestion.md)。

## 執行計畫

### 1. 部署並驗證監測

- 12/28 完成 worker 分段日誌與 FinDB 主機取樣程式。部署後每 15 秒取 worker CPU、Docker 記憶體、
  RabbitMQ ready／unacked／DLQ，每分鐘取 DB 未發布與待開工量、最久等待、首次開工等待分布、
  取得連線及 dataset 鎖耗時、實際延期次數和 Serve p95。EC2、RDS 沿用既有 CloudWatch 指標。
  詳見[操作與驗收](../operations/monitoring.md#normalization-sampling)。
- 日誌新增 delivery_id、entered_at、before_lock_ms 與 cleanup_ms，可逐筆對應 outbox 發布與結算。
  首次等待按 receipt 的 work kind 分組，後續 attempts 不重複計入。鎖耗時包含取鎖交易開銷，
  不能直接視為完全由競爭造成。若耗時集中在等鎖或連線，先驗證該階段能否縮短。
- 本地測試與 production 唯讀取樣不代表已持續發布。先驗收 staging 的 worker 及取樣，再經正式流程部署 production。
  不更動 provider 時間、FIFO、controls、queue 拓撲、並行度或現有告警。

### 2. 收集自然重疊的對照

- 先收集至少三個量級相近的交易日，區分無回補、只有日線回補、含盤中回補。缺乏某一類樣本時使用既有歷史
  與隔離環境重播。按分鐘、dataset、work kind 比較進件率、完成率、p50/p95/p99、末筆排空、
  首輪結算、deadline、回補每小時完成量與最老等待。保留 13 時 HKEX／FinLab 作另一組 daily 對照。
  整窗百分位須用原始樣本重算。

### 3. 用相同進件節奏比較方案

在隔離環境使用脫敏 fixture 重播約 5,840 筆 FMP daily／20 分鐘，分別疊加日線及約 120 筆長耗時盤中工作。
校準各 dataset 耗時分布，另跑同 dataset、daily 對 daily、純回補及突發大量交付。staging 維持一次一個真實 provider。

| 順序 | 實驗 | 決策依據 |
| --- | --- | --- |
| A | 現行共用 queue、2 processes，重播實際重疊負載 | 以量測到的等待、排空時間與回補進度為基線 |
| B | 共用 queue，2 → 3 processes | 只在不同 dataset 能有效並行時採用。比較等鎖、CPU、Serve 和 DB 成本，檢查同 dataset 飢餓 |
| C | daily 與 historical 分流，測 1+1 及 2+1 | 1+1 與 A 比、2+1 與 B 比，分辨隔離與加容量的效果。量純 daily 退化、回補最老等待及閒置容量 |
| D | 若 daily 互擋仍超標，另評估依 dataset 公平派工 | 先證明同 dataset 排隊擠占名額，再考慮增加路由複雜度。每 provider 一條 queue 仍無法隔離同 provider 的不同 lane |

若採 C，先定義 daily、historical、maintenance、rerun 及無 receipt 舊工作的路由表。以穩定 work 歸屬決定，
不可只依 delivery_mode 猜測。初次發布、重試、等鎖延期與 stale repair 必須一致。保留 PostgreSQL durable job、
outbox、delivery fencing、冪等、DQ、dataset lock、publish confirm、late ack 及 DLQ。先部署可消費新舊 queue
的 worker 和健康檢查，再切 dispatcher。回退先恢復舊路由，保留新 consumer 至 ready、unacked 及相關 outbox 排空，
核對 run/job 一致後才移除，禁止清 queue。

### 4. 驗收與停止條件

以下為實驗門檻提案，尚未定為 production SLO。

- 同量級混合負載連跑三輪，FMP daily 等待 p95 ≤ 10 秒、p99 ≤ 20 秒、末筆排空 ≤ 30 秒，
  無超過 60 秒等待。以完整 daily 首輪結算時間和既有 deadline 交叉驗證，避免只把延遲移到收件前。
- 相同觀察窗含排空的回補吞吐至少為 A 混合負載的 90%，不得持續飢餓。純 daily、13 時混合 daily 與
  Serve p95 相對各自對照退化不超過 10%。觀察 host 持續飽和、RDS credit 消耗和連線預算。
- 重播重複交付、worker 中斷、重送、鎖逾時、dispatcher 復原與回退。Canonical、DQ、receipt、summary、
  terminal 狀態須與基線一致。若出現漏件、重複寫入、新增 DLQ、過期 lease 持續累積或資源超出預算，
  停止擴大並退回上一設定。實作時執行 `pnpm check`、受影響的 Backend、Fetcher、Infra 測試及 staging 驗收。
