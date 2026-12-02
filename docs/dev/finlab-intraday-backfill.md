# FinLab 盤中回補（#731）

狀態：第一階段設計已核准（2026-12-02），實作中。本文件記錄已定事項、現況限制、設計與
PR 切分；功能完成時整併進 `docs/` 的現行文件後刪除。Production 的大範圍歷史回補（1 年、2 年、補到
2023-01-03）在 #801 追蹤，要等第二階段上線。

## 已定事項

- **調查結果（2026-11-25，#731 第 1 步）**：
  - 1 分 K 與逐筆都從 2023-01-03 開始。上市、上櫃、股票、ETF 都一樣。
  - 只有 download 計費，manifest 不計。每日上限 5,000 MB，staging 與 production 共用同一個 FinLab 帳號。
  - 四條 feed 合計，每個交易日約 70 MB。
  - 瓶頸是交付：一檔一日一筆 delivery。
- **分兩階段（Owner，2026-11-26）**：
  1. **指定日期回補**（本文件的範圍）：沿用現有一檔一日一筆的交付，補 daily 盤中的缺口。
  2. **大量回補**：直接寫月檔，一次把 2023-01-03 以來的歷史補進來。第一階段上線後另行設計。
- **帳號外用量**：11-25 白天約 2.4 GB 的帳號外用量，Owner 11-26 表示忽略，之後不會再有。
- **第一階段的做法（Owner，2026-12-02）**：
  1. **執行線**：回補跟著 feed 的 lane，盤中回補在 `intraday`，新增 consumer `findb-historical-intraday-finlab`。
  2. **成員範圍**：預設只補缺口，另外可以指定代號清單。
  3. **無分區且日 K 不佐證**：記 `missing`，item 為 `partial`，之後人工處理。
  4. **回補窗口**：先完成功能，catalog 的 `historical_lookback_days` 暫不設定（production 366 天、staging 31 天），
     功能完成後另行規劃。

## 第一階段要補的缺口

| 情況 | 例子 | 來源 |
| --- | --- | --- |
| Daily 沒有抓到的成員 | 7869 在 2026-11-26 從興櫃轉上櫃，盤中兩條都沒抓（#767，名單規則已由 #769 修正） | 名單或 Fetcher 規則錯誤 |
| Daily 記為無成交，但之後 FinLab 才產生分區 | 隔天回查輸出的 `finlab_no_trade_partition_found` | 分區晚到 |
| Daily 結算為受阻或缺漏 | `empty_response` 用完重試、單檔錯誤用完額度 | 暫時錯誤 |
| 盤中 daily 上線（2026-11-18）以前的少數日期 | 指定標的的短區間 | 研究需要 |

## 現況：哪些地方擋住回補

把 catalog 的 `historical` 從 `unsupported` 改掉還不夠，Backend 與 Fetcher 都有只認日線契約的地方。

| 層 | 位置 | 現況 |
| --- | --- | --- |
| Catalog | `backend/app/provider_catalog.py` 的 lane 檢查 | 不在 `default` 執行線的 feed 必須是 `historical: unsupported`，盤中 feed 在 `intraday` |
| 執行線 | `provider_metadata.work_lane()`、`historical_backfill.py` 的 `lock_lane(DEFAULT_LANE)`、`provider_work.py` 的 claim | historical 一律在 `default` |
| Source 收件 | `full_market.validate_ingest_part` | `historical:` 只處理 `market_eod`、HKEX 日報表、三大法人與期貨；盤中落到「需要 full-market work item」而回 409 |
| 完成證據 | `historical_backfill.complete_item`、`provider_work` 的 manifest 凍結與 settle | 只接受 `EODCompletionEvidence`（`MEMBER_EOD_SCHEMAS`）或期貨報表 |
| Plan 修復 | `full_market._historical_repairs`、`_historical_no_data`、`delivery_plan_summary.refresh_summaries_for_run` | 只處理 `MEMBER_EOD_SCHEMAS`；盤中回補寫入不會修復同日 plan |
| Fetcher | `member_historical.py` | 每個 `no_trade` 結果都直接記成 `no_data`，FinLab 沒有分區（`no_record`）也一樣，沒有佐證 |
| Fetcher | `provider_adapters/finlab.py` 的 `member_outcome` | 單檔的 `sdk_error`、`bad_response`、分區未就緒沒有對應，會讓整個日期延後重試 |
| Fetcher | `member_historical.py` | 不呼叫 `round_finished`，沒有回補的 FinLab 用量紀錄 |

已經可用、不需要改的部分：

- **建立 request 與凍結名單**：release、上市日與補查都以 `(dataset, provider)` 為單位，每個盤中 dataset 用
  自己的名單。早於該 dataset 第一份名單的日期沿用最早的名單（`earliest_release_backward`），有倖存者偏差。
- **契約**：`intraday_partition.v1` 接受 `delivery_mode: backfill`，`work_item_id` 是一般字串。
- **正規化**：`IntradayPartitionContractNormalizer` 不看交付模式。回補抓取時間晚於 daily，所以會取代日檔；
  內容相同時不寫物件，只把索引改記這次的 run。
- **月檔**：月底合併由索引決定，過去月份的日檔會由現有的合併迴圈併入月檔（已有月檔時以版本條件覆寫），
  不需要直接寫月檔。合併在 dataset 還有待處理的正規化時會跳過，每 15 分鐘最多 100 個「標的 × 月份」；第一階段
  量小，不受影響。
- **Fetcher 抓取**：`FinLabAdapter._acquire_intraday` 只讀 `AcquisitionContext`，`MemberHistoricalRunner`
  已經提供；一次 2 檔、盤中自己範圍的帳號鎖（`finlab_intraday`）、`rows_ref` 交付都可直接沿用。

## 設計

### 1. 回補跟著 feed 的執行線

historical work 改為依 feed 的 `lane` 入列，盤中回補排在 `intraday` 執行線，不佔 `default`。

- 否則一個日期全名單約 3.4 小時的盤中回補，會排在 FinLab 日 K（19:30）前面，正是 #691 拆 lane 要避免的事。
- Catalog 檢查改為：離開 `default` 的 feed 必須能抓取；`default` 仍必須有能抓取的 feed。
- `work_lane()` 對 historical 回傳 feed 的 lane；`historical_backfill.py` 的鎖、claim、authorization、complete
  改用 item 所屬的 lane。既有 historical 都在 `default`，行為不變。
- 新增一個 consumer：`findb-historical-intraday-finlab`（`findb-fetch-historical-backfill --lane intraday`），與
  `findb-full-market-intraday-finlab` 共用 intraday 的 host lock。部署共 18 個 consumers。
- 盤中回補與盤中 daily 共用 `intraday` 的 FIFO。在 daily 優先（#615）完成以前，靠操作規則避免延後 daily：
  見「操作規則」。

實作（第 5 個 PR）：inventory 改為每條 lane 一個 Full 與一個 historical consumer（產生器
`provider_consumers`），所以只多出 `findb-historical-intraday-finlab`。它與 default 的 historical 共用 historical
目錄、SDK cache 與 Source key。Fetcher bundle 升為 v10（marker `# historical-lanes-v1:`），host preflight 與
runtime recovery 容許 v7 到 v9 主機缺少它。部署步驟見[部署](../operations/deployment.md#盤中執行線的回補-consumer)。

### 2. 只補缺口

盤中分區一經 FinLab 發布就不會改，重抓已有的分區只是浪費配額與時間（全名單一個日期約 70 MB、3.4 小時）。
建立 request 時，每個日期的成員預設只取**缺口**：

- 名單（沿用現行的 release 凍結）中，該日期在 `intraday_partition` 沒有索引列的成員；
- 減去該日期 plan 已算 `no_data` 的成員（FinLab `no_trades`、日 K 佐證的無成交）。

另外可以指定代號清單（`symbols`），只抓這些代號，不論它們現在是否有資料。用於「記為無成交但分區晚到」的成員
（`finlab_no_trade_partition_found` 列出的代號），這些成員在 plan 上已是 `no_data`，缺口模式不會選到。

凍結的成員與 digest 照現行的 binding 保存，claim 時重讀核對；`expected` 只算凍結的成員。日期早於 2026-11-18
（沒有 plan、也沒有索引）時，缺口就是整份名單。

實作（第 3 個 PR）：

- Binding 多記 `selected`（該日期要抓的 member key），request 的 `universe_snapshot.selection` 記
  `{"mode": "gaps"}` 或 `{"mode": "symbols", "symbols": [...]}`。同一個 `request_key` 帶不同代號清單時回 409。
- 「已知無成交」除了 plan 的 `no_data` 成員，也算之前回補已證明的無成交（manifest 的 `no_trades`，以及結算時
  日 K 佐證的無分區成員）。
- 之後名單才補上的成員（例如 7869 在 2026-11-26）原本是不計入 `expected` 的 supplement；被選中時改為一般成員，
  照樣回報逐成員結果。否則只選到 supplement 的日期沒有成員可回報。
- 沒有成員可抓的日期，建立時就記為 `skipped_no_members`，不排入 provider work（migration `e8a4c2f6b1d9`）。
- 代號清單最多 200 個，只用於盤中 feed；任何日期名單都沒有的代號，建立時拒絕。預覽（`members`）算的是實際要抓的
  成員數。

### 3. 成員結果與證據

| FinLab 的回答 | 成員結果 | 證據 |
| --- | --- | --- |
| 分區已發布 | `data` | 這次 run 的 `delivery_member_evidence`（索引列的 `run_id` 是這次的 run） |
| manifest 標示 `no_trades` | `no_data` | manifest 原始檔（Raw R2 的 JSON） |
| 沒有分區，同日日 K 佐證無成交 | `no_data`（`no_record`） | manifest 原始檔；Backend 完成時佐證 |
| 沒有分區，日 K 不佐證 | `missing`（`no_source_row`） | — |
| 單檔的 `sdk_error`、`bad_response`、`os_error` | 該成員重試，最多 5 次後 `missing` | — |
| FinLab 尚未驗證該交易日、帳號／網路／額度問題 | 整日稍後重試 | — |

- **無分區的佐證**：daily 的 `corroborate_no_record` 綁在 plan 上。回補改用以日期為準的版本，規則相同：
  同 provider 同日的日 K plan 成員為 `no_data`，或同日 canonical 日 K 由 FinLab 寫入且開高低收都等於前一筆收盤。
  Fetcher 把證據狀態一起回報，Backend 在 `complete_item` 判定，不另加一次往返；不成立的成員改算 `missing`。
  過去日期的日 K 已定案，所以回補不需要 daily 的「下一輪再判定一次」。
- **完成證據**：`intraday_partition` 加入逐成員的完成證據（與日線同一個 `result_evidence` 形狀），manifest 凍結
  與 settle 接受它。
- **Plan 修復**：同日 plan 的成員，有回補的寫入證據就算 `data`，有回補的 no_data 證據就算 `no_data`，規則與日線
  相同（#595）；原 daily work 的結算與 outcome 不改寫。回補 run 結束時重新分類該成員所在的 part。
- **Source 收件**：新增盤中的 historical 收件檢查，沿用日線版的 lease、凍結名單、`delivery_mode == backfill`、
  日期與 coverage、`source_symbol` 檢查，去掉幣別。
- **用量紀錄**：每個日期結束時讀一次帳號用量，記錄方式與 daily 相同（`finlab_quota`、`acquisition_usage`），
  前後相減即是該日期的用量。

實作（第 4 個 PR）：

- **執行線**：`findb-fetch-historical-backfill --lane <lane>`（預設 `default`，只接受該 provider 的 lane）。
  claim 帶 lane；claim 到別條 lane 的 work 時以 `LANE_MISMATCH` 延後 10 分鐘。
- **無分區**：回報 `missing`、`no_source_row` 並附 manifest 原始檔，由 Backend 在 `complete_item` 以日 K 佐證
  （第 2 個 PR）。Fetcher 對盤中日期一律可能回報 `partial`。
- **單檔錯誤**：adapter 新增 `member_retry`。FinLab 的 `sdk_error`、`bad_response`、`os_error` 與分區尚未建好
  算該成員自己的錯誤：用掉一次嘗試，其他成員照常抓，整輪結束後隔 10 秒再問；5 次用完記為 `missing`。
  連續 3 檔都是這類錯誤時，整個日期延後重試（與 daily 的 `FULL_WORK_FAILURE_BREAKER` 相同）。FinLab 尚未
  驗證該交易日仍是整日重試。
- **用量**：日期結束時（含延後）若這次有呼叫 FinLab，呼叫 `round_finished` 讀一次帳號用量；重播已完成的
  日期不讀。

### 4. Dashboard

- 「交付監控 → 歷史回補」選 FinLab 時列出四條盤中 dataset。
- 預覽顯示每個日期的缺口成員數；可以貼上代號清單。

## 操作規則（第一階段）

- **時段**：在盤中 daily 結束後建立回補（平常台北 23:00 前結束），並確保在隔天 19:35 前跑完。全名單的日期約
  3.4 小時（四條合計），一筆 request 以不超過 3 個全名單日期為原則；缺口模式通常只有幾檔，不受限。
- **共用帳號**：回補期間 staging 不啟動 FinLab。
- **配額**：全名單一個日期約 70 MB；daily 每天約 150–250 MB。第一階段的量遠低於每日 5,000 MB。

## PR 切分

| PR | 範圍 | 依賴 |
| --- | --- | --- |
| 1 | Backend：historical 跟著 feed 的 lane（catalog 檢查、`work_lane`、鎖、claim、authorization、complete）。既有 feed 都在 `default`，行為不變 | — |
| 2 | Backend：盤中回補的 Source 收件、完成證據、manifest 凍結與 settle、無分區的日期版佐證 | 1 |
| 3 | Backend：plan 修復與摘要更新涵蓋盤中；建立 request 的缺口模式、代號清單與預覽成員數 | 2 |
| 4 | Fetcher：historical CLI `--lane`、盤中單檔結果對應、證據狀態回報、用量紀錄 | 2 |
| 5 | 部署：新 consumer `findb-historical-intraday-finlab`、bundle 升版、部署檢查 | 4 |
| 6 | Catalog 開放四條盤中 feed 的 historical、重產 artifacts、Dashboard、現行文件 | 3、5 |

部署順序：Backend（1–3）先上兩環境，再上 Fetcher 與新 consumer（4、5），最後是 catalog（6，Backend 與 Fetcher
各自重產的 metadata 同一批部署）。替既有 provider 加 consumer 的部署要先確認沒有進行中的 FinLab work
（見[部署](../operations/deployment.md)）。

## 驗收

- **Staging**：只啟動 FinLab，選一個已有盤中 plan 的日期，以代號清單回補 2–3 檔（含一檔 ETF）。核對 item 結束
  狀態、逐成員結果、Raw R2 的兩個檔、索引列的 `run_id`、Serve 查得到、plan 統計，以及用量紀錄。另建一筆缺口模式
  的 request，確認沒有缺口時不抓取。
- **Production**：7869 的 2026-11-26（1 分 K 與逐筆兩條）。核對同日 plan 的缺口與告警解除。

相關：#731、#801、#754、#767、#691、#615、#595、#657。
