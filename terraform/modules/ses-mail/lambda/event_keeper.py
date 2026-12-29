"""
SES Event Keeper Lambda Function

Stores, for every email the router handles, the few fields that jmail will need
to receive that email again later. The raw email does not record them: SES's own
verdicts and the full list of recipients are only in the event.

Triggered by SQS messages holding the router's events from the EventBridge Event
Bus. It runs beside the handlers, so a failure here cannot affect mail delivery.

The event holds addresses, headers and the subject. Never log any of it except
the SES message ID, and never store more than build_record() returns.
"""

import json
import os
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

import boto3
from aws_lambda_powertools import Logger

# Configure structured JSON logging
logger = Logger(service="ses-mail-event-keeper")

# Environment configuration
EMAIL_BUCKET = os.environ.get('EMAIL_BUCKET')

# Also in the IAM policy in event-keeper.tf
KEY_PREFIX = 'jmail-events/'

# Raise this if the stored fields change, so that a reader can tell them apart.
# The router sends jmail the same fields, so change build_jmail_block() there too.
RECORD_VERSION = 1

VERDICTS = ('spf', 'dkim', 'dmarc', 'spam', 'virus')

# Initialize AWS clients
s3 = boto3.client('s3')

from aws_xray_sdk.core import patch_all
patch_all()


def lambda_handler(event, context):
    """
    Lambda handler for storing the router's events.

    Args:
        event: SQS event, with one router event in each message body
        context: Lambda context object

    Returns:
        dict: Response with batch item failures for SQS partial batch processing
    """
    batch_item_failures = []

    for record in event.get('Records', []):
        sqs_message_id = record.get('messageId')
        ses_message_id = 'unknown'
        try:
            detail = json.loads(record['body'])['detail']
            ses_message_id = detail.get('originalMessageId', 'unknown')
            keep_event(detail)
            logger.info("Kept event", extra={"messageId": ses_message_id})
        except Exception:
            logger.exception("Error keeping event", extra={
                "messageId": ses_message_id,
                "sqsMessageId": sqs_message_id
            })
            batch_item_failures.append({'itemIdentifier': sqs_message_id})

    return {'batchItemFailures': batch_item_failures}


def keep_event(detail: Dict[str, Any]) -> None:
    """
    Store the record for one router event.

    The key depends only on the email, so a repeat overwrites the same object.

    Args:
        detail: Detail of the router's event
    """
    record = build_record(detail)
    s3.put_object(
        Bucket=EMAIL_BUCKET,
        Key=object_key(record),
        Body=json.dumps(record).encode('utf-8'),
        ContentType='application/json'
    )


def build_record(detail: Dict[str, Any]) -> Dict[str, Any]:
    """
    Pick out the fields to store. Everything else in the event is left behind.

    Args:
        detail: Detail of the router's event

    Returns:
        dict: The record

    Raises:
        Exception: If a field that every email has is missing or empty
    """
    mail = detail['ses']['mail']
    receipt = detail['ses']['receipt']

    return {
        'version': RECORD_VERSION,
        'sesMessageId': required(mail, 'messageId'),
        'receivedAt': required(mail, 'timestamp'),
        'recipients': required(receipt, 'recipients'),
        'verdicts': {
            name: required(required(receipt, f'{name}Verdict'), 'status') for name in VERDICTS
        },
        # SES only gives the policy when DMARC failed
        'dmarcPolicy': receipt.get('dmarcPolicy'),
        'canaryId': extract_canary_id(detail),
    }


def required(values: Dict[str, Any], name: str) -> Any:
    """
    Return a field, or raise if it is missing or empty.

    The error names only the field, as the values may be addresses.
    """
    value = values.get(name)
    if not value:
        raise ValueError(f"Event has no {name}")
    return value


def extract_canary_id(detail: Dict[str, Any]) -> Optional[str]:
    """
    Return the canary ID, or None if this is not a canary email.

    Anyone can send the header, so it only counts if a routing rule marked as
    the canary's matched, as in the Gmail forwarder.
    """
    targets: List[Dict[str, Any]] = [
        target for action in detail['actions'].values() for target in action['targets']
    ]
    if not any((target.get('metadata') or {}).get('canary') for target in targets):
        return None

    for header in detail['ses']['mail'].get('headers', []):
        if header.get('name', '').lower() == 'x-canary-id':
            return header.get('value') or None
    return None


def object_key(record: Dict[str, Any]) -> str:
    """Return the S3 key, grouped by the UTC day the email was received."""
    received = datetime.fromisoformat(record['receivedAt']).astimezone(timezone.utc)
    return f"{KEY_PREFIX}{received:%Y-%m-%d}/{record['sesMessageId']}.json"
