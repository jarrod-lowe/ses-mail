# Operations Guide

This guide covers day-to-day operational tasks for managing the SES Mail system. Use the quick reference table below to find common commands quickly.

## Table of Contents

- [Quick Start for Day-to-Day Operations](#quick-start-for-day-to-day-operations)
- [Quick Command Reference](#quick-command-reference)
- [Email Routing Management](#email-routing-management)
- [Router Alarms](#router-alarms)
- [Gmail Delivery Alarms](#gmail-delivery-alarms)
- [Event Keeper Alarms](#event-keeper-alarms)
- [jmail Delivery Alarms](#jmail-delivery-alarms)
- [Raw Email Endpoint](#raw-email-endpoint)
- [OAuth Token Management](#oauth-token-management)
- [SMTP Credential Management](#smtp-credential-management)
- [Outbound Email Monitoring](#outbound-email-monitoring)
- [Monitoring, Troubleshooting, and Recovery](#monitoring-troubleshooting-and-recovery) - See [MONITORING.md](MONITORING.md) and [RECOVERY.md](RECOVERY.md)
- [Backup and Recovery](#backup-and-recovery)
- [Best Practices](#best-practices)
- [Escalation Paths](#escalation-paths)

## Quick Start for Day-to-Day Operations

**Most common tasks:**

1. **Refresh OAuth token** (when Google rejects it; every 7 days in testing mode)

   ```bash
   AWS_PROFILE=ses-mail python3 scripts/refresh_oauth_token.py --env test
   ```

2. **Add routing rule** (when adding new email addresses)
   - See [Email Routing Management](#adding-routing-rules) for detailed commands
   - Quick example: Forward `new@example.com` to Gmail:

   ```bash
   AWS_PROFILE=ses-mail aws dynamodb put-item \
     --table-name ses-mail-email-routing-test \
     --item '{"PK": {"S": "ROUTE#new@example.com"}, "SK": {"S": "RULE#v1"}, ...}'
   ```

3. **Check logs** (when debugging email issues)

   ```bash
   # Router logs
   AWS_PROFILE=ses-mail aws logs tail /aws/lambda/ses-mail-router-enrichment-test --follow

   # Gmail forwarder logs
   AWS_PROFILE=ses-mail aws logs tail /aws/lambda/ses-mail-gmail-forwarder-test --follow
   ```

4. **Monitor dashboard** (weekly health check)

   ```bash
   # Get dashboard URL
   cd terraform/environments/test && terraform output dashboard_url
   ```

**In an emergency:**

1. Check [MONITORING.md - Common Failure Scenarios](MONITORING.md#common-failure-scenarios) for your issue
2. Follow [MONITORING.md - Incident Response Procedures](MONITORING.md#incident-response-procedures) appropriate to severity
3. Review [Escalation Paths](#escalation-paths) if you need additional support

**First time here?** Start with [SETUP.md](SETUP.md) for initial deployment, then return here for day-to-day operations.

## Quick Command Reference

| Task | Command |
| ---- | ------- |
| **Deploy Changes** | `AWS_PROFILE=ses-mail make apply ENV=test` |
| **Show Plan** | `AWS_PROFILE=ses-mail make show-plan ENV=test` |
| **Validate Config** | `AWS_PROFILE=ses-mail make validate ENV=test` |
| **Refresh OAuth Token** | `AWS_PROFILE=ses-mail python3 scripts/refresh_oauth_token.py --env test` |
| **Add Routing Rule** | See [Email Routing Management](#adding-routing-rules) |
| **View Router Logs** | `AWS_PROFILE=ses-mail aws logs tail /aws/lambda/ses-mail-router-enrichment-test --follow` |
| **View Gmail Forwarder Logs** | `AWS_PROFILE=ses-mail aws logs tail /aws/lambda/ses-mail-gmail-forwarder-test --follow` |
| **Check Queue Depth** | `AWS_PROFILE=ses-mail aws sqs get-queue-attributes --queue-url <queue-url> --attribute-names ApproximateNumberOfMessages` |
| **Get Terraform Outputs** | `AWS_PROFILE=ses-mail make outputs ENV=test` |
| **View CloudWatch Dashboard** | `cd terraform/environments/test && terraform output dashboard_url` |
| **Check Canary Status** | `AWS_PROFILE=ses-mail aws cloudwatch get-metric-statistics --namespace "SESMail/test" --metric-name CanarySuccess --start-time $(date -u -v-24H +%Y-%m-%dT%H:%M:%S) --end-time $(date -u +%Y-%m-%dT%H:%M:%S) --period 3600 --statistics Sum` |
| **View Canary Sender Logs** | `AWS_PROFILE=ses-mail aws logs tail /aws/lambda/ses-mail-canary-sender-test --follow` |
| **List Canary SF Executions** | `AWS_PROFILE=ses-mail aws stepfunctions list-executions --state-machine-arn <arn> --max-results 10` |
| **Manual Canary Test** | `AWS_PROFILE=ses-mail aws lambda invoke --function-name ses-mail-canary-sender-test --payload '{}' /tmp/response.json` |
| **Run Integration Tests** | `AWS_PROFILE=ses-mail python3 scripts/integration_test.py --env test` |

## Email Routing Management

### Understanding Routing Rules

The system uses DynamoDB to store email routing rules with hierarchical address matching. The router lambda performs lookups in this order (first match wins):

1. **Exact match**: `ROUTE#user+tag@example.com`
2. **Normalized match**: `ROUTE#user@example.com` (removes +tag for Gmail plus addressing)
3. **Domain wildcard**: `ROUTE#*@example.com`
4. **Global wildcard**: `ROUTE#*` (default catch-all)

**Save addresses in lower case.** Each level tries the address as received, then in lower case. A lower-case rule matches however the sender writes the address. A rule saved with capitals matches only an address written in exactly the same way.

If no rule matches, the email is kept in S3 but delivered to nobody, and the `ses-mail-no-rule-matched-{env}` alarm fires. A `store` rule does not trigger the alarm.

A rule that is malformed does not fall through to a wider rule. The router fails, and the email ends up in the router DLQ. See [Router Alarms](#router-alarms). Disabled rules are skipped without being checked. Changes apply to the next email.

### DynamoDB Table Structure

**Table Name**: `ses-mail-email-routing-{environment}`

**Key Schema:**

- **PK (Primary Key)**: `ROUTE#<email-pattern>`
- **SK (Sort Key)**: `RULE#v1`

**Attributes:**

- `entity_type`: Always `"ROUTE"`
- `recipient`: Email pattern (denormalized from PK)
- `actions`: List of action objects (see format below)
- `enabled`: Boolean (`true` or `false`)
- `created_at`: ISO 8601 timestamp
- `updated_at`: ISO 8601 timestamp
- `description`: Human-readable description

**Actions Format:**

The `actions` attribute is a list of action objects. Each action has:
- `type`: `"forward-to-gmail"`, `"deliver-to-jmap"` (skipped if JMAP is not deployed), `"deliver-to-jmail"` (skipped if `jmail_deployment` is not set), `"bounce"`, or `"store"`. Anything else fails
- `target`: Target email for `forward-to-gmail`, or JMAP account ID for `deliver-to-jmap`. Omit for others

There must be at least one action, not counting skipped ones.

**Don't rely on `deliver-to-jmail` yet.** Events reach jmail's queue, but jmail doesn't store email yet, so keep `forward-to-gmail` on the same rule.

**`jmail_deployment` needs jmail-email to be deployed first.** Terraform reads the queue's address from SSM, so `make plan` fails if that jmail environment doesn't exist or was removed. Set `jmail_deployment` to `null` to disconnect it. That also removes the [raw email endpoint](#raw-email-endpoint), and jmail-email's own deployments then fail, as they read its address.

Single action example:
```json
"actions": [{"type": "forward-to-gmail", "target": "me@gmail.com"}]
```

Multi-action example (forward AND store):
```json
"actions": [
  {"type": "forward-to-gmail", "target": "me@gmail.com"},
  {"type": "store"}
]
```

### Adding Routing Rules

#### Forward Specific Address to Gmail

```bash
AWS_PROFILE=ses-mail aws dynamodb put-item \
  --table-name ses-mail-email-routing-test \
  --item '{
    "PK": {"S": "ROUTE#support@example.com"},
    "SK": {"S": "RULE#v1"},
    "entity_type": {"S": "ROUTE"},
    "recipient": {"S": "support@example.com"},
    "actions": {"L": [{"M": {"type": {"S": "forward-to-gmail"}, "target": {"S": "your-email@gmail.com"}}}]},
    "enabled": {"BOOL": true},
    "created_at": {"S": "'$(date -u +%Y-%m-%dT%H:%M:%SZ)'"},
    "updated_at": {"S": "'$(date -u +%Y-%m-%dT%H:%M:%SZ)'"},
    "description": {"S": "Forward support emails to Gmail"}
  }'
```

#### Forward All Emails for a Domain

```bash
AWS_PROFILE=ses-mail aws dynamodb put-item \
  --table-name ses-mail-email-routing-test \
  --item '{
    "PK": {"S": "ROUTE#*@example.com"},
    "SK": {"S": "RULE#v1"},
    "entity_type": {"S": "ROUTE"},
    "recipient": {"S": "*@example.com"},
    "actions": {"L": [{"M": {"type": {"S": "forward-to-gmail"}, "target": {"S": "catch-all@gmail.com"}}}]},
    "enabled": {"BOOL": true},
    "created_at": {"S": "'$(date -u +%Y-%m-%dT%H:%M:%SZ)'"},
    "updated_at": {"S": "'$(date -u +%Y-%m-%dT%H:%M:%SZ)'"},
    "description": {"S": "Forward all domain emails to Gmail"}
  }'
```

#### Multi-Action Rule (Forward AND Store)

Use multiple actions to both forward to Gmail and keep a copy in S3:

```bash
AWS_PROFILE=ses-mail aws dynamodb put-item \
  --table-name ses-mail-email-routing-test \
  --item '{
    "PK": {"S": "ROUTE#important@example.com"},
    "SK": {"S": "RULE#v1"},
    "entity_type": {"S": "ROUTE"},
    "recipient": {"S": "important@example.com"},
    "actions": {"L": [
      {"M": {"type": {"S": "forward-to-gmail"}, "target": {"S": "your-email@gmail.com"}}},
      {"M": {"type": {"S": "store"}}}
    ]},
    "enabled": {"BOOL": true},
    "created_at": {"S": "'$(date -u +%Y-%m-%dT%H:%M:%SZ)'"},
    "updated_at": {"S": "'$(date -u +%Y-%m-%dT%H:%M:%SZ)'"},
    "description": {"S": "Forward to Gmail and keep a copy in S3"}
  }'
```

#### Bounce Unmatched Emails (Default Rule)

```bash
AWS_PROFILE=ses-mail aws dynamodb put-item \
  --table-name ses-mail-email-routing-test \
  --item '{
    "PK": {"S": "ROUTE#*"},
    "SK": {"S": "RULE#v1"},
    "entity_type": {"S": "ROUTE"},
    "recipient": {"S": "*"},
    "actions": {"L": [{"M": {"type": {"S": "bounce"}}}]},
    "enabled": {"BOOL": true},
    "created_at": {"S": "'$(date -u +%Y-%m-%dT%H:%M:%SZ)'"},
    "updated_at": {"S": "'$(date -u +%Y-%m-%dT%H:%M:%SZ)'"},
    "description": {"S": "Default: bounce all unmatched emails"}
  }'
```

#### Forward Canary Test Emails (Required for Canary Monitoring)

**IMPORTANT**: The canary monitoring system requires a routing rule for `ses-canary-{env}@domain.com`:

```bash
AWS_PROFILE=ses-mail aws dynamodb put-item \
  --table-name ses-mail-email-routing-test \
  --item '{
    "PK": {"S": "ROUTE#ses-canary-test@YOUR_DOMAIN"},
    "SK": {"S": "RULE#v1"},
    "entity_type": {"S": "ROUTE"},
    "recipient": {"S": "ses-canary-test@YOUR_DOMAIN"},
    "actions": {"L": [{"M": {"type": {"S": "forward-to-gmail"}, "target": {"S": "your-email@gmail.com"}}}]},
    "enabled": {"BOOL": true},
    "created_at": {"S": "'$(date -u +%Y-%m-%dT%H:%M:%SZ)'"},
    "updated_at": {"S": "'$(date -u +%Y-%m-%dT%H:%M:%SZ)'"},
    "description": {"S": "Canary test email routing - DO NOT DELETE"}
  }'
```

**Note**: Without this routing rule, hourly canary tests will fail. The rule is typically created automatically during Terraform deployment.

### Viewing Routing Rules

```bash
# Get specific routing rule
AWS_PROFILE=ses-mail aws dynamodb get-item \
  --table-name ses-mail-email-routing-test \
  --key '{"PK": {"S": "ROUTE#support@example.com"}, "SK": {"S": "RULE#v1"}}'

# Scan all routing rules
AWS_PROFILE=ses-mail aws dynamodb scan \
  --table-name ses-mail-email-routing-test \
  --filter-expression "entity_type = :et" \
  --expression-attribute-values '{":et": {"S": "ROUTE"}}'
```

### Updating Routing Rules

To update a rule, use `put-item` with the same PK and SK but different attribute values:

```bash
AWS_PROFILE=ses-mail aws dynamodb put-item \
  --table-name ses-mail-email-routing-test \
  --item '{
    "PK": {"S": "ROUTE#support@example.com"},
    "SK": {"S": "RULE#v1"},
    "entity_type": {"S": "ROUTE"},
    "recipient": {"S": "support@example.com"},
    "action": {"S": "forward-to-gmail"},
    "target": {"S": "new-email@gmail.com"},
    "enabled": {"BOOL": true},
    "created_at": {"S": "2025-01-18T10:00:00Z"},
    "updated_at": {"S": "'$(date -u +%Y-%m-%dT%H:%M:%SZ)'"},
    "description": {"S": "Updated Gmail target"}
  }'
```

### Disabling Routing Rules

To temporarily disable a rule without deleting it:

```bash
AWS_PROFILE=ses-mail aws dynamodb update-item \
  --table-name ses-mail-email-routing-test \
  --key '{"PK": {"S": "ROUTE#support@example.com"}, "SK": {"S": "RULE#v1"}}' \
  --update-expression "SET enabled = :val, updated_at = :ts" \
  --expression-attribute-values '{
    ":val": {"BOOL": false},
    ":ts": {"S": "'$(date -u +%Y-%m-%dT%H:%M:%SZ)'"}
  }'
```

### Deleting Routing Rules

```bash
AWS_PROFILE=ses-mail aws dynamodb delete-item \
  --table-name ses-mail-email-routing-test \
  --key '{"PK": {"S": "ROUTE#support@example.com"}, "SK": {"S": "RULE#v1"}}'
```

### Testing Routing Rules

After adding a routing rule, test it by sending an email to the configured address:

```bash
# Send test email via any email client to the address
# Or use AWS SES (from a verified sender):
AWS_PROFILE=ses-mail aws ses send-email \
  --from verified-sender@example.com \
  --destination "ToAddresses=support@example.com" \
  --message "Subject={Data='Test Routing'},Body={Text={Data='Testing email routing'}}"
```

Then check the logs to verify routing:

```bash
# Check router logs for routing decision
AWS_PROFILE=ses-mail aws logs tail /aws/lambda/ses-mail-router-enrichment-test --follow

# Check Gmail forwarder logs for delivery
AWS_PROFILE=ses-mail aws logs tail /aws/lambda/ses-mail-gmail-forwarder-test --follow
```

## Router Alarms

These alarms mean that an email may have reached nobody. They exist only where `monitoring_enabled` is `true`, so not in test by default. The router DLQ always exists.

| Alarm | Meaning | What to do |
| ----- | ------- | ---------- |
| `ses-mail-router-enrichment-failures-{env}` and `ses-mail-lambda-router-errors-{env}` | An attempt to route an email failed. Lambda retries twice, over about 3 minutes | Find the cause below. If the DLQ alarm does not follow, a retry worked |
| `ses-mail-router-enrichment-dlq-messages-{env}` | Every attempt failed. The email has not been delivered | Fix the cause, then [replay the DLQ](#replaying-the-router-dlq) within 14 days |
| `ses-mail-no-rule-matched-{env}` | An email matched no rule. It is in S3 only, for 90 days | Look for "No routing rule found" in the router logs. Add a rule, or a `store` rule if this is deliberate. The email itself is not in the DLQ |
| `ses-mail-router-async-events-dropped-{env}` | Lambda gave up on an event, after failures or 6 hours of throttling | Check that the router DLQ holds the event, and follow the row above. If the errors alarm did not fire, check Lambda throttling |
| `ses-mail-router-dead-letter-errors-{env}` | Lambda could not write to the DLQ, so the event is gone. The email is in S3 only, for 90 days | Check that the DLQ exists and that the router role has `sqs:SendMessage` on it. Then find the email in S3 by the time and message ID in the router logs |

**Finding the cause:** search the router logs for "Error enriching SNS record", "EventBridge entry error" or "Error publishing events to EventBridge". They give the SES message ID or the error, but no address. For a bad rule, the "Looking up routing rule for recipient" line just before it, in the same request, shows which address was being looked up. The logs contain addresses and subjects, so do not share them.

### Replaying the Router DLQ

Each message is the original SNS event. There is no source queue, so neither SQS redrive nor the DLQ redrive runbook works. Instead, invoke the router again with the message body.

The body holds the email's metadata: addresses, subject and headers. Do not print it. The commands below keep it in a private temporary directory and then remove it.

1. Check the cause. This shows only the error stored with each message, not the body:

   ```bash
   DLQ_URL=$(AWS_PROFILE=ses-mail aws sqs get-queue-url \
     --queue-name ses-mail-router-enrichment-dlq-test --query QueueUrl --output text)

   AWS_PROFILE=ses-mail aws sqs receive-message --queue-url "$DLQ_URL" \
     --max-number-of-messages 10 --visibility-timeout 0 \
     --message-attribute-names ErrorCode ErrorMessage RequestID \
     --query 'Messages[].MessageAttributes'
   ```

2. Fix the cause. Otherwise the message only fails again and returns to the DLQ.

3. Replay one message. Repeat until it prints "The queue has no messages available":

   ```bash
   (
     set -eu
     export AWS_PROFILE=ses-mail
     umask 077
     dir=$(mktemp -d)
     trap 'rm -rf "$dir"' EXIT

     aws sqs receive-message --queue-url "$DLQ_URL" --max-number-of-messages 1 \
       --visibility-timeout 300 --output json > "$dir/message.json"
     if [ ! -s "$dir/message.json" ]; then
       echo "The queue has no messages available"
       exit 0
     fi
     jq -ej '.Messages[0].Body' "$dir/message.json" > "$dir/event.json"

     # 202 means that Lambda has accepted the event
     status=$(aws lambda invoke --function-name ses-mail-router-enrichment-test \
       --invocation-type Event --payload "fileb://$dir/event.json" \
       --query StatusCode --output text /dev/null)
     [ "$status" = 202 ] || { echo "Not accepted; message kept"; exit 1; }

     aws sqs delete-message --queue-url "$DLQ_URL" \
       --receipt-handle "$(jq -r '.Messages[0].ReceiptHandle' "$dir/message.json")"
     echo "Replayed one message"
   )
   ```

4. Wait about 5 minutes, then check that the DLQ is still empty. If a replay fails, the event comes back as a new message.

A replay delivers an email twice only if the first attempt had already published it, for example if the response from EventBridge was lost. If the router logs show a timeout or a connection error after "Publishing event to EventBridge" for that message ID, search the handler logs for an "Action result" with the same ID first. If there is one, delete the message instead of replaying it.

## Gmail Delivery Alarms

These alarms mean that an email may not have reached Gmail. Like the router alarms, they exist only where `monitoring_enabled` is `true`. The queues always exist.

| Alarm | Meaning | What to do |
| ----- | ------- | ---------- |
| `ses-mail-gmail-forwarder-failures-{env}` and `ses-mail-lambda-gmail-forwarder-errors-{env}` | An attempt to deliver an email failed. It is tried up to 5 times, 6 minutes apart | [Find the email and the cause](#finding-an-email-that-failed). If the DLQ alarm does not follow within about 30 minutes, a retry worked |
| `ses-mail-gmail-forwarder-queue-age-{env}` | An email has waited over 15 minutes | As above. If there are no failures, check that the Lambda's event source mapping is enabled and that it is not throttled |
| `ses-mail-gmail-forwarder-dlq-messages-{env}` | Every attempt failed, or EventBridge could not reach the queue | Fix the cause, then [redrive the DLQ](#redriving-failed-gmail-emails) |
| `ses-mail-gmail-forwarder-dlq-expiry-{env}`, `ses-mail-gmail-forwarder-retry-dlq-expiry-{env}` or `ses-mail-router-enrichment-dlq-expiry-{env}` | A message has been in that DLQ for 7 days | Redrive it now: [Gmail](#redriving-failed-gmail-emails) or [router](#replaying-the-router-dlq). SQS deletes it 14 days after it was first sent, and time on an earlier queue counts, so there may be less than 7 days left |
| `ses-mail-gmail-forwarder-retry-queue-expiry-{env}` | An email has waited 7 days for a new token | [Refresh the token](#refreshing-oauth-tokens). If the token works, start the retry processor again |
| `ses-mail-stepfunction-retry-processor-failed-{env}` | The retry processor stopped with mail left behind | See [When the Retry Processor Fails](#when-the-retry-processor-fails) |
| `ses-mail-gmail-rule-failed-invocations-{env}` | EventBridge gave up putting an email on the Gmail forwarder queue | Check that the queue exists, and its policy and the EventBridge role. Then redrive the DLQ |
| `ses-mail-gmail-rule-dlq-failures-{env}` | EventBridge could not write to the DLQ either, so the event is gone. The email is in S3 only, for 90 days | Check the DLQ's policy. Then [list the emails that did not arrive](#finding-an-email-that-failed) |
| `ses-mail-ses-receipt-publish-failure-{env}` | SES could not write an email to S3, or could not notify SNS. It may retry, for up to 36 hours | Check the bucket policy, the SNS topic policy and any recent change to them. If the next alarm does not follow, a retry worked |
| `ses-mail-ses-receipt-publish-expired-{env}` | SES gave up on an email. It is either lost, or in S3 but never routed | Fix the cause as above. Then look for emails under "Never routed" in [the list](#finding-an-email-that-failed). If it is not there, only the sender can send it again |

### Finding an Email that Failed

List the emails that may not have reached Gmail, with the reason where the logs show it:

```bash
source .venv/bin/activate
python3 scripts/list_undelivered_mail.py --env prod --out-dir ~/undelivered-mail
```

The script is read-only. It prints counts only. The names, subjects and reasons are in the two files it writes, so keep those private.

It checks each email against the Gmail forwarder's logs for as far back as they go. The logs are kept for 120 days, as long as the emails. Raising the retention does not bring back older logs, so for a while the older emails can only be compared by the hour ("1 of these 3 did not reach Gmail").

| Note in the list | Meaning |
| ---------------- | ------- |
| Last attempt failed: ... | Gmail refused the email, or the error type given stopped it |
| Started but never finished | The attempt was cut off, usually by the 60-second timeout. Very rarely, Gmail did accept the email |
| Google rejected the sign-in token | It is waiting on the retry queue |
| No record of this email | It never reached the forwarder. Check the Gmail forwarder queue and DLQ |

For the full error, search the Gmail forwarder logs for the SES message ID from the list. The logs contain addresses and subjects, so do not share them.

### Redriving Failed Gmail Emails

Fix the cause first. Otherwise the emails only fail again. Emails over about 7.5 MB used to fail every time; once the [media upload](ARCHITECTURE.md#large-emails) is deployed, a redrive delivers them.

A redrive sends the emails to the Gmail forwarder queue. It works for the Gmail DLQ and the retry DLQ, needs write access to both queues, and does not show any email:

```bash
export AWS_PROFILE=ses-mail
queue_arn() {
  aws sqs get-queue-attributes --attribute-names QueueArn \
    --queue-url "$(aws sqs get-queue-url --queue-name "$1" --query QueueUrl --output text)" \
    --query Attributes.QueueArn --output text
}

# For the retry DLQ, use ses-mail-gmail-forwarder-retry-dlq-test as the source
aws sqs start-message-move-task \
  --source-arn "$(queue_arn ses-mail-gmail-forwarder-dlq-test)" \
  --destination-arn "$(queue_arn ses-mail-gmail-forwarder-test)" \
  > /dev/null && echo "Redrive started"
```

Always give the destination. Without it, SQS cannot move events that EventBridge wrote to the DLQ itself.

Wait a few minutes, then check that the DLQ is empty. An email that fails again returns after about 30 minutes. The email itself must still be in S3, where it is kept for 90 days.

Redriving an email that Gmail had already accepted delivers it twice. This is possible if its last attempt timed out, so search Gmail for it first.

### When the Retry Processor Fails

The execution's error says why. No mail is lost in any of these cases.

| Error | What to do |
| ----- | ---------- |
| `TokenStillExpired` | [Refresh the token](#refreshing-oauth-tokens), which starts the processor again |
| `MessagesNotDelivered` | [Find the cause](#finding-an-email-that-failed) and fix it. Wait 15 minutes for the messages to reappear, then start the processor again. After 3 failed attempts a message moves to the retry DLQ |
| `MessageNotDeleted` | Check the processor role's `sqs:DeleteMessage` permission. Wait 15 minutes, then start it again. One email may arrive twice |
| `MessageLimitReached` | There were more than 400 messages. Start it again |
| `QueueReadError` | Check that the queue exists and the role's permissions, then start it again |
| `States.DataLimitExceeded` | One message is too large for the processor. Wait until it reaches the retry DLQ after 3 runs, then [redrive it](#redriving-failed-gmail-emails), which does not use the processor |

See [Manual Retry Processing](RECOVERY.md#manual-retry-processing) for how to start it. Do not run two at once.

## Event Keeper Alarms

The [event keeper](ARCHITECTURE.md#event-keeper-lambda) stores a few fields of every email's event, so that the email can be sent to jmail again later. **These alarms do not mean that mail was lost or delayed.** They mean that an email may be missing from what is kept. They exist only where `monitoring_enabled` is `true`.

| Alarm | Meaning | What to do |
| ----- | ------- | ---------- |
| `ses-mail-event-keeper-dlq-messages-{env}` | An event could not be stored after 5 attempts, or EventBridge could not reach the queue | Find the cause in the Lambda's logs, `/aws/lambda/ses-mail-event-keeper-{env}`. Fix it, then redrive the DLQ as below |
| `ses-mail-event-keeper-dlq-expiry-{env}` | A message has been in the DLQ for 7 days | Redrive it now. SQS deletes it 14 days after it was first sent |
| `ses-mail-event-keeper-rule-failed-invocations-{env}` | EventBridge gave up putting an event on the queue | Check that the queue exists, and its policy and the EventBridge role. Then redrive the DLQ |
| `ses-mail-event-keeper-rule-dlq-failures-{env}` | EventBridge could not write to the DLQ either, so the event is gone | Check the DLQ's policy. That email cannot be sent to jmail again, but its delivery was not affected |

To redrive, use the `queue_arn` function from [Redriving Failed Gmail Emails](#redriving-failed-gmail-emails):

```bash
aws sqs start-message-move-task \
  --source-arn "$(queue_arn ses-mail-event-keeper-dlq-test)" \
  --destination-arn "$(queue_arn ses-mail-event-keeper-test)" \
  > /dev/null && echo "Redrive started"
```

Always give the destination, as for Gmail. A redrive is safe to repeat, as an event stored twice overwrites itself. Don't read the messages: they hold addresses and subjects.

### Checking that Events are Kept

This compares the number of raw emails and kept events for one UTC day, and shows no names:

```bash
export AWS_PROFILE=ses-mail
BUCKET="$(cd terraform/environments/test && terraform output -raw s3_bucket_name)"
DAY="$(date -u +%Y-%m-%d)"
aws s3api list-objects-v2 --bucket "$BUCKET" --prefix emails/ --output json \
  --query "length(Contents[?starts_with(to_string(LastModified), '$DAY')] || \`[]\`)"
aws s3api list-objects-v2 --bucket "$BUCKET" --prefix "jmail-events/$DAY/" --output json \
  --query 'length(Contents || `[]`)'
```

The two can differ by an email or two that arrived at midnight or a moment ago.

## jmail Delivery Alarms

These alarms mean that an email may not have reached jmail. **Delivery to Gmail is not affected.** They exist only where `jmail_deployment` is set and `monitoring_enabled` is `true`. The DLQ needs only `jmail_deployment`.

| Alarm | Meaning | What to do |
| ----- | ------- | ---------- |
| `ses-mail-jmail-dlq-messages-{env}` | EventBridge could not put an event on jmail-email's queue | Fix the cause, then [resend the events](#resending-events-to-jmail) |
| `ses-mail-jmail-dlq-expiry-{env}` | A message has been in the DLQ for 7 days | Resend it now. SQS deletes it 14 days after it was first sent |
| `ses-mail-jmail-rule-dlq-failures-{env}` | EventBridge could not write to the DLQ either, so jmail has lost the event | Check the DLQ's policy. The raw email is in S3 for 90 days, and the [event keeper](ARCHITECTURE.md#event-keeper-lambda) should have its fields, so [refill jmail](#refilling-jmail) with enough days to cover it |

EventBridge does not retry a permission refusal or a missing queue. It sends the event straight to the DLQ. It retries passing faults, such as throttling, for 24 hours first.

So if the alarm fires soon after an email arrives, check that jmail-email's queue still exists, and that its policy allows the rule `ses-mail-route-to-jmail-{env}`. If the queue has a new address, run `make apply` so that the rule uses it.

### Resending Events to jmail

1. Fix the cause. The script won't tell you if the queue's policy is still wrong: it sends with your own permissions, not the rule's. So check afterwards that new email doesn't add to the DLQ.

2. Run the script. It needs to read and delete on the DLQ, send to jmail-email's queue, and read its address from SSM:

   ```bash
   source .venv/bin/activate
   AWS_PROFILE=ses-mail python3 scripts/resend_to_jmail.py --env test
   ```

   If `jmail_deployment` is not the same as the environment, add `--jmail-deployment` with its value.

3. Check that the DLQ is empty. Both counts should be 0, though SQS can take a minute to catch up:

   ```bash
   DLQ_URL=$(AWS_PROFILE=ses-mail aws sqs get-queue-url \
     --queue-name ses-mail-jmail-dlq-test --query QueueUrl --output text)
   AWS_PROFILE=ses-mail aws sqs get-queue-attributes --queue-url "$DLQ_URL" \
     --attribute-names ApproximateNumberOfMessages ApproximateNumberOfMessagesNotVisible \
     --query Attributes
   ```

The script sends only the fields meant for jmail, straight to jmail's queue, and deletes each event once it is sent. It prints counts only. It stops at the first event that it isn't allowed to send. If it exits with an error, some events may still be on the DLQ:

- Events it received but kept are hidden for 5 minutes. Wait that long before you run it again, or it may find nothing.
- An "unreadable" event does not have exactly the fields that the router sends. It stays on the DLQ until you deal with it or it expires.

Resending an event twice is harmless, as jmail recognises a repeat. Don't read the messages: they hold recipient addresses.

### Refilling jmail

`scripts/refill_jmail.py` sends jmail the events of the last 1 to 90 days again, from what the [event keeper](ARCHITECTURE.md#event-keeper-lambda) stored. Use it if jmail lost email, or for email that arrived before its address had a `deliver-to-jmail` rule. **It does not touch Gmail**: it sends straight to jmail's queue.

> **Don't use `--send` yet.** jmail can't store email until a later change to jmail-email. Counting is safe at any time.

1. Count first. This sends nothing:

   ```bash
   source .venv/bin/activate
   AWS_PROFILE=ses-mail python3 scripts/refill_jmail.py --env test --days 30
   ```

2. If the counts look right, send:

   ```bash
   AWS_PROFILE=ses-mail python3 scripts/refill_jmail.py --env test --days 30 --send
   ```

It uses the router's own code with **today's** routing rules, so an email goes to jmail if its rule asks for that now, whatever the rule said when the email arrived.

| Count | Meaning |
| ----- | ------- |
| Emails in the last N days | Every event found, including any that couldn't be read. The lines below add up to this, unless the script stopped early |
| Would be sent to jmail, or Sent to jmail | Emails with at least one recipient whose rule has `deliver-to-jmail`. Only those recipients are sent |
| Left out, spam, virus, DMARC policy, or SPF or DKIM failed | The router doesn't send these to jmail either |
| Left out, canary email | Test emails from the [canary](#canary-monitoring) |
| Left out, no recipient for jmail | No recipient's rule has `deliver-to-jmail` now |
| Undecided, broken routing rule | A recipient's rule has a mistake in it. Nothing was sent for that email, not even to its other recipients. Fix the rule, then run the script again |
| Unreadable event | The stored event is damaged, has another version, or was deleted during the run |
| Not sent, SQS kept failing | SQS failed the message several times. Run the script again |

It exits with 1 if any of the last three isn't 0, or if it stopped early. It stops at the first AWS error, such as a missing permission. Running it again is always safe, as jmail recognises a repeat.

**Permissions**: `events:ListTargetsByRule` on the rule `ses-mail-route-to-jmail-{env}`, `sqs:GetQueueUrl` on jmail-email's queue, `s3:ListBucket` and `s3:GetObject` on the email bucket, and `dynamodb:GetItem` on the routing table. Sending also needs `sqs:SendMessage` on the queue.

**Before a large refill:**

- New email waits in jmail's queue behind the refill, and jmail-email's alarm for messages that wait 15 minutes (`jmail-email-{env}-received-waiting`) may go off. Both pass when the queue is empty.
- The raw emails are also deleted after 90 days, so jmail may not find the oldest ones.

## Raw Email Endpoint

jmail asks the [raw email endpoint](ARCHITECTURE.md#raw-email-endpoint) for a link to each email. It exists only where `jmail_deployment` is set.

**No person can use this endpoint, and no other role can.** It lets in only jmail-email's role `jmail-email-{jmail_deployment}-receive`. Your own login gets a 403, even as an administrator, so that is not a sign of a fault.

It has no alarm. If jmail reports that it can't fetch emails, look at the Lambda's log. It holds message IDs and outcomes, but no links or addresses:

```bash
AWS_PROFILE=ses-mail aws logs tail /aws/lambda/ses-mail-raw-email-link-test --since 1h
```

| `outcome` | Answer | Meaning | What to do |
| --------- | ------ | ------- | ---------- |
| `linked` | 200 | jmail got its link | Nothing |
| `forbidden` | 403 | Another role asked. `callerRole` names it, or is `null` if the caller wasn't using a role | If jmail itself is refused, compare the name with the Lambda's `ALLOWED_ROLE_NAME`. They differ if jmail-email's function was renamed, or if `jmail_deployment` is wrong |
| `invalidId` | 400 | The message ID was malformed. The log leaves it out | Look for the fault in jmail-email |
| `notFound` | 404 | There is no such raw email. They are kept for 90 days | Check the age of the event that jmail was handling |
| `unavailable` | 503 | S3 failed, or refused the Lambda. The log line has the error | For `AccessDenied`, check the Lambda's role. jmail asks again by itself |

If a request isn't in that log, API Gateway refused it first. The access log shows it, with the caller's ARN if there was one:

```bash
AWS_PROFILE=ses-mail aws logs tail /aws/apigateway/ses-mail-raw-email-test --since 1h
```

A 403 there with nothing in the Lambda's log means that the request wasn't signed, or that the role has no permission to call the API. jmail-email's deployment gives its role that permission.

## OAuth Token Management

### Token Overview

The system uses Google OAuth for Gmail API access with two types of credentials:

1. **OAuth Client Credentials** (from Google Cloud Console)
   - Stored in SSM: `/ses-mail/{env}/gmail-forwarder/oauth/client-credentials`
   - Never expires unless revoked
   - Used to generate access tokens

2. **OAuth Refresh Token** (generated by OAuth flow)
   - Stored in SSM: `/ses-mail/{env}/gmail-forwarder/oauth/refresh-token`
   - Expires after 7 days in Google OAuth testing mode
   - Used by Lambda to generate short-lived access tokens

### Refreshing OAuth Tokens

When your refresh token expires (7 days in testing mode), run the refresh script:

```bash
# For test environment
AWS_PROFILE=ses-mail python3 scripts/refresh_oauth_token.py --env test

# For production environment
AWS_PROFILE=ses-mail python3 scripts/refresh_oauth_token.py --env prod
```

**What the script does:**

1. Retrieves OAuth client credentials from SSM
2. Opens browser to Google consent screen
3. Runs local web server on port 8080 for OAuth callback
4. Exchanges authorization code for new refresh token
5. Stores new token in SSM with its creation time
6. Automatically triggers Step Function to process queued messages

**Interactive flow:**

- Browser opens automatically to Google OAuth consent screen
- Review permissions and click "Allow"
- Return to terminal after authorization
- Script confirms successful token refresh

### Detecting a Rejected Token

Google does not report when a refresh token will expire, so there is no advance warning. When Google rejects the token:

- Gmail forwarding queues the affected mail for retry, so nothing is lost
- `ses-mail-gmail-forwarder-retry-queue-depth-{env}` alarms on the first queued message
- The hourly canary fails, which triggers the canary alarms

Run the refresh script above to get a new token and process the queued mail. In environments with `monitoring_enabled = false` there are no alarms, so check the retry queue or canary executions instead.

### Troubleshooting OAuth Issues

#### Error: "OAuth client credentials not yet configured"

Upload `client_secret.json` to SSM:

```bash
AWS_PROFILE=ses-mail aws ssm put-parameter \
  --name "/ses-mail/test/gmail-forwarder/oauth/client-credentials" \
  --value "$(cat client_secret.json)" \
  --type SecureString \
  --overwrite
```

#### Error: "Port 8080 is already in use"

Check and free port 8080:

```bash
# Check what's using port 8080
lsof -i :8080

# Kill the process or use a different port
```

#### Error: "OAuth flow succeeded but did not return a refresh token"

This happens if you've already authorized the app. To fix:

1. Visit <https://myaccount.google.com/permissions>
2. Find "ses-mail" application
3. Click "Remove access"
4. Re-run the refresh script

#### Error: "OAuth redirect URI mismatch"

Add `http://localhost:8080/callback` to redirect URIs in Google Cloud Console:

1. Go to: **Google Cloud Console** → **APIs & Services** → **Credentials**
2. Click on your OAuth client ID
3. Add `http://localhost:8080/callback` to "Authorized redirect URIs"
4. Save and retry

### Production OAuth Mode

To eliminate the 7-day token expiration:

1. **Publish OAuth App**: Submit your app for Google verification
2. **Move to Production**: Change app status from "Testing" to "Production"
3. **Benefit**: Refresh tokens don't expire unless explicitly revoked

Note: Google's review process can take several weeks.

## SMTP Credential Management

### Overview

The system provides automated SMTP credential management for applications that need to send email directly via AWS SES SMTP endpoint.

**Features:**

- Automated IAM user creation via DynamoDB Streams
- KMS-encrypted credential storage
- Per-user email sending restrictions
- Automatic IAM cleanup on deletion

### Getting SMTP Endpoint Configuration

```bash
# For test environment
AWS_PROFILE=ses-mail make outputs ENV=test | grep smtp_endpoint

# Or directly from Terraform
cd terraform/environments/test
terraform output smtp_endpoint
terraform output smtp_port
```

**Example output:**

```text
smtp_endpoint = "email-smtp.ap-southeast-2.amazonaws.com"
smtp_port = 587  # or 465 for TLS, 25 for plaintext
```

### Creating SMTP Credentials

SMTP credentials are created automatically when you insert a record into DynamoDB:

```bash
AWS_PROFILE=ses-mail aws dynamodb put-item \
  --table-name ses-mail-email-routing-test \
  --item '{
    "PK": {"S": "SMTP_USER#app-sender"},
    "SK": {"S": "CREDENTIALS#v1"},
    "entity_type": {"S": "SMTP_CREDENTIALS"},
    "username": {"S": "app-sender"},
    "allowed_senders": {"L": [
      {"S": "app@example.com"},
      {"S": "notifications@example.com"}
    ]},
    "status": {"S": "pending"},
    "created_at": {"S": "'$(date -u +%Y-%m-%dT%H:%M:%SZ)'"},
    "description": {"S": "SMTP credentials for application"}
  }'
```

**What happens:**

1. DynamoDB Streams triggers credential manager Lambda
2. Lambda creates IAM user: `ses-smtp-user-app-sender-{timestamp}`
3. Lambda generates IAM access keys
4. Lambda converts secret key to SES SMTP password (AWS Version 4 algorithm)
5. Lambda encrypts credentials with KMS key
6. Lambda stores encrypted credentials in DynamoDB with `status="active"`

**Processing time:** Usually completes within 1-2 seconds.

### Retrieving SMTP Credentials

```bash
# Get SMTP credential record
AWS_PROFILE=ses-mail aws dynamodb get-item \
  --table-name ses-mail-email-routing-test \
  --key '{"PK": {"S": "SMTP_USER#app-sender"}, "SK": {"S": "CREDENTIALS#v1"}}' \
  --query 'Item.{Username:username.S,Status:status.S,IAMUser:iam_user_arn.S,EncryptedPassword:encrypted_credentials.S}'
```

**Response includes:**

- `username`: SMTP username (same as IAM access key ID)
- `status`: `active`, `pending`, or `disabled`
- `iam_user_arn`: ARN of the created IAM user
- `encrypted_credentials`: KMS-encrypted blob containing access key ID and SMTP password

### Decrypting SMTP Credentials

To use the credentials, decrypt them with KMS:

```bash
# Step 1: Get encrypted credentials from DynamoDB
ENCRYPTED=$(AWS_PROFILE=ses-mail aws dynamodb get-item \
  --table-name ses-mail-email-routing-test \
  --key '{"PK": {"S": "SMTP_USER#app-sender"}, "SK": {"S": "CREDENTIALS#v1"}}' \
  --query 'Item.encrypted_credentials.S' \
  --output text)

# Step 2: Decrypt using KMS
AWS_PROFILE=ses-mail aws kms decrypt \
  --ciphertext-blob fileb://<(echo "$ENCRYPTED" | base64 -d) \
  --query 'Plaintext' \
  --output text | base64 -d
```

**Output:**

```json
{
  "access_key_id": "AKIAEXAMPLE123",
  "smtp_password": "BMEXAMPLEVkJvhJP..."
}
```

### Configuring Email Clients

Use the decrypted credentials to configure SMTP:

**Settings:**

- **SMTP Server**: (from `terraform output smtp_endpoint`)
- **Port**: 587 (STARTTLS) or 465 (TLS)
- **Username**: `access_key_id` from decrypted credentials
- **Password**: `smtp_password` from decrypted credentials
- **Authentication**: LOGIN or PLAIN
- **Encryption**: STARTTLS (port 587) or TLS (port 465)

**Example (Python):**

```python
import smtplib
from email.mime.text import MIMEText

msg = MIMEText("Hello from SES SMTP!")
msg['Subject'] = "Test Email"
msg['From'] = "app@example.com"
msg['To'] = "recipient@example.com"

smtp = smtplib.SMTP("email-smtp.ap-southeast-2.amazonaws.com", 587)
smtp.starttls()
smtp.login("AKIAEXAMPLE123", "BMEXAMPLEVkJvhJP...")
smtp.send_message(msg)
smtp.quit()
```

### Monitoring SMTP Credential Usage

```bash
# Check CloudWatch metrics for credential operations
AWS_PROFILE=ses-mail aws cloudwatch get-metric-statistics \
  --namespace "SESMail/test" \
  --metric-name SMTPCredentialCreated \
  --start-time $(date -u -v-1d +%Y-%m-%dT%H:%M:%S) \
  --end-time $(date -u +%Y-%m-%dT%H:%M:%S) \
  --period 3600 \
  --statistics Sum

# View credential manager Lambda logs
AWS_PROFILE=ses-mail aws logs tail /aws/lambda/ses-mail-credential-manager-test --follow
```

### Disabling SMTP Credentials

To temporarily disable credentials without deleting:

```bash
AWS_PROFILE=ses-mail aws dynamodb update-item \
  --table-name ses-mail-email-routing-test \
  --key '{"PK": {"S": "SMTP_USER#app-sender"}, "SK": {"S": "CREDENTIALS#v1"}}' \
  --update-expression "SET status = :status, updated_at = :ts" \
  --expression-attribute-values '{
    ":status": {"S": "disabled"},
    ":ts": {"S": "'$(date -u +%Y-%m-%dT%H:%M:%SZ)'"}
  }'
```

Note: This updates the status in DynamoDB but doesn't deactivate IAM access keys. To fully disable access, delete the credentials.

### Deleting SMTP Credentials

When you delete an SMTP credential record, the system automatically cleans up all IAM resources:

```bash
AWS_PROFILE=ses-mail aws dynamodb delete-item \
  --table-name ses-mail-email-routing-test \
  --key '{"PK": {"S": "SMTP_USER#app-sender"}, "SK": {"S": "CREDENTIALS#v1"}}'
```

**Automatic cleanup:**

1. DynamoDB Streams detects REMOVE event
2. Credential manager Lambda triggers
3. Lambda deletes all IAM access keys for the user
4. Lambda deletes all inline IAM policies
5. Lambda deletes the IAM user
6. CloudWatch metrics track deletion success

**Processing time:** Usually completes within 1-2 seconds.

### DNS SPF Record Configuration

Add SPF record to authorize AWS SES to send emails for your domain:

```bash
# Get SPF record recommendation from Terraform
cd terraform/environments/test
terraform output spf_record
```

**Example output:**

```text
"v=spf1 include:amazonses.com ~all"
```

**Add to DNS:**

- **Name**: `YOUR_DOMAIN` (or blank/@ if zone is YOUR_DOMAIN)
- **Type**: TXT
- **Value**: `v=spf1 include:amazonses.com ~all`

**SPF policies:**

- `~all` - Softfail (recommended for testing)
- `-all` - Fail/reject (recommended for production after confirming SPF works)

## Inbound Spam/Virus Monitoring

The system automatically detects security issues with incoming emails:

**Silent Drops** (stored in S3 with `action=silent-drop` tag, auto-deleted after 90 days):

- Spam detected by SES
- Virus-infected emails
- DMARC policy=reject failures

**Bounced** (notification sent to sender):

- DKIM failures (standalone, without spam/virus/DMARC-reject)
- SPF failures (standalone, without spam/virus/DMARC-reject)
- Policy violations (no routing rule configured)

### Security Verdict Metrics

**CloudWatch Metrics** (namespace: `SESMail/{environment}`):

- `SpamDetected` - Count of spam emails (silent dropped)
- `VirusDetected` - Count of virus emails (silent dropped)
- `DmarcRejectDetected` - Count of DMARC policy=reject emails (silent dropped)
- `AuthFailDetected` - Count of DKIM/SPF failures (bounced to notify sender)

**View spam metrics:**

```bash
# Get spam count for last 24 hours
AWS_PROFILE=ses-mail aws cloudwatch get-metric-statistics \
  --namespace "SESMail/test" \
  --metric-name SpamDetected \
  --start-time $(date -u -v-24H +%Y-%m-%dT%H:%M:%S) \
  --end-time $(date -u +%Y-%m-%dT%H:%M:%S) \
  --period 3600 \
  --statistics Sum

# Get virus count
AWS_PROFILE=ses-mail aws cloudwatch get-metric-statistics \
  --namespace "SESMail/test" \
  --metric-name VirusDetected \
  --start-time $(date -u -v-24H +%Y-%m-%dT%H:%M:%S) \
  --end-time $(date -u +%Y-%m-%dT%H:%M:%S) \
  --period 3600 \
  --statistics Sum
```

### Query Silent Dropped Emails in S3

**List silent dropped emails:**

```bash
# Get S3 bucket name
BUCKET=$(AWS_PROFILE=ses-mail aws s3 ls | grep ses-mail-storage | awk '{print $3}')

# List objects tagged as silent-drop
AWS_PROFILE=ses-mail aws s3api list-objects-v2 \
  --bucket "$BUCKET" \
  --prefix emails/ \
  --query "Contents[?Size>0].Key" \
  --output text | while read key; do
    TAGS=$(AWS_PROFILE=ses-mail aws s3api get-object-tagging --bucket "$BUCKET" --key "$key" --output json 2>/dev/null)
    if echo "$TAGS" | grep -q '"Key":"action","Value":"silent-drop"'; then
      echo "$key"
    fi
  done
```

### Dashboard Widget

The CloudWatch dashboard includes an "Inbound Security Verdict Detection" widget showing:

- Spam (dropped) - orange line
- Virus (dropped) - red line
- DMARC Reject (dropped) - pink line
- DKIM/SPF Fail (bounced) - purple line

### Why Not Bounce Spam?

The system uses **smart bounce logic** to prevent **backscatter spam**:

**Silent Drops** (spam/virus/DMARC-reject):

- Spammers forge sender addresses (bouncing would spam innocent victims)
- Industry best practice (RFC 5321 Section 3.7): silently drop spam
- DMARC policy=reject indicates sender wants failed emails dropped

**Bounces** (DKIM/SPF standalone failures):

- Legitimate senders with misconfigured servers
- Bounce notification helps them fix the issue
- Only bounced when spam/virus/DMARC-reject verdicts are NOT present

## Outbound Email Monitoring

The system automatically tracks all outbound emails sent via SES SMTP using a Configuration Set associated with your domains. Metrics are published to CloudWatch for monitoring delivery success, bounces, and complaints.

### Configuration Set

All emails sent from verified domains automatically use the Configuration Set:

- **Configuration Set Name**: `ses-mail-outbound-{environment}`
- **Association**: Automatically configured at domain level (no SMTP client changes needed)
- **Events Tracked**: Send, Delivery, Bounce, Reject, Complaint

**Verify Configuration Set is associated:**

```bash
AWS_PROFILE=ses-mail aws sesv2 get-email-identity \
  --email-identity YOUR_DOMAIN \
  --region ap-southeast-2 \
  --query 'ConfigurationSetName'
```

### CloudWatch Metrics

Outbound email metrics are published to the `SESMail/{environment}` namespace:

| Metric | Description |
| ------ | ----------- |
| `OutboundSend` | Total emails sent |
| `OutboundDelivery` | Successfully delivered emails |
| `OutboundBounce` | Total bounces (hard + soft) |
| `OutboundBounceHard` | Permanent bounces (bad address) |
| `OutboundBounceSoft` | Temporary bounces (mailbox full, server down) |
| `OutboundComplaint` | Spam complaints |
| `OutboundReject` | Rejected by SES (invalid sender, etc.) |

**View metrics:**

```bash
# Check send volume (last hour)
AWS_PROFILE=ses-mail aws cloudwatch get-metric-statistics \
  --namespace "SESMail/test" \
  --metric-name OutboundSend \
  --start-time $(date -u -v-1H +%Y-%m-%dT%H:%M:%S) \
  --end-time $(date -u +%Y-%m-%dT%H:%M:%S) \
  --period 3600 \
  --statistics Sum \
  --region ap-southeast-2
```

### Dashboard Widgets

The CloudWatch dashboard includes 4 outbound email widgets:

1. **Outbound Email Volume** - Line graph showing sends, deliveries, bounces, complaints, rejects
2. **Outbound Delivery & Error Rates** - Percentage rates with warning/critical annotations
3. **Outbound Bounce Types** - Hard vs soft bounces (stacked area)
4. **AWS SES Reputation Metrics** - Native SES bounce/complaint rates from Configuration Set

**Access dashboard:**

```bash
# Get dashboard URL
AWS_PROFILE=ses-mail make outputs ENV=test | grep cloudwatch_dashboard_url
```

### Reputation Alarms

Two alarms monitor sender reputation:

**High Bounce Rate Alarm:**

- **Threshold**: 5% (industry standard warning level)
- **Evaluation**: 1 period of 5 minutes, using the SES reputation metric
- **Action**: SNS notification to alarm topic
- **Impact**: Sustained >10% bounce rate can result in SES sending suspension

**High Complaint Rate Alarm:**

- **Threshold**: 0.1% (AWS SES account health threshold)
- **Evaluation**: 1 period of 5 minutes, using the SES reputation metric
- **Action**: SNS notification to alarm topic
- **Severity**: CRITICAL - AWS may suspend account above 0.1%

**Check alarm status:**

```bash
AWS_PROFILE=ses-mail aws cloudwatch describe-alarms \
  --region ap-southeast-2 \
  --alarm-names \
    ses-mail-reputation-bounce-rate-test \
    ses-mail-reputation-complaint-rate-test
```

### Testing Outbound Metrics

Use the AWS SES Mailbox Simulator to test metrics without affecting sender reputation:

```bash
# Test successful delivery
AWS_PROFILE=ses-mail aws ses send-email \
  --from sender@YOUR_DOMAIN \
  --destination ToAddresses=success@simulator.amazonses.com \
  --message Subject={Data="Test"},Body={Text={Data="Metrics test"}} \
  --region ap-southeast-2

# Test hard bounce (bad address)
AWS_PROFILE=ses-mail aws ses send-email \
  --from sender@YOUR_DOMAIN \
  --destination ToAddresses=bounce@simulator.amazonses.com \
  --message Subject={Data="Bounce Test"},Body={Text={Data="Test"}} \
  --region ap-southeast-2

# Test spam complaint
AWS_PROFILE=ses-mail aws ses send-email \
  --from sender@YOUR_DOMAIN \
  --destination ToAddresses=complaint@simulator.amazonses.com \
  --message Subject={Data="Complaint Test"},Body={Text={Data="Test"}} \
  --region ap-southeast-2
```

**Verify metrics are published (wait 60 seconds after sending):**

```bash
# Check Lambda logs
AWS_PROFILE=ses-mail aws logs tail /aws/lambda/ses-mail-outbound-metrics-test \
  --region ap-southeast-2 \
  --since 5m \
  --follow

# Check CloudWatch metric
AWS_PROFILE=ses-mail aws cloudwatch get-metric-statistics \
  --namespace "SESMail/test" \
  --metric-name OutboundSend \
  --start-time $(date -u -v-10M +%Y-%m-%dT%H:%M:%S) \
  --end-time $(date -u +%Y-%m-%dT%H:%M:%S) \
  --period 300 \
  --statistics Sum \
  --region ap-southeast-2
```

### Troubleshooting Outbound Metrics

#### Issue: Metrics not appearing after sending email

1. **Verify Configuration Set association:**

   ```bash
   AWS_PROFILE=ses-mail aws sesv2 get-email-identity \
     --email-identity YOUR_DOMAIN \
     --region ap-southeast-2
   ```

   Should show `"ConfigurationSetName": "ses-mail-outbound-test"`

2. **Check SNS topic subscriptions:**

   ```bash
   AWS_PROFILE=ses-mail aws sns list-subscriptions \
     --region ap-southeast-2 \
     --query 'Subscriptions[?contains(TopicArn, `outbound`)]'
   ```

   All 4 topics should be subscribed to Lambda function

3. **Check Lambda logs for errors:**

   ```bash
   AWS_PROFILE=ses-mail aws logs tail /aws/lambda/ses-mail-outbound-metrics-test \
     --region ap-southeast-2 \
     --since 1h
   ```

4. **Verify SES event destinations:**

   ```bash
   AWS_PROFILE=ses-mail aws ses describe-configuration-set \
     --configuration-set-name ses-mail-outbound-test \
     --region ap-southeast-2
   ```

#### Issue: Alarm triggering frequently

High bounce/complaint rates indicate deliverability problems:

- **Review bounce types**: Check `OutboundBounceHard` vs `OutboundBounceSoft` to determine if addresses are invalid (hard) or servers are temporarily unavailable (soft)
- **Check recipient addresses**: Hard bounces usually mean the email address is invalid or doesn't exist - verify addresses before sending
- **Review email content**: Complaints may indicate your messages are being flagged as spam by recipient mail servers
- **Verify SPF/DKIM/DMARC**: Misconfigured email authentication can cause bounces

## Canary Monitoring

The system automatically validates email pipeline health hourly by sending test emails through the complete pipeline (SES → Router → Gmail). This proactive monitoring detects issues before users report them.

### How It Works

**Hourly Canary Cycle:**

1. **T+0s**: EventBridge triggers canary sender Lambda
2. **T+1s**: Lambda validates DNS records (MX, SPF, DMARC, MTA-STS)
3. **T+2s**: Lambda sends test email via SES SendRawEmail to `ses-canary-{env}@domain.com`
4. **T+3s**: Lambda writes tracking record to DynamoDB (status='sent')
5. **T+0-10s**: Email flows through pipeline: SES → S3 → SNS → SQS → Router → EventBridge → Gmail Forwarder
6. **T+10s**: Gmail forwarder detects X-Canary-ID header, updates tracking to status='completed'
7. **T+60s**: EventBridge triggers canary monitor Step Function
8. **T+90s**: Step Function queries DynamoDB, finds status='completed', publishes CanarySuccess metric
9. **T+95s**: CloudWatch dashboard updates, alarms remain in OK state

**What Gets Tested:**

- DNS configuration (MX, SPF, DMARC, MTA-STS records)
- SES sending capability (outbound SMTP path with DKIM signing)
- SES receiving rules (inbound MX routing)
- S3 email storage
- SNS notification delivery
- Router Lambda DynamoDB lookups
- EventBridge routing rules
- Gmail API authentication and message import
- End-to-end latency measurement

### Viewing Canary Metrics

**Access Dashboard:**

```bash
# Get dashboard URL
AWS_PROFILE=ses-mail make outputs ENV=test | grep cloudwatch_dashboard_url

# Or open directly
open "https://console.aws.amazon.com/cloudwatch/home?region=ap-southeast-2#dashboards:name=ses-mail-dashboard-test"
```

**Dashboard Widgets** (Section 9: Canary Monitoring):

1. **Test Results**: Success count (green), Failure count (red), Monitor Errors (orange)
2. **Processing Time**: Average, Maximum, Minimum, p99 latency in seconds
3. **Step Function Executions**: Succeeded, Failed, Timed Out, Throttled, Duration
4. **Success Rate**: Percentage calculation (successes / total tests × 100)

**Check Recent Canary Results:**

```bash
# Get success count (last 24 hours)
AWS_PROFILE=ses-mail aws cloudwatch get-metric-statistics \
  --namespace "SESMail/test" \
  --metric-name CanarySuccess \
  --start-time $(date -u -v-24H +%Y-%m-%dT%H:%M:%S) \
  --end-time $(date -u +%Y-%m-%dT%H:%M:%S) \
  --period 3600 \
  --statistics Sum \
  --region ap-southeast-2

# Get failure count
AWS_PROFILE=ses-mail aws cloudwatch get-metric-statistics \
  --namespace "SESMail/test" \
  --metric-name CanaryFailure \
  --start-time $(date -u -v-24H +%Y-%m-%dT%H:%M:%S) \
  --end-time $(date -u +%Y-%m-%dT%H:%M:%S) \
  --period 3600 \
  --statistics Sum \
  --region ap-southeast-2

# Get average processing time
AWS_PROFILE=ses-mail aws cloudwatch get-metric-statistics \
  --namespace "SESMail/test" \
  --metric-name CanaryProcessingTime \
  --start-time $(date -u -v-24H +%Y-%m-%dT%H:%M:%S) \
  --end-time $(date -u +%Y-%m-%dT%H:%M:%S) \
  --period 3600 \
  --statistics Average,Maximum \
  --region ap-southeast-2
```

### Troubleshooting Canary Failures

#### Step 1: Check Alarm State

```bash
# List all canary alarms
AWS_PROFILE=ses-mail aws cloudwatch describe-alarms \
  --region ap-southeast-2 \
  --alarm-name-prefix "ses-mail-canary" \
  --query 'MetricAlarms[*].[AlarmName,StateValue,StateReason]' \
  --output table
```

**Alarm Types:**

- `canary-failure-detected`: Canary test failed (email not delivered or error occurred)
- `canary-monitor-errors`: Monitoring system issue (DynamoDB query failed, record missing, status still 'sent' after 90s)
- `canary-monitor-stepfunction-failed`: Step Function execution failed

#### Step 2: Review Recent Step Function Executions

```bash
# List recent executions
AWS_PROFILE=ses-mail aws stepfunctions list-executions \
  --state-machine-arn $(AWS_PROFILE=ses-mail aws stepfunctions list-state-machines \
    --query 'stateMachines[?contains(name, `canary-monitor-test`)].stateMachineArn' \
    --output text) \
  --max-results 10 \
  --region ap-southeast-2

# Get specific execution details
AWS_PROFILE=ses-mail aws stepfunctions describe-execution \
  --execution-arn <execution-arn> \
  --region ap-southeast-2

# View execution history (detailed state transitions)
AWS_PROFILE=ses-mail aws stepfunctions get-execution-history \
  --execution-arn <execution-arn> \
  --region ap-southeast-2
```

**Look for:**

- Failed state: Which state failed? (InvokeCanarySender, QueryCompletionRecord, CheckStatus)
- Status value: What was the DynamoDB status? (sent, completed, failed, missing)
- Error message: What error was returned?

#### Step 3: Check Lambda Logs

**Canary Sender Logs:**

```bash
# Tail sender logs
AWS_PROFILE=ses-mail aws logs tail /aws/lambda/ses-mail-canary-sender-test \
  --region ap-southeast-2 \
  --follow

# Search for errors
AWS_PROFILE=ses-mail aws logs filter-log-events \
  --log-group-name /aws/lambda/ses-mail-canary-sender-test \
  --filter-pattern "ERROR" \
  --start-time $(date -u -v-1H +%s)000 \
  --region ap-southeast-2
```

**Gmail Forwarder Logs** (for canary completion):

```bash
# Search for canary-related logs
AWS_PROFILE=ses-mail aws logs filter-log-events \
  --log-group-name /aws/lambda/ses-mail-gmail-forwarder-test \
  --filter-pattern "X-Canary-ID" \
  --start-time $(date -u -v-1H +%s)000 \
  --region ap-southeast-2
```

#### Step 4: Query DynamoDB Tracking Record

```bash
# List recent canary records (requires scan - slow)
AWS_PROFILE=ses-mail aws dynamodb scan \
  --table-name ses-mail-email-routing-test \
  --filter-expression "begins_with(PK, :pk_prefix)" \
  --expression-attribute-values '{":pk_prefix": {"S": "CANARY#"}}' \
  --region ap-southeast-2

# Get specific canary record (from Step Function input)
AWS_PROFILE=ses-mail aws dynamodb get-item \
  --table-name ses-mail-email-routing-test \
  --key '{"PK": {"S": "CANARY#canary-2026-01-08T14:00:00Z"}, "SK": {"S": "TRACKING#v1"}}' \
  --region ap-southeast-2
```

**Check:**

- Does record exist? (If not, sender failed to write tracking record)
- What's the status? (sent = incomplete, completed = success, failed = error in pipeline)
- What's the sent_at timestamp? (How long ago was it sent?)
- If failed: What's the error_message?

#### Step 5: Review X-Ray Traces

```bash
# Get trace IDs for recent canary sends
AWS_PROFILE=ses-mail aws xray get-trace-summaries \
  --start-time $(date -u -v-1H +%s) \
  --end-time $(date -u +%s) \
  --filter-expression 'annotation.canary_id CONTAINS "canary-"' \
  --region ap-southeast-2

# Get specific trace details
AWS_PROFILE=ses-mail aws xray batch-get-traces \
  --trace-ids <trace-id> \
  --region ap-southeast-2
```

### Common Canary Failure Scenarios

#### Scenario 1: DNS Validation Failure

**Symptoms:**

- CanaryMonitorErrors metric spike
- Sender logs show: "DNS validation failed"
- Step Function fails at InvokeCanarySender state

**Causes:**

- MX record missing or misconfigured
- SPF record syntax error or missing
- DMARC record missing at `_dmarc.domain.com`
- DNS propagation delay after recent changes

**Resolution:**

```bash
# Validate DNS records manually
dig MX YOUR_DOMAIN
dig TXT YOUR_DOMAIN  # Check for SPF
dig TXT _dmarc.YOUR_DOMAIN  # Check for DMARC
dig TXT _mta-sts.YOUR_DOMAIN  # Check for MTA-STS (optional)

# Compare with Terraform outputs
AWS_PROFILE=ses-mail make outputs ENV=test | grep -E "mx_record|spf_record|dmarc_record"
```

**Fix:** Update DNS records in Route53 or DNS provider, wait for propagation (5-30 minutes)

#### Scenario 2: Canary Email Not Forwarded to Gmail

**Symptoms:**

- CanaryFailure or CanaryMonitorErrors metric increase
- DynamoDB record stuck at status='sent' after 90 seconds
- Gmail forwarder logs don't show canary processing

**Causes:**

- Routing rule for `ses-canary-{env}@domain.com` missing or disabled
- Gmail forwarder Lambda erroring (OAuth token expired, Gmail API quota)
- SES receipt rule not active

**Resolution:**

```bash
# Check routing rule exists
AWS_PROFILE=ses-mail aws dynamodb get-item \
  --table-name ses-mail-email-routing-test \
  --key '{"PK": {"S": "ROUTE#ses-canary-test@YOUR_DOMAIN"}, "SK": {"S": "RULE#v1"}}' \
  --region ap-southeast-2

# Check if enabled
# If missing, add routing rule:
AWS_PROFILE=ses-mail aws dynamodb put-item \
  --table-name ses-mail-email-routing-test \
  --item '{
    "PK": {"S": "ROUTE#ses-canary-test@YOUR_DOMAIN"},
    "SK": {"S": "RULE#v1"},
    "entity_type": {"S": "ROUTE"},
    "recipient": {"S": "ses-canary-test@YOUR_DOMAIN"},
    "action": {"S": "forward-to-gmail"},
    "target": {"S": "your-email@gmail.com"},
    "enabled": {"BOOL": true},
    "created_at": {"S": "'$(date -u +%Y-%m-%dT%H:%M:%SZ)'"},
    "updated_at": {"S": "'$(date -u +%Y-%m-%dT%H:%M:%SZ)'"},
    "description": {"S": "Canary test email routing"}
  }' \
  --region ap-southeast-2

# Check Gmail forwarder logs
AWS_PROFILE=ses-mail aws logs tail /aws/lambda/ses-mail-gmail-forwarder-test \
  --region ap-southeast-2 \
  --since 1h
```

#### Scenario 3: Step Function Execution Failed

**Symptoms:**

- `canary-monitor-stepfunction-failed` alarm triggered
- No CanarySuccess or CanaryFailure metrics published
- Step Function shows "Execution Failed" status

**Causes:**

- IAM permission missing (Lambda invoke, DynamoDB GetItem, CloudWatch PutMetricData)
- Invalid Step Function definition (syntax error in JSONata)
- EventBridge rule misconfigured

**Resolution:**

```bash
# Check EventBridge rule status
AWS_PROFILE=ses-mail aws events describe-rule \
  --name ses-mail-canary-monitor-schedule-test \
  --region ap-southeast-2

# Verify State: "ENABLED"

# Check IAM role permissions
AWS_PROFILE=ses-mail aws iam get-role-policy \
  --role-name ses-mail-stepfunctions-canary-monitor-test \
  --policy-name stepfunctions-execution-policy \
  --region ap-southeast-2

# Manually trigger Step Function to test
AWS_PROFILE=ses-mail aws stepfunctions start-execution \
  --state-machine-arn $(AWS_PROFILE=ses-mail aws stepfunctions list-state-machines \
    --query 'stateMachines[?contains(name, `canary-monitor-test`)].stateMachineArn' \
    --output text) \
  --region ap-southeast-2
```

#### Scenario 4: Slow Processing Time (>30 seconds)

**Symptoms:**

- CanarySuccess metrics normal, but CanaryProcessingTime consistently >30s
- Dashboard shows high p99 latency

**Causes:**

- Router Lambda cold starts
- Gmail API slow responses
- EventBridge routing delays
- SQS queue backlog

**Resolution:**

```bash
# Check SQS queue depths
AWS_PROFILE=ses-mail aws sqs get-queue-attributes \
  --queue-url $(AWS_PROFILE=ses-mail aws sqs list-queues \
    --queue-name-prefix ses-email-input-test \
    --query 'QueueUrls[0]' --output text) \
  --attribute-names ApproximateNumberOfMessages \
  --region ap-southeast-2

# Check Lambda concurrency
AWS_PROFILE=ses-mail aws lambda get-function-concurrency \
  --function-name ses-mail-gmail-forwarder-test \
  --region ap-southeast-2

# Review X-Ray service map for bottlenecks
# (AWS Console → X-Ray → Service map)
```

### Manual Canary Test

To test canary system without waiting for hourly schedule:

```bash
# Trigger canary sender manually
AWS_PROFILE=ses-mail aws lambda invoke \
  --function-name ses-mail-canary-sender-test \
  --payload '{}' \
  --region ap-southeast-2 \
  /tmp/canary-sender-response.json

# Check response
cat /tmp/canary-sender-response.json | jq

# Wait 90 seconds, then check DynamoDB
CANARY_ID=$(cat /tmp/canary-sender-response.json | jq -r '.canary_id')
AWS_PROFILE=ses-mail aws dynamodb get-item \
  --table-name ses-mail-email-routing-test \
  --key "{\"PK\": {\"S\": \"CANARY#${CANARY_ID}\"}, \"SK\": {\"S\": \"TRACKING#v1\"}}" \
  --region ap-southeast-2

# Or trigger full Step Function
AWS_PROFILE=ses-mail aws stepfunctions start-execution \
  --state-machine-arn $(AWS_PROFILE=ses-mail aws stepfunctions list-state-machines \
    --query 'stateMachines[?contains(name, `canary-monitor-test`)].stateMachineArn' \
    --output text) \
  --region ap-southeast-2
```

### Disabling Canary Monitoring

If you need to temporarily disable canary tests (e.g., during maintenance):

```bash
# Disable EventBridge rules
AWS_PROFILE=ses-mail aws events disable-rule \
  --name ses-mail-canary-monitor-schedule-test \
  --region ap-southeast-2

# Re-enable when ready
AWS_PROFILE=ses-mail aws events enable-rule \
  --name ses-mail-canary-monitor-schedule-test \
  --region ap-southeast-2
```

**Note**: Disabling canary monitoring removes proactive failure detection. Only disable during confirmed maintenance windows.

### Canary Monitoring Best Practices

1. **Subscribe to alarms**: Ensure canary failure alarms deliver to appropriate SNS topics (email, Pushover, PagerDuty)
2. **Review weekly**: Check dashboard weekly for trends (success rate dropping, latency increasing)
3. **Investigate all failures**: Every canary failure indicates a real or potential user-facing issue
4. **Baseline processing time**: Establish normal latency baseline (typically 5-10s), alert on sustained increases
5. **Test after changes**: After infrastructure changes, manually trigger canary to validate
6. **Don't ignore monitor errors**: CanaryMonitorErrors often indicate infrastructure issues (DynamoDB, IAM, EventBridge)

## Monitoring, Troubleshooting, and Recovery

**For monitoring and troubleshooting**, see **[MONITORING.md](MONITORING.md)**:

- CloudWatch Dashboard access
- Viewing logs and X-Ray traces
- Common issues and solutions
- Failure scenarios and resolutions
- Incident response procedures

**For retry and recovery**, see **[RECOVERY.md](RECOVERY.md)**:

- Dead Letter Queue (DLQ) management
- Retry queue infrastructure
- Systems Manager automation runbooks
- Automated redrive procedures

## Backup and Recovery

### Backing Up Routing Rules

**Export all routing rules from DynamoDB:**

```bash
# Export to JSON file
AWS_PROFILE=ses-mail aws dynamodb scan \
  --table-name ses-mail-email-routing-test \
  --filter-expression "entity_type = :type" \
  --expression-attribute-values '{":type": {"S": "ROUTE"}}' \
  > routing_rules_backup_$(date +%Y%m%d).json

# Verify backup
cat routing_rules_backup_*.json | jq '.Items | length'
```

**Restore from backup:**

```bash
# Review backup file first
cat routing_rules_backup_20250119.json | jq '.Items[] | {PK: .PK.S, SK: .SK.S, recipient: .recipient.S}'

# Restore individual items
cat routing_rules_backup_20250119.json | jq -c '.Items[]' | while read item; do
  AWS_PROFILE=ses-mail aws dynamodb put-item \
    --table-name ses-mail-email-routing-test \
    --item "$item"
done
```

**Backup schedule recommendation**: Weekly exports, keep for 30 days

### Exporting OAuth Credentials

**Export OAuth credentials from SSM:**

```bash
# Export client credentials
AWS_PROFILE=ses-mail aws ssm get-parameter \
  --name "/ses-mail/test/gmail-forwarder/oauth/client-credentials" \
  --with-decryption \
  --query 'Parameter.Value' \
  --output text > client_secret_backup.json

# Export refresh token metadata (not the token itself)
AWS_PROFILE=ses-mail aws ssm get-parameter \
  --name "/ses-mail/test/gmail-forwarder/oauth/refresh-token" \
  --query 'Parameter.{Name:Name,Type:Type,LastModifiedDate:LastModifiedDate}' \
  > oauth_token_metadata.json
```

**IMPORTANT**: Store backup files securely (encrypted, access-controlled). Never commit to git.

**Restore OAuth credentials:**

```bash
# Restore client credentials
AWS_PROFILE=ses-mail aws ssm put-parameter \
  --name "/ses-mail/test/gmail-forwarder/oauth/client-credentials" \
  --value "$(cat client_secret_backup.json)" \
  --type SecureString \
  --overwrite

# For refresh token, run the OAuth flow again
AWS_PROFILE=ses-mail python3 scripts/refresh_oauth_token.py --env test
```

### Infrastructure as Code (Terraform State)

**Terraform state is automatically backed up** in S3 with versioning enabled.

**View state history:**

```bash
# List state versions
aws s3api list-object-versions \
  --bucket terraform-state-{account-id} \
  --prefix ses-mail/test.tfstate

# Download specific version
aws s3api get-object \
  --bucket terraform-state-{account-id} \
  --key ses-mail/test.tfstate \
  --version-id <version-id> \
  terraform.tfstate.backup
```

**Restore previous state** (CAUTION):

```bash
# Download backup version
aws s3api get-object \
  --bucket terraform-state-{account-id} \
  --key ses-mail/test.tfstate \
  --version-id <previous-version-id> \
  terraform.tfstate.restore

# Review what will change
terraform plan

# Apply if acceptable (or use the backup to selectively restore resources)
```

**State backup is automatic** - no manual action required. S3 versioning retains all state history.

### Disaster Recovery Checklist

**Before disaster:**

- [ ] Weekly DynamoDB routing rules export
- [ ] OAuth credentials backed up securely
- [ ] Terraform code in version control (git)
- [ ] CloudWatch dashboard screenshots saved
- [ ] Documentation reviewed and up-to-date

**During disaster:**

1. Assess scope: What's affected? (routing rules, OAuth, infrastructure, all?)
2. Check backups: When was last known-good state?
3. Review recent changes: What changed before the disaster?
4. Restore from backup: Use most recent good backup
5. Verify restoration: Run integration tests
6. Monitor: Watch logs and metrics for 24 hours

**After recovery:**

1. Document what happened (incident report)
2. Update runbooks if needed
3. Improve backup procedures if gaps found
4. Consider automation for frequently restored items

### Testing Backups

**Recommended quarterly:**

```bash
# 1. Export production routing rules
AWS_PROFILE=ses-mail aws dynamodb scan \
  --table-name ses-mail-email-routing-prod \
  --filter-expression "entity_type = :type" \
  --expression-attribute-values '{":type": {"S": "ROUTE"}}' \
  > test_restore.json

# 2. Create test table
AWS_PROFILE=ses-mail aws dynamodb create-table \
  --table-name ses-mail-email-routing-restore-test \
  --attribute-definitions AttributeName=PK,AttributeType=S AttributeName=SK,AttributeType=S \
  --key-schema AttributeName=PK,KeyType=HASH AttributeName=SK,KeyType=RANGE \
  --billing-mode PAY_PER_REQUEST

# 3. Restore to test table
cat test_restore.json | jq -c '.Items[]' | while read item; do
  AWS_PROFILE=ses-mail aws dynamodb put-item \
    --table-name ses-mail-email-routing-restore-test \
    --item "$item"
done

# 4. Verify restoration
AWS_PROFILE=ses-mail aws dynamodb scan \
  --table-name ses-mail-email-routing-restore-test \
  --filter-expression "entity_type = :type" \
  --expression-attribute-values '{":type": {"S": "ROUTE"}}' \
  | jq '.Items | length'

# 5. Delete test table
AWS_PROFILE=ses-mail aws dynamodb delete-table \
  --table-name ses-mail-email-routing-restore-test
```

## Best Practices

### Operational Best Practices

1. **Subscribe to alerts:** Always subscribe to the alarm SNS topic
2. **Monitor dashboards regularly:** Check CloudWatch dashboard weekly for anomalies
3. **Test routing rules:** Always test new routing rules with test emails before relying on them
4. **Act on a rejected OAuth token:** Run the refresh script when the retry queue depth alarm fires
5. **Review logs periodically:** Check Lambda logs for errors or warnings
6. **Backup routing rules:** Export DynamoDB routing rules periodically for backup
7. **Use descriptive names:** Add clear descriptions to all routing rules and SMTP credentials
8. **Clean up unused resources:** Delete unused routing rules and SMTP credentials

### Security Best Practices

1. **Rotate SMTP credentials:** Periodically rotate SMTP credentials for applications
2. **Use least privilege:** SMTP credentials restrict sending to specific "From" addresses
3. **Monitor unauthorized access:** Watch for failed authentication attempts in logs
4. **Encrypt sensitive data:** All credentials are KMS-encrypted at rest
5. **Delete local tokens:** Never keep OAuth tokens in local files after uploading to SSM
6. **Use production OAuth:** Move to production OAuth mode to eliminate 7-day expiration
7. **Review IAM policies:** Periodically audit IAM policies for Lambda functions
8. **Enable MFA:** Use MFA for AWS accounts with SES access

### Performance Best Practices

1. **Use domain wildcards:** Reduce DynamoDB lookups with domain-level routing rules
2. **Monitor queue depths:** Keep an eye on SQS queue depths to detect processing delays
3. **Review Lambda timeouts:** Increase Lambda timeouts if seeing timeout errors
4. **Enable X-Ray sampling:** Use 1% sampling to balance observability and cost
5. **Archive old logs:** Use CloudWatch log retention policies to manage costs
6. **Optimize routing rules:** Order routing rules from most specific to most general

## Escalation Paths

### Level 1: Automated Recovery

- DLQ redrive runbooks (transient errors)
- Queue health monitoring
- Standard operational procedures

### Level 2: On-Call Engineer

- Application bugs requiring code fixes
- Configuration issues requiring Terraform changes
- DLQ messages requiring manual investigation

### Level 3: AWS Support

- AWS service outages or degradation
- Quota increases (SES sending limits, Lambda concurrency)
- Infrastructure-level issues

### External Dependencies

- **Gmail API**: Google Cloud Console → APIs & Services
- **OAuth Token**: Token refresh requires manual process (see [OAuth Token Management](#oauth-token-management))
- **DNS/Route53**: Domain verification and email routing
