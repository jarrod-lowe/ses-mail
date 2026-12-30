# Raw email endpoint: gives jmail a short-lived link to one raw email. jmail-email needs
# no permission on the bucket, and never learns where the email is kept.
# See docs/ARCHITECTURE.md. Everything here depends on var.jmail_deployment != null.
#
# It takes no part in delivering mail. If it fails, jmail tries again later.

# ===========================
# API
# ===========================

# HTTP API for the raw email endpoint. docs/openapi/raw-email.yaml describes it.
resource "aws_apigatewayv2_api" "raw_email" {
  count = var.jmail_deployment != null ? 1 : 0

  name          = "ses-mail-raw-email-${var.environment}"
  description   = "Gives jmail a short-lived link to one raw email"
  protocol_type = "HTTP"

  tags = {
    Name        = "ses-mail-raw-email-${var.environment}"
    Environment = var.environment
    Service     = "ses-mail"
    Purpose     = "Give jmail a link to one raw email"
  }
}

# The only route. API Gateway refuses a request that no AWS identity in this account has
# signed, or whose identity may not call this API. The Lambda then lets in one role only.
resource "aws_apigatewayv2_route" "raw_email_link" {
  count = var.jmail_deployment != null ? 1 : 0

  api_id             = aws_apigatewayv2_api.raw_email[0].id
  route_key          = "GET /v1/emails/{id}/link"
  authorization_type = "AWS_IAM"
  target             = "integrations/${aws_apigatewayv2_integration.raw_email_link[0].id}"
}

# Integration that passes the request to the Lambda
resource "aws_apigatewayv2_integration" "raw_email_link" {
  count = var.jmail_deployment != null ? 1 : 0

  api_id                 = aws_apigatewayv2_api.raw_email[0].id
  integration_type       = "AWS_PROXY"
  integration_uri        = aws_lambda_function.raw_email_link[0].invoke_arn
  payload_format_version = "2.0"
}

# Stage. With $default, the stage's name is not in the URL.
resource "aws_apigatewayv2_stage" "raw_email" {
  count = var.jmail_deployment != null ? 1 : 0

  api_id      = aws_apigatewayv2_api.raw_email[0].id
  name        = "$default"
  auto_deploy = true

  # Far more than jmail needs, but a runaway caller leaves room for the mail handlers
  default_route_settings {
    throttling_rate_limit  = 10
    throttling_burst_limit = 20
  }

  # Neither the path nor the query, so that this log doesn't say which email was asked for
  access_log_settings {
    destination_arn = aws_cloudwatch_log_group.raw_email_access_logs[0].arn
    format = jsonencode({
      time      = "$context.requestTime"
      route     = "$context.routeKey"
      status    = "$context.status"
      caller    = "$context.identity.userArn"
      requestId = "$context.requestId"
    })
  }

  tags = {
    Name        = "ses-mail-raw-email-${var.environment}"
    Environment = var.environment
    Service     = "ses-mail"
    Purpose     = "Give jmail a link to one raw email"
  }
}

# CloudWatch Log Group for the API's access log, which also shows requests that never
# reached the Lambda
resource "aws_cloudwatch_log_group" "raw_email_access_logs" {
  count = var.jmail_deployment != null ? 1 : 0

  name              = "/aws/apigateway/ses-mail-raw-email-${var.environment}"
  retention_in_days = 30
}

# ===========================
# Published Addresses
# ===========================

# jmail-email reads both of these when it deploys, so that it holds no names of ours.
# rdk decides the paths and values: one API's address, with no slash at the end, and its ARN.

resource "aws_ssm_parameter" "raw_email_url" {
  count = var.jmail_deployment != null ? 1 : 0

  name        = "/published/${var.jmail_deployment}/ses-mail/raw-email/url"
  description = "Address of the API that gives a link to one raw email"
  type        = "String"
  value       = aws_apigatewayv2_api.raw_email[0].api_endpoint

  tags = {
    Name        = "ses-mail-raw-email-url-${var.environment}"
    Environment = var.environment
    Service     = "ses-mail"
    Purpose     = "Tell jmail where the raw email endpoint is"
  }
}

resource "aws_ssm_parameter" "raw_email_arn" {
  count = var.jmail_deployment != null ? 1 : 0

  name        = "/published/${var.jmail_deployment}/ses-mail/raw-email/arn"
  description = "ARN of the API that gives a link to one raw email, for IAM policies"
  type        = "String"
  value       = aws_apigatewayv2_api.raw_email[0].execution_arn

  tags = {
    Name        = "ses-mail-raw-email-arn-${var.environment}"
    Environment = var.environment
    Service     = "ses-mail"
    Purpose     = "Tell jmail which API it needs permission to call"
  }
}

# ===========================
# Lambda Function
# ===========================

# Archive the raw email link Lambda function code (single file, no dependencies)
data "archive_file" "raw_email_link_zip" {
  type        = "zip"
  source_file = "${path.module}/lambda/raw_email_link.py"
  output_path = "${path.module}/lambda/raw_email_link.zip"
}

# Lambda function for giving a link to a raw email (triggered by API Gateway)
resource "aws_lambda_function" "raw_email_link" {
  count = var.jmail_deployment != null ? 1 : 0

  filename         = data.archive_file.raw_email_link_zip.output_path
  function_name    = "ses-mail-raw-email-link-${var.environment}"
  role             = aws_iam_role.lambda_raw_email_link_execution[0].arn
  handler          = "raw_email_link.lambda_handler"
  source_code_hash = data.archive_file.raw_email_link_zip.output_base64sha256
  runtime          = "python3.12"
  timeout          = 10 # The code's own S3 timeouts must add up to less than this
  memory_size      = 128

  # Attach shared layer for dependencies
  layers = [aws_lambda_layer_version.shared.arn]

  # Enable X-Ray tracing for distributed tracing
  tracing_config {
    mode = "Active"
  }

  environment {
    variables = {
      EMAIL_BUCKET       = aws_s3_bucket.email_storage.id
      ALLOWED_ACCOUNT_ID = data.aws_caller_identity.current.account_id
      # rdk makes this name from jmail-email's function "receive". Change both together.
      ALLOWED_ROLE_NAME = "jmail-email-${var.jmail_deployment}-receive"
    }
  }

  depends_on = [
    aws_iam_role_policy_attachment.lambda_raw_email_link_basic_execution,
    aws_iam_role_policy_attachment.lambda_raw_email_link_xray_access,
    aws_iam_role_policy.lambda_raw_email_link_access
  ]
}

# CloudWatch Log Group for the raw email link Lambda function
# The logs hold message IDs and the names of refused roles, but no links
resource "aws_cloudwatch_log_group" "lambda_raw_email_link_logs" {
  count = var.jmail_deployment != null ? 1 : 0

  name              = "/aws/lambda/${aws_lambda_function.raw_email_link[0].function_name}"
  retention_in_days = 30
}

# Allow this API's one route to invoke the Lambda
resource "aws_lambda_permission" "raw_email_link" {
  count = var.jmail_deployment != null ? 1 : 0

  statement_id  = "AllowRawEmailRoute"
  action        = "lambda:InvokeFunction"
  function_name = aws_lambda_function.raw_email_link[0].function_name
  principal     = "apigateway.amazonaws.com"
  source_arn    = "${aws_apigatewayv2_api.raw_email[0].execution_arn}/*/GET/v1/emails/*/link"
}

# ===========================
# Lambda IAM Role
# ===========================

# IAM role for the raw email link Lambda function
resource "aws_iam_role" "lambda_raw_email_link_execution" {
  count = var.jmail_deployment != null ? 1 : 0

  name               = "ses-mail-lambda-raw-email-link-${var.environment}"
  assume_role_policy = data.aws_iam_policy_document.lambda_assume_role.json
}

# Attach AWS managed policy for basic Lambda execution (CloudWatch Logs)
resource "aws_iam_role_policy_attachment" "lambda_raw_email_link_basic_execution" {
  count = var.jmail_deployment != null ? 1 : 0

  role       = aws_iam_role.lambda_raw_email_link_execution[0].name
  policy_arn = "arn:aws:iam::aws:policy/service-role/AWSLambdaBasicExecutionRole"
}

# Attach X-Ray write access (for distributed tracing)
resource "aws_iam_role_policy_attachment" "lambda_raw_email_link_xray_access" {
  count = var.jmail_deployment != null ? 1 : 0

  role       = aws_iam_role.lambda_raw_email_link_execution[0].name
  policy_arn = "arn:aws:iam::aws:policy/AWSXRayDaemonWriteAccess"
}

# IAM policy document for the raw email link Lambda
data "aws_iam_policy_document" "lambda_raw_email_link_access" {
  count = var.jmail_deployment != null ? 1 : 0

  # A link can do no more than the role that signed it. So this also limits every link
  # to reading raw emails.
  statement {
    effect = "Allow"
    actions = [
      "s3:GetObject"
    ]
    resources = [
      "${aws_s3_bucket.email_storage.arn}/emails/*"
    ]
  }

  # To tell a missing email from a fault. The Lambda only ever searches for one key.
  statement {
    effect = "Allow"
    actions = [
      "s3:ListBucket"
    ]
    resources = [
      aws_s3_bucket.email_storage.arn
    ]

    condition {
      test     = "StringLike"
      variable = "s3:prefix"
      values   = ["emails/*"]
    }
  }
}

# IAM policy for the raw email link Lambda to find and read raw emails
resource "aws_iam_role_policy" "lambda_raw_email_link_access" {
  count = var.jmail_deployment != null ? 1 : 0

  name   = "lambda-raw-email-link-access-${var.environment}"
  role   = aws_iam_role.lambda_raw_email_link_execution[0].id
  policy = data.aws_iam_policy_document.lambda_raw_email_link_access[0].json
}
