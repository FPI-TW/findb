resource "aws_sns_topic" "operations" {
  name              = "findb-production-operational-alerts"
  kms_master_key_id = aws_kms_key.logs.id
  tags = merge(local.common_tags, {
    DeploymentUnit = "monitoring"
  })
}
resource "aws_sns_topic_subscription" "email" {
  topic_arn = aws_sns_topic.operations.arn
  protocol  = "email"
  endpoint  = var.operational_alert_email
}

locals {
  ec2_alarms = {
    for unit in keys(local.units) : unit => {
      instance_id = aws_instance.unit[unit].id, name = "findb-production-${unit}-status-check"
    }

  }
  # Current Fetcher consumers and their Full market controls come only from the
  # generated provider inventory (backend/scripts/export_provider_catalog.py),
  # which the host metric publisher embeds as the same generated block.
  provider_inventory = jsondecode(file("${path.module}/../../deploy/generated/provider_inventory.v1.json"))
  monitored_containers = {
    findb   = toset(["findb-dashboard", "findb-dispatcher", "findb-ingest", "findb-nginx", "findb-rabbitmq", "findb-raw-cleanup", "findb-serve", "findb-worker"])
    fetcher = toset([for consumer in local.provider_inventory.consumers : consumer.name])
  }
  scheduler_keys = toset([for provider in local.provider_inventory.providers : "full_market_${provider}_v1"])
  # Keep existing alarm identities under the standard zero-delete plan policy.
  # Retired resources emit no metrics and have no notification actions; a
  # missing datapoint is not breaching.
  retired_fetcher_containers = toset(["findb-fetcher-finlab-scheduler", "findb-fetcher-scheduler", "findb-fetcher-shioaji-scheduler"])
  retired_scheduler_keys     = toset(["finlab_tw_equity_eod_v1", "shioaji_tw_pilot_v1", "twelve_data_us_common_stocks_daily_v1"])
  retired_alarm_resources    = setunion(local.retired_fetcher_containers, local.retired_scheduler_keys)
  retained_alarm_containers = merge(local.monitored_containers, {
    fetcher = setunion(local.monitored_containers.fetcher, local.retired_fetcher_containers)
  })
  retained_alarm_scheduler_keys = setunion(local.scheduler_keys, local.retired_scheduler_keys)

  # Every entry states its own evaluation rule. The rules match the staging
  # stack; backend/tests/test_monitoring_alarm_parity.py holds the contract and
  # the reviewed differences. An event counter that publishes zero each run
  # does not breach on a missing datum, because the collector alarm covers a
  # failed or stopped collector. Scheduler heartbeat and freshness follow the
  # same rule: the collector publishes nothing for a control the Owner stopped,
  # and a failed scheduler query clears CollectorSuccess instead.
  custom_alarms = merge(
    {
      for unit in keys(local.units) : "${unit}_disk" => { unit = unit, metric = "DiskUsedPercent", resource = "/", op = "GreaterThanOrEqualToThreshold", threshold = 85, periods = 2, datapoints = 2, missing = "breaching" }
    },
    {
      for unit in keys(local.units) : "${unit}_inode" => { unit = unit, metric = "InodeUsedPercent", resource = "/", op = "GreaterThanOrEqualToThreshold", threshold = 90, periods = 2, datapoints = 2, missing = "breaching" }
    },
    {
      for unit in keys(local.units) : "${unit}_collector" => { unit = unit, metric = "CollectorSuccess", resource = "host", op = "LessThanThreshold", threshold = 1, periods = 2, datapoints = 2, missing = "breaching" }
    },
    merge([for unit, containers in local.retained_alarm_containers : {
      for container in containers : "${unit}_${container}_health" => { unit = unit, metric = "DockerContainerHealthy", resource = container, op = "LessThanThreshold", threshold = 1, periods = 2, datapoints = 2, missing = "breaching" }
    }]...),
    merge([for unit, containers in local.retained_alarm_containers : {
      for container in containers : "${unit}_${container}_restart" => { unit = unit, metric = "DockerRestartCount", resource = container, op = "GreaterThanOrEqualToThreshold", threshold = 3, periods = 1, datapoints = 1, missing = "notBreaching" }
    }]...),
    {
      for container in local.monitored_containers.fetcher : "fetcher_${container}_runtime_security" => { unit = "fetcher", metric = "DockerRuntimeSecurityHealthy", resource = container, op = "LessThanThreshold", threshold = 1, periods = 2, datapoints = 2, missing = "breaching" }
    },
    {
      for key in local.retained_alarm_scheduler_keys : "scheduler_${key}_heartbeat" => { unit = "fetcher", metric = "SchedulerHeartbeatAgeSeconds", resource = key, op = "GreaterThanOrEqualToThreshold", threshold = 180, periods = 2, datapoints = 2, missing = "notBreaching" }
    },
    {
      for key in local.retained_alarm_scheduler_keys : "scheduler_${key}_freshness" => { unit = "fetcher", metric = "FeedFreshnessHealthy", resource = key, op = "LessThanThreshold", threshold = 1, periods = 2, datapoints = 2, missing = "notBreaching" }
    },
    {
      rabbitmq_disk             = { unit = "findb", metric = "RabbitMQDiskAlarm", resource = "findb-rabbitmq", op = "GreaterThanOrEqualToThreshold", threshold = 1, periods = 1, datapoints = 1, missing = "breaching" }
      rabbitmq_memory           = { unit = "findb", metric = "RabbitMQMemoryAlarm", resource = "findb-rabbitmq", op = "GreaterThanOrEqualToThreshold", threshold = 1, periods = 1, datapoints = 1, missing = "breaching" }
      tls                       = { unit = "findb", metric = "TLSCertificateDaysRemaining", resource = "findb.tingfong.com", op = "LessThanOrEqualToThreshold", threshold = 30, periods = 2, datapoints = 2, missing = "breaching" }
      rds_backup_lag            = { unit = "findb", metric = "RDSBackupLagSeconds", resource = aws_db_instance.production.identifier, op = "GreaterThanOrEqualToThreshold", threshold = 1800, periods = 2, datapoints = 2, missing = "breaching" }
      dlm                       = { unit = "findb", metric = "DLMPolicyHealthy", resource = aws_dlm_lifecycle_policy.root.id, op = "LessThanThreshold", threshold = 1, periods = 2, datapoints = 2, missing = "breaching" }
      rejected_credentials      = { unit = "findb", metric = "InvalidCredentialEvents", resource = "api-credentials", op = "GreaterThanOrEqualToThreshold", threshold = 1, periods = 1, datapoints = 1, missing = "notBreaching" }
      active_feed_rejected      = { unit = "findb", metric = "ActiveFeedRejectedAttempts", resource = "active-feeds", op = "GreaterThanOrEqualToThreshold", threshold = 1, periods = 1, datapoints = 1, missing = "notBreaching" }
      active_feed_empty         = { unit = "findb", metric = "ActiveFeedEmptySnapshots", resource = "active-feeds", op = "GreaterThanOrEqualToThreshold", threshold = 1, periods = 1, datapoints = 1, missing = "notBreaching" }
      active_feed_dq            = { unit = "findb", metric = "ActiveFeedDQErrors", resource = "active-feeds", op = "GreaterThanOrEqualToThreshold", threshold = 1, periods = 1, datapoints = 1, missing = "notBreaching" }
      price_jump_without_split  = { unit = "findb", metric = "PriceJumpWithoutSplitBars", resource = "active-feeds", op = "GreaterThanOrEqualToThreshold", threshold = 21, periods = 1, datapoints = 1, missing = "notBreaching" }
      lineage_orphans           = { unit = "findb", metric = "LineageOrphanRows", resource = "canonical-and-raw", op = "GreaterThanOrEqualToThreshold", threshold = 1, periods = 1, datapoints = 1, missing = "breaching" }
      eod_default_partition     = { unit = "findb", metric = "EODDefaultPartitionRows", resource = "market_data_eod_default", op = "GreaterThanOrEqualToThreshold", threshold = 1, periods = 1, datapoints = 1, missing = "breaching" }
      credential_usage_mismatch = { unit = "findb", metric = "CredentialUsageAggregateMismatches", resource = "api-credentials", op = "GreaterThanOrEqualToThreshold", threshold = 1, periods = 1, datapoints = 1, missing = "breaching" }
    },
    # A dispatcher that stopped publishing (#894). The oldest unpublished outbox
    # row keeps ageing while the container stays healthy; a failed queue-health
    # query clears CollectorSuccess instead. The dispatcher also exits on purpose
    # when its publish loop stalls, so one restart is reported, where the general
    # restart rule waits for a restart loop.
    {
      outbox_age         = { unit = "findb", metric = "OutboxOldestUnpublishedAgeSeconds", resource = "normalization-outbox", op = "GreaterThanOrEqualToThreshold", threshold = 600, periods = 2, datapoints = 2, missing = "notBreaching" }
      dispatcher_restart = { unit = "findb", metric = "DockerRestartCount", resource = "findb-dispatcher", op = "GreaterThanOrEqualToThreshold", threshold = 1, periods = 1, datapoints = 1, missing = "notBreaching" }
    },
    # Local SQLite files of the Fetcher host (#691): the largest file and the
    # member diagnostics for a lock past its wait or another SQLite failure.
    {
      fetcher_local_state_size   = { unit = "fetcher", metric = "LocalStateLargestFileBytes", resource = "local-state", op = "GreaterThanOrEqualToThreshold", threshold = 2147483648, periods = 2, datapoints = 2, missing = "breaching" }
      fetcher_local_state_busy   = { unit = "fetcher", metric = "LocalStateBusyDiagnostics", resource = "local-state", op = "GreaterThanOrEqualToThreshold", threshold = 1, periods = 1, datapoints = 1, missing = "notBreaching" }
      fetcher_local_state_errors = { unit = "fetcher", metric = "LocalStateErrorDiagnostics", resource = "local-state", op = "GreaterThanOrEqualToThreshold", threshold = 1, periods = 1, datapoints = 1, missing = "notBreaching" }
    },
  )
  metric_service = {
    for unit in keys(local.units) : unit => <<-EOT
      [Unit]
      Description=Publish FinDB production operational metrics for ${unit}
      After=docker.service network-online.target

      [Service]
      Type=oneshot
      ExecStart=/usr/bin/python3 /usr/local/lib/findb-monitoring/publish_metrics.py --unit ${unit} --region ${var.aws_region} --namespace FinDB/Production --rds-instance-identifier ${aws_db_instance.production.identifier} --dlm-policy-id ${aws_dlm_lifecycle_policy.root.id} --tls-host findb.tingfong.com
    EOT
  }
  metric_timer = <<-EOT
    [Unit]
    Description=Publish FinDB production metrics every five minutes

    [Timer]
    OnBootSec=1min
    OnUnitActiveSec=5min
    AccuracySec=30s
    Persistent=true
    Unit=findb-production-metric-publisher.service

    [Install]
    WantedBy=timers.target
  EOT
}
resource "aws_cloudwatch_metric_alarm" "ec2" {
  for_each            = local.ec2_alarms
  alarm_name          = each.value.name
  namespace           = "AWS/EC2"
  metric_name         = "StatusCheckFailed"
  statistic           = "Maximum"
  period              = 300
  evaluation_periods  = 2
  datapoints_to_alarm = 2
  threshold           = 1
  comparison_operator = "GreaterThanOrEqualToThreshold"
  treat_missing_data  = "missing"
  dimensions = {
    InstanceId = each.value.instance_id
  }
  alarm_actions = [aws_sns_topic.operations.arn]
  ok_actions    = [aws_sns_topic.operations.arn]
}
resource "aws_cloudwatch_metric_alarm" "ec2_cpu" {
  for_each            = local.ec2_alarms
  alarm_name          = "findb-production-${each.key}-cpu-high"
  namespace           = "AWS/EC2"
  metric_name         = "CPUUtilization"
  statistic           = "Average"
  period              = 300
  evaluation_periods  = 3
  datapoints_to_alarm = 3
  threshold           = 85
  comparison_operator = "GreaterThanOrEqualToThreshold"
  treat_missing_data  = "missing"
  dimensions = {
    InstanceId = each.value.instance_id
  }
  alarm_actions = [aws_sns_topic.operations.arn]
  ok_actions    = [aws_sns_topic.operations.arn]
}
resource "aws_cloudwatch_metric_alarm" "rds" {
  for_each = {
    cpu = {
      metric = "CPUUtilization", op = "GreaterThanOrEqualToThreshold", threshold = 85, unit = "Percent"
    }
    storage = {
      metric = "FreeStorageSpace", op = "LessThanOrEqualToThreshold", threshold = 10737418240, unit = "Bytes"
    }
    connections = {
      metric = "DatabaseConnections", op = "GreaterThanOrEqualToThreshold", threshold = 80, unit = "Count"
    }
    read_latency = {
      metric = "ReadLatency", op = "GreaterThanOrEqualToThreshold", threshold = 0.1, unit = "Seconds"
    }
    write_latency = {
      metric = "WriteLatency", op = "GreaterThanOrEqualToThreshold", threshold = 0.1, unit = "Seconds"
    }

  }
  alarm_name          = "findb-production-rds-${replace(each.key, "_", "-")}"
  namespace           = "AWS/RDS"
  metric_name         = each.value.metric
  statistic           = "Average"
  unit                = each.value.unit
  period              = 300
  evaluation_periods  = 2
  datapoints_to_alarm = 2
  threshold           = each.value.threshold
  comparison_operator = each.value.op
  treat_missing_data  = "missing"
  dimensions = {
    DBInstanceIdentifier = aws_db_instance.production.identifier
  }
  alarm_actions = [aws_sns_topic.operations.arn]
  ok_actions    = [aws_sns_topic.operations.arn]
}
resource "aws_cloudwatch_metric_alarm" "custom" {
  for_each = local.custom_alarms

  # The association installs the current collector before alarms whose missing
  # datapoints breach are created.
  depends_on = [aws_ssm_association.metric_publisher]

  alarm_name          = "findb-production-${replace(each.key, "_", "-")}"
  namespace           = "FinDB/Production"
  metric_name         = each.value.metric
  statistic           = "Maximum"
  period              = 300
  evaluation_periods  = each.value.periods
  datapoints_to_alarm = each.value.datapoints
  threshold           = each.value.threshold
  comparison_operator = each.value.op
  treat_missing_data  = contains(local.retired_alarm_resources, each.value.resource) ? "notBreaching" : each.value.missing
  dimensions = {
    DeploymentUnit = each.value.unit, Resource = each.value.resource
  }
  actions_enabled = !contains(local.retired_alarm_resources, each.value.resource)
  alarm_actions   = contains(local.retired_alarm_resources, each.value.resource) ? [] : [aws_sns_topic.operations.arn]
  ok_actions      = contains(local.retired_alarm_resources, each.value.resource) ? [] : [aws_sns_topic.operations.arn]
  tags            = contains(local.retired_alarm_resources, each.value.resource) ? { RuntimeStatus = "retired" } : {}
}

# Production CD publishes DeploymentFailure only when a run fails, so a single
# datapoint alarms and a missing metric is the normal, healthy state.
resource "aws_cloudwatch_metric_alarm" "deployment_failure" {
  for_each            = local.units
  alarm_name          = "findb-production-${each.key}-deployment-failed"
  alarm_description   = "The ${each.key} production CD workflow published a deployment failure."
  namespace           = "FinDB/Production"
  metric_name         = "DeploymentFailure"
  statistic           = "Maximum"
  period              = 300
  evaluation_periods  = 1
  datapoints_to_alarm = 1
  threshold           = 1
  comparison_operator = "GreaterThanOrEqualToThreshold"
  treat_missing_data  = "notBreaching"
  dimensions = {
    DeploymentUnit = each.key, Resource = "github-actions"
  }
  alarm_actions = [aws_sns_topic.operations.arn]
  ok_actions    = [aws_sns_topic.operations.arn]
}

resource "aws_ssm_association" "metric_publisher" {
  for_each                         = local.units
  association_name                 = "findb-production-${each.key}-metric-publisher"
  name                             = "AWS-RunShellScript"
  schedule_expression              = "rate(30 minutes)"
  apply_only_at_cron_interval      = false
  compliance_severity              = "HIGH"
  max_concurrency                  = "1"
  max_errors                       = "0"
  wait_for_success_timeout_seconds = 300
  parameters = {
    commands = join("\n", [
      "set -eu",
      "install -d -o root -g root -m 0755 /usr/local/lib/findb-monitoring",
      each.key == "findb" ? templatefile("${path.module}/../normalization_metrics.sh.tftpl", {
        sampler   = base64gzip(file("${path.module}/../../monitoring/normalization_metrics.py"))
        namespace = "FinDB/Production"
        region    = var.aws_region
      }) : "",
      "printf '%s' '${base64gzip(file("${path.module}/../../monitoring/publish_staging_metrics.py"))}' | base64 -d | gzip -d > /usr/local/lib/findb-monitoring/publish_metrics.py.tmp",
      "chown root:root /usr/local/lib/findb-monitoring/publish_metrics.py.tmp",
      "chmod 0755 /usr/local/lib/findb-monitoring/publish_metrics.py.tmp",
      "mv -f /usr/local/lib/findb-monitoring/publish_metrics.py.tmp /usr/local/lib/findb-monitoring/publish_metrics.py",
      "printf '%s' '${base64encode(local.metric_service[each.key])}' | base64 -d > /etc/systemd/system/findb-production-metric-publisher.service",
      "printf '%s' '${base64encode(local.metric_timer)}' | base64 -d > /etc/systemd/system/findb-production-metric-publisher.timer",
      "chown root:root /etc/systemd/system/findb-production-metric-publisher.service /etc/systemd/system/findb-production-metric-publisher.timer",
      "chmod 0644 /etc/systemd/system/findb-production-metric-publisher.service /etc/systemd/system/findb-production-metric-publisher.timer",
      "systemctl daemon-reload",
      "systemctl enable --now findb-production-metric-publisher.timer",
      "systemctl start findb-production-metric-publisher.service || true",
      "systemctl is-active --quiet findb-production-metric-publisher.timer",
    ])
  }
  targets {
    key    = "InstanceIds"
    values = [aws_instance.unit[each.key].id]
  }
  tags       = merge(local.common_tags, { DeploymentUnit = each.key })
  depends_on = [aws_iam_role_policy.instance_base]
}
