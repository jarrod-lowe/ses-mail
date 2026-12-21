# CloudWatch alarm for missing canary Step Function invocations (ExecutionsStarted)
resource "aws_cloudwatch_metric_alarm" "canary_schedule_missing" {
  count = var.monitoring_enabled ? 1 : 0

  alarm_name          = "ses-mail-canary-schedule-missing-${var.environment}"
  comparison_operator = "LessThanThreshold"
  evaluation_periods  = 1
  metric_name         = "ExecutionsStarted"
  namespace           = "AWS/States"
  period              = 4500 # 75 minutes
  statistic           = "Sum"
  threshold           = 1
  alarm_description   = "Alert if canary Step Function was not started in the last 75 minutes (schedule failure)"
  alarm_actions       = [var.alarm_sns_topic_arn]
  ok_actions          = [var.alarm_sns_topic_arn]
  treat_missing_data  = "breaching"
  dimensions = {
    StateMachineArn = aws_sfn_state_machine.canary_monitor.arn
  }
  tags = {
    Name        = "ses-mail-canary-schedule-missing-${var.environment}"
    Environment = var.environment
    Service     = "ses-mail"
  }
}
# ===========================
# EventBridge Event Bus
# ===========================

# Custom Event Bus for email routing
resource "aws_cloudwatch_event_bus" "email_routing" {
  name = "ses-mail-email-routing-${var.environment}"

  tags = {
    Name        = "ses-mail-email-routing-${var.environment}"
    Environment = var.environment
    Service     = "ses-mail"
    Purpose     = "Event bus for routing enriched email messages to handlers"
  }
}

# ===========================
# IAM Role for EventBridge Rules
# ===========================

# IAM policy document for EventBridge assume role
data "aws_iam_policy_document" "eventbridge_assume_role" {
  statement {
    effect  = "Allow"
    actions = ["sts:AssumeRole"]

    principals {
      type        = "Service"
      identifiers = ["events.amazonaws.com"]
    }
  }
}

# IAM role for EventBridge rules to send messages to SQS
resource "aws_iam_role" "eventbridge_sqs" {
  name               = "ses-mail-eventbridge-sqs-${var.environment}"
  assume_role_policy = data.aws_iam_policy_document.eventbridge_assume_role.json

  tags = {
    Name        = "ses-mail-eventbridge-sqs-${var.environment}"
    Environment = var.environment
    Service     = "ses-mail"
  }
}

# IAM policy document for EventBridge to send messages to SQS queues
data "aws_iam_policy_document" "eventbridge_sqs_access" {
  statement {
    effect = "Allow"
    actions = [
      "sqs:SendMessage"
    ]
    resources = [
      aws_sqs_queue.gmail_forwarder.arn,
      aws_sqs_queue.bouncer.arn
    ]
  }
}

# IAM policy for EventBridge to access SQS
resource "aws_iam_role_policy" "eventbridge_sqs_access" {
  name   = "eventbridge-sqs-access-${var.environment}"
  role   = aws_iam_role.eventbridge_sqs.id
  policy = data.aws_iam_policy_document.eventbridge_sqs_access.json
}

# IAM policy document for CloudWatch Logs to allow EventBridge access
data "aws_iam_policy_document" "cloudwatch_logs_eventbridge_access" {
  statement {
    effect = "Allow"

    principals {
      type        = "Service"
      identifiers = ["events.amazonaws.com"]
    }

    actions = [
      "logs:CreateLogStream",
      "logs:PutLogEvents"
    ]

    resources = ["${aws_cloudwatch_log_group.eventbridge_logs.arn}:*"]
  }
}

# IAM policy document for EventBridge to start Step Function executions
data "aws_iam_policy_document" "eventbridge_stepfunctions_access" {
  statement {
    effect = "Allow"
    actions = [
      "states:StartExecution"
    ]
    resources = [
      aws_sfn_state_machine.token_monitor.arn,
      aws_sfn_state_machine.canary_monitor.arn,
    ]
  }
}

# ===========================
# EventBridge Rules and Targets
# ===========================

# Debug rule: Catch all events from router to CloudWatch Logs for debugging
resource "aws_cloudwatch_event_rule" "debug_catch_all" {
  name           = "ses-mail-debug-catch-all-${var.environment}"
  description    = "Debug: Catch all events from router to verify they arrive at Event Bus"
  event_bus_name = aws_cloudwatch_event_bus.email_routing.name
  state          = "ENABLED" # Temporarily disabled to test if it's interfering

  # Match ALL events from router regardless of detail content
  event_pattern = jsonencode({
    source = ["ses.email.router"]
  })

  tags = {
    Name        = "ses-mail-debug-catch-all-${var.environment}"
    Environment = var.environment
    Service     = "ses-mail"
    Purpose     = "Debug rule to verify events arrive at Event Bus"
  }
}

# Target for debug rule: send to CloudWatch Logs
resource "aws_cloudwatch_event_target" "debug_catch_all" {
  rule           = aws_cloudwatch_event_rule.debug_catch_all.name
  event_bus_name = aws_cloudwatch_event_bus.email_routing.name
  target_id      = "debug-logs"
  arn            = aws_cloudwatch_log_group.eventbridge_logs.arn
}

# EventBridge rule for routing to Gmail forwarder
resource "aws_cloudwatch_event_rule" "gmail_forwarder" {
  name           = "ses-mail-route-to-gmail-${var.environment}"
  description    = "Route emails with forward-to-gmail action to Gmail forwarder queue"
  event_bus_name = aws_cloudwatch_event_bus.email_routing.name

  # Match events from router enrichment with forward-to-gmail action
  # Router returns actions object with counts and targets arrays
  event_pattern = jsonencode({
    source      = ["ses.email.router"]
    detail-type = ["Email Routing Decision"]
    detail = {
      actions = {
        forward-to-gmail = {
          count = [{ numeric = [">", 0] }]
        }
      }
    }
  })

  tags = {
    Name        = "ses-mail-route-to-gmail-${var.environment}"
    Environment = var.environment
    Service     = "ses-mail"
    Purpose     = "Route forward-to-gmail actions to Gmail forwarder queue"
  }
}

# Target for Gmail forwarder rule (sends to SQS queue)
resource "aws_cloudwatch_event_target" "gmail_forwarder" {
  rule           = aws_cloudwatch_event_rule.gmail_forwarder.name
  event_bus_name = aws_cloudwatch_event_bus.email_routing.name
  target_id      = "gmail-forwarder-queue"
  arn            = aws_sqs_queue.gmail_forwarder.arn
  role_arn       = aws_iam_role.eventbridge_sqs.arn

  # Dead letter queue configuration for failed event deliveries
  dead_letter_config {
    arn = aws_sqs_queue.gmail_forwarder_dlq.arn
  }

  # Retry policy for transient failures
  retry_policy {
    maximum_event_age_in_seconds = 3600 # 1 hour
    maximum_retry_attempts       = 2
  }
}

# EventBridge rule for routing to bouncer
resource "aws_cloudwatch_event_rule" "bouncer" {
  name           = "ses-mail-route-to-bouncer-${var.environment}"
  description    = "Route emails with bounce action to bouncer queue"
  event_bus_name = aws_cloudwatch_event_bus.email_routing.name

  # Match events from router enrichment with bounce action
  # Router returns actions object with counts and targets arrays
  event_pattern = jsonencode({
    source      = ["ses.email.router"]
    detail-type = ["Email Routing Decision"]
    detail = {
      actions = {
        bounce = {
          count = [{ numeric = [">", 0] }]
        }
      }
    }
  })

  tags = {
    Name        = "ses-mail-route-to-bouncer-${var.environment}"
    Environment = var.environment
    Service     = "ses-mail"
    Purpose     = "Route bounce actions to bouncer queue"
  }
}

# Target for bouncer rule (sends to SQS queue)
resource "aws_cloudwatch_event_target" "bouncer" {
  rule           = aws_cloudwatch_event_rule.bouncer.name
  event_bus_name = aws_cloudwatch_event_bus.email_routing.name
  target_id      = "bouncer-queue"
  arn            = aws_sqs_queue.bouncer.arn
  role_arn       = aws_iam_role.eventbridge_sqs.arn

  # Dead letter queue configuration for failed event deliveries
  dead_letter_config {
    arn = aws_sqs_queue.bouncer_dlq.arn
  }

  # Retry policy for transient failures
  retry_policy {
    maximum_event_age_in_seconds = 3600 # 1 hour
    maximum_retry_attempts       = 2
  }
}

# ===========================
# SQS Queue Policies for EventBridge
# ===========================

# IAM policy document for Gmail forwarder queue to allow EventBridge
data "aws_iam_policy_document" "gmail_forwarder_eventbridge_access" {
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
      aws_sqs_queue.gmail_forwarder.arn
    ]

    condition {
      test     = "ArnEquals"
      variable = "aws:SourceArn"
      values   = [aws_cloudwatch_event_rule.gmail_forwarder.arn]
    }
  }
}

# SQS queue policy to allow EventBridge to send messages to Gmail forwarder queue
resource "aws_sqs_queue_policy" "gmail_forwarder_eventbridge" {
  queue_url = aws_sqs_queue.gmail_forwarder.id
  policy    = data.aws_iam_policy_document.gmail_forwarder_eventbridge_access.json
}

# IAM policy document for bouncer queue to allow EventBridge
data "aws_iam_policy_document" "bouncer_eventbridge_access" {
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
      aws_sqs_queue.bouncer.arn
    ]

    condition {
      test     = "ArnEquals"
      variable = "aws:SourceArn"
      values   = [aws_cloudwatch_event_rule.bouncer.arn]
    }
  }
}

# SQS queue policy to allow EventBridge to send messages to bouncer queue
resource "aws_sqs_queue_policy" "bouncer_eventbridge" {
  queue_url = aws_sqs_queue.bouncer.id
  policy    = data.aws_iam_policy_document.bouncer_eventbridge_access.json
}

# ===========================
# CloudWatch Alarms for EventBridge
# ===========================

# CloudWatch log group for EventBridge Event Bus
# Note: EventBridge doesn't automatically create log groups, so we create it manually
resource "aws_cloudwatch_log_group" "eventbridge_logs" {
  name              = "/aws/events/${aws_cloudwatch_event_bus.email_routing.name}"
  retention_in_days = 30

  tags = {
    Name        = "ses-mail-eventbridge-logs-${var.environment}"
    Environment = var.environment
    Service     = "ses-mail"
  }
}

# Resource policy to allow EventBridge to write to CloudWatch Logs
resource "aws_cloudwatch_log_resource_policy" "eventbridge_logs" {
  policy_name = "ses-mail-eventbridge-logs-${var.environment}"

  policy_document = data.aws_iam_policy_document.cloudwatch_logs_eventbridge_access.json
}

# CloudWatch metric filter for EventBridge rule failures (Gmail forwarder)
resource "aws_cloudwatch_log_metric_filter" "eventbridge_gmail_failures" {
  count = var.monitoring_enabled ? 1 : 0

  depends_on     = [aws_cloudwatch_log_group.eventbridge_logs]
  name           = "ses-mail-eventbridge-gmail-failures-${var.environment}"
  log_group_name = "/aws/events/${aws_cloudwatch_event_bus.email_routing.name}"
  pattern        = "[time, request_id, event_id, rule_name=${aws_cloudwatch_event_rule.gmail_forwarder.name}, ...]"

  metric_transformation {
    name      = "EventBridgeGmailRuleFailures"
    namespace = "SESMail/${var.environment}"
    value     = "1"
    unit      = "Count"
  }
}

# CloudWatch alarm for EventBridge Gmail forwarder rule failures
resource "aws_cloudwatch_metric_alarm" "eventbridge_gmail_failures" {
  count = var.monitoring_enabled ? 1 : 0

  alarm_name          = "ses-mail-eventbridge-gmail-failures-${var.environment}"
  comparison_operator = "GreaterThanThreshold"
  evaluation_periods  = 1
  metric_name         = "EventBridgeGmailRuleFailures"
  namespace           = "SESMail/${var.environment}"
  period              = 300
  statistic           = "Sum"
  threshold           = 0
  alarm_description   = "Alert when EventBridge Gmail forwarder rule fails to deliver events"
  alarm_actions       = [var.alarm_sns_topic_arn]
  ok_actions          = [var.alarm_sns_topic_arn]
  treat_missing_data  = "notBreaching"

  tags = {
    Name        = "ses-mail-eventbridge-gmail-failures-${var.environment}"
    Environment = var.environment
    Service     = "ses-mail"
  }
}

# CloudWatch metric filter for EventBridge rule failures (Bouncer)
resource "aws_cloudwatch_log_metric_filter" "eventbridge_bouncer_failures" {
  count = var.monitoring_enabled ? 1 : 0

  depends_on     = [aws_cloudwatch_log_group.eventbridge_logs]
  name           = "ses-mail-eventbridge-bouncer-failures-${var.environment}"
  log_group_name = "/aws/events/${aws_cloudwatch_event_bus.email_routing.name}"
  pattern        = "[time, request_id, event_id, rule_name=${aws_cloudwatch_event_rule.bouncer.name}, ...]"

  metric_transformation {
    name      = "EventBridgeBouncerRuleFailures"
    namespace = "SESMail/${var.environment}"
    value     = "1"
    unit      = "Count"
  }
}

# CloudWatch alarm for EventBridge bouncer rule failures
resource "aws_cloudwatch_metric_alarm" "eventbridge_bouncer_failures" {
  count = var.monitoring_enabled ? 1 : 0

  alarm_name          = "ses-mail-eventbridge-bouncer-failures-${var.environment}"
  comparison_operator = "GreaterThanThreshold"
  evaluation_periods  = 1
  metric_name         = "EventBridgeBouncerRuleFailures"
  namespace           = "SESMail/${var.environment}"
  period              = 300
  statistic           = "Sum"
  threshold           = 0
  alarm_description   = "Alert when EventBridge bouncer rule fails to deliver events"
  alarm_actions       = [var.alarm_sns_topic_arn]
  ok_actions          = [var.alarm_sns_topic_arn]
  treat_missing_data  = "notBreaching"

  tags = {
    Name        = "ses-mail-eventbridge-bouncer-failures-${var.environment}"
    Environment = var.environment
    Service     = "ses-mail"
  }
}

# ===========================
# EventBridge Rule for Token Expiration Monitoring
# ===========================

# IAM role for EventBridge to invoke Step Functions
resource "aws_iam_role" "eventbridge_stepfunctions" {
  name = "ses-mail-eventbridge-stepfunctions-${var.environment}"

  assume_role_policy = data.aws_iam_policy_document.eventbridge_assume_role.json

  tags = {
    Name        = "ses-mail-eventbridge-stepfunctions-${var.environment}"
    Environment = var.environment
    Service     = "ses-mail"
    Purpose     = "EventBridge role to invoke Step Functions"
  }
}

# IAM policy for EventBridge to start Step Function executions
resource "aws_iam_role_policy" "eventbridge_stepfunctions_access" {
  name = "stepfunctions-start-execution"
  role = aws_iam_role.eventbridge_stepfunctions.id

  policy = data.aws_iam_policy_document.eventbridge_stepfunctions_access.json
}

# EventBridge rule to trigger token monitor every 5 minutes
resource "aws_cloudwatch_event_rule" "token_monitor_schedule" {
  name                = "ses-mail-token-monitor-schedule-${var.environment}"
  description         = "Trigger Gmail token expiration monitoring every 5 minutes"
  schedule_expression = "rate(5 minutes)"
  # The token monitor only publishes metrics, so there is no point running it without monitoring
  state = var.monitoring_enabled ? "ENABLED" : "DISABLED"

  tags = {
    Name        = "ses-mail-token-monitor-schedule-${var.environment}"
    Environment = var.environment
    Service     = "ses-mail"
    Purpose     = "Schedule token expiration monitoring"
  }
}

# EventBridge target to invoke token monitor Step Function
resource "aws_cloudwatch_event_target" "token_monitor" {
  rule      = aws_cloudwatch_event_rule.token_monitor_schedule.name
  target_id = "token-monitor-stepfunction"
  arn       = aws_sfn_state_machine.token_monitor.arn
  role_arn  = aws_iam_role.eventbridge_stepfunctions.arn

  retry_policy {
    maximum_event_age_in_seconds = 300
    maximum_retry_attempts       = 2
  }
}

# ===========================
# Canary Monitor Scheduling
# ===========================

# EventBridge rule to trigger canary monitor every hour
resource "aws_cloudwatch_event_rule" "canary_monitor_schedule" {
  name                = "ses-mail-canary-monitor-schedule-${var.environment}"
  description         = "Trigger canary monitor Step Function every hour to validate email processing pipeline"
  schedule_expression = "rate(1 hour)"
  state               = "ENABLED"

  tags = {
    Name        = "ses-mail-canary-monitor-schedule-${var.environment}"
    Environment = var.environment
    ManagedBy   = "terraform"
    Project     = "ses-mail"
    Purpose     = "Schedule canary test execution"
  }
}

# EventBridge target to invoke canary monitor Step Function
resource "aws_cloudwatch_event_target" "canary_monitor" {
  rule      = aws_cloudwatch_event_rule.canary_monitor_schedule.name
  target_id = "canary-monitor-stepfunction"
  arn       = aws_sfn_state_machine.canary_monitor.arn
  role_arn  = aws_iam_role.eventbridge_stepfunctions.arn
}
