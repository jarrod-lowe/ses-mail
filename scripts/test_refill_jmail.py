#!/usr/bin/env python3
"""
Unit tests for refill_jmail.py

All data is synthetic (example.com) and AWS is replaced by a fake. The router's
own code decides what is sent, so its rules are in the fake DynamoDB table.
"""

import io
import json
import re
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from botocore.exceptions import ClientError, EndpointConnectionError

import refill_jmail as rj

NOW = datetime(2026, 12, 30, 1, 0, tzinfo=timezone.utc)
ACCOUNT = '123456789012'
BUCKET = f'ses-mail-storage-{ACCOUNT}-test'
QUEUE_ARN = f'arn:aws:sqs:ap-southeast-2:{ACCOUNT}:jmail-email-test-received'
QUEUE_URL = f'https://sqs.invalid/{ACCOUNT}/jmail-email-test-received'
SECRETS = ['example.com', 'msg-', 'jmail-events', 'ses-mail-storage', 'sqs.invalid', 'arn:aws', ACCOUNT,
           'jmail-email-test', 'canary-1', 'raw AWS text']
PASSED = {'spf': 'PASS', 'dkim': 'PASS', 'dmarc': 'PASS', 'spam': 'PASS', 'virus': 'PASS'}
ENV_NAMES = ['DYNAMODB_TABLE_NAME', 'ENVIRONMENT', 'JMAIL_ENABLED', 'JMAP_ENABLED', 'METRICS_ENABLED',
             'AWS_XRAY_SDK_ENABLED']


def record(n=1, *recipients, **changes):
    """A stored event, as the event keeper writes it."""
    return {'version': 1, 'sesMessageId': f'msg-{n}', 'receivedAt': '2026-12-29T23:59:59.500Z',
            'recipients': list(recipients or ['jmail@example.com']), 'verdicts': dict(PASSED),
            'dmarcPolicy': None, 'canaryId': None, **changes}


def failed(*names):
    return {**PASSED, **{name: 'FAIL' for name in names}}


def rule(*actions, **extra):
    return {'actions': {'L': [{'M': {'type': {'S': action}}} for action in actions]},
            'enabled': {'BOOL': True}, **extra}


def compact(value):
    return json.dumps(value, separators=(',', ':'))


def refused(code='AccessDenied'):
    return ClientError({'Error': {'Code': code, 'Message': 'raw AWS text for bob@example.com'}}, 'Op')


class FakeAWS:
    """Stands in for a boto3 session and all of its clients."""

    def __init__(self):
        self.objects = {}         # S3 key -> body
        self.rules = {'jmail@example.com': rule('forward-to-gmail', 'deliver-to-jmail'),
                      'gmail@example.com': rule('forward-to-gmail'),
                      'broken@example.com': rule('no-such-action')}
        self.targets = [{'Id': 'queue', 'Arn': QUEUE_ARN}]
        self.page_size = 1000
        self.listed, self.lookups, self.batches = [], [], []
        self.errors = {}          # Operation -> error
        self.vanished = set()
        self.send_results = []    # For each call: entry index -> error code. An exception is raised instead

    def add(self, *records):
        for n, value in enumerate(records):
            day = value['receivedAt'][:10] if isinstance(value, dict) else '2026-12-29'
            name = value['sesMessageId'] if isinstance(value, dict) else f'msg-raw-{n}'
            self.objects[f'jmail-events/{day}/{name}.json'] = value if isinstance(value, str) else json.dumps(value)

    @property
    def sent(self):
        return [entry['MessageBody'] for batch in self.batches for entry in batch]

    def client(self, name, **_kwargs):
        assert name in ('events', 'sqs', 'sts', 's3', 'dynamodb')
        return self

    def check(self, operation):
        if operation in self.errors:
            raise self.errors[operation]

    def list_targets_by_rule(self, Rule, EventBusName):
        assert (Rule, EventBusName) == ('ses-mail-route-to-jmail-test', 'ses-mail-email-routing-test')
        self.check('list_targets_by_rule')
        return {'Targets': self.targets}

    def get_queue_url(self, QueueName, QueueOwnerAWSAccountId):
        assert (QueueName, QueueOwnerAWSAccountId) == ('jmail-email-test-received', ACCOUNT)
        self.check('get_queue_url')
        return {'QueueUrl': QUEUE_URL}

    def get_caller_identity(self):
        self.check('get_caller_identity')
        return {'Account': ACCOUNT}

    def get_paginator(self, operation):
        assert operation == 'list_objects_v2'
        return self

    def paginate(self, Bucket, Prefix):
        assert Bucket == BUCKET
        self.check('list_objects_v2')
        self.listed.append(Prefix)
        keys = sorted(key for key in self.objects if key.startswith(Prefix))
        for start in range(0, len(keys), self.page_size):
            yield {'Contents': [{'Key': key} for key in keys[start:start + self.page_size]]}
        if not keys:
            yield {}

    def get_object(self, Bucket, Key):
        assert Bucket == BUCKET
        self.check('get_object')
        if Key in self.vanished:
            raise refused('NoSuchKey')
        return {'Body': io.BytesIO(self.objects[Key].encode())}

    def get_item(self, TableName, Key, **_kwargs):
        assert TableName == 'ses-mail-email-routing-test'
        self.check('get_item')
        address = Key['PK']['S'][len('ROUTE#'):]
        self.lookups.append(address)
        return {'Item': self.rules[address]} if address in self.rules else {}

    def send_message_batch(self, QueueUrl, Entries):
        assert QueueUrl == QUEUE_URL
        assert 1 <= len(Entries) <= 10
        assert len({entry['Id'] for entry in Entries}) == len(Entries)
        self.check('send_message_batch')
        errors = self.send_results.pop(0) if self.send_results else {}
        if isinstance(errors, Exception):
            raise errors
        self.batches.append([entry for i, entry in enumerate(Entries) if i not in errors])
        return {'Successful': [{'Id': entry['Id']} for i, entry in enumerate(Entries) if i not in errors],
                'Failed': [{'Id': Entries[i]['Id'], 'Code': code, 'Message': 'raw AWS text', 'SenderFault': False}
                           for i, code in errors.items()]}


@pytest.fixture
def aws(monkeypatch):
    for name in ENV_NAMES:
        monkeypatch.setenv(name, 'restored after the test')
    monkeypatch.setenv('AWS_DEFAULT_REGION', 'ap-southeast-2')
    # A real client would now be refused, not reach AWS with somebody's credentials
    monkeypatch.setenv('AWS_ACCESS_KEY_ID', 'none')
    monkeypatch.setenv('AWS_SECRET_ACCESS_KEY', 'none')
    monkeypatch.setattr(rj.time, 'sleep', lambda _seconds: None)
    return FakeAWS()


def run(aws, *extra, days=1):
    return rj.main(['--env', 'test', '--days', str(days), *extra], session=aws, now=NOW)


@pytest.fixture(autouse=True)
def shown(capfd):
    """Every test here also checks that nothing private is printed, even by a library."""
    texts = []

    def read():
        captured = capfd.readouterr()
        texts.append(captured.out + captured.err)
        return texts[-1]
    yield read
    read()
    assert not [secret for secret in SECRETS if secret in ''.join(texts)]
    assert '"level"' not in ''.join(texts)  # The router's own logs


def count(text, label):
    """Return the number on the only line that starts with this label."""
    found = re.findall(rf'^ *{re.escape(label)}[^:\n]*: +(\d+)$', text, re.MULTILINE)
    assert len(found) == 1, label
    return int(found[0])


def test_sends_exactly_the_routers_block(aws, shown):
    aws.add(record(1, dmarcPolicy='none'))
    assert run(aws, '--send') == 0
    assert aws.sent == [compact(record(1, dmarcPolicy='none'))]
    text = shown()
    assert count(text, 'Sent to jmail') == 1 and 'STOPPED' not in text


def test_counts_only_without_send(aws, shown):
    aws.add(record(1), record(2))
    assert run(aws) == 0
    assert not aws.batches
    text = shown()
    assert count(text, 'Would be sent to jmail') == 2
    assert '--send' in text


def test_nothing_stored(aws):
    assert run(aws, '--send') == 0
    assert not aws.batches


def test_a_second_run_sends_the_same(aws):
    aws.add(*[record(n, 'jmail@example.com', 'gmail@example.com') for n in range(25)])
    assert run(aws, '--send') == 0
    first, aws.batches = aws.batches, []
    assert run(aws, '--send') == 0
    assert aws.batches == first and len(aws.sent) == 25


# Which emails

def test_the_window_starts_exactly_n_days_ago(aws, shown):
    start = NOW - timedelta(days=2)
    aws.add(record(1, receivedAt=start.isoformat()),
            record(2, receivedAt=(start - timedelta(milliseconds=1)).isoformat()),
            record(3, receivedAt='2026-12-28T00:30:00Z'),
            record(4, receivedAt='2026-12-30T00:30:00Z'))
    assert run(aws, '--send', days=2) == 0
    assert [json.loads(body)['sesMessageId'] for body in aws.sent] == ['msg-1', 'msg-4']
    assert aws.listed == ['jmail-events/2026-12-28/', 'jmail-events/2026-12-29/', 'jmail-events/2026-12-30/']
    assert count(shown(), 'Emails in the last 2 days') == 2


def test_reads_every_page(aws):
    aws.page_size = 3
    aws.add(*[record(n) for n in range(8)])
    assert run(aws, '--send') == 0
    assert len(aws.sent) == 8


@pytest.mark.parametrize('verdicts, policy, label', [
    (failed('spam'), None, 'Left out, spam'),
    (failed('virus', 'spam'), None, 'Left out, virus'),
    (failed('dmarc'), 'reject', "Left out, sender's DMARC policy"),
    (failed('dkim'), None, 'Left out, SPF or DKIM'),
    (failed('spf'), None, 'Left out, SPF or DKIM'),
])
def test_mail_that_fails_a_check_is_left_out(aws, verdicts, policy, label, shown):
    aws.add(record(1, verdicts=verdicts, dmarcPolicy=policy), record(2))
    assert run(aws, '--send') == 0
    assert aws.sent == [compact(record(2))]
    assert count(shown(), label) == 1


def test_a_dmarc_failure_without_a_reject_policy_is_sent(aws):
    aws.add(record(1, verdicts=failed('dmarc'), dmarcPolicy='none'))
    assert run(aws, '--send') == 0
    assert len(aws.sent) == 1


def test_canaries_are_left_out(aws, shown):
    aws.add(record(1, canaryId='canary-1'))
    assert run(aws, '--send') == 0
    assert not aws.sent
    assert count(shown(), 'Left out, canary') == 1


# Which recipients

def test_only_recipients_with_the_action_now_are_sent_once_each(aws):
    aws.rules['twice@example.com'] = rule('deliver-to-jmail', 'deliver-to-jmail')
    aws.add(record(1, 'twice@example.com', 'gmail@example.com', 'nobody@example.com', 'jmail@example.com',
                   'jmail@example.com'))
    assert run(aws, '--send') == 0
    assert aws.sent == [compact(record(1, 'twice@example.com', 'jmail@example.com'))]


def test_a_rule_only_for_jmap_is_not_broken(aws):
    aws.rules['jmap@example.com'] = rule('deliver-to-jmap')
    aws.add(record(1, 'jmap@example.com', 'jmail@example.com'))
    assert run(aws, '--send') == 0
    assert aws.sent == [compact(record(1, 'jmail@example.com'))]


def test_an_email_with_no_recipient_for_jmail_is_left_out(aws, shown):
    aws.add(record(1, 'gmail@example.com', 'nobody@example.com'))
    assert run(aws, '--send') == 0
    assert not aws.sent
    assert count(shown(), 'Left out, no recipient') == 1


@pytest.mark.parametrize('recipient, rules, sent', [
    ('bob+shop@example.com', {'bob@example.com': rule('deliver-to-jmail')}, True),
    ('bob+shop@example.com', {'bob+shop@example.com': rule('store'),
                              'bob@example.com': rule('deliver-to-jmail')}, False),
    ('bob@example.com', {'*@example.com': rule('deliver-to-jmail')}, True),
    ('bob@example.com', {'*': rule('deliver-to-jmail')}, True),
    ('bob@example.com', {'bob@example.com': {'enabled': {'BOOL': False}},
                         '*': rule('deliver-to-jmail')}, True),
    ('bob@example.com', {'bob@example.com': rule('deliver-to-jmail', enabled={'BOOL': False})}, False),
    ('Bob@Example.com', {'bob@example.com': rule('deliver-to-jmail')}, True),
    ('Bob@example.com', {'Bob@example.com': rule('deliver-to-jmail')}, True),
    ('bob@example.com', {'bob@example.com': rule('deliver-to-jmap', 'deliver-to-jmail')}, True),
    ('bob@example.com', {'bob@example.com': {'action': {'S': 'deliver-to-jmail'}}}, True),
], ids=['plus address', 'exact before plus', 'domain wildcard', 'global wildcard', 'disabled falls through',
        'disabled', 'case', 'rule with capitals', 'with jmap', 'old format'])
def test_rules_match_as_in_the_router(aws, recipient, rules, sent):
    aws.rules = rules
    aws.add(record(1, recipient))
    assert run(aws, '--send') == 0
    assert aws.sent == ([compact(record(1, recipient))] if sent else [])


@pytest.mark.parametrize('changes', [
    {}, {'dmarcPolicy': 'none'}, *[{'verdicts': failed(name), 'dmarcPolicy': 'reject'} for name in PASSED]])
def test_sends_what_the_router_would_send(aws, changes):
    """Route the same email with the router's whole path, and compare."""
    stored = record(1, 'jmail@example.com', 'gmail@example.com', 'jmail@example.com', 'x@example.com', **changes)
    aws.add(stored)
    assert run(aws, '--send') == 0

    router = rj.load_router('test', aws)
    assert Path(router.__file__).parts[-2:] == ('lambda', 'router_enrichment.py')
    router.xray_recorder = MagicMock()
    message = {'mail': {'messageId': 'msg-1', 'timestamp': stored['receivedAt']},
               'receipt': {'recipients': stored['recipients'], 'dmarcPolicy': stored['dmarcPolicy'],
                           **{f'{name}Verdict': {'status': status} for name, status in stored['verdicts'].items()}}}
    actions = {}
    for action, target in router.decide_action(message):
        actions.setdefault(action, {'targets': []})['targets'].append(target)
    expected = [compact(router.build_jmail_block(message, actions))] if 'deliver-to-jmail' in actions else []
    assert aws.sent == expected


def test_each_rule_is_read_once(aws):
    aws.add(*[record(n, 'jmail@example.com', 'broken@example.com') for n in range(20)])
    run(aws, '--send')
    assert sorted(aws.lookups) == ['broken@example.com', 'jmail@example.com']


def test_the_router_can_reach_no_other_service(aws):
    router = rj.load_router('test', aws)
    assert not router.METRICS_ENABLED
    assert [router.cloudwatch, router.eventbridge, router.ssm, router.s3] == [None] * 4
    assert router._load_integration_test_token() == ''


def test_boto3_is_not_patched_by_xray(aws):
    """X-Ray would complain about each AWS call, as there is no trace outside Lambda."""
    code = ('import sys; sys.path.insert(0, sys.argv[1]); import refill_jmail as rj, boto3; '
            "rj.load_router('test', boto3.Session()); import botocore.client as c; "
            "print(type(vars(c.BaseClient)['_make_api_call']).__name__)")
    done = subprocess.run([sys.executable, '-c', code, str(Path(rj.__file__).parent)], capture_output=True, text=True)
    assert (done.returncode, done.stdout, done.stderr) == (0, 'function\n', '')


# Things that go wrong with one email

@pytest.mark.parametrize('broken', [
    rule('no-such-action'), rule(), rule('deliver-to-jmail', metadata={'S': 'not json bob@example.com'}),
    rule('deliver-to-jmail', metadata={'S': '[]'}), rule('deliver-to-jmail', metadata={'M': {}}),
    rule('deliver-to-jmail', enabled={'S': 'true'})])
@pytest.mark.parametrize('recipients', [
    ['broken@example.com'], ['jmail@example.com', 'broken@example.com'], ['broken@example.com', 'jmail@example.com']])
def test_an_email_with_a_broken_rule_is_undecided(aws, broken, recipients, shown):
    aws.rules['broken@example.com'] = broken
    aws.add(record(1, *recipients), record(2))
    assert run(aws, '--send') == 1
    assert aws.sent == [compact(record(2))]
    text = shown()
    assert count(text, 'Undecided') == 1 and 'STOPPED' not in text


@pytest.mark.parametrize('body', [
    'not json bob@example.com', '[]', 'null', '{}', '\ud7ff"',
    json.dumps(record(1, version=2)),
    json.dumps(record(1, subject='bob@example.com')),
    json.dumps({key: value for key, value in record(1).items() if key != 'canaryId'}),
    json.dumps(record(1, receivedAt='yesterday')),
    json.dumps(record(1, receivedAt='2026-12-29T23:59:59')),
    json.dumps(record(1, receivedAt=None)),
    json.dumps(record(1, sesMessageId=None)),
    json.dumps(record(1, recipients=[])),
    json.dumps(record(1, recipients=[None])),
    json.dumps(record(1, recipients='jmail@example.com')),
    json.dumps(record(1, verdicts={**PASSED, 'spam': None})),
])
def test_an_unreadable_record_is_counted_and_the_rest_sent(aws, body, shown):
    aws.add(body, record(2))
    assert run(aws, '--send') == 1
    assert aws.sent == [compact(record(2))]
    text = shown()
    assert count(text, 'Unreadable') == 1 and 'STOPPED' not in text


def test_an_event_deleted_during_the_run_is_unreadable(aws, shown):
    aws.add(record(1), record(2))
    aws.vanished.add('jmail-events/2026-12-29/msg-1.json')
    assert run(aws, '--send') == 1
    assert len(aws.sent) == 1
    assert count(shown(), 'Unreadable') == 1


# Finding the queue

@pytest.mark.parametrize('extra', [[], ['--send']])
def test_jmail_turned_off(aws, extra, shown):
    aws.errors['list_targets_by_rule'] = refused('ResourceNotFoundException')
    aws.add(record(1))
    assert run(aws, *extra) == 1
    assert not aws.listed and not aws.sent
    assert 'jmail is turned off in test' in shown()


@pytest.mark.parametrize('targets', [
    [], [{'Arn': QUEUE_ARN}] * 2, [{'Arn': f'arn:aws:lambda:ap-southeast-2:{ACCOUNT}:function:x'}]])
def test_the_rule_must_have_one_queue(aws, targets, shown):
    aws.targets = targets
    aws.add(record(1))
    assert run(aws) == 1
    assert not aws.listed
    assert 'exactly one queue' in shown()


# AWS errors

@pytest.mark.parametrize('operation', ['list_targets_by_rule', 'get_queue_url', 'get_caller_identity',
                                       'list_objects_v2', 'get_object', 'get_item', 'send_message_batch'])
@pytest.mark.parametrize('error, code', [
    (refused(), 'AccessDenied'),
    (refused('odd code bob@example.com'), 'ClientError'),
    (EndpointConnectionError(endpoint_url=QUEUE_URL), 'EndpointConnectionError'),
])
def test_aws_errors_stop_the_run_and_show_only_their_code(aws, operation, error, code, shown):
    aws.add(record(1))
    aws.errors[operation] = error
    assert run(aws, '--send') == 1
    assert not aws.sent
    text = shown()
    assert f'STOPPED: {code}. Running this again is safe' in text
    assert count(text, 'Undecided') == count(text, 'Unreadable') == 0


# Sending

def test_batches_hold_ten(aws):
    aws.add(*[record(n) for n in range(25)])
    assert run(aws, '--send') == 0
    assert [len(batch) for batch in aws.batches] == [10, 10, 5]


def test_batches_keep_to_the_size_limit(aws):
    aws.add(*[record(n, 'jmail@example.com', dmarcPolicy='x' * 60_000) for n in range(10)])
    assert run(aws, '--send') == 0
    assert len(aws.sent) == 10
    assert [len(batch) for batch in aws.batches] == [4, 4, 2]
    assert all(sum(len(entry['MessageBody']) for entry in batch) <= 256 * 1024 for batch in aws.batches)


def test_only_the_entries_that_failed_are_tried_again(aws, shown):
    aws.add(record(1), record(2), record(3))
    aws.send_results = [{0: 'InternalError', 2: 'InternalError'}, {1: 'InternalError'}]
    assert run(aws, '--send') == 0
    assert [json.loads(body)['sesMessageId'] for body in aws.sent] == ['msg-2', 'msg-1', 'msg-3']
    assert count(shown(), 'Sent to jmail') == 3


def test_an_entry_that_keeps_failing_is_counted_as_not_sent(aws, shown):
    aws.add(*[record(n) for n in range(12)])
    aws.send_results = [{9: 'InternalError'}] + [{0: 'InternalError'}] * (rj.ATTEMPTS - 1)
    assert run(aws, '--send') == 1
    assert len(aws.sent) == 11
    text = shown()
    assert count(text, 'Sent to jmail') == 11 and count(text, 'Not sent') == 1


@pytest.mark.parametrize('refusal', [refused(), {5: 'KMS.AccessDeniedException'}], ids=['call', 'entry'])
def test_stops_at_the_first_refusal(aws, refusal, shown):
    aws.add(*[record(n) for n in range(35)])
    aws.send_results = [{}, refusal]
    assert run(aws, '--send') == 1
    assert len(aws.batches) <= 2
    text = shown()
    assert count(text, 'Sent to jmail') == len(aws.sent) < 20
    assert re.search(r'STOPPED: \S*AccessDenied\S*\. Running this again is safe', text)


@pytest.mark.parametrize('operation', ['get_object', 'send_message_batch'])
def test_ctrl_c(aws, operation, shown):
    aws.add(*[record(n) for n in range(30)])
    aws.errors[operation] = KeyboardInterrupt()
    assert run(aws, '--send') == 1
    assert 'STOPPED: interrupted. Running this again is safe' in shown()


# Arguments and other promises

@pytest.mark.parametrize('argv', [
    [], ['--env', 'test'], ['--days', '3'], ['--env', 'dev', '--days', '3'],
    ['--env', 'test', '--days', '0'], ['--env', 'test', '--days', '91'], ['--env', 'test', '--days', 'x']])
def test_bad_arguments(aws, argv):
    with pytest.raises(SystemExit) as stopped:
        rj.main(argv, session=aws)
    assert stopped.value.code == 2


@pytest.mark.parametrize('days', [1, 90])
def test_the_limits_of_days(aws, days):
    assert run(aws, days=days) == 0
    assert len(aws.listed) == days + 1


def test_nothing_goes_on_the_event_bus():
    assert 'put_events' not in Path(rj.__file__).read_text()
