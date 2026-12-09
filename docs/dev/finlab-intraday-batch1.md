# FinLab 盤中資料導入（#564 第一波）設計

> 狀態：已上線（#564 的第一波；2026-12-09 以前稱為第 1 批），production 自 2026-11-18 起每日執行四條盤中 feed。追蹤 issue：
> [#564](https://github.com/FPI-TW/findb/issues/564)。現行行為以下列文件為準：
> [FinLab 盤中 feed](../operations/full_market.md#finlab-盤中-feed)（排程、名單、成員結果與回補）、
> [盤中資料的儲存](../architecture/intraday_storage.md)、[`intraday_partition` 契約](../architecture/ingress_contracts.md#intraday_partitionv1)
> 與 [API 使用說明](../api/api_usage_guide.md#盤中資料)。
> 本檔只保留尚未整併的 FinLab 實測事實、設計理由與未完成項目；整併後刪除本檔。

## 範圍

這裡導入三項台股盤中資料，來源都是 FinLab：

| 項目 | FinLab 名稱 | 處理方式 |
| --- | --- | --- |
| 個股 1 分 K | `tw_minute` | 每日更新（`tw_equity_bar_1m`、`tw_etf_bar_1m`） |
| 逐筆成交 | `tw_tick` | 每日更新（`tw_equity_tick`、`tw_etf_tick`） |
| 盤中 60 分鐘行情 | `tw_price_60min` | 不另外抓取，由 1 分 K 在查詢時彙總（見「60 分鐘行情」） |

需求表上的群組只是規劃時的分類，實作不以群組為單位。歷史回補另由
[#731](https://github.com/FPI-TW/findb/issues/731) 進行。

## FinLab 盤中資料的實測行為

2026-11-16 以正式帳號、SDK 2.3.11 實測。除註明外，樣本是 2330 在 2026-11-13 的資料。

| 項目 | 1 分 K（`tw_minute`） | 逐筆成交（`tw_tick`） |
| --- | --- | --- |
| 取得方式 | `data.get("tw_minute:<代號>", start, end)` | `data.get("tw_tick:<代號>", start, end)` |
| 一次請求的範圍 | 一檔標的，最多 31 個日曆日 | 同左 |
| 資料單位 | 標的 × 交易日，一個 Parquet 檔，附列數、大小與 SHA-256 | 同左 |
| 權限 | 現有帳號可取 | 同左 |
| 歷史起點 | 2023-01-03 | 2023-01-03 |
| 一天的列數與大小 | 266 列，約 14 KB | 7,801 列，約 221 KB（0050：20,449 列，約 589 KB） |
| 欄位 | `stock_id`、`trade_date`、`timestamp`、`session`、`open`、`high`、`low`、`close`、`volume`、`tick_count`、`vwap` | `stock_id`、`trade_date`、`timestamp`、`sequence`、`ts`、`close`、`volume`、`tick_type`、`bid_price`、`bid_volume`、`ask_price`、`ask_volume`、`session` |
| 時間 | `timestamp` 帶 `Asia/Taipei` 時區，是該分鐘的**開始**時間 | `timestamp` 帶時區，到微秒；`sequence` 是當日序號 |
| 時段 | 只有 `regular` | `regular`，另有盤後定價 `after_hours_fixed`（14:30） |

其他行為：

- **只有有成交的分鐘才有 1 分 K。** 2330 是 09:00–13:24 每分鐘一列，加上 13:30 的收盤撮合；1101B 當天只有 1 列。
- **價格未還原**（`price_adjustment=none`）。
- **成交量單位是張**（回應標為 `provider_native`）。2330 當天 1 分 K 合計 28,790，逐筆一般時段合計相同，盤後定價另有
  25；日 K 的成交股數是 30,973,127 股。差額約 7%，來源未確認（可能是零股與鉅額交易）。
- **回應會標明休市日與當日無成交。** 清單裡每個交易日的狀態是 `ready` 或 `no_trades`，另列 `closed_dates`。
- **有「已驗證日曆」的界線。** 查詢超過 FinLab 已驗證的最新交易日會被拒絕（`not_ready`），只查週末也一樣。
  2026-11-16 實測，日曆在 16:26–16:36 之間納入當天，分區在 16:59 左右才建好。
- **不存在的代號與尚未發布回同一種錯誤**（`not_ready`），無法由回應區分。
- **涵蓋上市、上櫃、ETF（含主動式）與特別股。** FinLab 沒有盤中代號的清單，而且有些代號盤中有資料、日 K 的表還沒有
  （例如 2026-11-16 新上市的 7848）。
- 每個分區帶有 FinLab 的版本編號 `generation`（看起來是發布時間的微秒數），隨清單摘要保存。
- FinLab 的 `ts` 欄與 `timestamp` 重複，轉成契約欄位時不保留。

## 設計理由

### 儲存在 Canonical R2，而不是 PostgreSQL

逐筆成交全市場每天粗估數百萬列，一年十億列以上，放進 PostgreSQL 會讓主資料庫的大小與備份時間由它主導；
FinLab 提供的本來就是「標的 × 交易日」的 Parquet 檔，與既有 K 棒收集文件「先暫存、再合併成月檔」的做法直接對得上。
1 分 K 若存進 PostgreSQL，以現有分 K 表每列約 340 bytes（含索引）計，全市場一年約 30–50 GB；逐筆每天約 1 GB，
一年 250 GB 以上。

相對該 K 棒收集文件修正的四點（都是該文件列為風險的項目）：

| 參考文件的做法 | 這裡的做法 | 原因 |
| --- | --- | --- |
| 時間存成不帶時區的台北時間 | 一律存 UTC，另存台北的 `trade_date` | 原做法的實際值取決於執行環境的時區，換到 UTC 主機會偏移 8 小時並產生重複資料 |
| 以（標的、時間）逐列覆蓋，不刪除舊列 | 以（標的、交易日）整天替換 | 重抓同一天時，新回應裡已不存在的列不會殘留 |
| 空回應一律當成略過 | 只有 FinLab 明確標示 `no_trades` 或休市才記為無資料；其他空回應是失敗 | 被限流或配額用盡時的空回應不會被當成「已補完」 |
| 目錄值會被讀取工具推斷成整數（`0050` 變 `50`） | 檔案內的 `symbol` 是字串，查詢一律經 Serve，不讓下游直接讀目錄 | 避免下游各自踩到型別推斷 |

當月先存每日一檔、月份結束才合併成月檔：每天改寫整個月檔的話，逐筆的月檔每天要從 AWS 重新上傳，合計約 3 GB。

### 以物件參照交付，不沿用 `market_minute.v1`

`market_minute.v1` 的分批快照、50 檔一批、成交筆數必須為空、要有成交金額，都與 FinLab 逐檔交付、有成交筆數、
沒有成交金額的資料不合；逐筆成交單檔一天就超過 Source 的 5,000 列與 1 MB 上限。若資料列以 JSON 經 Source 送入，
收到的原文會在 RDS 的 raw 表保存 30 天，逐筆每天約 1 GB，穩定佔用約 30 GB。因此改由 Backend 唯讀 Raw R2，
依物件參照讀取 Fetcher 已轉成契約欄位的暫存檔。

### Fetcher 不在本機保留盤中資料

SDK 預設會把下載的檔存進本機快取，工作 journal 也會保存回應；兩者都關掉或只留 Raw R2 的參照，否則每天各多約
340 MB，Fetcher 主機的磁碟撐不了多久。

## 60 分鐘行情

不另外抓 `tw_price_60min`，由 1 分 K 在查詢時彙總。

依據：2026-11-16 以 2026-11-13 的資料比對，FinLab 自己的 60 分鐘行情與由它的 1 分 K 彙總的結果，2330、0050、6488
的開高低收與成交量完全相同；1101B（當天只有一筆成交）價格相同，差別只在 FinLab 對沒有成交的時段另外保留一列
成交量 0。

彙總規則照 FinLab 的定義：以區間結束時間標示，10:00、11:00、12:00、13:00，最後一根是 13:00 到收盤，標為 13:33。

好處：少一條抓取與一套資料表；`tw_price_60min` 的歷史只從 2026-01-02 起，彙總則可回溯到 1 分 K 的起點；整張表下載
一次要約 25 MB 配額。其他刻度（5 分、15 分、30 分）之後可以用同一個方式提供。

## 已定事項

Owner 於 2026-11-16 確認：

| 項目 | 決定 |
| --- | --- |
| 儲存位置 | 1 分 K 與逐筆都存 Canonical R2 的 Parquet，PostgreSQL 只存索引 |
| Backend 讀 Raw R2 | 同意新增唯讀權限，以物件參照交付 |
| 成交量單位 | 存「張」，照 FinLab 的原值 |
| Shioaji 時期的舊分 K | 新資料用新的 dataset 名稱與新的查詢，舊的兩條 dataset 與 `/minute` 維持現狀（2026-11-23 Owner 決定另開盤中端點、不合併，#658）。是否搬移另行決定 |
| 60 分鐘行情 | 由 1 分 K 在查詢時彙總，不另外抓 `tw_price_60min` |
| 原始檔保存期 | 維持 Raw R2 的 90 天 |
| 欄位轉換的位置 | 由 Fetcher 把 FinLab 的欄位轉成契約定義的欄位，原始檔與轉換後的檔都存 Raw R2；Backend 不解析 provider 專屬欄位 |

## 尚未完成

- 把本檔仍有效的實測事實與設計理由整併到現行文件，然後刪除本檔。
- Native feed evidence（`infra/acceptance/`）的取樣只涵蓋 table-backed 的 feed；盤中的資料在 Canonical R2，
  取樣方式不同，尚未涵蓋。

## 尚未確認

- FinLab 對並行或請求頻率的限制。Daily 同一帳號 2 個並行沒有被拒絕（#753）；整月回補最多 12 天同時抓取。
- 1 分 K 與日 K 成交量約 7% 差額的來源。
- `tick_type` 的語意（樣本只看到 1 與 2）。
