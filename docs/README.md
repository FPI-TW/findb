# FinDB 文件

本目錄只保存目前有效的架構、契約、操作規則與未完成工作。歷史決策、已完成計畫與
一次性cutover由Git history追溯，不在主文件持續維護。

## 從任務開始

| 需求 | 文件 |
| --- | --- |
| 理解整體資料流、服務責任、active feeds、full-market universe／daily plan與scheduler/calendar治理 | [architecture/overview.md](architecture/overview.md) |
| Provider catalog、生成產物、時間與非排程 metadata 的導入邊界 | [architecture/provider_metadata.md](architecture/provider_metadata.md) |
| 協調同 provider daily／historical／maintenance／rerun、排查 FIFO／fencing 與新增 provider | [architecture/provider_work.md](architecture/provider_work.md) |
| 實作或升級Fetcher與Source間的versioned contract | [architecture/ingress_contracts.md](architecture/ingress_contracts.md) |
| 呼叫Source、Serve或Admin API | [api/api_usage_guide.md](api/api_usage_guide.md) |
| 部署、migration、credential設定、release或rollback | [operations/deployment.md](operations/deployment.md) |
| 追蹤部署復原、CI 復用與雙環境部署耗時改善 | [dev/deployment-reliability.md](dev/deployment-reliability.md) |
| Production AWS 資源、IaC plan／apply、secrets、credential 與 calendar 初始化 | [operations/production.md](operations/production.md) |
| 啟用 Full market、管理 runtime/account enrollment、操作 Full market controls 與 drain；各 provider feed 的規則（含 HSIL 恒指參考資料與歸檔匯入） | [operations/full_market.md](operations/full_market.md) |
| 執行檢查與測試、了解 PostgreSQL fixture 隔離及並行驗證 | [operations/testing.md](operations/testing.md) |
| 使用營運台、交付分頁與統一重整／載入規範 | [operations/dashboard.md](operations/dashboard.md) |
| 管理staging原生／custom告警、SNS確認、collector與synthetic通知測試 | [operations/monitoring.md](operations/monitoring.md) |
| 驗證ingestion、監控queue、診斷delivery或重建RabbitMQ | [operations/ingestion.md](operations/ingestion.md) |
| 執行partial dump、seed、backfill、cache、reset或raw retention | [operations/data_maintenance.md](operations/data_maintenance.md) |
| 重跑staging／production效能基線、判斷何時進行效能優化，或查 provider 吞吐與序列點 | [operations/performance.md](operations/performance.md) |
| 查看尚未完成且已核准的工作 | [dev/backlog.md](dev/backlog.md) |
| 盤中資料（1 分 K、逐筆成交）在 Canonical R2 的物件、索引表、正規化規則與月底合併 | [architecture/intraday_storage.md](architecture/intraday_storage.md) |
| FinLab 盤中資料的實測事實、設計理由與尚未整併的項目 | [dev/finlab-intraday-batch1.md](dev/finlab-intraday-batch1.md) |
| FinLab 每日面板表的欄位字典、抓取與轉換、Canonical R2 的物件、索引表、月底合併與讀取 | [architecture/panel_tables.md](architecture/panel_tables.md) |
| FinLab 每日更新資料（第二波，#904）的三波劃分、盤點、已核准的設計方向、子批次，以及 2A 尚未加入的表 | [dev/finlab-daily-batch2.md](dev/finlab-daily-batch2.md) |
| FMP provider 的需求範圍、實測、指數選取依據、後續階段與待決事項 | [dev/fmp-provider.md](dev/fmp-provider.md) |
| 還原價的調整因子表、各 provider 的調整行為、計算方式與 DQ | [dev/price-adjustment-factors.md](dev/price-adjustment-factors.md) |
| 公司行動（分割與股息）的實測、契約、資料表、寫入規則與已定事項（已核准，尚未實作） | [dev/corporate-actions.md](dev/corporate-actions.md) |
| FactSet 港股 EOD、每日 HKEX 清單與現行名單回補 | [operations/factset_hk.md](operations/factset_hk.md) |
| HKEX 官方港股日線：報表行為、欄位層修正 FactSet、三方比對與原始報表歸檔 | [operations/hkex.md](operations/hkex.md) |
| TAIFEX 期貨 EOD 官方來源行為、日曆維護與待發布／休市排查 | [operations/taifex.md](operations/taifex.md) |
| 追蹤 production native 資料及 rollback 驗收 | [dev/production-foundation-cutover-plan.md](dev/production-foundation-cutover-plan.md) |

## Source of truth

文件用來解釋穩定邊界與操作意圖；精確行為依下列來源為準：

- API與schema：部署版本的OpenAPI、versioned contract endpoint及`contracts/`。
- Active datasets與policy：`backend/scripts/seed_data.py`及Fetcher的versioned configs；catalog feed 的
  provider、market、asset class 與 contract versions 由 provider catalog 投影，seed 只保存名稱、currency
  與 delivery policy 等 seed-only 欄位。
- Provider metadata／發布排程：`backend/configs/provider_catalog.v1.json` 是唯一手寫來源，Backend、Fetcher、
  Dashboard、Infra 只讀生成產物；Fetcher 每輪讀取 Source execution-config，image 僅保留非排程 descriptors
  與 bootstrap。生成清單與刻意手寫的 adapter／host 例外見 [provider metadata](architecture/provider_metadata.md#衍生值與刻意手寫的邊界)。
- DB schema：ORM與Alembic migrations。
- Runtime topology：`docker-compose.prod.yml`。
- Environment設定：`infra/env/`與`app.config.Settings`。
- CI/CD：`.github/workflows/`。

## 維護原則

- `architecture/`只描述現況與不可破壞的邊界。
- `api/`只保存穩定使用規則，不複製完整OpenAPI。
- `operations/`只保存可重複執行的runbook；一次性cutover完成後刪除。
- `dev/backlog.md`只列仍在核准範圍內的未完成工作，完成後直接移除。
- `dev/`只保存尚未完成的開發計畫。功能完成時，必須在同一個PR將仍有效的架構、契約、API
  或操作知識整併至對應的`architecture/`、`api/`或`operations/`文件，並移除完成的開發文件；
  不建立archive或保留已完成計畫，歷史由Git追溯。
- 架構或部署方式改變時，在同一個PR更新相關文件並移除被取代的描述。
