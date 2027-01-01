# Staging Native Monitoring Runbook

## Scope and current evidence boundary

`infra/tofu/staging/monitoring.tf` declares the control-plane baseline:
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
subscription is confirmed, or an alert can be delivered; those need the separate
live records described in [Evidence levels](#evidence-levels). Keep the safety
distinction explicit: **IaC declarations, not live-apply or delivery evidence**,
are all that repository source alone can prove.

## Normalization sampling

The FinDB host in both environments has a separate sampler declared in the metric
publisher association. It installs `infra/monitoring/normalization_metrics.py` and
`findb-normalization-metrics.timer`. The timer starts a bounded oneshot at each UTC minute.
The existing five-minute publisher, its alarms and the provider schedules keep their cadence.
No notification action is attached to the new metrics.

Use `FinDB/Staging` or `FinDB/Production` with `DeploymentUnit=findb` and the exact
`Resource` below. One PutMetricData call batches the minute's samples with their own
timestamps. The worker and broker are sampled at seconds 0, 15, 30 and 45, sequentially
within each sample. The remaining probes run once per minute.

| Resource | Metrics | Interpretation |
| --- | --- | --- |
| `findb-worker` | `WorkerCPUPercent`, `WorkerMemoryBytes` | Docker stats. One logical CPU is 100%. Memory is Docker's displayed usage converted to bytes |
| `findb-rabbitmq` | `NormalizationReady`, `NormalizationUnacked`, `NormalizationDLQDepth` | Passive management API counts for the normalization queue and its DLQ. Use Maximum for peaks |
| `normalization-outbox` | `NormalizationUnpublished`, `NormalizationOldestWaitSeconds` | Pending or publishing, including delayed deliveries. The existing outbox alarm still uses the Admin health response |
| `normalization-daily`, `normalization-historical`, `normalization-other` | `NormalizationWaiting`, `NormalizationOldestWaitSeconds` | Queued and retrying jobs since creation, including backoff. Kind comes from the work receipt. Maintenance, reruns and missing receipts group under other |
| Same three work groups | `NormalizationFirstStarts`, `NormalizationWaitP95`, `NormalizationWaitMax` | First starts only. Milliseconds from job creation until first processing, including publication and lock acquisition |
| `findb-worker` | `NormalizationConnectP95`, `NormalizationLockP95`, `NormalizationLockDeferrals` | Time from delivery entry through connection checkout (including the liveness check on reuse), then the advisory lock operation including transaction overhead, in ms. Lock samples include actual deferrals. A stale duplicate adds no deferral |
| `findb-worker` | `NormalizationSettlements` | Count of committed deliveries with both settlement timings in the minute the worker logged completion. A delivery may have started in an earlier minute |
| `findb-worker` | `NormalizationSummaryP95`, `NormalizationSummaryMax`, `NormalizationCommitP95`, `NormalizationCommitMax` | Per-minute p95 and maximum in ms for summary and alert processing, then the terminal session commit. Use Maximum to spot isolated stalls |
| `findb-nginx` | `ServeRequests`, `ServeRequestP95` | Request count and nginx total request time in ms for the /api/v1/serve/ prefix across HTTP statuses |
| `host` | `NormalizationSamplerSuccess` | 1 when probes succeeded, 0 on partial failure. Missing samples can indicate a stopped timer or failed publication |

The DB probe runs read-only with a two-second statement timeout. Broker credentials stay
in the dispatcher container. The host reads a bounded window of local worker and nginx logs.
Only numeric aggregates and fixed dimensions go to CloudWatch. Each log window covers the
previous completed UTC minute, timestamped at its start. Above 10,000 lines the probe
reports failure instead of publishing a partial percentile. No matching events give no
latency datum. Minute p95 uses nearest rank. Recompute longer intervals from individual
events, since an average of minute percentiles is misleading.

For a slow first start, compare outbox age, broker ready, unacked, connection and lock
times. DB waiting overlaps the first three stages. Do not add those counts. Correlate
the worker's `Normalization started` and `Normalization settled` lines by delivery_id.
Use `entered_at` with the matching outbox publication for the pre-worker interval,
`before_lock_ms` from entry through pre-lock checks (including connect), `lock_ms`
for acquisition, and `normalize_ms`, `settle_ms`, `cleanup_ms` for completion.
The existing `settle_ms` runs from the end of normalization through the terminal commit.
The same line splits it into three consecutive intervals, rounded independently to 0.1 ms.

- `settle_prepare_ms` covers updating the job and run state in memory.
- `summary_ms` measures `settle_run_summaries()`, including plan refresh, any missing-delivery alert resolution and ORM flushes during this call.
- `commit_ms` measures `AsyncSession.commit()`, including any pending flush and the database round trip.

Post-commit cleanup and advisory unlock are outside the total. To investigate a spike,
compare the fields on the same delivery. The two minute maxima can come from different
deliveries. An older worker or a failed commit supplies no split sample.
Compare host CPU, RDS connections and CPU credits for the same window.

After reviewed IaC apply, check `systemctl is-active findb-normalization-metrics.timer`
and `journalctl -u findb-normalization-metrics.service --since "10 minutes ago"`.
Verify four samples per full minute, sampler success, and zero or positive DB counts.
After the updated worker rolls out, verify timing data against actual starts and an
idle window. An older worker supplies no start timing. Check staging with a single
provider before production. To withdraw sampling, remove the installation from the
association and disable the timer on the host. Reverting installation alone leaves
the local timer running.

## Active-feed coverage

Active ingestion failure metrics cover every `active` feed of the provider catalog,
read from the Backend inside `findb-ingest` on each run, so a new provider or feed
is covered without editing the collector (#725). The retired Shioaji minute datasets stay
queryable and do not generate new missing-delivery alerts. Cloud resources change
only after the reviewed IaC plan is applied.

## Fetcher consumer inventory

Fetcher container and scheduler alarm identities derive from the generated
`infra/deploy/generated/provider_inventory.v1.json`; neither OpenTofu root nor the
collector hand-maintains current consumer names.

- Both `monitoring.tf` roots read the inventory with `jsondecode(file(...))`. Every
  `consumers[].name` (currently the 18 `findb-full-market-*` and `findb-historical-*`
  consumers of the eight providers, including FinLab's `intraday` lane) gets health,
  restart and runtime-security alarms. Every `providers[]` entry gets heartbeat and freshness alarms for its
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
  policy (the standard CI plan permits no deletes). They have no notification actions,
  `notBreaching` missing data and `RuntimeStatus=retired`. The collector no longer
  publishes them, so they settle to `OK`. Physically deleting them needs a separately
  approved retirement plan.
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

## Evidence levels

`/findb/staging/findb/ssm` and `/findb/staging/fetcher/ssm` are KMS-encrypted with
30-day retention. The staging topic uses the customer-managed KMS key behind
`alias/findb-staging-operational-alerts`.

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
| Dispatcher | `OutboxOldestUnpublishedAgeSeconds`, the age of the oldest unpublished normalization outbox row, `>= 600` seconds for 2 × 5 minutes; and a `findb-dispatcher` restart count `>= 1`. The dispatcher can stop publishing while its container stays healthy (#894), and it exits on purpose when its publish loop stalls, so one restart is reported where the other containers wait for three. An empty outbox publishes zero; a failed queue-health query publishes no datum and is not breaching, because the collector-success alarm covers it |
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
| Invalid credentials | Rejected Source, Serve, or Admin credential log events `>= 1` in the overlapping ten-minute window; nginx refuses the retired `tw-updater/` client on `POST /api/v1/admin/instrument-cache/refresh` before the Backend, so its daily call is only in the nginx access log |
| Fetcher local SQLite size | `LocalStateLargestFileBytes`, the largest local SQLite file with its write-ahead log, `>= 2 GiB` for 2 × 5 minutes; the root disk alarm covers free space for SQLite and Docker images together |
| Fetcher local SQLite locks and errors | Member diagnostics in the Full and historical checkpoints within the overlapping ten-minute window: `LocalStateBusyDiagnostics` (`local_state_busy`, a file locked past its 30-second wait) `>= 1`, and `LocalStateErrorDiagnostics` (`exception:OperationalError` or `exception:DatabaseError`) `>= 1` |
| Staging CD | A failed or cancelled protected-`main` build/deploy publishes one sparse `DeploymentFailure` datum |

The collector reads scheduler heartbeat ages and the outbox age through the local
authenticated FinDB Admin endpoints from inside `findb-ingest`; the credential never crosses
the container boundary or enters metric dimensions/output. It reads only
Docker state, root filesystem counters, RabbitMQ local alarm flags, scheduler
keys/ages, the oldest unpublished outbox age, bounded active-feed aggregate counts,
aggregate DB integrity counts,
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

The thresholds and evaluation settings are fixed-by-validation variables in
`infra/tofu/staging/variables.tf`; changing them requires a reviewed IaC
change. FinDB container sets are explicit in source and Fetcher sets come from the
generated provider inventory; there
are no per-queue, per-symbol, per-request, or other unbounded dimensions.

Do not manually set an alarm back to `OK` while its event is still inside the
observation window to hide the signal; let the next datum return it to `OK`.

## Active-feed evidence and anomaly calibration

`infra/acceptance/collect_native_feed_evidence.py` 以明確的 environment 與 trade date 收集共用 catalog 中有
acquisition 且有 table-backed 讀取模型的 feeds（`native_feed_evidence.sampled_feed()`，目前十條日線與 FinLab 四條盤中 feeds，
盤中以索引列取樣，規則見[測試指南](testing.md)）；
兩條每日面板表 feed（Canonical R2 物件）、HKEX 官方行情、三大法人表、HSIL 參考資料與 FMP 美股分割與股息行事曆尚未涵蓋。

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
非零 canonical；Serve HTTP 回應需包含與 canonical 相同的公開投影。historical 回補等後續寫入更新 canonical 的最新 run_id 不會抹除原 plan 證據。

Fetcher 以唯讀 SQLite 核對凍結 plan hash、work member、receipt、prepared body checksum、
Source request checksum 及 Raw R2 reference；從既有 provider container 有界 GET 並核對實際 bytes
SHA-256。此工具不呼叫 provider、不建立 plan、不改首次日期、prepared bodies、quota 或 controls。
Shared account governor 的 recent operations、official usage 與 unknown／armed liabilities 另列，
不得將缺少 usage 解讀為零用量，也不得抹除既有 debt 以通過驗收。

每條 feed 至少有一筆真實非零資料，且該 plan 全部 expected 成員已有 data／有證據的 no_data 或屬於 unavailable，
missing／blocked 為零、Fetcher 工作全部完成，才通過。取樣的 feeds 全數通過才可將 staging native 結果用於
production promotion 決策；all-no_data、未到排程時間、未建立 plan、空批次、quota failure 與部署
健康成功皆不能替代。Production 使用同工具與 `--environment production`（`--profile` 只接受且預設
`full_market`）；先完成 staging Full native 驗收，再依部署 runbook promotion 相同 digests。工具的 passed 只代表
所觀察日期的資料鏈證據，不自動授權 promotion，也不取代 release、governor 與 R2 retention 設定核對。

Staging 的 7 天 bucket lock 只套用於診斷 prefix `acceptance/raw_lock_probe/`，不代表 staging 全 bucket
已套保留規則；期限依 Cloudflare policy 畫面獨立核對。

`infra/acceptance/calibrate_staging_provider_alerts.py` is staging-only. It
uses a retained real Twelve Data request, generates fresh bounded request and
idempotency keys, and exercises missing-required-field and empty-snapshot
outcomes without calling the provider or changing scheduler state. The empty
warning run is excluded from pass-only delivery-policy baselines. Preserve its
attempt/run IDs in the change record; do not reuse this tool in production.
SNS delivery metrics alone are not inbox-receipt evidence for a custom alarm.

The SNS topic is KMS encrypted at rest and has no public allow statement. Its
topic policy gives the account root only a small enumerated set of topic and
subscription lifecycle actions—never `sns:Publish`—and permits the CloudWatch
service to publish only from the exact declared alarm ARNs in the exact source
account. Explicit deny statements reject direct/non-CloudWatch publishing,
missing or incorrect source accounts, and missing or unexpected source alarm
ARNs, so an account identity policy cannot bypass that provenance model. The
exact list appears in the topic policy once, in that deny: a topic policy is
limited to 30 KB and the list stopped fitting twice when the FMP equity lane
added six alarms (#932), so the allow statement names the `findb-staging-*`
alarm prefix and the deny narrows it to the declared alarms. A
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

A one-time encrypted migration and a recurring backup chain are separate
controls; their evidence must remain distinct. A daily DLM policy snapshots the staging
root volumes; its policy-health metric/alarm fails closed on a disabled or error policy,
query failure or missing data, but does not prove that a snapshot is usable. Copied
source-volume tags and the schedule's `TagsToAdd` must not share a key (a shared
`Purpose` key once put the policy in `ERROR`; the schedule uses `BackupPurpose`).
HA and production recovery are separate scopes and must not be inferred from the
staging controls.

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
missing、blocked、deadline 與 gap reason 分開呈現。Staging Full metrics 與 staging 原生告警不證明
production 的狀態；全市場健康以各環境實際 daily-plan coverage 判定。

每個交易日核對 Source plan summary 與 canonical lineage；每條 feed 都在排程開始後 6 小時截止
（逐 feed 的台北時間見 [Catalog 排程與 frozen deadline](full_market.md#catalog-排程與-frozen-deadline)）。晚到資料可供查詢但須保留遲到紀錄；停牌／無成交的 no_data
必須有 durable official/provider evidence。Quota、entitlement、mapping、source error 形成
blocked；空 response 與缺結果不能歸為 no_data。

FMP 美股個股的 daily plan 到期後尚有缺漏時，等台北次日 18:00 的 Twelve Data 補缺結算後再告警。等待期間仍需檢查補缺建立失敗紀錄及佇列健康。補缺結算後缺口不超過預期成員數的 1% 時不告警，已開的告警以 `WITHIN_GAP_TOLERANCE` 關閉，缺口仍列在 plan summary，見 [full_market.md](full_market.md#每個交易日的流程)。FMP 港股個股日線的門檻是 2.5%，在 T+3 不再暫緩告警之後判定，見 [hkex.md](hkex.md#t3-缺漏告警)。

Missing-delivery scan 只對 `full_market` scheduler control 為 `desired_state=running`、
未 retired 時建立或刷新告警。Control 停止、退役或不存在時，既有同 dataset／provider
open alerts 以 `resolution.code=SCHEDULER_STOPPED` 關閉；control 恢復 running 後，下一次掃描對仍未完成的
plan 重開告警。已發布日曆標示休市、而且從沒有寫入的 `planned` plan 不算應有資料，告警以
`SKIPPED_CALENDAR`（`reason = closed_day_unwritten_plan`）關閉，見 [full_market.md](full_market.md)。
首日以後沒有 daily plan 的交易日，過了截止仍以 `FULL_MARKET_INCOMPLETE` 告警並累計
`consecutive_unplanned_days`；但若該 provider 已有這一天完成的回補交付（不屬於任何 plan、非 rerun、
全部列成功；`sequenced_snapshot` 為完整的序列組），就視為完成並關閉告警，不再重開，也不計入連續天數。
首日以 dataset 為單位，換過 provider 的 dataset（例如 `hk_equity_eod` 由 Twelve Data 改為 FactSet）在新
provider 第一份 plan 之前的日期，就靠回補交付結清。掃描必須在 `DELIVERY_MONITOR_TIMEOUT_SECONDS` 內做完所有 dataset，超時時已 commit 的 dataset
保留、其餘這一輪不掃描，所以 dispatcher log 出現 `scan timed out` 時，open 告警數不代表資料完整。

Registry scope 不足以維持監控：provider／dataset 不在 `backend/configs/provider_catalog.v1.json`
時，Fetcher 不會為其建立 plan，scan 不建立或刷新告警，即使 scheduler 仍為 running；既有 open
alerts 保留原 details 並以 `resolution.code=FEED_RETIRED` 關閉，後續掃描不重開。歷史紀錄的
`PROVIDER_RETIRED` 不再新增。

TAIFEX `tw_futures_eod` 在交易日的交付截止後仍沒有 plan、沒有同日 published universe，且已有
同日 candidate 時，既有 missing-delivery alert 使用專用 `details.code=DATED_UNIVERSE_PENDING`。
Details 保存截止時間、等待秒數、候選總數、最舊候選時間及最多 20 個最新 release IDs，讓
Dashboard 明確提示先審核候選。尚無候選時維持一般
`FULL_MARKET_INCOMPLETE`；同日 release 發布並建立、完成 plan 後，沿用既有完整性規則結清告警。

Runtime recovery 另外檢查 shared quota reservation、prepared raw checksum、provider-scoped
checkpoint 與 request identity。各 provider credentials 保持隔離；不記錄 keys、tokens、
presigned URLs 或 provider request secrets。每個 rollout stage 保存 actual exchange
open day 的準時 complete 證據，包括市場日曆 revision、universe digest、deadline 與 Serve
查詢結果。這些證據須由實際運行產生，unit tests 與 IaC validation 不取代。
