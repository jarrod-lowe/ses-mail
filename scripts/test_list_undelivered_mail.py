#!/usr/bin/env python3
"""
Unit tests for list_undelivered_mail.py

All data is synthetic (example.com) and AWS is replaced by fakes.
"""

import csv
import io
import stat
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from botocore.exceptions import ClientError

import list_undelivered_mail as lum

NOW = datetime(2026, 12, 18, 2, 10, tzinfo=timezone.utc)
THIS_HOUR = NOW.replace(minute=0)
OLD_HOUR = THIS_HOUR - timedelta(days=60)
SECRET_SUBJECT = 'Zebra <script>alert(1)</script>'
SECRETS = ['example.com', 'Zebra', 'msg-', 'emails/', '123456789012']


def denied(operation='Op'):
    return ClientError({'Error': {'Code': 'AccessDenied',
                                  'Message': 'no access to emails/msg-secret for alice@example.com'}}, operation)


def raw_email(ses_id, extra=b'', subject=SECRET_SUBJECT.encode()):
    return (extra + b'From: "Alice" <alice@example.com>\r\nSubject: ' + subject
            + b'\r\nMessage-ID: <' + ses_id.encode() + b'@example.com>\r\n\r\nBODY-MARKER\r\n')


class FakeAWS:
    """Stands in for a boto3 session and for every client it returns."""

    def __init__(self):
        self.versions, self.tags, self.bodies = [], {}, {}
        self.rules, self.logged = {}, []
        self.attempts = []       # Rows for the query that explains failures
        self.retention = 30
        self.oldest_log = NOW - timedelta(days=40)
        self.matched, self.success = {}, {}
        self.fail = set()        # Operations that raise AccessDenied
        self.fail_tags = set()   # Message IDs whose tags can't be read
        self.metric_status = 'Complete'
        self.ranges = []

    def add(self, ses_id, received, action=None, recipient='bob@example.com', raw=None, size=None):
        body = raw_email(ses_id) if raw is None else raw
        key = f'emails/{ses_id}'
        self.versions.append({'Key': key, 'VersionId': f'v-{ses_id}', 'LastModified': received,
                              'Size': len(body) if size is None else size})
        self.tags[key] = {} if action is None else {'action': action, 'recipient': recipient}
        self.bodies[key] = body

    def client(self, _name, **_kwargs):
        return self

    def check(self, operation):
        if operation in self.fail:
            raise denied(operation)

    def get_caller_identity(self):
        self.check('sts')
        return {'Account': '123456789012'}

    def get_paginator(self, operation):
        aws = self

        class Paginator:
            def paginate(self, **_kwargs):
                aws.check(operation)
                if operation == 'list_object_versions':
                    for v in aws.versions:  # One per page, to exercise paging
                        yield {'Versions': [v], 'DeleteMarkers': [{'Key': v['Key'], 'VersionId': 'marker'}]}
                    yield {}
                else:
                    yield {'Items': [
                        {'PK': {'S': f'ROUTE#{p}'}, 'SK': {'S': 'RULE#v1'},
                         'actions': {'L': [{'M': {'type': {'S': t}}} for t in types]}}
                        for p, types in aws.rules.items()]}
        return Paginator()

    def get_object_tagging(self, Bucket, Key, VersionId):
        if Key[len('emails/'):] in self.fail_tags:
            raise denied()
        return {'TagSet': [{'Key': k, 'Value': v} for k, v in self.tags[Key].items()]}

    def get_object(self, Bucket, Key, VersionId, Range):
        self.check('get_object')
        self.ranges.append(Range)
        end = int(Range.split('-')[1])
        return {'Body': io.BytesIO(self.bodies[Key][:end + 1])}

    def get_metric_data(self, **kwargs):
        self.check('get_metric_data')
        first = 'NextToken' not in kwargs  # Two pages, one per metric
        name, values = ('matched', self.matched) if first else ('success', self.success)
        values = {h: v for h, v in values.items() if kwargs['StartTime'] <= h < kwargs['EndTime']}
        response = {'MetricDataResults': [{'Id': name, 'StatusCode': self.metric_status,
                                           'Timestamps': list(values), 'Values': list(values.values())}]}
        if first:
            response['NextToken'] = 'more'
        return response

    def describe_log_groups(self, logGroupNamePrefix):
        self.check('describe_log_groups')
        group = {'logGroupName': logGroupNamePrefix}
        if self.retention:
            group['retentionInDays'] = self.retention
        return {'logGroups': [{'logGroupName': logGroupNamePrefix + '-other', 'retentionInDays': 1}, group]}

    def start_query(self, queryString, startTime, **_kwargs):
        self.check('start_query')
        if 'sort @timestamp asc' in queryString:
            rows = []
            if self.oldest_log:
                oldest = max(self.oldest_log, datetime.fromtimestamp(startTime, timezone.utc))
                rows = [{'@timestamp': oldest.strftime('%Y-%m-%d %H:%M:%S.000'), '@ptr': 'x'}]
        elif 'result="success"' in queryString:
            rows = [{'messageId': i, 'n': '1'} for i in self.logged]
        else:
            self.check('failure_notes')
            rows = self.attempts
        return {'queryId': rows}

    def get_query_results(self, queryId):
        return {'status': 'Complete', 'results': [
            [{'field': k, 'value': v} for k, v in row.items()] for row in queryId]}

    def get_queue_attributes(self, QueueUrl, AttributeNames):
        self.check('get_queue_attributes')
        return {'Attributes': {'ApproximateNumberOfMessages': '3', 'ApproximateNumberOfMessagesNotVisible': '1'}}


@pytest.fixture
def aws():
    fake = FakeAWS()
    fake.rules = {'bob@example.com': ['forward-to-gmail'], 'keep@example.com': ['store']}
    return fake


def full_scenario(aws):
    """At least one email in every category."""
    recent = NOW - timedelta(days=3)
    aws.add('msg-stored', recent, 'store', 'Bob@example.com')
    aws.add('msg-untagged', recent)
    aws.add('msg-unknown', recent, 'teleport')
    aws.add('msg-nolog', recent, 'forward-to-gmail')
    aws.add('msg-ok', recent, 'forward-to-gmail')
    aws.add('msg-jmap', recent, 'deliver-to-jmap')
    aws.add('msg-jmail', recent, 'deliver-to-jmail')
    aws.add('msg-new', NOW - timedelta(minutes=30), 'forward-to-gmail')
    for i in range(3):
        aws.add(f'msg-old{i}', OLD_HOUR + timedelta(minutes=i), 'forward-to-gmail_deliver-to-jmap')
    aws.add('msg-dropped', recent, 'silent-drop',
            raw=raw_email('msg-dropped', b'X-SES-Spam-Verdict: FAIL\r\nX-SES-Virus-Verdict: PASS\r\n'))
    aws.add('msg-bounced', recent, 'bounce', raw=raw_email(
        'msg-bounced', b'Authentication-Results: amazonses.com;\r\n spf=pass (x) client-ip=192.0.2.1;\r\n'
                       b' dkim=fail header.i=@example.com;\r\n dmarc=none header.from=example.com;\r\n'))
    aws.logged = ['msg-ok']
    aws.matched = {OLD_HOUR: 3}
    aws.success = {OLD_HOUR: 2}


def build(aws, days=122):
    return lum.build_report(aws, 'prod', 'ap-southeast-2', days, NOW)


def ids(report, category):
    return [f.email.ses_id for f in report.findings[category]]


def email(ses_id='msg-x', action='store', recipient='bob@example.com', received=None, size=1):
    return lum.Email(f'emails/{ses_id}', 'v', received or NOW - timedelta(days=1), size, action, recipient)


class TestCategories:
    def test_every_category(self, aws):
        full_scenario(aws)
        report = build(aws)
        assert ids(report, 'stored') == ['msg-stored']
        assert ids(report, 'never_routed') == ['msg-untagged']
        assert ids(report, 'unknown_action') == ['msg-unknown']
        assert ids(report, 'no_success') == ['msg-nolog']
        assert ids(report, 'metric_gap') == ['msg-old2', 'msg-old1', 'msg-old0']  # Newest first
        assert ids(report, 'dropped') == ['msg-dropped']
        assert ids(report, 'bounced') == ['msg-bounced']
        assert ids(report, 'unreadable') == []
        assert report.problems == []
        assert '1 of these 3 did not reach Gmail' in report.findings['metric_gap'][0].group
        assert report.findings['dropped'][0].note == 'Reason: spam'
        assert report.findings['bounced'][0].note == 'Sender checks: SPF pass, DKIM fail, DMARC none'
        assert any('Sent only to JMAP' in n for n in report.notes)
        assert any('Sent only to jmail' in n for n in report.notes)
        assert any('too recent' in n for n in report.notes)
        assert set(report.queues.values()) == {4}

    def test_untagged_recent_or_delivered_is_not_listed(self, aws):
        aws.add('msg-new', NOW - timedelta(hours=1))
        aws.add('msg-delivered', NOW - timedelta(days=1))
        aws.logged = ['msg-delivered']
        report = build(aws)
        assert ids(report, 'never_routed') == []
        assert len(report.notes) >= 2

    def test_untagged_older_than_logs_is_only_possible(self, aws):
        aws.add('msg-old', NOW - timedelta(days=50))
        assert build(aws).findings['never_routed'][0].certainty == lum.POSSIBLE

    def test_short_period_checks_every_email_in_logs(self, aws):
        aws.add('msg-edge', NOW - timedelta(days=5), 'forward-to-gmail')
        report = build(aws, days=5)
        assert ids(report, 'no_success') == ['msg-edge']
        assert report.unchecked == set()

    def test_earliest_version_used_and_setup_file_ignored(self, aws):
        aws.add('msg-a', NOW - timedelta(days=1), 'store')
        aws.versions.append({**aws.versions[0], 'VersionId': 'first', 'LastModified': NOW - timedelta(days=9)})
        aws.add('AMAZON_SES_SETUP_NOTIFICATION', NOW - timedelta(days=9))
        found = lum.list_emails(aws, 'b', NOW - timedelta(days=122))
        assert [(e.ses_id, e.version_id) for e in found] == [('msg-a', 'first')]
        assert lum.list_emails(aws, 'b', NOW - timedelta(days=5)) == []

    def test_no_metrics_does_not_flag_everything(self, aws):
        full_scenario(aws)
        aws.success = {}
        report = build(aws)
        assert ids(report, 'metric_gap') == []
        assert any('Metric comparison is unavailable' in p for p in report.problems)
        assert 'Not checked' in lum.render_html(report)

    def test_failed_log_search_does_not_flag_or_claim_none(self, aws):
        full_scenario(aws)
        aws.fail = {'start_query'}
        report = build(aws)
        assert ids(report, 'no_success') == []
        assert 'no_success' in report.unchecked and report.problems

    def test_incomplete_metrics_reported(self, aws):
        full_scenario(aws)
        aws.metric_status = 'PartialData'
        assert any('incomplete metrics' in p for p in build(aws).problems)


class TestStored:
    RULES = {'bob@example.com': ['forward-to-gmail'], 'keep@example.com': ['store'],
             '*@wild.example.com': ['forward-to-gmail'], 'o\'neil@example.com': ['forward-to-gmail']}

    @pytest.mark.parametrize('recipient,capitals,match', [
        ('Bob@example.com', 'Yes', 'Yes: exact address (forward-to-gmail)'),
        ('BOB+shop@example.com', 'Yes', 'Yes: address without its +tag (forward-to-gmail)'),
        ('x@Wild.Example.com', 'Yes', 'Yes: whole domain (forward-to-gmail)'),
        ('O_Neil@example.com', 'Yes', 'Yes: exact address (forward-to-gmail)'),
        ('nobody@example.com', 'No', 'No'),
    ])
    def test_capitals(self, recipient, capitals, match):
        f = lum.classify_stored(email(recipient=recipient), self.RULES)
        assert (f.capitals, f.lower_case_match, f.certainty) == (capitals, match, lum.CERTAIN)
        assert ('capital letters' in f.note) == (capitals == 'Yes')

    def test_catch_all(self):
        assert lum.match_rule('a@example.net', {'*': ['store']}) == ('catch-all', ['store'])

    def test_capitals_explained_even_with_store_catch_all(self):
        f = lum.classify_stored(email(recipient='Bob@example.com'), {**self.RULES, '*': ['store']})
        assert 'capital letters' in f.note

    def test_deliberate(self):
        f = lum.classify_stored(email(recipient='keep@example.com'), self.RULES)
        assert f.certainty == lum.DELIBERATE and f.note.startswith('Deliberate')

    def test_partly_delivered_looks_only_at_stored_address(self):
        f = lum.classify_stored(email(action='forward-to-gmail_store',
                                      recipient='bob@example.com_Bob@example.com'), self.RULES)
        assert f.note.startswith('Partly delivered')
        assert (f.certainty, f.capitals) == (lum.POSSIBLE, 'Yes')

    def test_rules_unavailable(self):
        assert lum.classify_stored(email(), None).lower_case_match == 'Not checked'

    def test_split_recipients(self):
        assert lum.split_recipients('a_b@example.com_c@x-y.example.com') == ['a_b@example.com', 'c@x-y.example.com']


class TestHourComparison:
    H = OLD_HOUR

    def test_surplus_in_next_hour_cancels(self):
        assert lum.find_shortfalls({self.H: 2}, {self.H: 1, self.H + lum.HOUR: 1}) == {}

    def test_partial_cancel(self):
        assert lum.find_shortfalls({self.H: 5}, {self.H: 2, self.H + lum.HOUR: 1}) == {self.H: 2}

    def test_surplus_used_once(self):
        h2, h3 = self.H + lum.HOUR, self.H + 2 * lum.HOUR
        assert lum.find_shortfalls({self.H: 1, h2: 0, h3: 1}, {h2: 1}) == {h3: 1}

    def test_surplus_in_distant_or_earlier_hour_does_not_cancel(self):
        matched = {self.H: 1}
        assert lum.find_shortfalls(matched, {self.H + 2 * lum.HOUR: 1}) == {self.H: 1}
        assert lum.find_shortfalls(matched, {self.H - lum.HOUR: 1}) == {self.H: 1}

    def test_candidates_include_last_five_minutes_of_previous_hour(self):
        emails = [email(f'm{i}', 'forward-to-gmail', received=self.H + timedelta(minutes=m), size=s)
                  for i, (m, s) in enumerate([(-6, 1), (-4, 1), (59, lum.LARGE_EMAIL), (60, 1)])]
        findings, unexplained = lum.classify_metric_gaps(emails, {self.H: 3}, set())
        assert [f.email.ses_id for f in findings] == ['m1', 'm2']
        assert findings[1].note == 'Large email'
        assert unexplained == 1

    def test_hours_covered_by_logs_are_skipped(self, aws):
        recent = THIS_HOUR - timedelta(days=5)
        aws.add('msg-ok', recent, 'forward-to-gmail')
        aws.logged = ['msg-ok']
        aws.matched, aws.success = {recent: 1, OLD_HOUR: 1}, {OLD_HOUR: 1}
        assert ids(build(aws), 'metric_gap') == []


def attempt_row(ses_id, message, when, error='', error_type=''):
    row = {'messageId': ses_id, 'message': message, 'lastTime': str(when)}
    return {**row, 'lastError': error, 'lastType': error_type} if error else row


class TestLogCoverage:
    def test_retention_limits_coverage_less_a_day(self, aws):
        assert lum.find_log_start(aws, 'g', NOW) == NOW - timedelta(days=29)

    def test_raised_retention_does_not_claim_deleted_logs(self, aws):
        aws.retention = 120
        assert lum.find_log_start(aws, 'g', NOW) == NOW - timedelta(days=40)

    def test_logs_kept_for_ever(self, aws):
        aws.retention = None
        assert lum.find_log_start(aws, 'g', NOW) == NOW - timedelta(days=40)

    def test_emails_are_checked_one_by_one_as_far_back_as_the_logs_go(self, aws):
        aws.retention, aws.oldest_log = 120, NOW - timedelta(days=100)
        aws.add('msg-a', OLD_HOUR, 'forward-to-gmail')
        aws.add('msg-b', OLD_HOUR, 'forward-to-gmail')
        aws.logged = ['msg-b']
        aws.matched, aws.success = {OLD_HOUR: 2}, {OLD_HOUR: 1}
        report = build(aws)
        assert ids(report, 'no_success') == ['msg-a']
        assert ids(report, 'metric_gap') == []

    @pytest.mark.parametrize('minutes_after_oldest,exact', [(-1, False), (1, False), (66, True)])
    def test_email_near_the_start_of_the_logs(self, aws, minutes_after_oldest, exact):
        aws.oldest_log = THIS_HOUR - timedelta(days=10)
        aws.add('msg-edge', aws.oldest_log + timedelta(minutes=minutes_after_oldest), 'forward-to-gmail')
        assert ids(build(aws), 'no_success') == (['msg-edge'] if exact else [])

    @pytest.mark.parametrize('break_logs', [
        lambda aws: aws.fail.add('describe_log_groups'), lambda aws: setattr(aws, 'oldest_log', None)])
    def test_without_logs_every_hour_is_compared(self, aws, break_logs):
        hour = THIS_HOUR - timedelta(days=3)
        aws.add('msg-a', hour, 'forward-to-gmail')
        aws.matched, aws.success = {hour: 1}, {OLD_HOUR: 1}
        break_logs(aws)
        report = build(aws)
        assert ids(report, 'no_success') == [] and 'no_success' in report.unchecked
        assert ids(report, 'metric_gap') == ['msg-a']
        assert report.problems


class TestFailureNotes:
    STARTED, FAILED, QUEUED = 'Processing email forward to Gmail', 'Action result', 'Queued message for retry'
    REFUSED = ('Gmail API error: <HttpError 413 when requesting https://example.com returned '
               '"alice@example.com Zebra">')

    @pytest.mark.parametrize('rows,note', [
        ([], 'The Gmail forwarder has no record of this email'),
        ([(STARTED, 1)], 'Started but never finished (probably timed out)'),
        ([('Email received by forwarder', 1)], 'Started but never finished (probably timed out)'),
        ([(STARTED, 1), (FAILED, 2, REFUSED, 'RuntimeError')],
         'Last attempt failed: Gmail refused it (HTTP 413, email too large)'),
        ([(FAILED, 2, REFUSED, 'RuntimeError'), (STARTED, 9)],
         'Started but never finished (probably timed out). '
         'An earlier attempt failed: Gmail refused it (HTTP 413, email too large)'),
        ([(FAILED, 2, REFUSED), (FAILED, 5, 'x', 'TimeoutError'), (FAILED, 3, REFUSED)],
         'Last attempt failed: error type TimeoutError'),
        ([(STARTED, 1), (QUEUED, 2)], 'Google rejected the sign-in token, so it was put aside to be tried again'),
    ])
    def test_notes(self, aws, rows, note):
        aws.add('msg-a', NOW - timedelta(days=3), 'forward-to-gmail')
        aws.attempts = [attempt_row('msg-a', *row) for row in rows] + [attempt_row('msg-other', self.FAILED, 9, 'x')]
        finding, = build(aws).findings['no_success']
        assert finding.note == note

    def test_written_out_times_are_understood(self):
        assert lum.log_time('2026-12-18 02:10:00.000') == lum.log_time(str(NOW.timestamp() * 1000))
        assert lum.log_time('nonsense') == 0

    @pytest.mark.parametrize('error_type,error', [
        ('', 'alice@example.com Zebra'), ('alice@example.com', 'x'), ('RuntimeError', 'emails/msg-1 Zebra'),
        ('', 'Failed to fetch email from S3: emails/msg-1'), ('RuntimeError', REFUSED)])
    def test_error_text_is_never_quoted(self, error_type, error):
        reason = lum.failure_reason(error_type, error)
        assert reason and not any(secret in reason for secret in SECRETS)

    def test_note_is_only_in_the_private_files(self, aws, tmp_path, capsys):
        aws.add('msg-a', NOW - timedelta(days=3), 'forward-to-gmail')
        aws.logged = ['msg-ok']
        aws.attempts = [attempt_row('msg-a', self.STARTED, 1)]
        assert run_main(aws, tmp_path / 'out') == 0
        assert 'never finished' not in ''.join(capsys.readouterr())
        for path in (tmp_path / 'out').iterdir():
            assert 'Started but never finished' in path.read_text(encoding='utf-8-sig')

    def test_failed_search_still_lists_the_email(self, aws):
        aws.add('msg-a', NOW - timedelta(days=3), 'forward-to-gmail')
        aws.fail = {'failure_notes'}
        report = build(aws)
        assert ids(report, 'no_success') == ['msg-a']
        assert report.problems


class TestLogs:
    def test_splits_when_limit_is_reached(self, monkeypatch):
        monkeypatch.setattr(lum, 'LOG_QUERY_LIMIT', 3)
        events = {i: f'm{i}' for i in range(10)}

        class Logs:
            def start_query(self, startTime, endTime, limit, **_kwargs):
                return {'queryId': [m for t, m in events.items() if startTime <= t <= endTime][:limit]}

            def get_query_results(self, queryId):
                return {'status': 'Complete', 'results': [[{'field': 'messageId', 'value': m}] for m in queryId]}

        start = datetime.fromtimestamp(0, timezone.utc)
        found = lum.read_logged_successes(Logs(), 'g', start, start + timedelta(seconds=9))
        assert found == set(events.values())

    def test_failed_query_raises(self):
        class Logs:
            def start_query(self, **_kwargs):
                return {'queryId': 'q'}

            def get_query_results(self, queryId):
                return {'status': 'Failed', 'results': []}

        with pytest.raises(lum.CheckError):
            lum.read_logged_successes(Logs(), 'g', NOW, NOW)


class TestHeaders:
    def test_folded_and_encoded(self):
        h = lum.parse_headers(b'From: =?utf-8?q?M=C4=81ia?= <maia@example.com>\r\n'
                              b'Subject: =?utf-8?b?S2lhIG9yYQ==?=\r\n and more\r\n'
                              b'Message-ID:\r\n <abc+1@example.com>\r\n')
        assert h['from'] == 'Māia <maia@example.com>'
        assert h['subject'] == 'Kia ora and more'
        assert h['message_id'] == 'abc+1@example.com'

    def test_malformed(self):
        h = lum.parse_headers(b'From alice Thu\r\nnot a header\r\n continued\r\nFrom: <<bad@@example.com\r\n'
                              b'Subject: =?nope?q?hi?= caf\xc3\xa9 \xff\x00\r\nMessage-ID: no-brackets\r\n')
        assert 'bad' in h['from']
        assert 'café' in h['subject'] and '\x00' not in h['subject']
        assert h['message_id'] == 'no-brackets'
        h['subject'].encode('utf-8')

    @pytest.mark.parametrize('raw', [b'', b'\xff\xfe\x00', b':', b'From:', b'From: ,;:<>@\r\nSubject: =?utf-8?b?!?=',
                                     b'Message-ID: <[]@>\r\nFrom: "unclosed <a@example.com'])
    def test_never_raises(self, raw):
        lum.parse_headers(raw)

    def test_only_trusts_ses_results_and_ignores_comments(self):
        h = lum.parse_headers(b'Authentication-Results: other.example.com; dmarc=pass\r\n'
                              b'Authentication-Results: amazonses.com;\r\n spf=fail (a (b; dmarc=pass) c);\r\n'
                              b' dkim=pass header.i=@a; dkim=fail header.i=@b; dmarc=fail\r\n')
        assert (h['spf'], h['dkim'], h['dmarc']) == ('fail', 'pass/fail', 'fail')
        assert lum.drop_reason(h) == 'Reason: failed the DMARC sender check'

    def test_first_verdict_wins(self):
        h = lum.parse_headers(b'X-SES-Virus-Verdict: FAIL\r\nX-SES-Virus-Verdict: PASS\r\n')
        assert lum.drop_reason(h) == 'Reason: virus'

    def test_reasons_unknown_when_absent(self):
        assert lum.drop_reason({}) == 'Reason: unknown'
        assert lum.bounce_reason({}) == 'Sender checks: SPF unknown, DKIM unknown, DMARC unknown'

    def test_range_grows_and_body_is_discarded(self, aws):
        aws.add('msg-long', NOW, 'store', raw=b'X-Pad: ' + b'a' * 70000 + b'\r\nSubject: hi\r\n\r\nBODY')
        aws.add('msg-huge', NOW, 'store', raw=b'X-Pad: ' + b'a' * 300000 + b'\r\n\r\nBODY')
        long, huge = lum.list_emails(aws, 'b', NOW)
        block, complete = lum.fetch_header_block(aws, 'b', long)
        assert complete and block.endswith(b'Subject: hi')
        assert aws.ranges == ['bytes=0-65535', 'bytes=0-262143']
        assert lum.fetch_header_block(aws, 'b', huge)[1] is False


def run_main(aws, out_dir, *extra):
    return lum.main(['--out-dir', str(out_dir), *extra], session=aws, now=NOW)


class TestOutput:
    def outputs(self, tmp_path):
        return next(tmp_path.glob('out/*.html')), next(tmp_path.glob('out/*.csv'))

    def test_end_to_end(self, aws, tmp_path, capsys):
        full_scenario(aws)
        assert run_main(aws, tmp_path / 'out') == 0
        shown = ''.join(capsys.readouterr())
        for secret in SECRETS:
            assert secret not in shown

        html_path, csv_path = self.outputs(tmp_path)
        assert stat.S_IMODE((tmp_path / 'out').stat().st_mode) == 0o700
        assert all(stat.S_IMODE(p.stat().st_mode) == 0o600 for p in (html_path, csv_path))
        page = html_path.read_text(encoding='utf-8')
        assert '<script' not in page and '&lt;script&gt;' in page
        assert 'BODY-MARKER' not in page + csv_path.read_text(encoding='utf-8-sig')
        assert 'src=' not in page and '@import' not in page
        assert '#search/in%3Aanywhere%20rfc822msgid%3Amsg-nolog%40example.com' in page
        rows = list(csv.DictReader(io.StringIO(csv_path.read_text(encoding='utf-8-sig'))))
        assert len(rows) == 9
        assert {r['Category'] for r in rows} == {t for k, (t, _) in lum.CATEGORIES.items() if k != 'unreadable'}

    def test_empty_categories(self, aws, tmp_path):
        assert run_main(aws, tmp_path / 'out', '--days', '5') == 0
        assert self.outputs(tmp_path)[0].read_text(encoding='utf-8').count('None found') == 7

    @pytest.mark.parametrize('failing,code', [
        ('sts', 1), ('list_object_versions', 1), ('scan', 2), ('start_query', 2),
        ('get_metric_data', 2), ('get_queue_attributes', 2), ('get_object', 2)])
    def test_errors_never_leak(self, aws, tmp_path, capsys, failing, code):
        full_scenario(aws)
        aws.fail = {failing}
        assert run_main(aws, tmp_path / 'out') == code
        shown = ''.join(capsys.readouterr())
        assert 'AccessDenied' in shown
        for secret in SECRETS:
            assert secret not in shown

    def test_unreadable_tags_are_counted_and_listed(self, aws, tmp_path, capsys):
        full_scenario(aws)
        aws.fail_tags = {'msg-ok'}
        assert run_main(aws, tmp_path / 'out') == 2
        shown = ''.join(capsys.readouterr())
        assert 'could not be read for 1 emails' in shown and 'msg-' not in shown
        page = self.outputs(tmp_path)[0].read_text(encoding='utf-8')
        assert 'This report is incomplete' in page and 'Could not be checked (1)' in page

    def test_all_tags_unreadable_stops(self, aws, tmp_path):
        aws.add('msg-a', NOW, 'store')
        aws.fail_tags = {'msg-a'}
        assert run_main(aws, tmp_path / 'out') == 1

    def test_unexpected_error_does_not_leak(self, aws, tmp_path, capsys, monkeypatch):
        def broken(_report):
            raise ValueError('alice@example.com Zebra')
        monkeypatch.setattr(lum, 'render_html', broken)
        assert run_main(aws, tmp_path / 'out') == 1
        shown = ''.join(capsys.readouterr())
        assert 'ValueError' in shown and 'example.com' not in shown

    def test_refuses_inside_repository(self, aws, tmp_path, capsys):
        inside = Path(lum.__file__).resolve().parent.parent / 'private-out'
        assert run_main(aws, inside) == 1
        assert not inside.exists()
        (tmp_path / 'other' / '.git').mkdir(parents=True)
        (tmp_path / 'link').symlink_to(tmp_path / 'other')
        assert run_main(aws, tmp_path / 'link' / 'out') == 1
        assert not (tmp_path / 'other' / 'out').exists()
        assert 'git repository' in capsys.readouterr().err

    @pytest.mark.parametrize('value,expected', [
        ('=1+1', "'=1+1"), ('+64', "'+64"), ('-x', "'-x"), ('@a', "'@a"), (' =1', "' =1"), ('hi', 'hi'), ('', '')])
    def test_csv_cell(self, value, expected):
        assert lum.csv_cell(value) == expected

    def test_dates(self):
        assert lum.nz_time(NOW) == '18 Dec 2026, 3:10 pm'
        e = email(received=NOW)
        assert lum.row_values(lum.Finding(e, lum.CERTAIN))['Expires (about)'] == '17 Apr 2027'
