# Current Backlog

> 只保存已核准範圍內的未完成工作。完成後直接移除；歷史由Git追溯。Active feeds
> 範圍見[現行架構](../architecture/overview.md#active-feeds)。

## CI/CD 五分鐘部署驗收

- [ ] Single-pass v4 已部署兩環境。FinDB／Fetcher × staging／production 各累積五筆一般增量成功樣本，
  每筆部署淨耗時小於 300 秒；保留超標、失敗與特殊情境樣本，不以空 commit 或 replay 補足。
  計時口徑、歷史基準、故障復原與驗收限制見[部署操作](../operations/deployment.md)。
  目前合格樣本：staging FinDB 1/5、Fetcher 1/5；production FinDB 4/5、Fetcher 1/5（Fetcher 首輪超標 6 秒的
  樣本保留）。後續量測 promotion 初始化／digest 複製，不減少健康檢查。

## 延後：平台強化

Production native 資料與實際 rollback 演練由
[未完成驗收](production-foundation-cutover-plan.md)單獨追蹤，不在此重複列項。

- [ ] 當單機故障開始阻塞release，或production topology需要先演練時，重新評估staging多EC2／ASG／
  blue-green、private subnet＋ALB，以及RDS Multi-AZ／read replica／proxy。
- [ ] Production SLA、法遵或客戶稽核需求確立時，建立正式24/7 on-call與企業稽核控制。
- [ ] Production環境複製或drift治理需求確立時，重新評估既有AWS data-plane資源的全面IaC import；
  目前OpenTofu只納管新增控制面並引用既有EC2／RDS／VPC。
- [ ] 若將 `release_fetcher_provider.sh` 開放為 standalone operator 介面，先補獨立 transaction hardening：
  previous-only stopped original 的 rename/start 必須在 recovery trap 後；stable accepted label 須明確驗證；
  state mkdir/chown/chmod 必須在完整可信 inventory 後。目前只支援 verified coordinator child，
  上述 standalone 邊界依賴 parent inventory／journal gate，尚未提供獨立介面保證。

## Provider metadata 與排程統一

現行契約見 [provider metadata](../architecture/provider_metadata.md)。剩餘項目：

- [ ] Slot 契約與 DB 欄位另以 expand／contract PR 退役；保留舊 raw／prepared／checkpoint 證據。

## Full-market external acceptance

- [ ] 以各 provider 的實際帳號確認 US 普通股／ADR、HK 主板／GEM、TW 上市／上櫃普通股與
  各類 ETF 的 entitlement，並保存完整 official universe mapping、各平台已確認
  限制的 API 用量證據與治理資料；受限項保持 blocked。

## Twelve Data 資料品質

現行抓取、價格基準與失敗分類見 [Full market](../operations/full_market.md#twelve-data-日資料與失敗分類)。

- [ ] 向 Twelve Data 書面確認：方案的美股成交量是否為 consolidated、收盤價是否為官方收盤、
  美東 17:00 日線是否定稿及事後修正政策、400 訊息族群。已確認 staging／production 共用同一帳號且無法
  發多組 API key；兩環境 governor 各自計算，現行逐檔串行用量合計遠低於 1597 credits／分鐘。
- [ ] 匯入 Twelve Data splits／dividends 至 `corporate_action`，使 `CORP_ACTION_CONTINUITY` 對美股生效；
  另評估 close-to-close 跳價 warning（現行 `ABNORMAL_RETURN` 只比較同日 open／close）。
- [ ] 以 FIGI／ISIN 保存美股商品永久識別，降低代號更名或重用造成的斷鏈與串錯公司。

## VWAP

港股與台股的日 VWAP，Owner 於 2026-11-19 核准、之後一起做；實測與初步設計見
[FMP provider 導入規劃](fmp-provider.md#vwap)。美股不做。

- [ ] 港股：由 HKEX 每日報表的成交金額 ÷ 成交股數計算。報表的接入與成交金額的保存在
  [HKEX 官方港股日線](../operations/hkex.md) 完成，這裡只剩計算與 Serve。
- [ ] 台股：由 FinLab `price:成交金額` 與 `price:成交股數` 計算。
- [ ] 定案儲存表、contract、DQ 與 Serve 回傳欄位。

## 不變約束

- 新資料來源只走provider-neutral Source contract；不恢復legacy direct routes。
- Serve不寫DB（唯一例外：盤中下載清單的`intraday_download_usage`每日額度記帳）；canonical read model不代表active provider feed。
- Schema只經Alembic改變；Fetcher不連FinDB DB、不import backend runtime。
- Contract升級採backend-first expand/migrate/contract。
- 新增資料域前，先核准provider entitlement、bounded universe、versioned contract、registry、
  normalizer、DQ、Serve shaping、monitoring與staging acceptance。
