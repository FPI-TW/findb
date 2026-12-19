# Production 環境維運

Production 固定使用 AWS account `289112218471`、region `ap-southeast-1`，state、KMS、ECR、S3、IAM、DB、host 與 runtime secrets 均與 staging 隔離。
兩環境共用部署契約，以 [部署文件](deployment.md) 為準；本文件保留 production 資源、IaC 操作與
credential／calendar 初始化規則。native 資料與實際 rollback 演練仍見
[待完成項目](../dev/production-foundation-cutover-plan.md)，不得以部署健康驗收代替。

## Shioaji Backend 退役部署基準

Shioaji 已永久退役（`findb-v0.1.20`／`fetcher-v0.1.26` 起），不能以 replay 舊版本恢復
Shioaji acquisition。兩環境保留以下狀態，部署內的 registry provisioning 與 credential
reconciliation 不得復活 scope、key 或 controls：

- 所有 Shioaji Source clients 已撤銷並保留原 credential 紀錄與 scopes；新建或輪替 Shioaji
  key 回傳 422。券商端 API key 已由 Owner 撤銷。
- `tw_equity_minute`、`tw_etf_minute` 兩條 registry 維持 `is_active=true` 供歷史查詢，
  `allowed_sources` 為空，schedule／missing-delivery 停用；Shioaji controls 均為 retired。
- Historical requests／items、ingestion runs、plans、provider work／owner／receipts 與 canonical
  分 K 保留，Raw 依原 TTL。舊 failed／mapping gap／raw_uploading 證據不改成成功或 no_data，
  不沿用舊 repair 授權重開 work；替代 provider 須另建 scope 與驗收證據。
- 退役 containers 與 scheduler keys 的 CloudWatch alarms 原位保留並停用通知
  （`ActionsEnabled=false`、actions 清空、`notBreaching`、`RuntimeStatus=retired`）；殘留的
  ALARM state 不代表通知仍啟用。
- 兩個 Shioaji secrets 與 ECR repository 保留並標記 retired；Fetcher instance role 不能讀取這些
  secrets 或拉取 Shioaji image。

## Foundation apply

1. 使用 `findb-production` profile 驗證 caller identity，先在
   `infra/tofu/production-bootstrap` 執行 `fmt`、`validate`、refresh plan。Bootstrap plan 只能
   建立 state KMS 與 `findb-production-tofu-state-289112218471`，不可出現 delete。
2. 經核准後 apply bootstrap，將其 local state 遷移至獨立的
   `production/bootstrap.tfstate`；確認 versioning、public access block、SSE-KMS 與 lockfile。
   遷移前先將 `production-bootstrap/backend.s3.tf.example` 複製為 ignored `backend.tf`，再使用
   `bootstrap_backend_migrate_command` output；確認 remote state 完整後才安全刪除 local state。
3. 初始化 `infra/tofu/production`（`backend.tf` 已固定 bootstrap `state_kms_key_arn` output 的 ARN，兩者須一致；指令見「日常 plan／apply」）。保存 refresh plan，確認
   account output 為 `289112218471` 且沒有 delete，再由受信任 operator apply。
4. 同一 PR 對 `infra/tofu/staging` 執行 refresh plan，新增的兩個 promotion-reader role 之外
   必須 zero-delete。Reader 只可讀自己 unit 的 `*/accepted/`、acceptance record 與 ECR layers。

禁止從 PR runner apply；禁止在 state bucket 存 application secret；禁止把 bootstrap saved plan
拿來 apply foundation。任何 account、region、resource prefix 或 delete 不符即停止。

## 日常 plan／apply

Foundation 建好後的日常變更（例如監控或 IAM 調整）都依這個流程，只能由受信任的 operator
在 protected `main` 已合併的 commit 上執行，不可從 PR runner apply。

CI 的驗證範圍：改到 `infra/tofu/` 的 PR 會在 Required CI 的 staging infra plan job 中，
對 `production` 與 `production-bootstrap` 執行 `fmt -check` 與 `init -backend=false` 加 `validate`。
這一步在取得任何 AWS 憑證之前執行，不讀 production state，也不 plan 或 apply；
可以擋下語法、型別錯誤與無效的 resource 引用。Replacement、drift、refresh 結果與 delete，
仍只能由下方的人工 saved plan 加 `plan_json_guard.py` 確認。

- `production/backend.tf` 已固定 bucket、state key、region 與 state KMS key
  （`alias/findb-production-tofu-state`）的 ARN。state bucket policy 會拒絕 SSE-KMS key
  不符的所有寫入，包含 native lockfile。所以 `init` 不需要也不可另外帶 `-backend-config`；
  若 key 輪替，要在同一個 PR 更新 `backend.tf`。
- `production/terraform.tfvars.example` 已是實際值，沒有機密，直接以 `-var-file` 使用。
  這點和 staging 不同：staging 的 example 是 PR plan 用的佔位值，apply 前要另備不進 Git 的
  `terraform.tfvars`。

```bash
export AWS_PROFILE=findb-production AWS_REGION=ap-southeast-1
git switch main && git pull --ff-only && git status --porcelain   # 必須是乾淨的 main
aws sts get-caller-identity --query Account --output text          # 必須是 289112218471
tofu -chdir=infra/tofu/production init -reconfigure -input=false
tofu -chdir=infra/tofu/production plan -refresh=true -input=false \
  -var-file=terraform.tfvars.example -out=production.tfplan
tofu -chdir=infra/tofu/production show -json production.tfplan > production.tfplan.json
python3 infra/tofu/plan_json_guard.py production.tfplan.json       # 任何 delete 即失敗
tofu -chdir=infra/tofu/production apply -input=false production.tfplan
```

- 審查 plan 時，每個 action 都要能對應到這次核准的變更。出現非預期的 replacement，或 EC2、RDS、
  VPC、security group、runtime secret 的變動，即停止。
- 只 apply 剛審查過的那份 saved plan。plan 之後 `main` 若有新的 commit，就重新產生 plan。
- saved plan 與 plan JSON 不可 commit，用完即刪除。

## Live foundation acceptance

- VPC CIDR 必須是 `10.20.0.0/16`，無 NAT；RDS subnets 無 internet route。
- FinDB `m7i.large`、Fetcher `t3.medium`，根磁碟皆為加密 gp3 40 GB，IMDSv2 required、hop limit 2、無 key pair、無 TCP 22。
  FinDB 搬到 40 GB 根磁碟前的舊 50 GB 根磁碟與 snapshot 待 #870 刪除（2026-12-13 起）。
  FinDB 443 只接受 Cloudflare published CIDRs；Fetcher security group 無 ingress。兩台host都必須安裝
  Docker Engine與Compose v2；`docker compose version`是部署前必要檢查。
- RDS 必須為 private PostgreSQL 16、`db.t4g.medium`、100 GiB gp3、KMS、Single-AZ、14 日
  backup、deletion protection，5432 僅接受 FinDB security group。
- 六個 ECR repository（Backend、Dashboard，以及 Fetcher 的 Twelve Data、FinLab、FactSet 與已退役的
  Shioaji）必須 immutable 且 scan-on-push；instance role 只 pull 自己 unit 的現役 repository，deploy
  role不能讀 Secrets Manager values，promotion role 只寫自己 unit 的 ECR 與 bundle metadata。
- 兩台 host 必須出現在 SSM managed nodes；使用 bounded SSM command 驗證 instance role、unit
  ECR pull、unit bundle read、cross-unit denial、runtime secret isolation與 RDS connectivity。
- 驗證 CloudTrail multi-region/log validation、GuardDuty、DLM recovery point、RDS automated backup、
  CloudWatch alarms 與寄至 `tyler.ho@fpitw.com` 的 SNS subscription。週期性健康指標在 collector
  尚未健康發布時必須因 missing data 告警，不得把 `INSUFFICIENT_DATA` 當通過；事件計數（container
  重啟、active-feed、invalid credential）缺資料不告警，由 `CollectorSuccess` 告警代表 collector
  故障。告警規則與 staging 一致，差異見 [monitoring runbook](monitoring.md#environment-parity)。
- 所有資源必須有 `Project=findb`、`Environment=production`、`DeploymentUnit`、`Owner`、
  `BackupOwner`，並在 Cost Explorer 啟用這些 cost allocation tags；不建立固定 Budget。

## External resources 與 secrets

Cloudflare 帳號中建立 private `findb-production-raw` 與 `findb-production-canonical` R2 buckets。
Production raw 全桶由 Cloudflare lifecycle 在物件滿 90 天後刪除，bucket lock 保護前 7 天。
Fetcher raw credential只可讀寫 raw。Canonical publisher只可
讀寫 canonical，Serve reader只可讀 canonical，三組 access key/secret不得相同。管理 credential
不得注入 runtime。

建立 proxied `findb.tingfong.com` A record 指向 FinDB EIP，origin 使用獨立 Cloudflare origin
certificate。Fetcher EIP 的 `/32` 必須成為 `SOURCE_ALLOWLIST_CIDRS`。憑證、R2、DB、RabbitMQ、
API keys、各 provider 的 Source key 與 provider credential 全部重新產生，分別寫入 OpenTofu 已建立的
`findb/production/findb/*` 或 `findb/production/fetcher/*` metadata；不得重用 staging 值。
Origin certificate secret固定使用單行 base64 欄位
`FINDB_ORIGIN_CERTIFICATE_PEM_B64`與`FINDB_ORIGIN_PRIVATE_KEY_PEM_B64`；部署只在instance上解碼、
驗證hostname、至少30日效期與keypair一致性，再原子寫入`/run/findb-runtime-secrets/nginx/`。
憑證與私鑰不得持久化到`/home/ubuntu`或進入GitHub Environment。部署產生的三個非秘密nginx
設定檔必須在驗證前正規化為root-owned `0644`；tmpfs中的憑證、私鑰與lookup key仍維持`0600`。

### 私網 Source 入口

FinDB 另掛獨立的 `source_private` SG，只允許 production Fetcher 的私有 IPv4 /32 連到 8443。
兩台 EC2 位於同一 VPC，不需 peering。公開 443 仍限 Cloudflare，保留 Fetcher EIP 白名單。
合併後依[日常 plan／apply](#日常-planapply)核對 FinDB 的 SG 綁定和單一來源規則，不得替換 EC2。

完成 [staging 量測與交付驗收](deployment.md#fetcher-至-source-的私網-https)並獲准後，
依相同順序使用 `tofu -chdir=infra/tofu/production output private_source` 及 production 的兩個
`runtime/configuration`。先部署 FinDB 白名單，再設定 Fetcher 的目的 IP。
切換 URL 為 `https://findb.tingfong.com:8443`，回退為 `https://findb.tingfong.com`，
兩者都須重新部署 Fetcher。staging 量測工具禁止在 production 執行。

## 共用 credentials 與初始化

八個 active provider Source scopes 在 staging／production 相同，只有 credentials values 不同；
allowlist 由 `backend/configs/provider_catalog.v1.json` 中 `capabilities.source=true` 的 feeds 產生：

| Source | Dataset allowlist |
| --- | --- |
| `twelve_data` | `us_equity_eod` |
| `finlab` | `tw_equity_eod`、`tw_etf_eod`、`tw_equity_bar_1m`、`tw_etf_bar_1m`、`tw_equity_tick`、`tw_etf_tick` |
| `taifex` | `tw_futures_eod` |
| `factset` | `hk_equity_eod` |
| `hkex` | `hk_equity_official_eod`、`hk_index_constituents`、`hk_index_changes` |
| `fmp` | `hk_index_eod`、`us_index_eod`、`us_dollar_index_eod`、`us_equity_fmp_eod` |
| `twse` | `tw_twse_index_eod`、`tw_twse_institutional_summary`、`tw_twse_institutional_stock` |
| `tpex` | `tw_tpex_index_eod`、`tw_tpex_institutional_summary`、`tw_tpex_institutional_stock` |

`reconcile_fetcher_credentials.py --runtime-profile unified` 只校準 allowlist／hash 並留下 audit，
不啟動 scheduler。各 provider 的 Source keys 相互隔離；港股日線由 FactSet 負責，
Twelve Data只有US allowlist。有效日曆與執行政策由Source提供，
不再注入calendar Serve key。
跨 unit bridge 只傳 SHA-256，
instance roles 不放寬跨 unit Secrets Manager 讀取。
TAIFEX、HKEX、TWSE 與 TPEx 的公開來源不需要 provider credential，但各需獨立 Source key；IaC 固定宣告這些 metadata。
需要 provider credential 的是 Twelve Data、FinLab、FactSet 與 FMP。
S3 state backend 必須使用既有 KMS key ARN，不能任意替換 encryption 設定。

## DB 與 calendar

兩環境共用 migration、application role 最小權限校準、registry 與 credential 初始化；
部署不執行 calendar seed，也不要求日曆完整。Published 日期優先，缺少日期依市場 `weekend_days` 預設（catalog `calendar_required` 的 feed 例外，缺日曆的日期等待重試）。
新 controls 均 stopped；不得複製 staging canonical／raw／workflow data 至 production。
Candidate 必須先通過 migration 與內部健康驗證，才保存 acceptance；失敗保持停止，不讓舊程式操作新 schema。
詳見 [統一切換與回退程序](deployment.md)。

`backend/configs/calendars/` 的 2026 US v2、HK v1、CN v1、TAIFEX v1 JSON 各有
365 個明確日期、session 時間、來源 URL／原始檔 SHA-256 與 2026-10-02 review 註記。
TW 2026 沿用既有 immutable `holiday_schedule_115.csv`，2026-10-02 核對
[TWSE 官方開休市頁](https://www.twse.com.tw/zh/trading/holiday.html)及其
[2026 年度 JSON](https://www.twse.com.tw/rwd/zh/holidaySchedule/holidaySchedule?date=20260101&response=json)
的 27 筆日期、名稱與開休市分類完全一致（換行格式不同）；原始 JSON SHA-256 為
`7fefe785ea7155a5004a2eb74486ad865ea5c4b5f02ee0cffbbdacb1ca2ea390`。
保留 2/12、2/13 無交易但可結算交割的 `settlement_only`，不以 TAIFEX 的休市分類取代。
HK 使用 HKEX 年度通告校正國票 HTML 遺漏的 6/19，2/16、12/24、12/31 為半日開市，
採 closing auction 最晚界線 12:10，正常日 16:10。US 依 NYSE 保留 10/12、11/11 開市，
11/27、12/24 於 New York 13:00 提前收市；其餘 open rows 為 09:30–16:00。
CN 取國票 PDF「上海及深圳」本地市場列並核對上交所年度安排，不以北向／南向通休市
代替本地股市；4/3、4/7、7/1、10/19 維持開市，例假補班週末仍休市，收盤 15:00。
TAIFEX 僅取官方年度 PDF 的 regular 台灣指數期貨交易日期，2/12、2/13 是休市，
不能複用 TWSE settlement-only 狀態；regular 收盤 13:45，彩色到期／掛牌標記不視為休市。
個別契約最後交易日、國外商品與臨時停市不由此 fixture 推測；臨時異動需 Owner 新 revision。
After-hours 仍保留交易所 attributed trade_date，不能轉成民曆日期或建立 continuous futures。

`seed_production_calendars.py --deployment-target production` 預設只驗證檔案；
`--apply` 才使用既有 preview → apply → publish 流程發布缺少的完整年度。
任何未知來源、operator override、draft 或不同 rows 均拒絕覆寫。
已存在且 source metadata、checksum、365 筆 rows 全部符合舊版 NYSE bootstrap 的 US 2026，
一般 seed 保留 revision 並回報 `action=pending_reviewed_update, upgrade_required=true`，
不阻塞一般部署，也不宣稱新 session 已套用。Owner 審核後才以 `--apply --upgrade-reviewed-2026`
發布 successor，透過 expected revision 的 CAS 防止競爭，原 revision 保留為 superseded。
HK／CN／TAIFEX 初次套用與 US successor 均不改動 scheduler admission、首次日期、
readiness 或 scheduler desired state；本 repo fixture 的更新不等於 live DB 已調整。
