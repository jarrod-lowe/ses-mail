"""
SES Email Router Enrichment Lambda Function

This Lambda function enriches SES email events with routing decisions by:
1. Receiving SES events from SNS topic
2. Performing hierarchical DynamoDB lookups for routing rules
3. Normalizing email addresses (removing +tag for plus addressing)
4. Analysing DMARC and security headers from SES receipt
5. Publishing enriched events to EventBridge Event Bus for handler dispatch

Invoked by SNS topic subscription (preserves X-Ray tracing context).

Any failure raises, so that Lambda retries the event and then sends it to the
dead-letter queue. An email must never be reported as routed when it was not.
"""

import json
import os
import time
from typing import Dict, Any, List, Optional, Tuple

import boto3
from botocore.exceptions import ClientError
from aws_lambda_powertools import Logger

# Configure structured JSON logging
logger = Logger(service="ses-mail-router-enrichment")

# Environment configuration
DYNAMODB_TABLE_NAME = os.environ.get('DYNAMODB_TABLE_NAME')
ENVIRONMENT = os.environ.get('ENVIRONMENT', 'unknown')
METRICS_ENABLED = os.environ.get('METRICS_ENABLED', 'true').lower() == 'true'
JMAP_ENABLED = os.environ.get('JMAP_ENABLED', 'false').lower() == 'true'
JMAIL_ENABLED = os.environ.get('JMAIL_ENABLED', 'false').lower() == 'true'
EVENT_BUS_NAME = f"ses-mail-email-routing-{ENVIRONMENT}"

# Actions a routing rule may use. 'spam' and 'silent-drop' are not here: the
# router decides those itself from the SES verdicts, and no handler acts on them.
RULE_ACTIONS = {'store', 'forward-to-gmail', 'deliver-to-jmap', 'deliver-to-jmail', 'bounce'}

# Version of the fields sent to jmail. The event keeper stores the same fields, so
# change both together: RECORD_VERSION and build_record() in event_keeper.py.
JMAIL_VERSION = 1
JMAIL_VERDICTS = ('spf', 'dkim', 'dmarc', 'spam', 'virus')

# PutEvents can reject single entries. Total backoff must fit the Lambda timeout.
PUBLISH_ATTEMPTS = 3
PUBLISH_BACKOFF_SECONDS = 0.5

# S3 tag value for empty/missing fields
# Must only contain AWS S3 allowed characters: a-z, A-Z, 0-9, space, +-=._:/@
TAG_EMPTY_VALUE = "EMPTY"

# Initialize AWS clients
dynamodb = boto3.client('dynamodb')
cloudwatch = boto3.client('cloudwatch')
eventbridge = boto3.client('events')
ssm = boto3.client('ssm')
s3 = boto3.client('s3')

from aws_xray_sdk.core import xray_recorder
from aws_xray_sdk.core import patch_all
patch_all()

# Cache for integration test token (loaded once at cold start in test environment)
_integration_test_token = None


def _load_integration_test_token() -> Optional[str]:
    """
    Load integration test bypass token from SSM Parameter Store.
    Cached for Lambda lifetime.

    Returns:
        str: Token value or None if not available
    """
    global _integration_test_token

    if _integration_test_token is not None:
        return _integration_test_token

    try:
        parameter_name = f'/ses-mail/{ENVIRONMENT}/integration-test-token'
        response = ssm.get_parameter(Name=parameter_name, WithDecryption=True)
        _integration_test_token = response['Parameter']['Value']
        logger.info("Loaded integration test token from SSM")
        return _integration_test_token
    except Exception as e:
        logger.error("Failed to load integration test token", extra={"error": str(e)})
        return None


def extract_s3_info(ses_message: Dict[str, Any]) -> Tuple[Optional[str], Optional[str]]:
    """
    Extract S3 bucket and object key from SES receipt action.

    Args:
        ses_message: SES event message

    Returns:
        Tuple of (bucket_name, object_key) or (None, None) if not found
    """
    try:
        action = ses_message.get('receipt', {}).get('action', {})
        if action.get('type') == 'S3':
            bucket = action.get('bucketName')
            key = action.get('objectKey')
            if bucket and key:
                return bucket, key
    except Exception as e:
        logger.warning("Failed to extract S3 info", extra={"error": str(e)})
    return None, None


def sanitize_tag_value(value: Any, max_length: int = 256) -> str:
    """
    Sanitize value for AWS S3 tag compliance.
    Allowed characters: a-z, A-Z, 0-9, space, + - = . _ : / @

    Args:
        value: Value to sanitize (converted to string)
        max_length: Maximum allowed length (AWS limit: 256 chars)

    Returns:
        Sanitized string value safe for S3 tags
    """
    if value is None:
        return TAG_EMPTY_VALUE

    # Convert to string
    value_str = str(value)
    if not value_str:
        return TAG_EMPTY_VALUE

    # Define allowed characters
    allowed_chars = set('abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789 +-=._:/@')

    # Filter to only allowed characters, replace invalid with underscore
    sanitized = ''.join(c if c in allowed_chars else '_' for c in value_str)

    # Collapse multiple consecutive underscores/spaces
    import re
    sanitized = re.sub(r'[_\s]+', '_', sanitized)
    sanitized = sanitized.strip('_').strip()

    # Truncate to max_length
    if len(sanitized) > max_length:
        sanitized = sanitized[:max_length-3] + "..."

    return sanitized or TAG_EMPTY_VALUE


def tag_s3_object(bucket: str, key: str, routing_tags: Dict[str, str]) -> None:
    """
    Apply routing metadata tags to S3 object.

    Note: S3 objects created by SES have no tags by default, so we don't need
    to merge with existing tags - just set our tags directly.

    Args:
        bucket: S3 bucket name
        key: S3 object key
        routing_tags: Dictionary of routing metadata tags (already sanitized)

    Raises:
        ClientError: If S3 API call fails (except NoSuchKey which is handled)
    """
    try:
        # Convert to S3 TagSet format
        tag_set = [{'Key': k, 'Value': v} for k, v in routing_tags.items()]

        # Apply tags directly (no need to get existing tags first)
        s3.put_object_tagging(
            Bucket=bucket,
            Key=key,
            Tagging={'TagSet': tag_set}
        )

        logger.info("Successfully tagged S3 object", extra={
            "bucket": bucket,
            "key": key,
            "tagCount": len(tag_set)
        })

    except ClientError as e:
        error_code = e.response.get('Error', {}).get('Code')

        # Log and re-raise all S3 errors
        logger.error("S3 tagging failed", extra={
            "bucket": bucket,
            "key": key,
            "errorCode": error_code,
            "error": str(e)
        })
        raise


def publish_spam_metrics(spam_counts: Dict[str, int]) -> None:
    """
    Publish CloudWatch metrics for security verdict detection.

    Metrics published:
    - SpamDetected: Spam emails (silent dropped)
    - VirusDetected: Virus emails (silent dropped)
    - DmarcRejectDetected: DMARC policy=reject emails (silent dropped)
    - AuthFailDetected: DKIM/SPF failures (bounced to notify sender)

    Args:
        spam_counts: Dictionary with counts for each security verdict reason
    """
    if not METRICS_ENABLED:
        return

    try:
        metric_data = []

        for reason, count in spam_counts.items():
            if count > 0:
                # Map reason to metric name
                metric_name = {
                    'spam': 'SpamDetected',
                    'virus': 'VirusDetected',
                    'dmarc-reject': 'DmarcRejectDetected',
                    'auth-fail': 'AuthFailDetected'
                }.get(reason, 'SpamDetected')

                metric_data.append({
                    'MetricName': metric_name,
                    'Value': count,
                    'Unit': 'Count',
                    'StorageResolution': 60
                })

        if metric_data:
            cloudwatch.put_metric_data(
                Namespace=f'SESMail/{ENVIRONMENT}',
                MetricData=metric_data
            )
            logger.info("Published security verdict metrics", extra={"metrics": spam_counts})
    except Exception as e:
        # Don't fail the lambda if metrics publishing fails
        logger.exception("Error publishing security verdict metrics", extra={"error": str(e)})


def publish_s3_tagging_failure_metric() -> None:
    """Publish CloudWatch metric when S3 tagging fails."""
    if not METRICS_ENABLED:
        return

    try:
        cloudwatch.put_metric_data(
            Namespace=f'SESMail/{ENVIRONMENT}',
            MetricData=[{
                'MetricName': 'S3TaggingFailures',
                'Value': 1,
                'Unit': 'Count',
                'StorageResolution': 60
            }]
        )
    except Exception as e:
        logger.exception("Error publishing S3 tagging failure metric", extra={"error": str(e)})


def publish_no_rule_matched_metric() -> None:
    """
    Publish CloudWatch metric when no routing rule matches a recipient.

    Counted once per recipient per attempt, so a retried event counts again.
    """
    if not METRICS_ENABLED:
        return

    try:
        cloudwatch.put_metric_data(
            Namespace=f'SESMail/{ENVIRONMENT}',
            MetricData=[{
                'MetricName': 'NoRuleMatched',
                'Value': 1,
                'Unit': 'Count',
                'StorageResolution': 60
            }]
        )
    except Exception as e:
        logger.exception("Error publishing no rule matched metric", extra={"error": str(e)})


def publish_events(entries: List[Dict[str, Any]]) -> Tuple[List[Dict[str, Any]], Optional[Exception]]:
    """
    Publish entries to EventBridge, retrying only the ones it rejects.

    The error is returned rather than raised so that the caller can publish
    metrics for the entries that were accepted.

    Args:
        entries: PutEvents entries

    Returns:
        Tuple of (accepted entries, error or None if all were accepted)
    """
    accepted = []
    pending = entries

    for attempt in range(PUBLISH_ATTEMPTS):
        if attempt:
            time.sleep(PUBLISH_BACKOFF_SECONDS * 2 ** (attempt - 1))

        try:
            response = eventbridge.put_events(Entries=pending)
        except Exception as e:
            logger.exception("Error publishing events to EventBridge", extra={
                "error": str(e),
                "eventCount": len(pending)
            })
            return accepted, e

        if not response.get('FailedEntryCount', 0):
            return accepted + pending, None

        # Results are in the same order as the entries sent
        results = response.get('Entries', [])
        if len(results) != len(pending):
            return accepted, RuntimeError("EventBridge did not say which events it rejected")

        rejected = []
        for entry, result in zip(pending, results):
            if result.get('EventId'):
                accepted.append(entry)
            else:
                logger.error("EventBridge entry error", extra={
                    "errorCode": result.get('ErrorCode'),
                    "errorMessage": result.get('ErrorMessage', 'No message'),
                    "attempt": attempt + 1
                })
                rejected.append(entry)
        pending = rejected

        if not pending:
            return accepted, None

    return accepted, RuntimeError(f"EventBridge rejected {len(pending)} event(s) after {PUBLISH_ATTEMPTS} attempts")


def lambda_handler(event, context):
    """
    Lambda handler for enriching SES email events with routing decisions.

    This function is invoked by SNS when SES receives an email.
    It processes the SES event, determines routing actions, and publishes
    enriched events to EventBridge Event Bus for handler dispatch.

    Args:
        event: SNS event containing SES message
        context: Lambda context object

    Returns:
        dict: Success response

    Raises:
        Exception: If any record could not be processed or published
    """
    logger.info("Received SNS event for enrichment", extra={"event": event})

    if not DYNAMODB_TABLE_NAME:
        raise ValueError("DYNAMODB_TABLE_NAME environment variable must be set")

    failure_count = 0
    processing_error = None
    events_to_publish = []

    # SNS sends events as Records array
    for record in event.get('Records', []):
        if record.get('EventSource') != 'aws:sns':
            logger.warning("Skipping non-SNS record", extra={"eventSource": record.get('EventSource')})
            continue

        ses_message_id = 'unknown'
        try:
            # Extract SES message from SNS
            sns_message = json.loads(record['Sns']['Message'])
            ses_message_id = sns_message.get('mail', {}).get('messageId', 'unknown')

            logger.info("Processing SES message", extra={"messageId": ses_message_id})

            # Determine routing actions for all recipients
            routing_results = decide_action(sns_message)

            # Aggregate actions by type
            actions = {
                "store": {"count": 0, "targets": []},
                "forward-to-gmail": {"count": 0, "targets": []},
                "deliver-to-jmap": {"count": 0, "targets": []},
                "deliver-to-jmail": {"count": 0, "targets": []},
                "bounce": {"count": 0, "targets": []},
                "spam": {"count": 0, "targets": []},
                "silent-drop": {"count": 0, "targets": []},
            }

            for action_type, dest in routing_results:
                actions[action_type]["count"] += 1
                if dest:
                    actions[action_type]["targets"].append(dest)

            detail = {
                'originalMessageId': ses_message_id,
                'ses': sns_message,
                'actions': actions
            }
            if actions["deliver-to-jmail"]["count"]:
                detail['jmail'] = build_jmail_block(sns_message, actions)

            # Create enriched event for EventBridge
            enriched_event = {
                'Source': 'ses.email.router',
                'DetailType': 'Email Routing Decision',
                'Detail': json.dumps(detail),
                'EventBusName': EVENT_BUS_NAME
            }

            events_to_publish.append(enriched_event)

        except Exception as e:
            logger.exception("Error enriching SNS record", extra={
                "messageId": ses_message_id,
                "error": str(e)
            })
            failure_count += 1
            processing_error = e

    # Raise before publishing anything: Lambda retries the whole event, so an
    # email published now would be delivered again by the retry
    if processing_error:
        publish_metrics(0, failure_count)
        raise RuntimeError(
            f"Failed to process {failure_count} record(s): {type(processing_error).__name__}"
        ) from processing_error

    success_count = 0

    # Publish enriched events to EventBridge Event Bus
    if events_to_publish:
        # Log details of each event being published (shows fields EventBridge rules filter on)
        for event in events_to_publish:
            detail = json.loads(event['Detail'])
            actions = detail.get('actions', {})
            logger.info("Publishing event to EventBridge", extra={
                "messageId": detail.get('originalMessageId', 'unknown'),
                "forward_to_gmail_count": actions.get('forward-to-gmail', {}).get('count', 0),
                "deliver_to_jmail_count": actions.get('deliver-to-jmail', {}).get('count', 0),
                "bounce_count": actions.get('bounce', {}).get('count', 0),
                "store_count": actions.get('store', {}).get('count', 0),
                "spam_count": actions.get('spam', {}).get('count', 0)
            })

        accepted, publish_error = publish_events(events_to_publish)
        success_count = len(accepted)
        failure_count = len(events_to_publish) - success_count

        # Publish security verdict metrics to CloudWatch
        # Aggregate counts by reason from all accepted events
        spam_counts = {'spam': 0, 'virus': 0, 'dmarc-reject': 0, 'auth-fail': 0}
        for event in accepted:
            detail = json.loads(event['Detail'])

            # Count silent drops (silent-drop action)
            silent_drop_targets = detail.get('actions', {}).get('silent-drop', {}).get('targets', [])
            for target_info in silent_drop_targets:
                reason = target_info.get('reason', 'spam')
                spam_counts[reason] = spam_counts.get(reason, 0) + 1

            # Count auth-fail bounces (bounce action with reason=auth-fail)
            bounce_targets = detail.get('actions', {}).get('bounce', {}).get('targets', [])
            for target_info in bounce_targets:
                if target_info.get('reason') == 'auth-fail':
                    spam_counts['auth-fail'] = spam_counts.get('auth-fail', 0) + 1

        publish_spam_metrics(spam_counts)

        if publish_error:
            publish_metrics(success_count, failure_count)
            raise publish_error

        logger.info("Successfully published events to EventBridge", extra={
            "eventCount": success_count
        })

    # Publish custom metrics for success/failure rates
    publish_metrics(success_count, failure_count)

    logger.info("Completed enrichment", extra={
        "successCount": success_count,
        "failureCount": failure_count
    })

    return {
        'statusCode': 200,
        'body': json.dumps({
            'success': success_count,
            'failures': failure_count
        })
    }


def build_jmail_block(ses_message: Dict[str, Any], actions: Dict[str, Any]) -> Dict[str, Any]:
    """
    Pick out the only fields jmail may receive. The rest of the event holds the
    subject and headers, so the rule to jmail's queue passes on just this block.

    A missing field is None, not an error: jmail refuses the event and sets it
    aside, and the email's other actions, such as Gmail, are not held up.

    Args:
        ses_message: SES event message
        actions: Actions for the event, with their targets

    Returns:
        dict: The fields for jmail, in the shape the event keeper stores
    """
    mail = ses_message.get('mail') or {}
    receipt = ses_message.get('receipt') or {}

    return {
        'version': JMAIL_VERSION,
        'sesMessageId': mail.get('messageId'),
        'receivedAt': mail.get('timestamp'),
        # Only the addresses whose rule asks for jmail, each of them once
        'recipients': list(dict.fromkeys(
            target['target'] for target in actions['deliver-to-jmail']['targets'])),
        'verdicts': {
            name: (receipt.get(f'{name}Verdict') or {}).get('status') for name in JMAIL_VERDICTS
        },
        # SES only gives the policy when DMARC failed
        'dmarcPolicy': receipt.get('dmarcPolicy'),
        'canaryId': extract_canary_id(mail, actions),
    }


def extract_canary_id(mail: Dict[str, Any], actions: Dict[str, Any]) -> Optional[str]:
    """
    Return the canary ID, or None if this is not a canary email.

    Anyone can send the header, so it only counts if a routing rule marked as
    the canary's matched, as in the event keeper and the Gmail forwarder.
    """
    targets = [target for action in actions.values() for target in action['targets']]
    if not any((target.get('metadata') or {}).get('canary') for target in targets):
        return None

    for header in mail.get('headers') or []:
        if header.get('name', '').lower() == 'x-canary-id':
            return header.get('value') or None
    return None


def decide_action(ses_message: Dict[str, Any]) -> List[Tuple[str, Optional[Any]]]:
    """
    Decide routing action for a single SES event.

    Args:
        ses_message: SES event message
    Returns:
        List of tuples: [(action, destination), ...]
    """
    subsegment = xray_recorder.begin_subsegment('email_enrichment')
    if subsegment is None:
        raise RuntimeError("Failed to create X-Ray subsegment for enrichment")

    # Extract email metadata for logging
    mail = ses_message.get('mail', {})
    message_id = mail.get('messageId', 'unknown')
    source = mail.get('source', 'unknown')
    subject = extract_subject(ses_message, max_length=64)

    # Extract S3 info for tagging (do this once per message)
    ses_message_s3_bucket, ses_message_s3_key = extract_s3_info(ses_message)

    subsegment.put_annotation('messageId', message_id)
    subsegment.put_annotation('source', source)

    security_verdict = check_spam(ses_message)
    results = []
    counts = {
        "forward-to-gmail": 0,
        "deliver-to-jmap": 0,
        "deliver-to-jmail": 0,
        "store": 0,
        "bounce": 0,
        "silent-drop": 0,
    }

    for target in ses_message["receipt"]["recipients"]:
        # Handle security verdicts
        if security_verdict in ["spam", "virus", "dmarc-reject"]:
            # Route to "silent-drop" action (prevents backscatter)
            results.append(('silent-drop', {"target": target, "reason": security_verdict}))
            # Log routing decision for spam/virus/DMARC-reject emails
            logger.info("Routing decision", extra={
                "messageId": message_id,
                "sender": source,
                "subject": subject,
                "recipient": target,
                "action": "silent-drop",
                "lookupKey": None,
                "target": target,
                "reason": security_verdict
            })
        elif security_verdict == "auth-fail":
            # Route standalone DKIM/SPF failures to bounce (notify sender of misconfiguration)
            results.append(('bounce', {"target": target, "reason": "auth-fail"}))
            # Log routing decision for auth failures
            logger.info("Routing decision", extra={
                "messageId": message_id,
                "sender": source,
                "subject": subject,
                "recipient": target,
                "action": "bounce",
                "lookupKey": None,
                "target": target,
                "reason": "auth-fail"
            })
        else:
            # Normal email - follow routing rules
            actions_list, lookup_key, metadata = get_routing_decision(target)
            if lookup_key is None:
                publish_no_rule_matched_metric()

            # Process each action in the list (multi-action support)
            for action_info in actions_list:
                action_type = action_info['type']
                action_target = action_info.get('target')

                if action_type == 'bounce':
                    results.append((action_type, {"target": target, "reason": "policy", "metadata": metadata}))
                elif action_type == 'deliver-to-jmap':
                    # Include mailboxIds for JMAP delivery
                    mailbox_ids = action_info.get('mailboxIds', ['inbox'])
                    results.append((action_type, {
                        "target": target,
                        "destination": action_target,
                        "mailboxIds": mailbox_ids,
                        "metadata": metadata
                    }))
                else:
                    results.append((action_type, {"target": target, "destination": action_target, "metadata": metadata}))

                # Log routing decision with full context
                logger.info("Routing decision", extra={
                    "messageId": message_id,
                    "sender": source,
                    "subject": subject,
                    "recipient": target,
                    "action": action_type,
                    "lookupKey": lookup_key,
                    "target": action_target if action_type in ('forward-to-gmail', 'deliver-to-jmap') else target,
                    "metadata": metadata
                })

                # Update counts
                if action_type in counts:
                    counts[action_type] += 1
            continue  # Skip the count update below since we already counted

        counts[results[-1][0]] += 1

    # Tag S3 object with routing metadata (non-blocking, best-effort)
    # This happens AFTER routing decisions are made and logged
    if ses_message_s3_bucket and ses_message_s3_key:
        # Collect all recipient addresses (space-separated)
        recipients = ses_message["receipt"]["recipients"]
        all_recipients = ' '.join(recipients)

        # Collect all actions and targets (space-separated, same order as recipients)
        all_actions = []
        all_targets = []
        for action_type, destination_info in results:
            all_actions.append(action_type)
            target_value = destination_info.get('destination') or destination_info.get('target', '')
            all_targets.append(target_value)

        actions_str = ' '.join(all_actions)
        targets_str = ' '.join(all_targets)

        # Create routing tags (all values pre-sanitized)
        # AWS S3 limit: maximum 10 tags per object
        # Current: 6 routing tags + 4 terraform default tags = 10 tags (at limit)
        routing_tags = {
            'messageId': sanitize_tag_value(message_id),
            'sender': sanitize_tag_value(source),
            'subject': sanitize_tag_value(subject),
            'recipient': sanitize_tag_value(all_recipients),
            'action': sanitize_tag_value(actions_str),
            'target': sanitize_tag_value(targets_str),
            # Terraform default tags (for cost accounting)
            'Project': 'ses-mail',
            'ManagedBy': 'terraform',
            'Environment': ENVIRONMENT,
            'Application': f'ses-mail-{ENVIRONMENT}'
        }

        # Tag the S3 object (non-blocking)
        try:
            tag_s3_object(ses_message_s3_bucket, ses_message_s3_key, routing_tags)
        except Exception as tag_error:
            logger.error("Failed to tag S3 object", extra={
                "error": str(tag_error),
                "bucket": ses_message_s3_bucket,
                "key": ses_message_s3_key
            })
            # Don't fail the lambda - tagging is best-effort
            publish_s3_tagging_failure_metric()

    subsegment.put_annotation('recipient_count', len(results))
    for key, value in counts.items():
        subsegment.put_annotation(key.replace('-', '_'), value)
    xray_recorder.end_subsegment()
    return results


def get_routing_decision(recipient: str) -> Tuple[List[Dict[str, Any]], Optional[str], Dict]:
    """
    Determine routing decision for a recipient using hierarchical DynamoDB lookup.

    Lookup order:
    1. Exact match (e.g., user+tag@example.com)
    2. Normalized match (e.g., user@example.com)
    3. Domain wildcard (e.g., *@example.com)
    4. Global wildcard (e.g., *)

    Each level tries the address as received, then in lower case.

    Args:
        recipient: Email address to look up

    Returns:
        tuple: (actions list, lookup key, metadata dict)
               actions list contains dicts like {'type': 'forward-to-gmail', 'target': 'me@gmail.com'}
               lookup key is None only if no rule matched

    Raises:
        Exception: If a lookup fails or the matching rule is malformed
    """
    logger.info("Looking up routing rule for recipient", extra={"recipient": recipient})

    # Generate lookup keys in hierarchical order
    lookup_keys = generate_lookup_keys(recipient)

    # Try each lookup key in order
    for lookup_key in lookup_keys:
        rule = lookup_routing_rule(lookup_key)
        if rule:
            logger.info("Found matching rule", extra={"lookupKey": lookup_key})

            # Check if rule is enabled
            if not rule['enabled']:
                logger.info("Rule is disabled, continuing search", extra={"lookupKey": lookup_key})
                continue

            # Return actions list, lookupKey, and metadata
            return rule['actions'], lookup_key, rule['metadata']

    # No rule found - default to store
    logger.warning("No routing rule found, defaulting to store", extra={"recipient": recipient})
    return [{'type': 'store'}], None, {}

def check_spam(ses_message: Dict[str, Any]) -> Optional[str]:
    """
    Check if the email should be treated specially based on SES receipt verdicts.

    Args:
        ses_message: SES event message
    Returns:
        Optional[str]: Security verdict reason:
            - 'spam': Spam detected → silent drop (prevents backscatter)
            - 'virus': Virus detected → silent drop (prevents malware)
            - 'dmarc-reject': DMARC policy reject → silent drop (honour sender policy)
            - 'auth-fail': DKIM/SPF failure only → bounce (notify sender of misconfiguration)
            - None: Normal email → follow routing rules
    """
    # Skip spam checks for integration test emails
    # Requires secret token in X-Integration-Test-Token header that matches SSM parameter
    expected_token = _load_integration_test_token()
    if expected_token:
        # Look for X-Integration-Test-Token header in email
        headers = ses_message.get('mail', {}).get('headers', [])
        for header in headers:
            if header.get('name', '').lower() == 'x-integration-test-token':
                provided_token = header.get('value', '')
                if provided_token == expected_token:
                    logger.info("Valid integration test token found - skipping spam checks")
                    return None
                else:
                    logger.warning("Invalid integration test token provided")
                    break

    receipt = ses_message['receipt']

    # Check in priority order: virus > spam > DMARC reject > DKIM/SPF failures
    # Virus/spam/DMARC-reject are silent dropped (prevent backscatter)
    # Standalone DKIM/SPF failures are bounced (notify legitimate misconfigured senders)
    if receipt["virusVerdict"]["status"].lower() == "fail":
        return "virus"
    if receipt["spamVerdict"]["status"].lower() == "fail":
        return "spam"
    if receipt["dmarcVerdict"]["status"].lower() == "fail" and receipt.get("dmarcPolicy") == "reject":
        return "dmarc-reject"

    # Standalone DKIM/SPF failures (without spam/virus/DMARC-reject) should bounce
    # This notifies legitimate senders they have misconfigured servers
    if receipt["dkimVerdict"]["status"].lower() == "fail":
        return "auth-fail"
    if receipt["spfVerdict"]["status"].lower() == "fail":
        return "auth-fail"

    return None



def generate_lookup_keys(email_address: str) -> List[str]:
    """
    Generate DynamoDB lookup keys in hierarchical order.

    DynamoDB keys are case-sensitive but email addresses are not, in practice.
    Each level therefore has two keys: the address as received, so that a rule
    saved with capitals still works, then the address in lower case.

    Args:
        email_address: Email address to generate keys for

    Returns:
        list: Lookup keys in order of specificity (most to least specific)
    """
    # 1. Exact match, 2. Normalized match (remove +tag)
    patterns = [email_address, normalize_email_address(email_address)]

    # 3. Domain wildcard
    if '@' in email_address:
        domain = email_address.split('@')[1]
        patterns.append(f"*@{domain}")

    # 4. Global wildcard
    patterns.append("*")

    keys = [f"ROUTE#{variant}" for pattern in patterns for variant in (pattern, pattern.lower())]

    # Remove duplicates, keeping the order
    return list(dict.fromkeys(keys))


def normalize_email_address(email_address: str) -> str:
    """
    Normalize email address by removing +tag (plus addressing).

    Example: user+tag@example.com -> user@example.com

    Args:
        email_address: Email address to normalize

    Returns:
        str: Normalized email address
    """
    if '@' not in email_address:
        return email_address

    local_part, domain = email_address.split('@', 1)

    # Remove +tag from local part
    if '+' in local_part:
        local_part = local_part.split('+')[0]

    return f"{local_part}@{domain}"


def extract_subject(ses_message: Dict[str, Any], max_length: int = 64) -> str:
    """
    Extract and safely truncate email subject from SES message headers.

    Args:
        ses_message: SES event message
        max_length: Maximum characters to return (default 64)

    Returns:
        str: Truncated subject or '(no subject)' if not found
    """
    headers = ses_message.get('mail', {}).get('headers', [])
    for header in headers:
        if header.get('name', '').lower() == 'subject':
            subject = header.get('value', '')
            if subject:
                # Truncate to max_length characters
                return subject[:max_length] if len(subject) > max_length else subject
    return '(no subject)'


def parse_rule_actions(item: Dict[str, Any]) -> List[Dict[str, Any]]:
    """
    Parse and check the actions of a routing rule.

    Error messages must not include values from the rule, as they may be addresses.

    Args:
        item: DynamoDB item, in the new format (actions array) or the old one (action/target)

    Returns:
        list: Actions like {'type': 'forward-to-gmail', 'target': 'me@gmail.com'}

    Raises:
        ValueError: If there are no actions, or one has a missing, unknown or unavailable type
    """
    actions = []
    if 'actions' in item:
        # New format: actions is a list of action objects
        for action_item in item['actions'].get('L', []):
            action_map = action_item.get('M', {})
            action_obj = {'type': action_map.get('type', {}).get('S')}
            if 'target' in action_map:
                action_obj['target'] = action_map['target'].get('S', '')
            # Parse mailboxIds for deliver-to-jmap action
            if 'mailboxIds' in action_map:
                mailbox_ids_list = action_map['mailboxIds'].get('L', [])
                action_obj['mailboxIds'] = [mid.get('S', 'inbox') for mid in mailbox_ids_list]
            actions.append(action_obj)
    else:
        # Old format: convert action/target to actions list (backward compatibility)
        action_obj = {'type': item.get('action', {}).get('S')}
        old_target = item.get('target', {}).get('S', '')
        if old_target:
            action_obj['target'] = old_target
        actions.append(action_obj)

    if not actions:
        raise ValueError("Routing rule has no actions")
    if any(action['type'] not in RULE_ACTIONS for action in actions):
        raise ValueError("Routing rule has a missing or unknown action type")

    # Skip an action that is turned off rather than fail, so that turning it off
    # cannot stop the rule's other actions, such as Gmail. If nothing is left, fail.
    turned_off = set()
    if not JMAP_ENABLED:
        turned_off.add('deliver-to-jmap')
    if not JMAIL_ENABLED:
        turned_off.add('deliver-to-jmail')

    skipped = sorted({action['type'] for action in actions} & turned_off)
    if skipped:
        actions = [action for action in actions if action['type'] not in turned_off]
        if not actions:
            raise ValueError(f"Routing rule only uses {' and '.join(skipped)}, which is turned off here")
        logger.warning("Skipping actions that are turned off here", extra={"skippedActions": skipped})

    return actions


def lookup_routing_rule(route_key: str) -> Optional[Dict[str, Any]]:
    """
    Look up a routing rule in DynamoDB.

    Args:
        route_key: DynamoDB partition key (e.g., "ROUTE#user@example.com")

    Returns:
        dict: Routing rule or None if not found. A disabled rule is only
              {'enabled': False}, as the rest of it is not checked.
              Contains 'actions' list with dicts like {'type': 'forward-to-gmail', 'target': 'me@gmail.com'}

    Raises:
        Exception: If DynamoDB fails or the rule is malformed. Neither may be
                   treated as "no rule", which would misroute the email.
    """
    response = dynamodb.get_item(
        TableName=DYNAMODB_TABLE_NAME,
        Key={
            'PK': {'S': route_key},
            'SK': {'S': 'RULE#v1'}
        },
        ConsistentRead=False  # Eventually consistent reads are cheaper
    )

    if 'Item' not in response:
        return None

    # Convert DynamoDB item to Python dict
    item = response['Item']

    if 'enabled' in item and not isinstance(item['enabled'].get('BOOL'), bool):
        raise ValueError("Routing rule has an 'enabled' value that is not a boolean")
    if 'enabled' in item and not item['enabled']['BOOL']:
        return {'enabled': False}

    metadata = json.loads(item['metadata']['S']) if 'metadata' in item else {}
    if not isinstance(metadata, dict):
        raise ValueError("Routing rule metadata is not a JSON object")

    return {
        'recipient': item.get('recipient', {}).get('S', ''),
        'actions': parse_rule_actions(item),
        'enabled': True,
        'description': item.get('description', {}).get('S', ''),
        'created_at': item.get('created_at', {}).get('S', ''),
        'updated_at': item.get('updated_at', {}).get('S', ''),
        'metadata': metadata
    }


def publish_metrics(success_count: int, failure_count: int) -> None:
    """
    Publish custom CloudWatch metrics for router enrichment success/failure rates.

    Args:
        success_count: Number of successfully enriched messages
        failure_count: Number of messages that could not be processed or published
    """
    if not METRICS_ENABLED:
        return

    try:
        metric_data = []

        if success_count > 0:
            metric_data.append({
                'MetricName': 'RouterEnrichmentSuccess',
                'Value': success_count,
                'Unit': 'Count',
                'StorageResolution': 60
            })

        if failure_count > 0:
            metric_data.append({
                'MetricName': 'RouterEnrichmentFailure',
                'Value': failure_count,
                'Unit': 'Count',
                'StorageResolution': 60
            })

        if metric_data:
            cloudwatch.put_metric_data(
                Namespace=f'SESMail/{ENVIRONMENT}',
                MetricData=metric_data
            )
            logger.info("Published metrics", extra={
                "successCount": success_count,
                "failureCount": failure_count
            })

    except Exception as e:
        # Don't fail the lambda if metrics publishing fails
        logger.exception("Error publishing metrics", extra={"error": str(e)})
