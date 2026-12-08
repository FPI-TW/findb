# Production native 資料與回復驗收待辦

現行操作契約見 [部署文件](../operations/deployment.md)、[production 維運](../operations/production.md)
與 [Full market runbook](../operations/full_market.md)。

尚未完成：

- Provider-work 的受控 recovery 演練：同 provider daily → historical → daily 的 canonical proof、跨 provider
  並行、heartbeat-loss recovery、cancel／prepared drain 與 rollback。既有 failed／manual／raw_uploading
  證據不得整批重試、清檔或重設預算。實際 native 抓取與 fault／rollback 演練須另獲授權，不能以部署健康、
  原 rows 比對或本機測試代替。
- 新統一版在 production 的 accepted-record rollback 演練與可核對證據。
- 既有 missing／DQ alerts 的人工調查與修復；不得由部署成功自動結案。
- 舊 `planned` 休市日工作：production Twelve Data 美股 10/17、10/18、10/24 與 FinLab 10/24、10/25 在抓取前
  日曆防護下以 `CALENDAR_DECISION_REPAIR_REQUIRED` 結算 failed；frozen decision 更正走
  [凍結計畫的人工休市更正](../operations/full_market.md#凍結計畫的人工休市更正)，對應告警須逐筆核對後結清。
- 11/01 唯讀查核的後續：同一份有效快取被 mapper 確定拒絕時仍會用滿一般失敗額度，需依永久錯誤分類提早轉
  manual；TAIFEX 健康輸出仍計入 Backend 已 cancelled 的 10/13～10/27 本地 plan（944 個 manual）。

完成項目需整併至正式維運文件並自此移除；native 驗收與部署健康 gate 各自報告。
