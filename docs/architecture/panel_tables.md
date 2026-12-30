# 每日面板表

FinLab 每日更新的面板表（日期 × 證券，或日期 × 少數幾條序列）不放在 PostgreSQL 的行情表，而是以 Parquet 物件存在
Canonical R2；PostgreSQL 只有索引表 `panel_partition`。兩個 dataset 是 `tw_market_panel_early` 與
`tw_market_panel_late`，daily plan 的成員是表，不是證券。

- 交付契約與正規化規則：[`panel_table.v1`](ingress_contracts.md#panel_tablev1)
- 查詢：[API 使用說明](../api/api_usage_guide.md#每日面板表)
- 排程、啟用與回退：[FinLab 每日面板表 feeds](../operations/deployment.md#finlab-每日面板表-feeds)
- 尚未加入的表與後續子批：[第二波設計文件](../dev/finlab-daily-batch2.md)

## 成員與欄位字典

`backend/configs/panel_dictionary.v1.json` 是成員名單、Fetcher 的轉換規則、Backend 的檢查依據與 Serve 說明的
唯一來源，發布為 `contracts/source/panel_dictionary.v1.json`。新增一張表是改字典並發布，不需要 migration。

| 欄位 | 內容 |
| --- | --- |
| `table`、`dataset_key` | FinLab 的表名（也是 plan 的成員）與所屬 dataset |
| `column_kind` | `security`（代號）或 `series`（具名序列；兩者混合的表也用這個） |
| `label_format` | `code`（欄位名稱就是代號）或 `code_name`（「代號 名稱」） |
| `non_trading_days` | 是否會有非交易日的列 |
| `sparse_days` | 是否有些交易日整張表沒有列（沒有符合條件的證券），FinLab 那天不發布；預設 `false`，見下方抓取第 1 步 |
| `fields[]` | 英文欄位名稱、FinLab 的 key、型別、單位、差異檔種類（`recent` 或 `full`）、中英文說明 |

單位照 FinLab 的原值保存（張、股、元、%），不換算。序列型的表若各列單位不同（例如整體市場融資融券統計的張數與金額），
單位是 `by_label`，由序列名稱標明。上市的人民幣計價 ETF 級別（代號以 K 結尾）的價格與金額是人民幣，
涵蓋它們的價格、金額與淨值欄位，單位是 `quote_currency`（該證券的交易幣別），不是 `twd`。FinLab 算出來的欄位只收旗標、彙總與市值，還原價不收。

值的型別與 Fetcher 接受的 FinLab 值：

| 型別 | 接受 | 拒絕（整張表以 `value_type` 失敗） |
| --- | --- | --- |
| `int64`、`double` | 數字；`int64` 必須是整數 | 布林、文字、無限大 |
| `bool` | `true`／`false`、`0`／`1` | 其他值 |
| `string` | 文字，去掉前後空白；空字串為 null | — |
| `date32[day]`（單位 `date`） | 沒有時區的午夜時間、`YYYY-MM-DD` 文字；文字 `None` 為 null | 帶時刻或時區的時間、其他格式 |
| `timestamp[us, tz=UTC]`（單位 `time`） | 帶時區的時間或 ISO 8601 文字，轉成 UTC | 沒有時區的時間（無法確定是哪個時刻） |

日期與時間都不截斷：帶時刻的值寫成日期欄位會被拒絕，而不是只留日期。

## 抓取與轉換

實作在 `fetcher/src/findb_fetcher/providers/finlab_panel.py`，轉換規則全部讀自發布的字典，程式裡沒有表名。

1. 每輪先讀 FinLab 的公開發布索引（不需 token、不計配額），找出目標資料日已發布的表。一張表的每個 key 都必須
   涵蓋到目標資料日，否則視為尚未發布，留給 no-data 重試輪；其他表照常進行。索引讀不到時視為 provider 中斷，
   整輪稍後重試。
   - 字典標為 `sparse_days` 的表例外：沒涵蓋目標資料日的 key，若索引記錄的 FinLab 檢查時間（`completed_at`）
     已晚於 FinLab 排程（`schedule`）在目標資料日的最後一次檢查，就視為該日沒有資料，照常下載並把目標資料日以
     0 列交付。排程讀不懂（只認得分、時為數字或逗號清單，日、月為 `*` 的 cron）、索引沒有檢查紀錄或最後一次
     檢查還沒完成時，仍視為尚未發布。之後 FinLab 若補發該日，下一次交付的差異檔範圍會帶到它並改寫。
   - 例：`esb_attention_disposal` 的排程是每天 18:35 與 21:35；2026-12-16 沒有任何列，21:35 的檢查完成後
     資料日仍停在 12-15。
2. 對已發布的表逐 key 下載差異檔（最近約 40 個索引日）。字典標為 `full` 或沒有差異檔的 key 改讀整張，只保留
   最近 40 個日期。每次下載都經過帳號 governor 並記錄用量；不在本機保留任何檔案。
3. 轉換欄位名稱：`code` 直接當代號；`code_name` 取第一個空白之前的部分，同一代號有多欄時取該日有值的那一欄，
   多欄同時有值且不相等則整張表不交付、該成員記為 invalid；`series` 原樣當成序列名稱。
4. 把範圍內每一天攤平成資料列（一列一個代號，欄位是這張表的各個 key；整列都是空值的不送），寫成 Parquet 存進
   Raw R2 後送出請求。範圍的起點是各差異檔都涵蓋的第一天，終點是目標資料日。該日每個 key 都沒有值，或依第 1 步
   判定沒有資料時，以 0 列交付。
5. 原始差異檔以 `feather` 原樣存進 Raw R2，`source_raw_ref` 指向列出這些檔案的清單。清單的每個檔案記名稱、
   SHA-256 與大小。超過 Raw R2 單一物件上限（`CLOUDFLARE_R2_MAX_OBJECT_BYTES`，兩個環境都是 16 MiB）的檔案依序切成
   多個 `.feather.part` 物件，清單以 `parts` 依序列出各段的參照、SHA-256 與大小，各段依序接起來就是原檔；
   其餘檔案記一個 `ref`。整張下載的 key 常超過上限，例如 `broker_transactions` 的 4 個欄位每天約 64 MB。

一張表是一個子行程作業，每個 key 各取一次授權。2026-12-09 以正式帳號實測 `margin_transactions`（16 個 key、
40 個日期、約 8.9 萬列）：原始檔合計 24 MB、資料列物件 1.4 MB、耗時約 18 秒，子行程記憶體峰值約 340 MB。名單的成員是字典裡該 dataset 的表，證據是公開發布索引；
索引沒有列出某張表全部的 key 時，該成員是 mapping gap。

## 物件

```text
panel/v1/<dataset_key>/table=<表>/year=<YYYY>/month=<MM>/day=<DD>/part.parquet   # 日檔
panel/v1/<dataset_key>/table=<表>/year=<YYYY>/month=<MM>/part.parquet            # 月檔
```

- 欄位是 `data_date`、`symbol`（證券代號，序列型的表則是序列名稱）、`source_label`（FinLab 原本的欄位名稱），
  之後依字典的順序一個欄位一欄。
- 日檔是一張表的一個資料日，依 `symbol` 排序。
- 月檔依（`symbol`、`data_date`）排序，每 4,096 列一個 row group 並寫入 `symbol` 統計。同一個代號整個月的列因此
  落在一個 row group（跨界時兩個），查單一代號時只讀可能含該代號的 row group。
- 參考大小（2026-12 以隨機值模擬 2,700 個代號、16 個欄位、22 個交易日）：月檔約 3.3 MB，footer 約 36 KB，
  單一代號所在的 row group 約 0.2 MB。實際資料重複值多，會更小。
- 日檔與月檔在 Canonical R2，不會到期。FinLab 的原始差異檔、交付清單與轉成契約欄位的資料列物件在 Raw R2，
  和其他 provider 的原始資料一樣由 raw bucket 的 Cloudflare lifecycle 在物件滿 90 天後刪除
  （見[Raw retention](../operations/data_maintenance.md#raw-retention)）。過了 90 天的日期無法從原始檔重新轉換，
  但已寫入的日檔、月檔與索引不受影響。

## 索引表

`panel_partition` 每個（dataset、表、資料日）一列。已發布但沒有資料列的日期也有一列，不指向任何物件。

| 欄位 | 內容 |
| --- | --- |
| `row_count` | 該日的列數 |
| `rows_digest` | 該日資料列的內容雜湊（依 `symbol` 排序後的值，與檔案編碼無關），用來判斷重新交付的日期是否有變動 |
| `layout_sha256`、`mapping_sha256` | 寫入時的欄位結構，以及 producer 依據的字典映射 |
| `source`、`source_fetched_at`、`source_published_at` | 來源、抓取時間與 FinLab 的發布時間 |
| `source_raw_sha256`、`source_rows_sha256` | 原始檔清單與交付的資料列物件各自的 SHA-256 |
| `object_layout`、`object_key`、`object_etag` | 目前保存這一天的物件是日檔或月檔、它的鍵與版本 |
| `run_id` | 寫入或確認這一天的 ingestion run |

**讀取一律先查索引。** 物件裡只取索引指派給它的日期：月檔可能還留著某一天被取代前的資料列。沒有索引的日期
不讀檔，也不列舉 bucket。

## 寫入

一個 request 帶 FinLab 差異檔的整個範圍。`PanelTableContractNormalizer` 逐日比對內容雜湊，只寫入有變動的日期，
每個日期寫成一個日檔（規則見[契約文件](ingress_contracts.md#panel_tablev1)）。差異檔範圍內的更正因此隨每日更新寫入。

某一天自己的交付失敗（例如 2026-12-22 staging 的 `broker_transactions`），之後的交付只要範圍還涵蓋它，就會寫入
這一天。該表在那一天的 daily plan 算 data：plan 分類時，表沒有自己那天交付的證據，但索引有這一天、寫入它的
run 屬於同一個 provider 與 dataset 且已完成，就算寫入（`full_market._stored_panel_tables`）。交付的 run 正規化後，
也會重算它寫入的較早日期的 plan 摘要（`delivery_plan_summary._refresh_panel_window`），由新到舊，與每個交付先鎖
自己那天 plan 的順序一致。這和回補寫入一樣只修正監控：該日的 provider work 維持原本的結算（例如
`failed`／`MANUAL_INTERVENTION_REQUIRED`）。範圍不再涵蓋的日期沒有任何交付寫入，plan 照實記為缺漏。

已經合併進月檔的日期若被更正，照樣寫成日檔、索引改指向它；月檔保留舊的資料列但不再被讀取，下一輪合併時併回。
已合併的日期若變成沒有資料列，索引改為不指向任何物件，月檔不重寫。

## 月底合併

與盤中資料共用同一個合併流程與設定（見[盤中資料的月底合併](intraday_storage.md#月底合併)）：月份結束超過
`INTRADAY_MERGE_GRACE_DAYS` 後，Worker 把一張表該月的日檔合併成月檔，更新索引，再刪除日檔。合併的單位是
「表 × 月份」，每輪最多 `INTRADAY_MERGE_BATCH_SIZE` 個（盤中與面板各自計算）。

- 正規化優先、dataset 鎖、版本條件寫入，以及「月檔寫入後、索引提交前中斷，下一輪依索引重做」都與盤中相同。
- 合併前逐日核對：日檔必須是索引記錄的版本，物件裡該日的列數必須等於索引。不一致時這個月份不合併、不覆蓋，
  其他月份照常進行。
- 合併不改 `rows_digest`、`row_count`、`run_id` 與來源欄位，只改物件的位置與版本。
- 同一個月份裡各日期的欄位結構不同時（字典新增欄位之前與之後寫入的日期），依欄位名稱合併，缺少的欄位補空值；
  這與查詢對「該日期沒有這個欄位」回傳 null 的結果一致。同名欄位的型別不同則無法合併，該月份維持日檔並記錄警告。

## 讀取

Serve 的 `/serve/panels/{table}`（`app/services/serve_panels.py`）：

- **單一代號的時間序列**：日檔讀整個物件後取該代號；月檔以 byte range 讀 footer，再只讀可能含該代號的
  row group，並指定索引記錄的版本。一頁最多 `page_size` 個日期、40 個物件，超過時以 cursor 續查；
  範圍上限 366 個日曆日。
- **單一日期的橫斷面**：日檔就是該日；月檔讀整個物件後取出該日，列數必須等於索引。
- 最近讀過的資料列依物件版本留在記憶體（每個行程 64 MiB），物件被取代後不會再被命中。
- 物件不是索引記錄的版本時，重讀索引再試一次；仍不一致回 503 `PANEL_DATA_CHANGING`。

## 尚未實作

- 歷史回補：兩條 feed 的 historical 為 `unsupported`，Owner 2026-12-30 決定先不做；資料從首次交付帶入的最近約
  40 個索引日開始，之後是每日更新。
  某一天的交付失敗時，只能等之後的交付在範圍內寫入（見「寫入」）。
  列在 [#904](https://github.com/FPI-TW/findb/issues/904)。
