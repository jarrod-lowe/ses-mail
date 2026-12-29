"""The event keeper must see every email, and touch nothing but its own objects."""

import json

import hcl2
import pytest

from conftest import MODULE_DIR
from test_infrastructure_loss import RESOURCES, clean


def load_policy_documents():
    found = {}
    for path in sorted(MODULE_DIR.glob("*.tf")):
        with path.open() as handle:
            for block in clean(hcl2.load(handle)).get("data", []):
                found.update(block.get("aws_iam_policy_document", {}))
    return found


POLICIES = load_policy_documents()


def test_rule_matches_every_router_event():
    """Any filter on actions would leave out mail that is stored, dropped or bounced."""
    pattern = RESOURCES["aws_cloudwatch_event_rule"]["event_keeper"]["event_pattern"]

    assert "ses.email.router" in pattern
    assert "Email Routing Decision" in pattern
    assert "actions" not in pattern
    assert "count" not in RESOURCES["aws_cloudwatch_event_rule"]["event_keeper"]


def test_lambda_may_only_write_under_its_own_prefix():
    s3 = [
        statement for statement in POLICIES["lambda_event_keeper_access"]["statement"]
        if any("s3:" in action for action in statement["actions"])
    ]

    assert len(s3) == 1
    assert s3[0]["actions"] == ["s3:PutObject"]
    assert s3[0]["resources"] == ["${aws_s3_bucket.email_storage.arn}/jmail-events/*"]


def test_kept_events_expire_with_the_raw_emails():
    """The bucket's one lifecycle rule has no filter, so it covers the new prefix."""
    rules = RESOURCES["aws_s3_bucket_lifecycle_configuration"]["email_storage"]["rule"]

    assert len(rules) == 1
    assert not {"prefix", "tag", "and"} & set(rules[0]["filter"][0])
    assert "email_retention_days" in str(rules[0]["expiration"][0]["days"])


def test_dead_letter_queue_keeps_messages_for_14_days():
    assert RESOURCES["aws_sqs_queue"]["event_keeper_dlq"]["message_retention_seconds"] == 1209600


@pytest.mark.parametrize("metric, watched", [
    ("ApproximateNumberOfMessagesVisible", "aws_sqs_queue.event_keeper_dlq"),
    ("ApproximateAgeOfOldestMessage", "aws_sqs_queue.event_keeper_dlq"),
    ("FailedInvocations", "aws_cloudwatch_event_rule.event_keeper"),
    ("InvocationsFailedToBeSentToDlq", "aws_cloudwatch_event_rule.event_keeper"),
])
def test_failures_raise_an_alarm_when_monitoring_is_on(metric, watched):
    alarms = [
        alarm for alarm in RESOURCES["aws_cloudwatch_metric_alarm"].values()
        if alarm["metric_name"] == metric and watched in json.dumps(alarm["dimensions"])
    ]

    assert len(alarms) == 1
    assert "monitoring_enabled" in str(alarms[0]["count"])
