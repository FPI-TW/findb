# HKEX 官方港股日線

`hkex / hk_equity_official_eod / exchange_daily_quote.v1` 每天抓 HKEX 的每日報表（主板與 GEM），寫入官方表
`exchange_daily_quote`，並以官方值逐欄修正 FMP 與既有 FactSet 港股日線。HKEX 是公開資料，沒有 provider credential，
Fetcher 只持有 FinDB 簽發的 HKEX Source key（`fetcher-hkex`），使用 Twelve Data image。
同一個 `hkex` runtime 也讀恒生指數公司的參考文件，見 [Full market](full_market.md#hsil-恒指參考資料)。

部署見 [deployment](deployment.md#hkex-provider-加入)；contract 與修正規則見
[ingress contract](../architecture/ingress_contracts.md#exchange_daily_quotev1)；FactSet 端見
[FactSet 港股日行情](factset_hk.md)。

## 已定事項

- **FMP 負責每日港股個股日線**（#1012）。`hk_equity_fmp_eod` 使用 `market_eod.v2`。原有 `hk_equity_eod` 保留 FactSet 歷史與人工補缺能力。
- **先核對，再發布**。開盤價取自 FMP。收盤、最高、最低、成交量、成交金額採用 HKEX 的非空欄位。

- 停牌、暫停交易或當天沒有在報表出現的成員記為 plan 的 `no_data`，證據是報表的 Raw R2 位置、SHA-256 與原文那一行；
  不寫入官方表。
- HKEX dataset 自己更新名單：下載 `ListOfSecurities`，篩選規則與 FactSet 相同，但不需要 FactSet 對應。
- Historical 用目前名單回補（`historical_cohort: current_release`）。
- 原始報表長期歸檔到 Canonical R2。
- 範圍只到「每日核對與修正港股原始價」。成交金額已一併保存，之後算 VWAP 不必重抓（見 [backlog](../dev/backlog.md#vwap)）。

## 三方比對

2026-09-21 至 11-18 共 41 個交易日，以 HKEX 每日報表（主板加 GEM）為官方值，比對 FactSet
（`fgp_v1_fgp_global_prices`，查法與 Fetcher 相同）與 FMP（`historical-price-eod/non-split-adjusted`）。只算 FinDB
港股名單內、HKD、HKEX 當天有成交的列：90,586 列、2,676 檔。HKEX 報表沒有開盤價，開盤價無法比對。

| 項目 | FactSet | FMP |
| --- | ---: | ---: |
| 有資料的列 | 99.84% | 99.21% |
| 收盤、最高、最低、成交量全部與 HKEX 相同（列） | **99.84%** | 36.1% |
| 承上，以成交金額計 | **99.97%** | 40.7% |
| HKEX 當天沒成交或停牌，卻有成交量的列 | 2 | 88 |
| HKEX 有成交，成交量卻是 0 的列 | 0 | 576 |

- 兩邊都有資料的 89,846 列中，FactSet 只有 2 列與 HKEX 不同（0653 在 09-30 的收盤價、1560 在 10-13 的成交量少一位數）。
- FactSet 缺的 11 檔都不是一般普通股：預託證券、併股期間的臨時平行櫃台、供股權。
- FactSet 的 `turnover` 單位是千港元，不寫入 canonical 的成交金額；成交金額由 HKEX 提供。
- FMP 的問題見 [FMP provider 導入規劃](../dev/fmp-provider.md#港股與-hkex-官方值比對)。

## 報表事實

- 主板：`https://www.hkex.com.hk/eng/stat/smstat/dayquot/d<yymmdd>e.htm`；GEM：
  `https://www.hkex.com.hk/eng/stat/smstat/dayquot/GEM/e_G<yymmdd>.htm`。主板報表不含 GEM，所以每天抓兩份；兩份的段落與
  每檔兩行的格式相同。
- 主板每份約 22–26 MB（gzip 後約 3.5 MB），GEM 約 110 KB。涵蓋前收、最高、最低、收盤、買賣價、成交股數、成交金額，
  **沒有開盤價**。代號 10000 以上是權證與牛熊證，不在名單內。
- 週末與發布前回 404；假日回內容為「NO TRADING」的通用頁面（所有假日相同、沒有日期），作為 no_data 證據時搭配請求的
  網址與交易所日曆。
- **只保留約兩個月**，更早的日期回 404。官方表最早到 2026-09-29：09-21 至 09-28 已被 HKEX 刪除，Owner 於
  2026-12-08 決定不從本機副本匯入，這幾天的港股維持 FactSet 原值；Fetcher 只從 HKEX 下載報表。
- 連續 HEAD 請求曾一律回 503；GET 與 `Range` 請求正常。
- **一般 GET 時 CDN 會在 `</body>` 前插入一段每次不同的 script**（約 155 bytes）。`Range: bytes=0-` 回 206、穩定的 ETag，
  內容就是原檔；Range 回應偶爾也會被插入，只有長度等於 `Content-Range` 總長的回應才是原檔。
- 解析：QUOTATIONS 段落，每檔兩行；幣別除 HKD 外還有 USD、CNY 等櫃台。代號後緊接 `#` 表示當天起停牌或暫停交易，狀態
  文字有 `TRADING SUSPENDED` 與 `TRADING HALTED`；前收 `N/A` 多半是新上市、供股權或債券；第二行 `N/A - - -` 表示沒有
  收盤價；有成交量卻沒有最高、最低的列是只有碎股成交。

### 發布時間

**報表在香港時間 21:00 左右才能下載，不是 CDN 快取造成的。** `Last-Modified` 落在 20:00，但 11-19、11-20 都在 21:00
整點前後一分鐘內才第一次取得；換網址參數並送 `Cache-Control: no-cache` 也一樣。21:00 前的 404 來自 HKEX 的網站伺服器
（`Cache-Control: private`），不是 CDN 存下的回應，所以 `Last-Modified` 只代表檔案產生時間。

HKEX 排程為香港時間 21:05，完成期限為次日 03:05。FMP 排程為 22:30，每 15 分鐘重試，次日 04:00 最後一輪，04:30 截止。

## 港股發布與補缺

1. FMP 在 `equity` 執行線依香港交易日曆規劃。名單來自 HKEX `ListOfSecurities.xlsx`，主板與 GEM 各保留交易幣別。五位代號轉為最少四位的 FMP 代號，例如 `00700` 對應 `0700.HK`，`83000` 對應 `83000.HK`。回補凍結申請當時的 published release，無法代表已下市股票。
2. 每輪先以工作憑證查詢 `POST /api/v1/source/provider-work/{work_id}/official-status`。Source 只回傳該工作已凍結的成員。停牌、兩份報表均無此代號或官方列為零成交量時，以官方證據結算 `no_data`。近期缺證據時等待，逾時記 `hkex_pending`。
3. 有成交才逐檔讀 FMP `historical-price-eod/non-split-adjusted` 的 `adjOpen/adjHigh/adjLow/adjClose` 與 `volume`，原始回應留在 Raw R2。FMP 若回傳小數股數，契約成交量留空，由 HKEX 補上整股數。沒有官方值的歷史補缺會因缺量被拒收。空結果重試到期限，仍缺列記 `no_source_row`。**官方表單獨有資料時，Serve 日線維持缺漏**。
4. Backend 在相同交易日的 advisory lock 下重查官方成交、代號及幣別。開盤超出官方高低區間且與最近邊界相差達 1.8 倍時拒收，缺高低時用官方收盤檢查。一般的小幅越界仍依港股規則記 warning。
5. 同一 transaction 套用官方欄位並寫入交付證據。`source` 保留原供應商，`field_sources` 標示官方欄位，取代前後值記在 `eod_field_correction`。收盤不同或量差超過 1% 記 DQ warning。人工修正優先。跨來源替換只限下述 FMP 歷史「全部重抓」。
6. 早於 **2026-09-29** 的歷史回補，只有在當天無官方報表歸檔且該檔無官方證據時才可走獨立 DQ。要求價量為正、高低合理，檢查當日價格倍數及前後七日內最近無旗標收盤的跳價。通過者在 Serve 標記 `hkex_unverified`，後續官方成交列核對後解除。近期延遲、缺檔或部分匯入均不得放行。

歷史回補以申請時凍結的 HKEX 名單判定代號對應。標為 `gap` 的成員不向 FMP 查價，結算為 `mapping_gap`。重播舊工作時，若這類成員只有無理由的 `missing` 或 `invalid / row_structure_invalid`，且沒有原始行情證據與交付收據，Fetcher 只在結算時修正分類，保留原始日誌。已有交付或其他 DQ 證據的結果照原紀錄送驗。

### FMP 歷史全部重抓

對 `hk_equity_fmp_eod` 新建「全部重抓」（`member_scope=all`）時，Backend 在各日期的工作範圍記錄 `hk_replace_factset`。Normalizer 以當日歷史工作收據確認授權。通過 HKEX 成交、代號、幣別、價格與 DQ 檢查後，FMP 可取代當日舊 FactSet 日線。寫入時再次檢查當前來源與人工修正優先權，成功後將 `source` 改為 `fmp`，並套用 HKEX 官方欄位。

- 日常抓取、只補缺口、指定代號、舊工作重播與 `hkex_unverified` 歷史例外均不取得這項跨來源覆寫權。T+3 只新增日線。人工修正始終保留。
- 單列回補因來源優先權保留既有值時，Source 以該次 run 的 `SOURCE_PRECEDENCE_REJECTED` 警示回報 `precedence_rejected=true`。Fetcher 將該成員回報為 `missing`，繼續後續成員。Backend 依既有交付證據結算，不把未寫入的列當成 FMP 成功或官方無成交。缺少明確警示的異常計數仍會報錯。
- 先部署 Backend（含 Source 與 normalizer worker），再部署 Fetcher。要重新執行已失敗的歷史回補，須以新 `request_key` 建立「全部重抓」。舊申請保留原結案紀錄。若只需要補缺，維持預設 `gaps`。

### T+3 自動補缺

Dispatcher 的交付監控在香港時間 **T+3 21:30** 起檢查 FMP 港股缺漏。T 是原港股交易日，之後按已發布的 HK 日曆數三個開市日，跨年、假日及半日市均依該日曆。若相關板別報表遲到，下一輪再檢查。休市日仍可追補，進入下一個開市日後不再自動補該日。日曆缺失時保留缺漏。

1. FMP 排程須啟用並包含 `hk_equity_fmp_eod`。只選原計畫已映射且最終為 `blocked / no_source_row` 的成員，當前名單須仍有相同代號、FMP 代號及幣別。排除已有日線、人民幣櫃台及 [HKEX 臨時櫃台](https://www.hkex.com.hk/-/media/HKEX-Market/Products/Securities/Stock-Code-Allocation-Plan/scap.pdf)（02900–02999、08551–08600、82900–82999）。供股權沿用原有日線規則。
2. 要求 T 日有官方成交，T 至 T+3 同一標的、板別、幣別都有 HKEX 收盤價，且後三日的前收各自等於上一交易日收盤。任何中斷或調整均留待人工核對。此檢查也可能攔下除息或資料修正，無法識別所有公司行動或並行交易。不要自行套用分割比例或代換櫃台。
3. 每個 T 只建立一筆 `hk-t3:hk_equity_fmp_eod:YYYY-MM-DD` 歷史補缺申請，建立者為 `system:hk-fmp-t3`。沿用 FMP equity 佇列、授權及用量限制，使用 T 日的未分割調整行情。沒有合格成員時不發出請求。告警依下方設定逐檔計算。
4. 寫入前重查交易日曆與官方價量。FMP 開盤須在 T 日官方高低價之間，官方高低價不完整時只接受開高低收均等於官方收盤的列。無法核驗記 `HK_T3_UNVERIFIED`，保留缺漏。通過後套用原有 DQ 及官方欄位覆蓋。此路徑只新增日線，排隊期間其他來源已寫入的資料也不會被更新。

### T+3 缺漏告警

每日交付期限後，監控逐檔重查既有日線、目前映射及已到達的官方報表。只有符合上述條件的原始缺列可等候 T+3。已知前收中斷、身分變更、臨時櫃台或其他錯誤均保留正式缺漏。單獨的歷史回補不會產生每日計畫。原始交付結果不變，`pending_t3_count + actionable_gap_count = missing + blocked`，不含 `unavailable`。

- 申請前顯示預定時間。到期後依序核對報表、派工及申請狀態。符合條件且報表齊備，連續五次掃描仍未建立申請時，Dispatcher 會記錄一次 `HK T+3 dispatch delayed` 警告。
- 已派工後僅凍結選取且仍符合條件的缺列可等候。已補入的成員依交付結果移除。申請完成、部分完成、失敗或取消後，未補入者立即列為正式缺漏。進入下一開市日零時一律結束等候。缺少涵蓋截止日的已發布日曆時，維持原告警。
- `HK_T3_ALERT_MODE=shadow`（預設）只試算，告警與連續缺漏天數照舊。`active` 僅暫緩待補成員，全部待補時才暫停整日缺漏告警。混合計畫仍顯示逾期及原始筆數。逐交易日重算連續缺漏，待補不連接前後的缺漏，結案後按實際結果重算。`off` 停止試算。三種設定都保留既有自動補缺與 HKEX 發布檢查。
- **缺口容許 2.5%**（Owner 2027-01-01 決定，`app/services/gap_tolerance.py`）：過了期限、T+3 也不再暫緩整日告警之後，
  `missing + blocked` 不超過預期成員數的 2.5%（約 2,820 檔時最多 70 檔）就不告警，feed 也不算逾期；已開的告警以
  `WITHIN_GAP_TOLERANCE` 關閉。
  - 連續缺漏天數照樣逐日計算，但 2.5% 以內的日期不會因為連續缺漏升級成 error。
  - 缺口仍保留在 plan 摘要與 Dashboard 上（`gap_tolerated=true`，完整度顯示「未完成」）。
  - `unavailable`（含 `mapping_gap`、`rmb_counter_missing`）本來就不計入缺口。
- 清單、完整度與新鮮度讀取監控儲存的摘要。計數不符、模式改變、超過三個掃描週期或已過窗口時，捨棄失效的試算。明細查詢會即時重算，可能比清單早一輪更新。

部署與回退見[部署指南](deployment.md#港股-t3-告警)。核對歷史回補申請中的選取名單、執行結果及 DQ，確認沒有跨櫃台、越窗寫入或覆蓋既有日線。

### 人民幣櫃台缺列

五位 `8xxxx` 代號照常抓取與重試。只有同日 HKEX 確認以 CNY 成交、成交量大於零且 FMP 回報 `no_source_row` 時，計畫才單列為 `unavailable / rmb_counter_missing`。歷史回補須有該資料集的原始回應證據。這類缺列不計入正式缺漏、逾期與連續缺漏告警，保留原始結果，不算交付行情或無成交，也不以港幣櫃台代填。已取得的行情照常核對與發布。缺官方證據、請求錯誤、驗證失敗仍依原規則處理。

新結算的計畫自動套用。若要更新既有計畫的儲存摘要，在 Backend 先用 `uv run python -m scripts.rebuild_delivery_plan_summaries --provider fmp --dataset hk_equity_fmp_eod --profile full_market` 確認範圍，加上 `--apply` 才會重建摘要。

## 離線比對

在 Backend 目錄執行 `uv run python scripts/compare_hk_equity.py --main MAIN --gem GEM --members equity_members.json --days 20`。
每個板別目錄放 `hkex/YYYY-MM-DD.json` 及 `fmp_nonsplit.jsonl`。名單 JSON 的 `members` 含 `symbol` 和 `currency`。
可加 `--factset DIR`（內含 `mapping.json` 及 `prices.jsonl`）比對開盤、`--bulk FILE.csv` 或 `--full FILE.json` 比較其他端點。
結果採兩板共同日期，官方有成交的缺列分成 `missing` 和 `rmb_counter_missing`，`false_volume` 計官方無成交但 FMP 有量。開盤差是與 FactSet 的差距，HKEX 報表本身沒有開盤。只分享彙總數據。

合股臨時櫃台只離線比對。把原代號的查詢結果放入同一板別的 `fmp_nonsplit.jsonl`。下表為 [HKEX 交易安排公告](https://www.hkex.com.hk/eng/market/sec_tradinfo/tradarng/tradarng_news/currentmonth/news.htm) 已核對的單櫃台期間，截止日是查核上限。新增或延長對照前須核對生效日期與並行交易起日，避免代號重用或混用兩櫃台的成交量。

| 臨時代號 | 原代號 | 生效日 | 核對至 | HKEX 公告 |
| --- | --- | --- | --- | --- |
| 02901 | 01549 | 2026-12-28 | 2026-12-29 | [合股](https://www.hkex.com.hk/eng/market/sec_tradinfo/tradarng/tradarng_news/currentmonth/e2901w_261223.htm) |
| 02931 | 00348 | 2026-12-15 | 2026-12-29 | [合股](https://www.hkex.com.hk/eng/market/sec_tradinfo/tradarng/tradarng_news/currentmonth/e2931k_261211.htm)、[12 月 30 日並行交易](https://www.hkex.com.hk/eng/market/sec_tradinfo/tradarng/tradarng_news/currentmonth/e2931q_261228.htm) |
| 02994 | 01680 | 2026-12-22 | 2026-12-29 | [合股](https://www.hkex.com.hk/eng/market/sec_tradinfo/tradarng/tradarng_news/currentmonth/e2994c_261218.htm) |
| 02988 | 01150 | 2026-12-16 | 2026-12-29 | [合股](https://www.hkex.com.hk/eng/market/sec_tradinfo/tradarng/tradarng_news/currentmonth/e2988q_261214.htm) |
| 08590 | 08392 | 2026-12-16 | 2026-12-29 | [合股](https://www.hkex.com.hk/eng/market/sec_tradinfo/tradarng/tradarng_news/currentmonth/e8590g_261214.htm) |

臨時櫃台有成交但 FMP 缺列時，另計原代號同日缺列、官方欄位不足、價量吻合或不符（`original_missing`、`original_unverified`、`original_match`、`original_mismatch`）。原櫃台在官方報表同日也有成交時跳過比對。吻合須高低收、成交量一致且開盤在區間內。各類均保留原缺漏，禁止自動替代。

## DQ

- 成交股數為 0 時不得有成交金額、最高不得低於最低：error。
- 成交金額 ÷ 成交股數落在最低與最高之外只記 warning：最高、最低不含碎股與特別買賣，有成交的主板列約 1.3%、GEM 約 3.3%
  落在範圍外。
- 不檢查收盤價是否落在最低與最高之間：HKEX 非收市競價股票的收盤價是按盤價中位數，每天約 3.4% 的有成交港股落在範圍外。

## Fetcher

實作在 `fetcher/src/findb_fetcher/providers/hkex.py` 與 `provider_adapters/hkex.py`。

- 每次請求帶 `Range: bytes=0-`、不重複的網址參數與 `Cache-Control: no-cache`。只收「206、`Content-Range` 從 0 開始且
  總長等於內容長度」的回應，否則同一輪內最多重抓 3 次；伺服器忽略 Range 回 200 時也重抓。回應上限 32 MiB
  （catalog `platform_limits.max_response_bytes`）。
- 404 視為尚未發布並重試到期限；408／429／5xx、連線錯誤與持續被改寫的回應是全 plan 共用的 outage；超過回應上限、其他 4xx
  與格式錯誤讓當天 work 失敗。
- 解析器很嚴格：每檔兩行的行情、一行的停牌、空行以外的任何一行都讓整份報表被拒絕，並核對標頭的 `DATE:` 等於請求的交易日。
- 原檔以 gzip（level 9、`mtime=0`，結果可重現）存 Raw R2：每份報表只抓一次、只存一個物件（`daily_quotation_<board>`、
  格式 `html_gzip`），所有成員共用；journal 也只存 gzip。GEM 成員先查 GEM 報表。
- 成員結果：
  - 報表有列：送 `data`。
  - 停牌或暫停交易：`no_data/halted`，證據是報表網址、Raw R2 物件的 SHA-256 與該行原文。
  - 假日頁：`no_data/no_trade`。
  - 名單有、兩份報表都沒有：`no_data/no_trade`（#812）。報表會列出每一檔可交易的證券，通常是合股或供股期間改在
    臨時櫃台交易的原代號；臨時櫃台本身也是名單成員，照常交付。
- 每檔一個 Source request。耗時主要在每檔的 Source 往返：2,810 檔約 30–50 分鐘，同時段有大量回補時會更久。

## 原始報表歸檔

- 放在 Canonical R2，只能由 Worker 寫入：HKEX normalizer 以 `RawObjectReader` 讀 Raw R2 的 gzip、核對 SHA-256，直接複製到
  Canonical R2，再在同一個 transaction 寫官方表與歸檔索引 `exchange_report_archive`。物件先寫、索引後寫，以 SHA-256 去重，
  每份報表只歸檔一次。
- 路徑：`archive/v1/hkex/daily_quotation/board=<main|gem>/year=<YYYY>/<YYYYMMDD>/<gzip SHA-256>.htm.gz`。以內容命名，
  HKEX 重新發布的報表是另一個物件與索引列。假日頁也歸檔。
- 每份約 3.5 MB、一年約 1 GB。索引記交易日、object key、ETag、原檔與 gzip 的 SHA-256、HKEX 的 `Last-Modified` 與 ETag。
