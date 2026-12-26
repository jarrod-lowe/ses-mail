# Generate random UUID for integration test token (test environment only)
resource "random_uuid" "integration_test_token" {
}

# SSM Parameter for integration test bypass token (test environment only)
resource "aws_ssm_parameter" "integration_test_token" {

  name        = "/ses-mail/${var.environment}/integration-test-token"
  description = "Secret token for bypassing spam checks in integration tests (${var.environment})"
  type        = "SecureString"
  value       = random_uuid.integration_test_token.result

  tags = {
    Name        = "integration-test-token-${var.environment}"
    Environment = var.environment
    Service     = "ses-mail"
    Purpose     = "Integration test bypass token"
  }
}

# SSM Parameter for storing Gmail OAuth token
resource "aws_ssm_parameter" "gmail_token" {
  name        = "/ses-mail/${var.environment}/gmail-token"
  description = "Gmail OAuth token for inserting emails via API (${var.environment})"
  type        = "SecureString"
  value       = "PLACEHOLDER - Update this value after deployment"

  lifecycle {
    ignore_changes = [value]
  }
}

# SSM Parameter for storing Gmail OAuth client credentials
resource "aws_ssm_parameter" "gmail_oauth_client_credentials" {
  name        = "/ses-mail/${var.environment}/gmail-forwarder/oauth/client-credentials"
  description = "Gmail OAuth client credentials JSON (client_secret.json contents) for ${var.environment}"
  type        = "SecureString"
  value       = "PLACEHOLDER - Upload the contents of client_secret.json after deployment"

  lifecycle {
    ignore_changes = [value]
  }

  tags = {
    Name        = "gmail-oauth-client-credentials-${var.environment}"
    Environment = var.environment
    Service     = "ses-mail"
    Purpose     = "Gmail OAuth client credentials for refresh script"
  }
}

# SSM Parameter for storing Gmail OAuth refresh token with metadata
resource "aws_ssm_parameter" "gmail_oauth_refresh_token" {
  name        = "/ses-mail/${var.environment}/gmail-forwarder/oauth/refresh-token"
  description = "Gmail OAuth refresh token with expiration metadata (JSON) for ${var.environment}"
  type        = "SecureString"
  value = jsonencode({
    token      = "PLACEHOLDER - Will be set by refresh_oauth_token.py script"
    created_at = "1970-01-01T00:00:00Z"
  })

  lifecycle {
    ignore_changes = [value]
  }

  tags = {
    Name        = "gmail-oauth-refresh-token-${var.environment}"
    Environment = var.environment
    Service     = "ses-mail"
    Purpose     = "Gmail OAuth refresh token with expiration tracking"
  }
}

# IAM policy document for Lambda assume role
data "aws_iam_policy_document" "lambda_assume_role" {
  statement {
    effect  = "Allow"
    actions = ["sts:AssumeRole"]

    principals {
      type        = "Service"
      identifiers = ["lambda.amazonaws.com"]
    }
  }
}

# IAM policy document for Lambda S3 access
data "aws_iam_policy_document" "lambda_s3_access" {
  statement {
    effect = "Allow"
    actions = [
      "s3:GetObject",
      "s3:DeleteObject",
      "s3:ListBucket",
      "s3:PutObjectTagging"
    ]
    resources = [
      aws_s3_bucket.email_storage.arn,
      "${aws_s3_bucket.email_storage.arn}/*"
    ]
  }
}

# IAM policy document for Lambda SSM access
data "aws_iam_policy_document" "lambda_ssm_access" {
  statement {
    effect = "Allow"
    actions = [
      "ssm:GetParameter",
      "ssm:GetParameters"
    ]
    resources = [
      aws_ssm_parameter.gmail_oauth_refresh_token.arn,
      aws_ssm_parameter.gmail_oauth_client_credentials.arn
    ]
  }
}

# IAM role for router enrichment Lambda function (used by EventBridge Pipes)
resource "aws_iam_role" "lambda_router_execution" {
  name               = "ses-mail-lambda-router-${var.environment}"
  assume_role_policy = data.aws_iam_policy_document.lambda_assume_role.json
}

# Attach AWS managed policy for basic Lambda execution (CloudWatch Logs) to router
resource "aws_iam_role_policy_attachment" "lambda_router_basic_execution" {
  role       = aws_iam_role.lambda_router_execution.name
  policy_arn = "arn:aws:iam::aws:policy/service-role/AWSLambdaBasicExecutionRole"
}

# IAM policy document for router Lambda DynamoDB access
data "aws_iam_policy_document" "lambda_router_dynamodb_access" {
  statement {
    effect = "Allow"
    actions = [
      "dynamodb:GetItem",
      "dynamodb:Query"
    ]
    resources = [
      aws_dynamodb_table.email_routing.arn
    ]
  }

  # Allow router lambda to read integration test token
  statement {
    effect = "Allow"
    actions = [
      "ssm:GetParameter"
    ]
    resources = [
      aws_ssm_parameter.integration_test_token.arn
    ]
  }
}

# IAM policy for router Lambda to access DynamoDB routing table
resource "aws_iam_role_policy" "lambda_router_dynamodb_access" {
  name   = "lambda-router-dynamodb-access-${var.environment}"
  role   = aws_iam_role.lambda_router_execution.id
  policy = data.aws_iam_policy_document.lambda_router_dynamodb_access.json
}

# IAM policy for router Lambda to access S3 (to read email metadata)
resource "aws_iam_role_policy" "lambda_router_s3_access" {
  name   = "lambda-router-s3-access-${var.environment}"
  role   = aws_iam_role.lambda_router_execution.id
  policy = data.aws_iam_policy_document.lambda_s3_access.json
}

# Attach X-Ray write access for router Lambda (for distributed tracing)
resource "aws_iam_role_policy_attachment" "lambda_router_xray_access" {
  role       = aws_iam_role.lambda_router_execution.name
  policy_arn = "arn:aws:iam::aws:policy/AWSXRayDaemonWriteAccess"
}

# IAM policy document for router Lambda CloudWatch metrics access
data "aws_iam_policy_document" "lambda_router_cloudwatch_metrics" {
  statement {
    effect = "Allow"
    actions = [
      "cloudwatch:PutMetricData"
    ]
    resources = ["*"]
    condition {
      test     = "StringEquals"
      variable = "cloudwatch:namespace"
      values   = ["SESMail/${var.environment}"]
    }
  }
}

# IAM policy for router Lambda to publish CloudWatch metrics
resource "aws_iam_role_policy" "lambda_router_cloudwatch_metrics" {
  name   = "lambda-router-cloudwatch-metrics-${var.environment}"
  role   = aws_iam_role.lambda_router_execution.id
  policy = data.aws_iam_policy_document.lambda_router_cloudwatch_metrics.json
}

# IAM policy document for router Lambda to publish events to EventBridge Event Bus
data "aws_iam_policy_document" "lambda_router_eventbridge_access" {
  statement {
    effect = "Allow"
    actions = [
      "events:PutEvents"
    ]
    resources = [
      aws_cloudwatch_event_bus.email_routing.arn
    ]
  }
}

# IAM policy for router Lambda to publish to EventBridge Event Bus
resource "aws_iam_role_policy" "lambda_router_eventbridge_access" {
  name   = "lambda-router-eventbridge-access-${var.environment}"
  role   = aws_iam_role.lambda_router_execution.id
  policy = data.aws_iam_policy_document.lambda_router_eventbridge_access.json
}

# IAM policy document for router Lambda to send failed events to its dead letter queue
data "aws_iam_policy_document" "lambda_router_dlq_access" {
  statement {
    effect = "Allow"
    actions = [
      "sqs:SendMessage"
    ]
    resources = [
      aws_sqs_queue.router_enrichment_dlq.arn
    ]
  }
}

# IAM policy for router Lambda to send failed events to its dead letter queue
resource "aws_iam_role_policy" "lambda_router_dlq_access" {
  name   = "lambda-router-dlq-access-${var.environment}"
  role   = aws_iam_role.lambda_router_execution.id
  policy = data.aws_iam_policy_document.lambda_router_dlq_access.json
}

# IAM role for tag-sync starter Lambda function
resource "aws_iam_role" "lambda_tag_sync_execution" {
  name               = "ses-mail-lambda-tag-sync-${var.environment}"
  assume_role_policy = data.aws_iam_policy_document.lambda_assume_role.json
}

# Attach basic Lambda execution role for tag-sync Lambda (CloudWatch Logs)
resource "aws_iam_role_policy_attachment" "lambda_tag_sync_basic_execution" {
  role       = aws_iam_role.lambda_tag_sync_execution.name
  policy_arn = "arn:aws:iam::aws:policy/service-role/AWSLambdaBasicExecutionRole"
}

# IAM policy document for tag-sync Lambda to access AppRegistry and Resource Groups
data "aws_iam_policy_document" "lambda_tag_sync_access" {
  statement {
    effect = "Allow"
    actions = [
      "servicecatalog:GetApplication"
    ]
    resources = ["*"]
  }

  statement {
    effect = "Allow"
    actions = [
      "resource-groups:StartTagSyncTask",
      "resource-groups:GetGroup",
      "resource-groups:CreateGroup",
      "resource-groups:Tag",
      "resource-groups:UpdateAccountSettings",
      "resource-groups:GetAccountSettings",
      "cloudformation:ListStackResources",
      "cloudformation:DescribeStacks",
      "iam:CreateServiceLinkedRole",
      "events:PutRule",
      "events:PutTargets",
      "events:DescribeRule",
      "events:ListTargetsByRule",
      "tag:GetResources",
      "tag:TagResources",
      "tag:UntagResources",
    ]
    resources = ["*"]
  }

  statement {
    effect = "Allow"
    actions = [
      "iam:PassRole"
    ]
    resources = [
      "arn:aws:iam::${data.aws_caller_identity.current.account_id}:role/ses-mail-tag-sync-role-${var.environment}"
    ]
    condition {
      test     = "StringEquals"
      variable = "iam:PassedToService"
      values   = ["resource-groups.amazonaws.com"]
    }
  }
}

# IAM policy for tag-sync Lambda
resource "aws_iam_role_policy" "lambda_tag_sync_access" {
  name   = "lambda-tag-sync-access-${var.environment}"
  role   = aws_iam_role.lambda_tag_sync_execution.id
  policy = data.aws_iam_policy_document.lambda_tag_sync_access.json
}

# Note: The service-linked role AWSServiceRoleForAWSServiceCatalogAppRegistry
# is automatically created by AWS when you first use AppRegistry.
# We don't manage it with Terraform to avoid conflicts.

# IAM role for tag-sync (separate from service-linked role)
# This role allows Resource Groups to discover and tag resources
data "aws_iam_policy_document" "tag_sync_assume_role" {
  statement {
    effect  = "Allow"
    actions = ["sts:AssumeRole"]

    principals {
      type        = "Service"
      identifiers = ["resource-groups.amazonaws.com"]
    }
  }
}

resource "aws_iam_role" "tag_sync" {
  name               = "ses-mail-tag-sync-role-${var.environment}"
  assume_role_policy = data.aws_iam_policy_document.tag_sync_assume_role.json
  description        = "Role for AppRegistry tag-sync to discover and tag resources"
}

# IAM policy document for tag-sync role permissions
data "aws_iam_policy_document" "tag_sync_permissions" {
  statement {
    effect = "Allow"
    actions = [
      "tag:GetResources",
      "tag:TagResources",
      "tag:UntagResources",
      "resource-groups:*",
      "cloudformation:ListStackResources",
      "cloudformation:DescribeStacks",
      "iam:CreateServiceLinkedRole",
      "events:PutRule",
      "events:PutTargets",
      "events:DescribeRule",
      "events:ListTargetsByRule",
      "servicecatalog:TagResource",
      "ssm:AddTagsToResource",
      "ssm:GetParameters",
    ]
    resources = ["*"]
  }
}

# Attach permissions to tag-sync role
resource "aws_iam_policy" "tag_sync_permissions" {
  name   = "ses-mail-tag-sync-permissions-${var.environment}"
  policy = data.aws_iam_policy_document.tag_sync_permissions.json
}

resource "aws_iam_role_policy_attachment" "tag_sync_custom" {
  role       = aws_iam_role.tag_sync.name
  policy_arn = aws_iam_policy.tag_sync_permissions.arn
}

resource "aws_iam_role_policy_attachment" "tag_sync_tag1" {
  role       = aws_iam_role.tag_sync.name
  policy_arn = "arn:aws:iam::aws:policy/ResourceGroupsTaggingAPITagUntagSupportedResources"
}

resource "aws_iam_role_policy_attachment" "tag_sync_tag2" {
  role       = aws_iam_role.tag_sync.name
  policy_arn = "arn:aws:iam::aws:policy/ResourceGroupsandTagEditorFullAccess"

}

# IAM role for Gmail forwarder Lambda function
resource "aws_iam_role" "lambda_gmail_forwarder_execution" {
  name               = "ses-mail-lambda-gmail-forwarder-${var.environment}"
  assume_role_policy = data.aws_iam_policy_document.lambda_assume_role.json
}

# Attach AWS managed policy for basic Lambda execution (CloudWatch Logs) to Gmail forwarder
resource "aws_iam_role_policy_attachment" "lambda_gmail_forwarder_basic_execution" {
  role       = aws_iam_role.lambda_gmail_forwarder_execution.name
  policy_arn = "arn:aws:iam::aws:policy/service-role/AWSLambdaBasicExecutionRole"
}

# IAM policy for Gmail forwarder Lambda to access S3
resource "aws_iam_role_policy" "lambda_gmail_forwarder_s3_access" {
  name   = "lambda-gmail-forwarder-s3-access-${var.environment}"
  role   = aws_iam_role.lambda_gmail_forwarder_execution.id
  policy = data.aws_iam_policy_document.lambda_s3_access.json
}

# IAM policy for Gmail forwarder Lambda to access SSM Parameter Store
resource "aws_iam_role_policy" "lambda_gmail_forwarder_ssm_access" {
  name   = "lambda-gmail-forwarder-ssm-access-${var.environment}"
  role   = aws_iam_role.lambda_gmail_forwarder_execution.id
  policy = data.aws_iam_policy_document.lambda_ssm_access.json
}

# Attach X-Ray write access for Gmail forwarder Lambda (for distributed tracing)
resource "aws_iam_role_policy_attachment" "lambda_gmail_forwarder_xray_access" {
  role       = aws_iam_role.lambda_gmail_forwarder_execution.name
  policy_arn = "arn:aws:iam::aws:policy/AWSXRayDaemonWriteAccess"
}

# IAM policy document for Gmail forwarder Lambda SQS access
# Note: This will be used once the SQS queue is created in Task 7
data "aws_iam_policy_document" "lambda_gmail_forwarder_sqs_access" {
  statement {
    effect = "Allow"
    actions = [
      "sqs:ReceiveMessage",
      "sqs:DeleteMessage",
      "sqs:GetQueueAttributes"
    ]
    resources = [
      aws_sqs_queue.gmail_forwarder.arn
    ]
  }

  statement {
    effect = "Allow"
    actions = [
      "sqs:SendMessage"
    ]
    resources = [
      aws_sqs_queue.gmail_forwarder_retry.arn
    ]
  }

  statement {
    effect = "Allow"
    actions = [
      "cloudwatch:PutMetricData"
    ]
    resources = ["*"]
  }
}

# IAM policy for Gmail forwarder Lambda to access SQS
# Note: This will be attached once the SQS queue is created in Task 7
resource "aws_iam_role_policy" "lambda_gmail_forwarder_sqs_access" {
  name   = "lambda-gmail-forwarder-sqs-access-${var.environment}"
  role   = aws_iam_role.lambda_gmail_forwarder_execution.id
  policy = data.aws_iam_policy_document.lambda_gmail_forwarder_sqs_access.json
}

# IAM policy document for gmail_forwarder Lambda DynamoDB access (for canary tracking)
data "aws_iam_policy_document" "lambda_gmail_forwarder_dynamodb" {
  statement {
    effect = "Allow"
    actions = [
      "dynamodb:UpdateItem"
    ]
    resources = [aws_dynamodb_table.email_routing.arn]
  }
}

# IAM policy for gmail_forwarder Lambda to update canary completion records in DynamoDB
resource "aws_iam_role_policy" "lambda_gmail_forwarder_dynamodb" {
  name   = "lambda-gmail-forwarder-dynamodb-${var.environment}"
  role   = aws_iam_role.lambda_gmail_forwarder_execution.id
  policy = data.aws_iam_policy_document.lambda_gmail_forwarder_dynamodb.json
}

# IAM role for bouncer Lambda function
resource "aws_iam_role" "lambda_bouncer_execution" {
  name               = "ses-mail-lambda-bouncer-${var.environment}"
  assume_role_policy = data.aws_iam_policy_document.lambda_assume_role.json
}

# Attach AWS managed policy for basic Lambda execution (CloudWatch Logs) to bouncer
resource "aws_iam_role_policy_attachment" "lambda_bouncer_basic_execution" {
  role       = aws_iam_role.lambda_bouncer_execution.name
  policy_arn = "arn:aws:iam::aws:policy/service-role/AWSLambdaBasicExecutionRole"
}

# IAM policy document for bouncer Lambda SES access
data "aws_iam_policy_document" "lambda_bouncer_ses_access" {
  statement {
    effect = "Allow"
    actions = [
      "ses:SendEmail",
      "ses:SendRawEmail"
    ]
    resources = ["*"]
  }

  statement {
    effect = "Allow"
    actions = [
      "cloudwatch:PutMetricData"
    ]
    resources = ["*"]
  }
}

# IAM policy for bouncer Lambda to send bounce emails via SES and publish CloudWatch metrics
resource "aws_iam_role_policy" "lambda_bouncer_ses_access" {
  name   = "lambda-bouncer-ses-access-${var.environment}"
  role   = aws_iam_role.lambda_bouncer_execution.id
  policy = data.aws_iam_policy_document.lambda_bouncer_ses_access.json
}

# Attach X-Ray write access for bouncer Lambda (for distributed tracing)
resource "aws_iam_role_policy_attachment" "lambda_bouncer_xray_access" {
  role       = aws_iam_role.lambda_bouncer_execution.name
  policy_arn = "arn:aws:iam::aws:policy/AWSXRayDaemonWriteAccess"
}

# IAM policy document for bouncer Lambda SQS access
# Note: This will be used once the SQS queue is created in Task 7
data "aws_iam_policy_document" "lambda_bouncer_sqs_access" {
  statement {
    effect = "Allow"
    actions = [
      "sqs:ReceiveMessage",
      "sqs:DeleteMessage",
      "sqs:GetQueueAttributes"
    ]
    resources = [
      aws_sqs_queue.bouncer.arn
    ]
  }
}

# IAM policy for bouncer Lambda to access SQS
# Note: This will be attached once the SQS queue is created in Task 7
resource "aws_iam_role_policy" "lambda_bouncer_sqs_access" {
  name   = "lambda-bouncer-sqs-access-${var.environment}"
  role   = aws_iam_role.lambda_bouncer_execution.id
  policy = data.aws_iam_policy_document.lambda_bouncer_sqs_access.json
}

# IAM role for SMTP credential manager Lambda function (triggers on DynamoDB Streams)
resource "aws_iam_role" "lambda_credential_manager_execution" {
  name               = "ses-mail-lambda-credential-manager-${var.environment}"
  assume_role_policy = data.aws_iam_policy_document.lambda_assume_role.json
  description        = "Role for SMTP credential manager Lambda function"
}

# Attach AWS managed policy for basic Lambda execution (CloudWatch Logs)
resource "aws_iam_role_policy_attachment" "lambda_credential_manager_basic_execution" {
  role       = aws_iam_role.lambda_credential_manager_execution.name
  policy_arn = "arn:aws:iam::aws:policy/service-role/AWSLambdaBasicExecutionRole"
}

# Attach X-Ray write access for credential manager Lambda (for distributed tracing per Requirement 9.1)
resource "aws_iam_role_policy_attachment" "lambda_credential_manager_xray_access" {
  role       = aws_iam_role.lambda_credential_manager_execution.name
  policy_arn = "arn:aws:iam::aws:policy/AWSXRayDaemonWriteAccess"
}

# IAM policy document for credential manager Lambda DynamoDB Streams access
data "aws_iam_policy_document" "lambda_credential_manager_dynamodb_streams" {
  statement {
    effect = "Allow"
    actions = [
      "dynamodb:GetRecords",
      "dynamodb:GetShardIterator",
      "dynamodb:DescribeStream",
      "dynamodb:ListStreams"
    ]
    resources = [
      "${aws_dynamodb_table.email_routing.arn}/stream/*"
    ]
  }

  statement {
    effect = "Allow"
    actions = [
      "dynamodb:PutItem",
      "dynamodb:UpdateItem",
      "dynamodb:GetItem"
    ]
    resources = [
      aws_dynamodb_table.email_routing.arn
    ]
  }
}

# IAM policy for credential manager Lambda to read DynamoDB Streams and write to table
resource "aws_iam_role_policy" "lambda_credential_manager_dynamodb_streams" {
  name   = "lambda-credential-manager-dynamodb-streams-${var.environment}"
  role   = aws_iam_role.lambda_credential_manager_execution.id
  policy = data.aws_iam_policy_document.lambda_credential_manager_dynamodb_streams.json
}

# IAM policy document for credential manager Lambda IAM user management
data "aws_iam_policy_document" "lambda_credential_manager_iam_access" {
  statement {
    effect = "Allow"
    actions = [
      "iam:CreateUser",
      "iam:GetUser",
      "iam:DeleteUser",
      "iam:CreateAccessKey",
      "iam:DeleteAccessKey",
      "iam:ListAccessKeys",
      "iam:PutUserPolicy",
      "iam:DeleteUserPolicy",
      "iam:GetUserPolicy",
      "iam:ListUserPolicies",
      "iam:TagUser"
    ]
    resources = [
      "arn:aws:iam::${data.aws_caller_identity.current.account_id}:user/ses-smtp-user-*"
    ]
  }
}

# IAM policy for credential manager Lambda to manage IAM users for SMTP
resource "aws_iam_role_policy" "lambda_credential_manager_iam_access" {
  name   = "lambda-credential-manager-iam-access-${var.environment}"
  role   = aws_iam_role.lambda_credential_manager_execution.id
  policy = data.aws_iam_policy_document.lambda_credential_manager_iam_access.json
}

# IAM policy document for credential manager Lambda KMS access
data "aws_iam_policy_document" "lambda_credential_manager_kms_access" {
  statement {
    effect = "Allow"
    actions = [
      "kms:Encrypt",
      "kms:Decrypt",
      "kms:GenerateDataKey",
      "kms:DescribeKey"
    ]
    resources = [
      aws_kms_key.smtp_credentials.arn
    ]
  }
}

# IAM policy for credential manager Lambda to use KMS for encryption
resource "aws_iam_role_policy" "lambda_credential_manager_kms_access" {
  name   = "lambda-credential-manager-kms-access-${var.environment}"
  role   = aws_iam_role.lambda_credential_manager_execution.id
  policy = data.aws_iam_policy_document.lambda_credential_manager_kms_access.json
}

# IAM policy document for credential manager Lambda CloudWatch metrics access
data "aws_iam_policy_document" "lambda_credential_manager_cloudwatch_metrics" {
  statement {
    effect = "Allow"
    actions = [
      "cloudwatch:PutMetricData"
    ]
    resources = ["*"]
    condition {
      test     = "StringEquals"
      variable = "cloudwatch:namespace"
      values   = ["SESMail/${var.environment}", "SESMail/SMTPCredentials"]
    }
  }
}

# IAM policy for credential manager Lambda to publish CloudWatch metrics
resource "aws_iam_role_policy" "lambda_credential_manager_cloudwatch_metrics" {
  name   = "lambda-credential-manager-cloudwatch-metrics-${var.environment}"
  role   = aws_iam_role.lambda_credential_manager_execution.id
  policy = data.aws_iam_policy_document.lambda_credential_manager_cloudwatch_metrics.json
}

# ===========================
# Outbound Metrics Publisher Lambda IAM
# ===========================

# IAM role for outbound metrics publisher Lambda function
resource "aws_iam_role" "lambda_outbound_metrics" {
  name               = "ses-mail-lambda-outbound-metrics-${var.environment}"
  assume_role_policy = data.aws_iam_policy_document.lambda_assume_role.json
}

# Attach AWS managed policy for basic Lambda execution (CloudWatch Logs)
resource "aws_iam_role_policy_attachment" "lambda_outbound_metrics_basic_execution" {
  role       = aws_iam_role.lambda_outbound_metrics.name
  policy_arn = "arn:aws:iam::aws:policy/service-role/AWSLambdaBasicExecutionRole"
}

# IAM policy document for outbound metrics Lambda CloudWatch metrics access
data "aws_iam_policy_document" "lambda_outbound_metrics_cloudwatch" {
  statement {
    effect = "Allow"
    actions = [
      "cloudwatch:PutMetricData"
    ]
    resources = ["*"]
    condition {
      test     = "StringEquals"
      variable = "cloudwatch:namespace"
      values   = ["SESMail/${var.environment}"]
    }
  }
}

# IAM policy for outbound metrics Lambda to publish CloudWatch metrics
resource "aws_iam_role_policy" "lambda_outbound_metrics_cloudwatch" {
  name   = "lambda-outbound-metrics-cloudwatch-${var.environment}"
  role   = aws_iam_role.lambda_outbound_metrics.id
  policy = data.aws_iam_policy_document.lambda_outbound_metrics_cloudwatch.json
}

# Attach X-Ray write access for outbound metrics Lambda (for distributed tracing)
resource "aws_iam_role_policy_attachment" "lambda_outbound_metrics_xray_access" {
  role       = aws_iam_role.lambda_outbound_metrics.name
  policy_arn = "arn:aws:iam::aws:policy/AWSXRayDaemonWriteAccess"
}

# ===========================
# Canary Sender Lambda IAM
# ===========================

# IAM role for canary sender Lambda function
resource "aws_iam_role" "lambda_canary_sender" {
  name               = "ses-mail-lambda-canary-sender-${var.environment}"
  assume_role_policy = data.aws_iam_policy_document.lambda_assume_role.json
  description        = "Role for canary sender Lambda function"
}

# Attach AWS managed policy for basic Lambda execution (CloudWatch Logs)
resource "aws_iam_role_policy_attachment" "lambda_canary_sender_basic_execution" {
  role       = aws_iam_role.lambda_canary_sender.name
  policy_arn = "arn:aws:iam::aws:policy/service-role/AWSLambdaBasicExecutionRole"
}

# IAM policy document for canary sender Lambda CloudWatch metrics access
data "aws_iam_policy_document" "lambda_canary_sender_cloudwatch_metrics" {
  statement {
    effect = "Allow"
    actions = [
      "cloudwatch:PutMetricData"
    ]
    resources = ["*"]
    condition {
      test     = "StringEquals"
      variable = "cloudwatch:namespace"
      values   = ["SESMail/${var.environment}"]
    }
  }
}

# IAM policy for canary sender Lambda to publish CloudWatch metrics
resource "aws_iam_role_policy" "lambda_canary_sender_cloudwatch_metrics" {
  name   = "lambda-canary-sender-cloudwatch-metrics-${var.environment}"
  role   = aws_iam_role.lambda_canary_sender.id
  policy = data.aws_iam_policy_document.lambda_canary_sender_cloudwatch_metrics.json
}

# Attach X-Ray write access for canary sender Lambda (for distributed tracing)
resource "aws_iam_role_policy_attachment" "lambda_canary_sender_xray_access" {
  role       = aws_iam_role.lambda_canary_sender.name
  policy_arn = "arn:aws:iam::aws:policy/AWSXRayDaemonWriteAccess"
}

# IAM policy document for canary sender Lambda SES access
data "aws_iam_policy_document" "lambda_canary_sender_ses" {
  statement {
    effect = "Allow"
    actions = [
      "ses:SendRawEmail"
    ]
    resources = ["*"]
  }
}

# IAM policy for canary sender Lambda to send emails via SES
resource "aws_iam_role_policy" "lambda_canary_sender_ses" {
  name   = "lambda-canary-sender-ses-${var.environment}"
  role   = aws_iam_role.lambda_canary_sender.id
  policy = data.aws_iam_policy_document.lambda_canary_sender_ses.json
}

# IAM policy document for canary sender Lambda DynamoDB access
data "aws_iam_policy_document" "lambda_canary_sender_dynamodb" {
  statement {
    effect = "Allow"
    actions = [
      "dynamodb:PutItem"
    ]
    resources = [aws_dynamodb_table.email_routing.arn]
  }
}

# IAM policy for canary sender Lambda to write tracking records to DynamoDB
resource "aws_iam_role_policy" "lambda_canary_sender_dynamodb" {
  name   = "lambda-canary-sender-dynamodb-${var.environment}"
  role   = aws_iam_role.lambda_canary_sender.id
  policy = data.aws_iam_policy_document.lambda_canary_sender_dynamodb.json
}
