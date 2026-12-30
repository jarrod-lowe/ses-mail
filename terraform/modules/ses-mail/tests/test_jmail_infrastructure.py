"""The rule to jmail's queue: only the jmail block may leave, and only where jmail is on."""

import json
import re

import pytest

from test_event_keeper_infrastructure import load_policy_documents
from test_infrastructure_loss import RESOURCES, load_blocks

RULE = RESOURCES["aws_cloudwatch_event_rule"].get("jmail", {})
TARGET = RESOURCES["aws_cloudwatch_event_target"].get("jmail", {})
ADDRESS = load_blocks("data").get("aws_ssm_parameter", {}).get("jmail_queue_arn", {})
DLQ = RESOURCES["aws_sqs_queue"].get("jmail_dlq", {})
DLQ_POLICY = RESOURCES["aws_sqs_queue_policy"].get("jmail_dlq_eventbridge", {})
DLQ_ACCESS = load_policy_documents().get("jmail_dlq_eventbridge_access", {})
ALARMS = {
    name: alarm for name, alarm in RESOURCES["aws_cloudwatch_metric_alarm"].items() if name.startswith("jmail_")
}


def test_rule_has_the_name_that_jmails_queue_lets_in():
    """jmail-email's queue policy names this rule and bus, so a rename stops all delivery."""
    assert RULE["name"] == "ses-mail-route-to-jmail-${var.environment}"
    assert RULE["event_bus_name"] == "${aws_cloudwatch_event_bus.email_routing.name}"


def test_rule_matches_only_email_whose_rule_asks_for_jmail():
    pattern = RULE["event_pattern"]

    assert "ses.email.router" in pattern
    assert "Email Routing Decision" in pattern
    assert "deliver-to-jmail" in pattern
    assert "forward-to-gmail" not in pattern


def test_tags_hold_only_characters_that_aws_accepts():
    """AWS refuses the resource otherwise, and a plan doesn't show it."""
    for value in [value for block in (RULE, DLQ, *ALARMS.values()) for value in block["tags"].values()]:
        assert re.fullmatch(r"[\w .:/=+@-]*", re.sub(r"\$\{.*?\}", "", value)), value


def test_only_the_jmail_block_is_passed_on():
    """The rest of the event holds the subject and headers."""
    assert TARGET["input_path"] == "$.detail.jmail"
    assert "input_transformer" not in TARGET


def test_nothing_is_made_where_jmail_is_off():
    for block in (RULE, TARGET, ADDRESS, DLQ, DLQ_POLICY, DLQ_ACCESS, *ALARMS.values()):
        assert "var.jmail_deployment != null" in str(block["count"])


def test_queue_address_is_the_one_jmail_email_publishes():
    assert ADDRESS["name"] == "/published/${var.jmail_deployment}/jmail-email/received/arn"
    assert "aws_ssm_parameter.jmail_queue_arn" in TARGET["arn"]


def test_only_the_queue_policy_decides_what_gets_in():
    """With a role, ses-mail's own permissions would be used in place of that policy."""
    assert TARGET
    assert "role_arn" not in TARGET
    assert "jmail_queue_arn" not in json.dumps(load_policy_documents())


def test_eventbridge_retries_for_a_day():
    retry = TARGET["retry_policy"][0]

    assert retry["maximum_retry_attempts"] == 185
    assert retry["maximum_event_age_in_seconds"] == 86400


def test_undelivered_events_are_kept_for_14_days():
    assert DLQ["name"] == "ses-mail-jmail-dlq-${var.environment}"
    assert DLQ["message_retention_seconds"] == 1209600
    assert "aws_sqs_queue.jmail_dlq" in TARGET["dead_letter_config"][0]["arn"]


def test_only_the_jmail_rule_may_write_to_the_dead_letter_queue():
    assert "aws_sqs_queue.jmail_dlq" in DLQ_POLICY["queue_url"]
    assert "jmail_dlq_eventbridge_access" in DLQ_POLICY["policy"]

    [statement] = DLQ_ACCESS["statement"]
    [principal] = statement["principals"]
    [condition] = statement["condition"]
    assert [action.lower() for action in statement["actions"]] == ["sqs:sendmessage"]
    assert (principal["type"], principal["identifiers"]) == ("Service", ["events.amazonaws.com"])
    assert condition["test"] == "ArnEquals"
    assert condition["variable"] == "aws:SourceArn"
    assert condition["values"] == ["${aws_cloudwatch_event_rule.jmail[0].arn}"]


def test_the_dead_letter_queue_is_ready_before_events_are_sent():
    assert "aws_sqs_queue_policy.jmail_dlq_eventbridge" in str(TARGET["depends_on"])


@pytest.mark.parametrize("metric, statistic, threshold, watched", [
    ("ApproximateNumberOfMessagesVisible", "Maximum", 0, "aws_sqs_queue.jmail_dlq"),
    ("ApproximateAgeOfOldestMessage", "Maximum", 604800, "aws_sqs_queue.jmail_dlq"),
    ("InvocationsFailedToBeSentToDlq", "Sum", 0, "aws_cloudwatch_event_rule.jmail"),
])
def test_undelivered_events_raise_an_alarm_when_monitoring_is_on(metric, statistic, threshold, watched):
    [alarm] = [alarm for alarm in ALARMS.values() if alarm["metric_name"] == metric]

    assert watched in json.dumps(alarm["dimensions"])
    assert alarm["comparison_operator"] == "GreaterThanThreshold"
    assert (alarm["statistic"], alarm["threshold"]) == (statistic, threshold)
    assert alarm["alarm_actions"] == ["${var.alarm_sns_topic_arn}"]
    assert "var.monitoring_enabled" in alarm["count"]


def test_there_is_no_second_alarm_for_the_same_failure():
    """Only EventBridge writes to this DLQ, so FailedInvocations would repeat the first alarm."""
    assert len(ALARMS) == 3
