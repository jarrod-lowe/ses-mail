"""Dead-letter queues, retries and alarms that must exist in the Terraform."""

import json

import hcl2
import pytest

from conftest import MODULE_DIR


def clean(value):
    """Drop the quotes some python-hcl2 versions keep around strings."""
    if isinstance(value, dict):
        return {str(key).strip('"'): clean(item) for key, item in value.items()}
    if isinstance(value, list):
        return [clean(item) for item in value]
    return value.strip('"') if isinstance(value, str) else value


def load_blocks(block_type):
    found = {}
    for path in sorted(MODULE_DIR.glob("*.tf")):
        with path.open() as handle:
            for block in clean(hcl2.load(handle)).get(block_type, []):
                for kind, named in block.items():
                    found.setdefault(kind, {}).update(named)
    return found


RESOURCES = load_blocks("resource")
HANDLERS = ["gmail_forwarder", "bouncer", "jmap_deliverer", "event_keeper"]


def alarms_on(namespace, *metrics):
    # AWS documents the EventBridge DLQ metrics as both "Dlq" and "DLQ".
    wanted = [metric.lower() for metric in metrics]
    return [
        name for name, alarm in RESOURCES["aws_cloudwatch_metric_alarm"].items()
        if namespace in json.dumps(alarm) and any(m in json.dumps(alarm).lower() for m in wanted)
    ]


@pytest.mark.parametrize("handler", HANDLERS)
def test_eventbridge_may_write_to_the_dead_letter_queue(handler):
    """Without a queue policy EventBridge cannot use the DLQ and drops the event."""
    target = f"aws_sqs_queue.{handler}_dlq"
    policies = RESOURCES["aws_sqs_queue_policy"].values()

    assert any(target in str(policy["queue_url"]) for policy in policies)


@pytest.mark.parametrize("handler", HANDLERS)
def test_eventbridge_retries_for_a_day(handler):
    """24 hours and 185 attempts are the AWS defaults; ours are cut to 2 attempts."""
    retry = RESOURCES["aws_cloudwatch_event_target"][handler]["retry_policy"][0]

    assert retry["maximum_retry_attempts"] == 185
    assert retry["maximum_event_age_in_seconds"] == 86400


def test_eventbridge_delivery_failures_raise_an_alarm():
    assert alarms_on("AWS/Events", "InvocationsFailedToBeSentToDlq", "FailedInvocations")


def test_router_has_somewhere_to_put_failed_events():
    """Lambda discards an async event after three failures unless told otherwise."""
    router = RESOURCES["aws_lambda_function"]["router_enrichment"]
    destinations = json.dumps(RESOURCES.get("aws_lambda_function_event_invoke_config", {}))

    assert "dead_letter_config" in router or (
        "router_enrichment" in destinations and "on_failure" in destinations)


def test_dropped_router_events_raise_an_alarm():
    """Throttled events expire without counting as Lambda errors."""
    assert alarms_on("AWS/Lambda", "AsyncEventsDropped")


def test_sns_subscription_has_a_dead_letter_queue():
    """SNS discards the message at once if it is not allowed to invoke the router."""
    assert "redrive_policy" in RESOURCES["aws_sns_topic_subscription"]["router_enrichment"]


def test_ses_receipt_failures_raise_an_alarm():
    """Covers SES failing to write to S3 or to notify SNS."""
    assert alarms_on("AWS/SES", "PublishExpired", "PublishFailure")


def test_router_knows_whether_jmap_is_deployed():
    """With JMAP off there is no rule for deliver-to-jmap, so the email goes nowhere."""
    environment = RESOURCES["aws_lambda_function"]["router_enrichment"]["environment"]

    assert "jmap_deployment" in json.dumps(environment)


def test_router_knows_whether_jmail_is_connected():
    environment = RESOURCES["aws_lambda_function"]["router_enrichment"]["environment"]

    assert "jmail_deployment" in json.dumps(environment)


@pytest.mark.parametrize("handler", ["gmail_forwarder", "jmap_deliverer", "event_keeper"])
def test_visibility_timeout_is_six_times_the_lambda_timeout(handler):
    """If a message reappears while still being processed it is delivered twice."""
    timeout = RESOURCES["aws_lambda_function"][handler]["timeout"]
    visibility = RESOURCES["aws_sqs_queue"][handler]["visibility_timeout_seconds"]

    assert visibility >= 6 * timeout
