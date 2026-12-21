# Outputs for DNS configuration (grouped by domain)

output "domain_verification_status" {
  description = "Domain verification status (verified via DKIM in SESv2)"
  value = {
    for domain, identity in aws_sesv2_email_identity.main :
    domain => identity.verification_status
  }
}

output "dkim_tokens" {
  description = "DKIM tokens for email authentication (by domain)"
  value = {
    for domain, identity in aws_sesv2_email_identity.main :
    domain => try(identity.dkim_signing_attributes[0].tokens, [])
  }
}

# Additional outputs for reference

output "s3_bucket_name" {
  description = "Name of the S3 bucket storing emails"
  value       = aws_s3_bucket.email_storage.id
}

output "s3_bucket_arn" {
  description = "ARN of the S3 bucket storing emails"
  value       = aws_s3_bucket.email_storage.arn
}

output "ses_receipt_rule_set" {
  description = "Name of the SES receipt rule set"
  value       = aws_ses_receipt_rule_set.main.rule_set_name
}

output "ssm_parameter_name" {
  description = "SSM Parameter Store parameter name for Gmail token"
  value       = aws_ssm_parameter.gmail_token.name
}

output "cloudwatch_dashboard_url" {
  description = "URL to the CloudWatch dashboard (null when monitoring is disabled)"
  value       = var.monitoring_enabled ? "https://console.aws.amazon.com/cloudwatch/home?region=${var.aws_region}#dashboards:name=${aws_cloudwatch_dashboard.ses_mail[0].dashboard_name}" : null
}

output "dynamodb_routing_table_name" {
  description = "Name of the DynamoDB routing rules table"
  value       = aws_dynamodb_table.email_routing.name
}

output "dynamodb_routing_table_arn" {
  description = "ARN of the DynamoDB routing rules table"
  value       = aws_dynamodb_table.email_routing.arn
}

output "resource_group_name" {
  description = "Name of the AWS Resource Group for this environment"
  value       = aws_resourcegroups_group.ses_mail.name
}

output "resource_group_arn" {
  description = "ARN of the AWS Resource Group for this environment"
  value       = aws_resourcegroups_group.ses_mail.arn
}

output "resource_group_url" {
  description = "URL to view the Resource Group in AWS Console"
  value       = "https://console.aws.amazon.com/resource-groups/group/${aws_resourcegroups_group.ses_mail.name}"
}

output "appregistry_application_id" {
  description = "ID of the AWS Service Catalog AppRegistry application"
  value       = aws_servicecatalogappregistry_application.ses_mail.id
}

output "appregistry_application_arn" {
  description = "ARN of the AWS Service Catalog AppRegistry application"
  value       = aws_servicecatalogappregistry_application.ses_mail.arn
}

output "appregistry_application_tag" {
  description = "Application tag that can be used to associate resources with this application"
  value       = aws_servicecatalogappregistry_application.ses_mail.application_tag
}

output "myapplications_url" {
  description = "URL to view this application in AWS Console myApplications"
  value       = "https://console.aws.amazon.com/systems-manager/appmanager/application/AWS_AppRegistry_Application-${aws_servicecatalogappregistry_application.ses_mail.id}"
}

output "eventbridge_event_bus_name" {
  description = "Name of the EventBridge Event Bus for email routing"
  value       = aws_cloudwatch_event_bus.email_routing.name
}

output "eventbridge_event_bus_arn" {
  description = "ARN of the EventBridge Event Bus for email routing"
  value       = aws_cloudwatch_event_bus.email_routing.arn
}

output "eventbridge_gmail_rule_name" {
  description = "Name of the EventBridge rule for Gmail forwarding"
  value       = aws_cloudwatch_event_rule.gmail_forwarder.name
}

output "eventbridge_gmail_rule_arn" {
  description = "ARN of the EventBridge rule for Gmail forwarding"
  value       = aws_cloudwatch_event_rule.gmail_forwarder.arn
}

output "eventbridge_bouncer_rule_name" {
  description = "Name of the EventBridge rule for bouncer"
  value       = aws_cloudwatch_event_rule.bouncer.name
}

output "eventbridge_bouncer_rule_arn" {
  description = "ARN of the EventBridge rule for bouncer"
  value       = aws_cloudwatch_event_rule.bouncer.arn
}

# SMTP Configuration Outputs

output "smtp_endpoint" {
  description = "SES SMTP server endpoint for email client configuration"
  value       = "email-smtp.${var.aws_region}.amazonaws.com"
}

output "smtp_ports" {
  description = "Recommended SMTP ports and security settings"
  value = {
    recommended = {
      port     = 587
      security = "STARTTLS"
      note     = "Recommended for most email clients (Gmail, Outlook, Thunderbird)"
    }
    alternative = {
      port     = 465
      security = "TLS Wrapper"
      note     = "Alternative TLS connection method"
    }
    legacy = {
      port     = 25
      security = "STARTTLS"
      note     = "Often blocked by ISPs, not recommended"
    }
  }
}

output "smtp_region" {
  description = "AWS region for SES SMTP endpoint"
  value       = var.aws_region
}

output "spf_record" {
  description = "Recommended SPF record for each domain to authorize SES for outbound email"
  value = {
    for domain in var.domain : domain => {
      name = domain
      type = "TXT"
      value = join(" ", concat(
        ["v=spf1"],
        [for a_record in var.spf_a_records : "a:${a_record}"],
        [for mx_record in var.spf_mx_records : "mx:${mx_record}"],
        ["include:amazonses.com"],
        [for include in var.spf_include_domains : "include:${include}"],
        [var.spf_policy == "fail" ? "-all" : "~all"]
      ))
      purpose = "Authorize SES to send emails on behalf of ${domain}"
      note    = var.spf_policy == "fail" ? "Hard fail (-all) - unauthorized senders will be rejected" : "Soft fail (~all) - unauthorized senders marked as suspicious but accepted"
    }
  }
}

output "dns_configuration_summary" {
  description = "Summary of all DNS records to configure in Route53, grouped by domain"
  value = {
    note = "Add these records to your Route53 hosted zone in the other AWS account. SESv2 uses DKIM records for both authentication and verification."
    domains = {
      for domain in var.domain : domain => concat(
        [
          {
            name     = domain
            type     = "MX"
            priority = 10
            value    = "inbound-smtp.${var.aws_region}.amazonaws.com"
            purpose  = "Primary email receiving (SES)"
          },
        ],
        [
          for mx in var.backup_mx_records : {
            name     = domain
            type     = "MX"
            priority = mx.priority
            value    = mx.hostname
            purpose  = "Backup email receiving (priority ${mx.priority})"
          }
        ],
        [
          {
            name = domain
            type = "TXT"
            value = join(" ", concat(
              ["v=spf1"],
              [for a_record in var.spf_a_records : "a:${a_record}"],
              [for mx_record in var.spf_mx_records : "mx:${mx_record}"],
              ["include:amazonses.com"],
              [for include in var.spf_include_domains : "include:${include}"],
              [var.spf_policy == "fail" ? "-all" : "~all"]
            ))
            purpose = "SPF - authorize SES to send emails (${var.spf_policy == "fail" ? "hard fail" : "soft fail"})"
          },
          {
            name    = "_dmarc.${domain}"
            type    = "TXT"
            value   = var.dmarc_rua_prefix != "" ? "v=DMARC1; p=reject; sp=${var.dmarc_sp_policy}; rua=mailto:${var.dmarc_rua_prefix}@${domain}" : "v=DMARC1; p=reject; sp=${var.dmarc_sp_policy}"
            purpose = "DMARC policy - rejects spoofed mail for domain and subdomains"
          }
        ],
        [
          for token in try(aws_sesv2_email_identity.main[domain].dkim_signing_attributes[0].tokens, []) : {
            name    = "${token}._domainkey.${domain}"
            type    = "CNAME"
            value   = "${token}.dkim.amazonses.com"
            purpose = "DKIM authentication and domain verification (SESv2)"
          }
        ],
        [
          {
            name     = "${var.mail_from_subdomain}.${domain}"
            type     = "MX"
            priority = 10
            value    = "feedback-smtp.${var.aws_region}.amazonses.com"
            purpose  = "Custom MAIL FROM domain - handles bounce notifications"
          },
          {
            name    = "${var.mail_from_subdomain}.${domain}"
            type    = "TXT"
            value   = "v=spf1 include:amazonses.com ${var.spf_policy == "fail" ? "-all" : "~all"}"
            purpose = "SPF for custom MAIL FROM domain"
          }
        ],
        var.mta_sts_mode != "none" ? [
          {
            name    = "_mta-sts.${domain}"
            type    = "TXT"
            value   = "v=STSv1; id=${local.mta_sts_policy_id}"
            purpose = "MTA-STS policy ID"
          },
          {
            name    = "mta-sts.${domain}"
            type    = "CNAME"
            value   = aws_cloudfront_distribution.mta_sts[domain].domain_name
            purpose = "MTA-STS policy endpoint"
          }
        ] : [],
        var.tlsrpt_rua_prefix != "" ? [
          {
            name    = "_smtp._tls.${domain}"
            type    = "TXT"
            value   = "v=TLSRPTv1; rua=mailto:${var.tlsrpt_rua_prefix}@${domain}"
            purpose = "TLS reporting"
          }
        ] : [],
        var.mta_sts_mode != "none" ? [
          for record in aws_acm_certificate.mta_sts[domain].domain_validation_options : {
            name    = record.resource_record_name
            type    = record.resource_record_type
            value   = record.resource_record_value
            purpose = "ACM certificate validation for mta-sts.${domain}"
          }
        ] : []
      )
    }
  }
}

# Step Function Outputs

output "stepfunction_retry_processor_arn" {
  description = "ARN of the Step Function for retry processing"
  value       = aws_sfn_state_machine.retry_processor.arn
}

output "stepfunction_retry_processor_name" {
  description = "Name of the Step Function for retry processing"
  value       = aws_sfn_state_machine.retry_processor.name
}

output "gmail_forwarder_retry_queue_url" {
  description = "URL of the Gmail forwarder retry queue"
  value       = aws_sqs_queue.gmail_forwarder_retry.url
}

output "gmail_forwarder_retry_queue_arn" {
  description = "ARN of the Gmail forwarder retry queue"
  value       = aws_sqs_queue.gmail_forwarder_retry.arn
}

# ===========================
# Outbound Email Metrics Outputs
# ===========================

output "ses_configuration_set_name" {
  description = "Name of the SES Configuration Set for outbound email tracking"
  value       = aws_ses_configuration_set.outbound.name
}

output "ses_configuration_set_arn" {
  description = "ARN of the SES Configuration Set for outbound email tracking"
  value       = aws_ses_configuration_set.outbound.arn
}

output "outbound_metrics_lambda_name" {
  description = "Name of the Lambda function that publishes outbound email metrics"
  value       = aws_lambda_function.outbound_metrics_publisher.function_name
}

output "outbound_metrics_lambda_arn" {
  description = "ARN of the Lambda function that publishes outbound email metrics"
  value       = aws_lambda_function.outbound_metrics_publisher.arn
}
