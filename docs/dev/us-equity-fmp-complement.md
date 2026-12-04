# 美股日 K：FMP 互補 Twelve Data（#852）

狀態：實作中。完成後整併至 `docs/operations/full_market.md` 與 `docs/architecture/`，並刪除本檔。

## 目標與 Owner 決定（2026-12-04）

- FMP 補 Twelve Data 美股日 K 的缺漏；每天自動執行，也可以手動回補。
- FMP 補到的成員，在 Twelve Data 的完整度與缺口判斷裡算有資料。
- Twelve Data 優先：兩者同日都有資料時，以 Twelve Data 為準。
- 比照 FactSet 與 HKEX 的互補方式運作，不改現有規則（方案 B：FMP 只取 Twelve Data 當天沒有的成員）。
- FMP 的成交量偶有小數，寫入時無條件捨去。

## 現有規則維持不變

- 一個 dataset 一條 feed；缺口只看同一 provider 的寫入與證據（#827）。
- Twelve Data `us_equity_eod` 的 feed、排程、重試與證據全部不動。
- Serve 依市場與資產類別讀 `market_data_eod`，同範圍允許多個 dataset（#715），FMP 補的列不需要改 Serve。

## 架構

### 新 feed：`fmp/us_equity_fmp_eod`

- `market_eod` v2（FMP 現行契約）、US equity、daily。
- 只做回補：`acquisition=false`、`historical=executable`。
- FMP 的 Source credential 涵蓋這個 dataset；每日排程、admission、名單更新只看會每日抓取的 feed（`acquisition_scopes()`／`PROVIDER_ACQUISITION_SCOPE`），所以 FMP control 的範圍與啟動條件不變。
- 不綁 scheduler；建立回補時以 FMP 的 control 存在為準。
- `historical_cohort=dated_release`、`historical_requests_per_date=1`（每日一次 `eod-bulk`）。
- `source_precedence=["twelve_data","fmp"]`，FMP 優先序在 Twelve Data 之後：
  - 先寫入的 Twelve Data 列不會被 FMP 覆蓋；
  - 之後 Twelve Data 取得同日資料時，覆蓋 FMP 列。

### 互補對照（`app/services/complement_feeds.py`）

```python
COMPLEMENT_FEEDS = {("twelve_data", "us_equity_eod"): ("fmp", "us_equity_fmp_eod")}
```

與 `OFFICIAL_HALT_FEEDS` 同一模式，只是補的是資料，不是無資料證據。

- **FMP 的名單**：一律取 Twelve Data 同日的 release，FMP 自己沒有 release。
  - 每個日期綁定 Twelve Data 該日 plan 的 release，與 Twelve Data 回補相同。
  - mapped 與 mapping gap 成員都會納入：Twelve Data 對不到代號的成員，FMP 仍可能有資料。
  - 每個成員的 `provider_symbol` 是 FMP 代號，由 canonical 代號轉換（`BRK.B` → `BRK-B`）。
- **預設只補缺口**：Twelve Data 同日已有結果的成員不抓。判斷方式同 #827 的 `_resolved_eod_members`：
  - Twelve Data 自己的寫入；
  - Twelve Data 的 no_data、unavailable；
  - FMP 已補到的成員。
- **算有資料**：以下判斷會把 FMP 寫入的成員算 `data`，理由記為 `fmp_complement`：
  - Twelve Data `classify_plan`；
  - #827 缺口判斷；
  - Twelve Data 回補日期的完成判斷。
  - 判斷依據：`market_data_eod` 同日列的 run 屬於 `us_equity_fmp_eod`，且已完成。
- **重算**：
  - FMP 回補 run 寫入後，Twelve Data 同日 plan 中被補到的成員重算摘要。
  - Twelve Data 同日回補日期若只剩 FMP 已補的成員，`partial` 改為 `completed`（同 #851 的 `recheck_citing_dates`）。

### 每日觸發

- 比照 #680 的 `previous_day_refetch`：Twelve Data 建立下一個 full_market plan 時，替最近 7 個已過完成期限的 Twelve Data plan 日期排入 FMP 回補。
  - 已過完成期限：紐約時間次日 05:00。
  - request key：`fmp-complement:us_equity_eod:<date>`，每個日期只會有一筆。
- Twelve Data 下一個 plan 在紐約時間 17:00 建立，此時前一交易日已過期限，FMP 也已發布。
- 停機後補建多個 plan 時，7 天範圍能涵蓋中間的日期。
- 名單為空的日期，項目記為 `skipped_no_members`。

### Fetcher

- FMP adapter 新增 `us_equity_fmp_eod`（代號由 Backend 轉好放在 `provider_symbol`）：
  - 每個日期只呼叫一次 `eod-bulk`（CSV，約 4 MB）；raw 保存一次，每個成員都引用這份 raw。
  - 從整份表格取出名單成員，產生 `market_eod` v2 contract。
  - 成交量無條件捨去。
- 名單成員不在整份表格裡時記為 `missing`。FMP 沒有這列，不代表當天無交易，所以不記 no_data。
- 整份檔案尚未有該日期的列時，整個日期稍後重試（`fmp_bulk_not_published`），不逐檔記 missing。
- 遇到 429 依既有的 quota wait 處理，不另設間隔。

## 實測（production 12-02）

Twelve Data 當天沒有列的成員共 58 檔：57 檔 mapping gap，用 `.` → `-` 轉換後全部在 FMP 的檔案裡；剩下 1 檔是 Nasdaq 停牌（SVA），已有 no_data 證據，不會被選入。

## PR 切分

1. **Fetcher**：
   - FMP `eod-bulk` client 與 adapter；
   - gzip CSV raw 格式；
   - 成交量捨去；
   - 測試。
   - 沒有 catalog 變更，先部署不影響現有流程。
2. **Backend + catalog**（疊在 1 之上）：
   - catalog、seed、migration 新增 dataset；
   - 每日抓取範圍與 credential 範圍分開；
   - 互補對照、名單與缺口選取；
   - `classify_plan`、完成判斷與摘要重算；
   - 每日觸發；
   - Dashboard 名稱；
   - 測試。
   - 部署順序照常：Fetcher 先、FinDB 後。
3. **文件整併與驗收**：
   - staging 以單日驗收：Twelve Data 缺口 → FMP 補 → Twelve Data plan 摘要變完整；
   - production promote 後，回補 10～11 月。
