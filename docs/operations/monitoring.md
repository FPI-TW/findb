# Staging Native Monitoring Runbook

## Scope and current evidence boundary

`infra/tofu/staging/monitoring.tf` declares the Phase 6 control-plane baseline:
one private KMS-encrypted SNS topic, one required email subscription, nine
native EC2/RDS alarms, and the applied custom-metric expansion.
The expansion uses two 30-minute SSM reconciliation associations to install and
maintain a five-minute local systemd timer plus the dependency-free
`infra/monitoring/publish_staging_metrics.py` collector. State Manager does not
support association intervals shorter than 30 minutes; the host timer preserves
the five-minute metric and two-period alarm contract. This does not install an
external agent, persist credentials, or add inbound network access. The existing
EC2 and RDS resources remain references only: this stack must not import, create,
replace, or otherwise manage EC2, RDS, VPC, security groups, or volumes.
Since 2026-11-23 no staging alarm sends notifications; see
[Environment parity](#environment-parity).

The tracked configuration remains an **IaC declaration, not evidence by
itself**. A merged configuration, a successful `tofu validate`, or a
pull-request refresh plan does not establish that AWS resources exist, an email
subscription is confirmed, or an alert can be delivered. The live record below
is the separate evidence for the initial apply and notification exercise. Keep
the original safety distinction explicit: **IaC declarations, not live-apply or delivery evidence**,
are all that repository source alone can prove.

## Shioaji retirement

PR #418 disables notification actions for retained Shioaji alarm identities in both
environments and tags them retired; missing metrics are non-breaching. The standard CI
plan permits no deletes, so physical alarm deletion needs a separate approved retirement
plan. Shioaji expected container/mount entries are removed from the collector.
Active ingestion failure metrics cover every `active` feed of the provider catalog,
read from the Backend inside `findb-ingest` on each run, so a new provider or feed
is covered without editing the collector (#725). Retired minute datasets stay
queryable and do not generate new missing-delivery alerts. Cloud resources change
only after the reviewed IaC plan is applied; see the [retirement runbook](deployment.md#shioaji-退役的-rollback-下限).

## Fetcher consumer inventory

Fetcher container and scheduler alarm identities derive from the generated
`infra/deploy/generated/provider_inventory.v1.json`; neither OpenTofu root nor the
collector hand-maintains current consumer names.

- Both `monitoring.tf` roots read the inventory with `jsondecode(file(...))`. Every
  `consumers[].name` (currently `findb-full-market-*` and `findb-historical-*` for
  FactSet, FinLab, TAIFEX and Twelve Data) gets health, restart and runtime-security
  alarms. Every `providers[]` entry gets heartbeat and freshness alarms for its
  `full_market_<provider>_v1` control.
- `backend/scripts/export_provider_catalog.py` writes the same inventory into the
  `BEGIN/END GENERATED PROVIDER INVENTORY` block of
  `infra/monitoring/publish_staging_metrics.py`. Its `--check` mode, run by CI, fails
  when the block is stale. The collector derives each consumer's exact bind mounts from
  the role and provider. Full market uses
  `/var/lib/findb-full-market/staging` on staging and `/var/lib/findb-full-market` on
  production. Historical consumers use their provider-specific `historical` directory.
  Every consumer also binds the account governor and read-only readiness, and FinLab
  binds its cache. Tests check these paths against `deploy_fetcher_aws.sh` and
  `release_fetcher_provider.sh`. The only other mounts allowed are Docker anonymous
  volumes at image `VOLUME` paths that no bind covers exactly; tests check that
  allowlist against `fetcher/Dockerfile*`.
- The inventory, the collector, `infra/deploy/ensure_swap.sh` and `infra/deploy/ensure_journald_limit.sh`
  are read by OpenTofu.
  Changing any of them triggers the staging infra plan gate, the same as `infra/tofu/`.
- The pre-unification identities `findb-fetcher-scheduler`,
  `findb-fetcher-finlab-scheduler` and `findb-fetcher-shioaji-scheduler`, and the
  scheduler keys `twelve_data_us_common_stocks_daily_v1`, `finlab_tw_equity_eod_v1`
  and `shioaji_tw_pilot_v1`, remain as retired alarms under the zero-delete plan
  policy. They have no notification actions, `notBreaching` missing data and
  `RuntimeStatus=retired`. The collector no longer publishes them, so they settle to
  `OK`. Physically deleting them needs a separately approved retirement plan.
- The collector publishes neither a heartbeat nor a freshness datum for a stopped
  control, so heartbeat and freshness alarms in both environments treat missing data
  as not breaching. Staging controls are normally stopped, and production controls
  are stopped by the Owner before every deployment; production used to breach
  on missing data, and each stop sent every provider's heartbeat and freshness alarm
  at once. A running control always reports its persisted heartbeat age and freshness
  status, so a dead consumer or a late feed still breaches, container health covers an
  absent consumer, and a failed scheduler query clears `CollectorSuccess`. A stopped
  control shows on the Dashboard overview.
- The production alert topic is encrypted with the `logs` KMS key. Its policy grants
  `cloudwatch.amazonaws.com` `kms:Decrypt` and `kms:GenerateDataKey*`, scoped to this
  account and `findb-production-*` alarm ARNs. Without that grant every alarm action
  fails with `Failed to execute action` (the state before #477).

## Live acceptance record (2026-09-01 to 2026-09-15)

- CloudTrail records Tyler creating the private SNS topic at
  `2026-09-01 10:58:38 +08:00`, then creating the email subscription and all
  six declared alarms at `12:40:11`–`12:40:12 +08:00`.
- The topic uses the customer-managed KMS key behind
  `alias/findb-staging-operational-alerts`. Inventory on 2026-09-03 showed one
  confirmed email subscription, zero pending subscriptions, and all six alarms
  with actions enabled against the same topic.
- At `2026-09-03 09:53:47 +08:00`, Tyler set
  `findb-staging-findb-status-check-failed` from `OK` to `ALARM` with the
  explicit Phase 6 synthetic-test reason. The alarm was reset to `OK` at
  `09:54:04 +08:00`.
- The SNS metric for that interval recorded one delivered notification and
  zero failed notifications. The named inbox owner separately confirmed actual
  email receipt. This proves the CloudWatch alarm-to-SNS-to-inbox path for the
  controlled test; it does not prove a real EC2 or RDS failure mode.
- `/findb/staging/findb/ssm` and `/findb/staging/fetcher/ssm` remain
  KMS-encrypted with 30-day retention.
- On 2026-09-09, a zero-destroy OpenTofu apply added
  `findb-staging-dlm-policy-unhealthy`. The FinDB collector has an exact
  `dlm:GetLifecyclePolicy` grant for `policy-0d0a29c9e19f6323e`; it published
  `DLMPolicyHealthy=1` after verifying both `State` and `StatusMessage` are
  `ENABLED`. The new alarm and all other 42 staging alarms were then `OK`.
  This detects a disabled/error policy or missing collector data; it does not
  prove that DLM created a usable snapshot.
- Later on 2026-09-09, a second zero-destroy apply added three active-feed
  anomaly alarms and updated the existing FinDB publisher in place (`3 added,
  4 changed, 0 destroyed`). A controlled calibration cloned the latest
  retained real Twelve Data delivery: removing required `close` persisted a
  `422/INGRESS_SCHEMA_INVALID` attempt, while an empty snapshot was accepted as
  a governed `202` warning run. The collector observed rejected and empty
  metrics changing from `0` to `1`; both alarms changed from `OK` to `ALARM`.
  `ActiveFeedDQErrors` stayed `0/OK`, proving that the signals remained
  separated. These are staging calibration records, not production incidents.
- On 2026-09-16, protected-`main` merge SHA
  `a72fe2e3ebcd12392ad9c806d207249984f73413` added four governance/security
  alarms. The fresh saved plan was `4 create, 5 in-place update, 0 destroy`
  with no replacements; apply was `4 added, 4 changed, 0 destroyed`, and the
  plan-time IAM policy update required no write after apply-time recomputation.
  The post-apply plan had no changes. FinDB and Fetcher publisher associations
  both completed successfully, and the new lineage orphan, EOD default
  partition, credential usage aggregate mismatch, and invalid-credential
  series each published `0` in the 09:50 and 09:55 five-minute buckets.
- A controlled request used an explicitly invalid non-production key and
  returned `403`; neither the collector nor CloudWatch retained the supplied
  value. `InvalidCredentialEvents` changed from `0` to `1`, and alarm
  `findb-staging-invalid-credential-events` changed `OK -> ALARM` at 09:57.
  CloudWatch recorded a successful SNS action; SNS recorded one delivery and
  zero failures for the transition. After the overlapping ten-minute log
  window expired, the metric naturally returned to `0` and the alarm changed
  `ALARM -> OK` at 10:07 without `SetAlarmState`. Final inventory was 46
  bounded metric series and 54/54 alarms `OK`, with actions enabled on all.

This record closes the owner/channel, subscription-confirmation, SSM log
retention, and synthetic-notification portion of Phase 6. It does not close the
coverage gaps below.

### Declaration, applied state, and live synthetic confirmation

Keep these three evidence levels separate. The tracked declaration contains
only `on-call@example.invalid`, which is the placeholder deliberately used by
PR refresh plans. An **applied state** can contain the real recipient because
the approved operator supplies it only through an ignored local tfvars file;
the existing remote state encryption protects that state, but it must still be
handled as restricted operational contact data and never copied into Git,
workflow logs, plans attached to tickets, or this runbook. Once the first
subscription has been applied, OpenTofu ignores `endpoint` drift, so a PR
refresh using the placeholder neither exposes nor replaces the state-held
recipient.

A **live synthetic confirmation** is separate again: the inbox owner accepts
the SNS confirmation email, then an authorized operator records a synthetic
`SetAlarmState`, inbox receipt, and reset to `OK`. Neither a declaration nor
an applied state proves those delivery results.

## Declared alarm contract

### Environment parity

Staging and production declare the same alarms with the same thresholds, evaluation
periods and missing-data policy. Both stacks install the same collector, so every
signal exists in both namespaces (`FinDB/Staging` and `FinDB/Production`).
`backend/tests/test_monitoring_alarm_parity.py` holds the contract and fails when one
stack adds, drops or retunes an alarm without the other. The tables below state the
staging values; production differs only in these reviewed ways:

| Difference | Staging | Production | Reason |
| --- | --- | --- | --- |
| RDS `FreeStorageSpace` threshold | `<= 5 GiB` | `<= 10 GiB` | 20 GiB allocated on staging, 100 GiB on production |
| Alarm names and retired identities | `findb-staging-*` | `findb-production-*` | The zero-delete plan policy forbids renaming an existing alarm |
| Notifications | Disabled (`alarm_notifications_enabled = false`) | Enabled | Staging controls are normally stopped and run one provider at a time for tests |

Every active production alarm notifies the operational topic on both the `ALARM` and
the `OK` transition. Retired identities keep no actions.

Staging alarms keep the same rules, states and topic actions, but by Owner decision
(2026-11-23) no staging alarm notifies: every alarm resource sets
`actions_enabled` from the single `alarm_notifications_enabled` local in
`infra/tofu/staging/monitoring.tf`. Check staging alarm states in the console or with
`aws cloudwatch describe-alarms`. To restore notifications, set the local to `true`
and apply through the reviewed plan below; the topic and the confirmed email
subscription stay in place, so no reconfirmation is needed.

### Native alarms

The nine native alarms use an explicit 300-second period, two evaluation periods and
two datapoints to alarm (three of each for EC2 CPU, so a short burst on a burstable
instance does not alarm), `treat_missing_data = "missing"`, actions from the notification switch (disabled on
staging), the same SNS action for `ALARM` and `OK`, and an empty INSUFFICIENT_DATA action list. A missing
native metric therefore remains visible as `INSUFFICIENT_DATA`; it is not
silently treated as healthy or breaching.

| Target | Native metric / statistic | Alarm condition |
| --- | --- | --- |
| Existing FinDB EC2 | `AWS/EC2` `StatusCheckFailed` / `Maximum` | `>= 1` for 2 × 5 minutes |
| Existing Fetcher EC2 | `AWS/EC2` `StatusCheckFailed` / `Maximum` | `>= 1` for 2 × 5 minutes |
| Both EC2 hosts | `AWS/EC2` `CPUUtilization` / `Average` | `>= 85%` for 3 × 5 minutes |
| Existing `fin-db` RDS | `AWS/RDS` `CPUUtilization` / `Average` | `>= 85%` for 2 × 5 minutes |
| Existing `fin-db` RDS | `AWS/RDS` `FreeStorageSpace` / `Average` | `<= 5 GiB` for 2 × 5 minutes |
| Existing `fin-db` RDS | `AWS/RDS` `DatabaseConnections` / `Average` | `>= 80` for 2 × 5 minutes |
| Existing `fin-db` RDS | `AWS/RDS` `ReadLatency` / `Average` | `>= 0.1` seconds for 2 × 5 minutes |
| Existing `fin-db` RDS | `AWS/RDS` `WriteLatency` / `Average` | `>= 0.1` seconds for 2 × 5 minutes |

### Custom alarms

The custom expansion declares the following low-cardinality
`FinDB/Staging` metrics. Every datum has only `DeploymentUnit` and a bounded
`Resource` dimension. Missing periodic health metrics are breaching. Event
counters (container restart count, the three active-feed counts, invalid
credentials and the two local SQLite diagnostic counts) and the sparse `DeploymentFailure` metric treat missing data as
healthy and alarm on a single datum; the collector-success alarm covers a
failed or stopped collector. Alarms wait for the first SSM association runs so
normal metrics can be seeded before the breaching-on-missing alarms are created.

| Coverage | Metric and condition |
| --- | --- |
| Both hosts | Root `DiskUsedPercent >= 85%`, `InodeUsedPercent >= 90%`, collector success `< 1` for 2 × 5 minutes |
| Required containers | Health `< 1` for 2 × 5 minutes; current-container restart count `>= 3` |
| RabbitMQ | Local disk or memory alarm flag `>= 1`; collected from `rabbitmq-diagnostics`, without credentials |
| Active Fetcher schedulers | Persisted heartbeat age `>= 180` seconds, or feed freshness `< 1` (a feed is overdue: late, failed or never received, or still partial at its completion deadline; a daily still delivering before the deadline is partial without being overdue), for 2 × 5 minutes for each running `full_market_<provider>_v1` control from the generated inventory; a stopped control publishes no datum and is not breaching |
| RDS recovery | `LatestRestorableTime` lag `>= 1800` seconds, providing a continuous PITR/backup-lag signal |
| DLM control plane | Exact root-volume policy health `< 1` for 2 × 5 minutes; query failure or missing data also breaches |
| Public TLS certificate | Verified `notAfter` days remaining `<= 30` for 2 × 5 minutes; TLS query/verification failure suppresses the healthy datum and missing data breaches |
| Fetcher runtime security | Each generated-inventory consumer must preserve non-root `10001:10001`, read-only root, `Privileged=false`, `CapDrop=ALL`, no added capabilities, `no-new-privileges`, exact `/tmp` tmpfs protections, and the exact bind-mount allowlist (anonymous volumes only at image `VOLUME` paths); violation or missing data breaches |
| Active-feed contract | Rejected ingress-schema/required-field/completeness attempt count `>= 1` in the overlapping ten-minute window, over every active catalog feed |
| Active-feed completeness | Non-rerun ingestion run that completed with zero records `>= 1` in the overlapping ten-minute window; a run still normalizing also holds zero records, so only `completed_at` counts; read through the partial index `idx_run_empty_snapshot` |
| Active-feed DQ | Blocking DQ error count `>= 1` in the overlapping ten-minute window; read through the partial index `idx_dq_error_created` |
| Lineage integrity | Aggregate orphan count across every PostgreSQL `public`／`raw` table whose `run_id` has no foreign key to `ingestion_run` (a foreign key already rules orphans out), read from the catalog so a new table is covered; the scan runs at most every six hours and each five-minute run republishes the last result from `/var/lib/findb-monitoring/lineage-orphans.json` (#725); any row or missing metric breaches |
| EOD partition routing | `market_data_eod_default` row count; any row or missing metric breaches |
| Credential aggregate integrity | Durable rollup/request aggregate mismatch count; any row or missing metric breaches |
| Invalid credentials | Rejected Source, Serve, or Admin credential log events `>= 1` in the overlapping ten-minute window |
| Fetcher local SQLite size | `LocalStateLargestFileBytes`, the largest local SQLite file with its write-ahead log, `>= 2 GiB` for 2 × 5 minutes; the root disk alarm covers free space for SQLite and Docker images together |
| Fetcher local SQLite locks and errors | Member diagnostics in the Full and historical checkpoints within the overlapping ten-minute window: `LocalStateBusyDiagnostics` (`local_state_busy`, a file locked past its 30-second wait) `>= 1`, and `LocalStateErrorDiagnostics` (`exception:OperationalError` or `exception:DatabaseError`) `>= 1` |
| Staging CD | A failed or cancelled protected-`main` build/deploy publishes one sparse `DeploymentFailure` datum |

The collector reads scheduler heartbeat ages through the local authenticated
FinDB Admin endpoint from inside `findb-ingest`; the credential never crosses
the container boundary or enters metric dimensions/output. It reads only
Docker state, root filesystem counters, RabbitMQ local alarm flags, scheduler
keys/ages, bounded active-feed aggregate counts, aggregate DB integrity counts,
the stable invalid-credential log message, RDS `LatestRestorableTime`, and on the
Fetcher host the sizes of the local SQLite files and the category counts of the
newest 5,000 member diagnostics of each checkpoint, opened read-only. It
does not publish supplied keys, client IPs, endpoints, row IDs, request IDs,
symbols, or provider error text. Instance and deployment roles may
publish only the exact `FinDB/Staging` namespace; only the FinDB instance role
receives `rds:DescribeDBInstances` for the backup-lag observation.

The lineage check deliberately uses a periodic aggregate rather than new
canonical/raw foreign keys. Raw retention, staging reset, and long-lived
canonical rows have different deletion semantics, while adding constraints to
partitioned or growing tables would introduce migration locks and cascade risk.
The aggregate fails visibly without changing deletion behavior. The credential
check compares only durable counters; invalid-key events are counted from the
two API containers over an overlapping ten-minute window without parsing or
retaining the rejected key.

The four governance/security metrics and alarms completed protected-`main`
apply, two healthy periods, and controlled invalid-key notification acceptance
on 2026-09-16. They extend the prior 42-series/50-alarm baseline to 46 series
and 54 alarms.

The thresholds and evaluation settings are fixed-by-validation variables in
`infra/tofu/staging/variables.tf`; changing them requires a reviewed IaC
change. FinDB container sets are explicit in source and Fetcher sets come from the
generated provider inventory; there
are no per-queue, per-symbol, per-request, or other unbounded dimensions.

PR [#237](https://github.com/FPI-TW/findb/pull/237) merged the custom metrics and alarms;
PR [#238](https://github.com/FPI-TW/findb/pull/238) corrected the State Manager cadence so its
supported 30-minute association installs and maintains the local five-minute timer. Live apply
created 36 custom alarms in addition to the six native alarms. Associations
`974a1570-3ace-4cc8-be97-09f4c5ba9eae`（FinDB）與
`9de9a3a4-ddc2-414c-8410-0dc1af9536e6`（Fetcher）均成功，`FinDB/Staging`
有34組bounded metric series，兩台collector連續成功，42個alarms後驗皆為`OK`。
2026-09-09追加DLM policy health後為35組bounded metric series與43個alarms；active-feed
anomaly expansion再增加3組series與3個alarms。2026-09-15的TLS與Fetcher runtime-security
expansion再增加4組series與4個alarms，因此穩態為42組series與50個alarms。受控校準期間
ingress-rejected與empty-snapshot為`ALARM`；17:20再次發布0後，兩者分別於17:24:42與17:24:56
自然回到`OK`，DQ全程為`OK`。不得在事件仍位於觀察窗時手動把alarm設回`OK`來掩蓋訊號。

PR [#257](https://github.com/FPI-TW/findb/pull/257) 合併後，2026-09-15由乾淨且與
`origin/main`一致的merge SHA `5a7f6c74ab8e972b9a798026a9f37a3c7523b18b`執行fresh saved plan。
Plan為4 create、5 in-place update、0 destroy且無replacement；apply結果為4 added、4 changed、
0 destroyed，另一個plan-time IAM policy update在apply重算後無需寫入。FinDB與Fetcher association
均更新至version 5並成功；後續SSM commands
`23d84369-59d4-44fe-8070-3ac0c12f8584`（FinDB）與
`c8d5562d-ba11-4d83-bb87-35002ed287f0`（Fetcher）再次執行publisher，均為`Success`／exit 0／
stderr空白，輸出分別保存於既有KMS-encrypted log groups。相鄰兩個五分鐘bucket的
`TLSCertificateDaysRemaining`為`71.33820040579862`與`71.33503951233797`天，三個
`DockerRuntimeSecurityHealthy` series兩輪均為`1`。四個新alarm使用2/2個五分鐘週期並以missing data
為breaching，健康評估均為`OK`；全體inventory後驗為50/50 `OK`、0 `ALARM`、0
`INSUFFICIENT_DATA`。這是正常路徑與fail-closed設定的live驗收，不宣稱曾將真實憑證推近到期或
弱化運行中container來做故障注入；既有SNS synthetic notification evidence仍獨立有效。

## Active-feed evidence and anomaly calibration

`infra/acceptance/collect_native_feed_evidence.py` 以明確的 environment 與 trade date 收集共用 catalog 的五條日線 feeds；FinLab 的四條盤中 feed 存的是 Canonical R2 物件，這份取樣尚未涵蓋。舊五條 feed／固定商品的三個 CLI 已停用；其純函式
保留作投影與有界 SSM transport 共用及回歸測試，不再作現行 native 驗收入口。

```bash
AWS_PROFILE=staging python3 infra/acceptance/collect_native_feed_evidence.py \
  --environment staging --trade-date YYYY-MM-DD \
  --findb-instance-id BACKEND_INSTANCE --fetcher-instance-id FETCHER_INSTANCE \
  --output /private/tmp/native-staging-YYYY-MM-DD.json
```

執行前核對兩台 instance 與 accepted release／實際 image digests，將該核對紀錄一起保存。
工具先核對 bootstrap account；host probe 再核對 runtime environment 與 checkpoint profile。
Runner 只取得非秘密證據；應用憑證留在既有 container。SSM stdout 使用有界 gzip 分塊、checksum、
nonce 與讀取後清理；輸出檔使用 exclusive create 與 0600，不覆蓋先前證據。

Backend 以 read-only repeatable-read transaction 取得 plan 與持久化 member evidence，交叉核對
Source accepted／duplicate 202、raw、run、published outbox、completed job、無 DQ error 與
非零 canonical。Minute 另要求該 run 所屬 sequenced snapshot 完整；Serve HTTP 回應需包含與
canonical 相同的公開投影。historical 回補等後續寫入更新 canonical 的最新 run_id 不會抹除原 plan 證據。

Fetcher 以唯讀 SQLite 核對凍結 plan hash、work member、receipt、prepared body checksum、
Source request checksum 及 Raw R2 reference；從既有 provider container 有界 GET 並核對實際 bytes
SHA-256。此工具不呼叫 provider、不建立 plan、不改首次日期、prepared bodies、quota 或 controls。
Shared account governor 的 recent operations、official usage 與 unknown／armed liabilities 另列，
不得將缺少 usage 解讀為零用量，也不得抹除既有 debt 以通過驗收。

每條 feed 至少有一筆真實非零資料，且該 plan 全部 expected 成員已有 data／有證據的 no_data 或屬於 unavailable，
missing／blocked 為零、Fetcher 工作全部完成，才通過。五條日線 feeds 全數通過才可將 staging native 結果用於
production promotion 決策；all-no_data、未到排程時間、未建立 plan、空批次、quota failure 與部署
健康成功皆不能替代。Production 使用同工具與 `--environment production`（`--profile` 只接受且預設
`full_market`）；先完成 staging Full native 驗收，再依部署 runbook promotion 相同 digests。工具的 passed 只代表
所觀察日期的資料鏈證據，不自動授權 promotion，也不取代 release、governor 與 R2 retention 設定核對。

2026-10-15 staging 診斷 prefix `acceptance/raw_lock_probe/` 已設 7 天 bucket lock；真實重複
conditional PUT 回傳 409 後 GET 比對相同 58 bytes 成功，直接覆寫以明確
`ObjectLockedByBucketPolicy` 拒絕。這只證明該診斷物件的鎖定與重試；不代表 staging 全 bucket
已套保留規則，也不代表五條 active native feeds 已通過。期限依 Cloudflare policy 畫面獨立核對。

`infra/acceptance/calibrate_staging_provider_alerts.py` is staging-only. It
uses a retained real Twelve Data request, generates fresh bounded request and
idempotency keys, and exercises missing-required-field and empty-snapshot
outcomes without calling the provider or changing scheduler state. The empty
warning run is excluded from pass-only delivery-policy baselines. Preserve its
attempt/run IDs in the live acceptance record; do not reuse this tool in
production.

Controlled tests使`findb-staging-findb-disk-used`與
`findb-staging-fetcher-deployment-failed`分別完成`OK -> ALARM -> OK`；SNS delivery metrics
記錄delivery且failed為0。這證明periodic與sparse custom alarm可抵達既有SNS topic；因本次未取得兩封
custom synthetic email的獨立收件確認，端到端inbox證據仍沿用前述native alarm測試，不把SNS delivery
metrics單獨描述為custom email收件證據。

The SNS topic is KMS encrypted at rest and has no public allow statement. Its
topic policy gives the account root only a small enumerated set of topic and
subscription lifecycle actions—never `sns:Publish`—and permits the CloudWatch
service to publish only from the exact declared alarm ARNs in the exact source
account. Explicit deny statements reject direct/non-CloudWatch publishing,
missing or incorrect source accounts, and missing or unexpected source alarm
ARNs, so an account identity policy cannot bypass that provenance model. A
separate deny rejects insecure SNS API transport. Its KMS key permits the SNS
service only for this topic's encryption context and permits CloudWatch alarm
publishers only from the same exact ARNs and account. The ARNs are
deterministically derived in local IaC values, so these restrictive policies
can exist before the subscription and alarms are created without a dependency
cycle. Email is the only declared subscription protocol; SNS manages encrypted
HTTPS transport to its email delivery infrastructure.

## Applying monitoring changes

Do not run this from a pull-request plan identity. That role is intentionally
read-only except for the native remote-state lockfile; it has no permission to
create or alter monitoring resources.

These steps use the staging root. For production, follow the init/plan/apply
commands in [production.md 日常 plan／apply](production.md#日常-planapply);
its backend is fully pinned and its tracked tfvars already holds the real values.

1. Review the configuration in a clean checkout at the approved commit. Copy
   `infra/tofu/staging/terraform.tfvars.example` to an ignored local
   `terraform.tfvars`, replace `operational_alert_email` with the on-call
   inbox, and do not commit the contact value. The tracked placeholder remains
   for PR refresh plans.
2. Confirm the account, region, existing EC2 IDs, `fin-db` identifier, current
   instance profiles, SSM Online state, and healthy baseline metrics from a
   read-only inventory.
3. From a separately authorized apply identity, initialize the reviewed remote
   backend and create a fresh saved plan after the exact commit reaches
   protected `main`. Review every action against the approved change. Any
   unexpected replacement or destroy, or any EC2, RDS, VPC, security group,
   volume, runtime-secret, or unrelated resource mutation is a no-go.
   The read-only plan role scopes CloudWatch alarm refresh to the deterministic
   `findb-staging-*` alarm ARN prefix. This bounded prefix is intentional: listing
   every custom alarm ARN for both metadata and tag refresh exceeds IAM's
   aggregate inline role-policy size limit. Log-group tag refresh is bounded the
   same way, to the `/findb/staging/` log-group prefix, and secret metadata refresh
   to the `findb/staging/*` secret-name prefix: with exact secret ARNs the policy
   reached the limit when the HKEX source secret was added. Check the size of
   `staging-infra-plan-read-only` before adding any statement or resource to it.
   When a developer explicitly allows it, a bounded `-target` apply from the
   reviewed pull-request head may run before merge, for example to repair the
   plan role so the required CI plan can pass; follow
   [infra/tofu/README.md](../../infra/tofu/README.md) and still apply the full
   fresh plan from `main` after merge.
4. Apply only that reviewed fresh plan. Confirm both associations succeed,
   wait for two five-minute datapoints, verify every non-sparse alarm settles
   to `OK`, and retain the apply and association records. A breaching or
   missing baseline is a no-go for synthetic notification testing.

## Controlled recipient replacement

`operational_alert_email` deliberately has `ignore_changes = [endpoint]` so
the real state-held recipient is not replaced by the PR placeholder. Do not
remove that lifecycle rule or edit a tracked tfvars file to rotate a recipient.
Replacing a recipient is a deliberate subscription replacement and can cause a
brief notification gap:

1. Obtain change approval and prepare an ignored local tfvars file containing
   the new real recipient; do not put it in command arguments, Git, shared
   shell history, or the change record.
2. With the separately authorized apply identity, create and review a fresh
   plan that explicitly requests replacement:

   ```bash
   tofu -chdir=infra/tofu/staging plan \
     -var-file=terraform.tfvars \
     -replace='aws_sns_topic_subscription.operational_alert_email' \
     -out=recipient-replacement.plan
   ```

   Confirm the only intended replacement is the email subscription; the KMS
   key, topic, topic policy, and all declared alarms must remain unchanged.
3. Apply that reviewed plan from the same approved environment, accept the new
   SNS confirmation email, and repeat the live synthetic confirmation below.
   Record only non-contact evidence (UTC time, subscription confirmation,
   message IDs, and operator) in the change record.

## Confirm and exercise notification delivery

Staging notifications are disabled (see Environment parity). While they are,
`set-alarm-state` still changes the alarm state but sends no email; set
`alarm_notifications_enabled = true` and apply before a delivery test, then set it
back to `false` and apply again.

After an SNS email subscription is created, its status is `PendingConfirmation`
until the inbox owner selects Amazon SNS's confirmation link. Do not treat the
topic as an active paging path before checking the subscription is confirmed.

Use an operator identity with separately approved `cloudwatch:SetAlarmState`
permission. Substitute one actual declared alarm name; do not place it in
shell history shared with unrelated operators. Direct SNS `Publish` is not a
supported synthetic test: the topic policy deliberately allows only
CloudWatch to publish from the exact declared alarm ARNs.

```bash
aws cloudwatch set-alarm-state \
  --region ap-southeast-1 \
  --alarm-name 'findb-staging-findb-status-check-failed' \
  --state-value ALARM \
  --state-reason 'Synthetic operator notification test; no service fault.'
```

Verify receipt of the alarm notification at the confirmed inbox and record UTC
time, message ID, topic ARN, alarm name, and operator. `set-alarm-state`
validates that the selected alarm action can publish to the encrypted topic and
that SNS can deliver to the confirmed inbox. This supported end-to-end
synthetic test does not validate a real EC2 or RDS failure mode.

Immediately reset the synthetic alarm so it cannot obscure later incidents:

```bash
aws cloudwatch set-alarm-state \
  --region ap-southeast-1 \
  --alarm-name 'findb-staging-findb-status-check-failed' \
  --state-value OK \
  --state-reason 'Synthetic operator notification test complete; reset to OK.'
```

Then inspect the alarm history and inbox for the reset transition. Do not
delete the topic, KMS key, subscription, or alarms as test cleanup; they are
the persistent operating control. If an incorrect subscription was applied,
use the controlled recipient replacement procedure above and reconfirm the
replacement. If the runbook test must be repeated, use a clearly labelled
synthetic reason and reset the selected alarm to `OK` again.

## Fetcher container logs

The long-running Fetcher containers (`findb-full-market-*` and `findb-historical-*`)
send their output to one CloudWatch log group per environment,
`/findb/<environment>/fetcher/containers`, with one stream per container name.
The stream belongs to the name, not to the container, so the output from before a
deployment stays readable after the deployment replaces the container.

- The Docker daemon ships the output with the Fetcher instance role
  (`logs:CreateLogStream` and `logs:PutLogEvents` on that group only). Retention
  is 90 days in production and `ssm_log_retention_days` in staging; both groups
  use the environment's existing KMS key for logs.
- Shipping is non-blocking. A container start or a log write never waits for
  CloudWatch; while CloudWatch is unreachable, or before the log group and
  permission exist, the daemon keeps retrying and holds up to 4 MB in memory per
  container, dropping the oldest lines beyond that. No alarm watches this path:
  check `journalctl -u docker` on the host for `awslogs` errors when a stream
  stops advancing.
- `docker logs <container>` still works from the daemon's local cache
  (10 MB × 3 files per container), but only for the current container.
- Preflight and bootstrap containers (`--check`, `--require-stopped`,
  `--initialize-state`) run with `--rm` and are not shipped; their result is in
  the SSM command output.
- The stream carries what the Fetcher prints: health lines, `delivery_timing`,
  retention and quota diagnostics, all as bounded names, counts and identifiers.
  Provider SDK child processes have no stdout or stderr, credentials travel in
  headers rather than URLs, and both long-running entrypoints report an
  unexpected failure by exception class instead of a traceback, so no token,
  credential or provider message reaches the stream.

Reading one container's recent output:

```bash
aws logs tail /findb/production/fetcher/containers \
  --log-stream-names findb-full-market-finlab --since 2h
```

The log group and the instance-role statement are OpenTofu resources and are
applied by the operator with the usual plan/apply procedure. The deployment
script change is safe to deploy before or after that apply: before it, the
containers run normally and only the local cache has the output.

## Coverage gaps and cost / retention caveats

The applied custom coverage includes disk/inode use, required container
health/restart count, Fetcher runtime-security contracts, RabbitMQ local
disk/memory alarms, persisted scheduler heartbeat age, deployment failure,
RDS backup lag, active-feed ingestion/DQ anomalies, and public TLS certificate
expiry. The certificate probe uses the default trust store and SNI/hostname
verification, reads `notAfter`, and emits days remaining; query or verification
failure emits no healthy datum, so the alarm's breaching missing-data policy
fails closed. Queue-depth trends, broader market-data freshness policy, and
other log-derived monitoring remain out of scope. These remaining domains must
not be inferred from the healthy alarm set.

The two current root volumes have been replaced with encrypted volumes, the
RDS restore rehearsal and SSH-ingress removal have also been completed; their
2026-09-01 to 2026-09-03 live records were removed from `deployment.md` and are
traceable through Git history.
A one-time encrypted migration and a recurring backup chain are separate
controls; migration or backup chain evidence must remain distinct. Daily DLM policy
`policy-0d0a29c9e19f6323e` was created for the two exact current root volumes and immediate encrypted
snapshots completed. The 2026-09-08 live check found the policy in `ERROR` because copied source-volume
tags and schedule `TagsToAdd` both contained `Purpose`. The schedule-only key was changed to
`BackupPurpose`; a guarded zero-delete OpenTofu plan applied one in-place update, and AWS now reports the
policy as `ENABLED`. The DLM policy-health metric/alarm was then added with disabled, error, query-failure,
and missing-data behavior failing closed. The 2026-09-14 readback confirmed at least five distinct
dual-volume scheduled cycles through 2026-09-13, with five completed, encrypted, correctly tagged
recovery points per volume; the first two distinct cycles and recurring backup-chain acceptance are
therefore complete. Fetcher SQLite recovery, RabbitMQ rebuild from PostgreSQL,
different-digest rollback, and schema-rejection rehearsal completed on 2026-09-03; exact evidence is
in the linked deployment record. SSH ingress/recovery-key retirement was also completed: the matching host keys and both EC2
key-pair resources are absent, while unit-specific Session Manager break-glass
sessions and CloudTrail audit events were verified. HA and production recovery
remain separate scopes and must not be inferred from the staging controls.

AWS charges can arise from CloudWatch alarm evaluation, SNS publishes/email
notifications, and customer-managed KMS key/API use. CloudWatch native metric
retention is controlled by AWS service behavior rather than this stack; this
slice creates no custom metric retention policy. SNS does not provide a
durable incident archive in this configuration. Keep the existing SSM
CloudWatch Logs retention policy separate from these alarms. The Fetcher
container log group adds CloudWatch Logs ingestion and storage charges in
proportion to what the containers print. Custom metric
retention follows the CloudWatch service lifecycle; the stack does not create
a separate retention resource. Retain
operator test evidence according to the project's change/audit practice.

## Full-market monitoring acceptance

Full-market monitoring 使用 durable daily plan，將 universe／release、expected、data、no_data、
missing、blocked、deadline 與 gap reason 分開呈現。Staging Full metrics 與
staging 原生告警不證明 production 範圍已上線；未執行 external capability 與實際 daily-plan coverage 驗證 前，不
宣稱全市場健康或 production coverage 完成。

每個交易日核對 Source plan summary 與 canonical lineage；每條 feed 都在排程開始後 12 小時截止
（換算台北時間為次日 05:00 至 20:30，逐 feed 見 [Catalog 排程與 frozen deadline](full_market.md#catalog-排程與-frozen-deadline)）。晚到資料可供查詢但須保留遲到紀錄；停牌／無成交的 no_data
必須有 durable official/provider evidence。Quota、entitlement、mapping、source error 形成
blocked；空 response 與缺結果不能歸為 no_data。

Missing-delivery scan 只對 `full_market` scheduler control 為 `desired_state=running`、
未 retired 時建立或刷新告警。Control 停止、退役或不存在時，既有同 dataset／provider
open alerts 以 `resolution.code=SCHEDULER_STOPPED` 關閉；control 恢復 running 後，下一次掃描對仍未完成的
plan 重開告警。已發布日曆標示休市、而且從沒有寫入的 `planned` plan 不算應有資料，告警以
`SKIPPED_CALENDAR`（`reason = closed_day_unwritten_plan`）關閉，見 [full_market.md](full_market.md)。掃描必須在 `DELIVERY_MONITOR_TIMEOUT_SECONDS` 內做完所有 dataset，超時時已 commit 的 dataset
保留、其餘這一輪不掃描，所以 dispatcher log 出現 `scan timed out` 時，open 告警數不代表資料完整。Pilot alerts 已由退役 migration 刪除，
只因舊 server default 標為 pilot 的 legacy alerts 改標 `full_market`。

Registry scope 不足以維持監控：provider／dataset 不在 `backend/configs/provider_catalog.v1.json`
時，Fetcher 不會為其建立 plan，scan 不建立或刷新告警，即使 scheduler 仍為 running；既有 open
alerts 保留原 details 並以 `resolution.code=FEED_RETIRED` 關閉，後續掃描不重開。Twelve Data
港股已從 registry scope 移除，既有 open alerts 由 migration 以同一 code 關閉；歷史紀錄的
`PROVIDER_RETIRED` 不再新增。

TAIFEX `tw_futures_eod` 在交易日的交付截止後仍沒有 plan、沒有同日 published universe，且已有
同日 candidate 時，既有 missing-delivery alert 使用專用 `details.code=DATED_UNIVERSE_PENDING`。
Details 保存截止時間、等待秒數、候選總數、最舊候選時間及最多 20 個最新 release IDs，讓
Dashboard 明確提示先審核候選。尚無候選時維持一般
`FULL_MARKET_INCOMPLETE`；同日 release 發布並建立、完成 plan 後，沿用既有完整性規則結清告警。

Runtime recovery 另外檢查 shared quota reservation、prepared raw checksum、provider-scoped
checkpoint 與 request identity。五個 provider credentials 保持隔離；不記錄 keys、tokens、
presigned URLs 或 provider request secrets。每個 rollout stage 保存 actual exchange
open day 的準時 complete 證據，包括市場日曆 revision、universe digest、deadline 與 Serve
查詢結果。這些證據須由實際運行產生，unit tests 與 IaC validation 不取代。
