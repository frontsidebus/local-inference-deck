data "aws_caller_identity" "current" {}
data "aws_partition" "current" {}

locals {
  account_root = "arn:${data.aws_partition.current.partition}:iam::${data.aws_caller_identity.current.account_id}:root"
  readers      = length(var.reader_principals) > 0 ? var.reader_principals : [local.account_root]
}

# ---- the secret: Walter writes the value, the eval harness reads it ------------------------
# No aws_secretsmanager_secret_version here on purpose: the value never passes through Terraform
# or its state.
resource "aws_secretsmanager_secret" "key" {
  name                    = var.secret_name
  description             = "The gateway's lab-sandbox key. Written by Walter (spark-sandbox-key.timer), read by the eval harness."
  recovery_window_in_days = var.recovery_window_days
}

# ---- the kill switch ---------------------------------------------------------------------
# "true" = enabled. Change the value to anything else (console, CLI, phone) and Walter takes the
# lab flags off the key within about a minute. Terraform creates it and then leaves the value alone.
resource "aws_ssm_parameter" "enabled" {
  name        = var.flag_name
  description = "Kill switch of the gateway's lab-sandbox key: \"true\" = enabled, anything else = disabled."
  type        = "String"
  value       = "true"
  lifecycle {
    ignore_changes = [value]
  }
}

# ---- Walter: a user that can do one thing, assume the writer role ---------------------------
# Walter is not in AWS, so it needs a long-lived access key. The key alone reaches nothing: the
# user's only permission is sts:AssumeRole on the writer role.
resource "aws_iam_user" "walter" {
  name = "${var.name}-walter"
}

data "aws_iam_policy_document" "walter_assume" {
  statement {
    actions   = ["sts:AssumeRole"]
    resources = [aws_iam_role.writer.arn]
  }
}

resource "aws_iam_user_policy" "walter_assume" {
  name   = "assume-writer"
  user   = aws_iam_user.walter.name
  policy = data.aws_iam_policy_document.walter_assume.json
}

data "aws_iam_policy_document" "writer_trust" {
  statement {
    actions = ["sts:AssumeRole"]
    principals {
      type        = "AWS"
      identifiers = [aws_iam_user.walter.arn]
    }
  }
}

resource "aws_iam_role" "writer" {
  name                 = "${var.name}-writer"
  description          = "Walter: write the lab-sandbox key to its secret, read the kill switch. Nothing else."
  assume_role_policy   = data.aws_iam_policy_document.writer_trust.json
  max_session_duration = 3600
}

data "aws_iam_policy_document" "writer" {
  statement {
    sid       = "WriteTheSecretNeverReadIt"
    actions   = ["secretsmanager:PutSecretValue"]
    resources = [aws_secretsmanager_secret.key.arn]
  }
  statement {
    sid       = "ReadTheKillSwitch"
    actions   = ["ssm:GetParameter"]
    resources = [aws_ssm_parameter.enabled.arn]
  }
}

resource "aws_iam_role_policy" "writer" {
  name   = "write-secret-read-switch"
  role   = aws_iam_role.writer.id
  policy = data.aws_iam_policy_document.writer.json
}

# ---- the eval harness: read the secret, only with MFA ---------------------------------------
data "aws_iam_policy_document" "reader_trust" {
  statement {
    actions = ["sts:AssumeRole"]
    principals {
      type        = "AWS"
      identifiers = local.readers
    }
    condition {
      test     = "Bool"
      variable = "aws:MultiFactorAuthPresent"
      values   = ["true"]
    }
    condition {
      test     = "NumericLessThan"
      variable = "aws:MultiFactorAuthAge"
      values   = [tostring(var.mfa_max_age_seconds)]
    }
  }
}

resource "aws_iam_role" "reader" {
  name                 = "${var.name}-reader"
  description          = "Eval harness: read the lab-sandbox key. Assumable only with MFA."
  assume_role_policy   = data.aws_iam_policy_document.reader_trust.json
  max_session_duration = 3600
}

data "aws_iam_policy_document" "reader" {
  statement {
    sid       = "ReadTheSecret"
    actions   = ["secretsmanager:GetSecretValue"]
    resources = [aws_secretsmanager_secret.key.arn]
  }
}

resource "aws_iam_role_policy" "reader" {
  name   = "read-secret"
  role   = aws_iam_role.reader.id
  policy = data.aws_iam_policy_document.reader.json
}
