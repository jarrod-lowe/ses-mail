"""The rule to jmail's queue: only the jmail block may leave, and only where jmail is on."""

import json
import re

from test_event_keeper_infrastructure import load_policy_documents
from test_infrastructure_loss import RESOURCES, load_blocks

RULE = RESOURCES["aws_cloudwatch_event_rule"].get("jmail", {})
TARGET = RESOURCES["aws_cloudwatch_event_target"].get("jmail", {})
ADDRESS = load_blocks("data").get("aws_ssm_parameter", {}).get("jmail_queue_arn", {})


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
    """EventBridge refuses the rule otherwise, and a plan doesn't show it."""
    for value in RULE["tags"].values():
        assert re.fullmatch(r"[\w .:/=+@-]*", re.sub(r"\$\{.*?\}", "", value)), value


def test_only_the_jmail_block_is_passed_on():
    """The rest of the event holds the subject and headers."""
    assert TARGET["input_path"] == "$.detail.jmail"
    assert "input_transformer" not in TARGET


def test_nothing_is_made_where_jmail_is_off():
    for block in (RULE, TARGET, ADDRESS):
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
