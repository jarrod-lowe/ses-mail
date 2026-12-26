# SESv2 email identity with DKIM and Configuration Set
# Using v2 API to support automatic Configuration Set association for outbound metrics
resource "aws_sesv2_email_identity" "main" {
  for_each = toset(var.domain)

  email_identity         = each.value
  configuration_set_name = aws_ses_configuration_set.outbound.name

  # Enable Easy DKIM (AWS managed keys)
  dkim_signing_attributes {
    next_signing_key_length = "RSA_2048_BIT"
  }

  tags = {
    Name        = "ses-mail-identity-${each.value}-${var.environment}"
    Environment = var.environment
    Service     = "ses-mail"
    Purpose     = "Domain identity with DKIM and Configuration Set"
  }
}

# Custom MAIL FROM domain for better email deliverability
resource "aws_sesv2_email_identity_mail_from_attributes" "main" {
  for_each = toset(var.domain)

  email_identity         = aws_sesv2_email_identity.main[each.value].email_identity
  mail_from_domain       = "${var.mail_from_subdomain}.${each.value}"
  behavior_on_mx_failure = "REJECT_MESSAGE"
}

# SES receipt rule set
resource "aws_ses_receipt_rule_set" "main" {
  rule_set_name = "ses-mail-receipt-rules-${var.environment}"
}

# Set the receipt rule set as active (only if not joining another deployment)
resource "aws_ses_active_receipt_rule_set" "main" {
  count         = var.join_existing_deployment != null ? 0 : 1
  rule_set_name = aws_ses_receipt_rule_set.main.rule_set_name
}

# SES receipt rule for incoming emails (in own ruleset)
resource "aws_ses_receipt_rule" "main" {
  name          = "ses-mail-receive-emails-${var.environment}"
  rule_set_name = aws_ses_receipt_rule_set.main.rule_set_name
  recipients    = var.domain
  enabled       = true
  scan_enabled  = true # Enable spam and virus scanning

  # Store email in S3 and trigger SNS notification
  s3_action {
    bucket_name       = aws_s3_bucket.email_storage.id
    object_key_prefix = "emails/"
    topic_arn         = aws_sns_topic.email_processing.arn
    position          = 1
  }

  depends_on = [
    aws_s3_bucket_policy.email_storage,
    aws_sns_topic_policy.email_processing
  ]
}

# SES receipt rule in target environment's ruleset (only when joining another deployment)
resource "aws_ses_receipt_rule" "shared" {
  count = var.join_existing_deployment != null ? 1 : 0

  name          = "ses-mail-receive-emails-${var.environment}"
  rule_set_name = "ses-mail-receipt-rules-${var.join_existing_deployment}"
  recipients    = var.domain
  enabled       = true
  scan_enabled  = true # Enable spam and virus scanning

  # Store email in S3 and trigger SNS notification
  s3_action {
    bucket_name       = aws_s3_bucket.email_storage.id
    object_key_prefix = "emails/"
    topic_arn         = aws_sns_topic.email_processing.arn
    position          = 1
  }

  depends_on = [
    aws_s3_bucket_policy.email_storage,
    aws_sns_topic_policy.email_processing
  ]
}

# CloudWatch alarm for receipt rule errors, which SES may retry
# When joining another deployment, the rule that receives mail is the shared one. It has
# the same name, and the metric has no rule set dimension, so this covers both.
resource "aws_cloudwatch_metric_alarm" "ses_receipt_publish_failure" {
  count = var.monitoring_enabled ? 1 : 0

  alarm_name          = "ses-mail-ses-receipt-publish-failure-${var.environment}"
  comparison_operator = "GreaterThanThreshold"
  evaluation_periods  = 1
  metric_name         = "PublishFailure"
  namespace           = "AWS/SES"
  period              = 300
  statistic           = "Sum"
  threshold           = 0
  alarm_description   = "Alert when SES fails to write an incoming email to S3 or to notify SNS (${var.environment}). SES may retry for up to 36 hours."
  treat_missing_data  = "notBreaching"

  alarm_actions = [var.alarm_sns_topic_arn]
  ok_actions    = [var.alarm_sns_topic_arn]

  dimensions = {
    RuleName = aws_ses_receipt_rule.main.name
  }

  tags = {
    Name        = "ses-mail-ses-receipt-publish-failure-alarm-${var.environment}"
    Environment = var.environment
    Service     = "ses-mail"
  }
}

# CloudWatch alarm for receipt rule actions that SES gave up on
resource "aws_cloudwatch_metric_alarm" "ses_receipt_publish_expired" {
  count = var.monitoring_enabled ? 1 : 0

  alarm_name          = "ses-mail-ses-receipt-publish-expired-${var.environment}"
  comparison_operator = "GreaterThanThreshold"
  evaluation_periods  = 1
  metric_name         = "PublishExpired"
  namespace           = "AWS/SES"
  period              = 300
  statistic           = "Sum"
  threshold           = 0
  alarm_description   = "Alert when SES gives up processing an incoming email (${var.environment}). It may be missing from S3, or in S3 but never routed."
  treat_missing_data  = "notBreaching"

  alarm_actions = [var.alarm_sns_topic_arn]
  ok_actions    = [var.alarm_sns_topic_arn]

  dimensions = {
    RuleName = aws_ses_receipt_rule.main.name
  }

  tags = {
    Name        = "ses-mail-ses-receipt-publish-expired-alarm-${var.environment}"
    Environment = var.environment
    Service     = "ses-mail"
  }
}

# SES Configuration Set for outbound email tracking and metrics
resource "aws_ses_configuration_set" "outbound" {
  name = "ses-mail-outbound-${var.environment}"

  # Enable reputation metrics tracking (bounce/complaint rates)
  reputation_metrics_enabled = var.monitoring_enabled

  # Enable email sending through this configuration set
  sending_enabled = true
}

# Event destination for send events
resource "aws_ses_event_destination" "send" {
  name                   = "send-events"
  configuration_set_name = aws_ses_configuration_set.outbound.name
  enabled                = true
  matching_types         = ["send"]

  sns_destination {
    topic_arn = aws_sns_topic.outbound_send.arn
  }
}

# Event destination for delivery events
resource "aws_ses_event_destination" "delivery" {
  name                   = "delivery-events"
  configuration_set_name = aws_ses_configuration_set.outbound.name
  enabled                = true
  matching_types         = ["delivery"]

  sns_destination {
    topic_arn = aws_sns_topic.outbound_delivery.arn
  }
}

# Event destination for bounce events (includes both bounce and reject)
resource "aws_ses_event_destination" "bounce" {
  name                   = "bounce-events"
  configuration_set_name = aws_ses_configuration_set.outbound.name
  enabled                = true
  matching_types         = ["bounce", "reject"]

  sns_destination {
    topic_arn = aws_sns_topic.outbound_bounce.arn
  }
}

# Event destination for complaint events
resource "aws_ses_event_destination" "complaint" {
  name                   = "complaint-events"
  configuration_set_name = aws_ses_configuration_set.outbound.name
  enabled                = true
  matching_types         = ["complaint"]

  sns_destination {
    topic_arn = aws_sns_topic.outbound_complaint.arn
  }
}
