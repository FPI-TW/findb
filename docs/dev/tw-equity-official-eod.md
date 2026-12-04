# 台股個股日線：FinLab 為主、證交所與櫃買中心官方行情為輔

> 狀態：設計草案，尚未實作。追蹤 issue：[#832](https://github.com/FPI-TW/findb/issues/832)。
> 完成後依 `docs/dev/` 的規則，把仍有效的內容整併到 `docs/` 的現行文件並刪除本檔。

## 已定事項

Owner 於 2026-12-04 決定（[#832 留言](https://github.com/FPI-TW/findb/issues/832#issuecomment-7413145322)）：

- **架構比照港股 FactSet＋HKEX**：交易所是獨立的 provider 與 dataset，寫入自己的官方表，再以規則寫入
  `market_data_eod`，並留下修正紀錄與 DQ。港股的做法見 [hk-equity-factset-hkex.md](hk-equity-factset-hkex.md)。
- **主從方向和港股相反：FinLab 為主，證交所（`twse`）與櫃買中心（`tpex`）為輔。**
- **排程**：上市 14:30 抓證交所一次；上櫃 15:00 抓櫃買中心一次，因為櫃買要 14:52 才出現。
- **交易所只寫開高低收**：成交股數、成交筆數、成交金額先留空，因為 14:30 的量只有整股一般交易，還不完整。
- **FinLab 到了以後以 FinLab 為準**：FinLab 補上成交量、筆數、金額，並再比一次開高低收。不一致時以 FinLab 為準，
  並記錄修正紀錄與 DQ 警告。
- **FinLab 沒交付的標的**（FinLab 故障，或不在 FinLab 名單）：維持交易所 14:30 的開高低收、量留空，只記錄缺漏，
  等 FinLab 回補；不另外在 18:00 抓官方最終值。

Owner 於 2026-12-04 第二輪決定：

- **名單由交易所自己更新**，並在當天交易所抓取之前先排入名單更新。
- **回補要補成交量**：回補抓到的已是最終值。目標和全部 provider 一樣，盡量補到 2000 年；是否會造成資料分裂，見
  「歷史回補與分裂評估」。
- **DQ 差異不通知**，只記錄。

## 官方端點與發布時間

2026-12-02～12-04 每分鐘監測的結果，細節見 [#832 的監測結果](https://github.com/FPI-TW/findb/issues/832#issuecomment-7412226090)。

| | 證交所 `MI_INDEX`（每日收盤行情） | 櫃買中心 `afterTrading/dailyQuotes`（上櫃股票行情） |
| --- | --- | --- |
| 網址 | `https://www.twse.com.tw/rwd/zh/afterTrading/MI_INDEX?date=YYYYMMDD&type=ALLBUT0999&response=json` | `https://www.tpex.org.tw/www/zh-tw/afterTrading/dailyQuotes?date=YYYY/MM/DD&response=json` |
| 一天的量 | 約 250 KB，約 1,400 檔（不含權證、牛熊證） | 約 2 MB，約 13,700 列（含權證） |
| 首次出現 | 13:51～14:00 | 14:52 |
| 成交量最終值 | 17:24～17:36（加入零股、盤後定價、鉅額交易） | 17:46（加入鉅額交易） |
| 開高低收 | 首次出現後就不再改變 | 首次出現後就不再改變 |
| 歷史 | 2004-02-11 起 | 2007-04-23 起 |

- **14:30 的開高低收已是最終值**：監測三天，所有版本之間開高低收都沒有變過。
- **14:30 的成交量不是最終值**：每天約有 1,330 檔，之後還會加上零股、盤後定價與鉅額交易。所以量留空、等 FinLab。
- **證交所的新舊版本會來回跳**：只發生在成交量變動的時段（14:13～14:56、17:02～17:36），開高低收不受影響。
  14:30 只取開高低收，所以抓一次即可。
- 兩個端點的呼叫方式和現有的 TWSE／TPEx 指數與三大法人相同：都是網頁背後的 JSON，沒有帳號。重用
  `fetcher/src/findb_fetcher/providers/tw_official.py` 的抓取、民國日期解析、封鎖頁重試與格式檢查。
  證交所過密時會回 HTTP 200 加上 HTML 封鎖頁，上限約每分鐘 10 次。
- 沒有整股成交的標的，價格欄是 `--`（證交所 12-01 有 13 檔）。只有零股成交時，最終版的成交量大於 0，但價格仍是 `--`。
- 證交所 OpenAPI 的 `STOCK_DAY_ALL` 是同一份資料，但三天到 21:00 都沒換成當天，也只有最新一天，所以不採用。

## 合併方式

### Dataset 與官方表

- 一個 dataset 只能有一條 Source feed，一條 feed 只有一種 asset class，所以比照 FinLab 的 `tw_equity_eod`、
  `tw_etf_eod` 拆成四個 dataset：

  | Provider | Dataset（暫名） | 範圍 |
  | --- | --- | --- |
  | `twse` | `tw_twse_equity_official_eod` | 上市股票 |
  | `twse` | `tw_twse_etf_official_eod` | 上市 ETF |
  | `tpex` | `tw_tpex_equity_official_eod` | 上櫃股票 |
  | `tpex` | `tw_tpex_etf_official_eod` | 上櫃 ETF |

  同一 provider 的兩條 feed 讀的是同一張表；證交所一天只多一次請求，遠低於限流。
- **官方值存在 `exchange_daily_quote`**，不另開新表。需要擴充：
  - `board` 加入 `twse`、`tpex`；
  - 加 `open`、`trade_count`；
  - 證據網址允許兩個交易所的網址。
  - 港股沒有開盤價，`open` 為 null。
  - contract 升 `exchange_daily_quote.v2`，v1 維持港股可用。
- **官方表存 14:30 抓到的完整一列**，包括當時不完整的成交量，作為抓取當下的證據。不完整的量不會寫進
  `market_data_eod`。
- **不做 Canonical R2 歸檔**：港股歸檔是因為 HKEX 兩個月後就刪除報表；證交所與櫃買中心的歷史都能隨時重抓。
  Raw R2 照常保存當天的回應。

### 寫入 `market_data_eod` 的規則

和港股相反，交易所不會覆寫 FinLab 的值，只會在 FinLab 還沒到時先補一列。

| 情況 | 結果 |
| --- | --- |
| 交易所先到，該日還沒有列 | 新增一列：開高低收來自交易所，成交股數、筆數、金額為 null，`source` 為 `twse` 或 `tpex`，優先序低於 FinLab |
| FinLab 後到 | FinLab 依現行整列寫入規則覆蓋整列，包括成交量。開高低收和交易所不同時，記修正紀錄與 DQ 警告 |
| FinLab 先到（例如重送或回補），交易所後到 | 不改 FinLab 的值；開高低收不同時只記 DQ 警告 |
| 交易所重送，列仍是交易所的 | 更新開高低收 |
| 交易所回補（抓取時間在交易日台北 18:00 以後），該日沒有 FinLab 的列 | 新增或更新整列，**包括成交股數、筆數、金額**，因為此時已是最終值 |
| 交易所回補，該日已有 FinLab 的列 | 不改 FinLab 的值；開高低收或成交量不同時只記 DQ warning |
| 人工修正過的列 | 不動 |
| 交易所當天無成交（價格為 `--`） | 不新增列；交易所 plan 記為 no_data |

- **優先序**：FinLab 的列沿用現行 `source_precedence`（優先序 0）。交易所新增的列固定用較低的優先序（例如
  1000），所以 FinLab 的整列寫入一定會覆蓋它。交易所只「新增或更新自己的列」，不會覆蓋別人的列。
- **修正紀錄沿用 `eod_field_correction`**：FinLab 覆蓋交易所的開高低收、且值不同時，記一筆：
  - `source` 為 `finlab`，`replaced_source` 為 `twse` 或 `tpex`；
  - 記錄前後值；
  - 另開 DQ warning（例如 `EOD_PROVIDER_QUOTE_DIFFERENCE`），作為監控兩邊品質的依據。
- **每日抓取不比對成交量**：交易所 14:30 的量本來就比 FinLab 的最終值少，比了一定不同。回補抓到的是最終值，才比對成交量。
- **是不是最終值，看抓取時間**：daily 一律不寫量；回補只有在抓取時間晚於交易日台北 18:00 時才寫量（監測到的最後變動是 17:46）。
- **FinLab 缺漏的日期**：daily 時維持交易所的開高低收、量留空。之後跑交易所回補時，會補上官方最終的量；FinLab 回補到時再整列覆蓋。
- **DQ warning 只記錄、不通知**（Owner 決定）。
- **寫入順序無關**：沿用港股的同交易日 advisory lock（`lock_quote_date`，market 改為 `TW`）。交易所寫入時鎖住，
  FinLab 寫入時以共享鎖，誰後 commit 誰就看得到前一筆。
- **現行港股修正邏輯不套用台股**：`EXCHANGE_QUOTE_MARKETS` 維持只有 `HK`。台股是另一種模式：先補列，再由 FinLab
  覆蓋並比對。實作時把兩種模式分開寫，不共用「交易所覆寫 provider」的程式路徑。

### 完整性與 Serve

- **兩邊的 plan 各自結算，互不影響**：
  - plan 分類以 `run_id` 連回自己的交付批次：交易所 feed 讀官方表，FinLab 讀 `market_data_eod`
    （`backend/app/services/full_market.py`）。
  - 交易所先補的列屬於交易所的 run，所以 FinLab 該檔的缺漏仍照常回報。
- **交易所 plan 的成員**：
  - 表上有成交的列是 `data`。
  - 價格為 `--` 的列是 `no_data`（無整股成交，可能有零股成交），證據是回應的 Raw R2 位置、SHA-256 與原文那一列。
  - 名單有、表上沒有的是 `missing`。
- **Serve**：
  - `/eod` 會直接回傳交易所先補的列：`source` 是 `twse` 或 `tpex`，成交量相關欄位為 null。
  - FinLab 覆蓋後，`source` 變成 `finlab`。
  - API 文件要說明這個情況：`source` 為交易所時，代表當天的初值，成交量要等 FinLab。
  - 官方行情的四個 dataset，比照港股官方行情 dataset，不列入 Serve 的資料集範圍。

## Backend

- **contract**：`exchange_daily_quote.v2`，加 `twse`／`tpex` board、`open`、`trade_count`，以及兩個交易所的證據網址
  規則。v1 繼續接受港股。
- **migration**：`exchange_daily_quote` 的 `board` 檢查加入兩個值，並新增 `open`、`trade_count` 欄位。
- **normalizer**：寫官方表後，依上方規則補列或比對。FinLab 的 `market_eod` 寫入完成後也要比對；這段比照港股
  FactSet 寫入後的 overlay 掛點。
- **DQ**：
  - error：
    - 最高低於最低；
    - 開盤或收盤不在最高與最低之間。
    - 依據：12-02～12-04 兩個交易所的最終版，共約 19,000 列有價格的列，沒有一列違反。
  - 不能當 error：「有成交量卻沒有價格」。
    - 最終版每天有 3～21 檔是這種情況，例如 12-04 的 1423 只成交 21 股零股。
    - 這些標的在 14:30 時成交量為 0、價格為 `--`，依上方規則記為 no_data。
    - 回補時讀到的是最終版，也要照同樣規則判定，不能當格式錯誤。
  - warning：FinLab 與交易所的開高低收不一致。
- **catalog**：在既有 `twse`、`tpex` provider 下各加兩條 feed：
  - 上市排程 14:30、上櫃 15:00，Asia/Taipei；完成期限沿用排程加 12 小時。
  - 回應的日期不是目標日時，視為尚未發布並重試。
  - 名單、registry、control、credential scope 與 migration 的做法比照 #647 啟用 TWSE／TPEx 時。
  - 加 feed 前，先看 [feed addition 部署注意事項](../operations/deployment.md) 的既有 provider 加 feed 流程。

## Fetcher

- 重用 `tw_official.py`；新增每日收盤行情與上櫃股票行情的解析，欄位表頭不同就停止。
- **每份表一天抓一次、存一個 Raw R2 物件，所有成員共用**；同一 provider 的股票與 ETF feed 讀同一份。
- **逐檔交付**：沿用現行的 member 模型。港股每檔約 1 秒，以此估算：
  - 上市約 1,400 檔，14:30 開始，約 14:55 全部寫入；
  - 上櫃約 900 檔，15:00 開始，約 15:15 全部寫入。
- **名單由交易所自己更新**（Owner 決定）：
  - 沿用 Fetcher 已在用的證交所 ISIN 公開清單（`fetcher/src/findb_fetcher/full_market_universe.py` 的
    `TW_ISIN_STOCK_URLS`、`TW_ISIN_ETF_URLS`），依市場別分成四份：上市股票、上櫃股票、上市 ETF、上櫃 ETF。
    每個官方 dataset 只取自己那一份。
  - **名單更新排在當天抓取之前**：現行機制已經是在排程時刻那一輪先排入名單更新，再排入 daily，佇列先進先出
    （[full_market.md](../operations/full_market.md) 的名單更新時間）。所以只要把四條 feed 設成 `refreshed`，
    名單會在上市 14:30、上櫃 15:00 那一輪先更新。
  - 第一份 baseline 照現行規則，由 Owner 在 Dashboard 手動更新並發布。

## 預估工作量與 PR 切分

| PR | 內容 |
| --- | --- |
| 1 | `exchange_daily_quote.v2` contract、migration（board、`open`、`trade_count`）、normalizer 寫官方表；尚無 dataset 接受 |
| 2 | 台股的補列與比對規則：交易所補列、FinLab 寫入後比對、修正紀錄與 DQ warning、同日 lock |
| 3 | Fetcher：每日收盤行情與上櫃股票行情的解析、Raw R2、成員結果與 no_data 證據；尚未註冊 |
| 4 | 啟用：catalog 四條 feed、migration（dataset、control、credential scope）、seed、Fetcher 註冊、infra、Serve 略過官方 dataset、API 文件 |
| 5 | staging 驗收（14:30／15:00 補列 → FinLab 覆蓋 → 比對）、production 上線、文件整併 |

## 歷史回補與分裂評估

「分裂」指同一檔的日線序列，在不同日期來自不同來源或不同定義，造成前後不連續。2026-12-04 用公開資料抽樣
上市 8 天（2004～2024）、上櫃 6 天（2007～2024）評估：

### 各來源能補到哪裡

| 期間 | 上市 | 上櫃 |
| --- | --- | --- |
| 2000-01～2004-02-10 | **沒有來源**（`MI_INDEX` 最早 2004-02-11；逐檔 `STOCK_DAY` 只到 2010-01-04） | 沒有來源 |
| 2004-02-11～2007-04-20 | **只有證交所** | 沒有來源（`dailyQuotes` 最早 2007-04-23） |
| 2007-04-23 起 | FinLab（整表從 2007-04-23 開始）＋證交所 | FinLab＋櫃買中心 |

- 目標的 2000 年，任何現有來源都補不到。上市最遠 2004-02-11，上櫃 2007-04-23。
- 上市 2004-02-11～2007-04-20 只有證交所，這段的列全部是 `source=twse`，包括成交量。

### 不會造成分裂的部分

- **價格都是原始價**：FinLab 和交易所都沒有還原權值。
- **成交量單位與定義一致**：
  - 兩邊都是「股」。
  - 官方成交股數從 2004 年（上市）、2007 年（上櫃）起就包含零股：抽樣每一年都有約 68%～99% 的四碼個股，成交股數不是 1000 的倍數。
  - FinLab 的最終版在 #597 逐檔核對過，和官方成交股數完全一致。
- **證交所的格式 22 年沒變**：抽樣 8 天都是同樣 16 個欄位；沒有整股成交時，價格都標 `--`。
- **混用來源的日期可以追溯**：每一列都有 `source`，交易所的值被 FinLab 取代時還有 `eod_field_correction`。

### 會造成分裂、必須處理的部分

1. **櫃買中心早期的「無成交」寫成價格 0**：
   - 2007-04-23、2010-07-02 沒有成交的列，開高低收都是 `0.00`（偶爾 `0.01`）。
   - 2014-07-02 起才改成 `---`。
   - 若照字面寫入，會出現收盤價 0 的列，序列中斷。
   - 處理：一律以「成交股數為 0」判定無成交（記 no_data），不看價格欄；價格欄為 0 卻有成交量時，整份表拒絕。
2. **櫃買中心的欄位改過**：
   - 2018-07-02 以前是 17 欄。
   - 2020-10-28 起是 19 欄，多了「最後買量(千股)」「最後賣量(千股)」。
   - 處理：解析器接受這兩種表頭，其他表頭一律拒絕；改變的確切日期在實作時找出。
3. **已下市的標的**：
   - 回補若用目前的名單，2004～2007 只有證交所的那段，會漏掉當年存在、後來下市的標的。FinLab 的整表含約 390 檔已下市標的，兩邊範圍會不同。
   - 處理：四條官方 feed 的 `historical_cohort` 用 `daily_report`，以當天官方表上的代號作為成員。
   - 待確認：FinDB 沒有、只出現在證交所舊表的標的，要不要建立 instrument（見「待決事項」）。
4. **FinLab 與官方的歷史值：已驗證一致**（2026-12-05）
   - 抽樣 13 個交易日（2007-05-02 起約每兩年一天，另加盤中零股上線前後的 2020-10-23、10-28，以及 2026-11-20）。
   - 比對 production Fetcher 的 FinLab 快取（`price#開盤價` 等五張表，2007-04-23～2026-12-04）和官方表。
   - 結果：
     - 兩邊都有成交的 22,741 檔日，開高低收與成交股數**全部相同**。
     - 官方無成交的標的，FinLab 都是空值。
     - 官方有成交的標的，FinLab 沒有一檔缺值。
     - 官方的股票、ETF 代號全都在 FinLab 的表裡。
   - FinLab 表裡另有受益證券（如 `01001T`）與 ETN（如 `020018`），官方表上也有，只是不在這次比對範圍。
   - 結論：2007-04-23 起，交易所回補和 FinLab 的值相同，不會造成分裂，回補只會補上 FinLab 缺漏的日期。
     不必重新討論主從方向。

## 待決事項

- **只存在證交所舊表的標的**（2007 年以前就下市）要不要建立 instrument：
  - 建立：2004～2007 的上市資料完整，但這些標的只有 `twse` 一個來源。
  - 不建立：只記錄為名單外的代號。
