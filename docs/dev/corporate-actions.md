# 公司行動（分割與股息）設計

> 狀態：設計草案（2026-12-12），尚未實作；「待 Owner 決定」各項核准後才開始。這是
> [FMP provider 導入規劃](fmp-provider.md) 的階段 3，追蹤 issue：
> [#606](https://github.com/FPI-TW/findb/issues/606)。還原價的調整因子表是下一步，設計見
> [還原價：調整因子表設計](price-adjustment-factors.md)。
> 完成後依 `docs/dev/` 的規則，把仍有效的內容整併到 `docs/` 的現行文件並刪除本檔。

## 範圍

需求表的 FMP 工作表第 21–24 項：股票分割與股息，各有單檔歷史與日期區間行事曆兩種端點。

本階段交付：

- 新契約 `corporate_action_calendar.v1`、normalizer 與 DQ。
- `corporate_action` 表開始有資料：美股個股的分割類事件與現金股息。
- 每日更新與歷史回補。
- Serve 查詢端點。
- 既有的 `CORP_ACTION_CONTINUITY` 檢查因此對美股生效。

不在本階段：

- **調整因子表與 Serve 的 `adjust` 參數。** 本階段只提供它需要的事件與候選日期，見「與調整因子表的關係」。
- 港股、台股的公司行動。台股第一版只提供 `total` 基準的還原價，不需要事件表。
- 美股 ETF、OTC 與其他市場的事件：FinDB 沒有這些商品。
- 沒有公司行動卻出現跳價的檢查（backlog 的 close-to-close 警告）。

## 現況

- `corporate_action` 表已存在，沒有任何寫入程式。唯一鍵是（`instrument_id`、`action_type`、`ex_date`），
  欄位有 `ratio`、`cash_amount`、`currency`、`record_date`、`pay_date`、`extra` 與來源欄位。
- `CORP_ACTION_CONTINUITY`（`backend/app/services/dq/validators.py`）已接在個股日線的 normalizer：除息日當天以
  「前一日收盤 ÷ `ratio` − `cash_amount`」推算預期價，偏離超過 10% 記警告。表是空的，所以從未觸發。
- `market_data_eod` 只存原始成交價；契約規定分割與股利屬於 `corporate_action` 事實，不得先調整再寫入行情。
- 現有的工作模型已有「成員是一張表」的先例：三大法人表以板別為成員、FinLab 面板表以表名為成員，
  一個交付帶一整張表，資料列放在 Raw R2 由契約參照。

## 實測（2026-12-12）

以正式 key 唯讀查詢，並與 2026-11-19 階段 1 留存的同範圍回應比對。回應與腳本存在本機
`private/tmp/corporate-action-probe-2026-12-12/`，沒有 commit。

### 端點行為

| 項目 | `splits-calendar` | `dividends-calendar` |
| --- | --- | --- |
| 一次查詢的範圍 | 只回 `to` 往前約 90 天；`from` 更早也沒用（查 2015-01-01 至 2026-12-31 只回 2026-10-02 之後的 770 筆） | 每頁 4,000 筆，由新到舊；用 `page` 續查（從 0 起） |
| 每日筆數 | 90 天 770 筆 | 單日 590 筆（2026-12-10）；季底單日 3,219 筆（2026-09-29） |
| 歷史 | 2000 年查得到；逐日查 AAPL 的 5 次分割（1987–2020）全部都在 | 逐日查 AAPL 6 筆、BF-B 4 筆（1985–2026）全部都在 |
| 未來事件 | 有，查到 2027-02-04（93 筆） | 有，往後 90 天超過 4,000 筆 |
| 超出範圍的列 | 沒看到 | 查到 `to` 的隔天也有列（`to` 為 09-30 時回了 105 筆 10-01） |

- 回應涵蓋全球市場，沒有市場或幣別欄位。以 Nasdaq 公開名單分類：

  | 樣本 | 美股上市個股 | 美股 ETF | 其他（OTC 與海外） |
  | --- | ---: | ---: | ---: |
  | 股息，2026-11-10 至 11-18（1,950 筆） | 646 | 307 | 997 |
  | 分割，2026-10-02 至 12-31（770 筆） | 214 | 80 | 476 |

- 分割的 `splitType` 有 `stock-split`、`stock-dividend`、`bonus-issue`、`adr-change`、`spin-off`、`rights-issue`
  與空值。反分割沒有自己的類型，是 `numerator` 小於 `denominator` 的 `stock-split`。
- 股息的 `adjDividend` 是依後來的分割調整過的金額，每次分割後整段歷史都會改寫；`dividend` 是當時每股發放的金額
  （AAPL 1987-05-11：`dividend` 0.1201、`adjDividend` 0.000536）。
- 股息金額最多到小數 8 位。較舊的列常沒有登記日與發放日。

### 同一天兩筆股息

同一檔同一個除息日可以有兩列：一筆一般股息加一筆特別股息（例如 WEYS 2026-11-17：季配 0.28 與特別股息 2）。
五個樣本共 156 組，全部是「一筆 `Special` ＋一筆其他頻率」，沒有同類別重複，也沒有超過兩列的。

### 發布後會再修改

同一段範圍在 2026-11-19 與 12-12 各查一次，只看美股上市個股：

| | 11-19 | 12-12 | 新增 | 消失 | 內容改變 |
| --- | ---: | ---: | ---: | ---: | --- |
| 股息，11-10 至 11-18 | 641 | 646 | 5 | 1 | 金額 6 筆：5 筆是小數位數不同，1 筆差 5%（BRBI 0.088 → 0.08346） |
| 分割，10-01 至 11-18 | 119 | 121 | 3 | 1 | 類型 12 筆（多為 `adr-change` 改成 `stock-split`）、比例 1 筆 |

- 新增的事件最晚在除權息日之後 44 天以上才出現（RUBI 10-06 的股票股利，11-19 還沒有）。
- 事件會換日期：MOD 原本是 10-02 的 `stock-split` 543／500，後來變成 10-01 的 `spin-off` 523／500。
- 全部市場合計的變動更多：股息 1,926 筆中改了 355 筆、增 39、減 17；分割 376 筆中改了 38 筆、增 47、減 8。

**結論：事件不能只在除權息日當天抓一次。** 每天要重抓一段前後的範圍，並以新的回應取代舊的。

## 設計

### Dataset 與成員

新增一條 feed：provider `fmp`、dataset `us_corporate_action`，市場與交易日曆 US，`asset_class` 為 `equity`，
契約 `corporate_action_calendar.v1`，加入現有的 control `full_market_fmp_v1`。

Plan 的成員是兩張表：`splits` 與 `dividends`，名單固定寫在 Fetcher 的 FMP adapter，與指數名單相同的做法。
一個交付是「一張表、在資料日 D 抓到的一段日期範圍」。

### 每日抓取

- **範圍**：資料日 D 的前 90 天到後 90 天。往前是為了收進事後新增與修改的事件；往後是為了在除權息日之前就有
  事件，當天的行情寫入時 `CORP_ACTION_CONTINUITY` 才查得到。
- **呼叫次數**：
  - 分割：兩次，`to` 分別為 D 與 D＋90。
  - 股息：從 `to` 為 D＋90 起逐頁往回查，直到涵蓋 D−90；依實測筆數估計約 7–10 頁。
- **完整性**由 Fetcher 確認後才交付：
  - 股息以「最後一頁少於 4,000 筆，或最舊的列已早於範圍起日」判定查完。
  - 分割的兩段各自確認回應的最早日期沒有晚於預期的起日太多；單次回應達到 4,000 筆時視為可能被截斷，這一輪失敗重試。
  - 回應中超出範圍的列一律丟掉。
- **篩選**：只交付代號沒有交易所後綴的列（美股與美國 OTC）。完整回應照舊存進 Raw R2 當證據。
- **排程**：紐約時間 08:00，資料日是當天，完成期限 20:00。行事曆隨時查得到，沒有「尚未發布」的狀態；
  排在開盤前是要讓當天除權息的事件先於收盤行情寫入。

### 契約 `corporate_action_calendar.v1`

一個 request 送一張表，`data` 只有一列，資料列以參照方式放在 Raw R2（比照 `institutional_flow_stock.v1`）：

| 欄位 | 規則 |
| --- | --- |
| `symbol` | 表名：`splits` 或 `dividends`，也就是 plan 的成員 |
| `trade_date` | 必須等於 `batch.data_date` |
| `window_start`、`window_end` | 這次交付涵蓋的除權息日範圍，含兩端 |
| `row_count`、`rows_ref`、`rows_sha256`、`rows_bytes`、`rows_format` | 資料列物件，格式固定 `json`，欄位順序公布在 schema |
| `source_raw_ref`、`source_raw_sha256` | batch 必填，指向列出各頁原始回應的清單 |

資料列的欄位：

| 表 | 欄位 |
| --- | --- |
| `splits` | `symbol`、`ex_date`、`numerator`、`denominator`（正整數）、`provider_type`（FMP 的 `splitType`，可為空） |
| `dividends` | `symbol`、`ex_date`、`cash_amount`（FMP 的 `dividend`，十進位字串）、`record_date`、`pay_date`、`declaration_date`、`frequency` |

不收 `adjDividend` 與 `yield`：前者每次分割後都會改寫、可由事件算出；後者隨股價變動。

`delivery_mode` 只能是 `incremental` 或 `backfill`。只有 `fmp` 可以送。

### 資料表

沿用 `corporate_action`，以 migration 增加欄位，唯一鍵不變：

| 欄位 | 說明 |
| --- | --- |
| `action_type`（既有，唯一鍵的一部分） | 只用三個值：`split`、`cash_dividend`、`special_cash_dividend` |
| `action_subtype`（新增） | 分割類的細分：`forward_split`、`reverse_split`、`stock_dividend`、`bonus_issue`、`spin_off`、`rights_issue`、`adr_ratio_change`、`unknown` |
| `split_numerator`、`split_denominator`（新增） | 原始的整數比例。`ratio`（既有）存兩者相除的值，供連續性檢查使用 |
| `declaration_date`（新增） | 宣告日 |
| `first_seen_at`（新增） | 第一次收到這筆事件的時間；之後修改不變 |
| `extra`（既有） | 股息的 `frequency`、分割的 `provider_type` 原值 |

- **為什麼 `action_type` 只分三類**：實測 FMP 會改分割的類型（12／121）。細類型若在唯一鍵裡，改一次類型就變成
  刪一列加一列，之後連到這筆事件的調整因子會斷開。把細類型放在可更新的 `action_subtype`，同一檔同一天的分割類
  事件固定是同一列。
- **為什麼股息分兩類**：同一天兩筆股息都是一般加特別，分成兩個 `action_type` 就能沿用現有的唯一鍵。
  同一天同類別出現兩列時（實測沒有），整張表拒收並記錯誤，不自行加總。
- `ratio` 的方向是「一股變幾股」：一拆十為 10，十併一為 0.1，與現有連續性檢查的算法一致。
- `currency` 填該商品的交易幣別。FMP 的回應沒有幣別欄位；美股上市的 ADR 回的是換算成美元的金額，這類金額
  事後修訂較多。

### 寫入規則

`CorporateActionCalendarNormalizer` 處理一個 request：

1. 讀資料列物件，核對大小、SHA-256、列數與欄位。
2. 把代號轉成 FinDB 的寫法（`-` 換成 `.`，例如 `BF-B` → `BF.B`），只連到**既有的**美股個股，不建立新商品。
   查不到的列不寫入，只計數。
3. **事件日期早於該商品最早一筆行情的不寫入。** 美股代號會被重複使用，FinDB 目前以代號識別商品；這條規則避免
   把舊公司的事件掛到沿用同一代號的新公司上。
4. 以（表、`window_start` 至 `window_end`）為單位整段取代這個來源的事件：
   - 回應裡有的事件新增或更新，`first_seen_at` 不變，`asof_ts` 更新。
   - 範圍內原本有、這次沒有的事件刪除（見待決定第 3 項）。
   - `source_fetched_at` 比已存的更早的交付不寫入，記為 precedence rejected。
5. **防止誤刪**：這次交付若會刪掉範圍內超過一定比例的既有事件，整張表拒收並記錯誤。FMP 偶爾回空陣列或
   不完整的回應時，不會把已存的事件清掉。門檻在實作時依 staging 的實際變動量訂定。

交付證據以表為成員：寫入成功即算當天有資料，沒有任何事件的範圍也算。

### DQ

| 規則 | 嚴重度 |
| --- | --- |
| 資料列物件的 SHA-256、大小、列數或欄位不符 | error，整張表不寫入 |
| `numerator` 或 `denominator` 不是正整數；`cash_amount` 為負；`ex_date` 不在範圍內 | error，整張表不寫入 |
| 同一檔、同一天、同一類別有兩列 | error，整張表不寫入 |
| 這次交付會刪除的既有事件超過門檻 | error，整張表不寫入 |
| 比例為 1 比 1 的分割 | warning |
| 現金股息超過前一日收盤的 50% | warning |
| `ex_date` 不是交易日 | warning |

整張表不寫入時記一筆 `CORPORATE_ACTION_TABLE_REJECTED`，該成員以 invalid 結算，已存的事件不變。

`CORP_ACTION_CONTINUITY` 維持現行規則（警告、容差 10%），事件寫入後自動開始作用。

### 歷史回補

- Feed 宣告 `historical: executable`，每個日期 2 次請求。
- 回補一個交易日 D 時，範圍是「前一個交易日的隔天到 D」，落在假日的事件因此不會漏掉。股息單日最多看到 3,219 筆，
  已接近每頁 4,000 筆的上限，所以回補同樣照每日抓取的規則續頁並確認查完。
- 回到 2000 年約 6,500 個交易日、13,000 次呼叫，FMP 的每分鐘上限不是瓶頸；耗時主要在逐日交付。
- 回補不刪除範圍外的事件，可以重跑。
- 回補完成後，每日抓取的 90 天範圍負責之後的修訂；更早的事件若要複核，重送該段回補即可。

### Serve

新增 `GET /api/v1/serve/corporate-actions`：

- 參數：`symbol`（或 `instrument_id`）、`market`、`action_type`、除權息日的起訖、分頁。
- 回傳：事件類型與細分、除權息日、登記日、發放日、宣告日、分割比例（分子、分母）、每股金額、幣別、來源、
  `first_seen_at` 與 `asof_ts`。
- 說明文字寫明：金額是當時每股發放的金額，沒有依後來的分割調整；未來的事件可能再修改。
- OpenAPI 依專案規則中英雙語。

### 部署與啟用

- 契約先上 Backend，再上 Fetcher；新 schema 不影響現有契約。
- 新 dataset 由 migration 建立，並把 `fetcher-fmp` 的 Source credential 範圍擴大到它。替既有 provider 加 feed
  曾經造成部署僵局（#715，修正 #717），照該流程驗證。
- 啟動資格以 provider 為單位：新 feed 沒有 baseline 名單時，整個 FMP 都不能抓。上線步驟要先發布兩個成員的名單，
  再重新啟動 control。
- Promote 前，staging 要依排程跑完至少一個交易日。

## 與調整因子表的關係

[調整因子表](price-adjustment-factors.md)「尚未決定」的第三項是事件候選的每日來源，本階段完成後即有答案：
候選就是 `corporate_action` 裡除權息日落在最近範圍內的事件，不必另外呼叫 Twelve Data 的 `/splits`（每次 20 credits）。
因子以 `corporate_action_id` 連到事件；事件被刪除時，因子的連結設為空並由 DQ 標出。

因子表仍要另外決定：美股的還原價取自 Twelve Data 還是 FMP、港股的因子來源。這些留在因子表的設計處理。

## PR 切分

| PR | 內容 |
| --- | --- |
| 1 | Backend：契約與 JSON Schema、`corporate_action` 的 migration、normalizer、DQ、fixtures 與測試 |
| 2 | Fetcher：FMP 兩個行事曆端點的 client、範圍與續頁、篩選、歷史回補；同分支跑 Backend 測試 |
| 3 | 啟用：catalog 新 feed、dataset 與 credential 範圍的 migration、監控、Dashboard 顯示、操作文件 |
| 4 | Serve 端點與 API 文件 |
| 5 | staging 驗收（排程跑完一個交易日）、production 上線、歷史回補、文件整併並刪除本檔 |

## 待 Owner 決定

1. **範圍只做 FinDB 已有的美股個股。** ETF、OTC 與港股的事件不寫入。建議：同意；港股等個股價格來源
   （FactSet／HKEX）的調整行為盤點後再做。
2. **FMP 是美股公司行動的唯一來源**，backlog 的「匯入 Twelve Data splits／dividends」改為不做。理由：FMP 兩個
   行事曆端點每天十幾次呼叫就涵蓋全市場；Twelve Data 的 `/splits` 每檔每次 20 credits，`/dividends` 一次最多 100 筆。
   建議：同意。
3. **FMP 撤回的事件直接刪除**，只保留現值，舊值留在 raw 層追溯；與調整因子表「只保留現值」的決定一致。
   另一個做法是保留該列並標記為已撤回，Serve 預設不回。建議：直接刪除。
4. **每日重抓的範圍是前後各 90 天。** 實測有事件在 44 天後才出現；90 天也是分割行事曆單次查詢的上限。
   建議：同意。
5. **歷史回補到 2000-01-03**，與行情的回補目標一致。建議：同意；執行時間併入 #754 的規則安排。

## 已知限制

- 以代號連結商品：改代號的標的（#919），FMP 的歷史事件掛在新代號下；改代號之前的事件是否能連到舊代號的商品，
  要在回補時逐案確認。
- 沒有官方來源可以自動核對 FMP 的事件；發現錯誤時只能等 FMP 修正後由每日重抓更新。
- `spin_off`、`rights_issue`、`adr_ratio_change` 的比例是 FMP 換算成分割形式的值，不是公司公告的原始條件。
