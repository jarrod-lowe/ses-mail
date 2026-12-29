# Event keeper: for every email the router handles, stores the few fields that jmail
# will need to receive it again later. See docs/ARCHITECTURE.md.
#
# It hangs off the event bus beside the Gmail and bounce handlers, and shares nothing
# with them that it could break. If it fails, mail is still delivered as usual.

# ===========================
# Queue
# ===========================

# Dead letter queue for the event keeper
resource "aws_sqs_queue" "event_keeper_dlq" {
  name = "ses-mail-event-keeper-dlq-${var.environment}"

  # Retain messages for 14 days to allow time for investigation
  message_retention_seconds = 1209600

  tags = {
    Name        = "ses-mail-event-keeper-dlq-${var.environment}"
    Environment = var.environment
    Service     = "ses-mail"
    Purpose     = "Dead letter queue for the event keeper"
  }
}

# Event keeper queue (receives every router event from EventBridge Event Bus)
resource "aws_sqs_queue" "event_keeper" {
  name = "ses-mail-event-keeper-${var.environment}"

  # Message retention: 4 days (default)
  message_retention_seconds = 345600

  # Visibility timeout: 180 seconds (6 times the Lambda timeout of 30 seconds)
  # This is also the wait before a failed event is tried again
  visibility_timeout_seconds = 180

  # Dead letter queue configuration
  redrive_policy = jsonencode({
    deadLetterTargetArn = aws_sqs_queue.event_keeper_dlq.arn
    maxReceiveCount     = 5 # Reaches the DLQ after about 15 minutes
  })

  tags = {
    Name        = "ses-mail-event-keeper-${var.environment}"
    Environment = var.environment
    Service     = "ses-mail"
    Purpose     = "Queue of router events to store"
  }
}

# IAM policy document for the event keeper queue to allow EventBridge
data "aws_iam_policy_document" "event_keeper_eventbridge_access" {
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
      aws_sqs_queue.event_keeper.arn
    ]

    condition {
      test     = "ArnEquals"
      variable = "aws:SourceArn"
      values   = [aws_cloudwatch_event_rule.event_keeper.arn]
    }
  }
}

# SQS queue policy to allow EventBridge to send messages to the event keeper queue
resource "aws_sqs_queue_policy" "event_keeper_eventbridge" {
  queue_url = aws_sqs_queue.event_keeper.id
  policy    = data.aws_iam_policy_document.event_keeper_eventbridge_access.json
}

# IAM policy document for the event keeper DLQ to allow EventBridge
# EventBridge writes to a DLQ as the service, not with the target's role
data "aws_iam_policy_document" "event_keeper_dlq_eventbridge_access" {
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
      aws_sqs_queue.event_keeper_dlq.arn
    ]

    condition {
      test     = "ArnEquals"
      variable = "aws:SourceArn"
      values   = [aws_cloudwatch_event_rule.event_keeper.arn]
    }
  }
}

# SQS queue policy to allow EventBridge to send messages to the event keeper DLQ
resource "aws_sqs_queue_policy" "event_keeper_dlq_eventbridge" {
  queue_url = aws_sqs_queue.event_keeper_dlq.id
  policy    = data.aws_iam_policy_document.event_keeper_dlq_eventbridge_access.json
}

# ===========================
# EventBridge Rule
# ===========================

# EventBridge rule for every router event
resource "aws_cloudwatch_event_rule" "event_keeper" {
  name           = "ses-mail-route-to-event-keeper-${var.environment}"
  description    = "Send every router event to the event keeper queue"
  event_bus_name = aws_cloudwatch_event_bus.email_routing.name

  # No filter on actions: mail that is only stored, dropped or bounced is kept too
  event_pattern = jsonencode({
    source      = ["ses.email.router"]
    detail-type = ["Email Routing Decision"]
  })

  tags = {
    Name        = "ses-mail-route-to-event-keeper-${var.environment}"
    Environment = var.environment
    Service     = "ses-mail"
    Purpose     = "Send every router event to the event keeper queue"
  }
}

# Target for the event keeper rule (sends to SQS queue)
resource "aws_cloudwatch_event_target" "event_keeper" {
  rule           = aws_cloudwatch_event_rule.event_keeper.name
  event_bus_name = aws_cloudwatch_event_bus.email_routing.name
  target_id      = "event-keeper-queue"
  arn            = aws_sqs_queue.event_keeper.arn
  role_arn       = aws_iam_role.eventbridge_sqs.arn

  # Dead letter queue configuration for failed event deliveries
  dead_letter_config {
    arn = aws_sqs_queue.event_keeper_dlq.arn
  }

  # Retry policy for transient failures (the AWS defaults)
  retry_policy {
    maximum_event_age_in_seconds = 86400 # 24 hours
    maximum_retry_attempts       = 185
  }

  # EventBridge does not retry a refused delivery, so allow it before sending any
  depends_on = [
    aws_iam_role_policy.eventbridge_event_keeper_sqs_access,
    aws_sqs_queue_policy.event_keeper_eventbridge,
    aws_sqs_queue_policy.event_keeper_dlq_eventbridge
  ]
}

# IAM policy document for EventBridge to send messages to the event keeper queue
data "aws_iam_policy_document" "eventbridge_event_keeper_sqs_access" {
  statement {
    effect = "Allow"
    actions = [
      "sqs:SendMessage"
    ]
    resources = [
      aws_sqs_queue.event_keeper.arn
    ]
  }
}

# IAM policy for EventBridge to access the event keeper queue
# Separate from the policy for the mail handlers' queues, so that one is not changed
resource "aws_iam_role_policy" "eventbridge_event_keeper_sqs_access" {
  name   = "eventbridge-event-keeper-sqs-access-${var.environment}"
  role   = aws_iam_role.eventbridge_sqs.id
  policy = data.aws_iam_policy_document.eventbridge_event_keeper_sqs_access.json
}

# ===========================
# Lambda Function
# ===========================

# Archive the event keeper Lambda function code (single file, no dependencies)
data "archive_file" "event_keeper_zip" {
  type        = "zip"
  source_file = "${path.module}/lambda/event_keeper.py"
  output_path = "${path.module}/lambda/event_keeper.zip"
}

# Lambda function for storing router events (triggered by SQS)
resource "aws_lambda_function" "event_keeper" {
  filename         = data.archive_file.event_keeper_zip.output_path
  function_name    = "ses-mail-event-keeper-${var.environment}"
  role             = aws_iam_role.lambda_event_keeper_execution.arn
  handler          = "event_keeper.lambda_handler"
  source_code_hash = data.archive_file.event_keeper_zip.output_base64sha256
  runtime          = "python3.12"
  timeout          = 30 # Changing this also affects the queue's visibility timeout
  memory_size      = 128

  # Attach shared layer for dependencies
  layers = [aws_lambda_layer_version.shared.arn]

  # Enable X-Ray tracing for distributed tracing
  tracing_config {
    mode = "Active"
  }

  environment {
    variables = {
      EMAIL_BUCKET = aws_s3_bucket.email_storage.id
    }
  }

  depends_on = [
    aws_iam_role_policy_attachment.lambda_event_keeper_basic_execution,
    aws_iam_role_policy_attachment.lambda_event_keeper_xray_access,
    aws_iam_role_policy.lambda_event_keeper_access
  ]
}

# CloudWatch Log Group for the event keeper Lambda function
# The logs hold message IDs, but no addresses or subjects
resource "aws_cloudwatch_log_group" "lambda_event_keeper_logs" {
  name              = "/aws/lambda/${aws_lambda_function.event_keeper.function_name}"
  retention_in_days = 30
}

# Event source mapping for the event keeper Lambda
resource "aws_lambda_event_source_mapping" "event_keeper" {
  event_source_arn = aws_sqs_queue.event_keeper.arn
  function_name    = aws_lambda_function.event_keeper.arn

  # Process one message at a time to ensure proper error handling
  batch_size = 1

  # Few at once, so that a flood of mail leaves room for the mail handlers
  scaling_config {
    maximum_concurrency = 2
  }

  # Enable function response types for partial batch failures
  function_response_types = ["ReportBatchItemFailures"]

  depends_on = [
    aws_iam_role_policy_attachment.lambda_event_keeper_basic_execution,
    aws_iam_role_policy.lambda_event_keeper_access
  ]
}

# ===========================
# Lambda IAM Role
# ===========================

# IAM role for the event keeper Lambda function
resource "aws_iam_role" "lambda_event_keeper_execution" {
  name               = "ses-mail-lambda-event-keeper-${var.environment}"
  assume_role_policy = data.aws_iam_policy_document.lambda_assume_role.json
}

# Attach AWS managed policy for basic Lambda execution (CloudWatch Logs)
resource "aws_iam_role_policy_attachment" "lambda_event_keeper_basic_execution" {
  role       = aws_iam_role.lambda_event_keeper_execution.name
  policy_arn = "arn:aws:iam::aws:policy/service-role/AWSLambdaBasicExecutionRole"
}

# Attach X-Ray write access (for distributed tracing)
resource "aws_iam_role_policy_attachment" "lambda_event_keeper_xray_access" {
  role       = aws_iam_role.lambda_event_keeper_execution.name
  policy_arn = "arn:aws:iam::aws:policy/AWSXRayDaemonWriteAccess"
}

# IAM policy document for the event keeper Lambda
data "aws_iam_policy_document" "lambda_event_keeper_access" {
  statement {
    effect = "Allow"
    actions = [
      "sqs:ReceiveMessage",
      "sqs:DeleteMessage",
      "sqs:GetQueueAttributes"
    ]
    resources = [
      aws_sqs_queue.event_keeper.arn
    ]
  }

  # Write only, and only its own objects: it can neither read nor change raw emails
  statement {
    effect = "Allow"
    actions = [
      "s3:PutObject"
    ]
    resources = [
      "${aws_s3_bucket.email_storage.arn}/jmail-events/*"
    ]
  }
}

# IAM policy for the event keeper Lambda to read its queue and store events
resource "aws_iam_role_policy" "lambda_event_keeper_access" {
  name   = "lambda-event-keeper-access-${var.environment}"
  role   = aws_iam_role.lambda_event_keeper_execution.id
  policy = data.aws_iam_policy_document.lambda_event_keeper_access.json
}

# ===========================
# Alarms
# ===========================

# CloudWatch alarm for event keeper DLQ messages
resource "aws_cloudwatch_metric_alarm" "event_keeper_dlq_alarm" {
  count = var.monitoring_enabled ? 1 : 0

  alarm_name          = "ses-mail-event-keeper-dlq-messages-${var.environment}"
  comparison_operator = "GreaterThanThreshold"
  evaluation_periods  = 1
  metric_name         = "ApproximateNumberOfMessagesVisible"
  namespace           = "AWS/SQS"
  period              = 300
  statistic           = "Average"
  threshold           = 0
  alarm_description   = "Alert when messages appear in event keeper DLQ (${var.environment}). Mail is still delivered, but each one is an email that could not be sent to jmail again later."
  treat_missing_data  = "notBreaching"

  alarm_actions = [var.alarm_sns_topic_arn]
  ok_actions    = [var.alarm_sns_topic_arn]

  dimensions = {
    QueueName = aws_sqs_queue.event_keeper_dlq.name
  }

  tags = {
    Name        = "ses-mail-event-keeper-dlq-messages-alarm-${var.environment}"
    Environment = var.environment
    Service     = "ses-mail"
  }
}

# CloudWatch alarm for event keeper DLQ messages at risk of expiring
resource "aws_cloudwatch_metric_alarm" "event_keeper_dlq_expiry_alarm" {
  count = var.monitoring_enabled ? 1 : 0

  alarm_name          = "ses-mail-event-keeper-dlq-expiry-${var.environment}"
  comparison_operator = "GreaterThanThreshold"
  evaluation_periods  = 1
  metric_name         = "ApproximateAgeOfOldestMessage"
  namespace           = "AWS/SQS"
  period              = 300
  statistic           = "Maximum"
  threshold           = 604800 # 7 days
  alarm_description   = "Alert when a message has been in the event keeper DLQ for 7 days (${var.environment}). SQS deletes a message 14 days after it was first sent."
  treat_missing_data  = "notBreaching"

  alarm_actions = [var.alarm_sns_topic_arn]
  ok_actions    = [var.alarm_sns_topic_arn]

  dimensions = {
    QueueName = aws_sqs_queue.event_keeper_dlq.name
  }

  tags = {
    Name        = "ses-mail-event-keeper-dlq-expiry-alarm-${var.environment}"
    Environment = var.environment
    Service     = "ses-mail"
  }
}

# CloudWatch alarm for events that EventBridge could not put on the event keeper queue
resource "aws_cloudwatch_metric_alarm" "event_keeper_rule_failed_invocations" {
  count = var.monitoring_enabled ? 1 : 0

  alarm_name          = "ses-mail-event-keeper-rule-failed-invocations-${var.environment}"
  comparison_operator = "GreaterThanThreshold"
  evaluation_periods  = 1
  metric_name         = "FailedInvocations"
  namespace           = "AWS/Events"
  period              = 300
  statistic           = "Sum"
  threshold           = 0
  alarm_description   = "Alert when EventBridge gives up putting an event on the event keeper queue (${var.environment}). It should be in the event keeper DLQ."
  treat_missing_data  = "notBreaching"

  alarm_actions = [var.alarm_sns_topic_arn]
  ok_actions    = [var.alarm_sns_topic_arn]

  dimensions = {
    EventBusName = aws_cloudwatch_event_bus.email_routing.name
    RuleName     = aws_cloudwatch_event_rule.event_keeper.name
  }

  tags = {
    Name        = "ses-mail-event-keeper-rule-failed-invocations-alarm-${var.environment}"
    Environment = var.environment
    Service     = "ses-mail"
  }
}

# CloudWatch alarm for events that EventBridge could not put on the event keeper DLQ either
resource "aws_cloudwatch_metric_alarm" "event_keeper_rule_dlq_failures" {
  count = var.monitoring_enabled ? 1 : 0

  alarm_name          = "ses-mail-event-keeper-rule-dlq-failures-${var.environment}"
  comparison_operator = "GreaterThanThreshold"
  evaluation_periods  = 1
  metric_name         = "InvocationsFailedToBeSentToDlq"
  namespace           = "AWS/Events"
  period              = 300
  statistic           = "Sum"
  threshold           = 0
  alarm_description   = "Alert when EventBridge cannot write an undelivered event to the event keeper DLQ (${var.environment}). Mail is still delivered, but that event is lost."
  treat_missing_data  = "notBreaching"

  alarm_actions = [var.alarm_sns_topic_arn]
  ok_actions    = [var.alarm_sns_topic_arn]

  dimensions = {
    EventBusName = aws_cloudwatch_event_bus.email_routing.name
    RuleName     = aws_cloudwatch_event_rule.event_keeper.name
  }

  tags = {
    Name        = "ses-mail-event-keeper-rule-dlq-failures-alarm-${var.environment}"
    Environment = var.environment
    Service     = "ses-mail"
  }
}
