# Versioned Ingress Contract

FinDB只接受provider-neutral、明確版本化的contract。Fetcher先完成provider mapping，再呼叫：

```text
POST /api/v1/source/ingest
```

Backend不為新feed解析provider-specific欄位。精確型別、長度與
`additionalProperties`規則以published JSON Schema為準。

## Identity與envelope

| 欄位 | 意義 | 範例 |
| --- | --- | --- |
| `dataset_key` | 邏輯資料流與治理單位 | `tw_equity_eod` |
| `schema_id + schema_version` | Payload欄位與語意 | `market_eod + 1` |
| `source` | 實際provider | `finlab` |
| `request_key` | 單次抓取追蹤 | Producer可穩定重建的request identity |
| `idempotency_key` | 可安全重送的業務identity | Source、dataset與資料範圍的穩定key |

最小envelope：

```json
{
  "dataset_key": "tw_equity_eod",
  "schema_id": "market_eod",
  "schema_version": 1,
  "source": "finlab",
  "request_key": "finlab_tw_equity_eod_20260724_01",
  "idempotency_key": "finlab_tw_equity_eod_20260724",
  "fetched_at": "2026-07-24T08:00:00Z",
  "payload": {
    "batch": {
      "data_date": "2026-07-24",
      "delivery_mode": "full_snapshot",
      "declared_record_count": 1
    },
    "data": [{"symbol": "2330", "trade_date": "2026-07-24", "close": "1140.00"}]
  }
}
```

上述最小envelope欄位必填；`delivery`只供scheduler delivery選填。`source`與`schema_id`
使用穩定lowercase名稱；`fetched_at`必須含timezone並正規化為UTC。冪等範圍是已認證
`source_client_id + dataset_key + idempotency_key`；同一範圍內重送相同canonical payload、
source及schema/version時回既有run，任一項不同時回`409`。Credential綁定的source與request
不符會在冪等判定前回`403 SOURCE_IDENTITY_MISMATCH`。

內容比對不包含`request_key`、`fetched_at`或`delivery` metadata。Raw retention清除對應
`raw.market_payload`後，不再保證該key可去重；輪替為新的Source client identity也會形成新的
冪等範圍。

Scheduler delivery可額外帶完整`delivery` object：`slot_id`、`scheduled_for`、
`target_data_date`及`work_item_id`必須同時存在。Backend將它保存為run metadata，不
投影到canonical row。

## Batch規則

| 欄位 | 規則 |
| --- | --- |
| `data_date` | 主要業務日期 |
| `delivery_mode` | EOD使用`full_snapshot`、`incremental`或`backfill`；minute固定`sequenced_snapshot`；`intraday_partition`、`panel_table`與`exchange_daily_quote`只接受`incremental`或`backfill` |
| `declared_record_count` | 必須等於`len(data)` |
| `coverage_start_date/end_date` | 跨日期時成對提供，`data_date`等於coverage end |
| `source_raw_ref` | 選填的credential-free provider raw reference；`intraday_partition`、`panel_table`與`exchange_daily_quote`必填 |
| `source_raw_sha256` | 選填的lowercase SHA-256；`intraday_partition`、`panel_table`與`exchange_daily_quote`必填 |
| `sequence/sequence_count` | 分批delivery時成對提供 |

`full_snapshot`代表該資料日完整dataset universe；部分symbol使用`incremental`。
Coverage metadata會保存到run供missing-delivery判定；同日incremental或明確覆蓋預期日期
的backfill可補齊incremental expectation。Rerun不算新的delivery arrival。

## `market_eod.v1`

適用股票／ETF EOD registry scopes（包括 US、HK、TW）；是否公開以 active registry 為準：

- 必填row欄位：`symbol`、`trade_date`、`close`。
- 選填：`source_symbol`、`name`、`currency`、OHLC、`volume`、`turnover`、`total_ticks`。
- 同一delivery的`(symbol, trade_date)`不可重複。
- OHLC、volume與turnover不得為負；high/low必須包住其他已提供價格。
- Dataset沒有default currency時，每列必須提供`currency`。
- Canonical EOD價格為實際成交價（as-traded），不含拆股或股利調整；拆股／股利屬於
  `corporate_action` 事實，不得先調整後寫入行情。Twelve Data daily 與 historical 一律以
  `adjust=none` 抓取；原始 R2 回應即為未調整證據。

## `market_eod.v2`

v2 保留 v1 的欄位、必填性、非負／型別約束、日期、重複鍵與批次限制，只將 OHLC 大小關係
移至 normalizer 逐列 DQ。`high` 必須不低於所有已提供的 `open/low/close`，`low` 必須不高於
所有已提供的 `open/high/close`；其他欄位為 null 時仍檢查已有值。缺少 close、負數或結構錯誤
仍在 Source 入口拒絕整批。

港股（market `HK`）例外：開盤或收盤落在最高、最低之外時照常寫入，DQ 記 `warning`，不擋寫入；
最高低於最低仍是 `error`。HKEX 非收市競價股票的收盤價是最後一分鐘按盤價的中位數，不一定是
成交價；2026-09-21 至 11-18 的 HKEX 日報中，有成交的港股每天約 3.4% 收盤價落在當日最高、最低
之外。FactSet 的開盤價也會高於當日最高。規則集中在 `backend/app/services/ohlc_range.py`，
Admin EOD correction 使用同一規則。

OHLC 衝突列保留原 raw 與 error DQ（含 symbol、trade_date、source_symbol），不建立商品、
不寫入行情／最新價，也不建立該列的 actual-write evidence；有效列正常寫入。混合批次與全錯
批次的 run 均為 `completed_with_errors`，可依原 v2 raw 重跑；這不是完整交付或 no_data 證明。
Source precedence 仍適用，既有其他來源行情不能充當本次寫入證據。

選填的 `unadjusted_open`、`unadjusted_high`、`unadjusted_low`、`unadjusted_close`、`unadjusted_volume`
是 provider 同一天未依分割調整的值，只在列本身可能已被之後的分割調整時送；送任何一欄就必須有
`unadjusted_close`。美股個股（`us_equity_fmp_eod`）的 normalizer 收到這組值就照寫（交易當時的價），
與「列 × 有效分割比例」不符時只記 warning，規則見[公司行動設計](../dev/corporate-actions.md#現行規則2026-12-28-起)；
其他 dataset 忽略這組欄位。

港股 FMP seed 只接受 v2，FactSet 歷史 seed 接受 v1／v2。Serve 對 `market_eod` 明確支援版本 1／2，使用相同唯讀
canonical read model；不支援的版本仍 fail closed。

EOD v2 daily／historical 可結算 `partial`：所有 accepted runs 必須 terminal，原 prepared 已交付
或有合法終結證據，完整 frozen member 集須逐一以本 work 的實際寫入、DQ 或持久 raw 缺漏證據
對帳。資料錯誤不阻止 historical 下一日期；request 最終仍保留 partial。暫時 provider／Source
故障採 close／drain／tail retry，不能視為 partial。供應商無法提供的成員是 unavailable，不讓日期
partial（#593）：mapping gap，以及 `current_release` 回補裡、交易日當天生效的名單都還沒列入的成員
（`not_yet_trading`；判斷條件是同 provider／dataset 有生效日 ≤ 交易日的已發布名單，而這些名單都不含該成員；
早於第一份名單的日期不判定）。只缺 unavailable 成員時，Fetcher 回報的 partial 由 Backend 改記
completed，結算 proof 的 `unavailable` 列出成員與原因；Fetcher 原始回報保留在 `historical_completion`。
FMP 或 FactSet 港股缺列成員若 HKEX 官方日線同一天記為停牌，同樣不算缺漏，列在 proof 的 `halted`。切換與修補方式見
[港股發布與補缺](../operations/hkex.md#港股發布與補缺)。

## `market_minute.v1`

適用 Shioaji 時期保留的`tw_equity_minute`與`tw_etf_minute`，目前沒有現役 producer。每列是一分鐘bar：

- `trade_date`使用台灣本地日期；`market_timezone`固定`Asia/Taipei`。
- `bar_start_time`、`bar_end_time`、`signal_time`為UTC-aware時間，且
  `bar_end_time = bar_start_time + 1 minute`、`signal_time = bar_end_time`。
- 自然鍵`(symbol, bar_start_time)`在同一delivery不可重複。
- `price_adjustment=none`，`trade_count=null`。
- Shioaji `Volume`以lots提供，adapter先乘1,000轉為shares；turnover單位為TWD。
- Shioaji `ts`是台灣wall-clock nanoseconds，必須先以`Asia/Taipei` localize並視為bar end，
  不得直接當成UTC instant。

Minute batch固定使用`sequenced_snapshot`，並帶相同snapshot的`snapshot_id`、
`daily_update_id`、`universe_id`、`symbols_sha256`、`sequence`與`sequence_count`。
`symbols_sha256`是排序後symbols以LF串接UTF-8 bytes的SHA-256。每sequence治理上限為
50個symbols與15,000 rows；runtime payload limits仍可更嚴格。

Minute request identity使用compact、sorted-key JSON：

```json
{"data_date":"YYYY-MM-DD","dataset_key":"...","sequence":1,"snapshot_id":"..."}
```

其SHA-256 digest分別加`mmr:`作`request_key`、加`mms:`作`idempotency_key`；producer不得
自行替換identity算法。

`symbol_statuses`對每個symbol記錄`data`、`expected_no_data`或`error`；非`data`必須提供
reason。無效volume／turnover可映射為`null`，但必須有且只能有一筆對應anomaly；anomaly
包含安全化且不超過500字元的`raw_value`、`reason`及相符的`raw_value_sha256`。不得包含
provider request context、exception、trace、credential或其他敏感內容。

## `futures_eod.v1`

TAIFEX 使用 provider-neutral 的實際到期合約 contract；不是連續期貨序列。
`product_code` 限 TX／MTX／TMF／TE／TF，`contract_month` 是有效月份的 `YYYYMM`、
`YYYYMMW1..W5` 或 `YYYYMMF1..F5`；Universe 與 quote 使用相同格式驗證，保留官方實際到期識別。
`contract_code` 必須等於 `product_code:contract_month`。發布的自然鍵欄位為
`product_code`、`contract_code`、交易所歸屬 `trade_date` 與 `session`
（`regular`／`after_hours`）；同 delivery 不可重複，同合約的兩個 session 可同批交付。

OHLC／volume／settlement／OI 不得為負，high／low 必須包住所有已提供的 OHLC 價格。
OHLC（包含 close）、volume、`settlement_price` 與 `open_interest` 缺漏時保留 null，
不得用 settlement、前日或另一 session 補值；來源明確提供的 0 必須保留。
每筆 canonical quote 至少有一個來源提供的 OHLC／settlement／OI，或正成交量；
發布的 JSON Schema 與 `futures.row.minimum_observation` 語意規則也檢查此條件，供 producer 在交付前驗證。
零成交但仍有 settlement／OI 的資料照常入庫並可由 Serve 查詢。所有行情欄位缺漏且官方
volume 明確為 0 才由 Fetcher 提交具持久化證據的 `no_trade`，不建立空 canonical quote；
volume 也未知時保持 blocked，不視為 no_data。Batch 仍使用共用 EOD coverage、raw
reference 與 count validation；原始 TAIFEX 訊息由 Fetcher mapping，不由 Backend 解析。

## `intraday_partition.v1`

盤中資料（1 分 K、逐筆成交）以物件參照交付：一個 request 代表一檔標的的一個交易日，資料列不在
request 內，而在 producer 已存進 Raw R2 的 Parquet 物件裡。FinLab 的四條盤中 dataset 接受它（daily 與
單日回補），處理見[盤中資料的儲存](intraday_storage.md)。

`data` 固定只有一筆，描述該分區：

| 欄位 | 規則 |
| --- | --- |
| `symbol`、`trade_date` | 標的與台灣本地交易日；`trade_date` 必須等於 `batch.data_date` |
| `record_kind` | `bar_1m` 或 `tick`，必須是 dataset 的 `defaults.record_kind` |
| `rows_ref`、`rows_sha256`、`rows_bytes` | 資料列物件的 `r2://` 參照、SHA-256 與大小（上限 16 MiB） |
| `row_count` | 資料列數，至少 1；`bar_1m` 不超過 1,440 |
| `rows_format` | 固定 `parquet` |
| `price_adjustment`、`volume_unit` | 固定 `none` 與 `lot`（張；上市櫃股票與 ETF 為 1,000 股） |

Batch 的 `source_raw_ref`／`source_raw_sha256` 必填，指向 provider 原始檔，只作為證據保存，Backend
不解析它。`declared_record_count` 固定為 1，不使用 `sequence`；coverage 若提供，必須等於 `data_date`。

資料列物件的欄位由契約定義，發布在 JSON Schema 的 `x-findb-row-layouts[record_kind]`（欄位名稱、
Arrow 型別、可否為空，依序排列）。Provider 欄位到這份配置的對應由 Fetcher 完成：時間一律是 UTC、
`trade_date` 是交易所當地日期、`symbol` 是字串、價格未還原、成交量單位是張。當日沒有成交時不送
request，沿用官方 no-data 證據。

## `intraday_partition.v2`

一檔標的的一個日曆月，只用於[整月大量回補](../operations/full_market.md#整月大量回補)（#731）。四條盤中
dataset 接受 v1 與 v2，current 仍是 v1：daily 與單日回補照樣送 v1。每一天仍是一個獨立的資料列物件，規則與
v1 相同；不把整月放進一個物件，因為熱門標的的逐筆一個月會超過 16 MiB。

| 欄位 | 規則 |
| --- | --- |
| `batch.delivery_mode` | 固定 `backfill` |
| `batch.coverage_start_date`、`coverage_end_date` | 必填，恰為一個日曆月的第一天與最後一天；`data_date` 等於最後一天 |
| `batch.source_raw_ref`、`source_raw_sha256` | 必填，該月 provider 對每個交易日的回答（FinLab manifest），只作為證據 |
| `data` | 固定一筆：`symbol`、`source_symbol`、`record_kind`、`rows_format`、`price_adjustment`、`volume_unit` 與 v1 相同 |
| `data[0].days[]` | 1–31 筆，依 `trade_date` 排序、不重複、都在該月內；每筆有 `trade_date`、`row_count`（`bar_1m` 不超過 1,440）、`rows_ref`、`rows_sha256`、`rows_bytes`（上限 16 MiB），以及該日 provider 原始檔的 `source_raw_ref`、`source_raw_sha256` |

公開的語意規則是 `month.*` 系列；資料列物件的欄位同樣是 `x-findb-row-layouts[record_kind]`。daily 的收件流程
一律拒絕 v2（409），只有整月回補的 work 能送。

## `panel_table.v1`

FinLab 的 `tw_market_panel_early` 與 `tw_market_panel_late` 使用此契約。每個 request 代表一張表在一個資料日的狀態，
以物件參照指向 producer 存進 Raw R2 的 Parquet 資料列。排程與啟用步驟見 [FinLab 每日面板表 feeds](../operations/deployment.md#finlab-每日面板表-feeds)。

`data` 固定只有一筆：

| 欄位 | 規則 |
| --- | --- |
| `symbol`、`trade_date` | `symbol` 是表名（daily plan 的成員），不是證券代號；`trade_date` 必須等於 `batch.data_date` |
| `source_symbol` | 選填。省略或為 `null` 時以 `symbol` 為準。交付 daily plan 時，這個值必須符合凍結名單的 `provider_symbol`，否則回 409 |
| `mapping_sha256` | producer 轉換時依據的字典映射（provider key、欄位名稱的解析方式、欄位、型別與單位）；必須是欄位字典中該表目前的映射 |
| `days[]` | 物件涵蓋的每個日期與該日的列數，1–120 筆，依 `data_date` 排序、不重複，最後一筆必須是 `trade_date`；已發布但沒有列的日期以 `row_count` 0 列出 |
| `row_count` | 物件的總列數，必須等於 `days[*].row_count` 的總和 |
| `rows_ref`、`rows_sha256`、`rows_bytes` | 資料列物件的 `r2://` 參照、SHA-256 與大小（上限 16 MiB） |
| `rows_format` | 固定 `parquet` |
| `source_published_at` | provider 發布這張表最新一個 key 的時間，須含時區 |

- Batch 的 `source_raw_ref`／`source_raw_sha256` 必填，指向一份列出 provider 原始檔的清單，只作為證據保存。
  `declared_record_count` 固定為 1，不使用 `sequence`；coverage 若提供，必須是 `days[0]` 到 `data_date`。
- 一個物件帶最近數十個日期，是因為 provider 的差異檔就是這個範圍；Backend 逐日比對內容，只改寫有變動的日期，
  範圍內的更正因此隨每日更新寫入。
- **欄位字典**是 `backend/configs/panel_dictionary.v1.json`，發布為 `contracts/source/panel_dictionary.v1.json`。
  它列出每張表所屬的 dataset、欄位名稱的格式，以及每個欄位對應的 provider key、Arrow 型別、單位與中英文說明；
  發布的版本另附每張表的 `columns`、`mapping_sha256` 與 `layout_sha256`。新增一張表是改字典，不需要 migration。
- `mapping_sha256` 涵蓋會影響交付值的設定；只改顯示名稱或說明文字不會改變它。`layout_sha256` 只識別儲存的欄位結構。
  兩者分開，是為了讓 provider key、單位或代號解析方式改了、但欄位結構沒變的舊 producer 也被辨認出來。
- 資料列物件的欄位：`data_date`、`symbol`（證券代號，序列型的表則是序列名稱）、`source_label`（provider 原本的欄位名稱），
  之後依字典的順序一個欄位一欄；值欄位都可以是空值。規則發布在 JSON Schema 的 `x-findb-panel-layout`。
- 表不在字典裡、不屬於該 dataset，或 `mapping_sha256` 不是目前的映射時，回 422 `INGRESS_SCHEMA_NOT_ALLOWED`，
  不保存 payload。這項檢查只套用在尚未收件的交付：已收件的交付以相同內容與 idempotency key 重送時，
  即使字典之後改了，仍回既有的 run。
- 筆數與大小（`declared_record_count`、`row_count`、`rows_bytes`）必須是整數，JSON 的 `true` 不接受，與發布的 JSON Schema 一致。
- 索引表是 `panel_partition`：每個（dataset、表、資料日）一列，沒有列的日期不指向任何物件。物件、索引、
  月底合併與讀取見[每日面板表](panel_tables.md)。

`PanelTableContractNormalizer` 處理一個 request：

1. 依 `rows_ref` 讀 Raw R2 的資料列物件，核對大小上限與 SHA-256。
2. 核對內容：欄位名稱、順序與型別與字典相同；總列數與每個日期的列數等於 `days[]`；`data_date`、`symbol`、
   `source_label` 沒有空值；同一日期的 `symbol` 不重複；浮點數不是無限大或 NaN；每一列至少有一個值。
3. 逐日計算資料列的內容雜湊（依 `symbol` 排序後的值，與檔案的編碼無關），與索引比對，只寫入有變動的日期：
   一個日期一個物件 `panel/v1/<dataset_key>/table=<表>/year=<YYYY>/month=<MM>/day=<DD>/part.parquet`，
   與索引、交付證據在同一個 transaction。已合併進月檔的日期被更正時也寫成日檔，下一輪合併再併回月檔。

| 情況 | 結果 |
| --- | --- |
| 任何一列不合規則、資料列物件不存在或與 SHA-256 不符、表不屬於該 dataset，或 `mapping_sha256` 不是目前的映射 | 整個 request 不寫入，已有的物件與索引不變；run 為 `completed_with_errors`，DQ 記錄 `PANEL_TABLE_REJECTED` 與違反的規則 |
| 某個日期的內容與已保存的相同 | 不寫物件。該日期若是這次的 `data_date`，索引改記這次的 run，仍算有資料；其他日期不動 |
| 某個日期已保存的版本來自較新的發布或抓取 | 該日期不寫入。若它是這次的 `data_date`，run 為 `completed`，DQ 記錄警告 `PANEL_TABLE_STALE`，不產生交付證據 |
| 某個日期這次沒有列 | 索引記列數 0、不指向物件；先前的物件不再被讀取 |
| R2 暫時無法讀寫 | 不算資料錯誤；由佇列重試 |

交付證據以表為成員：只有 `data_date` 那一天的索引列指向這次的 run 時，這次交付才算該日的資料。

## `exchange_daily_quote.v1`

交易所官方每日報表的逐檔行情，目前只對應 HKEX 的每日報表（主板與 GEM 各一份），由 dataset
`hk_equity_official_eod`（provider `hkex`）接受。報表行為與合併方式見
[HKEX 官方港股日線](../operations/hkex.md)。

Batch 的 `source_raw_ref`／`source_raw_sha256` 必填，指向 producer 存進 Raw R2 的報表 gzip；
`batch.report` 描述報表本身：

| 欄位 | 規則 |
| --- | --- |
| `board` | `main` 或 `gem` |
| `url` | HKEX 每日報表網址（`https://www.hkex.com.hk/eng/stat/smstat/dayquot/…htm`） |
| `original_sha256`、`original_bytes` | 交易所提供的報表原檔（未壓縮）的 SHA-256 與大小，上限 64 MiB |
| `gzip_bytes` | Raw R2 中 gzip 的大小，上限 16 MiB；SHA-256 即 `source_raw_sha256` |
| `last_modified`、`etag` | 交易所回應的 `Last-Modified`（須含時區）與 ETag |

`data` 每列是報表上的一檔證券，所有 `trade_date` 必須等於 `batch.data_date`，同一 `symbol` 不可重複，
不使用 `sequence`：

| 欄位 | 規則 |
| --- | --- |
| `symbol` | 5 位數代號，保留前導零 |
| `currency` | 必填，該櫃台的幣別 |
| `trading_status` | `traded`（`volume` > 0）或 `no_trade`（`volume` = 0）；停牌或暫停交易的證券不送列 |
| `previous_close`、`close`、`ask`、`bid`、`high`、`low` | 選填、不得為負；報表為 `-` 或 `N/A` 時為 null。沒有開盤價 |
| `volume`、`turnover` | 必填、不得為負；成交股數與成交金額（報表幣別、整數元） |

報表沒有列給某個名單成員時，該成員不送列，改回報 no_data，證據是成員所屬板別的報表（raw digest 與一行摘錄）：

- 報表印為 `TRADING SUSPENDED`／`TRADING HALTED`：`no_data/halted`，摘錄是該行。
- 主板與 GEM 兩份報表都沒有這個代號：`no_data/no_trade`（#812）。報表會列出每一檔開放交易的證券
  （有成交、無成交或停牌），解析程式遇到不認得的行會整份拒收，所以兩份都沒列就表示當天這個代號沒有交易。
  - 常見原因是合股或供股期間交易移到臨時櫃台，例如 01440 改在 02963 交易。
  - 臨時櫃台本身也是名單成員，照常以 data 交付。

數值之間的關係是逐列 DQ，不在 Source 入口拒絕：

- `QUOTE_HIGH_BELOW_LOW`、`QUOTE_TURNOVER_WITHOUT_VOLUME` 是 `error`，該列不寫入。
- `QUOTE_AVERAGE_PRICE_OUTSIDE_RANGE`（成交金額 ÷ 成交股數落在最高、最低之外）只是 `warning`：
  最高、最低不含碎股與特別買賣，2026-09-21 至 11-20 的報表中，有成交的主板列約 1.3%、GEM 約 3.3% 如此。
- 收盤價不與最高、最低比較：非收市競價股票的收盤價是最後一分鐘按盤價的中位數。

Normalizer 第一次遇到某份報表時，以 Worker 的 Raw reader 讀出 gzip，核對 `gzip_bytes`、解壓後的大小與
`original_sha256`，再把 gzip 原封不動複製到 Canonical R2 的
`archive/v1/<source>/daily_quotation/board=<board>/year=<YYYY>/<YYYYMMDD>/<source_raw_sha256>.htm.gz`，
最後在同一個 transaction 寫入索引表 `exchange_report_archive` 與官方表 `exchange_daily_quote`。
物件先寫、索引後寫：中途失敗留下的同內容物件會在重試時沿用；同一份報表（以 `original_sha256` 判定）
之後的成員只核對索引，不再寫入。報表不符時整個 request 的列都以 `EXCHANGE_REPORT_REJECTED` 失敗、
不寫入任何資料；R2 暫時故障則交給 queue 重試。同一檔同一日以 `source_fetched_at` 較新者為準，
舊的抓取不覆蓋新的，記 `SOURCE_PRECEDENCE_REJECTED`。

### 修正 `market_data_eod` 的港股列

`hk_equity_fmp_eod` 在 canonical 寫入前要求同檔同日 HKEX 已確認成交。舊日期回補例外及 `hkex_unverified` 見[發布與補缺](../operations/hkex.md#港股發布與補缺)。FMP 與 FactSet 各自保留既有日線，跨來源補缺只計實際寫入。

港股（`backend/app/services/normalize/exchange_overlay.py` 的 `EXCHANGE_QUOTE_MARKETS`）同一檔同一日
兩邊都有資料時，以官方表的收盤、最高、最低、成交量、成交金額逐欄覆寫 `market_data_eod` 的列：

- 開盤價保留 provider 的值；官方表為 null 的欄位（沒有整手成交的日子沒有最高、最低）也保留 provider 的值。
- 該列的 `source`、`source_priority`、`run_id` 不變，provider 的投遞證據與優先序判斷照舊。
- 寫入順序不影響結果：官方表寫入時修正既有的列；provider 寫入或重抓後，若同日已有官方值就立刻再套用。
  兩邊都先取得同一交易日的 advisory lock 再寫入自己的表，provider 之間共用、官方表獨占，直到 commit；
  後寫入的一方一定讀得到先寫入的一方已 commit 的資料。
- 人工修正過的列（`source_priority` 為 Admin 專用值）一律不動。
- `market_data_eod.field_sources` 記錄值不是來自 `source` 的欄位，例如 `{"close": "hkex"}`；
  Admin 修正的欄位記為 `"manual"`；provider 重寫整列時清為 null，再由官方值重新套用。
- provider 留空的欄位直接補上官方值，只記在 `field_sources`（FactSet 港股列一律沒有成交金額）。
- provider 有送、但值被官方值取代時，在只增不改的 `eod_field_correction` 記一列：被取代的 provider、
  只含被取代欄位的 `before`／`after`（去掉尾端零的十進位字串）、官方報表的 `archive_id` 與套用修正的 run。
- 被取代的收盤價不同，或成交量差異超過官方成交量的 1%，另在套用修正的 run 記
  `EOD_EXCHANGE_QUOTE_DIFFERENCE` warning，供監控 provider 的品質。

## `institutional_flow_summary.v1` 與 `institutional_flow_stock.v1`

TWSE 與 TPEx 每個交易日各發布兩張三大法人表：市場彙總（TWD）與個股（股數）。一個請求只送一整張表，
`data` 只有一列。這一列的 `symbol` 是發布的板別（`TWSE` 或 `TPEX`），也就是 daily plan 的唯一成員；
`source_symbol` 是交易所的表名，`currency` 固定為 `TWD`。

- **共同規則**
  - 只有 `twse`／`tpex` 可以送，且板別必須是來源本身：`twse` 送 `TWSE`，`tpex` 送 `TPEX`。
  - batch 必須帶交易所原始回應的 `source_raw_ref` 與 `source_raw_sha256`。
  - `trade_date` 與 coverage 都必須等於 `batch.data_date`。
  - `delivery_mode` 只能是 `incremental` 或 `backfill`。
- **類別**
  - 細項：`foreign_ex_dealer`（外資及陸資不含外資自營商）、`foreign_dealer`、`investment_trust`、`dealer_proprietary`、
    `dealer_hedge`。
  - 小計：`foreign_total`（只有 TPEx 印）、`dealer_total`。
  - `total` 是三大法人合計。兩個交易所的附註都寫明，外資自營商已計入自營商，所以不納入合計。
- **彙總表**：`categories` 列出各類別的買進、賣出、買賣超金額，類別不重複，五個細項與 `total` 必須都有。
- **個股表**
  - by-reference：表格是 Raw R2 裡的 JSON 物件 `{"columns": [...], "rows": [[...], ...]}`。
  - 欄位順序公布在 schema 的 `x-findb-row-layout`。
  - 請求帶 `rows_ref`、`rows_sha256`、`rows_bytes`、`row_count`，`rows_format` 為 `json`，`volume_unit` 為 `share`。
  - `row_count` 最多 50,000，`rows_bytes` 最多 16 MiB。TWSE 的表連權證一起印，2026-10-05 已有 20,926 列。
  - TWSE 沒有印外資合計，自營商合計也只印買賣超，這些欄位為 null。
  - 權證也照收。
- **DQ（Owner 於 2026-11-24 決定）**
  - Worker 在寫入前逐一檢查交易所印出的關係：
    - 每個買賣超等於買進減賣出；
    - 合計等於 `foreign_ex_dealer + investment_trust + dealer_proprietary + dealer_hedge`；
    - 印出的小計等於它的組成。
  - 任何一列不符，整張表都不寫入，記一筆 `INSTITUTIONAL_TABLE_REJECTED` error，`raw_data.symbol` 是板別，該成員以 invalid 結算。
  - rows 物件的 sha、大小、表頭、列數不符，或代號重複，也是同樣的處理。
- **寫入與比對**
  - 寫入以（表、板別、交易日）為單位整張替換；`source_fetched_at` 較早的送達記為 precedence rejected。
  - 個股列只連到既有的 TW 股票或 ETF instrument，不建立新的；查不到的（例如權證）`instrument_id` 為空。
    同一代號同時是股票與 ETF 時也不連，並記 `INSTITUTIONAL_INSTRUMENT_AMBIGUOUS` warning。
  - 每次寫入也會補連交易日前 30 天內同代號、還沒連上的列。新 ETF 的 instrument 常在上市第一天的表寫入後才建立，
    那天的列等下一張列出它的表寫入時補上（#949）。只往前補、限 30 天，避免連到很久以前用過同一代號的證券。
  - Canonical tables 是 `institutional_flow_publication`、`institutional_flow_summary`、`institutional_flow_stock`。
    寫入時記下 `run_id`，delivery evidence 以板別記為 data。

## `corporate_action_calendar.v1`

FMP 的分割與股息行事曆（#606）。一個請求只送一張表，`data` 只有一列，這一列的 `symbol` 是表名（`splits` 或
`dividends`），也就是 daily plan 的成員。

- **共同規則**
  - 只有 `fmp` 可以送；`delivery_mode` 只能是 `incremental` 或 `backfill`。
  - batch 必須帶 `source_raw_ref` 與 `source_raw_sha256`，指向列出各頁原始回應的清單。
  - `trade_date` 必須等於 `batch.data_date`。`window_start`、`window_end` 是這次交付涵蓋的除權息日範圍（含兩端），
    最長 400 天。
- **資料列**
  - by-reference：Raw R2 裡的 JSON 物件 `{"columns": [...], "rows": [[...], ...]}`，欄位順序公布在 schema 的
    `x-findb-row-layouts`（依表名）。請求帶 `rows_ref`、`rows_sha256`、`rows_bytes`、`row_count`，`rows_format` 為 `json`；
    `row_count` 最多 100,000，`rows_bytes` 最多 32 MiB。
  - `splits`：`symbol`、`ex_date`、`numerator`、`denominator`（正整數）、`provider_type`。
  - `dividends`：`symbol`、`ex_date`、`cash_amount`（十進位字串）、`record_date`、`pay_date`、`declaration_date`、`frequency`。
  - 代號是 FMP 的寫法，`-` 在寫入時換成 `.`（`BF-B` → `BF.B`）。
- **DQ**
  - 資料列物件的 sha、大小、列數或欄位不符；比例不是正整數、金額為負、`ex_date` 不在範圍內；或這次交付會讓範圍內
    超過 20% 的既有事件（至少 20 筆時）被標記為消失：整張表都不寫入，記一筆 `CORPORATE_ACTION_TABLE_REJECTED`
    error，已存的事件不變，該成員當天沒有交付證據，回補與每日以該成員 invalid 結算。
  - 同一檔、同一天、同一類別列出兩次而且值不同：只有該檔該天不寫入，已存的該事件不變、也不標記消失；FinDB 有的商品
    記一筆 `CORPORATE_ACTION_EVENT_REPEATED` warning（列出各列的值），其餘照常寫入。
  - 新增或內容改變的事件：比例 1 比 1 的分割、超過前一日收盤 50% 的現金股息、`ex_date` 不是交易日，各記 warning。
- **寫入**
  - 只連到已有行情的既有美股個股，且除權息日不早於美股個股最早一筆行情（整個市場最早的日期，不是該商品自己的）；
    查不到的列不寫入，只計數。
  - 以（表、範圍）為單位整段取代這個來源的事件：範圍內原本有、這次沒有的事件保留並記下 `withdrawn_at`，之後又出現就
    清除標記。`source_fetched_at` 較早的送達記為 precedence rejected。
  - Canonical tables 是 `corporate_action` 與 `corporate_action_publication`。寫入時記下 `run_id`，delivery evidence
    以表名記為 data。

## Frozen universe 與 daily plan protocol

Control protocol v1 定義在 `backend/app/schemas/full_market.py`，與 ingest JSON Schema
分開。Source key 只可操作自身 provider 與 dataset allowlist：

- `/source/universes` 提交／列出不可變 release，`/{release_id}` 讀取完整成員與 evidence。
  Catch-up 使用 `GET /source/universes?dataset_key=...&as_of=YYYY-MM-DD` 取得該日適用 release；
  不以今天的 published universe 改寫過去分母。
  成員可帶選填的 `name`（官方目錄的證券名稱；超過 200 字截斷、空白視為沒有，都不會讓名單被拒收）。名稱另表保存，不算進 release 的雜湊與變動比例，
  只用來比對改代號候選（#919）；舊 Backend 不接受這個欄位，Fetcher 要在 migration `b4e7c2a9d1f6` 上線後才送。
- `/source/symbol-changes` 提交 provider 觀測到的代號變更清單（僅限逐檔行情的 feed）；Source 只登記沒有疑義的列，
  回應新增、已登記與依原因略過的筆數。規則見[Full market 操作指南](../operations/full_market.md)。
- `/source/delivery-plans` 建立／列出交易日 plan，`/{plan_id}` 讀取 frozen parts。
  列表依交易日降冪，`start_date`／`end_date` 為包含端點的日期篩選，`limit` 為 1–100；
  以 `start_date=end_date=目標日` 與 `limit=1` 找回原 frozen plan，provider 由 Source key 決定。
  TAIFEX 新計畫在日曆略過判定後要求 release effective date 等於目標日；不符時回傳
  `409 {"detail":{"code":"taifex_dated_universe_required"}}`，供 Fetcher 取得該日官方目錄後重試。
  既有凍結計畫與 durable skip 不重新套用此限制。
- `/source/delivery-plans/{plan_id}/outcomes` 記錄 no_data／blocked；回應的計數讀自已更新的
  plan 摘要，`gaps` 為空，完整缺口以 GET plan 取得。

Universe material change 計入新增／刪除與 mapping、分類、幣別、exchange、契約身分等欄位變更；
僅每日 `raw_evidence_ref` 更新不計入 `>2%` 異常門檻。Provenance 仍保留於
不可變 release 成員與 digest，重送相同內容仍使用既有 release。

每 part 最多 50 成員，work item identity 為 `fp1:<part UUID hex>`。Ingest 的 `delivery.work_item_id`
指向 plan part，dataset、provider、日期、member、currency／provider symbol 必須與 frozen
release 一致。重送既有日期只能使用原 release；不得混用新版 universe 補成另一份分母。
同 minute part 可連結多個 symbol 的 sequenced snapshot；canonical row 僅在自身 snapshot／
daily_update group 的所有 sequences 完成後計入 data，其他完成群組不會使部分交付成員完整。

治理中的 Source 實際交付不得使用交易所當地未來交易日，`fetched_at` 不得超過伺服器時間
五分鐘。EOD／minute 的伺服器時間與 `fetched_at` 都須已過 該 plan 凍結的有效日曆收盤（未發布日期使用同市場正常時間）；
缺個別日期時間時，保守採 US 16:00 New York、HK 16:10 Hong Kong（含收市競價）、
TW 13:30 Taipei、TAIFEX regular 13:45 Taipei。TAIFEX after_hours 採歸屬交易日 Taipei 05:00，
不等待日盤收盤。Full market 建立新計畫或略過決策時，也會拒絕未來日期與尚未到正常／已發布收盤的日期。

`no_data` 限 `halted`／`no_trade`，必須有 credential-free HTTPS URL、SHA-256、observed_at、
source_symbol、trade_date、source_status 與 bounded excerpt；futures 同時匹配 session。
`source_status` 必須等於 reason，唯一例外是 `no_trade` 搭配 `no_record`（provider 沒有該成員當日的紀錄）：
只限 `intraday_partition` dataset（目前只有 TW），且同一 provider 同日的日線計劃中該成員為 `no_data`，或該日
canonical 日線由同一 provider 寫入、開高低收都等於前一筆日線的收盤價（provider 當天沒有成交價、以前一個收盤價
補值）時才接受，佐證寫入成員的 `outcome_history`；否則回 409
`{"detail":{"code":"no_data_not_corroborated"}}`，成員維持原狀。
最終 no_data 亦須通過上述交易日／session 收盤限制：伺服器與 evidence `observed_at`
皆已到收盤，`observed_at` 不得超過伺服器時間五分鐘；收盤前仍可登錄非最終 blocked。
缺權限、mapping gap、限流、下載錯誤、空 response 都不能視為 no_data；blocked 原因限
`mapping_gap`／`rate_limited`／`source_error`／`empty_response`／`no_data_exhausted`（no-data 重試用完的最終結果）／
`no_source_row`（provider 已發布的共用檔案沒有該成員的列）／`normalization_failed`（Source 拒收已交付的列，例如 DQ error）。
後兩者原本都記為 `source_error`（#932）；較舊的 Source 回 422 時，Fetcher 改以 `source_error` 回報。
Plan 統計把 `mapping_gap` 成員，以及 `no_data_exhausted` 中新掛牌尚未交易的成員，算作 `unavailable`，不是 blocked。Data 由 canonical reconciliation 判定，producer
不能直接宣告 data completion。

## 發布與dataset declaration

Machine-readable schema：

```text
GET /api/v1/source/contracts/{schema_id}/versions/{schema_version}
contracts/<schema_id>/v<schema_version>.schema.json
contracts/manifest.json
```

Artifacts由backend registry確定性產生，不可手改：

```bash
uv --directory backend run python scripts/export_ingress_contracts.py
uv --directory backend run python scripts/export_ingress_contracts.py --check
```

同一export/check流程也從Backend的`RunFailureCode`單一來源發布
`source/run_failure_codes.v1.json`。Fetcher啟動時從`FETCHER_CONTRACTS_DIR`嚴格載入；
artifact缺失、版本不符或內容不合法時fail closed。

Dataset registry必須聲明schema ID、accepted/current versions、enforcement、market、
asset class及必要defaults／delivery expectation。Dataset scope必須與contract一致。
`intraday_partition` 的 dataset 另須聲明 `market_timezone=Asia/Taipei`、`price_adjustment=none` 與
`record_kind`；一個 dataset 只保存一種盤中資料，其他種類的分區以 `INGRESS_SCHEMA_NOT_ALLOWED` 拒絕。

已發布schema不得原地做breaking change。升級順序固定為：backend同時接受新舊版本、
fixture／shadow驗證、Fetcher切換pin版本、觀察attempt／DQ／freshness、經保留期後停止舊版。

## Producer邊界

- Fetcher不得import backend ORM、normalizer或DB config，也不得直接連FinDB DB。
- Provider raw由Fetcher寫入Raw R2；contract只攜帶credential-free reference。
- 每個provider/client使用獨立Source key、dataset allowlist與rate limit。
- Retry 429、timeout、502、503、504時沿用相同idempotency key。
- 分別記錄fetch、durable accepted及normalization terminal state。
- 所有feed只走`/source/ingest`；不得重新加入direct、market或provider-specific routes。

每日決策依 execution_profile 隔離。POST delivery-plans 可回傳 skipped_calendar；其日期、政策 hash 與來源持久化，不產生 plan 或 no_data。已建立 plan 的 session bounds 不因日曆更新改變。
