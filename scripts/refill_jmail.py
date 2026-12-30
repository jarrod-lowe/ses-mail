#!/usr/bin/env python3
"""
Send jmail the events of the last few days again, from what the event keeper stored.

Without --send it only counts. The router's own code decides which emails and
recipients jmail gets, using today's routing rules, so the script can't disagree
with the router. What it sends has the same fields as the router sends.

It sends straight to jmail's queue, never to the event bus, as that would reach
the event keeper and Gmail too. Sending an event twice is harmless, as jmail
recognises a repeat.

PRIVACY: only counts and AWS error codes are printed, as the events hold addresses.

Usage:
    AWS_PROFILE=ses-mail python3 scripts/refill_jmail.py --env test --days 30
    AWS_PROFILE=ses-mail python3 scripts/refill_jmail.py --env test --days 30 --send

Exit codes:
    0  every event was sent (or counted), or left out for a normal reason
    1  something was unreadable, undecided or not sent, or the script stopped early
"""

import argparse
import importlib.util
import json
import logging
import os
import sys
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, Iterator, List, Optional, Tuple

# This also explains what to do if boto3 is missing
from resend_to_jmail import is_block, safe_error

import boto3
from botocore.exceptions import ClientError

ROUTER = Path(__file__).resolve().parent.parent / 'terraform/modules/ses-mail/lambda/router_enrichment.py'

MAX_DAYS = 90             # Emails and events are deleted after about this long
READERS = 10              # S3 reads at the same time
BATCH = 10                # SQS maximum
BATCH_BYTES = 256 * 1024  # SQS allowed no more than this for years, and now allows 1 MiB
ATTEMPTS = 4
BACKOFF_SECONDS = 0.5

# Outcomes other than sending, in the order they are printed. The first four are check_spam's.
LEFT_OUT = {
    'spam': 'Left out, spam',
    'virus': 'Left out, virus',
    'dmarc-reject': "Left out, sender's DMARC policy",
    'auth-fail': 'Left out, SPF or DKIM failed',
    'canary': 'Left out, canary email',
    'no-recipient': 'Left out, no recipient for jmail',
}
PROBLEMS = {
    'undecided': 'Undecided, broken routing rule',
    'unreadable': 'Unreadable event',
    'not-sent': 'Not sent, SQS kept failing',
}


class Stop(Exception):
    """Ends the run. The message is printed, so it must hold nothing private."""


def load_router(env: str, session):
    """
    Import the router's code, so that it can decide but do nothing else.

    It reads its settings and makes AWS clients while it is imported. The only
    client it keeps is DynamoDB's, and each rule is read once.
    """
    os.environ.update({
        'ENVIRONMENT': env,
        'DYNAMODB_TABLE_NAME': f'ses-mail-email-routing-{env}',
        'JMAIL_ENABLED': 'true',
        'JMAP_ENABLED': 'true',  # Otherwise a rule with only this action counts as broken
        'METRICS_ENABLED': 'false',
        'AWS_XRAY_SDK_ENABLED': 'false',
    })
    spec = importlib.util.spec_from_file_location('router_enrichment', ROUTER)
    router = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(router)

    dynamodb, responses = session.client('dynamodb'), {}

    def get_item(**request):
        key = json.dumps(request, sort_keys=True)
        if key not in responses:
            responses[key] = dynamodb.get_item(**request)
        return responses[key]

    router.dynamodb = SimpleNamespace(get_item=get_item)
    router.cloudwatch = router.eventbridge = router.ssm = router.s3 = None
    # Empty means that there is no token, so it isn't looked up. Stored events don't have its header.
    router._integration_test_token = ''
    return router


def find_queue(session, env: str) -> str:
    """Return the URL of the queue that the live EventBridge rule sends jmail's events to."""
    try:
        targets = session.client('events').list_targets_by_rule(
            Rule=f'ses-mail-route-to-jmail-{env}', EventBusName=f'ses-mail-email-routing-{env}')['Targets']
    except ClientError as e:
        if safe_error(e) == 'ResourceNotFoundException':
            raise Stop(f'jmail is turned off in {env}, as no EventBridge rule sends email to it') from None
        raise
    arns = [target['Arn'].split(':') for target in targets]
    if len(arns) != 1 or arns[0][2] != 'sqs':
        raise Stop('the EventBridge rule for jmail does not have exactly one queue as its target')
    *_, account, name = arns[0]
    return session.client('sqs').get_queue_url(QueueName=name, QueueOwnerAWSAccountId=account)['QueueUrl']


def received_at(record: Dict[str, Any]) -> datetime:
    received = datetime.fromisoformat(record['receivedAt'].replace('Z', '+00:00'))
    if received.tzinfo is None:
        raise ValueError('No time zone')
    return received


def parse_record(body: bytes, version: int) -> Optional[Dict[str, Any]]:
    """Return a stored event, or None unless it is exactly what the event keeper writes."""
    try:
        record = json.loads(body)
        if not is_block(record) or record['version'] != version:
            return None
        received_at(record)
    except (ValueError, AttributeError):
        return None
    texts = [record['sesMessageId'], *record['recipients'], *record['verdicts'].values()]
    return record if record['recipients'] and all(isinstance(t, str) and t for t in texts) else None


def read_records(s3, bucket: str, version: int, since: datetime, now: datetime) -> Iterator[Optional[Dict[str, Any]]]:
    """Yield each event stored since then, or None for one that can't be read."""
    def read(key: str) -> Optional[Dict[str, Any]]:
        try:
            return parse_record(s3.get_object(Bucket=bucket, Key=key)['Body'].read(), version)
        except ClientError as e:
            if safe_error(e) == 'NoSuchKey':  # Deleted since it was listed
                return None
            raise

    pool = ThreadPoolExecutor(READERS)
    try:
        for n in range((now.date() - since.date()).days + 1):
            prefix = f'jmail-events/{since.date() + timedelta(days=n)}/'
            for page in s3.get_paginator('list_objects_v2').paginate(Bucket=bucket, Prefix=prefix):
                for record in pool.map(read, [item['Key'] for item in page.get('Contents', [])]):
                    if record is None or received_at(record) >= since:
                        yield record
    finally:
        pool.shutdown(cancel_futures=True)


def decide(router, record: Dict[str, Any]) -> Tuple[str, Optional[Dict[str, Any]]]:
    """Return 'send' and the block for jmail, or the reason not to send."""
    verdict = router.check_spam({'receipt': {
        'dmarcPolicy': record['dmarcPolicy'],
        **{f'{name}Verdict': {'status': status} for name, status in record['verdicts'].items()}}})
    if verdict:
        return verdict, None
    if record['canaryId'] is not None:
        return 'canary', None

    wanted = []
    for recipient in dict.fromkeys(record['recipients']):
        try:
            actions, _, _ = router.get_routing_decision(recipient)
        except (ValueError, KeyError):
            # Send nothing yet, even to the others, so that a later run sends the email whole
            return 'undecided', None
        if any(action['type'] == 'deliver-to-jmail' for action in actions):
            wanted.append(recipient)
    return ('send', {**record, 'recipients': wanted}) if wanted else ('no-recipient', None)


def send_batch(sqs, queue_url: str, bodies: List[str], counts: Counter) -> None:
    """Send up to 10 messages, trying again those that SQS fails. A refusal raises."""
    pending = {str(n): body for n, body in enumerate(bodies)}
    for attempt in range(ATTEMPTS):
        if attempt:
            time.sleep(BACKOFF_SECONDS * 2 ** (attempt - 1))
        response = sqs.send_message_batch(
            QueueUrl=queue_url, Entries=[{'Id': i, 'MessageBody': body} for i, body in pending.items()])
        for entry in response.get('Successful', []):
            del pending[entry['Id']]
            counts['send'] += 1
        if any('AccessDenied' in entry['Code'] for entry in response.get('Failed', [])):
            raise Stop('AccessDenied')
        if not pending:
            return
    counts['not-sent'] += len(pending)


def refill(session, env: str, days: int, send: bool, now: datetime, counts: Counter) -> None:
    """Decide on every stored event in the window, and send those meant for jmail if asked to."""
    queue_url = find_queue(session, env)
    router = load_router(env, session)
    bucket = f"ses-mail-storage-{session.client('sts').get_caller_identity()['Account']}-{env}"
    sqs = session.client('sqs')

    batch, size = [], 0
    for record in read_records(session.client('s3'), bucket, router.JMAIL_VERSION, now - timedelta(days=days), now):
        counts['found'] += 1
        outcome, block = decide(router, record) if record else ('unreadable', None)
        if block is None or not send:
            counts[outcome] += 1
            continue
        body = json.dumps(block, separators=(',', ':'))  # ASCII only, so its length is its size
        if batch and (len(batch) == BATCH or size + len(body) > BATCH_BYTES):
            send_batch(sqs, queue_url, batch, counts)
            batch, size = [], 0
        batch.append(body)
        size += len(body)
    if batch:
        send_batch(sqs, queue_url, batch, counts)


def main(argv: Optional[List[str]] = None, session=None, now: Optional[datetime] = None) -> int:
    parser = argparse.ArgumentParser(description='Send jmail the events of the last few days again')
    parser.add_argument('--env', required=True, choices=['test', 'prod'], help='Environment of ses-mail')
    parser.add_argument('--days', required=True, type=int, help=f'How many days to go back, 1 to {MAX_DAYS}')
    parser.add_argument('--send', action='store_true', help='Send the events. Without this, only count them')
    args = parser.parse_args(argv)
    if not 1 <= args.days <= MAX_DAYS:
        parser.error(f'--days must be from 1 to {MAX_DAYS}')

    # The router logs addresses, and library logs can include message bodies and queue URLs
    logging.disable(logging.CRITICAL)
    counts, stopped = Counter(), None

    try:
        refill(session or boto3.Session(), args.env, args.days, args.send, now or datetime.now(timezone.utc), counts)
    except KeyboardInterrupt:
        stopped = 'interrupted'
    except Stop as e:
        stopped = str(e)
    except Exception as e:
        stopped = safe_error(e)

    lines = {'found': f'Emails in the last {args.days} days',
             'send': 'Sent to jmail' if args.send else 'Would be sent to jmail', **LEFT_OUT, **PROBLEMS}
    for outcome, label in lines.items():
        print(f"{label + ':':<36}{counts[outcome]}")
    if not args.send:
        print('Nothing was sent. Add --send to send.')
    if stopped:
        print(f'STOPPED: {stopped}. Running this again is safe, as jmail recognises a repeat.', file=sys.stderr)
    return 1 if stopped or any(counts[problem] for problem in PROBLEMS) else 0


if __name__ == '__main__':
    sys.exit(main())
