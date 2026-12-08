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

完成項目需整併至正式維運文件並自此移除；native 驗收與部署健康 gate 各自報告。
