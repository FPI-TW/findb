# FinLab 每日更新資料導入（第二波）設計

> 狀態：設計方向已由 Owner 於 2026-12-09 核准（見「已定事項」）。2A 的機制與第一批 5 張表已上線
> （production 2026-12-11），其餘的表已加入字典、待部署；現行做法見[每日面板表](../architecture/panel_tables.md)；本文件只留尚未完成的部分：
> 2A 其餘的表、2B、2C 與待決定的項目。各子批的細部設計在取樣之後補上，各自再經 Owner 核准。
> 追蹤 issue：[#904](https://github.com/FPI-TW/findb/issues/904)（承接
> [#564](https://github.com/FPI-TW/findb/issues/564)）。第一波的盤中資料見
> [盤中資料的儲存](../architecture/intraday_storage.md)。

## 範圍

Owner 於 2026-12-09 把導入分成三波，取代需求表原本的兩波與 2026-11-15 的四批：

| 波次 | 範圍 | 狀態 |
| --- | --- | --- |
| 第一波 | 已上線的 FinLab dataset：台股股票與 ETF 的日 K、1 分 K、逐筆成交 | 已上線 |
| 第二波 | 第一波以外、每日更新的資料 | 本文件 |
| 第三波 | 非每日更新的資料 | 尚未開始；後續再評估怎麼週期性更新 |

先前的文件與留言所稱的第 1、2、3 批，依序就是第一、二、三波。需求表上的群組只是規劃時的分類，
實作的單位是每一個 key；一個 key 屬於哪一波，只看它在 FinLab 的更新頻率。

2026-12-09 以 FinLab 的公開資料目錄與公開發布索引重新盤點，兩者都不需 token、不計配額。
更新頻率以 2026-11-15 與 12-09 兩次目錄快照之間新增的列數判定（台股 18 個交易日、美股 16 個）。

| 形狀 | 表 | key | 首次下載量粗估 | 內容 |
| --- | --- | --- | --- | --- |
| 台股面板（日期 × 證券） | 41 | 327 | 約 2.3 GB | 融資券、借券、外資持股、零股、盤後定價、本益比、興櫃、可轉債等 |
| 台股序列（日期 × 少數幾條序列） | 17 | 132 | 約 0.01 GB | 整體市場融資券、漲跌家數、當沖統計、期貨三大法人等 |
| 台股長表（一列一筆紀錄） | 56 | 509 個欄位 | 約 1.8 GB | 公告、事件、主檔、券商分點、選擇權等 |
| 美股面板 | 12 | 151 | 約 2.0 GB | 行情、財務比率、分析師共識、評級等 |
| 美股長表 | 3 | 26 個欄位 | 約 0.01 GB | 配息與分割事件、公司基本資料 |
| 合計 | 129 | 1,145 | 約 6 GB | |

- 另有 32 個每日更新的 key 不在上表：10 個屬於第一波（五張價格表，以及由 1 分 K 彙總的 60 分鐘行情），
  22 個已改由 TWSE／TPEx 官方來源取得（#647），不再從 FinLab 導入。
- 首次下載量是「非空儲存格數 × 3 bytes」，依 2026-11-16 實測的五張價格表校正，只能當數量級。
- 需求內非每日更新的 976 個 key 屬於第三波，不在本文件。
- Owner 於 2026-12-09 決定海外資料（美、港、日、韓、英）先不處理：上表美股的兩列（177 個 key）暫不導入，
  第二波目前要做的是台股的 114 張表、968 個 key。
- 需求表中 547 筆沒有 API Key 的項目不處理。

面板的更新節奏不只一種，設計時要分開處理：

| 節奏 | key（台股） | 例 |
| --- | --- | --- |
| 每個交易日一列 | 285 | 融資券、借券、零股、本益比 |
| 每個日曆日一列 | 102 | 董事長兼任總經理、獨立董事兼任、營益分析彙總（歷史多從 2026-05 起） |
| 不規則（索引含未來日期） | 54 | 鉅額交易、上櫃除權息、庫藏股 |
| 稀疏或 11-15 後新增 | 18 | 上市除權息 |

59 張長表的大小差異很大：

- 46 張每個交易日新增不到 200 列，其中 22 張沒有日期範圍，是每次整份發布的參考快照（公司基本資料、
  證券分類、下市櫃公司）。
- 少數幾張很大：券商分點（每個交易日約 6 萬列，累計 1.1 億列）、選擇權日行情簡表（約 2 萬列）、
  董監事持股餘額明細（約 1.4 萬列）、興櫃分點進出（約 1.4 萬列）、選擇權流動性（約 9 千列）。
- `tw_option_recent_trades`（選擇權逐筆）只保留最新一個交易日，單日 19 萬到 73 萬列。
  開始擷取之前的每個交易日都拿不回來。

1,145 個 key 中有 367 個標示需要 VIP 權限；38 張表的歷史從 2026 年才開始。

## 與現行機制的差距

| 項目 | 現行（FinLab 日 K） | 第二波照做的結果 |
| --- | --- | --- |
| 取表 | SDK 把整張表快取在 Fetcher 本機，每天差異更新 | 五張價格表的快取是 515 MB；六百多個面板 key 的快取放不進 40 GB 的磁碟。不留快取則每天整張重抓，約 6 GB，超過每日配額 |
| 交付 | 逐成員，一檔一個請求，每個 0.33–0.52 秒 | 每加一張表，每個交易日多約 11–21 分鐘；一百多張表一天跑不完 |
| 儲存 | 行情專用的 canonical 表 | 沒有可以放面板、事件、參考快照的地方 |
| 完成度 | 交易日 × 凍結的證券名單 | 事件表沒有固定分母；「今天沒有公告」是正常結果 |
| 查詢 | Serve 只有行情與三大法人 | 沒有對應的查詢 |

表級交付已有先例：`institutional_flow_stock.v1` 一個請求送一整張表，資料列以物件參照交付，
daily plan 的唯一成員是板別（[契約文件](../architecture/ingress_contracts.md#institutional_flow_summaryv1-與-institutional_flow_stockv1)）。
2026-11-12 在 #504 移出範圍的是「同一個 part 的多檔合併成一筆 `market_eod` 請求」（P4b），
與這裡把一張表當成一個成員不同。

## 設計方向

以下方向已由 Owner 於 2026-12-09 核准。

### 治理單位：少數幾個 dataset，plan 的成員是 FinLab 的表

不替每張表各建一個 dataset（一百三十張表就是一百三十條 feed、一百三十份每日 plan）。
依「形狀 × 市場 × 節奏」建立少數幾個 dataset，daily plan 的成員是表：

- 名單（universe）是「這個 dataset 收哪些表、每張表有哪些欄位」，也就是欄位字典。新增一張表是發布新的名單，
  不需要 migration 或 catalog 變更。
- 完成度沿用現有的算式，分母是表的數量：`expected = data + no_data + missing + blocked + unavailable`。
- 每個成員的交付單位是「一張表 × 一個資料日」。

### 交付：以物件參照送一張表當天的資料列

- Fetcher 把 FinLab 的原始檔，以及轉成契約欄位的資料列（Parquet）存進 Raw R2，請求只帶參照、雜湊與列數。
  欄位轉換在 Fetcher，Backend 不解析 provider 專屬欄位。
- 每個請求帶 FinLab 的發布版本（發布時間與內容雜湊）。同一張表同一資料日以較新的版本為準，舊版本不覆蓋新版本。
- 面板送當天那一列攤平後的結果：一列一檔證券，欄位是這張表的各個 key。
- 小型長表每次發布送整張表，由 Backend 與上一版比對後寫入新增與變更的紀錄。內容與上一版相同時仍然交付，
  這筆「已查到這個發布版本、沒有變動」的發布紀錄就是完成的證據，不需要另一種 no_data。

### 取表：面板每日只取差異檔，不在本機保留整張表

2026-12-09 取樣確認（見「取樣結果」）：

- **面板**：每個 key 另有一個差異檔（`.recent`），內容是最近 40 個索引日、全部欄位。每日抓取只下載差異檔，
  取出目標資料日的列；不保留整張表的快取，記憶體與磁碟都不隨歷史長度成長。
- **小型長表**：沒有差異檔，每次發布都是整張表，但檔案很小（取樣的兩張是 35 KB 與 460 KB），每日整張下載。
- **大型長表**：券商分點、興櫃分點、重訊公告、集保餘額、期貨大額交易人五張有 `.delta`；其餘大型長表
  （例如選擇權日行情簡表）沒有任何差異檔，怎麼取要在 2C 的設計決定。
- 整張面板只在回補歷史時下載一次，直接轉成月檔或年檔後刪除。

### 抓取時機：依 FinLab 的公開發布索引，不依固定時刻

各表的排程分散在台北 15:00 到隔天 08:45。FinLab 有一份公開的發布索引（不需 token），列出每個檔的
發布時間、內容雜湊與資料日。

- Fetcher 先讀索引，只抓已經發布目標資料日的表；尚未發布的表等下一輪，不消耗配額。
- 索引的內容雜湊沒有變就不重抓。
- 各 dataset 的完成期限依表的排程訂定；隔天早上才發布的表（例如當日可借券賣出股數）要歸在期限較晚的 dataset。

### 儲存

| 資料 | 位置 | 原因 |
| --- | --- | --- |
| 面板、大型長表 | Canonical R2 的 Parquet，PostgreSQL 只存索引，沿用盤中資料的做法 | 台股面板的歷史約 1.5 億列（證券 × 日期）、美股約 0.9 億列、券商分點 1.1 億列；放進 PostgreSQL 估計 30–60 GB，RDS 配置是 100 GB |
| 小型事件與參考長表 | PostgreSQL：一張通用的紀錄表，加一張發布紀錄表 | 列數少；要保存首次觀測時間與每次發布的版本，需要逐列更新與查詢 |

- 紀錄表保存 `first_seen_at`（FinDB 第一次看到這筆紀錄的時間）與來源的發布版本，更正不覆寫舊版本。
  首次觀測時間只能從開始擷取那天起算。
- 參考快照（沒有日期範圍的長表）每次整份比對，只在內容變動時寫入新版本。

### 查詢

每一種儲存各一組 Serve 查詢，欄位字典隨 OpenAPI 公布（英文在前、繁體中文在後）。
面板的兩種讀法（單一證券的時間序列、單一日期的橫斷面）決定 Parquet 物件怎麼分割與排序，
要在第一個子批的設計定案。

## 子批次

| 子批 | 內容 | 需要的設計 |
| --- | --- | --- |
| 2A | 台股每個交易日更新的面板與序列，248 個 key，含 `price` 還沒抓的 key（成交金額、成交筆數、最後揭示買賣價量） | 表級交付、面板儲存與查詢、依發布索引抓取 |
| 2B | 台股小型長表，以及每個日曆日更新、不規則的面板（174 個 key） | 事件與快照的完成條件、首次觀測時間、紀錄表 |
| 2C | 台股大型長表（券商分點、選擇權日行情、選擇權逐筆等） | 長表的 Parquet 儲存與查詢 |

子批依序進行，各自走「設計核准、實作、staging 驗收、production」，設計寫在本文件後續的章節。
每日更新先上線，歷史回補另行決定，與第一波的盤中資料相同。

2A 的 248 個 key 是每個交易日更新的 285 個，扣掉重疊的 20 個、不收的還原價 4 個、海外市值 5 個與盤後定價 8 個。
重疊的 20 個比對後收 5 個（`stock_index_price`、`stock_index_vol`，見「暫不處理與待決定的項目」），一起放在 `late`。

`tw_option_recent_trades`（選擇權逐筆）只保留最新一個交易日。Owner 決定不先歸檔原始檔，
隨 2C 處理；2C 上線前的資料不回補。

## 暫不處理與待決定的項目

Owner 於 2026-12-09 決定：

| 項目 | 狀態 | 說明 |
| --- | --- | --- |
| 海外資料（美、港、日、韓、英） | 先不處理 | 美股每日更新的 177 個 key（原規劃的子批 2D）與非每日更新的 142 個 key、港日韓英 48 個群組，以及掛在台股目錄下的 5 個海外市值欄位。表名與 FMP 的端點名稱相同，來源是否就是 FMP 沒有查證 |
| 547 筆未提供 API Key 的項目 | 不處理 | 需求表沒有對應的 FinLab key，也沒有使用情境 |
| 盤後定價（`after_market_fixed_price`，8 個 key） | 不收（Owner 2026-12-30） | 欄位含權證，共 107,711 欄；每日差異檔約 530 MB，是 2A 其餘 41 張表合計的 4 倍 |
| 與現行來源重疊的台股表 | 收 `stock_index_price`、`stock_index_vol`；`futures_price`、`world_index` 不收（Owner 2026-12-30） | 共 20 個 key。2026-12-30 以最近約 40 個交易日的差異檔與 production 逐日比對（結果貼在 [#904 的留言](https://github.com/FPI-TW/findb/issues/904#issuecomment-8207009331)）：重疊部分都未還原、單位一致，數值相同，差別在涵蓋範圍。`futures_price` 每個商品只有近月、沒有結算價，FinDB 的 TAIFEX 有全部月份與結算價，要其他商品時擴充 TAIFEX 名單。`world_index` 是海外指數，屬「海外資料先不處理」，需要時加進 FMP 的指數名單。兩張指數表的其餘內容（約 490 個指數、98 個成交分類）現行來源沒有，以面板保存；`^TWII`、`^TWOII` 的正式值仍是 TWSE、TPEx |

## 取樣結果（2026-12-09）

以正式帳號、SDK 2.3.11 在本機執行，共用掉約 15 MB 配額。只取差異檔與兩張小型長表。

| 取樣的檔 | 結果 |
| --- | --- |
| `margin_transactions:融資買進.recent`（交易日面板） | 40 列 × 2,744 欄，2026-10-12 至 12-08，1.57 MB |
| `tw_etf_pcf_daily:basket_units.recent`（VIP） | 40 列 × 365 欄，0.15 MB |
| `margin_balance:融資券總買進.recent`（序列） | 40 列 × 6 欄，7 KB |
| `chairman_ceo_duality:公司名稱.recent`（VIP，日曆日） | 59 列 × 2,006 欄，2026-10-11 至 12-08，內容是字串，1.11 MB |
| `block_trade:證券名稱.recent`（不規則） | 41 列，到 12-09 |
| `dividend_otc:除權息前收盤價.recent`（不規則） | 27 列，索引到 12-10（含未來日期） |
| `company_basic_info.recent`（參考快照） | 2,378 列 × 42 欄，就是整份快照，0.68 MB |
| `important_info_announcement.delta` | 2,243 列，2026-11-25 至 12-09，1.45 MB |
| `disposal_information`（整張） | 8,249 列 × 10 欄，0.46 MB |
| `warning_accumulated_count`（整張，VIP） | 1,026 列 × 11 欄，35 KB |
| `trading_attention`、`tw_option_daily_summary`、`insider_shareholding_transfer_declaration`、`disposal_information`、`warning_accumulated_count`、`important_info_announcement` 的 `.recent` | 不存在 |

- **面板的差異檔是最近 40 個索引日**（交易日面板就是 40 個交易日，日曆日面板約 59 天）。
  這個範圍內的更正會隨每日更新寫入。
- **帳號的角色是 VIP**，取樣的 VIP key 都取得到。
- **計費發生在索取下載簽章時，金額等於檔案大小**；簽章取得後不論有沒有下載都已計費。
- **面板的欄位名稱不一定只有代號。** `margin_transactions`、`dividend_otc` 的欄位是「代號 名稱」，
  同一個代號會因為改名或尾端空白出現多欄。Fetcher 轉換時要取出代號並合併同代號的欄位，規則在 2A 的設計訂定。
- **長表都有 `stock_id`、`date`，多數另有 `key_date`**，可以當作識別一筆紀錄的起點；各表是否足以唯一識別，
  要在 2B 逐表確認。
- 取樣時 production 的 daily 正在執行，沒有遇到拒絕或限流。

還沒做的：各表實際的發布時間與定稿時間（公開索引可以持續記錄，不需 token）。

## 已定事項

Owner 於 2026-12-09 確認：

| 項目 | 決定 |
| --- | --- |
| 子批次 | 台股拆成 2A、2B、2C 三個子批，依序進行；美股（原 2D）隨海外資料先不處理 |
| 儲存位置 | 面板與大型長表存 Canonical R2 的 Parquet，PostgreSQL 只存索引；小型事件與參考長表存 PostgreSQL |
| 治理單位 | 少數幾個 dataset，daily plan 的成員是 FinLab 的表；不替每張表各建一個 dataset |
| 取樣下載 | 放行；不再評估額度，只確認設計需要的事（2026-12-09 已完成） |
| `tw_option_recent_trades` | 不先歸檔原始檔，隨 2C 處理 |
| 歷史回補 | 每日更新先上線，回補在各子批上線後再決定；2A 已決定先不做（2026-12-30） |

2A 的設計前提（同日確認）：

| 項目 | 決定 |
| --- | --- |
| dataset 的切分 | 依排程時間分成兩個 dataset：`tw_market_panel_early`（20:00）與 `tw_market_panel_late`（22:00），見「2A 細部設計」 |
| FinLab 算出來的欄位（`etl:*`） | 旗標、彙總與市值照收；還原價（`etl:adj_open`、`adj_high`、`adj_low`、`adj_close`）不收，還原價由自己的調整因子表提供 |
| 代號 | 原樣保存；只連到已存在的 instrument，不替權證、興櫃、可轉債等建立新的 |
| 單位 | 照 FinLab 的原值保存，單位寫進欄位字典並在 Serve 的說明標明 |
| 舊日期的更正 | 差異檔涵蓋範圍內（最近 40 個索引日）的更正隨每日更新寫入；更早的更正不偵測，歷史回補完成後再評估是否定期整張比對 |
| 查詢 | 單一證券的時間序列與單一日期的橫斷面都支援，Parquet 的分割以時間序列為主 |

## 目前的配額用量

2026-12-09 讀取 production 帳號 governor 的紀錄（12-02 至 12-09，明細在 #904 的留言）。配額每日 5,000 MB，
台北 08:00 重置，staging 與 production 共用。

- 沒有整月回補的日子，全部 FinLab 抓取（日 K、1 分 K、逐筆）一天用 190–500 MB。
- 整月回補執行時每小時約 70–120 MB，全天執行的那天最高 1,742 MB，是配額的 35%。
- 現有五張價格表的每日差異更新每張計費約 1.5 MB。
- 台股整段歷史的首次下載粗估約 4 GB，一到兩天放得下。

## 尚未確認

- 港、日、韓、英四個市場不在公開目錄，但公開發布索引有它們的檔：每個市場 14 張表、295 個檔，
  需求表的 48 個海外群組都對得上。海外資料先不處理，權限、歷史與形狀沒有再查。
- FinLab 自 2026-09-19 起保留財報的歷次版本（`financial_statement_vintage_*`），這是第三波修訂版本設計的輸入。

## 2A 細部設計

> 狀態：Owner 於 2026-12-09 核准（決定列在本節最後）。契約、欄位字典、抓取、儲存、月底合併與查詢都已實作，
> 內容已移到[每日面板表](../architecture/panel_tables.md)、[`panel_table.v1`](../architecture/ingress_contracts.md#panel_tablev1)
> 與 [API 使用說明](../api/api_usage_guide.md#每日面板表)。本節只留加入其餘表時還需要的資訊。

### 範圍與逐表取樣

2A 是台股每個交易日更新的面板與序列。盤後定價（`after_market_fixed_price`）不納入（見本節最後的決定），
所以是 41 張表、248 個 key。

2026-12-09 對原本的 42 張表各取一個 key 的差異檔（約 89 MB），加上公開目錄的型別資訊：

- **欄位（column）有三種**：證券代號（32 張表）、具名序列（例如 `上市`、`上櫃`、`10Y`；8 張表），以及兩者混在一起的 2 張
  （`qfii_top_and_industry` 有 47 個代號與 64 個類股名稱，`market_transaction_info` 同理）。
- **值的型別不只有數字**：各 key 的型別有整數、浮點數、字串、布林與日期時間。
- **6 張表的欄位名稱是「代號 名稱」**，同一個代號因改名而出現多欄：`margin_transactions`（233 個重複）、
  `security_lending`（272）、`security_lending_sell`（229）、`after_market_odd_lot_trade`（404）、
  `price_earning_ratio`（127）、`after_market_fixed_price`（57,785）。
- **有 3 個取樣的 key 沒有差異檔**：`etl:broker_transactions:top15_buy`、`change_transaction:變更交易`、
  `etl:lending_fee_volume`。沒取樣到的 key 可能還有，Fetcher 要能改用整張下載。
- **部分表含非交易日的列**：`company_issued_share_history` 的 50 列中有 9 列在週末，市值（`etl:market_value`）45 列中有 3 列。
- **有些表不是每個交易日都有列**：`esb_attention_disposal` 41 個交易日只有 37 列。
- **每日差異檔的下載量**：`after_market_fixed_price` 一個 key 就是 64.6 MB（107,711 欄，含權證），8 個 key 每天約 530 MB；
  其餘 41 張表合計每天約 135 MB。

### Dataset 與排程

Catalog 規定完成期限固定是排程開始後 6 小時，所以依完成期限分組實際上是依排程開始時間分組。
Owner 定為 20:00 與 22:00 兩組：

| dataset | 排程（台北） | 完成期限 | 成員 |
| --- | --- | --- | --- |
| `tw_market_panel_early` | 交易日 20:00 | 隔日 02:00 | 20:00 前發布的表，22 張 |
| `tw_market_panel_late` | 交易日 22:00 | 隔日 04:00 | 20:00 之後發布的表，19 張；其中 5 張在 22:00 之後才發布，由重試補齊 |

分組依 2026-12-11 到 12-18 六個交易日的實測（本機每 10 分鐘讀一次公開發布索引；每個 key 取資料日第一次涵蓋
當天的發布時間，一張表取最晚的 key，下表是六天中最晚的一天，台北時間）。結果貼在
[#904 的留言](https://github.com/FPI-TW/findb/issues/904#issuecomment-7870715386)。

| 歸屬 | 表與最晚發布時間 |
| --- | --- |
| `early`（第一批上線 2 張） | `price` 15:50、`price_earning_ratio` 18:16 |
| `early`（字典已加入 20 張，#957、#959） | `sellable_lending_quota` 07:17、`change_transaction` 08:14（兩張都在開盤前發布當天的資料）、`delayed_open_close` 14:17、`futures_institutional_summary` 15:19、`financial_statement`（只收 `etl:market_value`）15:55、`benchmark_return` 16:11、`intraday_odd_lot_trade` 17:01、`after_market_odd_lot_trade` 17:02、`rotc_price` 17:05、`cb_price` 17:25、`company_issued_share_history` 17:41、`futures_institutional_summary_after_hours` 18:11（平常 15:2x）、`tpex_cmode` 18:19、`trading_attention` 18:23、`tw_etf_nav_daily` 18:26、`esb_attention_disposal` 18:36、`limit_up_down_count` 18:39、`market_transaction_info` 19:14、`disposal_information` 19:32、`broker_transactions` 19:45 |
| `late`（第一批上線 3 張） | `foreign_investors_shareholding` 21:04、`margin_transactions` 21:31、`security_lending` 21:34 |
| `late`（本次字典加入，22:00 前 9 張） | `intraday_lending_fee` 20:03、`intraday_trading_stat` 20:49、`intraday_trading` 21:06、`margin_balance` 21:09、`tw_credit_trading_daily` 21:18、`qfii_top_and_industry` 21:21、`margin_lending_auction` 21:30、`security_lending_sell` 21:30、`margin_short_sell_mark` 21:36 |
| `late`（本次字典加入，22:00 後 5 張） | `tw_etf_primary_market_snapshot` 22:11、`tw_gov_bond_yield_curve_daily` 22:16、`tw_etf_pcf_daily` 22:40、`ceil_floor_unfilled` 23:41、`short_sell_value` 23:46 |
| `late`（2026-12-30 加入，22:00 前 2 張） | `stock_index_vol` 20:17、`stock_index_price` 20:25（12-29 公開發布索引的最後更新時間；FinLab 排程為 19:16／20:16 與 19:24／20:24） |
| 不收（2 張） | `tw_tpex_etf_close_snapshot` 22:08（只有抓取狀態、抓取時間與原始 JSON）、`tw_etf_pcf_coverage` 23:01（FinLab 自己的抓取稽核），依 Owner 2026-12-20「爬取欄位不收」的決定，整張不收 |

- 22:00 之後發布的 5 張不另開 dataset：22:00 的第一輪先交付已發布的表，其餘由每 30 分鐘一次的重試在 00:00 前後
  補齊，早於隔日 04:00 的期限。
- `esb_attention_disposal` 在 12-16 沒有任何列，FinLab 不發布那天；它在字典中標為 `sparse_days`，FinLab 當天最後
  一次檢查完成後以 0 列交付（見[抓取與轉換](../architecture/panel_tables.md#抓取與轉換)）。
- 多數表每天的發布時間相差不到 5 分鐘；12-09、12-10 曾觀察到 `price` 晚到 21:49、18:49，晚於排程時由重試補上。
- 兩個 dataset 都是 FinLab 的 `daily` feed，走現有的 `default` 執行線，排在 18:00 的日 K 之後；
  日曆市場是 TW。歷史回補宣告為不支援，Owner 2026-12-30 決定先不做。
- 成員是固定名單（表的清單），做法比照三大法人表與 HSIL 參考資料的固定成員，不需要 maintenance 刷新。

### 剩餘工作

| 項目 | 說明 |
| --- | --- |
| 兩張指數表上線 | 字典 PR 加入 `late`；部署後 Owner 在名單頁手動更新 `late` 的名單（22:00 前），staging 依排程跑完一個交易日再 promote |

### 已定事項（2A）

Owner 於 2026-12-09 確認：

| 項目 | 決定 |
| --- | --- |
| `after_market_fixed_price`（盤後定價） | 不納入 2A；2026-12-30 決定不收。2A 是 41 張表、248 個 key |
| dataset | `tw_market_panel_early`（交易日 20:00）與 `tw_market_panel_late`（交易日 22:00） |
| 原始差異檔 | 存進 Raw R2，由 raw bucket 既有的 Cloudflare lifecycle 在 90 天後刪除（#412）；39 張表每個交易日約 200 MB，穩定後約 12 GB |
| 欄位的英文名稱 | 隨第一個 PR 的字典起草，由 Owner 在 PR 審閱 |
| 沒有差異檔的 key（2026-12-20） | 照樣收，每天整張下載；`broker_transactions` 的 4 個彙總欄位每天約 67 MB。超過 Raw R2 單一物件上限的原始檔分成多個 part 存（staging 12-22 因此 5 次上傳失敗） |
| 爬取欄位（2026-12-20） | 不收：資料來源、FinLab 的紀錄版本、ETF 快照表的原始 JSON、抓取時間與來源網址 |
| FinLab 自算的市場分數（`etl:finlab_tw_stock_market_ind`） | 不收（2026-12-20） |
| 第一次上線的表 | 先上 5 張：`price` 其餘欄位、`margin_transactions`、`foreign_investors_shareholding`、`security_lending`、`price_earning_ratio`；staging 驗收通過後，其餘的表以字典 PR 分批加入 |
