# ===========================
# Router Enrichment Dead Letter Queue
# ===========================

# Dead letter queue for the router Lambda. Lambda writes to it directly: SNS
# invokes the router, so there is no source queue to redrive messages to.
resource "aws_sqs_queue" "router_enrichment_dlq" {
  name = "ses-mail-router-enrichment-dlq-${var.environment}"

  # Retain messages for 14 days to allow time for investigation
  message_retention_seconds = 1209600

  tags = {
    Name        = "ses-mail-router-enrichment-dlq-${var.environment}"
    Environment = var.environment
    Service     = "ses-mail"
    Purpose     = "Dead letter queue for router enrichment"
  }
}

# CloudWatch alarm for router DLQ messages
resource "aws_cloudwatch_metric_alarm" "router_enrichment_dlq_alarm" {
  count = var.monitoring_enabled ? 1 : 0

  alarm_name          = "ses-mail-router-enrichment-dlq-messages-${var.environment}"
  comparison_operator = "GreaterThanThreshold"
  evaluation_periods  = 1
  metric_name         = "ApproximateNumberOfMessagesVisible"
  namespace           = "AWS/SQS"
  period              = 300
  statistic           = "Maximum"
  threshold           = 0
  alarm_description   = "Alert when messages appear in router enrichment DLQ. Each one is an email that reached no handler."
  treat_missing_data  = "notBreaching"

  alarm_actions = [var.alarm_sns_topic_arn]
  ok_actions    = [var.alarm_sns_topic_arn]

  dimensions = {
    QueueName = aws_sqs_queue.router_enrichment_dlq.name
  }

  tags = {
    Name        = "ses-mail-router-enrichment-dlq-alarm-${var.environment}"
    Environment = var.environment
    Service     = "ses-mail"
  }
}

# CloudWatch alarm for router DLQ messages at risk of expiring
resource "aws_cloudwatch_metric_alarm" "router_enrichment_dlq_expiry_alarm" {
  count = var.monitoring_enabled ? 1 : 0

  alarm_name          = "ses-mail-router-enrichment-dlq-expiry-${var.environment}"
  comparison_operator = "GreaterThanThreshold"
  evaluation_periods  = 1
  metric_name         = "ApproximateAgeOfOldestMessage"
  namespace           = "AWS/SQS"
  period              = 300
  statistic           = "Maximum"
  threshold           = 604800 # 7 days
  alarm_description   = "Alert when a message has been in the router enrichment DLQ for 7 days. SQS deletes a message 14 days after it was first sent."
  treat_missing_data  = "notBreaching"

  alarm_actions = [var.alarm_sns_topic_arn]
  ok_actions    = [var.alarm_sns_topic_arn]

  dimensions = {
    QueueName = aws_sqs_queue.router_enrichment_dlq.name
  }

  tags = {
    Name        = "ses-mail-router-enrichment-dlq-expiry-alarm-${var.environment}"
    Environment = var.environment
    Service     = "ses-mail"
  }
}

# ===========================
# Gmail Forwarder Queue Infrastructure
# ===========================

# Dead letter queue for Gmail forwarder
resource "aws_sqs_queue" "gmail_forwarder_dlq" {
  name = "ses-mail-gmail-forwarder-dlq-${var.environment}"

  # Retain messages for 14 days to allow time for investigation
  message_retention_seconds = 1209600

  tags = {
    Name        = "ses-mail-gmail-forwarder-dlq-${var.environment}"
    Environment = var.environment
    Service     = "ses-mail"
    Purpose     = "Dead letter queue for Gmail forwarder handler"
  }
}

# Gmail forwarder queue (receives messages from EventBridge Event Bus)
resource "aws_sqs_queue" "gmail_forwarder" {
  name = "ses-mail-gmail-forwarder-${var.environment}"

  # Message retention: 4 days (default)
  message_retention_seconds = 345600

  # Visibility timeout: 360 seconds (Gmail forwarder lambda timeout is 60s, using 6x = 360s)
  # This is also the wait before a failed email is tried again
  visibility_timeout_seconds = 360

  # Dead letter queue configuration
  redrive_policy = jsonencode({
    deadLetterTargetArn = aws_sqs_queue.gmail_forwarder_dlq.arn
    maxReceiveCount     = 5 # Reaches the DLQ after about 30 minutes
  })

  tags = {
    Name        = "ses-mail-gmail-forwarder-${var.environment}"
    Environment = var.environment
    Service     = "ses-mail"
    Purpose     = "Handler queue for Gmail forwarding actions"
  }
}

# CloudWatch alarm for Gmail forwarder DLQ messages
resource "aws_cloudwatch_metric_alarm" "gmail_forwarder_dlq_alarm" {
  count = var.monitoring_enabled ? 1 : 0

  alarm_name          = "ses-mail-gmail-forwarder-dlq-messages-${var.environment}"
  comparison_operator = "GreaterThanThreshold"
  evaluation_periods  = 1
  metric_name         = "ApproximateNumberOfMessagesVisible"
  namespace           = "AWS/SQS"
  period              = 300
  statistic           = "Average"
  threshold           = 0
  alarm_description   = "Alert when messages appear in Gmail forwarder DLQ"
  treat_missing_data  = "notBreaching"

  alarm_actions = [var.alarm_sns_topic_arn]
  ok_actions    = [var.alarm_sns_topic_arn]

  dimensions = {
    QueueName = aws_sqs_queue.gmail_forwarder_dlq.name
  }

  tags = {
    Name        = "ses-mail-gmail-forwarder-dlq-alarm-${var.environment}"
    Environment = var.environment
    Service     = "ses-mail"
  }
}

# CloudWatch alarm for Gmail forwarder queue age (messages waiting too long)
resource "aws_cloudwatch_metric_alarm" "gmail_forwarder_queue_age_alarm" {
  count = var.monitoring_enabled ? 1 : 0

  alarm_name          = "ses-mail-gmail-forwarder-queue-age-${var.environment}"
  comparison_operator = "GreaterThanThreshold"
  evaluation_periods  = 2
  metric_name         = "ApproximateAgeOfOldestMessage"
  namespace           = "AWS/SQS"
  period              = 300
  statistic           = "Maximum"
  threshold           = 900 # 15 minutes: allows for two retries, 6 minutes apart
  alarm_description   = "Alert when messages in Gmail forwarder queue are older than 15 minutes"
  treat_missing_data  = "notBreaching"

  alarm_actions = [var.alarm_sns_topic_arn]
  ok_actions    = [var.alarm_sns_topic_arn]

  dimensions = {
    QueueName = aws_sqs_queue.gmail_forwarder.name
  }

  tags = {
    Name        = "ses-mail-gmail-forwarder-queue-age-alarm-${var.environment}"
    Environment = var.environment
    Service     = "ses-mail"
  }
}

# CloudWatch alarm for Gmail forwarder DLQ messages at risk of expiring
resource "aws_cloudwatch_metric_alarm" "gmail_forwarder_dlq_expiry_alarm" {
  count = var.monitoring_enabled ? 1 : 0

  alarm_name          = "ses-mail-gmail-forwarder-dlq-expiry-${var.environment}"
  comparison_operator = "GreaterThanThreshold"
  evaluation_periods  = 1
  metric_name         = "ApproximateAgeOfOldestMessage"
  namespace           = "AWS/SQS"
  period              = 300
  statistic           = "Maximum"
  threshold           = 604800 # 7 days
  alarm_description   = "Alert when a message has been in the Gmail forwarder DLQ for 7 days. SQS deletes a message 14 days after it was first sent."
  treat_missing_data  = "notBreaching"

  alarm_actions = [var.alarm_sns_topic_arn]
  ok_actions    = [var.alarm_sns_topic_arn]

  dimensions = {
    QueueName = aws_sqs_queue.gmail_forwarder_dlq.name
  }

  tags = {
    Name        = "ses-mail-gmail-forwarder-dlq-expiry-alarm-${var.environment}"
    Environment = var.environment
    Service     = "ses-mail"
  }
}

# ===========================
# Gmail Forwarder Retry Queue Infrastructure
# ===========================

# Dead letter queue for Gmail forwarder retry
resource "aws_sqs_queue" "gmail_forwarder_retry_dlq" {
  name = "ses-mail-gmail-forwarder-retry-dlq-${var.environment}"

  # Retain messages for 14 days to allow time for investigation
  message_retention_seconds = 1209600

  tags = {
    Name        = "ses-mail-gmail-forwarder-retry-dlq-${var.environment}"
    Environment = var.environment
    Service     = "ses-mail"
    Purpose     = "Dead letter queue for Gmail forwarder retry processing"
  }
}

# Gmail forwarder retry queue (receives messages from Gmail forwarder lambda when token expires)
resource "aws_sqs_queue" "gmail_forwarder_retry" {
  name = "ses-mail-gmail-forwarder-retry-${var.environment}"

  # Message retention: 14 days (to allow for extended recovery scenarios)
  message_retention_seconds = 1209600

  # Visibility timeout: 15 minutes (to allow Step Function retry processing)
  visibility_timeout_seconds = 900

  # Dead letter queue configuration
  redrive_policy = jsonencode({
    deadLetterTargetArn = aws_sqs_queue.gmail_forwarder_retry_dlq.arn
    maxReceiveCount     = 3
  })

  tags = {
    Name        = "ses-mail-gmail-forwarder-retry-${var.environment}"
    Environment = var.environment
    Service     = "ses-mail"
    Purpose     = "Retry queue for Gmail token expiration failures"
  }
}

# CloudWatch alarm for Gmail forwarder retry DLQ messages
resource "aws_cloudwatch_metric_alarm" "gmail_forwarder_retry_dlq_alarm" {
  count = var.monitoring_enabled ? 1 : 0

  alarm_name          = "ses-mail-gmail-forwarder-retry-dlq-messages-${var.environment}"
  comparison_operator = "GreaterThanThreshold"
  evaluation_periods  = 1
  metric_name         = "ApproximateNumberOfMessagesVisible"
  namespace           = "AWS/SQS"
  period              = 300
  statistic           = "Average"
  threshold           = 0
  alarm_description   = "Alert when messages appear in Gmail forwarder retry DLQ"
  treat_missing_data  = "notBreaching"

  alarm_actions = [var.alarm_sns_topic_arn]
  ok_actions    = [var.alarm_sns_topic_arn]

  dimensions = {
    QueueName = aws_sqs_queue.gmail_forwarder_retry_dlq.name
  }

  tags = {
    Name        = "ses-mail-gmail-forwarder-retry-dlq-alarm-${var.environment}"
    Environment = var.environment
    Service     = "ses-mail"
  }
}

# CloudWatch alarm for Gmail forwarder retry queue age (messages waiting too long)
resource "aws_cloudwatch_metric_alarm" "gmail_forwarder_retry_queue_age_alarm" {
  count = var.monitoring_enabled ? 1 : 0

  alarm_name          = "ses-mail-gmail-forwarder-retry-queue-age-${var.environment}"
  comparison_operator = "GreaterThanThreshold"
  evaluation_periods  = 2
  metric_name         = "ApproximateAgeOfOldestMessage"
  namespace           = "AWS/SQS"
  period              = 300
  statistic           = "Maximum"
  threshold           = 900 # 15 minutes
  alarm_description   = "Alert when messages in Gmail forwarder retry queue are older than 15 minutes"
  treat_missing_data  = "notBreaching"

  alarm_actions = [var.alarm_sns_topic_arn]
  ok_actions    = [var.alarm_sns_topic_arn]

  dimensions = {
    QueueName = aws_sqs_queue.gmail_forwarder_retry.name
  }

  tags = {
    Name        = "ses-mail-gmail-forwarder-retry-queue-age-alarm-${var.environment}"
    Environment = var.environment
    Service     = "ses-mail"
  }
}

# CloudWatch alarm for Gmail forwarder retry queue depth (messages pending retry)
resource "aws_cloudwatch_metric_alarm" "gmail_forwarder_retry_queue_depth_alarm" {
  count = var.monitoring_enabled ? 1 : 0

  alarm_name          = "ses-mail-gmail-forwarder-retry-queue-depth-${var.environment}"
  comparison_operator = "GreaterThanOrEqualToThreshold"
  evaluation_periods  = 1
  metric_name         = "ApproximateNumberOfMessagesVisible"
  namespace           = "AWS/SQS"
  period              = 300
  statistic           = "Average"
  threshold           = 1 # Alert when >= 1 message (low-usage system, any retry indicates token expiration)
  alarm_description   = "Alert when messages are queued for retry - indicates OAuth token expiration (${var.environment})"
  treat_missing_data  = "notBreaching"

  alarm_actions = [var.alarm_sns_topic_arn]
  ok_actions    = [var.alarm_sns_topic_arn]

  dimensions = {
    QueueName = aws_sqs_queue.gmail_forwarder_retry.name
  }

  tags = {
    Name        = "ses-mail-gmail-forwarder-retry-queue-depth-alarm-${var.environment}"
    Environment = var.environment
    Service     = "ses-mail"
  }
}

# CloudWatch alarm for Gmail forwarder retry queue messages at risk of expiring
resource "aws_cloudwatch_metric_alarm" "gmail_forwarder_retry_queue_expiry_alarm" {
  count = var.monitoring_enabled ? 1 : 0

  alarm_name          = "ses-mail-gmail-forwarder-retry-queue-expiry-${var.environment}"
  comparison_operator = "GreaterThanThreshold"
  evaluation_periods  = 1
  metric_name         = "ApproximateAgeOfOldestMessage"
  namespace           = "AWS/SQS"
  period              = 300
  statistic           = "Maximum"
  threshold           = 604800 # 7 days
  alarm_description   = "Alert when a message has been in the Gmail forwarder retry queue for 7 days. SQS deletes a message 14 days after it was first sent."
  treat_missing_data  = "notBreaching"

  alarm_actions = [var.alarm_sns_topic_arn]
  ok_actions    = [var.alarm_sns_topic_arn]

  dimensions = {
    QueueName = aws_sqs_queue.gmail_forwarder_retry.name
  }

  tags = {
    Name        = "ses-mail-gmail-forwarder-retry-queue-expiry-alarm-${var.environment}"
    Environment = var.environment
    Service     = "ses-mail"
  }
}

# CloudWatch alarm for Gmail forwarder retry DLQ messages at risk of expiring
resource "aws_cloudwatch_metric_alarm" "gmail_forwarder_retry_dlq_expiry_alarm" {
  count = var.monitoring_enabled ? 1 : 0

  alarm_name          = "ses-mail-gmail-forwarder-retry-dlq-expiry-${var.environment}"
  comparison_operator = "GreaterThanThreshold"
  evaluation_periods  = 1
  metric_name         = "ApproximateAgeOfOldestMessage"
  namespace           = "AWS/SQS"
  period              = 300
  statistic           = "Maximum"
  threshold           = 604800 # 7 days
  alarm_description   = "Alert when a message has been in the Gmail forwarder retry DLQ for 7 days. SQS deletes a message 14 days after it was first sent. Time spent in the retry queue counts towards that, but not towards this alarm."
  treat_missing_data  = "notBreaching"

  alarm_actions = [var.alarm_sns_topic_arn]
  ok_actions    = [var.alarm_sns_topic_arn]

  dimensions = {
    QueueName = aws_sqs_queue.gmail_forwarder_retry_dlq.name
  }

  tags = {
    Name        = "ses-mail-gmail-forwarder-retry-dlq-expiry-alarm-${var.environment}"
    Environment = var.environment
    Service     = "ses-mail"
  }
}

# ===========================
# Bouncer Queue Infrastructure
# ===========================

# Dead letter queue for bouncer
resource "aws_sqs_queue" "bouncer_dlq" {
  name = "ses-mail-bouncer-dlq-${var.environment}"

  # Retain messages for 14 days to allow time for investigation
  message_retention_seconds = 1209600

  tags = {
    Name        = "ses-mail-bouncer-dlq-${var.environment}"
    Environment = var.environment
    Service     = "ses-mail"
    Purpose     = "Dead letter queue for bouncer handler"
  }
}

# Bouncer queue (receives messages from EventBridge Event Bus)
resource "aws_sqs_queue" "bouncer" {
  name = "ses-mail-bouncer-${var.environment}"

  # Message retention: 4 days (default)
  message_retention_seconds = 345600

  # Visibility timeout: 180 seconds (bouncer lambda timeout is 30s, using 6x = 180s)
  visibility_timeout_seconds = 180

  # Dead letter queue configuration
  redrive_policy = jsonencode({
    deadLetterTargetArn = aws_sqs_queue.bouncer_dlq.arn
    maxReceiveCount     = 3
  })

  tags = {
    Name        = "ses-mail-bouncer-${var.environment}"
    Environment = var.environment
    Service     = "ses-mail"
    Purpose     = "Handler queue for bounce actions"
  }
}

# CloudWatch alarm for bouncer DLQ messages
resource "aws_cloudwatch_metric_alarm" "bouncer_dlq_alarm" {
  count = var.monitoring_enabled ? 1 : 0

  alarm_name          = "ses-mail-bouncer-dlq-messages-${var.environment}"
  comparison_operator = "GreaterThanThreshold"
  evaluation_periods  = 1
  metric_name         = "ApproximateNumberOfMessagesVisible"
  namespace           = "AWS/SQS"
  period              = 300
  statistic           = "Average"
  threshold           = 0
  alarm_description   = "Alert when messages appear in bouncer DLQ"
  treat_missing_data  = "notBreaching"

  alarm_actions = [var.alarm_sns_topic_arn]
  ok_actions    = [var.alarm_sns_topic_arn]

  dimensions = {
    QueueName = aws_sqs_queue.bouncer_dlq.name
  }

  tags = {
    Name        = "ses-mail-bouncer-dlq-alarm-${var.environment}"
    Environment = var.environment
    Service     = "ses-mail"
  }
}

# CloudWatch alarm for bouncer queue age (messages waiting too long)
resource "aws_cloudwatch_metric_alarm" "bouncer_queue_age_alarm" {
  count = var.monitoring_enabled ? 1 : 0

  alarm_name          = "ses-mail-bouncer-queue-age-${var.environment}"
  comparison_operator = "GreaterThanThreshold"
  evaluation_periods  = 2
  metric_name         = "ApproximateAgeOfOldestMessage"
  namespace           = "AWS/SQS"
  period              = 300
  statistic           = "Maximum"
  threshold           = 300 # 5 minutes
  alarm_description   = "Alert when messages in bouncer queue are older than 5 minutes"
  treat_missing_data  = "notBreaching"

  alarm_actions = [var.alarm_sns_topic_arn]
  ok_actions    = [var.alarm_sns_topic_arn]

  dimensions = {
    QueueName = aws_sqs_queue.bouncer.name
  }

  tags = {
    Name        = "ses-mail-bouncer-queue-age-alarm-${var.environment}"
    Environment = var.environment
    Service     = "ses-mail"
  }
}
