#!/usr/bin/env python3
"""
Unit tests for resend_to_jmail.py

All data is synthetic (example.com) and AWS is replaced by a fake.
"""

import json
import re
from pathlib import Path

import pytest
from botocore.exceptions import ClientError, EndpointConnectionError

import resend_to_jmail as rtj

DLQ_URL = 'https://sqs.invalid/123456789012/ses-mail-jmail-dlq-test'
JMAIL_URL = 'https://sqs.invalid/123456789012/jmail-email-test-received'
SUBJECT = 'Zebra'
SECRETS = ['example.com', SUBJECT, 'msg-', 'sqs-', 'receipt-', 'sqs.invalid', '123456789012', 'raw AWS text']
ROUTER = Path(__file__).resolve().parent.parent / 'terraform/modules/ses-mail/lambda/router_enrichment.py'


def block(n=1, **changes):
    return {'version': 1, 'sesMessageId': f'msg-{n}', 'receivedAt': '2026-12-29T23:59:59.500Z',
            'recipients': ['bob@example.com'],
            'verdicts': {'spf': 'PASS', 'dkim': 'PASS', 'dmarc': 'PASS', 'spam': 'PASS', 'virus': 'PASS'},
            'dmarcPolicy': None, 'canaryId': None, **changes}


def event(n=1, **detail):
    """The router's full event, as EventBridge would hold it."""
    return {'version': '0', 'source': 'ses.email.router', 'detail-type': 'Email Routing Decision',
            'detail': {'originalMessageId': f'msg-{n}', 'subject': SUBJECT, 'jmail': block(n), **detail}}


def refused(code='AccessDenied'):
    return ClientError({'Error': {'Code': code, 'Message': 'raw AWS text for bob@example.com'}}, 'Op')


class FakeAWS:
    """Stands in for a boto3 session and its SQS and SSM clients."""

    def __init__(self):
        self.dlq = {}             # Message ID -> body
        self.hidden = set()
        self.reappear = False     # Messages come back at once, as after a short visibility timeout
        self.sent, self.log, self.asked = [], [], []
        self.receives = 0
        self.errors = {}          # Operation -> error
        self.fail_send_from = None

    def add(self, *bodies):
        for body in bodies:
            self.dlq[f'sqs-{len(self.dlq)}'] = body if isinstance(body, str) else json.dumps(body)

    def client(self, _name):
        return self

    def check(self, operation):
        if operation in self.errors:
            raise self.errors[operation]

    def get_queue_url(self, QueueName):
        self.check('get_queue_url')
        self.asked.append(QueueName)
        return {'QueueUrl': DLQ_URL}

    def get_parameter(self, Name):
        self.check('get_parameter')
        self.asked.append(Name)
        return {'Parameter': {'Value': JMAIL_URL}}

    def receive_message(self, QueueUrl, MaxNumberOfMessages, WaitTimeSeconds, VisibilityTimeout):
        assert QueueUrl == DLQ_URL
        assert WaitTimeSeconds == 20  # A short poll can miss messages
        assert VisibilityTimeout >= 60
        self.receives += 1
        assert self.receives < 50, 'the loop does not end'
        self.check('receive_message')
        ids = [i for i in self.dlq if i not in self.hidden][:MaxNumberOfMessages]
        if not self.reappear:
            self.hidden.update(ids)
        if not ids:
            return {}
        return {'Messages': [{'MessageId': i, 'ReceiptHandle': f'receipt-{i}', 'Body': self.dlq[i]} for i in ids]}

    def send_message(self, QueueUrl, MessageBody):
        assert QueueUrl == JMAIL_URL
        self.log.append('send')
        if self.fail_send_from is not None and len(self.sent) >= self.fail_send_from:
            raise refused()
        self.check('send_message')
        self.sent.append(MessageBody)
        return {'MessageId': 'sqs-new'}

    def delete_message(self, QueueUrl, ReceiptHandle):
        assert QueueUrl == DLQ_URL
        self.log.append('delete')
        self.check('delete_message')
        del self.dlq[ReceiptHandle[len('receipt-'):]]


@pytest.fixture
def aws():
    return FakeAWS()


def run(aws, *extra):
    return rtj.main(['--env', 'test', *extra], session=aws)


@pytest.fixture(autouse=True)
def output_shows_no_content(capsys):
    """Every test here also checks that nothing private is printed."""
    shown = []

    def read():
        captured = capsys.readouterr()
        shown.append(captured.out + captured.err)
        return shown[-1]
    yield read
    read()
    assert not [secret for secret in SECRETS if secret in ''.join(shown)]


@pytest.mark.parametrize('body', [event(), block()], ids=['full event', 'bare block'])
def test_sends_only_the_block_then_deletes(aws, body, output_shows_no_content):
    aws.add(body)
    assert run(aws) == 0
    assert aws.sent == [json.dumps(block(), separators=(',', ':'))]
    assert SUBJECT not in aws.sent[0]
    assert aws.log == ['send', 'delete'] and not aws.dlq
    assert re.search(r'Sent to jmail: +1\n', output_shows_no_content())


def test_a_block_with_missing_values_is_still_sent(aws):
    """The router sends null for a missing field, and jmail decides what to do with it."""
    aws.add(event(jmail=block(sesMessageId=None)))
    assert run(aws) == 0
    assert json.loads(aws.sent[0]) == block(sesMessageId=None)


def test_more_than_one_batch(aws):
    aws.add(*[event(n) for n in range(25)])
    assert run(aws) == 0
    assert len(aws.sent) == 25 and not aws.dlq


def test_empty_queue(aws):
    assert run(aws) == 0
    assert not aws.sent


@pytest.mark.parametrize('body', [
    'not json Zebra', '[]', 'null', '{}',
    event(jmail=None),
    event(jmail=block(subject=SUBJECT)),
    {**block(), 'subject': SUBJECT},
    {key: value for key, value in block().items() if key != 'canaryId'},
    block(recipients='bob@example.com'),
    block(verdicts=None),
    block(verdicts={'subject': SUBJECT}),
    {'detail': SUBJECT},
])
@pytest.mark.parametrize('reappear', [False, True])
def test_unreadable_message_is_kept(aws, body, reappear, output_shows_no_content):
    aws.reappear = reappear
    aws.add(body, event())
    assert run(aws) == 1
    assert len(aws.sent) == 1 and len(aws.dlq) == 1
    assert re.search(r'unreadable: +1\n', output_shows_no_content())


def test_refused_send_stops_the_run_and_keeps_the_rest(aws, output_shows_no_content):
    aws.add(*[event(n) for n in range(15)])
    aws.fail_send_from = 2
    assert run(aws) == 1
    assert aws.log == ['send', 'delete', 'send', 'delete', 'send']
    assert len(aws.dlq) == 13
    shown = output_shows_no_content()
    assert 'AccessDenied' in shown
    assert re.search(r'Sent to jmail: +2\n', shown)


@pytest.mark.parametrize('reappear', [False, True])
def test_failed_delete_is_reported_and_not_sent_again(aws, reappear, output_shows_no_content):
    aws.reappear = reappear
    aws.errors['delete_message'] = refused()
    aws.add(event(1), event(2))
    assert run(aws) == 1
    assert len(aws.sent) == 2 and len(aws.dlq) == 2
    shown = output_shows_no_content()
    assert re.search(r'not deleted: +2\n', shown) and 'AccessDenied' in shown


@pytest.mark.parametrize('operation', ['get_queue_url', 'get_parameter', 'receive_message'])
@pytest.mark.parametrize('error, code', [
    (refused('SomeCode'), 'SomeCode'),
    (refused('odd code bob@example.com'), 'ClientError'),
    (EndpointConnectionError(endpoint_url=JMAIL_URL), 'EndpointConnectionError'),
])
def test_aws_errors_show_only_their_code(aws, operation, error, code, output_shows_no_content):
    aws.add(event())
    aws.errors[operation] = error
    assert run(aws) == 1
    assert not aws.sent and len(aws.dlq) == 1
    assert code in output_shows_no_content()


def test_the_jmail_deployment_is_the_environment_unless_given(aws):
    run(aws)
    assert aws.asked == ['ses-mail-jmail-dlq-test', '/published/test/jmail-email/received/url']
    aws.asked.clear()
    run(aws, '--jmail-deployment', 'prod')
    assert aws.asked == ['ses-mail-jmail-dlq-test', '/published/prod/jmail-email/received/url']


def test_env_is_required(aws):
    with pytest.raises(SystemExit):
        rtj.main([], session=aws)


def test_the_fields_are_the_ones_the_router_builds():
    """If the router's block gains a field, this script would keep every message as unreadable."""
    source = ROUTER.read_text()
    built = source.split('def build_jmail_block')[1].split('return {')[1].split('\n    }\n')[0]
    assert set(re.findall(r"^        '(\w+)':", built, re.MULTILINE)) == rtj.BLOCK_FIELDS
    verdicts = re.search(r'JMAIL_VERDICTS = \((.*?)\)', source).group(1)
    assert set(re.findall(r"'(\w+)'", verdicts)) == rtj.VERDICTS


def test_nothing_goes_on_the_event_bus():
    assert 'put_events' not in Path(rtj.__file__).read_text()
