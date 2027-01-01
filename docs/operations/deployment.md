# 部署、驗收與回退

本文描述兩個 AWS 環境共用的部署契約。Native 資料與實際 rollback 演練待辦見
[未完成驗收](../dev/production-foundation-cutover-plan.md)；部署健康通過不代表 native provider 問題已解決。

## 發布與設定

GitHub Actions 負責編排，不使用 GitHub Environment 設定、secrets、人工審批或身分綁定。
所有部署入口從 protected `main` 執行，再解析 immutable release。OIDC subject 是
`repo:FPI-TW/findb:ref:refs/heads/main`；套用 IAM 前須讀取 repository 實際 subject customization，
不得只依預設格式推測。不同 account、unit、publisher、deploy、promotion reader 維持分離權限。
Job 先 checkout immutable release，再於 `.deployment-driver` checkout protected-main driver 並載入 AWS 設定。
載入本機 composite action 後不得重新初始化根 checkout，避免 action 在 post cleanup 前被刪除。
第三方 Actions 固定完整 commit SHA；concurrency 依環境及 unit 分離，不取消進行中的部署。

| Unit | Staging | Production |
| --- | --- | --- |
| Backend＋Dashboard | `findb-cd.yml`，main 自動部署 | `findb-production-cd.yml`，人工 promotion |
| Fetcher 三個 images、八個 providers | `fetcher-cd.yml`，main 自動部署 | `fetcher-production-cd.yml`，人工 promotion |

兩個 production 入口只保留各自的 dispatch inputs、concurrency、unit CI、部署器與失敗回報；
tag 解析／binding 共用 `production-release.yml`，跨帳號 digest 複製與 production candidate bundle
共用 `production-promote.yml`，兩者以 `unit` 參數選擇 image 清單與 Fetcher 的 `migration_revision=none`／
`runtime_profile=unified` 規則。`release` 失敗（含輸入驗證與 binding 衝突）不發布 `DeploymentFailure`，
此時尚未變更 production。

Staging build／reuse immutable commit images；production 複製 staging 已 accepted 的同一組 digests，不重新建置。
Production 的 annotated immutable tag 必須指向 main history 中的相同 commit，tag object、commit、bundle、
image digests 與 acceptance 全部一致。FinDB 與 Fetcher 分別發布。人工發布與回退前，先核對過渡期間
新舊兩端的契約、execution-config、DB 與 checkpoint 相容性，再決定順序。若舊 Fetcher 不能接受新設定，
須先更新 Fetcher（見[盤中整月大量回補](#盤中整月大量回補)）；若新 Fetcher 需要新版 Source，則先更新 FinDB。
Staging 同 SHA 的自動部署固定先等 FinDB CD，需反向發布的變更應拆成相容的階段。

Repo 僅保存 bootstrap 定位資訊。部署控制從 AWS SSM 讀取，應用設定從 Secrets Manager 的
`runtime/configuration` 讀取；credentials 維持獨立 secret。每個 consumer 的必填、選填與預設值在
staging／production 完全一致，只有 values 不同。設定驗證／同步見 [infra/env](../../infra/env/README.md)。
Runner 不讀取應用 secrets，由 instance role 在 host 以 tmpfs 載入最小 consumer scope。
`APP_ENVIRONMENT=local|staging|production` 是應用環境輸入；immutable JSON 的 `deployment_target` 必須吻合。

Runtime secret loader 嚴格拒絕 consumer catalog 外的欄位。新版移除某個設定欄位時，先在停止狀態下從兩環境的
`runtime/configuration` 刪除該鍵（只建立刪除該鍵的新 secret version，核對其他值不變，不輸出 secret 值），再部署；
否則 Backend 與 Fetcher 的唯讀 preflight 都會以 `secret_schema_invalid` 拒絕，此時尚未 migration 或切換 containers。
Backend 的日曆政策由每個 provider 的 `<PROVIDER>_SKIP_NON_TRADING_DAYS`（`true`／`false`，預設 `true`，略過非交易日）
與 `EOD_LONG_GAP_TRADING_DAYS`（預設 5）控制；政策只在 Backend 保存，Fetcher 經 Source 決策，不持有 Serve calendar key。

### 港股 T+3 告警

1. Backend 由 `d5a1f7c38902` 升至 `b61e3a1c7f04`，新增可空的 `daily_delivery_plan_summary.hk_t3` JSONB 欄位，供輪詢查詢使用。毋須重建舊摘要、變更 Fetcher 或調整排程。
2. 部署 Backend 與 Dashboard。Backend 的 `runtime/configuration` 可選填 `HK_T3_ALERT_MODE`，預設 `shadow`。先在 staging 用隔離樣本驗證混合缺漏、申請結案與過期。production 先試算，至少核對一個實際到期窗口與五個交易日的連續缺漏判定，再統一將 Backend 設定改為 `active` 並重新部署。
3. 回退時將設定改為 `shadow` 恢復原告警，或用 `off` 一併停止試算，重新部署並核對下一輪監控。保留欄位、交付證據與既有申請。開關不會停止 [T+3 補缺](hkex.md#t3-自動補缺)。

### R2 credential 邊界

兩環境使用相同角色模型，但每個 credential 僅限自己的 bucket，不可跨環境共用。Cloudflare token
名稱、R2權限、AWS secret metadata與runtime consumer應維持下表一致：

| 環境 | 角色 | Cloudflare token | Bucket | R2權限 | AWS Secrets Manager | Runtime consumer |
| --- | --- | --- | --- | --- | --- | --- |
| staging | Raw publisher | `fetcher-staging` | `findb-staging-raw` | Object Write | `findb/staging/fetcher/r2/raw` | Fetcher all providers |
| staging | Raw reader | `findb-staging-raw-reader` | `findb-staging-raw` | Object Read | `findb/staging/findb/r2/raw-reader` | FinDB Worker |
| staging | Canonical publisher | `findb-staging-publisher` | `findb-staging-canonical` | Object Write | `findb/staging/findb/r2/canonical-publisher` | FinDB Worker |
| staging | Canonical reader | `findb-staging-reader` | `findb-staging-canonical` | Object Read | `findb/staging/findb/r2/canonical-reader` | FinDB Serve |
| production | Raw publisher | `findb-production-raw-publisher` | `findb-production-raw` | Object Write | `findb/production/fetcher/r2/raw` | Fetcher all providers |
| production | Raw reader | `findb-production-raw-reader` | `findb-production-raw` | Object Read | `findb/production/findb/r2/raw-reader` | FinDB Worker |
| production | Canonical publisher | `findb-production-canonical-publisher` | `findb-production-canonical` | Object Write | `findb/production/findb/r2/canonical-publisher` | FinDB Worker |
| production | Canonical reader | `findb-production-canonical-reader-v2` | `findb-production-canonical` | Object Read | `findb/production/findb/r2/canonical-reader` | FinDB Serve |

Raw reader secret只接受`CLOUDFLARE_R2_RAW_READER_ACCESS_KEY_ID`、
`CLOUDFLARE_R2_RAW_READER_SECRET_ACCESS_KEY`及選填session token；Raw bucket名稱留在
`findb/<environment>/findb/runtime/configuration`。部署目錄的distinct-key檢查必須保證Raw reader、
Canonical publisher與Canonical reader不是同一組credential。歷史`findb-fetcher-token`不屬於任何
runtime catalog，不得保留或重新使用。

憑證新增或輪替後，在該角色的 container 內以 `scripts/check_r2_access.py` 核對實際權限：Worker 讀一個既有的
raw 物件並核對 SHA-256，在 Canonical bucket 的 `acceptance/r2-access-probe/` 下建立、取代、刪除一個探測物件，
並確認帶版本條件的寫入會擋下重複建立與過期版本；Serve 讀探測物件。兩個唯讀憑證另外各嘗試寫入一次，必須被拒絕。
腳本只輸出步驟與結果，不輸出憑證、網址或物件內容。

```bash
docker exec findb-worker python scripts/check_r2_access.py worker --raw-ref <r2://...> --raw-sha256 <sha256> --keep
docker exec findb-serve python scripts/check_r2_access.py serve --canonical-key <上一步輸出的 key>
docker exec findb-worker python scripts/check_r2_access.py worker --delete <同一個 key>
```

## Staging／production 流程差異

以下比較以 repository 的 workflow／部署腳本為準，不代表已即時查驗 Actions 執行紀錄或 AWS 設定值。

| 項目 | Staging | Production |
| --- | --- | --- |
| 觸發 | push main 後由 `change_policy.py` 比對同 workflow 最後一次成功 push run 的 SHA 判斷受影響 unit，找不到可信基準時全選；也可人工 dispatch | 僅人工 dispatch，選擇 `promote` 或 `rollback`；push tag 不會觸發 |
| 版本選擇 | 完整 commit SHA；人工指定版本必須在 main history 中 | `findb-vMAJOR.MINOR.PATCH`／`fetcher-vMAJOR.MINOR.PATCH` annotated tag，指向 main history 中的 commit |
| 人工確認 | 手動新 candidate 要輸入 `deploy-new-candidate`；預設模式是 accepted replay | 必填 `PROMOTE_FINDB_PRODUCTION`／`PROMOTE_FETCHER_PRODUCTION`；不是 GitHub Environment 審批 |
| CI | candidate 部署前執行指定 SHA 的 unit CI，自動入口依變更範圍選擇，tree 相同且 PR 已完整通過該 unit CI 時復用 PR 結果；accepted replay 不重跑 CI | promotion 查驗相同 SHA 的 staging CI，證據不足時在 binding 後執行完整 unit CI。Rollback 核對既有 binding、acceptance 與提交證據，免重跑 CI |
| 發布 images | 依 commit tag 建置，已存在則重用；部署固定 digest | 從 staging accepted bundle 複製 exact digests 至 production ECR，綁定版本 tag；不重建發布 images，CI 仍可能建置測試 images |
| 發布契約 | manifest 的 `release_tag` 為空；建立 staging candidate bundle | 額外保存 tag object／commit／staging accepted bundle 的 immutable binding；產生帶 production identity 與 promotion source 的新 bundle |
| 環境位置 | AWS account `439622209937`；`findb/staging/*` ECR 與 `/findb/staging/<unit>/deployment` SSM | AWS account `289112218471`；`findb/production/*` ECR 與 `/findb/production/<unit>/deployment` SSM；另需 staging reader 與 production promotion role |
| Accepted bundle key | `<unit>/accepted/<sha>/<bundle-sha256>.tar` | `<unit>/production/accepted/<sha>/<bundle-sha256>.tar`；images digest 相同不代表兩環境 bundle checksum 相同 |
| 回退 | 人工 `deployment_mode=replay`，指定該 SHA 的 staging accepted bundle 與相同 `image_tag` | 人工 `mode=rollback`，指定 production accepted bundle、對應 tag 與既有 binding；共用部署器以 `replay` 執行 |
| 跨 unit 順序 | Fetcher 的 push candidate 會等待同 SHA 的 FinDB CD 成功；手動 dispatch 沒有此等待 | 兩個 production workflows 獨立，依新舊版本相容性決定先後，沒有跨 workflow 自動等待 |
| 部署失敗回報 | 兩個 staging 入口皆有 failure／cancelled job，發布 `FinDB/Staging` 的 `DeploymentFailure` metric | 兩個 production 入口在 CI／promotion／deploy 任一 failure 或 cancelled 時發布 `FinDB/Production` 的 `DeploymentFailure`（`DeploymentUnit=<unit>,Resource=github-actions`）；`release`（tag 解析與 binding）失敗不回報。每個 unit 一個 alarm，單一 datapoint 即告警、缺值視為正常 |

兩環境都在 `ap-southeast-1`，共用 `findb-deploy.yml`／`fetcher-deploy.yml` 和主機部署腳本。
新版均執行 preflight、單次 apply、健康檢查、immutable acceptance 與 finalize；replay 驗證既有 acceptance，
仍需本次 transaction decision。Workflow 只執行 schema-v4 單次交易；Fetcher 主機腳本 `deploy_fetcher_aws.sh` 與
`release_fetcher_provider.sh` 只接受 `FETCHER_DEPLOY_MODE=apply`，candidate、activate 或其他值在
任何 Docker 操作前以 `deploy_mode_invalid` 拒絕。FinDB 主機腳本 `deploy_findb_aws.sh` 只有兩種模式：
`apply` 由 `deployment_transaction.py` 部署新版本時使用；`activate` 是回復入口，FinDB transaction abort 時
由 `deployment_transaction.py` 執行前一版 release 自己的腳本、以 check-only activation 回到前一版
（只核對 exact DB revision，不執行 schema upgrade）。任何 release 都可能成為前一版，所以每一版都必須
保留 `activate` 的這個契約。candidate、空值或其他值在任何 Docker 操作前以 `deploy_mode_invalid` 拒絕。RDS 備份與 DB compatibility、Secrets Manager consumer isolation、controls stopped、
checkpoint 完整性及 activation health 並未因 staging 而放寬。兩環境的 Full market checkpoint
路徑差異見下方持久化狀態表；統一 runtime 的 rollback 下限也同時適用。

## 單次部署協定與五分鐘目標

新版 manifest／acceptance 使用 schema v4、`deployment_protocol=single-pass-v1`。一般增量部署的
目標為每個環境、每個 unit 低於 300 秒，包含 image build／push 或 promotion、編排、preflight、
主機更新、健康檢查及提交。Verify/test 與純跨 unit 等待另列；不能把主機健康檢查改名為 verify
來排除。冷快取、dependencies 大幅更新、大型 migration 與故障復原另列實測。

流程為 `preflight → apply → 健康檢查 → runner acceptance → finalize → committed receipt`。Preflight 不重複拉取
images；apply 只更新一次服務。FinDB 在停止 writers 並核對 graceful shutdown 後執行 migration／
reconciliation，nginx mounts 就緒後只建立一次，保留 queue、worker、API、Dashboard、公開入口及
lookup key probe。Fetcher 以 provider 分組載入 credentials，同組 consumers 序列替換；所有
runtimes 共用至少 25 秒健康觀察。部署不變更 Owner desired controls、quota 或 checkpoint。

FinDB Backend／Dashboard images 及 production digest 複製平行執行，所有子程序成功才發布
bundle；各 publisher／deploy／promotion reader 的 IAM role 邊界不變。Staging selection 合併到
policy，仍須通過 CI 或可信 PR evidence；production 未取得可復用證據時仍須完整 verify。Staging push 的 Fetcher 等待 FinDB 後，
只對實際 restarting runtimes 有界等待，不固定空等 60 秒；OOM、未知身分或非正常退出仍阻擋。

縮短耗時的現行實作，安全／健康檢查不因省時而移除：

- Build helper 指定 GHA cache `version=2`，保留每個 image repository 的獨立 scope 與 immutable tag／digest 檢查。
  服務端 cache 故障仍可能發生，不能把設定當作快取已命中的證據。
- Runtime secret loader 先驗證整個 consumer allowlist，再以最多四個並行 AWS CLI requests 讀取該 consumer 的
  secrets；所有讀取及 schema／distinct-key 驗證成功才產生 env，任何一筆失敗均不啟動 command。各 provider wrapper、
  migration 與長駐服務的 credentials 邊界保持隔離，不建立跨階段或跨部署 secret cache。FinDB 的 DB compatibility
  與 credential check-only 合併在同一短命容器，以 `sh -e` 確保前者失敗時不繼續後者。
- Fetcher apply 的初始 inventory 以一次 Docker inspect 取得所需欄位，只用於修改前檢查；替換、健康及復原仍讀取
  即時狀態。三個 exact images 平行拉取並各自核對 RepoDigest，全部成功後才修改容器。
- Staging 的 bundle preparation 在 reusable deploy job 內，共用同一次 protected-main driver checkout、AWS 設定與
  deploy role；publisher 仍是獨立 job／IAM role。Preparation input 只允許 main 的 staging candidate、空 bundle key
  與空 release tag；production 與 replay 傳入既有 bundle 的路徑。
- Fetcher 等待同 revision FinDB 後的即時恢復檢查放在 apply 的同一個 SSM command，位於 materialize、transaction
  建立及任何容器修改之前；使用 protected-main driver 的腳本與 SHA-256 驗證，`stable_seconds=0`、180 秒恢復期限，
  失敗即拒絕。恢復與 apply 各自保留 Bash 240／900 秒上限與 TERM cleanup；合併入口的 SSM／runner 上限為
  1500／1620 秒，沒有恢復檢查時為 1200／1260 秒。
- SSM 正常完成輪詢為兩秒；SSM gate 記錄成功命令 elapsed seconds。主機 wrapper 輸出不含 secret 的
  `deployment_runtime unit=... consumers=... seconds=... status=...`，區分 consumer 載入與命令的合計耗時。

### 持久化交接與復原

- `/opt/<unit>/transactions/<bundle-sha>-<run-id>-<attempt>/journal.json` 為 root-only、0600、原子
  fsync 的 journal，只記錄非敏感部署身分、original IDs、phase、deadline、current pointer 與健康結果。
- 主機修改前安裝 `findb-deployment-recovery-<unit>.timer`／`.service`，獨立於 SSM，每 15 秒巡檢，
  重開機後亦啟動。Apply 上限沿用 900 秒，watchdog 初始期限 1080 秒含 TERM 復原餘裕；健康後交接
  期限為 120 秒。Provisional containers 使用 `restart=no`。
- Runner 寫入 immutable accepted bundle／acceptance，另以條件寫入保存
  `<unit>[/production]/transactions/<transaction-id>.json`。Replay 也必須產生本次 decision，
  舊 acceptance 不能提交新 attempt。Instance role 只有讀取權，無新增寫入權。
- Finalize 與 watchdog 使用同一主機鎖，核對本次 decision、container IDs／images／啟動時間及健康，
  才更新 pointer、啟用 restart policy 並提交 journal；不重新啟動服務。已提交舊容器清理可重試。
- Runner 收到 finalize 的確切 SSM 成功標記後，在 accepted bundle 旁條件寫入
  `<bundle-sha>.<run-id>-<attempt>.committed.json`，包含原 decision、committed phase 及另一筆
  finalize command ID。Promotion 綁定與 replay 以首次 immutable acceptance 對照該 attempt 的證明。
  未帶 `commit_proof` 的舊紀錄只接受 GitHub 可核實之原 workflow、run、attempt 的 finalize 成功步驟。
  查無資料即阻擋，不能改用其他 attempt。主機已提交但 runner 未寫入證明時，先核對原 SSM command、
  journal、receipt 與 pointer。在可信 runner 上重驗同一 instance 的成功標記後，才可沿用原 run、
  attempt 和已驗證的 manifest 重試 `deployment_receipt.py --finalize-command`。只有 watchdog 完成時，
  先對原交易重試冪等 finalize 並取得成功標記。保留既有物件，禁止手工編造或覆寫證明。
- Runner 中斷後，watchdog 先嘗試提交已健康且有有效 decision 的交易。無法確認時停止未提交容器。Fetcher 還原原 runtime IDs 與
  pointer；FinDB 只在舊 release 的 exact DB revision 檢查通過後復原，絕不 downgrade schema。
  長時間 FinDB 復原亦持久化 child PID／boot identity，避免 SSM 中斷留下無主部署程序。
  不能復原或容器未 graceful shutdown 時記錄 `recovery_required`，不自動重啟異常關閉的舊 runtime；
  本次交易新建、且自行以非零狀態結束的 Fetcher consumer（例如啟動時被 Source 拒絕）不在此限，回復時直接
  撤下並還原原本的 runtime；被 signal、OOM 終止或有 Docker error 的仍記錄 `recovery_required`。
  後續部署阻擋，需操作人員處理。
- 新 Fetcher 身分由 transaction label、root-only committed journal／receipt 共同證明；部署不再寫
  `com.findb.fetcher.accepted`（#877）。新 preflight 不接受未提交 transaction。

調查交接問題時，先核對 SSM command、journal phase、S3 本次 decision 與 current pointer。
可由 root 執行 release 內的 `python3 infra/deploy/deployment_transaction.py finalize --root <release-root>`
重試提交；`abort --root <release-root>` 會先確認是否已有有效 decision，存在則完成提交，否則復原。
不得刪除 journal／checkpoint 或重置 controls 來繞過未解決的 transaction。

### FinDB 復原與 schema 相容性

1. `host_stage` 依序記錄 `preflight → rendering → stopping → stopped → database → schema_verified → starting`。
   拉取與 DB 唯讀檢查在渲染公用設定前執行。若 preflight 失敗且原容器身分和狀態完全相同，直接結束交易，
   不重啟服務。之後的階段可能已改寫共用檔案，須核對 journal、實際 revision 與容器，不能只看 stage。
2. 遇到 `recovery_required` 先凍結發布，保持 controls 停止並確認無活動 writer。比對 RDS endpoint、
   可還原時間、備份與實際 Alembic revision，保存原始 journal、pointer、SSM command ID、manifest、
   容器 ID、image digest、mount、退出狀態和本次 decision。不匯出 secrets。查明失敗原因再處理。
3. 確認舊版 exact revision 相容後才可用原交易的 `abort` 重試復原。若 migration 已改變 revision，
   保持阻擋，先在隔離的備份還原環境驗證修復及資料一致性。還原環境啟用 Fetcher 前依
   [緊急停止程序](full_market.md#緊急停止) 停止 controls。由維運人員審核 DB 修復或還原計畫與資料落差，
   不自動 downgrade，也不直接改 journal。若只能向前修復且舊版不再相容，現有 abort 無法安全解鎖，
   需另行審核復原方案。新增 migration 採 expand-contract，先交付相容讀寫，再移除舊欄位。
4. 僅在原交易已 committed／aborted，pointer、runtime 身分、認證查詢、queue、worker、資料指紋均正常後
   才恢復發布。Scheduler 由 Owner 另行決定何時啟動。

Deploy role 可以取消自己的 SSM 部署命令。`ssm:CancelCommand` 沒有 resource-level IAM 支援，因此獨立 statement
使用 `Resource="*"`，並以 `aws:RequestedRegion` 限制為 `ap-southeast-1`；SendCommand 仍限制各 unit 的主機。
[AWS CancelCommand API](https://docs.aws.amazon.com/systems-manager/latest/APIReference/API_CancelCommand.html)
明定取消不保證底層程序終止，取消後仍依上述流程核對 journal 與主機狀態。

### 版本相容與部署順序

Schema-v3 的 manifest／acceptance 與 bundles 以 immutable 形式留在 S3、不覆寫，但不能部署或 replay：
deploy workflow、production release binding、promotion 與 `deployment_receipt.py` 只接受 schema 4、
`deployment_protocol=single-pass-v1`。回到較早版本時，只能選 rollback 下限以上的 schema-4
accepted bundle。Fetcher topology 的 `fetcher_bundle_version` 獨立於 manifest schema，rollback 下限見
[現行 rollback 下限](#現行-rollback-下限)。

兩環境 deploy bundle bucket policy 的不可覆寫條件（staging `DenyAcceptedBundleOverwrite`、production
`DenyImmutableReleaseOverwrite`）涵蓋 accepted 路徑與 `<unit>[/production]/transactions/*`，`s3:PutObject`
必須帶 `If-None-Match: *`；HTTPS 與 KMS 規則不變。

Image prune 移至獨立 `Deployment image maintenance` workflow，每週一臺北時間 04:25 執行，也可
人工啟動；依 environment／unit 使用與 CD 相同 concurrency group，並取得主機 transaction lock。
只清除未使用且超過 168 小時的 images，有未解決 journal 時拒絕清理。Cache 生成及必要健康檢查
仍保留於部署計時內。

### Lookup 日期範圍升級

Alembic `c9a3e7b21f06` 在同一個 transaction 建立 `lookup_coverage`、兩個列級 trigger，並掃描
既有日 K 和盤中索引，依寫入資料集及標的初始化日期集合。首次升級會增加 migration 時間和暫存
磁碟用量，建立 trigger 到交易結束前會阻擋兩張來源表的寫入。沿用停止 writers 後再升級的順序。
降版會卸除兩個 trigger、函式及摘要表，保留原始行情。重新升級會重建摘要。

憑證同步把 `dashboard-lookup` 的每頁上限調至 1,000，僅用於 `list_instruments`，其他分頁路由
維持 100。部署在原有 Lookup 授權探測後，另以同一個 nginx 入口查詢一次 `/api/v1/serve/datasets`。
wget 逾時設為 10 秒。回應須成功、有資料集且每列包含代碼與 coverage 物件。失敗時記錄
`lookup_datasets_unavailable`，不記錄回應內容。兩環境驗收時需逐項比對最早日、最新日和標的數，
包括尚未寫入的資料集。詳見[效能量測](performance.md#lookup-資料集時間範圍)。

### 量測與驗收

四個 CD workflows 的 `deployment-summary` 上傳 `deployment-timing-<unit>` JSON 並寫入 Actions
summary：總牆鐘、僅 verify/test 阻塞、僅跨 unit 等待、部署淨耗時及各 job／step 階段。平行 jobs 不相加，重疊
部署工作的 verify／等待區間不扣除；超過 300 秒標示 warning，失敗紀錄也保留。起點為首個 job
開始，結束為部署 jobs 完成，初始 Actions queue 與 summary job 本身不列入。Fetcher 等待同 revision
FinDB 的 step 另列排除；恢復狀態、preflight、健康、cache 生成、acceptance 與 finalize 仍計入。
JSON 依 attempt 分開，保留部署 job／step 的 UTC 起訖。首次執行另列觸發到部署完成和初始排隊時間，
重試不把兩次之間的等待算入 queue。FinDB apply 期間由 runner 每約 5 秒請求一次公開的
`/dashboard/lookup`，在 3 秒內最多接受一次同主機 HTTPS、同路徑且帶查詢參數的 307 導向。
最終須為 HTTP 200、HTML 且主標題為「金融商品查詢」。只記錄狀態碼鏈（0 表示請求失敗）、
驗證結果、最後成功、首次失敗及恢復時間，不記錄導向網址、參數或回應內容。沒有基線或
尚未恢復的區間保留空值。取樣僅反映該路徑在觀測期間的可用性，可能受快取或網路影響。

FinDB 的 ingest 在 30 秒啟動期每 2 秒檢查一次，穩定後維持 15 秒。Dashboard 仍等 ingest 健康，
nginx 仍等 Dashboard 啟動。首次使用時確認兩環境 Docker Compose 都能解析 `start_interval`，
並核對容器實際啟動設定。較短的探測間隔只能縮短服務就緒到偵測之間的等待，部署仍會停用入口。

在 CloudWatch 依 SSM command ID 篩選 `deployment_phase` 可拆解主機耗時，時間單位為秒。
FinDB 的 `compose_up` 包含 nginx 替換與等待依賴啟動。`worker_ping` 和 `app_health` 並行，
計算總時間只取 `parallel_health`。另列 topology、queue、nginx、lookup 認證、快取與公開健康檢查。
Fetcher 逐一記錄各 runtime 的 `check`、`retire`、`control`、`start`，未包含目錄準備等前置作業。
以 `deployment_runtime` 的 `probe_provider` 和 `replace_provider` 比較各批耗時，
每批取最慢一組，勿把同時執行的秒數相加。實際部署總時間仍以 Actions 計時為準。

初始預算為編排 45、建置／promotion 75、preflight 30、apply／health 130、commit 15 秒，共 295 秒。
重構前（2026-11-09）成功基準：FinDB staging 約 9:01、Fetcher staging 約 10:46（已扣純 FinDB wait）、
FinDB production 約 6:31、Fetcher production 約 8:31（已扣 verify）。

完成驗收需 staging、production 的兩個 units 各累積五筆一般增量成功部署，每筆低於 300 秒，
不得以重用同一 image 的 replay 或空 commit 代替一般增量樣本；冷建置與大型 migration 另外分類，超標與失敗樣本
保留。目前樣本數見 [backlog](../dev/backlog.md#cicd-五分鐘部署驗收)。合併前本機測試不能取代這些 AWS 實測；
Linux CI 額外執行真實 Docker 替換／復原及 systemd watchdog 測試。正常部署成功不替代 AWS 故障注入、取消、
主機重啟與正式 rollback 演練。

已量到的主要成本：apply／健康檢查占部署淨耗時最大部分（各次實測 FinDB 約 86–168 秒、Fetcher 約 128–187 秒），其中
以上 Fetcher 樣本採用逐一替換，改為兩組並行後仍保留共同觀察下限；production 另有 promotion 準備與 digest 複製的波動。
後續候選為與 image digest 綁定的 migration revision metadata（避免 runner 再拉 image 解析 `alembic heads`）
與細部 health probes 平行化，先累積實際增量的分布再決定，不縮短安全／健康觀察下限。

## 共用部署順序

變更範圍不以 `github.event.before` 計算：被後續 push 取代而取消的 pending run、或部署失敗的 run，
其變更會由下一次 push 併入比對，不會因下一個 commit 只改文件而漏部署。`fetcher/` 與所有 `infra/`
變更都會觸發 FinDB CI（Backend tests import Fetcher 並檢查 infra 檔案）；`.github/actions/` 變更
同時觸發兩個 unit 的 CI 與 staging rollout。

Push 入口在 change policy 選到某 unit 的 CI 時，先以 `infra/deploy/ci_evidence.py` 查詢可復用的 PR CI：
合併 commit 必須對應唯一、同 repo、base 為 main 的已合併 PR，其 tree 與 PR head 完全相同；該 head 最新一次
`Required CI` 必須成功，且該 unit CI workflow 的每個 job 於最新 attempt 皆為 success（PR 略過該 unit 時不算）。
符合時跳過 `verify` 並在 log 輸出 `ci_evidence=reused` 與 PR／run ID；任何不符或 API 錯誤都輸出
`ci_evidence=unavailable reason=...` 並照常執行 CI。Staging 手動 candidate 仍跑完整 CI。

共用 AWS 設定步驟只在同一 job 使用剛完成 OIDC 認證的帳號輸出，並與 bootstrap 核對。
若輸出缺失或在本機直接載入，會以 STS 再確認身分。讀取的 SSM 參數必須為目標帳號、
區域與路徑的非機密 String。寫入設定時一律重查 STS。不同角色之間不傳遞臨時憑證。

Production promotion 只需複製映像。先檢查 runner 的 Buildx 是否提供所需的 imagetools
inspect 與 create 選項，缺少時使用固定版本的 setup action。複製前後仍核對 immutable tag 與
digest。驗證或複製失敗直接中止，不能重建映像代替。

Production promotion 由 protected main 的 driver 核對 staging acceptance、提交證據與 manifest。
僅限同 repo、main push、同 unit、同 SHA 且建立 bundle 的 run 及其最新 attempt 成功，並核實
policy、publish、deploy、finalize 和完整的 unit jobs。Staging 若跳過 verify，則須另由 acceptance
記錄的 PR run ID 追溯並重驗上述 Required CI。發布 SHA 的 unit CI 和 Required CI 定義須和 driver
一致。Summary 列出來源、staging attempt、tree、workflow 摘要或重跑原因。
CI 查證失敗時重跑 verify。身分、digest、binding 或提交證據不符則阻擋發布。
取消、失敗或無證據的 skipped verify 都不能進入 promotion。兩個 production 入口仍可獨立執行。
`verify` 可能被跳過，因此其下游 job（`publish`、`deploy`）的 `if` 都必須含
`!cancelled()` 或 `always()`，否則隱含的 `success()` 會因上游 skipped 而連帶略過部署。

排查「合併後失敗」時，先分開核對 PR 的 merged state、Required CI 與 main push 的 CD。
Fetcher CD 的 `Wait for same-revision FinDB staging rollout` 若回報
`FinDB rollout concluded failure`，代表上游 FinDB CD 失敗，須先追查該版本的 FinDB deploy job。
若 Actions 只有 `SSM terminal invocation failure` 與 `response_code`，以 log 中的 command ID、
target instance 和 region 唯讀查詢 `ssm get-command-invocation` 的 stdout／stderr；
必要時查對應 CloudWatch output。Exit code 本身不足以判定是 migration、configuration 或 health check。
重試前須確認 command 已終止與主機恢復狀態；未取得遠端輸出時，不宣稱已回滾或服務健康。

SSM 輸出保存在 `/findb/<environment>/<unit>/ssm`，staging 保留 30 天，production 設定為 90 天。
以 command ID 對照 preflight、apply 和 finalize 的 stdout 及實際產生的 stderr。若有成功 invocation
卻找不到 log stream，核對 instance role 的 `logs:DescribeLogGroups` 與各自群組的寫入權限及 CloudTrail 拒絕紀錄。
修正權限不會補齊歷史資料。

SSM gate 只轉印固定文法的診斷，不直接輸出任意 stdout、stderr、Source 回應、Docker Error、environment 或
credentials；其他失敗保留安全通用訊息及 command ID：

- `fetcher_deployment_blocked reason=scheduler_not_stopped execution_profile=full_market provider=<provider>`：
  scheduler 仍在運行，Actions 提示先在 Dashboard 停止對應 scheduler，等待 desired／observed stopped 後重試。
- `fetcher_host_blocked reason=runtime_not_eligible execution_profile=full_market|historical provider=<provider>`：
  host eligibility 拒絕某個已知 consumer（重啟循環、非零 exit、OOM、identity 或 argv 不符），Actions 提示檢查
  既有 consumer、保持 control 停止並安全復原原 owner。
- Host scripts 的已處理失敗都以固定 `<component>=failed reason=<token>` 行結束，多半寫在 stderr。SSM gate
  同時讀取 stdout 與 stderr，只轉印完全符合此文法的行（已知 component、小寫 reason token，以及選用的
  `runtime=`／`container=`／`service=` 名稱或 `committed=true`），依首次出現順序去重、最多 8 行，以
  `遠端部署失敗原因` annotation 顯示。

Daemon container 為 running 且 idle 不等同 scheduler control 仍允許抓取，不能以 Docker running 直接阻擋部署。
主機腳本的修正必須進入新的 immutable release bundle 才會生效，重跑原 SHA 的既有 bundle 不會取得修正。

若 FinDB apply 回報 `writer_shutdown_not_graceful`，cleanup 會維持 application containers 停止，
不會自動恢復服務。先核對遠端輸出確實停在 migration 前、`current` 仍指向原 accepted release，
且各容器的 image digest 與原 manifest 一致；符合時可重新啟動這些既有容器恢復原版，驗證健康、
具認證的 Serve 查詢、停止的 controls 與資料指紋後，再重跑失敗的 deploy job。
不得修改容器 exit code 或跳過 graceful-shutdown gate；若已開始 migration 或映像不符，須改走
對應的復原流程。Serve 停止時若持續等待 background tasks，保留其 shutdown log，恢復後重測原本
逾時的查詢，不能只用 `/health` 判定查詢已恢復。

Backend image 以 `uv sync --frozen --no-dev --no-install-project` 安裝 runtime，只有 `/app`，
不包含 Backend dev group 的 editable `../fetcher`。部署 migration 直接執行 PATH 中的
`/app/.venv/bin/alembic`（`alembic upgrade head`、`alembic current`），不得裸用會重新處理
開發依賴的 `uv run alembic ...`，避免在執行 Alembic 前因
`Distribution not found at: file:///fetcher` 退出。驗證必須涵蓋實際 image 內的部署命令，
repo checkout 的 migration tests 與 image build 成功不足以覆蓋這個邊界。
此錯誤若發生在 `writers_stopped` 之後，失敗 cleanup 會維持服務停止，不能視為已恢復舊版。

`calendar_market.market` 有格式約束 `^[A-Z][A-Z0-9_]{1,9}$`，允許新增市場，並非固定市場清單；新增市場代碼須符合。

Staging replay 不執行 image publish；FinDB／Fetcher CD 的 deploy job 使用
含 `!cancelled()` 的明確條件，允許 policy 成功、mode 為 replay 且 publish skipped 的組合，
避免被略過的 publisher 連帶略過 deploy，並保留取消整個 workflow 時不繼續部署的行為。
恢復後須確認實際 deploy／activation job、服務與公開 endpoint，不能只看 workflow 的 success。

1. 解析指定版本與 AWS 設定，驗證 schema、account、instance tags／instance profile、SSM Online、
   registry、release manifest 與 exact image digests。RDS 需 available、備份保留至少一天，且可還原時間不超過一小時。
   Production FinDB promotion 在 tag binding 前先檢查一次，部署前再檢查。`rds_backup_in_progress`
   須等備份結束再重試，`rds_recovery_point_stale` 需查還原時間，`rds_identity_invalid` 需核對帳號與目標。
   Staging push 若因等待 FinDB 失敗而中止，FinDB 成功後再重跑 Fetcher。Production Fetcher 獨立發布不查 RDS。
   下表列出兩環境的備份與維護時段。

   | 環境 | RDS | 每日備份（UTC／台北） | 每週維護（UTC） | 保留 | 設定位置 |
   | --- | --- | --- | --- | --- | --- |
   | staging | `fin-db` | 18:00–19:00／02:00–03:00 | 週三 14:22–14:52 | 10 天 | 不在 tofu 管理內，以 `aws rds modify-db-instance --preferred-backup-window` 修改 |
   | production | `findb-production` | 18:00–19:00／02:00–03:00 | 週日 19:00–20:00 | 14 天 | `infra/tofu/production/database.tf` 的 `backup_window` |

   備份時段避開白天合併後的自動部署。調整任一環境的時段時同步更新此表。
2. 以實際 image 執行 configuration、DB migration compatibility、credential reconciliation 的唯讀 preflight。
   SQLite checkpoint 必須存在且完整；已安裝 runtime 的 checkpoint 遺失不得被當成新主機初始化。
3. Backend apply 停止公開 nginx、舊讀寫服務，優雅停止 writers；若前版與目標環境及 revision 一致且 DB 已通過 exact 檢查，可略過 Alembic upgrade。其餘 candidate 以 migration role 升級。仍須再核對 exact revision、
   校準 DB grants、deployment credentials 與 registry。兩環境執行相同步驟，不執行 calendar seed 或 completeness gate。
   每次 FinDB 部署都會執行 `provision_registry.py`，即使略過 Alembic upgrade 也會同步受支援資料集的
   `name` 與 `description`。名稱由 `backend/app/vocabulary.py` 的 `DATASET_NAMES` 提供，
   描述由 `backend/scripts/seed_data.py` 的 `DATASETS` 提供。
   僅名稱或描述不同時保留原有 `config`，不改啟用狀態、排程或歷史交付。部署報告的
   `changed_dataset_keys` 合併列出契約設定與名稱、描述有變更的資料集，重跑無差異時保留 `updated_at`。
   既有 plans、first dates、prepared deliveries 與凍結的日曆與政策快照完整保留。
4. Schema-v4 Backend apply 只更新一次服務，驗證 API、Dashboard、RabbitMQ durable topology、worker
   ping／heartbeat、queue health、公開入口與 Serve key 注入。Fetcher 在 offline config、controls
   stopped 與 checkpoint 驗證後按 provider 分批替換各 runtime，保持 controls 停止，完成共同健康觀察。
5. Runner 保存 immutable accepted bundle／record 及本次 transaction decision，綁定 commit、unit、
   target、digests、SSM command 與成功結果。SSM timeout、結果不明或缺少成功 marker 均不得視為 acceptance。
   Provider 安裝抑制 Docker image pull 的例行 stdout，避免超過 SSM 回應上限而截斷終態 marker；
   錯誤 stderr 與失敗 exit code 仍保留，不以 CloudWatch 的成功文字繞過 acceptance gate。
6. Finalize 在主機鎖內核對本次 decision 與 runtime identity，提交 current pointer、啟用 restart
   policy 並清理舊容器，不重新部署。Fetcher daemon 可保持 idle，抓取 desired state 仍由 Owner 人工控制。

日常 deployment 不執行 provider native 抓取 gate。不可因驗收而自動 start controls、重設首次日期，
也不可將任何 provider 或 R2 未完成的 native 驗收描述成部署成功的一部分。

## Runtime 與持久化狀態

每次 Fetcher bundle v11 部署固定安裝二十個 consumers：每個 provider 一個 `findb-full-market-<suffix>`
與一個 `findb-historical-<suffix>`，再加上 FinLab `intraday` 執行線的 `findb-full-market-intraday-finlab` 與
`findb-historical-intraday-finlab`，以及 FMP `equity` 執行線的 `findb-full-market-equity-fmp` 與
`findb-historical-equity-fmp`。Daily 使用 `findb-fetch-runtime --execution-profile full_market`、
catalog 的 feeds 與 calendar；沒有 Pilot profile 或 enable flag，安裝拓撲不隨設定改變。

Consumer 拓撲由 catalog 產生的 `infra/deploy/generated/provider_inventory.v1.json` 決定，每列有
`name`、`provider`、`role`、`lane`、`image_key`：每條[執行線](../architecture/provider_work.md#權威範圍與排序)
一個 Full 與一個 historical consumer。目前 FinLab 的四條盤中 feed 在 `intraday`、FMP 的美股日線在 `equity`，
其他 consumers 的指令與檔名都不變。非 default lane 的 consumer 名稱是 `findb-full-market-<lane>-<suffix>` 與
`findb-historical-<lane>-<suffix>`（lane 的 `_` 換成 `-`），指令多帶 `--lane <lane>`。Full 的 checkpoint 是
`<Full 目錄>/state-<provider>-<lane>.sqlite3`；historical 與 default 共用 provider 的 historical 目錄。兩者都與
default 共用同一 provider image 與 SDK cache。
lane 放在 provider 前面，因為部署交易把「consumer 名稱加 `-`」開頭的容器都視為該 consumer 的替換中容器；
exporter 與部署腳本都拒絕任何一個 consumer 名稱是另一個名稱加 `-` 的開頭。部署腳本驗證 inventory 時，
每個 provider 的每條 lane（含 default）要恰好一個 Full 與一個 historical consumer。
Lane consumer 不讀 default consumer 的 Full checkpoint：把 feed 移到另一條 lane 時，已跑過至少一輪、尚未結束的
work 會從空 checkpoint 重建計畫並重送已完成的成員（Source 對已記錄的 no_data 回 409），要先在原 lane 跑完或結束。

Bundle 內含生成的 `provider_inventory.v1.json`；各環境的 `bootstrap.*.v1.json` 只含 version、deployment_target 與
poll_seconds，排程由 Backend 的 execution-config 提供（調整同 schema 的排程只需發布 Backend）。Host eligibility、
recovery gate 與 Backend owner-lock 使用相同 inventory。主機上的容器必須剛好是這些 consumers：未知、重複或缺少
consumer 都以 `consumer_inventory_mismatch` 阻擋，不當作空主機；已停止的備份容器（例如 `provider-work-backup-*`）
同樣算在內，不因名稱而自動忽略，也不在 CD 內自動刪除。先核對現役 consumers 的 accepted identity，逐一確認額外
容器來源與停止狀態，將 rootfs export、inspect、diff、mount inode 與 SHA-256 manifest 保存於 root-only 封存目錄，
經 Owner 核准後才按固定 container ID 移除。保留 images、所有 volumes、checkpoint／cache 與 bind mount，禁止
`--force`／`--volumes`；清理後重驗原現役 ID、mount inode 與 host guard，再重試 CD。

| 狀態 | 路徑 |
| --- | --- |
| Full checkpoint（每個 provider 一個檔） | `<Full 目錄>/state-<provider>.sqlite3`；Full 目錄 staging 是 `/var/lib/findb-full-market/staging`，production 是 `/var/lib/findb-full-market`（保留既有路徑）。非 default lane：`state-<provider>-<lane>.sqlite3` |
| 主機共用的舊 Full checkpoint | 已封存於 `/var/backups/findb-shared-checkpoint/` 並自 `<Full 目錄>` 移除，見下方「Full checkpoint 分檔」 |
| 共用帳號 governor | `/var/lib/findb-account/<environment>/governor.sqlite3` |
| Provider-work journal（每個 provider 一個檔） | `/var/lib/findb-account/<environment>/provider-work-<provider>.sqlite3`；非 default lane：`provider-work-<provider>-<lane>.sqlite3` |
| Provider-work host lock | `/var/lib/findb-account/<environment>/provider-work-<environment>-<provider>.lock`；非 default lane：`provider-work-<environment>-<provider>-<lane>.lock` |
| Historical request state | 原 provider `/var/lib/findb-*-fetcher/historical`，Twelve Data 為 `/var/lib/findb-fetcher/historical` |

Historical Twelve Data／FinLab 以 Backend request／item lease 為持久狀態。
驗收應依實際 entrypoint 與 mount 判定使用中的檔案，不能把共用 helper 的未使用通用 state path 當成遺失 checkpoint。

每個 `findb-historical-*` worker 是獨立 transactional consumer，沿用既有人工歷史回補請求機制；
所有 acquiring consumers 使用同一帳號 governor mount，保留 credential pins、
quota debt、unknown liability、cooldown 與 prepared delivery。不同環境仍使用各自帳號與儲存。
容器 UID/GID 為 10001，state directories `0700`、SQLite `0600`；provider credentials 不跨 consumer 注入。

### Fetcher 全域預檢與替換

首次採用此版部署腳本時，既有主機所連的 Source 必須先提供
`GET /api/v1/source/scheduler-controls/{scheduler_key}/deployment-readiness`。
此相容性要求只涉及端點可用性，未建立跨 production workflow 的順序限制。
全域預檢只讀取各 provider 的 `runtime/configuration` 與 `api/source/<provider>`，
驗證後只輸出 Source URL、選用的 private IP 與該 provider 的 Source key。
每組替換前重新載入並驗證完整憑證，包含 R2 與供應商金鑰。這些額外金鑰若有問題，
可能在前面批次已替換後才發現，由部署交易統一復原。
預檢使用各 provider 的 Source key，唯讀檢查 desired、所有 catalog lane 的 observed 與最近三個預期週期內的心跳、
未結算 owner、historical、prepared work 及處理中的 run。探測不回報 heartbeat。缺少執行線、
回應過期、身分不符或任何一組未排空，均在登記或替換前拒絕。無既有 Full runtime 的全新安裝無心跳可查，
仍須通過逐一的停止及 checkpoint 檢查。

停止抓取時，daily 工作本輪結算為 `retry` 後，下一輪可能帶有 `drain_only` 標記。
若工作與下一輪都在排隊、所有已準備的交付都有收據、相關 run 均已結束，且沒有待回報的
Source 錯誤，這筆重試不阻擋部署。預檢保留原佇列與標記，等下次 Owner start 再續抓。
若仍有待交付內容或未結算的 owner，應先查明排空進度，切勿為通過預檢而刪除工作。

兩環境共用同一 bundle 腳本。先登記全部原容器，完整安裝每批最多兩個 provider。
同一 provider 的 Full、historical 與各 lane 依序更新，共用目錄與 raw marker 的設定持鎖。
每個 consumer 仍使用原映像執行獨立 `--check`。Full 停止後保留 `--require-stopped` 與 checkpoint
完整性檢查。舊容器停止後一次查驗 ID、退出碼、運行狀態、OOM 及 Docker 錯誤，
候選容器另一次查驗映像、使用者、記憶體限制、狀態及重啟次數，任何缺失或不符都中止。
安裝不完整時逐組執行。任一失敗即停止派新批次，父程序等待同批退出後統一復原。全部 20 個 consumers
仍須共同健康觀察至少 25 秒。部署並行不開啟抓取，staging 測試一次仍只開一個 provider。

部署前 Owner 必須停止所有 controls，等待 desired／observed 都 stopped，取消或等待 historical／maintenance
acquiring work 完成。Idle daemon 仍顯示 running 是正常狀態；helper 會優雅停止並確認 exit 0、非 OOM、無 Docker error。
Provider container 收到 TERM 後有 90 秒完成當前 bounded operation 與回收隔離 child；此上限涵蓋
FactSet 最長 60 秒查詢、額外 20 秒 supervisor deadline 與 process-group reap 緩衝。超過時 Docker 才送 KILL，
helper 會將非零 exit 視為 `graceful_stop` 失敗並觸發交易回復，不會接受或啟用候選版本。
這 90 秒不是完整 historical 日期的排空預算；例如 FactSet 整日 frozen cohort 逐成員交付，最多保留 16 筆
尚未讀取結果的 run，排空可能需要數十分鐘以上。停止 Full controls 不會停止 historical，也不代表
provider owner 已釋放。部署前須另確認 historical／maintenance work 已結算、所有已接受 runs
均為 terminal、provider owner 無 active attempt；不能只看容器 running／健康就重試。
若因 historical 未排空而停止失敗，先確認 transaction aborted、原 container IDs／current 已恢復，
保留原 request、prepared bytes 與 receipts，等待原工作繼續完成。略過 native 驗收不等於授權取消
該 request；取消須另有 Owner 指示。排空後才重跑失敗的 CD jobs，不延長或略過停止檢查。
Backend API 以 `exec uvicorn` 接收停止訊號，dispatcher 使用 init 轉送訊號；raw cleanup
收到 TERM 後完成當前 transaction 並中斷每日等待。禁止用 `docker rm -f` 越過停止或 checkpoint 問題。交易保存原 container ID、image、名稱與 running state；
失敗或 INT／TERM／HUP 依反向順序恢復已接受的統一版 runtime。查詢失敗不代表不存在。

## 現行 rollback 下限

各次變更累積的下限中，目前生效的是下列各項（兩環境均已 accepted）；更早的下限已被取代，
低於這些下限的狀態不再支援，相關相容測試也一併移除：

- Backend：migration `a4c6e8f0b2d5`（[FMP 美股每日 feed 與 equity 執行線](#fmp-美股每日-feed-與-equity-執行線)；
  staging 2026-12-16、production 2026-12-18 起 accepted）。下限 Fetcher bundle v11 主機上 FMP `equity` 執行線的
  consumers 需要這個 revision 建立的 owner 與 dataset 設定，更舊的 Backend 會拒絕它們的 claim。Migration 測試從前一版
  `741a8915182d` 開始，container regression 從此 revision 升級。
- Fetcher：`fetcher-v0.1.71` 與 bundle v11（二十個 consumers，見
  [FMP 美股每日 feed 與 equity 執行線](#fmp-美股每日-feed-與-equity-執行線)；staging 2026-12-16、production
  2026-12-18 起 accepted）。CD 只部署 v11，host preflight 也只接受已安裝 v11 的主機，二十個 consumers 必須齊全，
  manifest 必須帶 v2–v11 的全部 topology markers。主機上只能有這些 consumers：
  Pilot／Shioaji 殘留與統一版以前的 scheduler 一律以 unknown consumer 拒絕，部署不再自動封存或移除它們。
  這個版本已包含 provider-work journal 與 Full checkpoint 分檔（`fetcher-v0.1.51`，見下節）、historical 跟著
  feed 的執行線，且不含舊 historical executor。

下限前進時，同步更新本節、`AGENTS.md`、`backend/tests/migration_database.py` 的 template 與
`infra/tests/test_backend_runtime_container.py` 的升級基線。

## Rollback 程序

Rollback 入口與 promotion 相同，選擇 `mode=rollback` 和該環境已 accepted 的 exact bundle key。
它不重建 images、不修改 immutable acceptance、不刪 governor 或 prepared bodies。Schema migration 不在部署中
downgrade，日常 rollback 仍須通過 DB compatibility；若 migration 不相容，採 forward fix，或在停止狀態下進行已核對的
完整備份復原。完整備份要能對應同一停止時點：RDS snapshot／可還原點、完整 SQLite＋sidecars、governor、current
pointer 與 container inspection，並記錄 checksum；不得在 SQLite writer 還活動時直接複製單一主檔。不能直接讓舊
image 操作新 schema／checkpoint。

Provider-work journal 與 Full checkpoint 分檔後，每個 consumer 只寫自己的 `provider-work-<provider>.sqlite3` 與
`state-<provider>.sqlite3`，更早的版本只讀主機共用檔，看不到分檔後的 manifest、plans、prepared bytes 與
receipts，所以不能退回分檔前的版本（現行下限已包含分檔）。

### Full checkpoint 分檔

六個 Full consumers 原本共用 `<Full 目錄>/state.sqlite3`，分檔後的共用檔已在兩環境以 SQLite backup API 複製、
逐表核對筆數並壓縮，封存於 Fetcher 主機的 `/var/backups/findb-shared-checkpoint/<環境>-<UTC>/`（附
`manifest.json` 與 `SHA256SUMS`），再刪除共用檔與 sidecars。

部署閘門（`require_full_checkpoint`）與 host guard 只接受已安裝 consumer 指令中 `--state-path` 指向的
`<Full 目錄>/state-<provider>.sqlite3` 或 `<Full 目錄>/state-<provider>-<lane>.sqlite3`；新 provider 與新
lane 走一般的 `--initialize-state` bootstrap。

## Pilot profile 退役與 rollback 下限

Pilot execution profile 與 `FULL_MARKET_ENABLED` 已由 Backend migration `a7c3e1f9d2b4_retire_pilot_profile` 與
Fetcher bundle v5（marker `# pilot-retired-v1:`）退役；daily 只剩 Full market。Migration 刪除 Pilot 的 workflow
rows（plans、provider work、controls 等），保留 Pilot 寫入的 ingestion runs、raw payloads 與 canonical rows（runs 的
`delivery_part_id` 為 NULL）；downgrade 直接拒絕，無法還原已刪除的 rows。

- CHECK 要求 `full_market_dataset_state`、`daily_delivery_plan`、`daily_execution_decision`、
  `scheduler_control`、`missing_delivery_alert` 的 `execution_profile = 'full_market'`；`provider_work` 允許
  NULL 或 `full_market`。
- `full_market_environment` 保留為 start、plan 與 HK cutover 共用的環境鎖定列，不改為 advisory lock（列鎖可與
  其他 row 一起在同一 transaction 中觀察與稽核）。`execution_profile` 只剩 `full_market` 但保留：它在多張表的
  PK／unique 與 Source／Fetcher wire 參數中，expand／contract 移除的成本與風險高於收益，且仍是新增 profile 時的擴充點。
- 兩環境 SSM 與 runtime configuration 不含 `FULL_MARKET_ENABLED`，含此鍵的設定會被 loader 拒絕。
- `release_fetcher_provider.sh` 只接受 `FETCHER_CONSUMER_PROFILE=full_market|historical`，其他值為
  `consumer_profile_invalid`。Account allocation 的 `account.consumers` 必須剛好是
  `{full_market, historical, maintenance}`，由 `inspect_full_market_installation.py` 檢查。
- 主機上的 `findb-pilot-*` 容器以 unknown consumer 拒絕，部署腳本不會 stop 或移除它們。

任何 RDS snapshot restore 後，先執行 [緊急停止](full_market.md#緊急停止)，再啟動 Fetcher consumers 或 Owner start。
現行 rollback 下限見[現行 rollback 下限](#現行-rollback-下限)。

## DB、credentials 與 network

Migration 與 application 使用不同 DB role。`reconcile_database_privileges.py` 驗證兩個 URL 指向相同 DB，
application role 不具 superuser／CREATEDB／CREATEROLE，授予 public／raw 所需 DML 與 sequence 權限及 default grants；
不授予 schema CREATE，alembic_version 只允許 SELECT。Migration secret 不得進入常駐 containers。

Deployment credential reconciliation 以 SHA-256 建立 queue-health Admin viewer、lookup Serve、static-cache Serve
固定 identity，輪替保留 audit；preflight check-only transaction rollback，migration／初始化階段才 commit。
Preflight check-only 由**候選版本的 image 在它自己的 migration 之前**執行，DB 仍是上一版的 schema；
reconciliation 只讀寫 `api_key` 在舊 schema 也有的欄位（`_RECONCILED_COLUMNS`），`APIKey` 不以
`RETURNING` 讀回 server default。新增 `api_key` 欄位時只用 server default，且
`test_deployment_credentials_before_migration.py` 會以 head 前一版的 schema 驗證；違反時 staging 會在
check-only 失敗後自動回滾到上一版。
Fetcher Source credential bridge 只跨 unit 傳送 hashes，不授予 instance role 跨 unit讀取 secrets。
每個 active provider 的 Source scopes 必須涵蓋 catalog 中各自的 feeds。統一 runtime 不再需要 Fetcher Serve calendar key。

兩環境的 FinDB 公開入口都只接受 Cloudflare published CIDRs 的 443，沒有公開 80、SSH 或其他 port；Fetcher 主機沒有 ingress。staging 的 origin SG 由 `infra/tofu/staging/network.tf` 管理，主機上不得再掛其他對外 SG。
FinDB RDS 不公開且只接受 FinDB security group；Fetcher 不連 FinDB DB。FactSet consumer 另以 TLS 唯讀連接供應商 MySQL RDS，使用獨立 credentials。公開 Source 經 Cloudflare／nginx 還原可信 IP 後執行 allowlist。
443 的 nginx 還原真實 IP 時信任兩類來源（`cloudflare-real-ip.conf`）：Cloudflare 的 published CIDRs，以及 Docker bridge
的私有位址範圍。後者是因為 nginx container 重新啟動後最先進來的連線可能由 Docker 的 port proxy 轉送，nginx
看到的來源是 bridge gateway 而不是 Cloudflare；Cloudflare 會重複使用這條連線數分鐘，不信任它的話，這段期間經由它的
Source 請求全部被 allowlist 拒絕，部署中的 Fetcher consumer 可能因此啟動失敗。這項信任以上一段的 origin SG 為前提：能連進 443 的只有 Cloudflare，
所以這類連線上的 `CF-Connecting-IP` 仍是 Cloudflare 寫的。放寬 origin SG 前必須先移除這兩個範圍。
nginx 非敏感設定在 `/etc/findb/nginx`，TLS、lookup key 在 `/run/findb-runtime-secrets/nginx`，
systemd 在 Docker 啟動前重建 tmpfs；缺失時 fail closed。Serve API 保持唯讀。

### Fetcher 至 Source 的私網 HTTPS

公開 443 仍是預設與回退路徑。兩環境的 FinDB 與 Fetcher 各自在同一 VPC 的不同可用區。
獨立的 `source_private` 安全群組只放行同環境 Fetcher 主機私有 IPv4 的 `/32` 至 FinDB TCP 8443。
nginx 在 8443 僅代理 `/api/v1/source/`，保留原有的 1 MiB 上限及 universes、provider-work manifest
的 16 MiB 例外。它只用 TCP peer 檢查白名單，不信任 Cloudflare 或 Docker bridge 轉送的來源標頭。
未設定白名單時全部拒絕。Source 照常驗證 `X-API-Key`、provider、dataset scope 與限流。
其他主機通常先被安全群組擋下而逾時，能到 nginx 的未授權來源才會收到 403。
若 nginx 看到 bridge gateway，請檢查 Docker 的來源位址轉送，勿放寬白名單。

1. 先在 staging 依 IaC 流程審核並套用，核對 `tofu -chdir=infra/tofu/staging output private_source`
   與兩台 EC2 的 primary private IPv4。先用原有公開設定部署支援新欄位的兩個 unit，確認回退版本也支援。
2. 將 `SOURCE_FETCHER_PRIVATE_IP`（Fetcher IP）加入 `findb/staging/findb/runtime/configuration`，
   重新部署 FinDB。保留 `SOURCE_ALLOWLIST_CIDRS` 中的 Fetcher EIP。將 `FETCHER_SOURCE_PRIVATE_IP`
   （FinDB IP）加入 `findb/staging/fetcher/runtime/configuration`，保持 `FETCHER_SOURCE_API_URL`
   為 `https://findb-staging.tingfong.com` 並重新部署 Fetcher。IP 欄位只填單一位址，不加 CIDR。
3. 保持 staging controls 停止，在 Fetcher 主機執行下列唯讀比較。使用容器內既有的 FMP key，
   不呼叫 provider、不寫入交付資料，不要在線上以錯誤金鑰製造 401。

```bash
docker exec findb-full-market-equity-fmp python -m findb_fetcher.measure_source
```

工具每秒交替呼叫一次相同的 `GET /api/v1/source/execution-config`，每條路徑重用連線，
暖身 5 次後各量 100 次。記錄平均、p50、p90、p99 及 `p50_saved_ms`。
兩邊須為 staging、FMP 與相同的 schedule digest。首個錯誤立即中止。
零錯誤且 p50 至少省 5 ms 才達到初步門檻，達標仍須另行決定是否切換。

獲准試切後才將 `FETCHER_SOURCE_API_URL` 改為 `https://findb-staging.tingfong.com:8443` 並重新部署
Fetcher。這個設定適用所有 provider 的 daily、盤中、historical 與控制請求。私網部署的
`--check` 會先核對環境與 provider。有每日抓取的供應商讀取 `execution-config`。只做回補的
供應商（如 Twelve Data）讀取 `full-market/authorization` 核對身分與憑證綁定，無須啟動每日抓取。
只啟用 FMP，以相同版本、feed、成員範圍
及相同類型的交付比較兩輪 `delivery_timing`，按 Source 路由加總 total_ms 除以總呼叫次數，
排除 step 計時，另記錄整輪經過時間、成員數、重試及錯誤數。完成即停止。若兩輪工作量不同，
需註明差異，勿把唯讀延遲直接換算成整輪實測。

8443 模式只改 Source 的連線目的 IP，保留原網域的 Host、TLS SNI 與主機名稱驗證，
只信任隨 Fetcher 發布的 [Cloudflare Origin CA 根憑證](https://developers.cloudflare.com/ssl/origin-configuration/origin-ca/)。
更換根憑證時同步更新 `cloudflare_origin_ca.pem` 和測試的 SHA-256 指紋。公開 443、provider 與 R2
維持原本的 DNS 及憑證信任。私網失敗不自動改道。

TAIFEX 回補進度檔以環境、Source 網址及金鑰雜湊辨識身分。僅限同環境指定的 Source 網域，
8443 與公開 443 共用原有的公開網址身分。切換及回退時保留進度檔。若仍出現
`historical checkpoint environment/Source identity differs`，先核對環境、網域與金鑰，勿刪除進度檔。

**回退**時將 URL 還原為同網域的公開 HTTPS（移除 `:8443`）並重新部署 Fetcher，
驗證公開路徑與控制輪詢正常。若需回到未支援新欄位的 bundle，先移除兩個選填 IP 欄位，
避免舊版 runtime secret schema 拒絕載入。EC2 更換 IP 時重新核對 IaC、白名單及兩個設定值。

## 驗證與證據

交付前執行 `pnpm check`、`pnpm test`、`tofu fmt -check -recursive infra/tofu`，兩環境 `tofu validate` 與實際 refresh plan。
部署證據至少保留：release／digest、schema version、設定欄位驗證、IAM subject、備份、drain、migration revision、
SSM command 與終態、apply 健康、immutable acceptance 與 finalize 結果。
需要備份的變更，SQLite 比對以備份建立基準：Full、governor 與每個 historical request 檔案均需存在且完整，
不能只檢查目前存活的檔案。保留原有資料表欄位與完整資料列，包含 prepared bodies、acquisition status／
actual start／login units／connections；quota、pacing 與 cooldown 不得倒退。新建立的 checkpoint
需另核對 profile 身分、實際 mount 與完整性。停止期間不得意外新增 acquisition／work。
DB 另比對 plans、parts、members、first dates、admissions 與 historical requests／items 的既有資料列 fingerprints，
新欄位依 migration 契約單獨驗證。

正式 image 的 container regression 必須實際驗證乾淨安裝、從現行 rollback 下限升級及重跑冪等（見
`docs/operations/testing.md`）。一般 `pnpm test` 未設定 `FINDB_TEST_BACKEND_IMAGE` 時會跳過此 suite，不能視為已完成
container migration 驗證。

Native 資料驗收另列每條 feed 的實際結果與未解問題，見 [backlog](../dev/backlog.md)。

### Staging 驗收用 Admin 帳號

Admin 沒有刪除使用者的 API，帳號列建立後會永久留在使用者清單中。需要以具名使用者實測時
（例如登入、改密碼、session 撤銷），一律重複使用下列 staging 帳號，不要另建新帳號：

| username | user_id | role | 建立 | 首次用途 |
| --- | --- | --- | --- | --- |
| `verify-498-33387c` | `01a1cd13-e2ec-7d18-8b63-1ea6f70d1b15` | viewer | 2026-11-12 | #498 change-password 撤銷驗收 |
| `verify-498-4abfe5` | `01a1cd70-4f44-7181-b88b-6362824258c4` | viewer | 2026-11-12 | #531 security event log 格式驗收 |

- 兩個帳號平時保持停用（`is_active=false`），也不保存密碼；需要兩個獨立使用者時才同時啟用兩個。
- 使用流程，全部以 Owner credential 呼叫 Admin API：
  1. `PATCH /api/v1/admin/users/{user_id}`，body `{"is_active": true}`。
  2. `POST /api/v1/admin/users/{user_id}/reset-password`，body 帶本次隨機產生的密碼。reset 會撤銷該使用者所有
     session，並把 `must_change_password` 設為 true。
  3. 登入後先呼叫 `POST /api/v1/admin/auth/change-password` 改成另一組隨機密碼，解除強制改密碼；改之前
     其他 Admin 路由一律回 403。改密碼同樣會撤銷所有 session，連本次 session 也會失效，必須用新密碼重新登入後才能驗收。
  4. 驗收完成後 `PATCH /api/v1/admin/users/{user_id}`，body `{"is_active": false}`。停用會撤銷所有 session。
- 密碼只在執行驗收的程式記憶體內產生與使用，不得印出、寫入檔案或貼到 issue。
- 每次啟用、reset、改密碼與停用都會寫入 admin audit（`update`、`reset_password`、`change_password`），在 issue 記錄用途與時間即可，不需更新本表。
- 除非要測試告警，驗收時不要送出無效 API key：那會讓 `findb-staging-invalid-credential-events` 告警進入 ALARM（staging 告警不寄通知，但狀態會蓋過真正的問題）。
- 需要 operator 或 owner 權限的驗收，先用同一個 `PATCH` 暫時調整 `role`，結束後改回 viewer 再停用。

## Fetcher 主機記憶體與 OOM

Staging Fetcher 主機為 `t3.small`（1.9 GB，平時可用約 0.9 GB），production 為 `t3.medium`（3.8 GB）。FinLab 取表
會在 worker 載入整張 dataset，staging 只做少量回補，完整 Full market 與完整回補在 production 執行；staging 一次只
啟動一個 provider，啟動後須觀察可用記憶體與 OOM。

- 兩環境 fetcher 主機由 OpenTofu `aws_ssm_association.fetcher_swap` 執行
  `infra/deploy/ensure_swap.sh`，維持單一 4 GiB `/swapfile`（寫入 fstab、`vm.swappiness = 10`），
  可重複執行。須在各環境 `tofu apply` 後才生效。
- 兩環境的 findb 與 fetcher 主機都由 OpenTofu `aws_ssm_association.journald_limit` 執行
  `infra/deploy/ensure_journald_limit.sh`（#754）：寫入 `/etc/systemd/journald.conf.d/90-findb-size.conf`
  （`SystemMaxUse=200M`、`SystemKeepFree=1G`），內容變更時才重啟 `systemd-journald`，每次都以
  `journalctl --vacuum-size=200M` 修剪。Container log 走 Docker json-file，不受影響。可重複執行，須在各環境
  `tofu apply` 後才生效。
- 兩環境的 Fetcher consumers 都不設容器記憶體上限；`release_fetcher_provider.sh` 啟動新 consumer 後
  核對 `HostConfig.Memory` 為 0，帶有上限的容器不會被接受。FinLab SDK 2.3.11 的每日差異更新在 production 量到的
  容器尖峰是 940 MiB（含檔案快取），1 GiB 上限太近。

沒有容器上限時，FinLab 取表超過主機可用記憶體的部分由主機的 swap 吸收。若仍發生 OOM，被 kernel 終止的不一定是
FinLab 的容器，主程序未退出時 Docker 仍保留 `State.OOMKilled=true`；preflight 會以
`runtime_not_eligible` 拒絕部署。確認原因與該 consumer 的 scheduler 已停止後，經授權以 `docker restart <consumer>`
清除標記（不改 image、mounts 或 checkpoint），再重試部署。

## Provider work 切換

`infra/env/deployment.schema.json`、兩環境 deployment examples、Compose 與 Fetcher `.env.example`
均使用 `PROVIDER_WORK_REQUIRED=true`；缺省 true，明確 false 會拒絕啟動／部署。
Backend／Fetcher 的環境解析接受一般 truthy 布林寫法（例如 `True`、`1`、`yes`），
但 deployment manifest／runtime configuration 的正式值維持字面 `true`。
空值不視同缺省，會報布林格式錯誤；明確 false 的訊息則指出協定不得停用。
Source outcome 的 report-only continuation 需要 Backend 與 Fetcher 都使用本版實作；
回退到不認得 continuation 的版本前，須先確認 `source_error_pending` 已補報排空，
不能以清除 SQLite reason、帳號 cooldown 或重設 queue 來處理待回報工作。
沒有舊 acquiring／無 fence acceptance fallback。程式碼變更本身不會同步遠端設定，
實際環境的部署與設定值須另行核對。Backend 與全部 Fetcher consumers 必須一起切換。完整邊界見
[provider work 架構](../architecture/provider_work.md)。

Rollback 仍須保留 provider-work enforcement；不能將新版本設為 false 或回復較舊用量來恢復舊流程。
未釐清原 prepared／receipts 與子程序狀態時停止切換，不能清檔或重新初始化。Production 的現場待辦見
[production native 與回復驗收](../dev/production-foundation-cutover-plan.md)。

新 provider 與新 lane 第一次 claim 時，Backend 自動登記它的 host lock（audit `register_host_lock`），不需要重做
cutover。需要重做 cutover attestation 時（例如環境重建），順序為可重複的安全契約：

1. 停止新 acquisition，先送完所有已保存但尚未 accepted 的 prepared bytes，再讓所有已接受的 normalization
   terminal；running historical item 必須完成或由 operator 取消。保存各 Full／historical SQLite checkpoint、raw bytes、
   prepared bodies、receipts、controls 與 DB scope，不刪除或重新初始化。未送出的 prepared 不得只因
   consumer 已退出就視為完成 drain；須以原 checkpoint 的實際 receipts／terminal 狀態對照。無法釐清外部 child 時停止切換。
2. 保持所有 consumer 停止，containers 帶 `com.findb.provider-work.protocol=v1` label，設定 `APP_ENVIRONMENT` 與
   `PROVIDER_WORK_REQUIRED=true`，但尚不啟動 provider I/O。所有 Full／historical containers 必須 bind 同一 host 的
   `/var/lib/findb-account/{environment}`。對每個 provider 執行 CLI 的 `--initialize-state`，只建立／驗證原 state 與
   shared lock inode，不取得或解除 provider flock，也不代表已排空。不得重建遺失的既有 checkpoint。保留單環境唯一
   Fetcher host 的 trusted deployment inventory。
3. 保存完整 consumer `docker inspect` JSON（不可將含 secrets 的原始內容貼進 audit／chat），以及只包含
   該環境 Fetcher host IDs 的可信 inventory JSON。以 host local 的 `infra/deploy/provider_work_preflight.py`
   驗證單 host、生成 inventory 的全部 consumers、protocol flag／image label、graceful stopped state、同一 writable
   bind mount，並實際嘗試取得每個 provider 與 lane 的 flock。任一 orphan／未知 consumer／不同 inode 都拒絕。

   ```bash
   python3 infra/deploy/provider_work_preflight.py --environment staging \
     --host-id HOST_ID --host-inventory /run/findb/host-ids.json \
     --docker-inspect /run/findb/consumers.json > /run/findb/provider-work-proof.json
   ```

4. Owner 在五分鐘內將上述無 secrets proof 原樣 POST 至 Admin `/api/v1/admin/provider-work/cutover`。
   Backend 在固定 provider lock order 下再次驗證 environment、freshness、所有舊 runs terminal、
   沒有 running historical item／active queue owner；成功後保存具名 Admin audit、inventory SHA256 與
   shared inode identities，才解除 legacy blocker。不是手動確認「已停止」就可跳過檢查。
5. 啟動 consumers。Source 拒絕沒有 fence headers 的 acceptance 與 historical lease claim。從同一共享 inode 取得
   lock 後，先恢復原 owner，再選下一 runnable FIFO。保留 desired state、first dates 與 frozen plan。
   重建後尚未啟動的 containers 狀態是 `created`，不能代替原 workers graceful stop 的證據，也不能直接通過
   installed-host guard。不得修改 Docker State、換 entrypoint 假造退出、跳過 guard，或啟動 false consumers。
6. 驗證同 provider daily → historical → daily 的完整 canonical proof、不同 provider 並行、heartbeat-loss
   恢復原 owner、cancel／prepared drain，以及 Dashboard queue projection，才宣告該環境完成 cutover。

Rollback 也必須先停止 acquisition、證明 child reaped 並 drain accepted runs。不能在新 owner／prepared work
尚未排空時啟動舊 image，不能因 TTL 到期直接清 slot；expand tables／evidence 不 downgrade。

## Shioaji 退役的 rollback 下限

Shioaji 已退出 Source scope 與 execution catalog（Backend migration `d8e3f0b5a2c4`、Fetcher bundle v3 marker
`# shioaji-retired-v1:`）。主機上任何 Shioaji 容器（包含 `-previous` 等殘留）都以 unknown consumer 拒絕，部署
腳本不會停止、改名或刪除它們。現行狀態：

- Registry `allowed_sources` 與 delivery expectation 不含 Shioaji；沒有其他來源的 dataset 關閉
  schedule／missing-delivery。其他來源、`source_precedence`、first dates 與 frozen config 保留。
- Shioaji Source credentials 全部撤銷，保留原 hash、scope、歷史使用與輪替紀錄；create／rotate／credential
  reconciliation 都不供應 Shioaji。
- Shioaji controls 為 retired，保留 scheduler-dataset 關聯。Shioaji repair 與休市結清 API 已移除，表保留。
- 兩條 TW minute registry 仍 `is_active=true`，`market_minute.v1`、normalizer、canonical／Admin／Serve／archive
  查詢保留；seed 不會把 operator override 中的 Shioaji expected sources 加回去。既有 canonical、raw（依原 TTL）、
  plans、work、receipts 與 `calendar_closed` work 的 queued attempts 原樣保留。

Downgrade 不會復活 credentials、scope 或 controls；不可 replay 舊 Backend／Fetcher 重新抓取，修復採 forward fix。
替代分 K provider 需另建 scope、credentials 與 universe，舊 receipts／frozen plans 不可移作新 provider 成功證據。

### AWS 資產與憑證收尾

兩環境 Shioaji Source／provider secret metadata、ECR 標為 `RuntimeStatus=retired`，不在 instance secret-read／decrypt
scope 與 publisher／runtime image scope 內；保留 `prevent_destroy`、`force_delete=false` 及原有 recovery window。
Shioaji CloudWatch alarm 原位停用通知並標記 retired；collector 不含 Shioaji active feeds／mount expectations。
Runtime configuration 不含 `SHIOAJI_SIMULATION`、`SHIOAJI_SKIP_NON_TRADING_DAYS`。券商端 key 撤銷依 Owner 確認；
版本與保留性證據見 [production 基準](production.md#shioaji-backend-退役部署基準)。

既有 EC2 user-data 保留原值，避免僅因移除空 cache 建目錄指令而觸發主機停止／啟動。
受保護 secret／ECR metadata、停用的 alarm metadata、checkpoint／cache／備份仍屬保留資產；實體清除需先完成資料與
接受紀錄保存、引用盤點及獨立 plan，標準 CI plan 維持零刪除，不能使用 `force_delete` 或全域移除保護來完成退役。
例行 `apply_cutover` 的 host proof 只接受 active providers，但仍檢查舊 Shioaji owner／run／
historical 未結證據；不重新 attestation、不改寫保留的 work graph。

## 部署前排程檢查

排程與期限以 catalog 為準，DB 的 scheduler 與 dataset 排程由 migration 以內嵌固定值更新（不 import live catalog）。
每個改排程的 migration 鎖定並驗證全部目標 rows 後才更新，未知差異中止 transaction；只改 schedule／bounded deadline
與 controls 的時間／時區，保留 enabled、action、threshold、notes、desired／observed state、revision、
first dates、既有 plan／work／receipts，retired rows 不動。既有 frozen deadline 是監控權威，不遷移或重建；
新 plan 使用 catalog。FMP control 的顯示時鐘與 slot 隨同一交易日期最早的 feed，這次改為香港 20:00、
`asia_pacific_markets_window`。各 feed 沿用自己的 slot。

最新一個改排程的 migration 同時是部署前的 schedule inspection，目前是 `7062738ebc37`（FMP 美股分割與股息紐約 08:00，
#606；其餘沿用 `567a2df20b6e` 的規則：四個台股三大法人 feed 台北 22:00，TWSE、TPEx control 為指數的 18:15，#948；
FMP 美股日線紐約 17:30，#932；兩檔台股指數台北 18:15，#928）。
`us_equity_eod` 與 Twelve Data control 不再由 catalog 排程，檢查仍接受它們切換前的時間。部署時 Schema-v4
coordinator 在 candidate one-shot migration block 以既有 migration credential wrapper 執行
`python /app/scripts/preflight_catalog_schedule.py`（唯讀 transaction，逐列分類為 `known_old_default`、
`already_compliant` 或 `unknown_difference`），成功後按 revision 判斷是否執行 Alembic，再做 exact revision check、privilege／credential／registry
reconciliation；exit 1 表示未知差異，須先查明，不直接覆寫，也不輸出 secrets 或 operator notes。
Activation／replay 只核對 exact revision，不重跑 migration 或 provisioning。Migration 後回退到舊 Backend image 前，
必須先 downgrade 到該 image 的 revision，否則舊 inspection 會把新值判為 `unknown_difference` 而中止部署。

## Backend 與 Fetcher 的 feed 目錄版本落差

Backend 與 Fetcher 分開部署，替既有 provider 新增或移除 feed 時，兩邊的 catalog 會有一段時間不同。
Fetcher 容忍兩個方向的落差，只執行兩邊都有的 feed：

- **Backend 較新**（多了 Fetcher 還沒安裝的 feed）：execution-config 裡不認得的 feed 直接略過，不檢查它的欄位
  （新版可能多了欄位）；control 綁定的 dataset 多出來也接受。
- **Backend 較舊**（Fetcher 已安裝、Backend 還沒發布的 feed）：那條 feed 不規劃，其他照常。
- 仍然拒絕：digest 不符、重複的 feed、別的 provider 的 feed、已安裝 feed 的欄位或契約不符，以及
  execution-config 或 control 與本 image 完全沒有交集。
- 已知限制：Backend 為 Fetcher 不認得的 dataset 建立工作（例如手動更新名單）時，Fetcher 會把它當成已退役的
  feed 結算為 `RETIRED_FEED_MANUAL_REVIEW`。落差期間不要對新 dataset 做手動操作。

替既有 provider 加 feed 時，部署前停止該 provider 的 control（Fetcher 部署需要 control 停止）；兩個 unit 都部署後，
新 dataset 先更新名單、發布第一份 baseline，把首日設成單一日期，再由 Owner start（control 已在執行時，新 dataset
隨下一輪排程規劃）。

## HKEX provider 加入

HKEX provider `hkex`（feed `hk_equity_official_eod`，契約 `exchange_daily_quote.v1`，香港時間 21:05）與 TAIFEX 相同：
公開報表、沒有 provider credential、使用 Twelve Data image、獨立 Source key
（`findb/<environment>/fetcher/api/source/hkex` 的 `FETCHER_HKEX_SOURCE_CLIENT_KEY`，credential `fetcher-hkex`），historical
目錄 `/var/lib/findb-hkex-fetcher/historical`。

新增 provider 的部署順序（FMP、TWSE 與 TPEx 照此執行）：Fetcher consumer 啟動就以 Source key 呼叫 Source，未登記的
key 回 401（不屬於暫時性錯誤），consumer 會結束、部署失敗。Backend 必須先認得新 provider 才能登記 hash，所以：

1. 合併並暫停 Fetcher 部署。
2. 從 main 以 `tofu apply -target` 建立 Source key（與 provider key，如有）的 secret metadata 與 instance role 的讀取
   權限（saved plan 必須在 commit 進入 main 後建立），再寫入值。首次填值前先核對 `AWSCURRENT`；已有版本時不得以
   初始化流程覆寫。
3. FinDB 部署完成後，以 `reconcile_fetcher_credentials.py` 登記 Source key 的 hash 與範圍。Operator 只把 Source key 的
   SHA-256 傳到 FinDB application role；註冊在同一 transaction 中鎖定並重驗身分衝突、限定 scope、寫入 audit，遇到
   衝突或意外輪替即回滾。
4. 繼續 Fetcher 部署；新 provider 的 host lock 在第一次 claim 時由 Backend 自動登記（規則見
   [provider work 架構](../architecture/provider_work.md)），不需要重做 provider-work cutover。完成後再完整
   `tofu apply`，建立新 consumers 的告警（由 inventory 產生，apply 前沒有告警）。
5. 上線後 control 仍為 stopped：先 universe refresh 發布第一份 baseline，把首日設成單一日期，再由 Owner start。

Production 的 FinDB 與 Fetcher CD 都是手動觸發，依同樣順序執行。新增 provider 的 Fetcher bundle 要讓 host preflight
與 runtime recovery 容許已安裝前一版的主機整組缺少新 provider 的 consumers（部分存在則拒絕），兩環境都裝上新版後
再推進下限。

## FMP provider 加入

FMP provider `fmp` 提供市場指數 feed（`hk_index_eod`、`us_index_eod`、`us_dollar_index_eod`，契約 `market_eod.v2`、
`asset_class` 為 `index`、必須有已發布的交易所日曆）與美股日線 `us_equity_fmp_eod`（原本只走回補，#932 起每日抓取，
見 [FMP 美股每日 feed 與 equity 執行線](#fmp-美股每日-feed-與-equity-執行線)）。使用 Twelve Data image，historical
目錄 `/var/lib/findb-fmp-fetcher/historical`。與 HKEX 不同，FMP 需要 provider credential：

- Source key：`findb/<environment>/fetcher/api/source/fmp` 的 `FETCHER_FMP_SOURCE_CLIENT_KEY`（credential `fetcher-fmp`）。
- Provider key：`findb/<environment>/fetcher/provider/fmp` 的 `FMP_API_KEY`（兩環境共用同一個 FMP 帳號）。

Serve 同一個「契約＋市場＋資產類別」可以有多個 active dataset（例如 `us_index_eod` 與 `us_dollar_index_eod`），查詢依
市場與資產類別讀取；`/datasets` 在同一範圍有多個 dataset 時，以各 dataset 自己寫入的 canonical 列計算涵蓋範圍。

## HSIL 恒指參考資料 feed

Migration `21e8f89c680b` 新增兩個 dataset，由既有的 HKEX runtime 讀取恒生指數公司（HSIL）的文件：
`hk_index_constituents`（契約 `index_constituents.v1`，成員 `HSI`、`HSCI`，各為當日的成分股表現報告）與
`hk_index_changes`（契約 `index_constituent_changes.v1`，成員是 18 個指數代碼，各為變動 xlsx 的一個 sheet）。
兩條 feed 都是香港 21:05 抓當天（期限隔日 09:05），historical 為 `unsupported`；過去日期由本機歸檔匯入。
來源、解析與重建規則、歸檔匯入見 [Full market 的 HSIL 恒指參考資料](full_market.md#hsil-恒指參考資料)。

- **Backend**：兩個 dataset 綁定既有的 `full_market_hkex_v1`（control 時鐘仍是 21:05）；`fetcher-hkex` 的 Source
  credential 範圍正好是 `hk_equity_official_eod` 時擴為三個 dataset，其他範圍保留不動。這個 revision 是目前的部署前
  schedule inspection（見[部署前排程檢查](#部署前排程檢查)）。Dataset 已有使用紀錄時拒絕
  downgrade；downgrade 會把 credential 範圍改回一個 dataset。與所有 migration 相同，回退到舊 Backend image 前
  必須先 downgrade 到 `54a916bdb18f`。
- **Serve**：兩個 dataset 的宣告必須是 HK、`index`、`daily`、只有 `hkex`、契約版本 1，否則和其他錯誤宣告一樣回
  `SERVE_CONFIGURATION_INVALID`；它們不屬於 EOD 的讀取範圍，查詢端點另行提供。
- **Fetcher**：沒有新的 consumer 或 secret；需要含 HSIL 解析器（pdfminer.six）的 image。
- **部署順序**：替既有 provider 加 feed，見[Backend 與 Fetcher 的 feed 目錄版本落差](#backend-與-fetcher-的-feed-目錄版本落差)；
  第一份 baseline 為固定成員，證據是兩個系列的報告清單。

## ingestion_run 的未完成 run 索引

Migration `6c4672ffadf3` 只新增部分索引 `idx_run_active`（`ingestion_run.run_id`，條件
`status NOT IN ('completed', 'completed_with_errors', 'failed', 'cancelled')`）。下面三處都要判斷工作是否還有未完成的
run，而 `NOT IN` 用不到 `idx_run_status`，所以會整表掃描：Fetcher 的 provider work claim、Admin provider-work
projection，以及 cutover 檢查。2026-11-28 production 約 66 萬列、883 MB，lane 有 daily 工作排隊或 cooldown 時，
每次 claim 約 0.5 秒（#791）。索引只包含仍在 queued／processing 的少數 run。查詢端以 `run_in_flight()` 把終態
寫成常數，planner 才能對上索引條件；`TERMINAL_RUNS` 與索引條件必須同步修改。`status` 本來就在索引內，
完成 run 的更新本來就不是 HOT，寫入成本不變。沿用停止 writers 後執行 migration 的部署程序即可。Downgrade
只移除索引、不改資料；與所有 migration 相同，回退到舊 Backend image 前必須先 downgrade 到 `21e8f89c680b`。

## 監控 publisher 的計數索引

Migration `b3d9f1a7c2e4` 只新增兩個部分索引：
- `idx_run_empty_snapshot`：`ingestion_run` 的 `COALESCE(completed_at, started_at)`，條件
  `is_rerun IS false AND total_records = 0`。
- `idx_dq_error_created`：`dq_issue.created_at`，條件 `severity = 'error'`。

監控 publisher 每 5 分鐘計算 active feed 最近 10 分鐘的空快照與 DQ error。沒有索引時，空快照每次都要平行掃描
全部 run（2026-12-01 production 約 130 萬列、2 GB），是 daily 以外最大的 DB 負載之一（#725）。兩個索引都只
包含要計數的少數列，條件與查詢相同。完成 run 時本來就會更新有索引的 `status`，寫入成本不變。沿用停止 writers
後執行 migration 的部署程序即可。Downgrade 只移除索引、不改資料；回退到舊 Backend image 前必須先 downgrade 到
`6c4672ffadf3`。

## normalization outbox 的工作索引

Migration `c4e8a2d6f1b3` 只新增索引 `idx_normalization_outbox_job_delivery`（`normalization_outbox` 的
`job_id, delivery_id`）。Dispatcher 啟動時與每 `OUTBOX_RECONCILE_SECONDS` 執行一次 `reconcile_stale_jobs`，要讀每筆
排隊工作在這次 delivery 的最後發布時間；原本 `job_id` 只有涵蓋 pending／publishing 的部分唯一索引，所以每筆排隊
工作都整表掃描一次 outbox。2026-12-09 production 約 248 萬列、每次約 0.45 秒，一次進來 1,248 筆工作時，一輪修復
超過 10 分鐘，期間 dispatcher 完全不發布（#894）。Outbox 列建立後只更新 `status`、`published_at` 與 claim 欄位，
都不在這個索引內，寫入成本不變。沿用停止 writers 後執行 migration 的部署程序即可。Downgrade 只移除索引、不改資料；
回退到舊 Backend image 前必須先 downgrade 到 `ff42ba86adc0`。

## provider work 交付表的 autovacuum 門檻

Migration `f2b4d6a8c0e1` 只改 `provider_work_prepared` 與 `provider_work_receipt` 的 autovacuum 設定：變動或新增
1,000 列就清理一次，不再依資料表比例（預設為更新 10%、新增 20%）。供應商工作佇列（`GET /admin/provider-work`）
對每筆未結束的工作檢查「是否有已準備但還沒有 receipt 的交付」；交付都已送出時，要走完該工作在兩張表索引上的
每一列才能確定沒有。這是 index-only scan，只有資料頁標記為 all-visible 時才不必回表，而這個標記只有 VACUUM 會
設定。兩張表都不刪列，prepared 的每一列在交付確認時還會更新一次，新版本填進舊頁面的空位，所以舊頁面也會失去
標記。

2026-12-10 staging 兩張表各約 28.9 萬列，81 筆未結束工作共約 4.5 萬列 prepared；prepared 有 59% 的頁面沒有標記，
過半的列要從磁碟回表，佇列查詢 15～17 秒，Dashboard 在 10 秒上限顯示「FinDB API request timed out」。

設定只影響 autovacuum 何時啟動，不重寫資料，`ALTER TABLE` 只短暫鎖表，沿用停止 writers 後執行 migration 的部署
程序即可。資料表擁有者是 migration 帳號，應用程式帳號執行 `VACUUM` 會被略過（只有警告、不會失敗），所以不能靠
手動清理代替。部署後可用 `pg_stat_user_tables` 的 `last_autovacuum` 與 `pg_class.relallvisible` 確認清理已執行。
Downgrade 只把兩張表恢復成預設門檻；回退到舊 Backend image 前必須先 downgrade 到 `e3a5c7d9f1b4`。

## 期貨到期日欄位退役

FinDB 不記錄期貨的到期日與最後結算日（Owner 2026-12-02 決定，#733）。`futures_contract.expiry_date` 從來沒有
寫入過，分兩版移除：先讓 ORM 不再映射欄位與 `idx_futures_expiry`、Serve 不再回傳 `expiry_date`（#836，沒有
migration），再由 migration `7f2aee5ed129` 刪除欄位與索引。Downgrade 以空值加回可為空的欄位與索引。

舊版 ORM 讀 `futures_contract` 時會 SELECT 這個欄位，所以 Backend 回退到 #836 以前的 image 前，必須先 downgrade 到
`e8a4c2f6b1d9`；否則回退後的舊版查期貨合約都會失敗。之後刪除 ORM 欄位時沿用同樣的兩版順序，不得跳過第一版。

## FMP 美股互補 dataset

Migration `17f1a045f163` 新增 dataset `us_equity_fmp_eod`（#852），當時只走回補：不綁 scheduler，也沒有每日排程。
FMP 的 Source credential 只在範圍恰為三條指數 dataset 時放寬；部署的 credential 對帳也會依 catalog 補上。
#932 起它是美股的每日 feed，見下一節。

- **版本依賴**：Fetcher `fetcher-v0.1.65` 起含 `eod-bulk` adapter 與新的 descriptor，舊版 Fetcher 不認得這個 dataset
  的抓取方式。FinDB 至少要 `findb-v0.1.72`（#858）：之前的版本拒絕引用 `.csv.gz` raw 的完成證據，FMP 檔案有缺漏的
  日期會失敗。
- **Downgrade**：dataset 已有 run、provider work 或回補 request 時拒絕。
- **Rollback**：回退到舊 Backend image 前必須先 downgrade 到 `7f2aee5ed129`；已使用後只能往前修。

## FMP 美股每日 feed 與 equity 執行線

美股個股日線改由 FMP 每日抓取、Twelve Data 只補缺（#932，規則見
[Full market 操作指南](full_market.md#美股日線fmp-為主twelve-data-補缺)）。Catalog 把 `us_equity_fmp_eod` 改為每日抓取
（紐約 17:30、期限當日 23:30、必須有已發布的 US 日曆）並放到 FMP 的 `equity` 執行線；`us_equity_eod`
（Twelve Data）改為 `acquisition=false`、沒有排程，只保留回補。Inventory 多兩個 consumers
（`findb-full-market-equity-fmp`、`findb-historical-equity-fmp`），共二十個。

- **Migration `a4c6e8f0b2d5`**（同時是新的 schedule inspection）只動 `us_equity_fmp_eod`：
  - 它在 FMP `default` 執行線的 provider work（任何狀態）改到 `equity`。有 work 是 `running`／`recovery_blocked`、
    FMP default owner 正持有這些 work，或未完成的 work 已經跑過一輪（進度在 default consumer 的本機狀態，
    `equity` 的 consumer 讀不到）時，在任何變更前拒絕。
  - 設定補上 Full 宣告（未啟用、`calendar_market=US`），排程由 `17f1a045f163` 安裝的台北 17:00 改為紐約 17:30；
    排程被人工改過時以 unknown difference 拒絕。
  - 綁定到 `full_market_fmp_v1`。FMP control 的時鐘仍是最早的 feed（香港 20:00）。
  - `us_equity_eod`、`full_market_twelve_data_v1` 與既有的 plan、告警都不動；空資料庫由 seed 建立這個 control。
- **Downgrade**：`us_equity_fmp_eod` 已有每日的 plan、decision、admission 或 dataset state，或 FMP `equity` owner 已被
  使用（generation 大於 0 或持有 attempt）時拒絕；否則還原三項變更並刪除未使用的 owner。回退到舊 Backend image 前
  必須先 downgrade 到 `741a8915182d`；每日抓取開始後只能往前修。
- **Fetcher bundle v11**（marker `# fmp-equity-lane-v1:`）：安裝二十個 consumers，是現行的
  [rollback 下限](#現行-rollback-下限)。
  新執行線的 checkpoint（`state-fmp-equity.sqlite3`）與 host lock 由 `release_fetcher_provider.sh` 的
  `--initialize-state` 建立；第一次 claim 時 Backend 自動登記 host lock（audit `register_host_lock`）。
- **部署順序**（選在美股當天的補缺已經結束、下一次排程之前；冬令大約是台北 18:30 到隔天 05:00 之間）：
  1. 確認切換前最後一個交易日的 Twelve Data plan 已經由 FMP 補過缺（切換後不再自動排入這個方向的補缺），
     且沒有執行中或排隊中的 `us_equity_fmp_eod` 回補（migration 會拒絕已經開始的）。
  2. Owner 停止所有 controls。舊版 consumer 在 control 停止時不重讀設定；Backend 較新的期間若舊的 Twelve Data
     每日 consumer 重啟，它拿不到 execution-config（Twelve Data 已沒有每日範圍）而反覆重啟，所以兩個 unit 要接著部署。
  3. 部署 FinDB，完成後立刻部署 Fetcher。順序不能反過來：新的 `equity` consumers 向舊 Backend claim 會被拒絕。
  4. Fetcher 部署完成後完整 `tofu apply`：兩個新 container 的告警由 inventory 產生。
  5. Owner 手動更新 `us_equity_fmp_eod` 名單並發布第一份 baseline（第一份名單不會自動發布），把首日設成單一日期，
     再啟動 FMP control；control 原本在執行時要先停止再啟動，新 dataset 才會納入凍結範圍。其他 controls 照原本的
     方式啟動。
  6. `full_market_twelve_data_v1` 維持停止：它沒有每日資料集，啟動會被 `full_market_scope_invalid` 擋下。
     Twelve Data 的補缺是回補，不需要這個 control 在執行。
- **切換後的第一個交易日**要核對：17:30 的 daily 只下載一次檔案、檔案裡沒有的成員回報為受阻且沒有逐成員重試，工作以 `partial` 結算；收盤後 4 小時的
  `same-day-overwrite` 回補在時間到才開始，並更新已寫入的值；台北次日 18:00 的 `complement:us_equity_eod:<日期>` 只請求
  沒有列且無有效證據的成員。待補缺期間沒有缺漏告警，結算後仍有缺口才告警。
- **退回 Twelve Data 每日抓取**：以新的 PR 把 catalog 的兩條 feed 與 `OVERWRITE_FEEDS` 改回去（Twelve Data 的每日
  程式在另一個 PR 移除之前都還在），照同樣的順序部署。`equity` 執行線與 bundle v11 保留。

## 盤中整月大量回補

整月大量回補（#731）由 catalog 開放：四條盤中 feed 的 `accepted_versions` 是 `[1, 2]`（current 仍是 v1）。

- **以 catalog 為準**：部署在 migration 之後執行 `provision_registry.py`，依 seed（也就是 catalog）還原 registry 的
  契約宣告，只保留 operator 的 delivery policy。所以 dataset 接受哪些版本由 catalog 決定；Migration
  `ff42ba86adc0`（#864）做了同樣的改動，但會被這一步蓋回 catalog 的值。
- **版本依賴**：#864 起（`fetcher-v0.1.66`），Fetcher 驗證 execution-config 時只比對 schema 與 current 版本，不比對
  `accepted_versions`；更舊的 Fetcher 遇到不同的 `accepted_versions` 會拒絕整份 FinLab 設定，也不會跑月份 item（把月份
  item 當成單日處理，交付會被 Source 拒絕）。所以部署順序是 Fetcher 先、FinDB 後；Fetcher 若回退到 `fetcher-v0.1.66`
  以前，FinLab consumers 會拒絕 catalog 為 `[1, 2]` 的 Backend 設定。
- **Downgrade**：migration 只把四條 dataset 的宣告改回 `[1]`，同一個 image 下次部署又會依 catalog 改成 `[1, 2]`；
  要停用月份回補，得部署 catalog 為 `[1]` 的版本，部署前先取消進行中的月份回補。
- **Rollback**：#861 以前的 Backend image 會把宣告 v2 的盤中 dataset 視為無效（Serve 的盤中範圍失敗）。回退到那些
  image 時，要先 downgrade 到 `17f1a045f163`；舊 image 部署時的 `provision_registry.py` 會把宣告還原成 `[1]`。
- **共用帳號**：月份回補依帳號用量保留 1,000 MB，兩個環境讀的是同一個用量；兩邊同時跑月份回補時，合計仍受同一個
  上限。

## 歷史回補項目的 `skipped_no_members`

Migration `e8a4c2f6b1d9` 只放寬 `historical_backfill_item.status` 的檢查，加入 `skipped_no_members`（#731）。
盤中回補的每個日期只抓缺口或指定代號；沒有成員可抓的日期在建立 request 時就以這個狀態結束，不排入
provider work，與休市日的 `skipped_calendar` 相同。不改既有資料，沿用停止 writers 後執行 migration 的部署
程序即可。

- **Downgrade**：有項目是 `skipped_no_members` 時拒絕。
- **Rollback**：回退到舊 Backend image 前必須先 downgrade 到 `b3d9f1a7c2e4`。

## 盤中執行線的回補 consumer

FinLab 盤中回補跟著 feed 排在 `intraday` 執行線（#731），所以 inventory 是每條 lane 一個 Full 與一個
historical consumer，第十八個 consumer 是 `findb-historical-intraday-finlab`
（`findb-fetch-historical-backfill --provider finlab --lane intraday`）。它與 `findb-full-market-intraday-finlab`
共用 intraday 的 host lock 與 work journal（一次只有一個在跑），與 `findb-historical-finlab` 共用 historical
目錄、SDK cache 與 Source key。沒有 migration。

- **Fetcher bundle v10**（marker `# historical-lanes-v1:`）：十八個 consumers；已低於
  [rollback 下限](#現行-rollback-下限) v11。
- **依賴**：image 須含 historical CLI 的 `--lane`；Backend 要有 historical 跟著 lane 的 claim，否則這個 consumer 只會閒置。
- **盤中回補的 catalog 開關**（四條盤中 feed 為 `historical: executable`）：沒有 migration，Backend 的 metadata 與
  Fetcher 的 descriptors 都由 catalog 重產，改動時兩個 unit 都要部署，順序是**先 Fetcher、後 FinDB**：
  - Fetcher 較新時，Backend 仍視盤中回補為不支援，不會建立 request，沒有影響。
  - FinDB 較新時，Owner 可以建立盤中回補，但舊 image 的 descriptors 沒有盤中 historical，回補 consumer 拿到
    日期會以 `PROVIDER_ACQUISITION_FAILED` 結束該日期，連帶停止整筆 request。兩個 unit 都部署完成前不要建立
    盤中回補。
  - Daily 不受影響：execution-config 不含 historical capability。
- **部署前**：Owner 停止所有 controls；確認 FinLab 兩條 lane 都沒有執行中的 work，包含 historical（停止 controls
  不會停止 historical）。intraday lane 的 host lock 已登記，不需要重做 provider-work cutover。
- **SSM 大小**：preflight 命令內嵌 gzip 後的 host guard 與 validator，測試要求整個命令小於 24 KiB；2026-12-08
  實測 23,965 bytes（約 600 bytes 餘裕），改 host guard 或 validator 時要一併確認。

## TWSE 與 TPEx provider 加入

Provider `twse` 與 `tpex`（#647）各一條台股指數日線：`tw_twse_index_eod`（`^TWII`
加權指數）與 `tw_tpex_index_eod`（`^TWOII` 櫃買指數），契約 `market_eod.v2`、`asset_class` 為 `index`、
台北 18:15 抓當天（期限隔日 06:15；`e28706e77614` 安裝時是 14:15，`b7d9e1f3a5c8` 改到 18:15）、必須有已發布的 TW 日曆、回補窗口 10200 天（`historical_lookback_days`，#754）。
與 HKEX 相同：公開資料、沒有 provider credential、使用 Twelve Data image，各自一把 Source key：

- `findb/<environment>/fetcher/api/source/twse` 的 `FETCHER_TWSE_SOURCE_CLIENT_KEY`（credential `fetcher-twse`）。
- `findb/<environment>/fetcher/api/source/tpex` 的 `FETCHER_TPEX_SOURCE_CLIENT_KEY`（credential `fetcher-tpex`）。

Historical 目錄是 `/var/lib/findb-twse-fetcher/historical` 與 `/var/lib/findb-tpex-fetcher/historical`。
平台速率：TWSE 每分鐘 10 次（實測連續請求間隔 2 秒會被擋約 3.5 分鐘），TPEx 每分鐘 30 次。

- **Backend migration `e28706e77614`** 建立兩個 dataset、兩個 stopped control（`full_market_twse_v1`、
  `full_market_tpex_v1`，台北 14:15，`taiwan_market_window`）與各自的 scheduler 範圍。它已低於現行 Backend
  [rollback 下限](#現行-rollback-下限) `a4c6e8f0b2d5`。
- **部署順序**與 HKEX 相同（未登記的 Source key 回 401，新 consumer 會結束、部署失敗），登記的 hash 是 `fetcher-twse`
  範圍 `tw_twse_index_eod`、`fetcher-tpex` 範圍 `tw_tpex_index_eod`；兩個 provider 的 host lock 在第一次 claim 時自動登記。
- 第一份 baseline 各一檔固定成員，證據是交易所當月的指數回應；Owner start 之後才建立回補。

## TWSE 與 TPEx 三大法人 feeds

Migration `54a916bdb18f` 新增四個 dataset，每個交易所的每張表各一個，每天一個固定成員（板別 `TWSE`／`TPEX`），
一次請求取整張表：

| Dataset | 契約 | 排程（台北，當天） | 期限 |
| --- | --- | --- | --- |
| `tw_twse_institutional_summary`（BFI82U） | `institutional_flow_summary.v1` | 22:00 | 隔日 04:00 |
| `tw_twse_institutional_stock`（T86，含權證） | `institutional_flow_stock.v1` | 22:00 | 隔日 04:00 |
| `tw_tpex_institutional_summary` | `institutional_flow_summary.v1` | 22:00 | 隔日 04:00 |
| `tw_tpex_institutional_stock` | `institutional_flow_stock.v1` | 22:00 | 隔日 04:00 |

- 安裝時依 11-25～27 的發布觀測排在 TWSE 彙總 15:30、個股 16:45、TPEx 17:30；交易所在這些時間之後還會修正
  投信數字，`567a2df20b6e` 先把四個都改到 22:00（#948）。
- 四個 dataset 綁到既有的 stopped control `full_market_twse_v1`、`full_market_tpex_v1`，control 時鐘是
  最早的 feed：安裝時是指數的 14:15；`b7d9e1f3a5c8` 把指數移到 18:15 後是 TWSE 15:30、TPEx 17:30；
  `567a2df20b6e` 之後兩個都是指數的 18:15。
- `fetcher-twse`／`fetcher-tpex` 的 Source credential 範圍只在正好是該交易所的指數 dataset 時擴為三個 dataset；
  其他範圍（例如人工改過的）保留不動。
- 已有使用紀錄時拒絕 downgrade；與所有 migration 相同，回退到舊 Backend image 前必須先 downgrade 到 `e28706e77614`。
- 沒有新 provider：bundle 版號、secrets 與 consumers 都不變。部署時兩個 control 必須是 stopped
  （Fetcher 部署前檢查）；FinDB 先、Fetcher 後，落差期間舊 Fetcher 會略過還沒安裝的 feed。
- Native feed evidence 不抽樣這兩個契約（它們寫入自己的發布表，不是 EOD canonical）。

## FinLab 每日面板表 feeds

Migration `e3a5c7d9f1b4` 新增兩個 dataset，由既有的 FinLab runtime 抓取（抓取、儲存與月底合併見
[每日面板表](../architecture/panel_tables.md)，契約見 [panel_table.v1](../architecture/ingress_contracts.md#panel_tablev1)，
查詢見 [API 使用說明](../api/api_usage_guide.md#每日面板表)，尚未加入的表見[設計文件](../dev/finlab-daily-batch2.md)）：

| Dataset | 契約 | 排程（台北，當天） | 期限 |
| --- | --- | --- | --- |
| `tw_market_panel_early` | `panel_table.v1` | 20:00 | 隔日 02:00 |
| `tw_market_panel_late` | `panel_table.v1` | 22:00 | 隔日 04:00 |

- 成員是欄位字典（`backend/configs/panel_dictionary.v1.json`）指派給該 dataset 的表，一個 request 交付一張表最近
  幾個資料日。FinLab 還沒發布到當天的表不下載、不計配額，留給 no-data 重試輪（每輪結算後依序等待 30、60、60、
  120 分鐘，最後一輪在期限前 30 分鐘；見 [成員診斷狀態](full_market.md#成員診斷狀態)），其他表照常交付。兩條 feed 在 `default` 執行線，historical 為 `unsupported`。
- 兩個 dataset 綁定既有的 `full_market_finlab_v1`（control 時鐘仍是最早的 feed，19:30）。這個 revision 也負責
  [部署前排程檢查](#部署前排程檢查)。
- 升版只擴充部署管理的 FinLab Source 金鑰。名稱須為 `fetcher-finlab`、`owner=deployment`、未撤銷、無到期日，
  且授權範圍恰為原本六個 dataset。部署後確認該金鑰已涵蓋八個 dataset，必要時執行 Fetcher 憑證對帳。
- 回退到上一版 Backend image 前須先 downgrade 到 `d1f3a5c7e9b2`。任一面板 dataset 已有使用紀錄
  （含 `panel_partition`）就會阻擋回退。回退會從所有尚未撤銷的 Source 金鑰移除兩項面板授權，
  保留其餘授權。若範圍因此清空，該金鑰會一併撤銷。
- **Fetcher**：沒有新的 consumer、secret 或 bundle 版號；需要含面板抓取（#908）的 image。FinLab 的公開發布索引
  （`r2.finlab.finance`）不帶 token、不計配額；差異檔的下載與日 K 共用同一個帳號配額。
- **儲存**：資料列物件與 FinLab 的原始差異檔在 Raw R2，canonical 是 Canonical R2 的日檔（月份結束後由 Worker
  合併成月檔，不需要另外的設定或 migration），索引在 `panel_partition`；
  兩個 bucket 沿用盤中資料的設定，不需要新的 bucket 或金鑰。Raw R2 的物件由 raw bucket 既有的 90 天 lifecycle 刪除
  （見[Raw retention](data_maintenance.md#raw-retention)）。2A 的 39 張表全部上線後每個交易日約 200 MB，其中
  `broker_transactions` 沒有差異檔、每天整張下載約 67 MB；90 天約 60 個交易日，穩定後約 12 GB。
- **部署順序**：替既有 provider 加 feed，見[Backend 與 Fetcher 的 feed 目錄版本落差](#backend-與-fetcher-的-feed-目錄版本落差)：
  停止 FinLab control、部署 FinDB、部署 Fetcher。之後兩個 dataset 各由 Owner 在 Dashboard 的名單頁手動更新一次，
  產生第一份 baseline（成員是字典的表，證據是 FinLab 的公開發布索引；字典裡有 key 不在索引的表記為 mapping gap），
  把首日設成單一日期，再由 Owner start。沒有 baseline 的 dataset 不會被納入，既有六個 dataset 不受影響。
- Native feed evidence 不抽樣這個契約（資料在 Canonical R2 的物件，不是 EOD canonical）。
- **加入新的表**（只改欄位字典的 PR）：不需要 migration、catalog 或憑證變更。先部署 FinDB（Source 與 normalizer
  才接受新的表），再部署 Fetcher（image 內的 `contracts/source/panel_dictionary.v1.json` 才有新的表）；順序反過來
  時，新的表在名單更新前不會被抓取，不會出錯。兩邊都部署後，Owner 在 Dashboard 的名單頁手動更新該 dataset 一次：
  成員增加超過 2% 的變更門檻，排程的名單更新只會留下 candidate，手動更新等同核准。當天的 plan 在排程時間凍結
  最新的名單，要在 20:00（`early`）或 22:00（`late`）前完成更新，新的表才會從當天開始。首次交付帶入最近約 40 個
  索引日，其中已結束月份的日期由 Worker 下一輪月底合併併成月檔。

## FMP 美股分割與股息 feed

Migration `c3e5a7b9d1f2` 為 `corporate_action` 加上分割比例、宣告日、首次收到與消失時間等欄位，並新增
`corporate_action_publication`；migration `7062738ebc37` 新增 dataset `us_corporate_action`（#606，契約見
[corporate_action_calendar.v1](../architecture/ingress_contracts.md#corporate_action_calendarv1)）：

| Dataset | 契約 | 排程（紐約，當天） | 期限 |
| --- | --- | --- | --- |
| `us_corporate_action` | `corporate_action_calendar.v1` | 08:00 | 14:00 |

- 成員固定是 `splits` 與 `dividends` 兩張表。每日抓取資料日前後各 90 天；回補一個日期抓前 6 天到當天，每個日期約 3 次請求（股息一週約 4,000–6,000 筆、每頁 4,000 筆）。
  Feed 在 FMP 的 `default` 執行線。
- 行事曆描述開盤前的狀態，紐約 08:00 就開始，不等收盤；建立 plan 與寫入同樣不要求已收盤（見[Provider work](../architecture/provider_work.md)）。
- Dataset 綁定既有的 `full_market_fmp_v1`（control 時鐘仍是最早的 feed，香港 20:00）。這個 revision 也負責
  [部署前排程檢查](#部署前排程檢查)。
- 升版只擴充授權範圍恰為原本四個 FMP dataset 的 Source 金鑰；部署的 credential 對帳也會依 catalog 補上。
- **Downgrade**：`7062738ebc37` 在 dataset 已有使用紀錄（含 `corporate_action_publication`）時拒絕，否則從所有未撤銷
  的 Source 金鑰移除這項授權（範圍因此清空的金鑰一併撤銷）。`c3e5a7b9d1f2` 在已有 publication 或已有帶首次收到時間的
  事件時拒絕。回退到舊 Backend image 前必須先 downgrade 到 `567a2df20b6e`；開始抓取後只能往前修。
- **Fetcher**：沒有新的 consumer、secret 或 bundle 版號；需要含行事曆抓取的 image。呼叫與 `eod-bulk` 共用 FMP 的配額。
- **部署順序**：替既有 provider 加 feed，見[Backend 與 Fetcher 的 feed 目錄版本落差](#backend-與-fetcher-的-feed-目錄版本落差)：
  停止 FMP control、部署 FinDB、部署 Fetcher。之後 Owner 在 Dashboard 的名單頁手動更新 `us_corporate_action` 一次，
  產生第一份 baseline（兩張表，證據是當天的分割行事曆），把首日設成單一日期，再由 Owner start。
- Native feed evidence 不抽樣這個契約（它寫入事件表，不是 EOD canonical）。

### 改代號候選

Migration `b4e7c2a9d1f6` 新增 `universe_member_name`（名單成員的證券名稱）與 `symbol_change_candidate`（#919）。

- 只改 Backend：名單契約多了選填的成員 `name`，舊 Fetcher 不送也照常接受；沒有新的 dataset、consumer 或 secret。
  Fetcher 開始送名稱（PR 2）必須在這個 revision 上線之後，因為舊 Backend 會以 422 拒收多出的欄位。
- 合併後，每次名單發布都和前一份已發布名單比對；在 Fetcher 送名稱之前，沒有名稱可比，不會產生候選。
- **Downgrade**：Owner 已確認或駁回任一筆候選時拒絕；只有待決的候選時直接刪表。回退到舊 Backend image 前先
  downgrade 到 `93eebf193729`。
- **Fetcher 送名稱**（PR 2）：FMP 的 `us_equity_fmp_eod` 名單更新時，每個成員附上 Nasdaq Trader 目錄的
  Security Name。沒有 migration、secret 或 bundle 版號；必須在 FinDB 已是 `b4e7c2a9d1f6` 之後部署。第一份帶名稱的
  名單發布時，前一份名單沒有名稱可比，所以第二天的名單才開始產生候選。

### 美股個股的分割核對

Migration `93eebf193729` 新增 `eod_split_restoration`（還原寫入的證據）、`market_data_eod_flag`（保留但標記的日線）與
`dq_issue` 的 partial index `idx_dq_price_jump_created`（#606，規則見
[公司行動設計](../dev/corporate-actions.md#現行規則2026-12-28-起)）。

- 只改 Backend：契約 `market_eod.v2` 多了選填的 `unadjusted_*` 欄位，舊 Fetcher 不送也照常接受；沒有新的 dataset、
  consumer 或 secret。
- 合併後，美股個股日線寫入前會做分割核對與跳動檢查。每日抓取只多出 `PRICE_JUMP_WITHOUT_SPLIT` 警告；FMP 的人工回補遇到
  之後有分割的日期時，在 PR 6 的 Fetcher 送出未調整值之前都會以 `SPLIT_UNVERIFIED` 擋下，既有的列不變。
- 告警 `PriceJumpWithoutSplitBars`（兩個環境）需要 OpenTofu apply；未 apply 前指標照常發佈、只是沒有告警。
- **Downgrade**：任一張新表有資料時拒絕；回退到舊 Backend image 前先 downgrade 到 `7062738ebc37`。
- **Fetcher 送出未調整值**（PR 6）：沒有 migration、secret 或 bundle 版號。Backend 的 run 狀態多了選填的
  `dq_error_types`，Fetcher 沒收到時照舊回報 `row_structure_invalid`，所以 FinDB 與 Fetcher 可以任意先後部署；要讓回補
  結果顯示 `split_unverified`／`price_jump`，兩邊都要部署。
- **簡化（2026-12-28）**：只改 Backend，沒有 migration、secret 或 bundle 版號。寫入規則改為照 FMP 未調整價寫入、
  異常只記 warning；不再有 `SPLIT_UNVERIFIED`／`PRICE_JUMP_WITHOUT_SPLIT` 的 error，回補日期也不再強制依序。
  回退到前一版 Backend 會恢復擋下與依序執行，已寫入的列不受影響。
- **保留交易當時的值（2026-12-28）**：只改 Backend。回補遇到同一天已存、且在之後那次分割生效前抓到的 FMP 列時保留不寫（Twelve Data 的列照樣取代），
  成員照常以 data 結算；沒有 migration。
- **保留的列記為成員證據（2026-12-31）**：只改 Backend。#1019 保留的列沒有寫入，原本也沒留下 `delivery_member_evidence`，
  Source 結算時以「data 缺少本次寫入證據」回 409，Fetcher 會一直重試並占住 FMP `equity` 執行線（production 12-21 回補）。
  現在保留的成員記一筆證據；已卡住的工作要取消後重建，或補上那幾筆證據後才能結算。沒有 migration。
- **美股日線缺口容許 1%（2027-01-01）**：只改 Backend，沒有 migration、secret 或 bundle 版號。部署後第一輪掃描
  會把 1% 以內的既有缺漏告警以 `WITHIN_GAP_TOLERANCE` 關閉；回退到前一版 Backend 時，下一輪掃描會重開這些告警。
- **港股日線缺口容許 2.5%（2027-01-01）**：FMP 港股個股日線套用同一規則，門檻 2.5%，同樣只改 Backend。T+3 仍暫緩整日告警時不判定；
  2.5% 以內的日期不再以連續缺漏升級為 error。部署後 12-30（2.06%）、12-31（1.35%）的告警會關閉。回退後下一輪掃描會重開這些告警。


## FMP 港股個股日線切換（#1012）

1. 先備妥最近 20 個報表交易日的[比對證據](hkex.md#離線比對)。確認主板、GEM、併股、開盤精度、修訂時間、逐檔請求配額和共用 equity 執行線的餘裕。
2. 排空 FactSet daily 和 FMP 在途工作，停止相關 controls。執行 catalog preflight，升級 Backend 至 `d5a1f7c38902`。此 migration 新增 HK dataset、scheduler 關聯及旗標，僅擴充原本完整標準範圍的 FMP key。另行核對縮限的 Source 授權、安裝版本及 ACK。
3. 部署同版 Fetcher 與 Dashboard。確認 FactSet 無每日排程、HK 日曆已發布、FMP 名單已核對及 Owner 核准 baseline。Staging 每次只開一個 provider，先取得 HKEX 證據再跑 FMP，至少五個交易日驗收。覆核缺列、停牌、DQ、欄位來源、告警與其他 FMP feeds。
4. 通過後才在 Production 依相同步驟部署並由 Owner 啟動，觀察首五日。核對 2026-12-10 以來的實際缺漏，先補 HKEX 再分批補 FMP。舊日期例外見 [HKEX 核對](hkex.md#港股發布與補缺)。
5. 異常時停止新抓取並保留工作及官方證據。已使用新 dataset 後禁止直接 downgrade。未驗證恢復前保持 FactSet 每日抓取關閉。
