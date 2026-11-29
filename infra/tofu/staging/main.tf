locals {
  github_oidc_provider_url = "https://token.actions.githubusercontent.com"

  github_oidc_provider_arn = var.github_oidc_provider_arn != "" ? var.github_oidc_provider_arn : (var.manage_github_oidc_provider ? aws_iam_openid_connect_provider.github[0].arn : "")

  unit_config = {
    findb = {
      environment_name      = "staging-findb"
      instance_id           = var.findb_instance_id
      instance_arn          = data.aws_instance.findb.arn
      deploy_role_name      = var.findb_deploy_role_name
      instance_role_name    = var.findb_instance_role_name
      instance_profile_name = var.findb_instance_profile_name
      bundle_prefix         = "findb/"
      secret_path           = "findb/staging/findb/"
      parameter_path        = "/findb/staging/findb/"
      dns_check_name        = var.findb_dns_check_name
      log_group_name        = "${var.ssm_log_group_prefix}/findb/ssm"
      tags = {
        Project        = var.project_tag
        Environment    = var.environment_tag
        DeploymentUnit = "findb"
        Owner          = var.owner_tag
        BackupOwner    = var.backup_owner_tag
      }
    }
    fetcher = {
      environment_name      = "staging-fetcher"
      instance_id           = var.fetcher_instance_id
      instance_arn          = data.aws_instance.fetcher.arn
      deploy_role_name      = var.fetcher_deploy_role_name
      instance_role_name    = var.fetcher_instance_role_name
      instance_profile_name = var.fetcher_instance_profile_name
      bundle_prefix         = "fetcher/"
      secret_path           = "findb/staging/fetcher/"
      parameter_path        = "/findb/staging/fetcher/"
      dns_check_name        = var.fetcher_dns_check_name
      log_group_name        = "${var.ssm_log_group_prefix}/fetcher/ssm"
      tags = {
        Project        = var.project_tag
        Environment    = var.environment_tag
        DeploymentUnit = "fetcher"
        Owner          = var.owner_tag
        BackupOwner    = var.backup_owner_tag
      }
    }
  }

  ecr_repository_config = {
    findb_backend       = { name = var.ecr_repository_names["findb_backend"], unit = "findb" }
    findb_dashboard     = { name = var.ecr_repository_names["findb_dashboard"], unit = "findb" }
    fetcher_twelve_data = { name = var.ecr_repository_names["fetcher_twelve_data"], unit = "fetcher" }
    fetcher_finlab      = { name = var.ecr_repository_names["fetcher_finlab"], unit = "fetcher" }
    fetcher_shioaji     = { name = var.ecr_repository_names["fetcher_shioaji"], unit = "fetcher" }
    fetcher_factset     = { name = var.ecr_repository_names["fetcher_factset"], unit = "fetcher" }
  }

  ecr_repository_keys_by_unit = {
    findb   = toset(["findb_backend", "findb_dashboard"])
    fetcher = toset(["fetcher_twelve_data", "fetcher_finlab", "fetcher_factset"])
  }

  ecr_publisher_role_config = {
    findb   = { role_name = var.findb_ecr_publisher_role_name }
    fetcher = { role_name = var.fetcher_ecr_publisher_role_name }
  }

  required_instance_tags = merge([
    for unit, config in local.unit_config : {
      for key, value in config.tags : "${unit}:${key}" => {
        instance_id = config.instance_id
        key         = key
        value       = value
      }
    }
  ]...)

  common_tags = merge(
    var.tags,
    {
      Project        = var.project_tag
      Environment    = var.environment_tag
      DeploymentUnit = "control-plane"
      Owner          = var.owner_tag
      BackupOwner    = var.backup_owner_tag
    },
  )

}

resource "terraform_data" "account_guard" {
  input = data.aws_caller_identity.current.account_id

  lifecycle {
    precondition {
      condition     = data.aws_caller_identity.current.account_id == var.aws_account_id
      error_message = "The configured AWS credentials are not for the expected staging account."
    }
  }
}

resource "terraform_data" "oidc_contract_guard" {
  input = local.github_oidc_provider_arn

  lifecycle {
    precondition {
      condition     = var.github_oidc_provider_arn != "" || var.manage_github_oidc_provider
      error_message = "Set github_oidc_provider_arn or explicitly enable manage_github_oidc_provider after inventory."
    }

    precondition {
      condition = var.github_oidc_provider_arn == "" || (
        data.aws_iam_openid_connect_provider.github_existing[0].url == local.github_oidc_provider_url
        && contains(data.aws_iam_openid_connect_provider.github_existing[0].client_id_list, "sts.amazonaws.com")
      )
      error_message = "The referenced GitHub OIDC provider must use the GitHub URL and sts.amazonaws.com audience."
    }
  }
}

resource "terraform_data" "ecr_role_separation_guard" {
  input = concat(
    [var.findb_ecr_publisher_role_name, var.fetcher_ecr_publisher_role_name],
    [for unit, config in local.unit_config : config.deploy_role_name],
    [for unit, config in local.unit_config : config.instance_role_name],
  )

  lifecycle {
    precondition {
      condition = length(distinct(concat(
        [var.findb_ecr_publisher_role_name, var.fetcher_ecr_publisher_role_name],
        [for unit, config in local.unit_config : config.deploy_role_name],
        [for unit, config in local.unit_config : config.instance_role_name],
      ))) == 6
      error_message = "ECR publisher, deploy, and instance role names must remain six distinct identities."
    }
  }
}

resource "aws_iam_openid_connect_provider" "github" {
  count = var.manage_github_oidc_provider && var.github_oidc_provider_arn == "" ? 1 : 0

  url             = local.github_oidc_provider_url
  client_id_list  = ["sts.amazonaws.com"]
  thumbprint_list = [var.github_oidc_thumbprint]

  tags = merge(local.common_tags, { DeploymentUnit = "github-oidc" })

  lifecycle {
    prevent_destroy = true
  }
}

data "aws_iam_policy_document" "deploy_bundle_kms" {
  statement {
    sid    = "AccountRootAdministration"
    effect = "Allow"

    principals {
      type        = "AWS"
      identifiers = ["arn:${data.aws_partition.current.partition}:iam::${data.aws_caller_identity.current.account_id}:root"]
    }

    actions   = ["kms:*"]
    resources = ["*"]
  }

  statement {
    sid    = "S3ServiceEncryption"
    effect = "Allow"

    principals {
      type        = "Service"
      identifiers = ["s3.amazonaws.com"]
    }

    actions = [
      "kms:Decrypt",
      "kms:DescribeKey",
      "kms:GenerateDataKey*",
    ]

    resources = ["*"]

    condition {
      test     = "StringEquals"
      variable = "kms:ViaService"
      values   = ["s3.${var.aws_region}.amazonaws.com"]
    }
  }

  statement {
    sid    = "CloudWatchLogsEncryption"
    effect = "Allow"

    principals {
      type        = "Service"
      identifiers = ["logs.${var.aws_region}.amazonaws.com"]
    }

    actions = [
      "kms:Decrypt",
      "kms:DescribeKey",
      "kms:Encrypt",
      "kms:GenerateDataKey*",
      "kms:ReEncrypt*",
    ]

    resources = ["*"]

    condition {
      test     = "ArnLike"
      variable = "kms:EncryptionContext:aws:logs:arn"
      values   = ["arn:${data.aws_partition.current.partition}:logs:${var.aws_region}:${data.aws_caller_identity.current.account_id}:log-group:${var.ssm_log_group_prefix}/*"]
    }
  }
}

resource "aws_kms_key" "deploy_bundle" {
  description             = "FinDB staging deployment bundle and SSM logging encryption"
  enable_key_rotation     = true
  deletion_window_in_days = 30
  policy                  = data.aws_iam_policy_document.deploy_bundle_kms.json
  tags                    = merge(local.common_tags, { DeploymentUnit = "control-plane" })
}

resource "aws_kms_alias" "deploy_bundle" {
  name          = var.deploy_bundle_kms_alias
  target_key_id = aws_kms_key.deploy_bundle.key_id
}

resource "aws_s3_bucket" "deploy_bundle" {
  bucket        = var.deploy_bundle_bucket_name
  force_destroy = false
  tags          = merge(local.common_tags, { DeploymentUnit = "deployment-bundle" })
}

resource "aws_s3_bucket_public_access_block" "deploy_bundle" {
  bucket = aws_s3_bucket.deploy_bundle.id

  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

resource "aws_s3_bucket_ownership_controls" "deploy_bundle" {
  bucket = aws_s3_bucket.deploy_bundle.id

  rule {
    object_ownership = "BucketOwnerEnforced"
  }
}

resource "aws_s3_bucket_versioning" "deploy_bundle" {
  bucket = aws_s3_bucket.deploy_bundle.id

  versioning_configuration {
    status = "Enabled"
  }
}

resource "aws_s3_bucket_server_side_encryption_configuration" "deploy_bundle" {
  bucket = aws_s3_bucket.deploy_bundle.id

  rule {
    apply_server_side_encryption_by_default {
      kms_master_key_id = aws_kms_key.deploy_bundle.arn
      sse_algorithm     = "aws:kms"
    }

    # Prefix-scoped KMS encryption-context conditions below require the object
    # ARN. S3 Bucket Keys replace it with a bucket-level context, so keep them
    # disabled for this small control-plane bucket.
    bucket_key_enabled = false
  }
}

data "aws_iam_policy_document" "deploy_bundle_bucket" {
  statement {
    sid    = "DenyInsecureTransport"
    effect = "Deny"

    principals {
      type        = "*"
      identifiers = ["*"]
    }

    actions = ["s3:*"]

    resources = [
      aws_s3_bucket.deploy_bundle.arn,
      "${aws_s3_bucket.deploy_bundle.arn}/*",
    ]

    condition {
      test     = "Bool"
      variable = "aws:SecureTransport"
      values   = ["false"]
    }
  }

  statement {
    sid    = "DenyMissingSseKmsKey"
    effect = "Deny"

    principals {
      type        = "*"
      identifiers = ["*"]
    }

    actions   = ["s3:PutObject"]
    resources = ["${aws_s3_bucket.deploy_bundle.arn}/*"]

    condition {
      test     = "Null"
      variable = "s3:x-amz-server-side-encryption-aws-kms-key-id"
      values   = ["true"]
    }
  }

  statement {
    sid    = "DenyIncorrectSseKmsKey"
    effect = "Deny"

    principals {
      type        = "*"
      identifiers = ["*"]
    }

    actions   = ["s3:PutObject"]
    resources = ["${aws_s3_bucket.deploy_bundle.arn}/*"]

    condition {
      test     = "StringNotEquals"
      variable = "s3:x-amz-server-side-encryption-aws-kms-key-id"
      values   = [aws_kms_key.deploy_bundle.arn]
    }
  }

  statement {
    sid    = "DenyIncorrectEncryptionHeader"
    effect = "Deny"

    principals {
      type        = "*"
      identifiers = ["*"]
    }

    actions   = ["s3:PutObject"]
    resources = ["${aws_s3_bucket.deploy_bundle.arn}/*"]

    condition {
      test     = "StringNotEquals"
      variable = "s3:x-amz-server-side-encryption"
      values   = ["aws:kms"]
    }
  }

  statement {
    sid    = "DenyAcceptedBundleOverwrite"
    effect = "Deny"

    principals {
      type        = "*"
      identifiers = ["*"]
    }
    actions = ["s3:PutObject"]
    resources = [
      "${aws_s3_bucket.deploy_bundle.arn}/findb/accepted/*",
      "${aws_s3_bucket.deploy_bundle.arn}/findb/transactions/*",
      "${aws_s3_bucket.deploy_bundle.arn}/fetcher/accepted/*",
      "${aws_s3_bucket.deploy_bundle.arn}/fetcher/transactions/*",
    ]

    condition {
      test     = "StringNotEquals"
      variable = "s3:if-none-match"
      values   = ["*"]
    }
  }
}

resource "aws_s3_bucket_policy" "deploy_bundle" {
  bucket = aws_s3_bucket.deploy_bundle.id
  policy = data.aws_iam_policy_document.deploy_bundle_bucket.json
}

resource "aws_s3_bucket_lifecycle_configuration" "deploy_bundle" {
  bucket = aws_s3_bucket.deploy_bundle.id

  rule {
    id     = "abort-incomplete-multipart-uploads"
    status = "Enabled"

    filter {}

    abort_incomplete_multipart_upload {
      days_after_initiation = 7
    }
  }
}

resource "aws_ec2_tag" "required" {
  for_each = local.required_instance_tags

  resource_id = each.value.instance_id
  key         = each.value.key
  value       = each.value.value
}

resource "aws_cloudwatch_log_group" "ssm" {
  for_each = local.unit_config

  name              = each.value.log_group_name
  retention_in_days = var.ssm_log_retention_days
  kms_key_id        = aws_kms_key.deploy_bundle.arn
  tags              = merge(local.common_tags, { DeploymentUnit = each.key })
}

# Output of the long-running Fetcher containers, one stream per container name.
# The stream outlives the container, which every deployment replaces.
resource "aws_cloudwatch_log_group" "fetcher_containers" {
  name              = "${var.ssm_log_group_prefix}/fetcher/containers"
  retention_in_days = var.ssm_log_retention_days
  kms_key_id        = aws_kms_key.deploy_bundle.arn
  tags              = merge(local.common_tags, { DeploymentUnit = "fetcher" })
}

resource "aws_ssm_document" "session_manager_preferences" {
  for_each = local.unit_config

  name            = "SSM-SessionManagerRunShell-${each.key}-staging"
  document_type   = "Session"
  document_format = "JSON"

  content = jsonencode({
    schemaVersion = "1.0"
    description   = "${each.key} staging Session Manager logging preferences"
    sessionType   = "Standard_Stream"
    inputs = {
      cloudWatchLogGroupName      = each.value.log_group_name
      cloudWatchEncryptionEnabled = true
      cloudWatchStreamingEnabled  = true
      s3BucketName                = ""
      s3KeyPrefix                 = ""
      s3EncryptionEnabled         = false
      runAsEnabled                = false
      idleSessionTimeout          = "20"
      maxSessionDuration          = "60"
    }
  })

  tags = merge(local.common_tags, { DeploymentUnit = each.key })
}

# journald keeps at most 200 MiB of host-service logs on every host (#754).
resource "aws_ssm_association" "journald_limit" {
  for_each                         = local.unit_config
  association_name                 = "findb-staging-${each.key}-journald-limit"
  name                             = "AWS-RunShellScript"
  apply_only_at_cron_interval      = false
  compliance_severity              = "MEDIUM"
  max_concurrency                  = "1"
  max_errors                       = "0"
  wait_for_success_timeout_seconds = 300

  parameters = {
    commands = "printf '%s' '${filebase64("${path.module}/../../deploy/ensure_journald_limit.sh")}' | base64 -d | bash"
  }

  targets {
    key    = "InstanceIds"
    values = [each.value.instance_id]
  }

  tags = merge(local.common_tags, { DeploymentUnit = each.key })
}

# A 4 GiB swap file absorbs short memory peaks on the small Fetcher host.
resource "aws_ssm_association" "fetcher_swap" {
  association_name                 = "findb-staging-fetcher-swap"
  name                             = "AWS-RunShellScript"
  apply_only_at_cron_interval      = false
  compliance_severity              = "HIGH"
  max_concurrency                  = "1"
  max_errors                       = "0"
  wait_for_success_timeout_seconds = 300

  parameters = {
    commands = "printf '%s' '${filebase64("${path.module}/../../deploy/ensure_swap.sh")}' | base64 -d | bash"
  }

  targets {
    key    = "InstanceIds"
    values = [local.unit_config.fetcher.instance_id]
  }

  tags = merge(local.common_tags, { DeploymentUnit = "fetcher" })
}
