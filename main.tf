data "aws_caller_identity" "current" {}

locals {
  sender       = coalesce(var.sender_email, var.recipient_email)
  scan_regions = length(var.scan_regions) > 0 ? var.scan_regions : [var.aws_region]
  account_id   = data.aws_caller_identity.current.account_id
  secret_param = "/${var.name_prefix}/link-signing-secret"
}

# Storage: reports + results
resource "aws_s3_bucket" "reports" {
  bucket        = "${var.name_prefix}-reports-${local.account_id}-${var.aws_region}"
  force_destroy = true # reports are disposable
}

resource "aws_s3_bucket_public_access_block" "reports" {
  bucket                  = aws_s3_bucket.reports.id
  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

resource "aws_s3_bucket_server_side_encryption_configuration" "reports" {
  bucket = aws_s3_bucket.reports.id
  rule {
    apply_server_side_encryption_by_default { sse_algorithm = "AES256" }
  }
}

resource "aws_s3_bucket_lifecycle_configuration" "reports" {
  bucket = aws_s3_bucket.reports.id
  rule {
    id     = "expire-old-reports"
    status = "Enabled"
    filter {}
    expiration { days = var.report_retention_days }
  }
}

# HMAC secret used to sign the email links
resource "random_password" "link_secret" {
  length  = 48
  special = false
}

resource "aws_ssm_parameter" "link_secret" {
  name  = local.secret_param
  type  = "SecureString"
  value = random_password.link_secret.result
}

# SNS + SES
resource "aws_sns_topic" "events" {
  name = "${var.name_prefix}-events"
}

resource "aws_sns_topic_subscription" "email" {
  topic_arn = aws_sns_topic.events.arn
  protocol  = "email"
  endpoint  = var.recipient_email # must click the confirmation email
}

resource "aws_ses_email_identity" "identities" {
  for_each = var.create_ses_identities ? toset(distinct([local.sender, var.recipient_email])) : toset([])
  email    = each.value
}

# IAM
data "aws_iam_policy_document" "lambda_assume" {
  statement {
    actions = ["sts:AssumeRole"]
    principals {
      type        = "Service"
      identifiers = ["lambda.amazonaws.com"]
    }
  }
}

resource "aws_iam_role" "scanner" {
  name               = "${var.name_prefix}-scanner"
  assume_role_policy = data.aws_iam_policy_document.lambda_assume.json
}

resource "aws_iam_role_policy_attachment" "scanner_logs" {
  role       = aws_iam_role.scanner.name
  policy_arn = "arn:aws:iam::aws:policy/service-role/AWSLambdaBasicExecutionRole"
}

data "aws_iam_policy_document" "scanner" {
  statement {
    sid = "ReadResources"
    actions = [
      "ec2:DescribeVolumes",
      "ec2:DescribeAddresses",
      "ec2:DescribeSnapshots",
      "ec2:DescribeImages",
      "ec2:DescribeNatGateways",
      "cloudwatch:GetMetricStatistics",
    ]
    resources = ["*"]
    condition {
      test     = "StringEquals"
      variable = "aws:RequestedRegion"
      values   = local.scan_regions
    }
  }
  statement {
    sid       = "WriteReports"
    actions   = ["s3:PutObject"]
    resources = ["${aws_s3_bucket.reports.arn}/reports/*"]
  }
  statement {
    sid       = "SendReportEmail"
    actions   = ["ses:SendEmail"]
    resources = ["*"]
    condition {
      test     = "StringEquals"
      variable = "ses:FromAddress"
      values   = [local.sender]
    }
  }
  statement {
    sid       = "Notify"
    actions   = ["sns:Publish"]
    resources = [aws_sns_topic.events.arn]
  }
  statement {
    sid       = "ReadSigningSecret"
    actions   = ["ssm:GetParameter"]
    resources = [aws_ssm_parameter.link_secret.arn]
  }
}

resource "aws_iam_role_policy" "scanner" {
  role   = aws_iam_role.scanner.id
  policy = data.aws_iam_policy_document.scanner.json
}

resource "aws_iam_role" "cleanup" {
  name               = "${var.name_prefix}-cleanup"
  assume_role_policy = data.aws_iam_policy_document.lambda_assume.json
}

resource "aws_iam_role_policy_attachment" "cleanup_logs" {
  role       = aws_iam_role.cleanup.name
  policy_arn = "arn:aws:iam::aws:policy/service-role/AWSLambdaBasicExecutionRole"
}

data "aws_iam_policy_document" "cleanup" {
  statement {
    sid = "ReadAndRevalidate"
    actions = [
      "ec2:DescribeVolumes",
      "ec2:DescribeAddresses",
      "ec2:DescribeSnapshots",
      "ec2:DescribeImages",
      "ec2:DescribeNatGateways",
      "cloudwatch:GetMetricStatistics",
    ]
    resources = ["*"]
    condition {
      test     = "StringEquals"
      variable = "aws:RequestedRegion"
      values   = local.scan_regions
    }
  }
  statement {
    sid = "Delete"
    actions = [
      "ec2:CreateSnapshot",
      "ec2:CreateTags",
      "ec2:DeleteVolume",
      "ec2:DeleteSnapshot",
      "ec2:ReleaseAddress",
      "ec2:DeleteNatGateway",
    ]
    resources = ["*"]
    condition {
      test     = "StringEquals"
      variable = "aws:RequestedRegion"
      values   = local.scan_regions
    }
  }
  statement {
    sid       = "Reports"
    actions   = ["s3:GetObject"]
    resources = ["${aws_s3_bucket.reports.arn}/reports/*"]
  }
  statement {
    sid       = "WriteResults"
    actions   = ["s3:PutObject"]
    resources = ["${aws_s3_bucket.reports.arn}/results/*"]
  }
  statement {
    sid       = "Notify"
    actions   = ["sns:Publish"]
    resources = [aws_sns_topic.events.arn]
  }
  statement {
    sid       = "ReadSigningSecret"
    actions   = ["ssm:GetParameter"]
    resources = [aws_ssm_parameter.link_secret.arn]
  }
}

resource "aws_iam_role_policy" "cleanup" {
  role   = aws_iam_role.cleanup.id
  policy = data.aws_iam_policy_document.cleanup.json
}

# Lambdas
data "archive_file" "lambda" {
  type        = "zip"
  source_dir  = "${path.module}/lambda"
  output_path = "${path.module}/build/cloudjanitor.zip"
}

resource "aws_cloudwatch_log_group" "scanner" {
  name              = "/aws/lambda/${var.name_prefix}-scanner"
  retention_in_days = 30
}

resource "aws_cloudwatch_log_group" "cleanup" {
  name              = "/aws/lambda/${var.name_prefix}-cleanup"
  retention_in_days = 30
}

resource "aws_lambda_function" "cleanup" {
  function_name    = "${var.name_prefix}-cleanup"
  role             = aws_iam_role.cleanup.arn
  runtime          = "python3.13"
  handler          = "cleanup.handler"
  filename         = data.archive_file.lambda.output_path
  source_code_hash = data.archive_file.lambda.output_base64sha256
  timeout          = 120
  memory_size      = 256

  environment {
    variables = {
      BUCKET                        = aws_s3_bucket.reports.id
      SECRET_PARAM                  = aws_ssm_parameter.link_secret.name
      TOPIC_ARN                     = aws_sns_topic.events.arn
      NAT_IDLE_DAYS                 = tostring(var.nat_idle_days)
      SNAPSHOT_AGE_DAYS             = tostring(var.snapshot_age_days)
      SNAPSHOT_BEFORE_VOLUME_DELETE = tostring(var.snapshot_before_volume_delete)
    }
  }

  depends_on = [aws_cloudwatch_log_group.cleanup, aws_iam_role_policy.cleanup]
}

resource "aws_lambda_function_url" "cleanup" {
  function_name      = aws_lambda_function.cleanup.function_name
  authorization_type = "NONE"
}

resource "aws_lambda_permission" "url_invoke_url" {
  statement_id           = "AllowPublicInvokeFunctionUrl"
  action                 = "lambda:InvokeFunctionUrl"
  function_name          = aws_lambda_function.cleanup.function_name
  principal              = "*"
  function_url_auth_type = "NONE"
}

resource "aws_lambda_permission" "url_invoke_fn" {
  statement_id             = "AllowPublicInvokeFunction"
  action                   = "lambda:InvokeFunction"
  function_name            = aws_lambda_function.cleanup.function_name
  principal                = "*"
  invoked_via_function_url = true
}

resource "aws_lambda_function" "scanner" {
  function_name    = "${var.name_prefix}-scanner"
  role             = aws_iam_role.scanner.arn
  runtime          = "python3.13"
  handler          = "scanner.handler"
  filename         = data.archive_file.lambda.output_path
  source_code_hash = data.archive_file.lambda.output_base64sha256
  timeout          = 1200
  memory_size      = 256

  environment {
    variables = {
      BUCKET            = aws_s3_bucket.reports.id
      SECRET_PARAM      = aws_ssm_parameter.link_secret.name
      TOPIC_ARN         = aws_sns_topic.events.arn
      SENDER            = local.sender
      RECIPIENT         = var.recipient_email
      SCAN_REGIONS      = join(",", local.scan_regions)
      CLEANUP_URL       = aws_lambda_function_url.cleanup.function_url
      MIN_AGE_DAYS      = tostring(var.min_age_days)
      SNAPSHOT_AGE_DAYS = tostring(var.snapshot_age_days)
      NAT_IDLE_DAYS     = tostring(var.nat_idle_days)
      LINK_TTL_HOURS    = tostring(var.link_ttl_hours)
    }
  }

  depends_on = [aws_cloudwatch_log_group.scanner, aws_iam_role_policy.scanner]
}

# EventBridge
resource "aws_cloudwatch_event_rule" "scan" {
  name                = "${var.name_prefix}-scan"
  description         = "Triggers the CloudJanitor scan"
  schedule_expression = var.schedule_expression
}

resource "aws_cloudwatch_event_target" "scan" {
  rule = aws_cloudwatch_event_rule.scan.name
  arn  = aws_lambda_function.scanner.arn
}

resource "aws_lambda_permission" "eventbridge" {
  statement_id  = "AllowEventBridge"
  action        = "lambda:InvokeFunction"
  function_name = aws_lambda_function.scanner.function_name
  principal     = "events.amazonaws.com"
  source_arn    = aws_cloudwatch_event_rule.scan.arn
}
