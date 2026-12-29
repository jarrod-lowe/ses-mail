#!/usr/bin/env python3
"""
List received emails that may not have reached Gmail, grouped by type of failure.

This script is read-only. It compares the emails kept in S3 with the routing
decision recorded on each one, the Gmail forwarder's logs (for as far back as they
go) and hourly CloudWatch metrics (for older email). JMAP and jmail delivery are ignored.

PRIVACY: the terminal only ever shows counts. Addresses, subjects and message IDs
go only to an HTML file and a CSV file in --out-dir, readable by you alone. Error
messages are reduced to an error type, because their text may hold personal data.

Usage:
    python3 scripts/list_undelivered_mail.py --out-dir ~/undelivered-mail

Exit codes:
    0  every check finished
    1  stopped early, no report written
    2  report written, but some checks could not be finished (see the report)
"""

import argparse
import csv
import html
import io
import logging
import os
import re
import sys
import time
import warnings
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from email.header import decode_header, make_header
from email.parser import BytesHeaderParser
from email.policy import default as default_policy
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Set, Tuple
from urllib.parse import quote
from zoneinfo import ZoneInfo

try:
    import boto3
    from botocore.config import Config
    from botocore.exceptions import ClientError
except ImportError as e:
    print(f"Missing package: {e.name}. Activate the virtual environment first:", file=sys.stderr)
    print("  source .venv/bin/activate", file=sys.stderr)
    sys.exit(1)

NZ = ZoneInfo('Pacific/Auckland')
HOUR = timedelta(hours=1)
WORKERS = 96

EMAIL_PREFIX = 'emails/'
SES_SETUP_KEY = EMAIL_PREFIX + 'AMAZON_SES_SETUP_NOTIFICATION'  # Written by SES, not an email
GMAIL = 'forward-to-gmail'
KNOWN_ACTIONS = {GMAIL, 'deliver-to-jmap', 'deliver-to-jmail', 'store', 'bounce', 'silent-drop'}

SETTLE_TIME = timedelta(hours=2)        # Newer emails may still be on their way
LOG_MARGIN = timedelta(days=1)          # Stay clear of the edge of the logs' retention
LOG_WORKERS = 4                         # Log queries at once; AWS allows about 5 result checks a second
BOUNDARY = timedelta(minutes=5)         # Email received just before the hour it was routed in
KEPT_FOR = timedelta(days=120)          # 90 days current + 30 days as an old version
LOG_QUERY_LIMIT = 10000                 # Logs Insights maximum
LOG_QUERY_TIMEOUT = 300
HEADER_FIRST = 64 * 1024
HEADER_MAX = 256 * 1024
LARGE_EMAIL = 5 * 1024 * 1024

CERTAIN, POSSIBLE, DELIBERATE = 'Certain', 'Possible', 'Deliberate'

# key -> (title, one-sentence explanation), in report order
CATEGORIES = {
    'stored': (
        'Not matched to a rule: stored only',
        'These emails were kept in storage because no forwarding rule matched the address, '
        'or because a rule said to store them.'),
    'never_routed': (
        'Never routed',
        'These emails have no record of any decision about where to send them; '
        '"possible" means they are too old to check against the delivery logs.'),
    'unknown_action': (
        'Unknown action',
        'A rule gave an instruction that the mail system does not recognise, '
        'or the record of the decision was incomplete.'),
    'no_success': (
        'Routed to Gmail, no success logged',
        'These recent emails were sent towards Gmail, but there is no record that Gmail accepted them.'),
    'metric_gap': (
        'Possible Gmail failure',
        'These older emails arrived in an hour when fewer emails reached Gmail than were sent to it, so '
        'some of each group probably failed; large emails may have run out of time, but that is a guess.'),
    'dropped': (
        'Dropped as spam, virus or DMARC reject',
        'These were dropped on purpose without telling the sender, but genuine emails are sometimes '
        'caught by mistake (DMARC is a check that the sender is who they claim to be).'),
    'bounced': (
        'Bounced to sender',
        'These were returned to the sender on purpose, usually because checks on the sender '
        '(SPF, DKIM) failed or a rule says to refuse them.'),
    'unreadable': (
        'Could not be checked',
        'The record of what happened to these emails could not be read, so run the script again.'),
}

QUEUES = [
    ('ses-mail-gmail-forwarder-dlq', 'Gmail deliveries that failed and were set aside'),
    ('ses-mail-gmail-forwarder-retry', 'Gmail deliveries waiting to be tried again'),
    ('ses-mail-gmail-forwarder-retry-dlq', 'Retried Gmail deliveries that failed again'),
]


class CheckError(Exception):
    """A failure whose message is written here, so it is safe to show."""


@dataclass
class Email:
    """One received email, identified by the earliest version of its S3 object."""
    key: str
    version_id: str
    received: datetime
    size: int
    action_tag: Optional[str] = None
    recipient_tag: str = ''
    tags_failed: bool = False
    headers: Dict[str, str] = field(default_factory=dict)
    headers_note: str = ''

    @property
    def ses_id(self) -> str:
        return self.key[len(EMAIL_PREFIX):]

    @property
    def actions(self) -> List[str]:
        return [a for a in (self.action_tag or '').split('_') if a]


@dataclass
class Finding:
    """An email listed under one category."""
    email: Email
    certainty: str
    note: str = ''
    group: str = ''
    group_hour: Optional[datetime] = None
    capitals: str = ''
    lower_case_match: str = ''


@dataclass
class Report:
    env: str
    now: datetime
    days: int
    logs_from: Optional[datetime] = None                # Emails since then were checked in the logs
    findings: Dict[str, List[Finding]] = field(default_factory=lambda: {k: [] for k in CATEGORIES})
    queues: Dict[str, Optional[int]] = field(default_factory=dict)
    unchecked: Set[str] = field(default_factory=set)    # Categories that could not be checked
    problems: List[str] = field(default_factory=list)   # Makes the report incomplete
    notes: List[str] = field(default_factory=list)      # Worth knowing, but complete


def safe_error(error: BaseException) -> str:
    """Describe an error without its message, which may contain personal data."""
    if isinstance(error, CheckError):
        return str(error)
    if isinstance(error, ClientError):
        code = str(error.response.get('Error', {}).get('Code', ''))
        if re.fullmatch(r'[A-Za-z0-9.]{1,60}', code):
            return f'{type(error).__name__} {code}'
    return type(error).__name__


# --------------------------------------------------------------------------
# Reading from AWS
# --------------------------------------------------------------------------

def list_emails(s3, bucket: str, since: datetime) -> List[Email]:
    """List the earliest real version of every email received since a time."""
    earliest: Dict[str, Email] = {}
    for page in s3.get_paginator('list_object_versions').paginate(Bucket=bucket, Prefix=EMAIL_PREFIX):
        for v in page.get('Versions', []):  # Delete markers are listed separately
            key = v['Key']
            if key == SES_SETUP_KEY or key.endswith('/'):
                continue
            if key not in earliest or v['LastModified'] < earliest[key].received:
                earliest[key] = Email(key, v['VersionId'], v['LastModified'], v['Size'])
    return [e for e in earliest.values() if e.received >= since]


def read_tags(s3, bucket: str, emails: List[Email]) -> Counter:
    """Fill in the routing tags on each email. Returns failures by error type."""
    def read(email: Email) -> Optional[str]:
        try:
            response = s3.get_object_tagging(Bucket=bucket, Key=email.key, VersionId=email.version_id)
            tags = {t['Key']: t['Value'] for t in response['TagSet']}
        except Exception as e:
            email.tags_failed = True
            return safe_error(e)
        email.action_tag = tags.get('action')
        email.recipient_tag = tags.get('recipient', '')
        return None

    with ThreadPoolExecutor(WORKERS) as pool:
        return Counter(error for error in pool.map(read, emails) if error)


def fetch_header_block(s3, bucket: str, email: Email) -> Tuple[bytes, bool]:
    """Download the start of an email and keep only its headers. Returns (headers, complete)."""
    if email.size == 0:
        return b'', True
    for limit in (HEADER_FIRST, HEADER_MAX):
        response = s3.get_object(Bucket=bucket, Key=email.key, VersionId=email.version_id,
                                 Range=f'bytes=0-{limit - 1}')
        data = response['Body'].read()
        end = re.search(rb'\r?\n\r?\n', data)
        if end:
            return data[:end.start()], True
        if email.size <= limit:
            return data, True
    return data, False


def read_headers(s3, bucket: str, emails: List[Email]) -> Counter:
    """Fill in the headers of each email. Returns failures by error type."""
    def read(email: Email) -> Optional[str]:
        try:
            raw, complete = fetch_header_block(s3, bucket, email)
            email.headers = parse_headers(raw)
            if not complete:
                email.headers_note = 'Headers are unusually long and were only partly read'
        except Exception as e:
            email.headers_note = 'Sender and subject could not be read'
            return safe_error(e)
        return None

    with ThreadPoolExecutor(WORKERS) as pool:
        return Counter(error for error in pool.map(read, emails) if error)


def read_rules(dynamodb, table: str) -> Dict[str, List[str]]:
    """Read enabled routing rules as {address pattern: [action types]}."""
    rules = {}
    pages = dynamodb.get_paginator('scan').paginate(
        TableName=table,
        FilterExpression='begins_with(#pk, :route) AND #sk = :rule',
        # Only these fields: the table also holds other kinds of record
        ProjectionExpression='#pk, #sk, #actions, #action, #enabled',
        ExpressionAttributeNames={'#pk': 'PK', '#sk': 'SK', '#actions': 'actions',
                                  '#action': 'action', '#enabled': 'enabled'},
        ExpressionAttributeValues={':route': {'S': 'ROUTE#'}, ':rule': {'S': 'RULE#v1'}})
    for page in pages:
        for item in page.get('Items', []):
            if not item.get('enabled', {}).get('BOOL', True):
                continue  # The router skips disabled rules too
            if 'actions' in item:
                types = [a.get('M', {}).get('type', {}).get('S', 'store') for a in item['actions'].get('L', [])]
            else:
                types = [item.get('action', {}).get('S', 'bounce')]
            rules[item['PK']['S'][len('ROUTE#'):]] = types
    return rules


def read_hourly_metrics(cloudwatch, env: str, start: datetime, end: datetime) -> Tuple[Dict, Dict]:
    """Return ({hour: emails sent towards Gmail}, {hour: emails Gmail accepted})."""
    def query(query_id: str, namespace: str, name: str, dimensions: Dict[str, str]) -> Dict:
        return {'Id': query_id, 'ReturnData': True, 'MetricStat': {
            'Metric': {'Namespace': namespace, 'MetricName': name,
                       'Dimensions': [{'Name': k, 'Value': v} for k, v in dimensions.items()]},
            'Period': 3600, 'Stat': 'Sum'}}

    kwargs = {
        'MetricDataQueries': [
            query('matched', 'AWS/Events', 'MatchedEvents', {
                'EventBusName': f'ses-mail-email-routing-{env}',
                'RuleName': f'ses-mail-route-to-gmail-{env}'}),
            query('success', f'SESMail/{env}', 'GmailForwardSuccess', {}),
        ],
        'StartTime': start, 'EndTime': end, 'ScanBy': 'TimestampAscending',
    }
    values: Dict[str, Dict[datetime, int]] = {'matched': {}, 'success': {}}
    status = {}
    while True:
        response = cloudwatch.get_metric_data(**kwargs)
        for result in response['MetricDataResults']:
            status[result['Id']] = result.get('StatusCode', 'Complete')
            for when, value in zip(result['Timestamps'], result['Values']):
                values[result['Id']][when.astimezone(timezone.utc)] = round(value)
        if not response.get('NextToken'):
            break
        kwargs['NextToken'] = response['NextToken']
    if any(s != 'Complete' for s in status.values()):
        raise CheckError('CloudWatch returned incomplete metrics')
    return values['matched'], values['success']


def find_log_start(logs, log_group: str, now: datetime,
                   sleep: Callable[[float], None] = time.sleep) -> datetime:
    """
    Return the time from which the forwarder's logs are complete.

    That is the later of the retention limit and the oldest event present: raising
    the retention does not bring back logs that were already deleted.
    """
    groups = logs.describe_log_groups(logGroupNamePrefix=log_group)['logGroups']
    group = next((g for g in groups if g['logGroupName'] == log_group), None)
    if group is None:
        raise CheckError('the log group does not exist')
    limit = now - KEPT_FOR - LOG_MARGIN  # No email is older than this
    if group.get('retentionInDays'):  # Not set if logs are kept for ever
        limit = max(limit, now - timedelta(days=group['retentionInDays']) + LOG_MARGIN)
    rows = run_log_query(logs, log_group, 'fields @timestamp | sort @timestamp asc | limit 1',
                         int(limit.timestamp()), int(now.timestamp()), sleep)
    if not rows:
        raise CheckError('the logs are empty')
    oldest = datetime.fromisoformat(rows[0]['@timestamp']).replace(tzinfo=timezone.utc)
    return max(limit, oldest)


def run_log_query(logs, log_group: str, query: str, first: int, last: int,
                  sleep: Callable[[float], None]) -> List[Dict[str, str]]:
    """Run one Logs Insights query and return its rows."""
    query_id = logs.start_query(logGroupName=log_group, startTime=first, endTime=last,
                                limit=LOG_QUERY_LIMIT, queryString=query)['queryId']
    for _ in range(LOG_QUERY_TIMEOUT):
        response = logs.get_query_results(queryId=query_id)
        if response['status'] not in ('Scheduled', 'Running'):
            break
        sleep(1)
    if response['status'] != 'Complete':
        raise CheckError('a log search did not finish')
    return [{f['field']: f['value'] for f in row} for row in response['results']]


def search_logs(logs, log_group: str, query: str, start: datetime, end: datetime,
                sleep: Callable[[float], None]) -> List[Dict[str, str]]:
    """
    Run a query over a long period, in parts small enough not to hit the result limit.

    A query that groups events can return the same group once for each part.
    """
    def search(first: int, last: int) -> List[Dict[str, str]]:
        rows = run_log_query(logs, log_group, query, first, last, sleep)
        if len(rows) < LOG_QUERY_LIMIT:
            return rows
        if last <= first:  # Results may have been cut off, and the period can't be split again
            raise CheckError('a log search returned too many results')
        middle = (first + last) // 2
        return search(first, middle) + search(middle + 1, last)

    week, final = 7 * 86400, int(end.timestamp())
    parts = [(first, min(first + week - 1, final)) for first in range(int(start.timestamp()), final + 1, week)]
    with ThreadPoolExecutor(LOG_WORKERS) as pool:
        return [row for rows in pool.map(lambda part: search(*part), parts) for row in rows]


def read_logged_successes(logs, log_group: str, start: datetime, end: datetime,
                          sleep: Callable[[float], None] = time.sleep) -> Set[str]:
    """Return the SES message IDs that Gmail accepted, according to the forwarder's logs."""
    rows = search_logs(logs, log_group,
                       'filter message="Action result" and result="success" '
                       '| stats count() as n by messageId', start, end, sleep)
    return {row['messageId'] for row in rows if 'messageId' in row}


def read_failure_notes(logs, log_group: str, wanted: Set[str], start: datetime, end: datetime,
                       sleep: Callable[[float], None] = time.sleep) -> Dict[str, str]:
    """Explain, from the forwarder's logs, why each of the wanted emails was not delivered."""
    started, queued, failed = 'started', 'queued', 'failed'
    kinds = {'Email received by forwarder': started, 'Processing email forward to Gmail': started,
             'Queued message for retry': queued, 'Action result': failed}
    rows = search_logs(logs, log_group,
                       'filter message in ["Email received by forwarder", "Processing email forward to Gmail", '
                       '"Queued message for retry"] or (message="Action result" and result="failure") '
                       '| stats max(@timestamp) as lastTime, latest(error) as lastError, '
                       'latest(error_type) as lastType by messageId, message', start, end, sleep)
    last: Dict[str, Dict[str, Tuple[float, str]]] = {}  # Per email: the last event of each kind
    for row in rows:
        ses_id, kind = row.get('messageId'), kinds.get(row.get('message', ''))
        if ses_id in wanted and kind:
            event = (log_time(row.get('lastTime', '')),
                     failure_reason(row.get('lastType', ''), row.get('lastError', '')) if kind == failed else '')
            events = last.setdefault(ses_id, {})
            events[kind] = max(events.get(kind, event), event)

    notes = {}
    for ses_id in wanted:
        events = last.get(ses_id, {})
        reason = events[failed][1] if failed in events else ''
        latest_kind = max(events, key=lambda kind: (events[kind][0], kind != started)) if events else ''
        if latest_kind == started:
            notes[ses_id] = 'Started but never finished (probably timed out)'
            if reason:
                notes[ses_id] += f'. An earlier attempt failed: {reason}'
        elif latest_kind == queued:
            notes[ses_id] = 'Google rejected the sign-in token, so it was put aside to be tried again'
        elif latest_kind == failed:
            notes[ses_id] = f'Last attempt failed: {reason}'
        else:
            notes[ses_id] = 'The Gmail forwarder has no record of this email'
    return notes


def log_time(value: str) -> float:
    """Read a time from a log query, which may be in milliseconds or written out."""
    try:
        return float(value)
    except ValueError:
        pass
    try:
        return datetime.fromisoformat(value).replace(tzinfo=timezone.utc).timestamp() * 1000
    except ValueError:
        return 0.0


def failure_reason(error_type: str, error: str) -> str:
    """Describe a logged error without quoting it, because its text may hold personal data."""
    status = re.search(r'HttpError (\d{3})\b', error)
    if status:
        meaning = {'400': ', request not accepted', '413': ', email too large', '429': ', too many requests'}
        return f"Gmail refused it (HTTP {status[1]}{meaning.get(status[1], '')})"
    if error.startswith('Failed to fetch email from S3'):
        return 'the stored email could not be read'
    if error.startswith(('No forward-to-gmail targets', 'Missing originalMessageId')):
        return 'the routing record was incomplete'
    if re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]{0,59}', error_type):
        return f'error type {error_type}'
    return 'error type not recorded'


def read_queue_count(sqs, account: str, region: str, name: str) -> int:
    """Count messages in a queue without receiving any."""
    attributes = sqs.get_queue_attributes(
        QueueUrl=f'https://sqs.{region}.amazonaws.com/{account}/{name}',
        AttributeNames=['ApproximateNumberOfMessages', 'ApproximateNumberOfMessagesNotVisible',
                        'ApproximateNumberOfMessagesDelayed'])['Attributes']
    return sum(int(v) for v in attributes.values())


# --------------------------------------------------------------------------
# Email headers
# --------------------------------------------------------------------------

def clean_text(value: str) -> str:
    """Make text safe to store on one line: no control characters or broken Unicode."""
    value = value.encode('utf-8', 'replace').decode('utf-8')
    return re.sub(r'[\x00-\x20\x7f-\x9f\u2028\u2029]+', ' ', value).strip()


def decode_value(name: str, raw: str) -> str:
    """Decode one header value, falling back to simpler methods if it is malformed."""
    raw = raw.encode('utf-8', 'surrogateescape').decode('utf-8', 'replace')  # Unencoded UTF-8
    try:
        parsed = default_policy.header_fetch_parse(name, raw)
        if name != 'from' or not parsed.defects:  # Malformed addresses are dropped, so show them as sent
            return clean_text(str(parsed))
    except Exception:  # The email package raises many types on bad input
        pass
    try:
        return clean_text(str(make_header(decode_header(raw))))
    except Exception:
        pass
    return clean_text(raw)


def auth_results(value: str) -> Dict[str, str]:
    """Extract SPF, DKIM and DMARC results from an Authentication-Results value."""
    for _ in range(10):  # Comments can be nested, and can hold text chosen by the sender
        value, removed = re.subn(r'\([^()]*\)', ' ', value)
        if not removed:
            break
    results = {}
    for check in ('spf', 'dkim', 'dmarc'):
        found = re.findall(rf'(?:^|[;\s]){check}\s*=\s*([a-z]+)', value, re.IGNORECASE)
        if found:
            results[check] = '/'.join(dict.fromkeys(f.lower() for f in found))
    return results


def parse_headers(raw: bytes) -> Dict[str, str]:
    """Pick out the headers the report needs. Never raises on malformed input."""
    # Python stops at the first line that isn't a header, so drop such lines first
    lines, keep = [], False
    for line in raw.splitlines():
        if line[:1] not in (b' ', b'\t'):
            keep = re.match(rb'[!-9;-~]+[ \t]*:', line) is not None
        if keep:
            lines.append(re.sub(rb'^([!-9;-~]+)[ \t]+:', rb'\1:', line))
    message = BytesHeaderParser(policy=default_policy).parsebytes(b'\r\n'.join(lines) + b'\r\n\r\n')
    values: Dict[str, List[str]] = {}
    for name, value in message.raw_items():
        values.setdefault(name.lower(), []).append(str(value))

    def first(name: str) -> str:
        return decode_value(name, values[name][0]) if name in values else ''

    result = {'from': first('from'), 'subject': first('subject'), 'message_id': ''}
    raw_id = clean_text(values.get('message-id', [''])[0])
    bracketed = re.search(r'<([^<>]+)>', raw_id)
    result['message_id'] = (bracketed.group(1) if bracketed else raw_id).replace(' ', '')
    # SES adds its own headers at the top, so the first is the one to trust
    result['spam'] = first('x-ses-spam-verdict').upper()
    result['virus'] = first('x-ses-virus-verdict').upper()
    for value in values.get('authentication-results', []):
        value = clean_text(value)
        if value.lower().startswith('amazonses.com'):
            result.update(auth_results(value))
            break
    return result


def drop_reason(headers: Dict[str, str]) -> str:
    reasons = []
    if headers.get('virus') == 'FAIL':
        reasons.append('virus')
    if headers.get('spam') == 'FAIL':
        reasons.append('spam')
    if headers.get('dmarc') == 'fail':
        reasons.append('failed the DMARC sender check')
    return 'Reason: ' + (', '.join(reasons) or 'unknown')


def bounce_reason(headers: Dict[str, str]) -> str:
    return 'Sender checks: ' + ', '.join(
        f'{check.upper()} {headers.get(check, "unknown")}' for check in ('spf', 'dkim', 'dmarc'))


# --------------------------------------------------------------------------
# Sorting emails into categories
# --------------------------------------------------------------------------

def tag_form(address: str) -> str:
    """Write an address the way the router's sanitize_tag_value() stores it in a tag."""
    return re.sub(r'[_\s]+', '_', re.sub(r'[^A-Za-z0-9 +\-=._:/@]', '_', address))


def split_recipients(tag: str) -> List[str]:
    """
    Split the recipient tag into addresses.

    The router joins addresses with '_', which may also appear before the '@' but
    never in a domain name.
    """
    return re.findall(r'([^@]+@[A-Za-z0-9.\-]+)(?:_|$)', tag) or ([tag] if tag else [])


def match_rule(address: str, rules: Dict[str, List[str]]) -> Optional[Tuple[str, List[str]]]:
    """Find the rule for an address in the router's order. Returns (kind of match, actions)."""
    by_tag = {tag_form(pattern): actions for pattern, actions in rules.items() if '*' not in pattern}
    local, _, domain = address.partition('@')
    for kind, table, pattern in (
            ('exact address', by_tag, address),
            ('address without its +tag', by_tag, f"{local.split('+')[0]}@{domain}"),
            ('whole domain', rules, f'*@{domain}'),
            ('catch-all', rules, '*')):
        if pattern in table:
            return kind, table[pattern]
    return None


def classify_stored(email: Email, rules: Optional[Dict[str, List[str]]]) -> Finding:
    """Explain why an email was stored."""
    recipients = split_recipients(email.recipient_tag)
    if len(email.actions) == len(recipients):  # One action each, in the same order
        recipients = [r for r, action in zip(recipients, email.actions) if action == 'store']
    finding = Finding(email, CERTAIN)
    finding.capitals = 'Yes' if any(r != r.lower() for r in recipients) else 'No'
    notes = []

    if rules is None:
        finding.lower_case_match = 'Not checked'
    else:
        lower = [match_rule(r.lower(), rules) for r in recipients]
        finding.lower_case_match = '; '.join(
            f"Yes: {m[0]} ({', '.join(m[1])})" if m else 'No' for m in lower) or 'No'
        current = [match_rule(r, rules) for r in recipients]
        if current and all(m and m[0] == 'exact address' and 'store' in m[1] for m in current):
            finding.certainty = DELIBERATE
            notes.append('Deliberate: a rule for this exact address says to store it')
        elif any(low and GMAIL in low[1] and not (cur and GMAIL in cur[1]) for low, cur in zip(lower, current)):
            notes.append('Missed its rule because the address was written with capital letters')
        elif any(m and 'store' in m[1] for m in current):
            notes.append('A general rule (not for this exact address) says to store it')
        elif any(current):
            notes.append('A rule now covers this address, probably added or changed later')
        else:
            notes.append('No rule covers this address')

    if GMAIL in email.actions:
        if finding.certainty != DELIBERATE:
            finding.certainty = POSSIBLE
        notes.insert(0, 'Partly delivered: sent to Gmail for one address, but only stored for another'
                     if len(split_recipients(email.recipient_tag)) > 1 else
                     'Partly delivered: stored and also sent to Gmail, so probably just an extra copy')
    finding.note = '. '.join(notes)
    return finding


def find_shortfalls(matched: Dict[datetime, int], success: Dict[datetime, int]) -> Dict[datetime, int]:
    """
    Return {hour: number of emails that seem not to have reached Gmail}.

    An email sent just before the hour can be accepted just after it, so a shortfall
    is first set against any surplus in the following hour.
    """
    gap = Counter()
    for hour in set(matched) | set(success):
        gap[hour] = matched.get(hour, 0) - success.get(hour, 0)
    shortfalls = {}
    for hour in sorted(gap):
        if gap[hour] > 0:
            moved = min(gap[hour], max(0, -gap.get(hour + HOUR, 0)))
            if moved:
                gap[hour + HOUR] += moved
            if gap[hour] > moved:
                shortfalls[hour] = gap[hour] - moved
    return shortfalls


def nz_time(when: datetime) -> str:
    local = when.astimezone(NZ)
    return (f"{nz_date(when)}, {local.hour % 12 or 12}:{local.minute:02d} "
            f"{'am' if local.hour < 12 else 'pm'}")


def nz_date(when: datetime) -> str:
    local = when.astimezone(NZ)
    return f"{local.day} {local.strftime('%b %Y')}"


def classify_metric_gaps(emails: List[Email], shortfalls: Dict[datetime, int],
                         delivered: Set[str]) -> Tuple[List[Finding], int]:
    """List the emails behind each hour's shortfall. Returns (findings, missing with no email left)."""
    findings, unexplained = [], 0
    for hour, missing in shortfalls.items():
        candidates = [e for e in emails if GMAIL in e.actions and e.ses_id not in delivered
                      and hour - BOUNDARY <= e.received < hour + HOUR]
        unexplained += max(0, missing - len(candidates))
        count = len(candidates)
        if missing < count:
            text = f'{missing} of these {count} did not reach Gmail'
        elif count == 1:
            text = 'this email probably did not reach Gmail'
        else:
            text = f'probably none of these {count} reached Gmail'
        for e in candidates:
            findings.append(Finding(
                e, POSSIBLE, group=f'Hour from {nz_time(hour)}: {text}', group_hour=hour,
                note='Large email' if e.size >= LARGE_EMAIL else ''))
    return findings, unexplained


def classify(report: Report, emails: List[Email], rules: Optional[Dict[str, List[str]]],
             delivered: Optional[Set[str]], logs_from: datetime) -> Counter:
    """Sort emails into every category except the hourly comparison. Returns other counts."""
    other: Counter = Counter()
    add = report.findings
    for e in emails:
        settled = e.received <= report.now - SETTLE_TIME
        in_logs = delivered is not None and e.received >= logs_from
        logged = delivered is not None and e.ses_id in delivered

        if e.tags_failed:
            add['unreadable'].append(Finding(e, POSSIBLE))
            continue
        if e.action_tag is None:
            if logged:
                other['no_tag_delivered'] += 1
            elif not settled:
                other['too_recent'] += 1
            else:
                add['never_routed'].append(Finding(e, CERTAIN if in_logs else POSSIBLE))
            continue

        actions = e.actions
        unknown = [a for a in actions if a not in KNOWN_ACTIONS]
        if unknown or not actions:
            cut_short = e.action_tag.endswith('...')
            add['unknown_action'].append(Finding(
                e, POSSIBLE if cut_short or logged else CERTAIN,
                'The record was cut short because there were many addresses' if cut_short
                else f"Unrecognised: {', '.join(unknown) or 'nothing recorded'}"))
        if 'store' in actions:
            add['stored'].append(classify_stored(e, rules))
        if 'silent-drop' in actions:
            add['dropped'].append(Finding(e, DELIBERATE))
        if 'bounce' in actions:
            add['bounced'].append(Finding(e, DELIBERATE))
        if GMAIL in actions and e.received >= logs_from and not logged:
            if not settled:
                other['too_recent'] += 1
            elif delivered is not None:
                add['no_success'].append(Finding(e, CERTAIN))
        if set(actions) == {'deliver-to-jmap'}:
            other['jmap_only'] += 1
        if set(actions) == {'deliver-to-jmail'}:
            other['jmail_only'] += 1
    return other


# --------------------------------------------------------------------------
# Writing the report
# --------------------------------------------------------------------------

def size_text(size: int) -> str:
    if size >= 1024 * 1024:
        return f'{size / 1024 / 1024:.1f} MB'
    return f'{max(1, round(size / 1024))} KB' if size else '0 KB'


def gmail_link(message_id: str) -> str:
    if not message_id:
        return ''
    return 'https://mail.google.com/mail/#search/' + quote(f'in:anywhere rfc822msgid:{message_id}', safe='')


def row_values(finding: Finding) -> Dict[str, str]:
    e = finding.email
    addresses = split_recipients(e.recipient_tag)
    return {
        'Received': nz_time(e.received),
        'From': e.headers.get('from', ''),
        'Delivered to': '' if e.recipient_tag == 'EMPTY' else ', '.join(addresses),
        'Subject': e.headers.get('subject', ''),
        'Size': size_text(e.size),
        'Certainty': finding.certainty,
        'Note': '. '.join(n for n in (finding.note, e.headers_note) if n),
        'Expires (about)': nz_date(e.received + KEPT_FOR),
        'Find in Gmail': gmail_link(e.headers.get('message_id', '')),
        'SES message ID': e.ses_id,
    }


def csv_cell(value: str) -> str:
    """Stop spreadsheets treating a cell as a formula."""
    return "'" + value if value.lstrip()[:1] in ('=', '+', '-', '@') and value.strip() else value


def render_csv(report: Report) -> str:
    out = io.StringIO()
    writer = None
    for key, (title, _) in CATEGORIES.items():
        for f in report.findings[key]:
            row = {'Category': title, 'Group': f.group, **row_values(f),
                   'Capitals in address': f.capitals,
                   'Lower-case form matches a rule': f.lower_case_match}
            if writer is None:
                writer = csv.DictWriter(out, list(row))
                writer.writeheader()
            writer.writerow({k: csv_cell(v) for k, v in row.items()})
    return out.getvalue() or 'Category\r\n'


CSS = """
:root{color-scheme:light dark;--line:#ccc;--soft:#f3f3f3;--warn:#fff0c2}
@media(prefers-color-scheme:dark){:root{--line:#444;--soft:#242424;--warn:#4a3a00}}
body{font:16px/1.5 system-ui,sans-serif;margin:0 auto;max-width:1400px;padding:1rem}
h2{margin-top:2.5rem}h3{font-size:1rem;margin:1.5rem 0 .25rem}
table{border-collapse:collapse;width:100%}
th,td{border-bottom:1px solid var(--line);padding:.4rem .5rem;text-align:left;vertical-align:top;
overflow-wrap:anywhere}
th{background:var(--soft);overflow-wrap:normal}.emails{font-size:.875rem}.emails td:nth-child(1){min-width:7rem}
.id{font-family:monospace;font-size:.75rem}.warn{background:var(--warn);padding:.5rem 1rem;border-radius:.4rem}
@media(max-width:900px){.emails thead{display:none}.emails,.emails tbody,.emails tr,.emails td{display:block}
.emails tr{border:1px solid var(--line);border-radius:.4rem;margin:.75rem 0;padding:.4rem}
.emails td{border:0;padding:.15rem .3rem}.emails td:empty{display:none}
.emails td::before{content:attr(data-label) ": ";font-weight:600}}
"""


def render_table(findings: List[Finding], stored: bool) -> str:
    esc = html.escape
    rows, columns = [], []
    for f in findings:
        values = row_values(f)
        if stored:
            values['Capitals in address'] = f.capitals
            values['Lower-case form matches a rule'] = f.lower_case_match
        columns = list(values)
        cells = []
        for name, value in values.items():
            content = f'<bdi>{esc(value)}</bdi>' if value else ''
            if name == 'Find in Gmail' and value:
                content = f'<a href="{esc(value)}" target="_blank" rel="noopener noreferrer">Find in Gmail</a>'
            css = ' class="id"' if name == 'SES message ID' else ''
            cells.append(f'<td{css} data-label="{esc(name)}">{content}</td>')
        rows.append('<tr>' + ''.join(cells) + '</tr>')
    head = ''.join(f'<th scope="col">{esc(c)}</th>' for c in columns)
    return f'<table class="emails"><thead><tr>{head}</tr></thead><tbody>{"".join(rows)}</tbody></table>'


def render_html(report: Report) -> str:
    esc = html.escape
    parts = [
        '<!DOCTYPE html><html lang="en-NZ"><head><meta charset="utf-8">',
        '<meta name="viewport" content="width=device-width,initial-scale=1">',
        '<meta name="referrer" content="no-referrer">',
        '<meta http-equiv="Content-Security-Policy" content="default-src \'none\'; style-src \'unsafe-inline\'">',
        f'<title>Emails that may not have reached Gmail</title><style>{CSS}</style></head><body>',
        '<h1>Emails that may not have reached Gmail</h1>',
        f'<p>Mail system: {esc(report.env)}. Covers the {report.days} days to {esc(nz_time(report.now))}, '
        'New Zealand time. This file contains personal information, so keep it private.</p>',
    ]
    if report.logs_from:
        parts.append(f'<p>Emails received since {esc(nz_time(report.logs_from))} were checked one by one in the '
                     'delivery logs. Older ones could only be compared by the hour.</p>')
    if report.problems:
        parts.append('<div class="warn"><p><strong>This report is incomplete.</strong></p><ul>'
                     + ''.join(f'<li>{esc(p)}</li>' for p in report.problems) + '</ul></div>')

    parts.append('<h2>Summary</h2><table><thead><tr><th scope="col">Type</th><th scope="col">Certain</th>'
                 '<th scope="col">Possible</th><th scope="col">Deliberate</th></tr></thead><tbody>')
    sections = [k for k in CATEGORIES if k != 'unreadable' or report.findings[k]]
    for key in sections:
        counts = certainty_counts(report.findings[key])
        cells = ('<td colspan="3">Not checked</td>' if key in report.unchecked else
                 ''.join(f'<td>{counts[c]}</td>' for c in (CERTAIN, POSSIBLE, DELIBERATE)))
        parts.append(f'<tr><td><a href="#{key}">{esc(CATEGORIES[key][0])}</a></td>{cells}</tr>')
    parts.append('</tbody></table><p>"Certain" means the records show it was not delivered to Gmail. "Possible" '
                 'means it may have been. "Deliberate" means a rule or safety check did it on purpose. An email '
                 'can appear under more than one type. Use "Find in Gmail" to check whether an email arrived; '
                 'after the "expires" date the stored copy is gone.</p>')
    if report.notes:
        parts.append('<ul>' + ''.join(f'<li>{esc(n)}</li>' for n in report.notes) + '</ul>')

    parts.append('<h3>Waiting in the mail system now</h3><table><tbody>')
    for name, label in QUEUES:
        count = report.queues.get(name)
        parts.append(f'<tr><td>{esc(label)}</td><td>{"Not available" if count is None else count}</td></tr>')
    parts.append('</tbody></table>')

    for key in sections:
        title, explanation = CATEGORIES[key]
        findings = report.findings[key]
        parts.append(f'<h2 id="{key}">{esc(title)} ({len({f.email.key for f in findings})})</h2>'
                     f'<p>{esc(explanation)}</p>')
        if not findings:
            parts.append(f'<p>{"Not checked" if key in report.unchecked else "None found"}</p>')
        for group in dict.fromkeys(f.group for f in findings):
            if group:
                parts.append(f'<h3>{esc(group)}</h3>')
            parts.append(render_table([f for f in findings if f.group == group], key == 'stored'))
    parts.append('</body></html>')
    return '\n'.join(parts)


def certainty_counts(findings: List[Finding]) -> Counter:
    """Count emails, not rows: one can fall in two neighbouring hourly groups."""
    return Counter(certainty for _, certainty in {(f.email.key, f.certainty) for f in findings})


def prepare_out_dir(path: str) -> Path:
    """Create the output directory, refusing any location inside a git repository."""
    out_dir = Path(path).expanduser().resolve()
    repo = Path(__file__).resolve().parent.parent
    if any(p == repo or (p / '.git').exists() for p in (out_dir, *out_dir.parents)):
        raise CheckError('--out-dir is inside a git repository; choose somewhere else, '
                         'so personal data cannot be committed')
    old_umask = os.umask(0o077)
    try:
        out_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    finally:
        os.umask(old_umask)
    return out_dir


def write_private(path: Path, content: str, encoding: str) -> None:
    """Write a new file that only its owner can read."""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, 'w', encoding=encoding, newline='') as f:
        os.fchmod(f.fileno(), 0o600)
        f.write(content)


# --------------------------------------------------------------------------
# Putting it together
# --------------------------------------------------------------------------

def build_report(session, env: str, region: str, days: int, now: datetime) -> Report:
    config = Config(max_pool_connections=WORKERS, retries={'mode': 'standard', 'max_attempts': 8})

    def client(name: str):
        return session.client(name, region_name=region, config=config)

    report = Report(env, now, days)

    def attempt(what: str, check: Callable[[], Any]) -> Any:
        """Run one check; on failure, mark the report incomplete and carry on."""
        try:
            return check()
        except Exception as e:
            report.problems.append(f'{what} could not be read ({safe_error(e)}).')
            return None

    account = client('sts').get_caller_identity()['Account']
    bucket = f'ses-mail-storage-{account}-{env}'
    s3 = client('s3')
    # Whole hours, so that each hourly metric can be compared with all of its emails
    this_hour = now.replace(minute=0, second=0, microsecond=0)
    first_hour = this_hour - timedelta(days=days)
    logs, log_group = client('logs'), f'/aws/lambda/ses-mail-gmail-forwarder-{env}'
    log_start = attempt('How far back the Gmail delivery logs go',
                        lambda: find_log_start(logs, log_group, now))
    # The first whole hour for which every email, and those just before it, is in the logs.
    # With no usable logs, compare every hour.
    first_log_hour = this_hour
    if log_start is not None:
        first_log_hour = (log_start + BOUNDARY).replace(minute=0, second=0, microsecond=0)
        if first_log_hour < log_start + BOUNDARY:
            first_log_hour += HOUR
        first_log_hour = min(max(first_hour, first_log_hour), this_hour)
    logs_from = first_log_hour - BOUNDARY

    emails = list_emails(s3, bucket, first_hour - BOUNDARY)
    print(f'Emails found: {len(emails)}')
    failures = read_tags(s3, bucket, emails)
    if failures:
        if sum(failures.values()) == len(emails):
            raise CheckError(f'no routing records could be read ({", ".join(failures)})')
        report.problems.append(f'Routing records could not be read for {sum(failures.values())} emails '
                               f'({", ".join(failures)}).')

    # Recent email is checked one by one in the logs, older email by hourly metrics
    rules = attempt('Routing rules', lambda: read_rules(client('dynamodb'), f'ses-mail-email-routing-{env}'))
    delivered = None
    if log_start is not None:
        delivered = attempt('Gmail delivery logs', lambda: read_logged_successes(logs, log_group, logs_from, now))

    other = classify(report, emails, rules, delivered, logs_from)
    failed = report.findings['no_success']
    if delivered is not None:
        report.logs_from = logs_from
    if failed:
        reasons = attempt('The reasons for failed deliveries', lambda: read_failure_notes(
            logs, log_group, {f.email.ses_id for f in failed}, logs_from, now))
        for f in failed:
            f.note = (reasons or {}).get(f.email.ses_id, '')
    if delivered is None:
        report.unchecked.add('no_success')
    elif not delivered and report.findings['no_success']:
        report.problems.append('The logs show no successful Gmail deliveries at all, so "no success logged" '
                               'may mean the logs are missing rather than that delivery failed.')

    if first_hour < first_log_hour:
        # One extra hour, for successes that land just after the last hour compared
        metrics = attempt('Hourly delivery metrics', lambda: read_hourly_metrics(
            client('cloudwatch'), env, first_hour, first_log_hour + HOUR))
        older = [e for e in emails if GMAIL in e.actions and e.received < logs_from]
        if metrics is None or not (metrics[0] and metrics[1]):
            report.unchecked.add('metric_gap')
        if metrics is not None:
            matched, success = metrics
            if success and matched:
                shortfalls = {h: n for h, n in find_shortfalls(matched, success).items() if h < first_log_hour}
                gaps, unexplained = classify_metric_gaps(emails, shortfalls, delivered or set())
                report.findings['metric_gap'] = gaps
                report.notes.append('The hourly comparison is an estimate: it can miss a failure if another email '
                                    'was delivered twice, and can list an email that was delivered late.')
                if shortfalls:
                    report.notes.append('Hourly comparison: estimated emails that did not reach Gmail: '
                                        f'{sum(shortfalls.values())} (hours affected: {len(shortfalls)})')
                if unexplained:
                    report.notes.append('Of those, no stored email left to list, probably because it has '
                                        f'expired: {unexplained}')
            elif older:
                report.problems.append('Metric comparison is unavailable: no delivery metrics were recorded. '
                                       f'{len(older)} older emails sent towards Gmail could not be checked.')
            else:
                report.notes.append('Metric comparison is unavailable: no delivery metrics were recorded.')

    for count, text in (
            (other['too_recent'], 'Arrived in the last 2 hours, so too recent to judge'),
            (other['no_tag_delivered'], 'No routing record, but the logs show they reached Gmail (not listed)'),
            (other['jmap_only'], 'Sent only to JMAP, not Gmail (not listed)'),
            (other['jmail_only'], 'Sent only to jmail, not Gmail (not listed)')):
        if count:
            report.notes.append(f'{text}: {count}')

    account_queues = client('sqs')
    for name, label in QUEUES:
        report.queues[name] = attempt(f'"{label}"', lambda: read_queue_count(
            account_queues, account, region, f'{name}-{env}'))

    listed = {f.email.key: f.email for findings in report.findings.values() for f in findings}
    failures = read_headers(s3, bucket, list(listed.values()))
    if failures:
        report.problems.append(f'Sender and subject could not be read for {sum(failures.values())} listed emails '
                               f'({", ".join(failures)}).')
    for f in report.findings['dropped']:
        f.note = drop_reason(f.email.headers)
    for f in report.findings['bounced']:
        f.note = bounce_reason(f.email.headers)
    for findings in report.findings.values():
        findings.sort(key=lambda f: (f.group_hour or f.email.received, f.email.received), reverse=True)
    return report


def print_summary(report: Report) -> None:
    """Print counts only: never an address, subject, ID or S3 key."""
    print(f"\n{'Type':<42}{'Certain':>9}{'Possible':>10}{'Deliberate':>12}")
    for key, (title, _) in CATEGORIES.items():
        if key in report.unchecked:
            print(f'{title:<42}  not checked')
            continue
        counts = certainty_counts(report.findings[key])
        print(f'{title:<42}{counts[CERTAIN]:>9}{counts[POSSIBLE]:>10}{counts[DELIBERATE]:>12}')
    print()
    for name, label in QUEUES:
        count = report.queues.get(name)
        print(f'{label}: {"not available" if count is None else count}')
    for note in report.notes:
        print(note)


def main(argv: Optional[List[str]] = None, session=None, now: Optional[datetime] = None) -> int:
    parser = argparse.ArgumentParser(description='List received emails that may not have reached Gmail (read-only)')
    parser.add_argument('--env', default='prod', choices=['test', 'prod'], help='Environment (default: prod)')
    parser.add_argument('--profile', default='ses-mail-ro', help='AWS profile (default: ses-mail-ro)')
    parser.add_argument('--region', default='ap-southeast-2', help='AWS region (default: ap-southeast-2)')
    parser.add_argument('--out-dir', required=True, help='Private directory for the report, outside any git repository')
    parser.add_argument('--days', type=int, default=122, help='How many days back to look (default: 122)')
    args = parser.parse_args(argv)
    if args.days < 1:
        parser.error('--days must be at least 1')

    # Library warnings can include bucket names and keys
    logging.disable(logging.CRITICAL)
    warnings.simplefilter('ignore')
    now = now or datetime.now(timezone.utc)

    try:
        out_dir = prepare_out_dir(args.out_dir)
        session = session or boto3.Session(profile_name=args.profile)
        report = build_report(session, args.env, args.region, args.days, now)
        base = f"undelivered-mail-{args.env}-{now.astimezone(NZ).strftime('%Y%m%d-%H%M%S')}"
        html_path, csv_path = out_dir / f'{base}.html', out_dir / f'{base}.csv'
        write_private(html_path, render_html(report), 'utf-8')
        write_private(csv_path, render_csv(report), 'utf-8-sig')  # The marker helps Excel read macrons
    except KeyboardInterrupt:
        print('Stopped.', file=sys.stderr)
        return 1
    except Exception as e:
        print(f'STOPPED: {safe_error(e)}', file=sys.stderr)
        print('If your AWS login has expired, sign in again and re-run.', file=sys.stderr)
        return 1

    print_summary(report)
    print(f'\nReport: {html_path}\nSpreadsheet: {csv_path}')
    if report.problems:
        print('\nINCOMPLETE:', file=sys.stderr)
        for problem in report.problems:
            print(f'  - {problem}', file=sys.stderr)
        return 2
    return 0


if __name__ == '__main__':
    sys.exit(main())
