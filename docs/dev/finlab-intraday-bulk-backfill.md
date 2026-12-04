# FinLab 盤中大量回補（#731 第二階段）

狀態：設計已核准（2026-12-04），實作中。本文件記錄已定事項、實測、設計與 PR 切分；功能完成時整併進
`docs/` 的現行文件後刪除。第一階段（指定日期回補）已上線，規則見
[盤中回補](../operations/full_market.md#盤中回補)。

## 已定事項（Owner，2026-12-04）

1. **沒有分區的交易日以 FinLab manifest 為準**：FinLab 該月沒有列出分區的交易日視為 FinLab 沒有資料，記在證據裡，
   不另外以日 K 佐證。完成的定義是「FinLab 有的都寫進來了」。
2. **名單**：各 dataset 目前發布的盤中名單。
3. **本輪只完成功能**：不規劃補的順序與所需時間。
4. **配額保留 1,000 MB**：帳號用量超過 4,000 MB 就停止，等配額重置。
5. **契約**：`intraday_partition` 新增第 2 版（一檔一月）。四條盤中 dataset 接受 v1 與 v2，current 仍是 v1，daily
   與第一階段照樣送 v1；只有大量回補送 v2。原本決定新增 schema `intraday_month.v1`，但每個 dataset 只綁一個
   schema，改用同一 schema 的新版本（Owner 同日確認）。
6. **回補窗口**：兩個環境的大量回補都不受 `historical_lookback_days` 限制，最早到 2023-01-03。

## 目標

把 2023-01-03（FinLab 盤中最早日期）到盤中 daily 開始前的歷史，四條盤中 feed 全部補進 Canonical R2，直接寫成
月檔。範圍約 940 個交易日。

| 項目 | 數字 | 依據 |
| --- | --- | --- |
| FinLab 用量 | 每個交易日約 95 MB（四條合計），全部約 89 GB | production 11-17 回補實測 95.2 MB |
| Canonical R2 | 月檔每個交易日約 36.6 MB，全部約 34 GB | production 11 月月檔 365.7 MB／10 天 |
| 每日可用配額 | 約 4,000 MB（5,000 MB 減去保留量） | 兩環境 daily 合計每天約 120 MB；配額在台北 08:00 重置 |
| 最短天數 | 約 22 天（受配額限制，僅供參考） | 89 GB ÷ 4,000 MB |

## 現況：第一階段的路徑為什麼不夠

第一階段一個全名單日期四條合計約 2 小時 50 分，940 個交易日要約 110 天。Production 11-17 回補的
`delivery_timing`（股票 1 分 K，1,956 檔，4,304 秒）拆開來看：

| 步驟 | 每檔平均 | 說明 |
| --- | --- | --- |
| FinLab 簽名（download 模式） | 1.30 秒 | 每檔每日一次 |
| FinLab manifest | 0.83 秒 | 每檔每日一次 |
| FinLab 下載 | 0.35 秒 | |
| 對應欄位（map） | 0.004 秒 | |
| Source 往返（prepare、authorize、ingest、prepared、authorization、runs） | 合計約 0.5 秒 | 每筆 delivery 約 6 次 |

一次並行 2 檔，所以每檔實際約 2.2 秒。之後還有兩項成本：每檔每日一個日檔，月底合併時要全部讀回來、重寫成月檔再
刪除日檔。Staging 合併每 20 分鐘只處理 100 個「標的 × 月份」，全部歷史約 21.8 萬個，照現行速度要一個月以上。

## FinLab 實測（staging，2026-12-04）

| 問題 | 結果 |
| --- | --- |
| 拉長查詢範圍是否比較快 | **不會**。manifest 的耗時隨範圍天數增加：1 天 0.85 秒、3 天 1.35 秒、5 個交易日 2.43 秒、10 個交易日 3.37 秒、整月 8～10 秒 |
| 一次簽多個分區 | 最多 5 個（`Download between 1 and 5 partitions per request`）。5 個連續交易日一次簽 2.9 秒；同樣 5 個分區以整月為範圍簽要 10 秒 |
| 並行請求 | 同時 4、8、16 個逐日 manifest，每個仍是 0.7～0.96 秒，沒有被拒絕。FinLab 平台沒有每分鐘請求上限 |
| 計費 | 在**簽名**時計費（簽了不下載也算），manifest 不計費 |
| 單次範圍上限 | 31 個日曆天；32 天回 `bad_response` |
| 已下市的股票 | 2023-01 仍有交易、之後下市的 6 檔，5 檔 FinLab 沒有分區（`not_ready`）；2026-08 才下市的 2867 有。2023-01 以來 FinLab 日 K 有 74 檔下市，約占 3% |

結論：瓶頸是 FinLab 每個請求的延遲，而且延遲跟範圍天數成正比，所以改用月範圍省不了時間。能提速的是**同時多送幾個
請求**，以及把 Source 端的成本從「每檔每日」降到「每檔每月」。

## 設計

### 1. 工作單位：一檔一個月

- 一個 request 指定一個盤中 dataset 和月份範圍。每個月份是一個 item，成員是名單上的標的。
- Fetcher 處理一個成員時，先抓該標的該月每個交易日的分區，再一次交付整個月。
- 只補缺口：已經有索引的交易日不抓；有 daily plan 的交易日（盤中 daily 開始以後）不屬於大量回補，仍用第一階段
  的指定日期回補。

### 2. Fetcher 抓取

- **逐日請求、提高並行**：沿用現有逐日的 manifest、簽名、下載與欄位對應（`native_intraday`）。一個標的的各交易日
  在同一個 worker 內以執行緒並行，預設 8 個請求同時進行。
- 估計：每檔每日約 2.5 秒的請求延遲，8 個並行時每月約 7 秒。四條 feed 每月約 4,644 個「標的 × 月份」，約 9 小時；
  已快於配額允許的速度（每天約 42 個交易日，即約 2 個月），不需要更高的並行。
- 每個交易日的 FinLab 原始檔與對應後的資料列，照現行規則寫入 Raw R2。
- **配額保留**：每個 item 開始前、以及每處理一段成員後讀一次帳號用量。超過「上限減保留量（1,000 MB）」就停止，item 延後到台北
  08:00 配額重置以後再繼續（`provider_quota_wait`）。
- **Daily 優先**：同一條 intraday 執行線有 daily work 排隊或執行中時，大量回補在成員之間暫停，等 daily 結束再繼續。

### 3. 交付契約：一檔一月一筆

`intraday_partition.v2`：一筆 delivery 是一檔一個月。

| 欄位 | 內容 |
| --- | --- |
| `batch.coverage_start_date`、`coverage_end_date` | 該月第一天與最後一天；`data_date` 等於最後一天（backfill 規則），`delivery_mode` 固定 `backfill` |
| `batch.source_raw_ref`、`source_raw_sha256` | 該月 FinLab manifest 回答的原始證據（Raw R2），含標示 `no_trades` 的交易日 |
| `data[0].symbol`、`source_symbol`、`record_kind` | 與 `intraday_partition.v1` 相同 |
| `data[0].days[]` | 每個有資料的交易日（依日期排序、不重複、都在該月內）：`trade_date`、`row_count`、`rows_ref`、`rows_sha256`、`rows_bytes`，以及該日 FinLab 原始檔的 `source_raw_ref`、`source_raw_sha256`。每日的資料列物件與 v1 相同（上限 16 MiB） |

- 不把整月放進一個資料列物件：熱門標的的逐筆一個月可達 25 MB（00631L 在 11 月 10 天已 55 萬列），會超過現行
  16 MiB 的上限。
- Source 收件沿用第一階段的 lease、凍結名單、`delivery_mode == backfill` 與 `source_symbol` 檢查，日期改為檢查
  每個交易日都在該月份、都是開市日、都沒有 daily plan。

### 4. 正規化：直接寫月檔

`IntradayMonthContractNormalizer`：

1. 逐日讀 Raw R2 的資料列物件，以現行的單日規則逐日檢查（`read_rows`）。任何一天不合規則，整筆不寫入。
2. 在 dataset 鎖之下讀出該標的該月現有的索引列。若已有某日，抓取時間較新的一份勝出，規則與日檔相同。
3. 把現有的日子（月檔或日檔）與新的日子合成一個月檔，依交易日分 row group，以版本條件寫入。
4. 在同一個 transaction 更新該月全部索引列為 `month` layout；提交後刪除被取代的日檔。

這與月底合併（`merge_month`）是同一段邏輯，只是多了新交付的日子，所以抽出共用，合併迴圈不需要改。

### 5. 完成證據

每個成員的結果記在 item 的 `result_evidence`：

| 情況 | 結果 |
| --- | --- |
| FinLab 該月有分區的交易日全部寫入 | `data`，列出寫入的交易日 |
| 標的在該月沒有任何分區（尚未上市、已下市或 FinLab 不提供） | `no_data`，證據是該月的 manifest 回答 |
| 單檔錯誤用完重試 | `missing`，item 為 `partial` |

### 6. Dashboard

- 「交付監控 → 歷史回補」選盤中 dataset 時，多一個「整月大量回補」模式，選起訖月份。
- 預覽每個月份的成員數與缺口交易日數。
- 列出 item 的進度、已用配額與暫停原因（配額保留、daily 優先）。

## PR 切分

| PR | 範圍 | 依賴 |
| --- | --- | --- |
| 1 | Backend：`intraday_partition.v2` 契約、`IntradayMonthContractNormalizer`、與月底合併共用的月檔寫入 | — |
| 2 | Backend：月份 item（request 模式、月份名單、缺口交易日）、Source 收件、完成證據與 settle | 1 |
| 3 | Fetcher：月份 runner（逐日並行抓取、一檔一月交付、配額保留、daily 優先） | 2 |
| 4 | Catalog 開放月份模式、Dashboard、現行文件；刪除本文件 | 3 |

部署順序同第一階段：Backend（1、2）先上兩環境，再上 Fetcher（3），最後是 catalog 與 Dashboard（4）。

## 驗收

- **Staging**：只啟動 FinLab，以 1 分 K 回補 2026-10 一個月（兩條）。核對 item 結果、每個月檔的逐日列數與索引
  一致（與 production 11 月核對同一個腳本）、Raw R2 證據、Serve 查得到、用量紀錄、配額保留的停止與恢復。
- **Production**：補 2026-11-02～11-16（與既有的 11 月月檔合併），核對 11 月月檔逐日列數與索引。之後的大量回補
  在 #801 追蹤。

相關：#731、#801、#799、#754、#615、#657。
