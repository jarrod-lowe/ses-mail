# Architecture Guide

This document provides a technical deep-dive into the SES Mail system architecture, design patterns, and AWS service integrations.

## Table of Contents

- [System Overview](#system-overview)
- [Email Processing Flow](#email-processing-flow)
- [Outbound Email Metrics Architecture](#outbound-email-metrics-architecture)
- [Component Details](#component-details)
- [Design Patterns](#design-patterns)
- [AWS Integrations](#aws-integrations)
- [Security Architecture](#security-architecture)
- [Performance & Scalability](#performance--scalability)

## System Overview

### Purpose

SES Mail is a serverless email receiving and forwarding system built on AWS that:

- **Receives emails** via Amazon SES for custom domains
- **Routes intelligently** using DynamoDB-based rules with hierarchical matching
- **Forwards to Gmail** via Gmail API for seamless inbox integration
- **Handles failures gracefully** with automatic retry and recovery workflows

### Design Goals

1. **Fully serverless**: No servers to manage, automatic scaling
2. **Event-driven**: Asynchronous processing with decoupled components
3. **Highly available**: Multi-AZ deployment with automatic failover
4. **Observable**: End-to-end tracing with X-Ray and structured logging
5. **Cost-effective**: Pay-per-use billing with PAY_PER_REQUEST DynamoDB
6. **Secure**: Encryption at rest (KMS), in transit (TLS), IAM least-privilege

### High-Level Architecture

```text
┌─────────┐     ┌────┐     ┌─────┐     ┌─────┐     ┌──────────────┐     ┌──────────┐
│   SES   │────▶│ S3 │────▶│ SNS │────▶│ SQS │────▶│ EventBridge  │────▶│   SQS    │
│         │     └────┘     └─────┘     └─────┘     │    Pipes     │     │ (Handler)│
└─────────┘                                        │  [Enrichment]│     └──────────┘
                                                   └──────┬───────┘           │
                                                          │                   │
                                                   ┌──────▼────┐              │
                                                   │  Router   │              │
                                                   │  Lambda   │              │
                                                   └──────┬────┘              │
                                                          │                   │
                                                   ┌──────▼─────┐             │
                                                   │  DynamoDB  │             │
                                                   │  (Rules)   │             │
                                                   └────────────┘             │
                                                                              │
                                                   ┌──────────────────────────▼────┐
                                                   │ EventBridge Event Bus          │
                                                   └───────┬───────────┬────────────┘
                                                           │           │
                                            ┌──────────────▼─┐   ┌─────▼──────────┐
                                            │ Gmail Forwarder│   │    Bouncer     │
                                            │     Lambda     │   │     Lambda     │
                                            └────────┬───────┘   └────────────────┘
                                                     │
                                            ┌────────▼─────┐
                                            │  Gmail API   │
                                            └──────────────┘
```

## Email Processing Flow

### Step-by-Step Flow

1. **Email Receipt (SES)**
   - External sender sends email to `user@example.com`
   - SES receives email and performs validation:
     - Spam detection (SpamAssassin)
     - Virus scanning (ClamAV)
     - SPF verification
     - DKIM verification
     - DMARC policy check

2. **Storage (S3)**
   - SES stores complete email message in S3 bucket: `ses-mail-storage-{account-id}-{env}/emails/{messageId}`
   - Bucket lifecycle: Messages deleted after 7 days (configurable)
   - Server-side encryption with AES256

3. **Notification (SNS)**
   - SES publishes notification to SNS topic: `ses-email-processing-{env}`
   - X-Ray Active tracing initiates distributed trace
   - Notification includes: messageId, source, destination, spam/virus verdicts

4. **Queueing (SQS)**
   - SNS delivers message to SQS input queue: `ses-email-input-{env}`
   - Queue configuration:
     - Visibility timeout: 30 seconds
     - Receive message wait time: 20 seconds (long polling)
     - Max receive count: 3 (then moves to DLQ)
     - Message retention: 4 days

5. **Enrichment (EventBridge Pipes)**
   - Pipe: `ses-email-router-{env}` automatically polls SQS queue
   - Invokes router lambda for each message
   - Waits for enrichment response
   - Publishes enriched message to EventBridge Event Bus
   - Logs execution details to CloudWatch

6. **Routing Decision (Router Lambda)**
   - Lambda: `ses-mail-router-enrichment-{env}`
   - SNS invokes it directly and asynchronously, with one email per invocation
   - Performs hierarchical DynamoDB lookups (exact → normalized → wildcard → global), ignoring capitals in the incoming address
   - Extracts security verdicts from SES receipt
   - Publishes the routing decision, with actions and targets, to the Event Bus
   - Raises on any failure (see [Router failure behaviour](#router-failure-behaviour))
   - Adds X-Ray annotations for traceability

7. **Event Routing (EventBridge Event Bus)**
   - Event Bus: `ses-mail-email-routing-{env}`
   - Evaluates routing rules based on `action` field:
     - `forward-to-gmail` → routes to Gmail forwarder queue
     - `bounce` → routes to bouncer queue (policy violations only)
     - `spam` → stored in S3, auto-deleted after 90 days (spam/virus/auth-fail)
     - `store` → stored in S3 only (no forwarding or bouncing)
   - Multiple targets can receive same event

8. **Handler Processing (SQS → Lambda)**
   - **Gmail Forwarder Path**:
     - SQS queue: `ses-gmail-forwarder-{env}`
     - Lambda: `ses-mail-gmail-forwarder-{env}`
     - Fetches email from S3
     - Authenticates with Gmail API using OAuth
     - Imports message to Gmail inbox (large emails as a [media upload](#large-emails))
     - Does NOT delete from S3 (lifecycle policy handles cleanup after 90 days)
     - This prevents race conditions when multiple actions process the same email

   - **Bouncer Path**:
     - SQS queue: `ses-bouncer-{env}`
     - Lambda: `ses-mail-bouncer-{env}`
     - Generates bounce message for:
       - Policy violations (the matching rule's action is `bounce`)
       - Authentication failures (DKIM/SPF failures without spam/virus/DMARC-reject)
     - Sends via SES

   - **Silent Drop Path** (No Handler):
     - Action: `silent-drop`
     - No queue or lambda handler
     - Email stored in S3 with `action=silent-drop` tag
     - Auto-deleted after 90 days by S3 lifecycle rule
     - Prevents backscatter spam (bouncing spam to forged sender addresses)
     - Reasons for silent drop: spam detected, virus detected, DMARC policy=reject
     - Note: Standalone DKIM/SPF failures are bounced (not silent dropped) to notify legitimate senders of misconfiguration

   - **Event Keeper Path** (every email, whatever its action):
     - SQS queue: `ses-mail-event-keeper-{env}`
     - Lambda: `ses-mail-event-keeper-{env}`
     - Stores a few fields of the event in S3 (see [Event Keeper Lambda](#event-keeper-lambda))
     - Takes no part in delivery, so mail still flows if it fails

9. **Error Handling**
   - Each queue has Dead Letter Queue (DLQ)
   - Failed messages move to DLQ after max receive count
   - The router has its own DLQ, written to by Lambda because SNS invokes it without a queue
   - CloudWatch alarms monitor DLQ depth
   - Step Functions workflow processes retry queue for OAuth token expiration

### Data Flow Diagram

```text
┌─────────────────────────────────────────────────────────────────┐
│                     Email Processing Timeline                   │
├─────────────────────────────────────────────────────────────────┤
│                                                                 │
│  0s: Email arrives at SES                                      │
│      ├─ Spam/virus scan                                        │
│      └─ Store in S3                                            │
│                                                                 │
│  <1s: SNS notification published                               │
│       └─ X-Ray trace initiated                                 │
│                                                                 │
│  <2s: SQS receives message                                     │
│       └─ Long polling reduces latency                          │
│                                                                 │
│  <3s: EventBridge Pipes triggers router lambda                 │
│       ├─ DynamoDB lookup (single-digit ms)                     │
│       └─ Routing decision made                                 │
│                                                                 │
│  <4s: EventBridge routes to handler queue                      │
│                                                                 │
│  <6s: Gmail forwarder lambda processes                         │
│       ├─ Fetch from S3 (~100ms)                                │
│       ├─ Gmail API import (~1s)                                │
│       └─ Delete from S3 (~100ms)                               │
│                                                                 │
│  <7s: Email appears in Gmail inbox                             │
│                                                                 │
└─────────────────────────────────────────────────────────────────┘
```

**Typical latency**: 5-10 seconds from SES receipt to Gmail inbox

**Canary Monitoring**: The canary monitoring system sends test emails through this exact pipeline hourly to validate end-to-end health. See [Canary Monitoring Architecture](#canary-monitoring-architecture) for details.

## Outbound Email Metrics Architecture

The system tracks all outbound emails sent via SES SMTP using an event-driven metrics pipeline. Metrics are automatically published to CloudWatch for monitoring delivery success, bounce rates, and spam complaints.

### Architecture Overview

```text
┌─────────────────────────────────────────────────────────────────┐
│  Outbound Email Metrics Pipeline                                │
│                                                                  │
│  SMTP Client                                                     │
│       │                                                          │
│       ├──> SES SMTP (port 587)                                   │
│       │         │                                                │
│       │         ├──> SES Configuration Set (auto-associated)     │
│       │         │         │                                      │
│       │         │         ├──> Event Destination: Send           │
│       │         │         ├──> Event Destination: Delivery       │
│       │         │         ├──> Event Destination: Bounce/Reject  │
│       │         │         └──> Event Destination: Complaint      │
│       │         │                     │                          │
│       │         │                     v                          │
│       │         │         ┌───────────────────────┐              │
│       │         │         │  SNS Topics (4)       │              │
│       │         │         │  - outbound-send      │              │
│       │         │         │  - outbound-delivery  │              │
│       │         │         │  - outbound-bounce    │              │
│       │         │         │  - outbound-complaint │              │
│       │         │         └───────────────────────┘              │
│       │         │                     │                          │
│       │         │                     v                          │
│       │         │         ┌───────────────────────┐              │
│       │         │         │  Lambda Function      │              │
│       │         │         │  outbound_metrics_    │              │
│       │         │         │  publisher.py         │              │
│       │         │         │                       │              │
│       │         │         │  - Parse SES events   │              │
│       │         │         │  - Classify bounces   │              │
│       │         │         │  - Batch metrics      │              │
│       │         │         └───────────────────────┘              │
│       │         │                     │                          │
│       │         │                     v                          │
│       │         │         ┌───────────────────────┐              │
│       │         │         │  CloudWatch Metrics   │              │
│       │         │         │  SESMail/{env}        │              │
│       │         │         │                       │              │
│       │         │         │  - OutboundSend       │              │
│       │         │         │  - OutboundDelivery   │              │
│       │         │         │  - OutboundBounce     │              │
│       │         │         │  - OutboundBounceHard │              │
│       │         │         │  - OutboundBounceSoft │              │
│       │         │         │  - OutboundComplaint  │              │
│       │         │         │  - OutboundReject     │              │
│       │         │         └───────────────────────┘              │
│       │         │                     │                          │
│       │         │         ┌───────────┴───────────┐              │
│       │         │         v                       v              │
│       │         │   ┌──────────────┐      ┌──────────────┐      │
│       │         │   │  Dashboard   │      │  Alarms      │      │
│       │         │   │  4 Widgets   │      │  Bounce >5%  │      │
│       │         │   │              │      │  Complaint   │      │
│       │         │   └──────────────┘      │  >0.1%       │      │
│       │         │                         └──────────────┘      │
│       │         │                                                │
│       │         v                                                │
│       │   Recipient's Inbox                                      │
│                                                                  │
└─────────────────────────────────────────────────────────────────┘
```

### Component Responsibilities

#### SES Configuration Set

- **Resource**: `aws_ses_configuration_set.outbound`
- **Purpose**: Enables event tracking for outbound emails
- **Features**:
  - Reputation metrics tracking (bounce/complaint rates)
  - Event destinations for send, delivery, bounce, reject, complaint
  - Automatically associated with all verified domains
- **Association**: Via `aws_sesv2_email_identity` with `configuration_set_name`
- **Impact**: Zero - works transparently without SMTP client changes

#### Event Destinations

Each event type has a dedicated SNS topic:

- **Send events**: Published when SES accepts email for delivery
- **Delivery events**: Published when recipient server accepts email
- **Bounce events**: Published when email bounces (hard or soft)
- **Reject events**: Published when SES rejects email (invalid sender, etc.)
- **Complaint events**: Published when recipient marks email as spam

All SNS topics have:

- X-Ray Active tracing enabled
- IAM policies allowing SES to publish
- Lambda subscription for metrics processing

#### Outbound Metrics Publisher Lambda

**Function**: `terraform/modules/ses-mail/lambda/outbound_metrics_publisher.py`

**Responsibilities**:

1. Parse SNS notifications from SES event destinations
2. Extract event type (send, delivery, bounce, reject, complaint)
3. Classify bounce type:
   - **Hard bounce**: Permanent failure (bad address, domain doesn't exist)
   - **Soft bounce**: Temporary failure (mailbox full, server down)
4. Batch metrics (max 20 per PutMetricData call)
5. Publish to CloudWatch `SESMail/{environment}` namespace

**Runtime**: Python 3.12 with AWS Lambda Powertools
**Memory**: 128 MB
**Timeout**: 30 seconds
**Tracing**: X-Ray Active

**Bounce Classification Logic**:

```python
# Hard bounces (permanent failures)
bounce_type = "Permanent"
bounce_subtypes = ["General", "NoEmail", "Suppressed"]

# Soft bounces (temporary failures)
bounce_type = "Transient"
bounce_subtypes = ["General", "MailboxFull", "MessageTooLarge", "ContentRejected"]
```

**Error Handling**:

- Malformed events logged but don't fail function
- CloudWatch PutMetricData failures logged with stack trace
- X-Ray subsegments for debugging

#### CloudWatch Metrics

**Namespace**: `SESMail/{environment}`

| Metric | Unit | Description |
| -------- | ------ | ------------- |
| OutboundSend | Count | Emails accepted by SES |
| OutboundDelivery | Count | Emails successfully delivered |
| OutboundBounce | Count | Total bounces (hard + soft) |
| OutboundBounceHard | Count | Permanent bounces |
| OutboundBounceSoft | Count | Temporary bounces |
| OutboundComplaint | Count | Spam complaints |
| OutboundReject | Count | SES rejections |

**Retention**: Default CloudWatch retention (indefinite for metrics)

#### Dashboard Widgets

Four widgets added to existing `ses-mail-dashboard-{environment}`:

1. **Outbound Email Volume** (line graph, y=44, x=0, 12x6)
   - Metrics: Send, Delivery, Bounce, Complaint, Reject
   - Period: 5 minutes
   - Stat: Sum

2. **Outbound Delivery & Error Rates** (line graph, y=44, x=12, 12x6)
   - Metric Math:
     - `delivery_rate = (delivery / send) * 100`
     - `bounce_rate = (bounce / send) * 100`
     - `complaint_rate = (complaint / send) * 100`
   - Annotations:
     - Warning: 5% bounce rate
     - Critical: 10% bounce rate
   - Y-axis: Percentage (0-100%)

3. **Outbound Bounce Types** (stacked area, y=50, x=0, 12x6)
   - Metrics: BounceHard, BounceSoft
   - Period: 5 minutes
   - Helps distinguish address hygiene (hard) vs delivery issues (soft)

4. **AWS SES Reputation Metrics** (line graph, y=50, x=12, 12x6)
   - Native AWS/SES metrics:
     - `Reputation.BounceRate`
     - `Reputation.ComplaintRate`
   - Dimension: `ConfigurationSet = ses-mail-outbound-{env}`
   - Annotations:
     - Warning: 0.1% complaint rate
     - Critical: 5% bounce rate

#### CloudWatch Alarms

**SES Reputation Bounce Rate Alarm** (`ses-mail-reputation-bounce-rate-{env}`):

- **Metric**: `AWS/SES` `Reputation.BounceRate`
- **Threshold**: 5%
- **Evaluation**: 1 period of 5 minutes
- **Action**: SNS topic notification
- **Rationale**: Industry standard; sustained >10% risks SES suspension

**SES Reputation Complaint Rate Alarm** (`ses-mail-reputation-complaint-rate-{env}`):

- **Metric**: `AWS/SES` `Reputation.ComplaintRate`
- **Threshold**: 0.1%
- **Evaluation**: 1 period of 5 minutes
- **Action**: SNS topic notification
- **Severity**: CRITICAL - AWS may suspend account above 0.1%

There are no alarms on the ratio of our own `OutboundBounce`/`OutboundComplaint` metrics to `OutboundSend`. Bounces and complaints can arrive long after the send, so they rarely fall in the same period.

### Data Flow

1. **Email Sent** (t=0s)
   - SMTP client connects to `email-smtp.ap-southeast-2.amazonaws.com:587`
   - SES receives email from verified domain
   - Configuration Set automatically applied (domain-level association)
   - SES publishes "Send" event to SNS topic

2. **Event Processing** (t=0-2s)
   - SNS delivers notification to Lambda (async)
   - Lambda parses SES event JSON
   - Extracts event type, timestamp, messageId
   - Publishes `OutboundSend=1` to CloudWatch

3. **Delivery/Bounce/Complaint** (t=varies)
   - SES attempts delivery to recipient server
   - Outcome event published to appropriate SNS topic:
     - **Success**: "Delivery" event → `OutboundDelivery=1`
     - **Bounce**: "Bounce" event → `OutboundBounce=1`, plus Hard/Soft classification
     - **Complaint**: "Complaint" event (hours/days later) → `OutboundComplaint=1`
     - **Reject**: "Reject" event → `OutboundReject=1`

4. **Metrics Aggregation** (t=real-time)
   - CloudWatch aggregates metrics by period (5min default)
   - Dashboard updates every minute
   - SES reputation alarms evaluate every 5 minutes

### Design Decisions

**Why SESv2 instead of SESv1?**

- SESv1 (`aws_ses_domain_identity`) doesn't support Configuration Set association
- SESv2 (`aws_sesv2_email_identity`) allows `configuration_set_name` attribute
- Migration from v1 to v2 required but DKIM tokens preserved (no DNS changes)

**Why SNS instead of direct CloudWatch Events?**

- SES event destinations only support SNS, Kinesis Firehose, or Pinpoint
- SNS provides natural fan-out if we add more subscribers later
- Lambda can batch multiple SNS messages for efficient CloudWatch puts

**Why custom metrics instead of native SES metrics?**

- Native SES metrics lack granularity (no send vs delivery breakdown)
- Custom metrics allow bounce type classification (hard vs soft)
- Enables metric math for rate calculations (bounce%, complaint%)
- Metrics in existing `SESMail/{environment}` namespace for consistency

**Why account-level instead of per-domain metrics?**

- Simpler implementation (no domain extraction from events)
- Adequate for single-domain deployments
- Can add domain dimension later if needed (Phase 2)

### Cost Estimate

**Monthly costs for 10,000 outbound emails**:

- SNS notifications: 40,000 events × $0.50/million = **$0.02**
- Lambda invocations: 40,000 × $0.20/million = **$0.01** (within free tier)
- Lambda duration: 40,000 × 200ms × $0.0000166667/GB-sec × 0.256GB = **$0.03**
- CloudWatch metrics: 7 custom metrics = **$0** (within free tier of 10)
- CloudWatch dashboard: 1 dashboard = **$3.00**
- CloudWatch alarms: 2 alarms = **$0** (within free tier of 10)

**Total: ~$3/month** (primarily dashboard cost)

### Scalability

**Current capacity**:

- SNS: 100,000 messages/sec per topic (far exceeds needs)
- Lambda: 1,000 concurrent executions (default account limit)
- CloudWatch: 40 transactions/sec per dimension (publish limit)

**Bottleneck**: CloudWatch PutMetricData at ~40 TPS

- At 4 events per email (send, delivery, bounce/reject, possible complaint)
- Theoretical max: ~10 emails/sec = 36,000 emails/hour
- Well above expected load for single-domain usage

**If scaling needed**:

- Batch more aggressively (currently max 20 metrics/call)
- Use embedded metric format (EMF) for higher throughput
- Request CloudWatch quota increase

### Monitoring the Metrics System

**Health checks**:

1. SNS topic subscriptions active
2. Lambda function not throttling/erroring
3. CloudWatch metrics publishing within 60 seconds
4. Dashboard widgets displaying data

**Troubleshooting**:

- Lambda logs: `/aws/lambda/ses-mail-outbound-metrics-{env}`
- X-Ray traces: Filter by annotation `service=ses-mail-outbound-metrics`
- Test with SES Mailbox Simulator: `success@simulator.amazonses.com`

## Component Details

### Amazon SES

**Purpose**: Email receiving and domain verification

**Configuration:**

- Verified domains via TXT records
- DKIM signing (3 CNAME records per domain)
- DMARC policy enforcement
- MTA-STS support (optional)
- Active receipt rule set: `ses-ruleset-{env}`

**Receipt Rule:**

- Action 1: Store in S3 bucket
- Action 2: Publish to SNS topic
- Executes as single atomic action

**Spam/Virus Protection:**

- SpamAssassin integration (spam scoring)
- ClamAV virus scanning
- Automatic DKIM/SPF/DMARC validation

### Amazon S3

**Purpose**: Temporary email storage

**Bucket:** `ses-mail-storage-{account-id}-{env}`

**Configuration:**

- Server-side encryption: AES256
- Lifecycle policy: Delete objects after 90 days
- Note: Handler lambdas do NOT delete objects to prevent race conditions with multiple actions
- Versioning: Disabled (not needed for temporary storage)
- Public access: Blocked (bucket policy allows SES and Lambdas only). jmail reads single emails through links from the [raw email endpoint](#raw-email-endpoint)

**Object key format:**

- `emails/{messageId}`: the raw email
- `jmail-events/{YYYY-MM-DD}/{messageId}.json`: the fields kept by the [event keeper](#event-keeper-lambda), under the UTC day the email was received. They expire after 90 days, like the raw emails

### Amazon SNS

**Purpose**: Fan-out email notifications

**Topic:** `ses-email-processing-{env}`

**Configuration:**

- X-Ray Active tracing enabled
- Subscription: SQS input queue with raw message delivery
- Access policy: SES can publish, SQS can subscribe

**Benefits:**

- Initiates distributed tracing
- Enables future fan-out to additional processors
- Decouples SES from downstream processing

### Amazon SQS

**Queues:**

1. **Input Queue**: `ses-email-input-{env}`
   - Source: SNS topic
   - Consumer: EventBridge Pipes
   - Visibility timeout: 30s
   - Message retention: 4 days
   - DLQ: `ses-email-input-dlq-{env}`

2. **Gmail Forwarder Queue**: `ses-gmail-forwarder-{env}`
   - Source: EventBridge Event Bus
   - Consumer: Gmail forwarder Lambda
   - Visibility timeout: 6 minutes (6 times the Lambda timeout), which is also the wait before a failed email is tried again
   - Max receive count: 5, so an email that keeps failing reaches the DLQ after about 30 minutes
   - DLQ: `ses-mail-gmail-forwarder-dlq-{env}`. EventBridge also writes here if it cannot reach the queue

3. **Bouncer Queue**: `ses-bouncer-{env}`
   - Source: EventBridge Event Bus
   - Consumer: Bouncer Lambda

4. **Retry Queue**: `ses-mail-gmail-forwarder-retry-{env}`
   - Purpose: OAuth token expiration failures
   - Visibility timeout: 15 minutes
   - Message retention: 14 days

5. **Router DLQ**: `ses-mail-router-enrichment-dlq-{env}`
   - Source: Lambda, when the router fails an event for good
   - Message body: the original SNS event (the email's metadata, not its content)
   - Message retention: 14 days
   - No source queue, so SQS redrive does not work. See [Replaying the Router DLQ](OPERATIONS.md#replaying-the-router-dlq)

6. **Event Keeper Queue**: `ses-mail-event-keeper-{env}`
   - Source: EventBridge Event Bus, for every router event
   - Consumer: Event keeper Lambda
   - Visibility timeout: 3 minutes (6 times the Lambda timeout)
   - Max receive count: 5, so an event that keeps failing reaches the DLQ after about 15 minutes
   - DLQ: `ses-mail-event-keeper-dlq-{env}`. EventBridge also writes here if it cannot reach the queue

7. **jmail DLQ**: `ses-mail-jmail-dlq-{env}`, only where `jmail_deployment` is set
   - Source: EventBridge, when it cannot deliver an event to jmail-email's queue
   - Message body: only [the `jmail` block](#the-jmail-block), so it holds recipient addresses but no subject or headers. This was seen in test on 2026-12-30, as AWS doesn't document it. The reason is in the message's `ERROR_CODE` attribute
   - Message retention: 14 days
   - No source queue in ses-mail. To send the events on, see [Resending Events to jmail](OPERATIONS.md#resending-events-to-jmail)

**Common Configuration:**

- Long polling enabled (20s wait time)
- Redrive policy: 3 attempts before DLQ, unless stated above
- CloudWatch alarms on DLQ depth and message age

### EventBridge Pipes

**Pipe:** `ses-email-router-{env}`

**Purpose**: Serverless message enrichment and routing

**Configuration:**

- Source: SQS input queue
- Enrichment: Router lambda function
- Target: EventBridge Event Bus
- Batch size: 1 (process messages individually)
- Maximum batching window: 0 seconds
- Logging: CloudWatch Logs (INFO level with execution data)

**Benefits:**

- Managed polling (no custom code)
- Built-in retries and error handling
- CloudWatch integration for monitoring
- Preserves X-Ray trace context

### AWS Lambda

#### Router Enrichment Lambda

**Function:** `ses-mail-router-enrichment-{env}`

**Purpose**: Query DynamoDB for routing rules and enrich messages

**Configuration:**

- Runtime: Python 3.12
- Memory: 128 MB
- Timeout: 30 seconds
- X-Ray Active tracing
- VPC: None (DynamoDB is public endpoint)

**Environment Variables:**

- `DYNAMODB_TABLE_NAME`: DynamoDB table name
- `ENVIRONMENT`: Environment name
- `JMAP_ENABLED`: `true` if JMAP is deployed. If not, `deliver-to-jmap` actions are skipped, and a rule with no other action fails
- `JMAIL_ENABLED`: `true` if the environment's `jmail_deployment` is set. If not, `deliver-to-jmail` is skipped or fails in the same way
- `METRICS_ENABLED`: Whether to publish custom metrics

**IAM Permissions:**

- `dynamodb:GetItem` on routing table
- `events:PutEvents` on the Event Bus
- `sqs:SendMessage` on the router DLQ
- `xray:PutTraceSegments`
- `logs:CreateLogGroup`, `logs:CreateLogStream`, `logs:PutLogEvents`

**Key Logic:**

1. Extract recipient addresses from SES event
2. For each recipient, perform hierarchical lookup:
   - Try exact match: `ROUTE#user+tag@example.com`
   - Try normalized match: `ROUTE#user@example.com` (remove +tag)
   - Try domain wildcard: `ROUTE#*@example.com`
   - Try global wildcard: `ROUTE#*`
   - At each level, try the address as received, then in lower case
3. Extract security verdicts from SES receipt
4. Build routing decision with actions and targets
5. Add X-Ray annotations: messageId, source, action

##### Router failure behaviour

An email is either published to the Event Bus or the invocation fails. It is never reported as a success when it was not routed.

- These all fail: a DynamoDB error; a malformed rule; a rule with no actions, or with a missing or unknown action type; and a rule left with no action because `deliver-to-jmap` or `deliver-to-jmail` is turned off in this environment (beside other actions, it is skipped). The router does not fall back to a wider rule. A disabled rule is skipped without being checked.
- A failure raises before anything is published, so a retry cannot deliver the email twice.
- If EventBridge rejects an entry, the router retries only that entry, up to 3 attempts in all, and then raises.
- Lambda retries a failed event twice, over about 3 minutes, and then sends it to the router DLQ. Throttled events are retried for up to 6 hours first.
- If no rule matches, the email is kept in S3 (`store`) and the `NoRuleMatched` metric is published. This is not a failure.
- Rules are read for every email and are not cached.

A duplicate is still possible if a publish worked but its response was lost.

##### The `jmail` block

When a rule uses `deliver-to-jmail`, the router's event also has a `jmail` block beside `actions`. Other events don't have it. It is the only part of the event that jmail may receive, because the rest holds the subject and headers.

It has the [fields that the event keeper stores](#event-keeper-lambda), with two differences:

- `recipients` lists only the addresses whose rule asks for jmail. The event keeper stores every recipient.
- A missing field is `null`. It does not fail, as that would hold up the email's other actions. jmail must refuse such an event.

The [jmail rule](#eventbridge-event-bus) passes the block, and nothing else, to jmail-email's queue. jmail doesn't store email yet, so an address whose only action is `deliver-to-jmail` is not delivered anywhere, even with `jmail_deployment` set.

#### Gmail Forwarder Lambda

**Function:** `ses-mail-gmail-forwarder-{env}`

**Purpose**: Fetch email from S3 and import to Gmail via API

**Configuration:**

- Runtime: Python 3.12
- Memory: 1024 MB, enough to hold the largest email. More memory also gives Lambda more CPU and network speed
- Timeout: 60 seconds. The Gmail client gives up on a stalled connection after 45 seconds, so that the failure is logged
- X-Ray Active tracing
- Lambda layers: Google API client libraries

**Environment Variables:**

- `S3_BUCKET`: Email storage bucket
- `OAUTH_CLIENT_CREDENTIALS_PARAM`: SSM parameter for OAuth client
- `OAUTH_REFRESH_TOKEN_PARAM`: SSM parameter for refresh token
- `RETRY_QUEUE_URL`: Retry queue for token expiration failures

**IAM Permissions:**

- `s3:GetObject`, `s3:DeleteObject` on email bucket
- `ssm:GetParameter` on OAuth credential parameters
- `kms:Decrypt` for SecureString parameters
- `sqs:SendMessage` to retry queue
- `sqs:DeleteMessage` from handler queue
- `gmail.insert` via OAuth (not IAM)

**Key Logic:**

1. Retrieve OAuth credentials from SSM
2. Generate fresh access token from refresh token
3. Build Gmail API service
4. Fetch email from S3
5. Parse MIME message
6. Import to Gmail using `users.messages.import` API
7. If OAuth error: Queue to retry queue and exit. This is not counted as a success

The response holds `batchItemFailures`, the SQS message ID of each failed email, and `requeued`, the number of emails put on the retry queue.

Each attempt first logs "Email received by forwarder" with the SES message ID. Every failure that the function can catch logs "Action result" with `result` `failure`, the same ID and an error type. An attempt with the first line and no result was killed part way, usually by the timeout.

##### Large Emails

Gmail appears to limit a JSON request to about 10 MB (seen in practice, not documented), and base64 makes an email a third larger. Emails over 5 MB are therefore sent as a resumable media upload, which Gmail accepts up to 50 MB. SES accepts at most 40 MB. The bytes are sent exactly as stored in S3. Smaller emails still use the JSON request. Both need only the `gmail.insert` scope.

##### Gmail Duplicates

Every step delivers "at least once", so an email can arrive in Gmail twice. This happens if Gmail accepted an email but the function did not find out (a timeout or lost connection), or if an email has several Gmail targets and a later one failed.

#### Bouncer Lambda

**Function:** `ses-mail-bouncer-{env}`

**Purpose**: Generate and send bounce messages

**Configuration:**

- Runtime: Python 3.12
- Memory: 128 MB
- Timeout: 1 minute

**Key Logic:**

1. Extract original sender and recipient
2. Generate bounce message (RFC 3464 format)
3. Send via SES `send_raw_email`

#### Event Keeper Lambda

**Function:** `ses-mail-event-keeper-{env}`

**Purpose**: Keep what jmail, the planned mail store, needs to receive an email again later. The raw email is not enough, because SES's verdicts and the full list of recipients are only in the router's event.

**Configuration:**

- Runtime: Python 3.12
- Memory: 128 MB
- Timeout: 30 seconds
- Concurrency: 2 at most

**What it stores**, as one JSON object for each email:

| Field | Value |
| ----- | ----- |
| `version` | `1`. Goes up if the fields change |
| `sesMessageId` | SES's ID, which is also the raw email's name in S3 |
| `receivedAt` | When SES received the email |
| `recipients` | Every address SES accepted it for |
| `verdicts` | SES's own results for `spf`, `dkim`, `dmarc`, `spam` and `virus`, as SES gave them |
| `dmarcPolicy` | The sender's DMARC policy, or `null` if SES gave none |
| `canaryId` | The canary ID, or `null`. Only read if the matching routing rule is the canary's, as anyone can send the header |

**Privacy**: it stores no subject, headers, sender or content, and logs message IDs only. What it stores does hold recipient addresses, so treat it with the same care as the emails. It can write under `jmail-events/` and can read nothing in the bucket. Its queue and DLQ hold the router's full event, with the subject and headers, as the other handlers' queues do.

**Behaviour:**

- It keeps every email the router handles, including spam, viruses and bounced mail. The verdicts say which those are
- It only covers email from the day it was deployed. Earlier events cannot be recovered
- Handling an event twice overwrites the same object
- It is always on, in both environments, and does not depend on jmail being deployed

**What reads it**: only `scripts/refill_jmail.py`, which sends the events to jmail again when you run it. See [Refilling jmail](OPERATIONS.md#refilling-jmail).

#### Raw Email Endpoint

**Function:** `ses-mail-raw-email-link-{env}`, behind the HTTP API `ses-mail-raw-email-{env}`. Both exist only where `jmail_deployment` is set.

**Purpose**: Give jmail a link to one raw email, so that jmail-email needs no permission on the bucket. The link can't be in the event, because it would expire while the event waits in a queue.

**Configuration:**

- Runtime: Python 3.12
- Memory: 128 MB
- Timeout: 10 seconds
- Requests: 10 a second, with bursts of 20

**The one call** is `GET /v1/emails/{id}/link`, where the ID is the SES message ID. The [OpenAPI document](openapi/raw-email.yaml) describes it in full.

| Answer | Meaning |
| ------ | ------- |
| 200 | `url`, a link that reads that one email for 10 minutes, and `expiresAt` |
| 400 | The ID is malformed |
| 403 | The caller is not the one role that may ask |
| 404, with the code `notFound` | There is no such email. Asking again won't help |
| 503 | S3 or this Lambda has a fault. Ask again later |

API Gateway can also answer by itself: 403, 404 (a wrong path), 429, 500 or 503. Those answers hold only a `message`, so a caller should go by `error.code`.

**Who may ask**: only the role `jmail-email-{jmail_deployment}-receive`, in this account. There are two checks:

1. API Gateway refuses a request that isn't signed by an AWS identity with permission to call the API.
2. The Lambda refuses every role but that one, before it looks at anything else. HTTP APIs have no resource policy, so without this any role in the account with wide enough permissions could read the emails. If the role's name isn't set, everybody is refused.

**Published addresses**: jmail-email finds the API through two SSM parameters, both plain strings. They are under the name of the jmail environment, not ses-mail's:

- `/published/{jmail_deployment}/ses-mail/raw-email/url`: the API's address, with no slash at the end
- `/published/{jmail_deployment}/ses-mail/raw-email/arn`: the API's ARN, for jmail-email's IAM policy

**Behaviour:**

- It searches the bucket for the exact key before it signs a link. S3 answers a plain request for a missing object with 403 unless the role may list, and that would look like a fault
- If S3 refuses the Lambda, the answer is 503 and never 404. That is our own mistake, and jmail must not take it to mean that the email is missing
- A link also stops working when the Lambda's own credentials expire. AWS doesn't tell the Lambda when that is, so in rare cases a link could end before `expiresAt`. Asking again gives a new one
- Its role can read under `emails/`, and can write and delete nothing. A link can do no more than the role

**Privacy**: anyone who holds a link can read that email until it expires. So the link is never logged, and the answer tells caches not to keep it. The Lambda's log holds the message ID and the outcome. The access log holds the caller's ARN, the route and the status, but not the ID.

#### SMTP Credential Manager Lambda

**Function:** `ses-mail-credential-manager-{env}`

**Purpose**: Automated SMTP credential lifecycle management

**Trigger**: DynamoDB Streams from routing table

**Configuration:**

- Runtime: Python 3.12
- Memory: 128 MB
- Timeout: 1 minute
- Stream batch size: 1

**Key Logic:**

INSERT event (status="pending"):

1. Create IAM user: `ses-smtp-user-{username}-{timestamp}`
2. Generate IAM access keys
3. Convert secret key to SMTP password (AWS SigV4 algorithm)
4. Encrypt credentials with KMS
5. Update DynamoDB record with status="active" and encrypted credentials

REMOVE event:

1. List and delete all access keys for user
2. List and delete all inline policies
3. Delete IAM user
4. Publish CloudWatch metrics

#### Canary Sender Lambda

**Function:** `ses-mail-canary-sender-{env}`

**Purpose**: Send hourly test emails to validate end-to-end email pipeline

**Configuration:**

- Runtime: Python 3.12
- Memory: 128 MB
- Timeout: 2 minutes
- X-Ray Active tracing
- Lambda layers: dnspython for DNS validation

**Environment Variables:**

- `ENVIRONMENT`: Deployment environment (test/prod)
- `CANARY_EMAIL`: Canary recipient address (ses-canary-{env}@domain)
- `DOMAIN`: Primary domain for DNS validation
- `DYNAMODB_TABLE_NAME`: Routing table for tracking records

**IAM Permissions:**

- `ses:SendRawEmail` for sending test emails
- `dynamodb:PutItem` for tracking records
- `route53:TestDNSAnswer` for DNS validation (via dnspython library)
- `logs:*`, `xray:*` for observability

**Key Logic:**

1. Validate DNS records (MX, SPF, DMARC, MTA-STS) using dnspython
2. Construct test email with X-Canary-ID header
3. Send via SES SendRawEmail API to ses-canary-{env}@domain
4. Write tracking record to DynamoDB with status='sent'
5. Return canary_id and sent_at for Step Function
6. Fail fast if DNS validation fails (prevents false failures)

### Amazon DynamoDB

**Table:** `ses-mail-email-routing-{env}`

**Purpose**: Store routing rules and SMTP credentials

**Configuration:**

- Billing mode: PAY_PER_REQUEST (no provisioned capacity)
- Partition key (PK): String
- Sort key (SK): String
- DynamoDB Streams: Enabled (NEW_AND_OLD_IMAGES)

**Table Design (Single-Table Pattern):**

Entity types stored in same table using generic PK/SK:

1. **Routing Rules**:
   - PK: `ROUTE#<email-pattern>`
   - SK: `RULE#v1`
   - Attributes: entity_type, recipient, actions (list), enabled, timestamps
   - Actions format: `[{"type": "forward-to-gmail", "target": "me@gmail.com"}, {"type": "store"}]`
   - Supports multiple actions per rule (e.g., forward AND store)

2. **SMTP Credentials**:
   - PK: `SMTP_USER#<username>`
   - SK: `CREDENTIALS#v1`
   - Attributes: entity_type, username, iam_user_arn, encrypted_credentials, status

3. **Canary Tracking Records**:
   - PK: `CANARY#<canary-id>`
   - SK: `TRACKING#v1`
   - Attributes: entity_type, canary_id, status, sent_at, ses_message_id, dns_validation, completed_at (conditional), gmail_message_id (conditional), error_message (conditional), ttl

**Access Patterns:**

1. Get routing rule: `GetItem` with PK=`ROUTE#email` and SK=`RULE#v1`
2. List routing rules: `Query` with entity_type=ROUTE (GSI recommended for production)
3. Get SMTP credentials: `GetItem` with PK=`SMTP_USER#username`
4. Get canary tracking: `GetItem` with PK=`CANARY#canary-id` and SK=`TRACKING#v1`
5. Auto-cleanup: TTL attribute set to 10 minutes after creation

**DynamoDB Streams:**

- Stream ARN: Available via `describe-table`
- View type: NEW_AND_OLD_IMAGES (captures before and after)
- Triggers: Credential manager Lambda
- Batch size: 1 record at a time

### EventBridge Event Bus

**Event Bus:** `ses-mail-email-routing-{env}`

**Purpose**: Route enriched messages to appropriate handlers

**Rules:**

1. **Gmail Forwarder Rule** (`route-to-gmail-{env}`):

   ```json
   {
     "source": ["ses.email.router"],
     "detail-type": ["Email Routing Decision"],
     "detail": {
       "actions": {
         "forward-to-gmail": {
           "count": [{ "numeric": [">", 0] }]
         }
       }
     }
   }
   ```

   Target: SQS queue `ses-gmail-forwarder-{env}`

   If the queue cannot be reached, EventBridge retries for 24 hours (up to 185 attempts), then writes the event to the Gmail forwarder DLQ. A queue policy allows this for this rule only.

2. **Bouncer Rule** (`route-to-bouncer-{env}`):

   ```json
   {
     "source": ["ses.email.router"],
     "detail-type": ["Email Routing Decision"],
     "detail": {
       "actions": {
         "bounce": {
           "count": [{ "numeric": [">", 0] }]
         }
       }
     }
   }
   ```

   Target: SQS queue `ses-bouncer-{env}`

3. **Event Keeper Rule** (`ses-mail-route-to-event-keeper-{env}`):

   ```json
   {
     "source": ["ses.email.router"],
     "detail-type": ["Email Routing Decision"]
   }
   ```

   Target: SQS queue `ses-mail-event-keeper-{env}`. It has no filter on actions, so it matches every email. Retries and DLQ are as for the Gmail Forwarder Rule.

4. **jmail Rule** (`ses-mail-route-to-jmail-{env}`), only where `jmail_deployment` is set:

   ```json
   {
     "source": ["ses.email.router"],
     "detail-type": ["Email Routing Decision"],
     "detail": {
       "actions": {
         "deliver-to-jmail": {
           "count": [{ "numeric": [">", 0] }]
         }
       }
     }
   }
   ```

   Target: jmail-email's SQS queue `received`. Its address is read from the SSM parameter `/published/{jmail_deployment}/jmail-email/received/arn`, which jmail-email publishes.

   - It passes on only [the `jmail` block](#the-jmail-block) (`$.detail.jmail`), because the rest of the event holds the subject and headers.
   - The target has no IAM role. jmail-email's queue policy decides what gets in, and it names this rule and bus, so do not rename them.
   - EventBridge retries passing faults for 24 hours (up to 185 attempts), then writes the event to `ses-mail-jmail-dlq-{env}`. It does not retry a permission refusal or a missing queue: those events go straight to the DLQ. A queue policy allows this for this rule only.
   - Events on the DLQ raise an alarm, and [a script sends them to jmail again](OPERATIONS.md#resending-events-to-jmail).

**Logging:**

- CloudWatch log group: `/aws/events/ses-mail-email-routing-{env}`
- Log level: INFO with execution data
- Retention: 30 days

### AWS Step Functions

**State Machine:** `ses-mail-gmail-forwarder-retry-processor-{env}`

**Purpose**: Process retry queue after OAuth token refresh

**Workflow:**

1. Receive one SQS message from the retry queue
2. Invoke the Gmail forwarder Lambda. If Lambda itself is unavailable or throttled, retry after 30s, 60s and 120s
3. Act on the response:
   - Delivered: delete the message
   - Failed, or the Lambda crashed: leave the message. It reappears after 15 minutes, and moves to the retry DLQ after 3 attempts
   - Requeued, because Google still rejects the token: delete the message, as the Lambda has queued a fresh copy, and stop
4. Repeat until the queue is empty

It reads one message at a time so that no message waits long enough to reappear, and large messages cannot exceed the 256 KB state limit.

The execution fails if any mail is left behind, which sets off `ses-mail-stepfunction-retry-processor-failed-{env}`:

| Error | Meaning |
| ----- | ------- |
| `TokenStillExpired` | Google still rejects the token |
| `MessagesNotDelivered` | At least one message failed and was left on the queue |
| `MessageNotDeleted` | A message was handled but could not be deleted, so it may be delivered again |
| `MessageLimitReached` | It stopped after 400 messages, to stay within the limit of 25,000 history events |
| `QueueReadError` | The queue could not be read |

**Execution Trigger:**

- Via OAuth refresh script
- Manual: Via AWS Console or CLI

**State Machine:** `ses-mail-canary-monitor-{env}`

**Purpose**: Orchestrate canary test and validate email pipeline health

**Workflow:**

1. Invoke canary sender Lambda
2. Wait 90 seconds for email processing
3. Query DynamoDB for completion record (GetItem)
4. Check status value and route:
   - `completed` → Extract gmail_message_id, calculate processing_time → Publish CanarySuccess + CanaryProcessingTime
   - `failed` → Extract error_message → Publish CanaryFailure
   - `sent` or missing → Publish CanaryMonitorErrors
5. Error handling: Catch all failures → Publish CanaryMonitorErrors

**Execution Trigger:**

- Scheduled: Every hour via EventBridge Rule
- Manual: Via AWS Console or CLI for testing

**JSONata Features:**

- Status routing: `$states.input.Item.status.S = 'completed'`
- Processing time calculation: `($toMillis(completed_at) - $toMillis(sent_at)) / 1000`
- Existence checks: `$exists($states.input.Item)`

### Amazon CloudWatch

Alarms, the dashboard and custom metrics are optional, controlled by `monitoring_enabled` (off in test). See [MONITORING.md](MONITORING.md#enabling-and-disabling-monitoring).

**Dashboard:** `ses-mail-dashboard-{env}`

**Widgets:**

- Email processing metrics (accepted, bounced, spam)
- Lambda metrics (invocations, errors, duration)
- Queue metrics (depth, age, DLQ)
- SMTP credential operations
- Canary monitoring (test results, processing time, SF executions, success rate)

**Alarms:**

1. **Token Rejected Alarm**:
   - `ses-mail-gmail-forwarder-retry-queue-depth-{env}`: Mail is queued because Google rejected the OAuth token

2. **DLQ Alarms**:
   - `ses-mail-gmail-forwarder-dlq-messages-{env}`: DLQ has messages
   - `ses-mail-gmail-forwarder-retry-dlq-messages-{env}`: Retry DLQ has messages
   - `ses-mail-router-enrichment-dlq-messages-{env}`: Router DLQ has messages
   - `ses-mail-gmail-forwarder-dlq-expiry-{env}`, `ses-mail-gmail-forwarder-retry-queue-expiry-{env}`, `ses-mail-gmail-forwarder-retry-dlq-expiry-{env}` and `ses-mail-router-enrichment-dlq-expiry-{env}`: A message has waited for 7 days. SQS deletes it 14 days after it was first sent

3. **Lambda Error Alarms**:
   - Per-function alarms on error rates

4. **Queue Age Alarms**:
   - Alert if messages older than threshold (15 minutes for the Gmail forwarder queue, to allow for two retries)

5. **Canary Monitoring Alarms**:
   - `ses-mail-canary-failure-detected-{env}`: Any canary test failure
   - `ses-mail-canary-monitor-errors-{env}`: Monitoring system errors
   - `ses-mail-canary-monitor-stepfunction-failed-{env}`: Step Function execution failures

6. **Router Alarms** (see [Router Alarms](OPERATIONS.md#router-alarms) for what to do):
   - `ses-mail-no-rule-matched-{env}`: An email matched no routing rule
   - `ses-mail-router-dead-letter-errors-{env}`: Lambda could not write to the router DLQ
   - `ses-mail-router-async-events-dropped-{env}`: Lambda gave up on a router event

7. **Delivery Alarms** (see [Gmail Delivery Alarms](OPERATIONS.md#gmail-delivery-alarms) for what to do):
   - `ses-mail-gmail-rule-failed-invocations-{env}`: EventBridge could not put an email on the Gmail forwarder queue
   - `ses-mail-gmail-rule-dlq-failures-{env}`: EventBridge could not write to the Gmail forwarder DLQ either
   - `ses-mail-ses-receipt-publish-failure-{env}`: SES failed to write an email to S3 or to notify SNS
   - `ses-mail-ses-receipt-publish-expired-{env}`: SES gave up on an email

8. **Event Keeper Alarms** (see [Event Keeper Alarms](OPERATIONS.md#event-keeper-alarms) for what to do):
   - `ses-mail-event-keeper-dlq-messages-{env}` and `ses-mail-event-keeper-dlq-expiry-{env}`: an event could not be stored
   - `ses-mail-event-keeper-rule-failed-invocations-{env}` and `ses-mail-event-keeper-rule-dlq-failures-{env}`: EventBridge could not hand an event over

9. **jmail Delivery Alarms**, only where `jmail_deployment` is set (see [jmail Delivery Alarms](OPERATIONS.md#jmail-delivery-alarms) for what to do):
   - `ses-mail-jmail-dlq-messages-{env}` and `ses-mail-jmail-dlq-expiry-{env}`: an event did not reach jmail-email's queue
   - `ses-mail-jmail-rule-dlq-failures-{env}`: EventBridge could not write to the jmail DLQ either

**Log Groups:**

- `/aws/lambda/ses-mail-router-enrichment-{env}`
- `/aws/lambda/ses-mail-gmail-forwarder-{env}`
- `/aws/lambda/ses-mail-bouncer-{env}`
- `/aws/lambda/ses-mail-event-keeper-{env}`
- `/aws/lambda/ses-mail-raw-email-link-{env}` and `/aws/apigateway/ses-mail-raw-email-{env}` (access log), only where `jmail_deployment` is set
- `/aws/lambda/ses-mail-credential-manager-{env}`
- `/aws/pipes/ses-email-router-{env}`
- `/aws/events/ses-mail-email-routing-{env}`
- `/aws/lambda/ses-mail-canary-sender-{env}`
- `/aws/states/ses-mail-canary-monitor-{env}`

**Retention:** 120 days for the router and Gmail forwarder, as long as the raw emails are kept, so that any stored email can be traced. 30 days or less for the others.

**Structured Logging:**

- JSON format
- Correlation IDs for tracing
- Log levels: DEBUG, INFO, WARNING, ERROR

### AWS X-Ray

**Purpose**: Distributed tracing across the email processing pipeline

**Trace Propagation:**

1. SNS topic (Active tracing) → initiates trace
2. SQS queues → propagate trace context
3. EventBridge Pipes → maintain trace context
4. Router Lambda → add custom annotations
5. EventBridge Event Bus → propagate to handlers
6. Handler Lambdas → continue trace

**Custom Annotations:**

- `messageId`: SES message ID
- `source`: Email sender
- `recipient`: Email recipient
- `action`: Routing decision (forward-to-gmail, bounce)
- `routing_match`: Which rule matched (exact, normalized, wildcard)

**Service Map Shows:**

- End-to-end latency breakdown
- Error rates per component
- Bottlenecks and retry patterns

## Design Patterns

### Single-Table DynamoDB Design

**Rationale**: Use one table for multiple entity types to:

- Reduce costs (one table vs. many)
- Simplify access control (one IAM policy)
- Enable future extensibility without schema changes

**Implementation:**

- Generic PK/SK keys with prefixed values
- Entity type denormalized in attributes
- Prefixes: `ROUTE#`, `SMTP_USER#`, `CANARY#`, `CONFIG#` (future)

**Routing Rule Schema:**

```json
{
  "PK": "ROUTE#support@example.com",
  "SK": "RULE#v1",
  "entity_type": "ROUTE",
  "recipient": "support@example.com",
  "actions": [
    {"type": "forward-to-gmail", "target": "me@gmail.com"},
    {"type": "store"}
  ],
  "enabled": true,
  "created_at": "2024-01-01T00:00:00Z",
  "updated_at": "2024-01-01T00:00:00Z",
  "description": "Forward support emails and keep a copy"
}
```

**Action Types:**
- `forward-to-gmail`: Forward to Gmail via API (requires `target`)
- `store`: Keep in S3 only (no `target`)
- `bounce`: Send bounce message (no `target`)

**Multi-Action Support:**

Rules can trigger multiple actions per email. For example, forwarding to Gmail while keeping a copy in S3:

```json
"actions": [
  {"type": "forward-to-gmail", "target": "me@gmail.com"},
  {"type": "store"}
]
```

**Benefits:**

- Add new entity types without new tables
- Consistent access patterns
- Atomic transactions within partition key
- Flexible multi-action routing per rule

**Trade-offs:**

- More complex queries (need to filter by entity_type)
- Less obvious schema (requires documentation)

**Future Extensions:**

- `CONFIG#<setting>` for system configuration
- `METRICS#<date>` for usage metrics
- `AUDIT#<timestamp>` for audit logs

### Hierarchical Address Matching

**Rationale**: Support flexible routing rules from specific to general

**Lookup Order:**

1. Exact match: `user+tag@example.com`
2. Normalized match: `user@example.com` (Gmail plus addressing)
3. Domain wildcard: `*@example.com`
4. Global wildcard: `*` (catch-all)

DynamoDB keys are case-sensitive, so each level tries the address as received and then in lower case. A rule saved in lower case matches however the address is written. A rule saved with capitals matches only an address written in exactly the same way.

**Implementation:**

```python
def get_routing_decision(email):
    for pattern in [email, remove_plus_tag(email), f"*@{domain(email)}", "*"]:
        for key in [pattern, pattern.lower()]:  # duplicates are skipped
            rule = dynamodb.get_item(PK=f"ROUTE#{key}")  # errors are raised
            if rule and rule.enabled: return rule

    # No match - keep in S3, and publish the NoRuleMatched metric
    return store
```

**Benefits:**

- Flexibility: Support specific overrides and broad defaults
- Gmail compatibility: Plus addressing works naturally
- Fallback: Always have a default action

**Performance:**

- 4 DynamoDB GetItem calls maximum, or 7 if the address has capitals (single-digit milliseconds each)
- Early exit on first match
- No scans required (all queries use PK)

### Event-Driven Architecture

**Rationale**: Decouple components for reliability and scalability

**Principles:**

1. **Asynchronous processing**: No synchronous dependencies
2. **At-least-once delivery**: Idempotent handlers tolerate duplicates
3. **Dead letter queues**: Capture failures for analysis
4. **Retry with backoff**: Automatic retries with exponential backoff

**Benefits:**

- **Fault isolation**: One component failure doesn't cascade
- **Independent scaling**: Each component scales independently
- **Easy extension**: Add new handlers without changing existing ones
- **Observability**: Each integration point is traceable

**Trade-offs:**

- **Eventual consistency**: Small delay between SES receipt and Gmail delivery
- **Complexity**: More components to manage and monitor
- **Debugging**: Distributed traces required to follow message flow

### OAuth Token Refresh Strategy

**Challenge**: Refresh tokens can stop working (after 7 days in Google's testing mode, or when revoked), and Google does not say when

**Solution**: Detect rejection, queue mail and retry

**Architecture:**

1. **Automatic retry queueing**: Lambda detects a rejected token and queues mail for retry
2. **Alerting**: The retry queue depth alarm fires on the first queued message, and the hourly canary fails
3. **Manual refresh**: Administrator runs script to get new token
4. **Automatic replay**: Script triggers Step Function to process retry queue. It stops if the new token is rejected too

**Benefits:**

- Zero data loss (messages queued during expiration)
- Automatic recovery (no manual message replay)

**Production mode**: Move to production OAuth to eliminate 7-day expiration

### Canary Monitoring Architecture

**Challenge**: Detect email pipeline failures before users report them

**Solution**: Automated end-to-end testing with hourly canary emails

**Architecture:**

```text
┌─────────────────────────────────────────────────────────────────┐
│  Canary Monitoring Pipeline (Hourly)                           │
│                                                                  │
│  EventBridge (hourly) ──┐                                       │
│                         │                                        │
│  ┌──────────────────────▼─────────────────┐                     │
│  │ Canary Sender Lambda                   │                     │
│  │ - Validate DNS (MX/SPF/DMARC/MTA-STS) │                     │
│  │ - Send via SES SendRawEmail API       │                     │
│  │ - Write tracking record (status=sent)  │                     │
│  └──────────────────┬─────────────────────┘                     │
│                     │                                            │
│                     v                                            │
│           SES → S3 → SNS → SQS → Router → Gmail                 │
│           (full email pipeline - same as regular emails)        │
│                     │                                            │
│                     v                                            │
│  ┌──────────────────────────────────────────┐                   │
│  │ Gmail Forwarder Lambda                   │                   │
│  │ - Detect X-Canary-ID header              │                   │
│  │ - Update tracking: status=completed      │                   │
│  │ - Record gmail_message_id & completed_at │                   │
│  └──────────────────────────────────────────┘                   │
│                                                                  │
│  EventBridge (hourly) ──┐                                       │
│                         │                                        │
│  ┌──────────────────────▼─────────────────┐                     │
│  │ Canary Monitor Step Function            │                     │
│  │ 1. Invoke canary sender                 │                     │
│  │ 2. Wait 90 seconds                      │                     │
│  │ 3. Query DynamoDB for completion        │                     │
│  │ 4. Check status: completed/failed/sent  │                     │
│  │ 5. Publish CloudWatch metrics           │                     │
│  └──────────────────┬─────────────────────┘                     │
│                     │                                            │
│                     v                                            │
│  ┌──────────────────────────────────────┐                       │
│  │ CloudWatch Metrics & Alarms           │                       │
│  │ - CanarySuccess / CanaryFailure       │                       │
│  │ - CanaryProcessingTime                │                       │
│  │ - CanaryMonitorErrors                 │                       │
│  │ - Dashboard widgets (4)               │                       │
│  │ - Alarms → SNS notifications          │                       │
│  └───────────────────────────────────────┘                       │
│                                                                  │
└─────────────────────────────────────────────────────────────────┘
```

**Components:**

1. **Canary Sender Lambda** (`canary_sender.py`)
   - **Function**: `ses-mail-canary-sender-{env}`
   - **Trigger**: EventBridge hourly schedule
   - **Runtime**: Python 3.12, 128 MB, 2 min timeout
   - **DNS Validation**: Checks MX, SPF, DMARC, MTA-STS records before sending
   - **Email Path**: Uses SES SendRawEmail API to send TO own domain (same path as external senders)
   - **Tracking**: Writes DynamoDB record with status='sent', ses_message_id, dns_validation results
   - **Canary Email Address**: `ses-canary-{env}@{domain}` (configured as routing rule)

2. **Canary Monitor Step Function** (`canary-monitor.yaml`)
   - **State Machine**: `ses-mail-canary-monitor-{env}`
   - **Trigger**: EventBridge hourly schedule (retries disabled to prevent duplicate tests)
   - **Query Language**: JSONata (not JSONPath)
   - **Workflow**:
     1. Invoke canary sender Lambda
     2. Wait 90 seconds (typical pipeline latency: 5-10s, margin for delays)
     3. Query DynamoDB for completion record
     4. Route by status:
        - `completed` → Extract gmail_message_id, calculate processing_time → Publish CanarySuccess
        - `failed` → Extract error_message → Publish CanaryFailure
        - `sent` (incomplete) → Publish CanaryMonitorErrors (pipeline too slow)
        - Missing record → Publish CanaryMonitorErrors (tracking write failed)
     5. Error handling: Catch Lambda invocation failures, DynamoDB errors → Publish CanaryMonitorErrors

3. **DynamoDB Tracking Schema**
   - **Table**: `ses-mail-email-routing-{env}` (single-table design)
   - **PK Pattern**: `CANARY#{canary_id}` (e.g., `CANARY#canary-2026-01-08T14:00:00Z`)
   - **SK**: `TRACKING#v1`
   - **Entity Type**: `CANARY_TRACKING`
   - **TTL**: 10 minutes (records auto-deleted after test completes)
   - **Attributes by Status**:
     - status='sent' (initial): canary_id, status, sent_at, ses_message_id, dns_validation
     - status='completed' (success): +completed_at, +gmail_message_id
     - status='failed' (error): +completed_at, +error_message

4. **Gmail Forwarder Canary Detection**
   - **Header Check**: Detects `X-Canary-ID` custom header in incoming email
   - **Completion Update**: Updates DynamoDB tracking record to status='completed'
   - **Metrics**: Records gmail_message_id and completed_at timestamp
   - **Error Handling**: On Gmail API failure, updates to status='failed' with error_message

5. **CloudWatch Monitoring**
   - **Metrics Namespace**: `SESMail/{environment}`
   - **Metrics Published**:
     - `CanarySuccess` (Count): Test passed, email delivered to Gmail
     - `CanaryFailure` (Count): Test failed, error in pipeline
     - `CanaryProcessingTime` (Seconds): End-to-end latency (sent_at → completed_at)
     - `CanaryMonitorErrors` (Count): Monitoring system issues (DynamoDB errors, missing records, incomplete after 90s)
   - **Dashboard Section**: "Canary Monitoring" (4 widgets showing test results, processing time, SF executions, success rate)
   - **Alarms** (3 total):
     - `canary_failure_detected`: Alert on ANY canary failure (threshold: 0, period: 1 hour, evaluation_periods: 1)
     - `canary_monitor_errors`: Alert on monitoring system errors (threshold: 0)
     - `canary_monitor_stepfunction_failed`: Alert on Step Function execution failures (threshold: 0)
     - All use `evaluation_periods=1` to catch transient issues during bedding-in period

**Benefits:**

- **Proactive Failure Detection**: Catch pipeline issues before users report them
- **End-to-End Validation**: Tests full path from SES → S3 → Router → Gmail (same as real emails)
- **DNS Health Monitoring**: Validates MX, SPF, DMARC, MTA-STS records hourly
- **Latency Tracking**: Measures processing time to detect performance degradation
- **Automated Alerting**: SNS notifications on failures (Pushover, email, SMS)
- **Zero User Impact**: Canary emails automatically marked as read in Gmail (not implemented yet - future enhancement)

**Design Decisions:**

**Why hourly frequency?**

- Balances detection speed with cost/noise
- Catches issues within ~30 minutes on average
- Avoids SES rate limits and quota consumption

**Why 90-second wait?**

- Typical pipeline latency: 5-10 seconds
- Provides margin for: SES delays, Router cold starts, Gmail API latency
- Alerts if processing takes longer (potential performance issue)

**Why separate sender and monitor?**

- **Sender**: Simple, focused on email delivery
- **Monitor**: Complex orchestration (wait, query, metrics, routing)
- Easier to test and debug independently
- Sender can be triggered standalone for testing

**Why write tracking record after sending?**

- Captures ses_message_id from send operation
- Status='sent' allows monitor to detect "email stuck in pipeline" vs "sender failed"
- Step Function can differentiate between send failures and pipeline failures

**Why TTL of 10 minutes?**

- Canary records only valuable during test execution (90 seconds)
- TTL cleanup prevents table bloat
- 10 minutes provides buffer for debugging if needed

**Why use SES SendRawEmail instead of SMTP?**

- **SMTP limitation**: Can't send TO own domain without routing loop
- **SendRawEmail**: Sends outbound via SMTP (validates SPF/DMARC/DKIM), delivers inbound via MX records
- **Full validation**: Tests both outbound SMTP path AND inbound MX/receipt rules

**Why JSONata instead of JSONPath?**

- JSONata supports complex transformations and calculations
- Enables processing_time calculation: `($toMillis(completed_at) - $toMillis(sent_at)) / 1000`
- Better error handling with `$exists()` conditionals

**Cost Estimate (10,000 canary tests/month):**

- Lambda invocations: 20,000 (sender + monitor) × $0.20/million = **$0.004**
- Lambda duration: 20,000 × 500ms × $0.0000166667/GB-sec × 0.128GB = **$0.02**
- Step Functions: 10,000 executions × $0.025/1000 = **$0.25**
- DynamoDB: 30,000 operations (write, read, TTL delete) × $1.25/million = **$0.04**
- CloudWatch alarms: 3 alarms = **$0** (within free tier of 10)
- SES canary emails: 10,000 × $0.10/1000 = **$1.00** (outbound only, inbound free)
- SNS notifications: Variable (depends on alarm frequency)

**Total: ~$1.30/month** (primarily SES sends and Step Functions)

**Monitoring the Canary System:**

**Health Checks:**

1. Step Function executions succeed hourly
2. CanarySuccess metric published hourly
3. Processing time remains under 30 seconds (typical: 5-10s)
4. No CanaryMonitorErrors metric spikes

**Troubleshooting:**

- Lambda logs: `/aws/lambda/ses-mail-canary-sender-{env}`, `/aws/lambda/ses-mail-gmail-forwarder-{env}`
- Step Function logs: `/aws/states/ses-mail-canary-monitor-{env}`
- X-Ray traces: Filter by annotation `canary_id=canary-*`
- DynamoDB query: Check tracking record status

**Future Enhancements:**

1. Auto-mark canary emails as read in Gmail (prevent inbox clutter)
2. Multi-region canary tests (validate DNS globally)
3. Canary email with attachments (test S3 large object handling)
4. Canary email with specific spam/virus characteristics (test security verdicts)

## AWS Integrations

### AWS Service Catalog AppRegistry

**Purpose**: Register application for myApplications visibility

**Application:** `ses-mail-{env}`

**Configuration:**

- Application tagged with: `Application=ses-mail-{env}`
- All resources auto-tagged via Terraform default_tags
- AppRegistry discovers resources by tag

**Benefits:**

- Unified application view in AWS Console
- Cost tracking at application level
- Resource grouping and management
- Application health monitoring

**Access:**

```bash
cd terraform/environments/test
terraform output myapplications_url
# Or: AWS Console → Systems Manager → AppManager → Applications
```

### AWS Resource Groups

**Resource Group:** `ses-mail-{env}`

**Tags:**

- `Project`: ses-mail
- `ManagedBy`: terraform
- `Environment`: test or prod
- `Application`: ses-mail-{env}

**Benefits:**

- View all resources in one place
- Cost allocation by environment
- Bulk operations on tagged resources
- Resource inventory

### AWS Group Lifecycle Events (GLE)

**Purpose**: Sync tags across resources for AppRegistry

**Configuration:**

- Enable GLE at account level
- Optional for AppRegistry (works without it)
- Tag sync Lambda triggered on resource changes

**Note**: Auto-enablement via Terraform doesn't work yet - enable manually.

## Security Architecture

### Encryption

**At Rest:**

- S3: AES256 server-side encryption
- DynamoDB: AWS-managed encryption
- SMTP credentials: KMS customer-managed key
- SSM parameters: KMS encryption (SecureString)

**In Transit:**

- TLS 1.2+ for all AWS service communication
- Gmail API: HTTPS only
- SMTP: STARTTLS (port 587) or TLS (port 465)

### IAM Least Privilege

**Lambda Execution Roles:**

1. **Router Lambda**:
   - `dynamodb:GetItem` on routing table only
   - `sqs:SendMessage` to the router DLQ only
   - `logs:*` for CloudWatch Logs
   - `xray:*` for tracing

2. **Gmail Forwarder Lambda**:
   - `s3:GetObject`, `s3:DeleteObject` on email bucket only
   - `ssm:GetParameter` on OAuth parameters only
   - `kms:Decrypt` for SecureString parameters
   - `sqs:SendMessage` to retry queue only
   - `sqs:DeleteMessage`, `sqs:ReceiveMessage` from handler queue

3. **Credential Manager Lambda**:
   - `iam:CreateUser`, `iam:CreateAccessKey`, `iam:PutUserPolicy` (scoped to ses-smtp-user-* pattern)
   - `iam:DeleteUser`, `iam:DeleteAccessKey`, `iam:DeleteUserPolicy`
   - `dynamodb:UpdateItem` on routing table
   - `kms:Encrypt`, `kms:Decrypt` on SMTP credential key

**Service Roles:**

- EventBridge Pipes: Poll SQS, invoke Lambda, publish to Event Bus
- SES: Write to S3, publish to SNS
- Step Functions: Invoke Lambda, publish CloudWatch metrics

### SMTP Email Restrictions

**IAM Policy Pattern:**

Each SMTP IAM user has inline policy restricting `ses:SendEmail` and `ses:SendRawEmail` to specific From addresses:

```json
{
  "Version": "2012-10-17",
  "Statement": [{
    "Effect": "Allow",
    "Action": ["ses:SendEmail", "ses:SendRawEmail"],
    "Resource": "*",
    "Condition": {
      "StringLike": {
        "ses:FromAddress": [
          "app@example.com",
          "notifications@example.com"
        ]
      }
    }
  }]
}
```

**Benefits:**

- Prevents credential misuse for spoofing
- Limits blast radius if credentials compromised
- Enforces application-specific From addresses

### KMS Key Management

**SMTP Credential Encryption Key:**

- Alias: `alias/ses-mail-smtp-credentials-{env}`
- Type: Customer-managed symmetric key
- Rotation: Enabled (automatic annual rotation)
- Key policy: Only credential manager Lambda can encrypt/decrypt

**Benefits:**

- Credentials encrypted at rest in DynamoDB
- Audit trail via CloudTrail
- Separation of duties (different key per environment)

## Performance & Scalability

### Concurrency and Scaling

**Lambda:**

- Concurrent executions: 1000 (account default, can request increase)
- Each function scales independently
- Reserved concurrency: Not configured (use unreserved pool)

**SQS:**

- No throughput limits
- Long polling reduces empty receives
- Batching: EventBridge Pipes processes messages individually

**DynamoDB:**

- PAY_PER_REQUEST: Auto-scales to workload
- No provisioned capacity to manage
- Sub-10ms read latency (GetItem)

**EventBridge:**

- Soft limit: 2400 requests/second per Event Bus
- Can request increase if needed

### Latency Optimization

**Techniques:**

1. **Long Polling (SQS)**: Reduces receive latency from ~1s to <100ms
2. **EventBridge Pipes**: Managed polling eliminates cold starts
3. **Lambda Memory**: 128 MB standard allocation, 1024 MB for the Gmail forwarder
4. **DynamoDB Single-Item Queries**: GetItem vs. Scan
5. **S3 Transfer Acceleration**: Not enabled (not needed for single-region)

**Latency Breakdown:**

| Component | Typical Latency |
| ----------- | ---------------- |
| SES → S3 | <500ms |
| SNS → SQS | <200ms |
| SQS → EventBridge Pipes | <1s (long polling) |
| Router Lambda | 50-200ms |
| EventBridge Event Bus | <100ms |
| SQS → Gmail Forwarder Lambda | <1s |
| Gmail API Import | 1-2s |
| **Total** | **5-10s** |

### Cost Optimization

**Strategies:**

1. **PAY_PER_REQUEST DynamoDB**: No idle capacity costs
2. **S3 Lifecycle**: Delete emails after 7 days
3. **Lambda Memory**: 128 MB, except the Gmail forwarder (1024 MB, to hold large emails)
4. **CloudWatch Log Retention**: 30 days, or 120 for the router and Gmail forwarder (not indefinite)
5. **X-Ray Sampling**: 1% (not 100%)
6. **SQS Long Polling**: Reduces API calls

**Cost Breakdown (Estimate for 10,000 emails/month):**

| Service | Monthly Cost |
| --------- | ------------- |
| SES Receiving | $0 (1,000 free, then $0.10/1000) |
| S3 Storage | <$1 (temporary, 7-day lifecycle) |
| Lambda | <$2 (mostly within free tier) |
| DynamoDB | <$1 (PAY_PER_REQUEST, low traffic) |
| EventBridge | <$1 |
| SQS | <$1 (long polling reduces requests) |
| CloudWatch | $2-5 (logs and metrics) |
| **Total** | **~$10/month** |

**Cost Scaling (estimated):**

| Email Volume | Estimated Monthly Cost |
| -------------- | ---------------------- |
| 10K emails/month | ~$10/month |
| 100K emails/month | ~$50-75/month |
| 500K emails/month | ~$200-250/month |
| 1M emails/month | ~$400-500/month |

**Note**: Costs scale approximately linearly with email volume. The main cost drivers at scale are:

- Lambda invocations and execution time
- S3 storage (mitigated by 7-day lifecycle)
- CloudWatch Logs (consider adjusting retention at high volumes)
- EventBridge events

**Cost optimization at scale**: Enable CloudWatch Logs retention policies, increase Lambda memory (faster = cheaper), use S3 Intelligent-Tiering if emails are retained longer.

### Multi-Environment Strategy

**Deployment Modes:**

1. **Separate AWS Accounts** (Recommended):
   - Complete isolation
   - Independent SES rulesets
   - Separate billing
   - No deployment order constraints

2. **Shared AWS Account**:
   - Single SES ruleset (AWS limitation)
   - Test joins prod's ruleset via `join_existing_deployment`
   - Must deploy prod first, then test
   - Shared billing (use tags for cost allocation)

**Environment Isolation:**

Even in shared account mode:

- Separate S3 buckets
- Separate DynamoDB tables
- Separate Lambda functions
- Separate SQS queues
- Environment-specific naming: `{resource}-{env}`

**State Management:**

- Terraform state: S3 bucket `terraform-state-{account-id}`
- State key: `ses-mail/{env}.tfstate`
- Backend locking: S3 native locking (no DynamoDB)

## Further Reading

- [Setup Guide](SETUP.md) - First-time deployment
- [Operations Guide](OPERATIONS.md) - Day-to-day management
- [Development Guide](DEVELOPMENT.md) - Testing and contributing
- [Terraform Module README](../terraform/modules/ses-mail/README.md) - Infrastructure details
