"""Limits, permissions and alarms for the Gmail path."""

import re

import hcl2
import pytest

from conftest import LAMBDA_DIR, MODULE_DIR
from test_infrastructure_loss import RESOURCES, clean

ALARMS = RESOURCES["aws_cloudwatch_metric_alarm"]
FORWARDER = RESOURCES["aws_lambda_function"]["gmail_forwarder"]


def alarms_for(metric, dimension):
    return [alarm for alarm in ALARMS.values()
            if alarm["metric_name"] == metric and dimension in str(alarm.get("dimensions"))]


def test_client_timeout_is_below_the_lambda_timeout():
    source = (LAMBDA_DIR / "gmail_forwarder.py").read_text()
    client_timeout = int(re.search(r"^GMAIL_HTTP_TIMEOUT_SECONDS = (\d+)$", source, re.M).group(1))

    assert client_timeout < FORWARDER["timeout"]


def test_state_machine_waits_for_longer_than_the_lambda_timeout():
    text = (MODULE_DIR / "stepfunctions" / "retry-processor.yaml").read_text()
    task_timeout = int(re.search(r"TimeoutSeconds: (\d+)", text).group(1))

    assert task_timeout > FORWARDER["timeout"]


def test_only_the_gmail_rule_may_write_to_the_gmail_dead_letter_queue():
    with (MODULE_DIR / "eventbridge.tf").open() as handle:
        blocks = clean(hcl2.load(handle))["data"]
    documents = {name: body for block in blocks for name, body in block.get("aws_iam_policy_document", {}).items()}
    statement, = documents["gmail_forwarder_dlq_eventbridge_access"]["statement"]

    assert "aws_sqs_queue.gmail_forwarder_dlq.arn" in str(statement["resources"])
    condition, = statement["condition"]
    assert (condition["test"], condition["variable"]) == ("ArnEquals", "aws:SourceArn")
    assert "aws_cloudwatch_event_rule.gmail_forwarder.arn" in str(condition["values"])


@pytest.mark.parametrize("metric", ["FailedInvocations", "InvocationsFailedToBeSentToDlq"])
def test_gmail_rule_has_delivery_alarms(metric):
    alarm, = alarms_for(metric, "aws_cloudwatch_event_rule.gmail_forwarder.name")

    assert set(alarm["dimensions"]) >= {"EventBusName", "RuleName"}


@pytest.mark.parametrize("metric", ["PublishFailure", "PublishExpired"])
def test_receipt_rule_has_alarms(metric):
    assert alarms_for(metric, "aws_ses_receipt_rule.main.name")


@pytest.mark.parametrize("queue", [
    "gmail_forwarder_dlq", "gmail_forwarder_retry", "gmail_forwarder_retry_dlq", "router_enrichment_dlq"])
def test_messages_near_expiry_raise_an_alarm(queue):
    week, = [alarm for alarm in alarms_for("ApproximateAgeOfOldestMessage", f"aws_sqs_queue.{queue}.name")
             if alarm["threshold"] == 604800]

    assert week["statistic"] == "Maximum"


@pytest.mark.parametrize("group", ["lambda_router_logs", "lambda_gmail_forwarder_logs"])
def test_logs_last_as_long_as_the_raw_emails(group):
    """90 days in S3, then 30 more as an old version."""
    assert RESOURCES["aws_cloudwatch_log_group"][group]["retention_in_days"] == 120
