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

  # Retry policy for transient failures (the AWS defaults)
  # There is no dead letter queue or alarm yet, so do not rely on jmail alone
  retry_policy {
    maximum_event_age_in_seconds = 86400 # 24 hours
    maximum_retry_attempts       = 185
  }
}
