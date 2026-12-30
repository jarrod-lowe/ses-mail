# jmail: hands each email whose routing rule asks for jmail to jmail-email's queue.
# See docs/ARCHITECTURE.md. Everything here depends on var.jmail_deployment != null.
#
# It hangs off the event bus beside the Gmail and bounce handlers, and shares nothing
# with them that it could break. If it fails, mail is still delivered as usual.

# Where jmail-email publishes the address of its queue. jmail-email must be deployed first.
data "aws_ssm_parameter" "jmail_queue_arn" {
  count = var.jmail_deployment != null ? 1 : 0
  name  = "/published/${var.jmail_deployment}/jmail-email/received/arn"
}

# EventBridge rule for routing to jmail
resource "aws_cloudwatch_event_rule" "jmail" {
  count = var.jmail_deployment != null ? 1 : 0

  # jmail-email's queue policy lets in only this rule name and bus. Change both together.
  name           = "ses-mail-route-to-jmail-${var.environment}"
  description    = "Route emails with deliver-to-jmail action to jmail-email's queue"
  event_bus_name = aws_cloudwatch_event_bus.email_routing.name

  event_pattern = jsonencode({
    source      = ["ses.email.router"]
    detail-type = ["Email Routing Decision"]
    detail = {
      actions = {
        deliver-to-jmail = {
          count = [{ numeric = [">", 0] }]
        }
      }
    }
  })

  tags = {
    Name        = "ses-mail-route-to-jmail-${var.environment}"
    Environment = var.environment
    Service     = "ses-mail"
    Purpose     = "Route deliver-to-jmail actions to the jmail-email queue"
  }
}

# Dead letter queue for events that EventBridge could not deliver to jmail-email's queue
# No Lambda reads it. scripts/resend_to_jmail.py sends its events to jmail again.
resource "aws_sqs_queue" "jmail_dlq" {
  count = var.jmail_deployment != null ? 1 : 0
  name  = "ses-mail-jmail-dlq-${var.environment}"

  # Retain messages for 14 days to allow time for investigation
  message_retention_seconds = 1209600

  tags = {
    Name        = "ses-mail-jmail-dlq-${var.environment}"
    Environment = var.environment
    Service     = "ses-mail"
    Purpose     = "Dead letter queue for events that did not reach jmail"
  }
}

# IAM policy document for the jmail DLQ to allow EventBridge
data "aws_iam_policy_document" "jmail_dlq_eventbridge_access" {
  count = var.jmail_deployment != null ? 1 : 0

  statement {
    sid    = "AllowEventBridgeToSendMessage"
    effect = "Allow"

    principals {
      type        = "Service"
      identifiers = ["events.amazonaws.com"]
    }

    actions = [
      "SQS:SendMessage"
    ]

    resources = [
      aws_sqs_queue.jmail_dlq[0].arn
    ]

    condition {
      test     = "ArnEquals"
      variable = "aws:SourceArn"
      values   = [aws_cloudwatch_event_rule.jmail[0].arn]
    }
  }
}

# SQS queue policy to allow EventBridge to send messages to the jmail DLQ
resource "aws_sqs_queue_policy" "jmail_dlq_eventbridge" {
  count = var.jmail_deployment != null ? 1 : 0

  queue_url = aws_sqs_queue.jmail_dlq[0].id
  policy    = data.aws_iam_policy_document.jmail_dlq_eventbridge_access[0].json
}

# Target for the jmail rule (sends to jmail-email's SQS queue)
# It has no role, so jmail-email's queue policy alone decides what gets in.
resource "aws_cloudwatch_event_target" "jmail" {
  count = var.jmail_deployment != null ? 1 : 0

  rule           = aws_cloudwatch_event_rule.jmail[0].name
  event_bus_name = aws_cloudwatch_event_bus.email_routing.name
  target_id      = "jmail-email-queue"
  arn            = data.aws_ssm_parameter.jmail_queue_arn[0].insecure_value

  # Pass on only this block. The rest of the event holds the subject and headers.
  input_path = "$.detail.jmail"

  # Dead letter queue configuration for failed event deliveries
  dead_letter_config {
    arn = aws_sqs_queue.jmail_dlq[0].arn
  }

  # Retry policy for transient failures (the AWS defaults)
  retry_policy {
    maximum_event_age_in_seconds = 86400 # 24 hours
    maximum_retry_attempts       = 185
  }

  # EventBridge does not retry a refused delivery, so allow the DLQ before sending any
  depends_on = [aws_sqs_queue_policy.jmail_dlq_eventbridge]
}

# There is no FailedInvocations alarm. Only EventBridge writes to this DLQ, so the
# first alarm below already covers it.

# CloudWatch alarm for jmail DLQ messages
resource "aws_cloudwatch_metric_alarm" "jmail_dlq_alarm" {
  count = var.jmail_deployment != null && var.monitoring_enabled ? 1 : 0

  alarm_name          = "ses-mail-jmail-dlq-messages-${var.environment}"
  comparison_operator = "GreaterThanThreshold"
  evaluation_periods  = 1
  metric_name         = "ApproximateNumberOfMessagesVisible"
  namespace           = "AWS/SQS"
  period              = 300
  statistic           = "Maximum"
  threshold           = 0
  alarm_description   = "Alert when messages appear in the jmail DLQ (${var.environment}). Each one is an email that did not reach jmail. Other deliveries, such as Gmail, are not affected."
  treat_missing_data  = "notBreaching"

  alarm_actions = [var.alarm_sns_topic_arn]
  ok_actions    = [var.alarm_sns_topic_arn]

  dimensions = {
    QueueName = aws_sqs_queue.jmail_dlq[0].name
  }

  tags = {
    Name        = "ses-mail-jmail-dlq-messages-alarm-${var.environment}"
    Environment = var.environment
    Service     = "ses-mail"
  }
}

# CloudWatch alarm for jmail DLQ messages at risk of expiring
resource "aws_cloudwatch_metric_alarm" "jmail_dlq_expiry_alarm" {
  count = var.jmail_deployment != null && var.monitoring_enabled ? 1 : 0

  alarm_name          = "ses-mail-jmail-dlq-expiry-${var.environment}"
  comparison_operator = "GreaterThanThreshold"
  evaluation_periods  = 1
  metric_name         = "ApproximateAgeOfOldestMessage"
  namespace           = "AWS/SQS"
  period              = 300
  statistic           = "Maximum"
  threshold           = 604800 # 7 days
  alarm_description   = "Alert when a message has been in the jmail DLQ for 7 days (${var.environment}). SQS deletes a message 14 days after it was first sent."
  treat_missing_data  = "notBreaching"

  alarm_actions = [var.alarm_sns_topic_arn]
  ok_actions    = [var.alarm_sns_topic_arn]

  dimensions = {
    QueueName = aws_sqs_queue.jmail_dlq[0].name
  }

  tags = {
    Name        = "ses-mail-jmail-dlq-expiry-alarm-${var.environment}"
    Environment = var.environment
    Service     = "ses-mail"
  }
}

# CloudWatch alarm for events that EventBridge could not put on the jmail DLQ either
resource "aws_cloudwatch_metric_alarm" "jmail_rule_dlq_failures" {
  count = var.jmail_deployment != null && var.monitoring_enabled ? 1 : 0

  alarm_name          = "ses-mail-jmail-rule-dlq-failures-${var.environment}"
  comparison_operator = "GreaterThanThreshold"
  evaluation_periods  = 1
  metric_name         = "InvocationsFailedToBeSentToDlq"
  namespace           = "AWS/Events"
  period              = 300
  statistic           = "Sum"
  threshold           = 0
  alarm_description   = "Alert when EventBridge cannot write an undelivered event to the jmail DLQ (${var.environment}). Other deliveries are not affected, but jmail has lost that event."
  treat_missing_data  = "notBreaching"

  alarm_actions = [var.alarm_sns_topic_arn]
  ok_actions    = [var.alarm_sns_topic_arn]

  dimensions = {
    EventBusName = aws_cloudwatch_event_bus.email_routing.name
    RuleName     = aws_cloudwatch_event_rule.jmail[0].name
  }

  tags = {
    Name        = "ses-mail-jmail-rule-dlq-failures-alarm-${var.environment}"
    Environment = var.environment
    Service     = "ses-mail"
  }
}
