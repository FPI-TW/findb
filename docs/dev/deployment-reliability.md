# 部署復原與耗時改善驗收計畫

已實作的流程與相容性條件見[部署手冊](../operations/deployment.md)。以下項目需實際環境或額外設計驗證。

## 驗收基準

以 [FinDB v0.1.83](https://github.com/FPI-TW/findb/actions/runs/50510537800) 和
[Fetcher v0.1.72](https://github.com/FPI-TW/findb/actions/runs/50511595647) 為改善前的對照。
單位為秒，SSM apply 包含主機更新與健康檢查。

| Production | 觸發至完成 | 純 CI | Promotion job | SSM apply step | 部署淨耗時 |
| --- | ---: | ---: | ---: | ---: | ---: |
| FinDB | 560 | 200 | 62 | 157 | 335 |
| Fetcher | 771 | 217 | 80 | 318 | 531 |

保留[五分鐘驗收口徑](../operations/deployment.md#量測與驗收)。CI 復用只縮短總耗時，不能算成部署淨耗時改善。

冷拉取、migration、回復及 replay 分開統計。保留失敗和重試間隔，不以 apply 耗時推算停機時間。

## 待驗收

- [ ] 檢視 production OpenTofu plan，核對兩個 instance roles 只有列舉日誌群組需要全域權限。
  套用後比對 CloudTrail 與 CloudWatch。依兩個 unit 的 command ID 逐筆確認 preflight、apply、
  finalize 的成功標記、耗時和實際產生的 stderr，確認 production 保留 90 天、staging 30 天。
- [ ] 在隔離的 Linux Docker／systemd 驗證取消、程序逾時、斷電、watchdog 提交和原容器精確復原。
  演練 finalize 後 runner 中斷的憑證補寫、舊版 replay、無法回到原 schema 的人工處理。
  另見[復原驗收](production-foundation-cutover-plan.md)。
- [ ] 先在 staging 檢查 Source 就緒端點、全部 lane 心跳及停止狀態。量測兩組並行時的 CPU、記憶體、
  swap、磁碟峰值、SQLite 鎖等待、各 provider 執行時間與共同健康觀察。驗收後才推進相同 SHA 和
  digests 至 production。資源或復原異常時兩環境一併回復序列模式。
- [ ] 比對兩個 production unit 的 CI 復用來源、fallback 情境與總耗時。保留 Fetcher 先行的相容性案例
  [#864](../operations/deployment.md#盤中整月大量回補)，不引入跨 unit 固定發布順序。
- [ ] 比較 FinDB 相同 revision 與 migration 部署的外部探測、認證查詢與 queue 健康。現有固定容器名稱、
  nginx 單檔掛載及整組 transaction labels 要求完整替換。先在隔離環境驗證 Dashboard 獨立更新、
  同機預啟動無狀態服務、健康後切換及失敗切回。若無法核實設定、credentials、grants、catalog、
  mounts、image digests 及 DB 相容性，保留完整流程，避免雙 writer。
