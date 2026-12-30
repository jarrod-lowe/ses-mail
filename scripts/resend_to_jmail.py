#!/usr/bin/env python3
"""
Send jmail the events that EventBridge could not deliver to it.

EventBridge puts those events on ses-mail's jmail dead letter queue (DLQ). This
script sends each one straight to jmail-email's queue, then deletes it from the
DLQ. Fix the cause first. It sends with your permissions, not those of the
EventBridge rule, so a successful run does not prove that the cause is fixed.

It never uses the event bus, as that would reach the event keeper and Gmail too.
Sending an event twice is harmless, as jmail recognises a repeat.

PRIVACY: only counts and AWS error codes are printed, as the events hold
addresses. Only the block of fields meant for jmail is sent.

Usage:
    AWS_PROFILE=ses-mail python3 scripts/resend_to_jmail.py --env test

Exit codes:
    0  every event found was sent and deleted
    1  something was kept, or the script stopped early
"""

import argparse
import json
import logging
import re
import sys
from dataclasses import dataclass
from typing import Any, Dict, List, Optional

try:
    import boto3
    from botocore.exceptions import BotoCoreError, ClientError
except ImportError as e:
    print(f"Missing package: {e.name}. Activate the virtual environment first:", file=sys.stderr)
    print("  source .venv/bin/activate", file=sys.stderr)
    sys.exit(1)

# The router's jmail block (build_jmail_block in router_enrichment.py). Change both together.
BLOCK_FIELDS = {'version', 'sesMessageId', 'receivedAt', 'recipients', 'verdicts', 'dmarcPolicy', 'canaryId'}
VERDICTS = {'spf', 'dkim', 'dmarc', 'spam', 'virus'}

BATCH = 10            # SQS maximum
WAIT_SECONDS = 20     # Long polling, so that an empty reply means an empty queue
HIDDEN_SECONDS = 300  # How long a message that is kept stays hidden


@dataclass
class Counts:
    sent: int = 0
    unreadable: int = 0
    not_deleted: int = 0


def safe_error(error: BaseException) -> str:
    """Describe an error without its message, which may contain private data."""
    if isinstance(error, ClientError):
        code = str(error.response.get('Error', {}).get('Code', ''))
        if re.fullmatch(r'[A-Za-z0-9.]{1,60}', code):
            return code
    return type(error).__name__


def is_block(value: Any) -> bool:
    """Accept only the exact fields, so that nothing else can be sent to jmail."""
    return (isinstance(value, dict) and set(value) == BLOCK_FIELDS
            and isinstance(value['recipients'], list)
            and isinstance(value['verdicts'], dict) and set(value['verdicts']) == VERDICTS)


def read_block(body: str) -> Optional[Dict[str, Any]]:
    """
    Return the jmail block from a DLQ message, or None if it has none.

    EventBridge writes only the block. AWS doesn't document that, so the router's
    full event is accepted too.
    """
    try:
        value = json.loads(body)
    except ValueError:
        return None
    if isinstance(value, dict) and isinstance(value.get('detail'), dict):
        value = value['detail'].get('jmail')
    return value if is_block(value) else None


def resend(sqs, dlq_url: str, jmail_url: str, counts: Counts) -> None:
    """Send every event on the DLQ to jmail. A refused send raises, so the rest are kept."""
    kept = set()
    while True:
        messages = sqs.receive_message(
            QueueUrl=dlq_url, MaxNumberOfMessages=BATCH, WaitTimeSeconds=WAIT_SECONDS,
            VisibilityTimeout=HIDDEN_SECONDS).get('Messages', [])
        # A kept message comes back in the end, so stop once there is nothing new
        messages = [m for m in messages if m['MessageId'] not in kept]
        if not messages:
            return

        for message in messages:
            block = read_block(message['Body'])
            if block is None:
                kept.add(message['MessageId'])
                counts.unreadable += 1
                continue

            sqs.send_message(QueueUrl=jmail_url, MessageBody=json.dumps(block, separators=(',', ':')))
            counts.sent += 1
            try:
                sqs.delete_message(QueueUrl=dlq_url, ReceiptHandle=message['ReceiptHandle'])
            except (BotoCoreError, ClientError) as e:
                kept.add(message['MessageId'])
                counts.not_deleted += 1
                print(f'Could not delete an event that was sent: {safe_error(e)}', file=sys.stderr)


def main(argv: Optional[List[str]] = None, session=None) -> int:
    parser = argparse.ArgumentParser(description='Send jmail the events that EventBridge could not deliver to it')
    parser.add_argument('--env', required=True, choices=['test', 'prod'], help='Environment of ses-mail')
    parser.add_argument('--jmail-deployment', choices=['test', 'prod'],
                        help="jmail environment to send to, as in ses-mail's jmail_deployment (default: --env)")
    args = parser.parse_args(argv)

    # Library logs can include message bodies and queue URLs
    logging.disable(logging.CRITICAL)
    counts, stopped = Counts(), None

    try:
        session = session or boto3.Session()
        sqs = session.client('sqs')
        dlq_url = sqs.get_queue_url(QueueName=f'ses-mail-jmail-dlq-{args.env}')['QueueUrl']
        name = f'/published/{args.jmail_deployment or args.env}/jmail-email/received/url'
        jmail_url = session.client('ssm').get_parameter(Name=name)['Parameter']['Value']
        resend(sqs, dlq_url, jmail_url, counts)
    except KeyboardInterrupt:
        stopped = 'interrupted'
    except Exception as e:
        stopped = safe_error(e)

    print(f'Sent to jmail:              {counts.sent}')
    print(f'Kept, as unreadable:        {counts.unreadable}')
    print(f'Sent, but not deleted:      {counts.not_deleted}')
    if stopped:
        print(f'STOPPED: {stopped}. Everything not sent is still on the DLQ.', file=sys.stderr)
    if stopped or counts.unreadable or counts.not_deleted:
        print(f'Events still on the DLQ may be hidden for {HIDDEN_SECONDS // 60} minutes. '
              'Wait that long before running this again.', file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
