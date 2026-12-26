# CloudWatch Dashboard
resource "aws_cloudwatch_dashboard" "ses_mail" {
  count = var.monitoring_enabled ? 1 : 0

  dashboard_name = "ses-mail-dashboard-${var.environment}"

  dashboard_body = jsonencode({
    start = "-P7D"
    widgets = [
      # ===========================
      # Section 1: Inbound Email Processing
      # ===========================
      {
        type   = "text"
        width  = 24
        height = 1
        x      = 0
        y      = 0
        properties = {
          markdown = "# Inbound Email Processing"
        }
      },
      # Handler Success Rates
      {
        type   = "metric"
        width  = 12
        height = 6
        x      = 0
        y      = 1
        properties = {
          metrics = [
            ["SESMail/${var.environment}", "RouterEnrichmentSuccess", { stat = "Sum", label = "Router Success", color = "#2ca02c" }],
            [".", "GmailForwardSuccess", { stat = "Sum", label = "Gmail Success", color = "#1f77b4" }],
            [".", "JmapDeliverSuccess", { stat = "Sum", label = "JMAP Success", color = "#17becf" }],
            [".", "BounceSendSuccess", { stat = "Sum", label = "Bounce Success", color = "#9467bd" }]
          ]
          period = 300
          stat   = "Sum"
          region = var.aws_region
          title  = "Handler Success Rates"
          yAxis = {
            left = {
              min = 0
            }
          }
        }
      },
      # Handler Failure Rates
      {
        type   = "metric"
        width  = 12
        height = 6
        x      = 12
        y      = 1
        properties = {
          metrics = [
            ["SESMail/${var.environment}", "RouterEnrichmentFailure", { stat = "Sum", label = "Router Failure", color = "#d62728" }],
            [".", "GmailForwardFailure", { stat = "Sum", label = "Gmail Failure", color = "#ff7f0e" }],
            [".", "JmapDeliverFailure", { stat = "Sum", label = "JMAP Failure", color = "#bcbd22" }],
            [".", "BounceSendFailure", { stat = "Sum", label = "Bounce Failure", color = "#8c564b" }]
          ]
          period = 300
          stat   = "Sum"
          region = var.aws_region
          title  = "Handler Failure Rates"
          yAxis = {
            left = {
              min = 0
            }
          }
        }
      },
      # Routing Action Statistics (Pie Chart)
      {
        type   = "log"
        width  = 12
        height = 6
        x      = 0
        y      = 7
        properties = {
          query   = <<-EOT
SOURCE '${aws_cloudwatch_log_group.lambda_router_logs.name}'
| filter message = "Routing decision"
| stats count() as count by action
| sort count desc
EOT
          region  = var.aws_region
          stacked = false
          view    = "pie"
          title   = "Routing Actions Distribution"
        }
      },

      # ===========================
      # Section 2: Lambda Functions
      # ===========================
      {
        type   = "text"
        width  = 24
        height = 1
        x      = 0
        y      = 13
        properties = {
          markdown = "# Lambda Functions"
        }
      },
      # Lambda Function Errors
      {
        type   = "metric"
        width  = 12
        height = 6
        x      = 0
        y      = 14
        properties = {
          metrics = [
            ["AWS/Lambda", "Errors", "FunctionName", aws_lambda_function.router_enrichment.function_name, { stat = "Sum", label = "Router" }],
            ["...", aws_lambda_function.gmail_forwarder.function_name, { stat = "Sum", label = "Gmail Forwarder" }],
            ["...", aws_lambda_function.bouncer.function_name, { stat = "Sum", label = "Bouncer" }]
          ]
          period = 300
          stat   = "Sum"
          region = var.aws_region
          title  = "Lambda Function Errors"
          yAxis = {
            left = {
              min = 0
            }
          }
        }
      },
      # Lambda Function Invocations
      {
        type   = "metric"
        width  = 12
        height = 6
        x      = 12
        y      = 14
        properties = {
          metrics = [
            ["AWS/Lambda", "Invocations", "FunctionName", aws_lambda_function.router_enrichment.function_name, { stat = "Sum", label = "Router" }],
            ["...", aws_lambda_function.gmail_forwarder.function_name, { stat = "Sum", label = "Gmail Forwarder" }],
            ["...", aws_lambda_function.bouncer.function_name, { stat = "Sum", label = "Bouncer" }]
          ]
          period = 300
          stat   = "Sum"
          region = var.aws_region
          title  = "Lambda Function Invocations"
          yAxis = {
            left = {
              min = 0
            }
          }
        }
      },
      # Lambda Duration
      {
        type   = "metric"
        width  = 12
        height = 6
        x      = 0
        y      = 20
        properties = {
          metrics = [
            ["AWS/Lambda", "Duration", "FunctionName", aws_lambda_function.router_enrichment.function_name, { stat = "Average", label = "Router (avg)" }],
            ["...", aws_lambda_function.gmail_forwarder.function_name, { stat = "Average", label = "Gmail (avg)" }],
            ["...", aws_lambda_function.bouncer.function_name, { stat = "Average", label = "Bouncer (avg)" }]
          ]
          period = 300
          stat   = "Average"
          region = var.aws_region
          title  = "Lambda Duration (ms)"
          yAxis = {
            left = {
              min = 0
            }
          }
        }
      },

      # ===========================
      # Section 3: Queue Metrics
      # ===========================
      {
        type   = "text"
        width  = 24
        height = 1
        x      = 0
        y      = 26
        properties = {
          markdown = "# Queue Metrics"
        }
      },
      # SQS Queue Depths
      {
        type   = "metric"
        width  = 12
        height = 6
        x      = 0
        y      = 27
        properties = {
          metrics = [
            ["AWS/SQS", "ApproximateNumberOfMessagesVisible", "QueueName", aws_sqs_queue.gmail_forwarder.name, { stat = "Average", label = "Gmail Queue" }],
            ["...", aws_sqs_queue.bouncer.name, { stat = "Average", label = "Bouncer Queue" }]
          ]
          period = 300
          stat   = "Average"
          region = var.aws_region
          title  = "SQS Queue Depths"
          yAxis = {
            left = {
              min = 0
            }
          }
        }
      },
      # DLQ Message Counts
      {
        type   = "metric"
        width  = 12
        height = 6
        x      = 12
        y      = 27
        properties = {
          metrics = [
            ["AWS/SQS", "ApproximateNumberOfMessagesVisible", "QueueName", aws_sqs_queue.gmail_forwarder_dlq.name, { stat = "Average", label = "Gmail DLQ" }],
            ["...", aws_sqs_queue.bouncer_dlq.name, { stat = "Average", label = "Bouncer DLQ" }],
            ["...", aws_sqs_queue.router_enrichment_dlq.name, { stat = "Maximum", label = "Router DLQ" }]
          ]
          period = 300
          stat   = "Average"
          region = var.aws_region
          title  = "Dead Letter Queue Messages"
          yAxis = {
            left = {
              min = 0
            }
          }
        }
      },

      # ===========================
      # Section 4: Retry & Recovery
      # ===========================
      {
        type   = "text"
        width  = 24
        height = 1
        x      = 0
        y      = 33
        properties = {
          markdown = "# Retry & Recovery"
        }
      },
      # Retry Queue Metrics
      {
        type   = "metric"
        width  = 12
        height = 6
        x      = 0
        y      = 34
        properties = {
          metrics = [
            ["AWS/SQS", "ApproximateNumberOfMessagesVisible", "QueueName", aws_sqs_queue.gmail_forwarder_retry.name, { stat = "Average", label = "Retry Queue Depth", color = "#ff7f0e" }],
            [".", "ApproximateAgeOfOldestMessage", ".", ".", { stat = "Maximum", label = "Retry Queue Age (s)", yAxis = "right", color = "#d62728" }],
            [".", "ApproximateNumberOfMessagesVisible", ".", aws_sqs_queue.gmail_forwarder_retry_dlq.name, { stat = "Average", label = "Retry DLQ", color = "#e377c2" }]
          ]
          period = 300
          stat   = "Average"
          region = var.aws_region
          title  = "Retry Queue Metrics (Token Expiration)"
          yAxis = {
            left = {
              min       = 0
              label     = "Message Count"
              showUnits = false
            }
            right = {
              min       = 0
              label     = "Age (seconds)"
              showUnits = false
            }
          }
        }
      },
      # Step Function Execution Metrics
      {
        type   = "metric"
        width  = 12
        height = 6
        x      = 12
        y      = 34
        properties = {
          metrics = [
            ["AWS/States", "ExecutionsSucceeded", "StateMachineArn", aws_sfn_state_machine.retry_processor.arn, { stat = "Sum", label = "Succeeded", color = "#2ca02c" }],
            [".", "ExecutionsFailed", ".", ".", { stat = "Sum", label = "Failed", color = "#d62728" }],
            [".", "ExecutionsTimedOut", ".", ".", { stat = "Sum", label = "Timed Out", color = "#ff7f0e" }],
            [".", "ExecutionThrottled", ".", ".", { stat = "Sum", label = "Throttled", color = "#9467bd" }],
            [".", "ExecutionTime", ".", ".", { stat = "Average", label = "Duration (ms)", yAxis = "right", color = "#1f77b4" }]
          ]
          period = 300
          stat   = "Sum"
          region = var.aws_region
          title  = "Step Function Retry Processor"
          yAxis = {
            left = {
              min       = 0
              label     = "Execution Count"
              showUnits = false
            }
            right = {
              min       = 0
              label     = "Duration (ms)"
              showUnits = false
            }
          }
        }
      },

      # ===========================
      # Section 5: S3 Operations
      # ===========================
      {
        type   = "text"
        width  = 24
        height = 1
        x      = 0
        y      = 40
        properties = {
          markdown = "# S3 Operations"
        }
      },
      # S3 Object Tagging Failures
      {
        type   = "metric"
        width  = 12
        height = 6
        x      = 0
        y      = 41
        properties = {
          metrics = [
            ["SESMail/${var.environment}", "S3TaggingFailures", { stat = "Sum", label = "Tagging Failures", color = "#d62728" }]
          ]
          period = 300
          stat   = "Sum"
          region = var.aws_region
          title  = "S3 Object Tagging Failures"
          yAxis = {
            left = {
              min = 0
            }
          }
        }
      },

      # ===========================
      # Section 6: Outbound Email
      # ===========================
      {
        type   = "text"
        width  = 24
        height = 1
        x      = 0
        y      = 47
        properties = {
          markdown = "# Outbound Email"
        }
      },
      # Outbound Email Volume
      {
        type   = "metric"
        width  = 12
        height = 6
        x      = 0
        y      = 48
        properties = {
          metrics = [
            ["SESMail/${var.environment}", "OutboundSend", { stat = "Sum", label = "Sent", color = "#1f77b4" }],
            [".", "OutboundDelivery", { stat = "Sum", label = "Delivered", color = "#2ca02c" }],
            [".", "OutboundBounce", { stat = "Sum", label = "Bounces", color = "#d62728" }],
            [".", "OutboundComplaint", { stat = "Sum", label = "Complaints", color = "#ff7f0e" }],
            [".", "OutboundReject", { stat = "Sum", label = "Rejects", color = "#9467bd" }]
          ]
          period = 300
          stat   = "Sum"
          region = var.aws_region
          title  = "Outbound Email Volume"
          yAxis = {
            left = {
              min = 0
            }
          }
        }
      },
      # Outbound Delivery & Error Rates
      {
        type   = "metric"
        width  = 12
        height = 6
        x      = 12
        y      = 48
        properties = {
          metrics = [
            [{ expression = "(delivery / send) * 100", label = "Delivery Rate (%)", id = "e1", yAxis = "left", color = "#2ca02c" }],
            [{ expression = "(bounce / send) * 100", label = "Bounce Rate (%)", id = "e2", yAxis = "left", color = "#d62728" }],
            [{ expression = "(complaint / send) * 100", label = "Complaint Rate (%)", id = "e3", yAxis = "left", color = "#ff7f0e" }],
            ["SESMail/${var.environment}", "OutboundSend", { id = "send", stat = "Sum", visible = false }],
            [".", "OutboundDelivery", { id = "delivery", stat = "Sum", visible = false }],
            [".", "OutboundBounce", { id = "bounce", stat = "Sum", visible = false }],
            [".", "OutboundComplaint", { id = "complaint", stat = "Sum", visible = false }]
          ]
          period = 300
          stat   = "Sum"
          region = var.aws_region
          title  = "Outbound Delivery & Error Rates"
          annotations = {
            horizontal = [
              {
                label = "Warning: Bounce > 5%"
                value = 5
                color = "#ff7f0e"
              },
              {
                label = "Critical: Bounce > 10%"
                value = 10
                color = "#d62728"
              }
            ]
          }
          yAxis = {
            left = {
              min       = 0
              max       = 100
              label     = "Percentage"
              showUnits = false
            }
          }
        }
      },
      # Outbound Bounce Types
      {
        type   = "metric"
        width  = 12
        height = 6
        x      = 0
        y      = 54
        properties = {
          metrics = [
            ["SESMail/${var.environment}", "OutboundBounceHard", { stat = "Sum", label = "Hard Bounces (Permanent)", color = "#d62728" }],
            [".", "OutboundBounceSoft", { stat = "Sum", label = "Soft Bounces (Transient)", color = "#ff7f0e" }]
          ]
          period = 300
          stat   = "Sum"
          region = var.aws_region
          title  = "Outbound Bounce Types"
          yAxis = {
            left = {
              min = 0
            }
          }
        }
      },
      # AWS SES Reputation Metrics
      {
        type   = "metric"
        width  = 12
        height = 6
        x      = 12
        y      = 54
        properties = {
          metrics = [
            ["AWS/SES", "Reputation.BounceRate", "ConfigurationSet", aws_ses_configuration_set.outbound.name, { stat = "Average", label = "SES Bounce Rate", yAxis = "left", color = "#d62728" }],
            [".", "Reputation.ComplaintRate", ".", ".", { stat = "Average", label = "SES Complaint Rate", yAxis = "left", color = "#ff7f0e" }]
          ]
          period = 300
          stat   = "Average"
          region = var.aws_region
          title  = "AWS SES Reputation Metrics"
          annotations = {
            horizontal = [
              {
                label = "Critical: Complaint > 0.1%"
                value = 0.001
                color = "#ff7f0e"
              },
              {
                label = "Warning: Bounce > 5%"
                value = 0.05
                color = "#d62728"
              }
            ]
          }
          yAxis = {
            left = {
              min       = 0
              label     = "Rate (decimal)"
              showUnits = false
            }
          }
        }
      },

      # ===========================
      # Section 7: Security
      # ===========================
      {
        type   = "text"
        width  = 24
        height = 1
        x      = 0
        y      = 60
        properties = {
          markdown = "# Security"
        }
      },
      # Security Verdict Detection
      {
        type   = "metric"
        width  = 12
        height = 6
        x      = 0
        y      = 61
        properties = {
          metrics = [
            ["SESMail/${var.environment}", "SpamDetected", { stat = "Sum", label = "Spam (dropped)", color = "#ff7f0e" }],
            [".", "VirusDetected", { stat = "Sum", label = "Virus (dropped)", color = "#d62728" }],
            [".", "DmarcRejectDetected", { stat = "Sum", label = "DMARC Reject (dropped)", color = "#e377c2" }],
            [".", "AuthFailDetected", { stat = "Sum", label = "DKIM/SPF Fail (bounced)", color = "#9467bd" }]
          ]
          period = 300
          stat   = "Sum"
          region = var.aws_region
          title  = "Inbound Security Verdict Detection"
          yAxis = {
            left = {
              min = 0
            }
          }
        }
      },

      # ===========================
      # Section 8: Recent Activity Logs
      # ===========================
      {
        type   = "text"
        width  = 24
        height = 1
        x      = 0
        y      = 67
        properties = {
          markdown = "# Recent Activity Logs"
        }
      },
      # Recent Email Routing & Execution (Table View)
      {
        type   = "log"
        width  = 24
        height = 8
        x      = 0
        y      = 68
        properties = {
          query   = <<-EOT
SOURCE '${aws_cloudwatch_log_group.lambda_router_logs.name}' | SOURCE '${aws_cloudwatch_log_group.lambda_gmail_forwarder_logs.name}' | SOURCE '${aws_cloudwatch_log_group.lambda_bouncer_logs.name}' | filter message = "Routing decision" or message = "Action result"
| fields @timestamp, messageId, sender, subject, recipient, action, result, error, lookupKey, target, resultId, xray_trace_id
| sort @timestamp desc
| limit 200
EOT
          region  = var.aws_region
          stacked = false
          view    = "table"
          title   = "Recent Email Routing & Execution"
        }
      },

      # ===========================
      # Section 9: Canary Monitoring
      # ===========================

      {
        type   = "text"
        width  = 24
        height = 1
        x      = 0
        y      = 76
        properties = {
          markdown = "## Canary Monitoring"
        }
      },

      # Widget 1: Canary Test Results
      {
        type   = "metric"
        width  = 12
        height = 6
        x      = 0
        y      = 77
        properties = {
          metrics = [
            ["SESMail/${var.environment}", "CanarySuccess",
            { stat = "Sum", label = "Success", color = "#2ca02c" }],
            [".", "CanaryFailure",
            { stat = "Sum", label = "Failure", color = "#d62728" }],
            [".", "CanaryMonitorErrors",
            { stat = "Sum", label = "Monitor Errors", color = "#ff7f0e" }]
          ]
          period = 300
          stat   = "Sum"
          region = var.aws_region
          title  = "Canary Test Results (Hourly)"
          yAxis = {
            left = {
              min       = 0
              label     = "Test Count"
              showUnits = false
            }
          }
        }
      },

      # Widget 2: Email Processing Time
      {
        type   = "metric"
        width  = 12
        height = 6
        x      = 12
        y      = 77
        properties = {
          metrics = [
            ["SESMail/${var.environment}", "CanaryProcessingTime",
            { stat = "Average", label = "Average", color = "#1f77b4" }],
            ["...",
            { stat = "Maximum", label = "Maximum", color = "#ff7f0e" }],
            ["...",
            { stat = "Minimum", label = "Minimum", color = "#2ca02c" }],
            ["...",
            { stat = "p99", label = "p99", color = "#9467bd" }]
          ]
          period = 300
          stat   = "Average"
          region = var.aws_region
          title  = "Email Processing Time"
          yAxis = {
            left = {
              min       = 0
              label     = "Seconds"
              showUnits = false
            }
          }
        }
      },

      # Widget 3: Step Function Executions
      {
        type   = "metric"
        width  = 12
        height = 6
        x      = 0
        y      = 83
        properties = {
          metrics = [
            ["AWS/States", "ExecutionsSucceeded", "StateMachineArn", aws_sfn_state_machine.canary_monitor.arn,
            { stat = "Sum", label = "Succeeded", color = "#2ca02c" }],
            [".", "ExecutionsFailed", ".", ".",
            { stat = "Sum", label = "Failed", color = "#d62728" }],
            [".", "ExecutionsTimedOut", ".", ".",
            { stat = "Sum", label = "Timed Out", color = "#ff7f0e" }],
            [".", "ExecutionThrottled", ".", ".",
            { stat = "Sum", label = "Throttled", color = "#9467bd" }],
            [".", "ExecutionTime", ".", ".",
            { stat = "Average", label = "Duration (ms)", yAxis = "right", color = "#1f77b4" }]
          ]
          period = 300
          stat   = "Sum"
          region = var.aws_region
          title  = "Canary Monitor Step Function"
          yAxis = {
            left = {
              min       = 0
              label     = "Execution Count"
              showUnits = false
            }
            right = {
              min       = 0
              label     = "Duration (ms)"
              showUnits = false
            }
          }
        }
      },

      # Widget 4: Canary Success Rate
      {
        type   = "metric"
        width  = 12
        height = 6
        x      = 12
        y      = 83
        properties = {
          metrics = [
            ["SESMail/${var.environment}", "CanarySuccess", { id = "m1", visible = false }],
            [".", "CanaryFailure", { id = "m2", visible = false }],
            [{ expression = "(m1/(m1+m2))*100", label = "Success Rate", color = "#2ca02c" }]
          ]
          period = 3600 # 1 hour to match canary frequency
          stat   = "Sum"
          region = var.aws_region
          title  = "Canary Success Rate"
          yAxis = {
            left = {
              min       = 0
              max       = 100
              label     = "Percentage"
              showUnits = false
            }
          }
        }
      }
    ]
  })
}

# CloudWatch Alarm for high email volume
resource "aws_cloudwatch_metric_alarm" "high_email_volume" {
  count = var.monitoring_enabled ? 1 : 0

  alarm_name          = "ses-mail-high-email-volume-${var.environment}"
  comparison_operator = "GreaterThanThreshold"
  evaluation_periods  = 2
  metric_name         = "RouterEnrichmentSuccess"
  namespace           = "SESMail/${var.environment}"
  period              = 300
  statistic           = "Sum"
  threshold           = var.alarm_email_count_threshold
  alarm_description   = "Alert when email volume exceeds threshold (${var.environment})"
  treat_missing_data  = "notBreaching"

  alarm_actions = [var.alarm_sns_topic_arn]
  ok_actions    = [var.alarm_sns_topic_arn]
}

# CloudWatch Alarm for high spam volume
# Uses a count, not a rate: at low volume a single spam email would be a 100% rate
resource "aws_cloudwatch_metric_alarm" "high_spam_count" {
  count = var.monitoring_enabled ? 1 : 0

  alarm_name          = "ses-mail-high-spam-count-${var.environment}"
  comparison_operator = "GreaterThanThreshold"
  evaluation_periods  = 1
  metric_name         = "SpamDetected"
  namespace           = "SESMail/${var.environment}"
  period              = 3600 # 1 hour
  statistic           = "Sum"
  threshold           = var.alarm_spam_count_threshold
  alarm_description   = "Alert when the number of spam emails detected in an hour exceeds threshold (${var.environment})"
  treat_missing_data  = "notBreaching"

  alarm_actions = [var.alarm_sns_topic_arn]
  ok_actions    = [var.alarm_sns_topic_arn]
}

# CloudWatch Alarm for router enrichment Lambda errors
resource "aws_cloudwatch_metric_alarm" "lambda_router_errors" {
  count = var.monitoring_enabled ? 1 : 0

  alarm_name          = "ses-mail-lambda-router-errors-${var.environment}"
  comparison_operator = "GreaterThanThreshold"
  evaluation_periods  = 1
  metric_name         = "Errors"
  namespace           = "AWS/Lambda"
  period              = 300
  statistic           = "Sum"
  threshold           = 0
  alarm_description   = "Alert when router enrichment Lambda function has errors (${var.environment})"
  treat_missing_data  = "notBreaching"

  dimensions = {
    FunctionName = aws_lambda_function.router_enrichment.function_name
  }

  alarm_actions = [var.alarm_sns_topic_arn]
  ok_actions    = [var.alarm_sns_topic_arn]
}

# CloudWatch Alarm for router events that Lambda could not write to the dead letter queue
resource "aws_cloudwatch_metric_alarm" "router_dead_letter_errors" {
  count = var.monitoring_enabled ? 1 : 0

  alarm_name          = "ses-mail-router-dead-letter-errors-${var.environment}"
  comparison_operator = "GreaterThanThreshold"
  evaluation_periods  = 1
  metric_name         = "DeadLetterErrors"
  namespace           = "AWS/Lambda"
  period              = 300
  statistic           = "Sum"
  threshold           = 0
  alarm_description   = "Alert when Lambda cannot write a failed router event to the router DLQ (${var.environment}). That email reached no handler and can only be recovered from S3."
  treat_missing_data  = "notBreaching"

  dimensions = {
    FunctionName = aws_lambda_function.router_enrichment.function_name
  }

  alarm_actions = [var.alarm_sns_topic_arn]
  ok_actions    = [var.alarm_sns_topic_arn]
}

# CloudWatch Alarm for router events that Lambda gave up on
# Also covers events that expire while throttled, which are not counted as Errors
resource "aws_cloudwatch_metric_alarm" "router_async_events_dropped" {
  count = var.monitoring_enabled ? 1 : 0

  alarm_name          = "ses-mail-router-async-events-dropped-${var.environment}"
  comparison_operator = "GreaterThanThreshold"
  evaluation_periods  = 1
  metric_name         = "AsyncEventsDropped"
  namespace           = "AWS/Lambda"
  period              = 300
  statistic           = "Sum"
  threshold           = 0
  alarm_description   = "Alert when Lambda gives up on a router event (${var.environment}). The event should be in the router DLQ."
  treat_missing_data  = "notBreaching"

  dimensions = {
    FunctionName = aws_lambda_function.router_enrichment.function_name
  }

  alarm_actions = [var.alarm_sns_topic_arn]
  ok_actions    = [var.alarm_sns_topic_arn]
}

# CloudWatch Alarm for Gmail forwarder Lambda errors
resource "aws_cloudwatch_metric_alarm" "lambda_gmail_forwarder_errors" {
  count = var.monitoring_enabled ? 1 : 0

  alarm_name          = "ses-mail-lambda-gmail-forwarder-errors-${var.environment}"
  comparison_operator = "GreaterThanThreshold"
  evaluation_periods  = 1
  metric_name         = "Errors"
  namespace           = "AWS/Lambda"
  period              = 300
  statistic           = "Sum"
  threshold           = 0
  alarm_description   = "Alert when Gmail forwarder Lambda function has errors (${var.environment})"
  treat_missing_data  = "notBreaching"

  dimensions = {
    FunctionName = aws_lambda_function.gmail_forwarder.function_name
  }

  alarm_actions = [var.alarm_sns_topic_arn]
  ok_actions    = [var.alarm_sns_topic_arn]
}

# CloudWatch Alarm for bouncer Lambda errors
resource "aws_cloudwatch_metric_alarm" "lambda_bouncer_errors" {
  count = var.monitoring_enabled ? 1 : 0

  alarm_name          = "ses-mail-lambda-bouncer-errors-${var.environment}"
  comparison_operator = "GreaterThanThreshold"
  evaluation_periods  = 1
  metric_name         = "Errors"
  namespace           = "AWS/Lambda"
  period              = 300
  statistic           = "Sum"
  threshold           = 0
  alarm_description   = "Alert when bouncer Lambda function has errors (${var.environment})"
  treat_missing_data  = "notBreaching"

  dimensions = {
    FunctionName = aws_lambda_function.bouncer.function_name
  }

  alarm_actions = [var.alarm_sns_topic_arn]
  ok_actions    = [var.alarm_sns_topic_arn]
}

# CloudWatch Alarm for outbound metrics publisher Lambda errors
resource "aws_cloudwatch_metric_alarm" "lambda_outbound_metrics_errors" {
  count = var.monitoring_enabled ? 1 : 0

  alarm_name          = "ses-mail-lambda-outbound-metrics-errors-${var.environment}"
  comparison_operator = "GreaterThanThreshold"
  evaluation_periods  = 1
  metric_name         = "Errors"
  namespace           = "AWS/Lambda"
  period              = 300
  statistic           = "Sum"
  threshold           = 0
  alarm_description   = "Alert when outbound metrics publisher Lambda function has errors (${var.environment})"
  treat_missing_data  = "notBreaching"

  dimensions = {
    FunctionName = aws_lambda_function.outbound_metrics_publisher.function_name
  }

  alarm_actions = [var.alarm_sns_topic_arn]
  ok_actions    = [var.alarm_sns_topic_arn]
}

# ===========================
# Lambda Business Logic Failure Alarms
# ===========================
# These alarms monitor custom failure metrics published by Lambda functions.
# AWS/Lambda Errors alarms (above) only catch unhandled exceptions (OOM, timeout, etc).
# Business logic failures are caught and handled gracefully, but still indicate problems.
# The router is the exception: it publishes its failure metric and then raises, so
# both of its alarms fire.

# CloudWatch Alarm for router enrichment failures (custom metric)
resource "aws_cloudwatch_metric_alarm" "router_enrichment_failures" {
  count = var.monitoring_enabled ? 1 : 0

  alarm_name          = "ses-mail-router-enrichment-failures-${var.environment}"
  comparison_operator = "GreaterThanThreshold"
  evaluation_periods  = 1
  metric_name         = "RouterEnrichmentFailure"
  namespace           = "SESMail/${var.environment}"
  period              = 300
  statistic           = "Sum"
  threshold           = 0
  alarm_description   = "Alert when router enrichment fails to process messages (${var.environment}). Catches malformed routing rules, DynamoDB errors, invalid data, and events that EventBridge rejects. Lambda retries twice, then sends the event to the router DLQ."
  treat_missing_data  = "notBreaching"

  alarm_actions = [var.alarm_sns_topic_arn]
  ok_actions    = [var.alarm_sns_topic_arn]
}

# CloudWatch Alarm for emails that match no routing rule (custom metric)
resource "aws_cloudwatch_metric_alarm" "no_rule_matched" {
  count = var.monitoring_enabled ? 1 : 0

  alarm_name          = "ses-mail-no-rule-matched-${var.environment}"
  comparison_operator = "GreaterThanThreshold"
  evaluation_periods  = 1
  metric_name         = "NoRuleMatched"
  namespace           = "SESMail/${var.environment}"
  period              = 300
  statistic           = "Sum"
  threshold           = 0
  alarm_description   = "Alert when an email matches no routing rule (${var.environment}). It is kept in S3 but delivered to nobody."
  treat_missing_data  = "notBreaching"

  alarm_actions = [var.alarm_sns_topic_arn]
  ok_actions    = [var.alarm_sns_topic_arn]
}

# CloudWatch Alarm for Gmail forwarder failures (custom metric)
resource "aws_cloudwatch_metric_alarm" "gmail_forwarder_failures" {
  count = var.monitoring_enabled ? 1 : 0

  alarm_name          = "ses-mail-gmail-forwarder-failures-${var.environment}"
  comparison_operator = "GreaterThanThreshold"
  evaluation_periods  = 1
  metric_name         = "GmailForwardFailure"
  namespace           = "SESMail/${var.environment}"
  period              = 300
  statistic           = "Sum"
  threshold           = 0
  alarm_description   = "Alert when Gmail forwarder fails to forward messages (${var.environment}). Catches failures in Gmail API calls, token errors, or email formatting issues."
  treat_missing_data  = "notBreaching"

  alarm_actions = [var.alarm_sns_topic_arn]
  ok_actions    = [var.alarm_sns_topic_arn]
}

# CloudWatch Alarm for bouncer failures (custom metric)
resource "aws_cloudwatch_metric_alarm" "bouncer_failures" {
  count = var.monitoring_enabled ? 1 : 0

  alarm_name          = "ses-mail-bouncer-failures-${var.environment}"
  comparison_operator = "GreaterThanThreshold"
  evaluation_periods  = 1
  metric_name         = "BounceSendFailure"
  namespace           = "SESMail/${var.environment}"
  period              = 300
  statistic           = "Sum"
  threshold           = 0
  alarm_description   = "Alert when bouncer fails to send bounce notifications (${var.environment}). Catches failures in SES API calls or email generation."
  treat_missing_data  = "notBreaching"

  alarm_actions = [var.alarm_sns_topic_arn]
  ok_actions    = [var.alarm_sns_topic_arn]
}

# CloudWatch Alarm for SMTP credential manager failures (custom metric)
resource "aws_cloudwatch_metric_alarm" "smtp_credential_manager_failures" {
  count = var.monitoring_enabled ? 1 : 0

  alarm_name          = "ses-mail-smtp-credential-manager-failures-${var.environment}"
  comparison_operator = "GreaterThanThreshold"
  evaluation_periods  = 1
  metric_name         = "SMTPCredentialCreationFailure"
  namespace           = "SESMail/${var.environment}"
  period              = 300
  statistic           = "Sum"
  threshold           = 0
  alarm_description   = "Alert when SMTP credential manager fails to create credentials (${var.environment}). Catches failures in IAM operations or DynamoDB updates."
  treat_missing_data  = "notBreaching"

  alarm_actions = [var.alarm_sns_topic_arn]
  ok_actions    = [var.alarm_sns_topic_arn]
}

# CloudWatch Alarm for S3 tagging failures
resource "aws_cloudwatch_metric_alarm" "s3_tagging_failures" {
  count = var.monitoring_enabled ? 1 : 0

  alarm_name          = "ses-mail-s3-tagging-failures-${var.environment}"
  comparison_operator = "GreaterThanThreshold"
  evaluation_periods  = 1
  metric_name         = "S3TaggingFailures"
  namespace           = "SESMail/${var.environment}"
  period              = 300
  statistic           = "Sum"
  threshold           = 0
  alarm_description   = "Alert when S3 object tagging fails (${var.environment}). May indicate IAM permission issues or S3 API throttling. Note: NoSuchKey errors (object already deleted) are not counted as failures."
  treat_missing_data  = "notBreaching"

  alarm_actions = [var.alarm_sns_topic_arn]
  ok_actions    = [var.alarm_sns_topic_arn]
}

# ===========================
# Outbound Email Metric Alarms
# ===========================

# These use the SES reputation metrics rather than our own OutboundBounce/OutboundSend
# ratio: bounces and complaints often arrive long after the send they relate to.

# CloudWatch Alarm for SES reputation bounce rate (native AWS metric)
resource "aws_cloudwatch_metric_alarm" "ses_reputation_bounce" {
  count = var.monitoring_enabled ? 1 : 0

  alarm_name          = "ses-mail-reputation-bounce-rate-${var.environment}"
  comparison_operator = "GreaterThanThreshold"
  evaluation_periods  = 1
  metric_name         = "Reputation.BounceRate"
  namespace           = "AWS/SES"
  period              = 300
  statistic           = "Average"
  threshold           = 0.05 # 5% as decimal
  alarm_description   = "Alert when SES reputation bounce rate exceeds 5% (${var.environment})"
  treat_missing_data  = "notBreaching"

  dimensions = {
    ConfigurationSet = aws_ses_configuration_set.outbound.name
  }

  alarm_actions = [var.alarm_sns_topic_arn]
  ok_actions    = [var.alarm_sns_topic_arn]
}

# CloudWatch Alarm for SES reputation complaint rate (CRITICAL - native AWS metric)
resource "aws_cloudwatch_metric_alarm" "ses_reputation_complaint" {
  count = var.monitoring_enabled ? 1 : 0

  alarm_name          = "ses-mail-reputation-complaint-rate-${var.environment}"
  comparison_operator = "GreaterThanThreshold"
  evaluation_periods  = 1
  metric_name         = "Reputation.ComplaintRate"
  namespace           = "AWS/SES"
  period              = 300
  statistic           = "Average"
  threshold           = 0.001 # 0.1% as decimal
  alarm_description   = "CRITICAL: SES reputation complaint rate exceeds 0.1% (${var.environment}). Immediate action required to prevent account suspension!"
  treat_missing_data  = "notBreaching"

  dimensions = {
    ConfigurationSet = aws_ses_configuration_set.outbound.name
  }

  alarm_actions = [var.alarm_sns_topic_arn]
  ok_actions    = [var.alarm_sns_topic_arn]
}

# ===========================
# Canary Monitoring Alarms
# ===========================

# CloudWatch Alarm for canary test failures
resource "aws_cloudwatch_metric_alarm" "canary_failure_detected" {
  count = var.monitoring_enabled ? 1 : 0

  alarm_name          = "ses-mail-canary-failure-detected-${var.environment}"
  comparison_operator = "GreaterThanThreshold"
  evaluation_periods  = 1
  metric_name         = "CanaryFailure"
  namespace           = "SESMail/${var.environment}"
  period              = 3600 # 1 hour period
  statistic           = "Sum"
  threshold           = 0 # Alert on ANY failure
  alarm_description   = "Canary test failed - email pipeline may have issues (${var.environment}). Check canary monitor Step Function logs."
  treat_missing_data  = "notBreaching"

  alarm_actions = [var.alarm_sns_topic_arn]
  ok_actions    = [var.alarm_sns_topic_arn]

  tags = {
    Name        = "ses-mail-canary-failure-${var.environment}"
    Environment = var.environment
    Service     = "ses-mail"
    Severity    = "high"
  }
}

# CloudWatch Alarm for canary monitoring errors
resource "aws_cloudwatch_metric_alarm" "canary_monitor_errors" {
  count = var.monitoring_enabled ? 1 : 0

  alarm_name          = "ses-mail-canary-monitor-errors-${var.environment}"
  comparison_operator = "GreaterThanThreshold"
  evaluation_periods  = 1
  metric_name         = "CanaryMonitorErrors"
  namespace           = "SESMail/${var.environment}"
  period              = 3600 # 1 hour period
  statistic           = "Sum"
  threshold           = 0 # Alert on any monitoring error
  alarm_description   = "Canary monitoring system encountered errors (${var.environment}). Possible causes: DynamoDB query failure, incomplete canary record, or unknown status. Check Step Function execution history."
  treat_missing_data  = "notBreaching"

  alarm_actions = [var.alarm_sns_topic_arn]
  ok_actions    = [var.alarm_sns_topic_arn]

  tags = {
    Name        = "ses-mail-canary-monitor-errors-${var.environment}"
    Environment = var.environment
    Service     = "ses-mail"
    Severity    = "medium"
  }
}

# CloudWatch Alarm for canary monitor Step Function execution failures
resource "aws_cloudwatch_metric_alarm" "canary_monitor_stepfunction_failed" {
  count = var.monitoring_enabled ? 1 : 0

  alarm_name          = "ses-mail-canary-monitor-stepfunction-failed-${var.environment}"
  comparison_operator = "GreaterThanThreshold"
  evaluation_periods  = 1 # Alert immediately (bedding in period - catch transient issues)
  metric_name         = "ExecutionsFailed"
  namespace           = "AWS/States"
  period              = 3600 # 1 hour period
  statistic           = "Sum"
  threshold           = 0 # Any execution failure
  alarm_description   = "Canary monitor Step Function execution failed (${var.environment}). Check EventBridge rule, Step Function definition, and IAM permissions."
  treat_missing_data  = "notBreaching"

  dimensions = {
    StateMachineArn = aws_sfn_state_machine.canary_monitor.arn
  }

  alarm_actions = [var.alarm_sns_topic_arn]
  ok_actions    = [var.alarm_sns_topic_arn]

  tags = {
    Name        = "ses-mail-canary-stepfunction-failed-${var.environment}"
    Environment = var.environment
    Service     = "ses-mail"
    Severity    = "high"
  }
}
