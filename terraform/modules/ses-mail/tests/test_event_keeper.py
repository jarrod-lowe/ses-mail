"""The event keeper stores the fields jmail will need, and nothing else."""

import copy
import json
import logging

import pytest

from conftest import load_lambda

PASS = {"status": "PASS"}
SUBJECT = "Synthetic subject"
SENDER = "sender@example.net"


@pytest.fixture
def keeper():
    return load_lambda("event_keeper")


def router_event(**receipt):
    """Build the event the router publishes, as EventBridge puts it on the queue."""
    return {
        "source": "ses.email.router",
        "detail-type": "Email Routing Decision",
        "detail": {
            "originalMessageId": "msg-1",
            "ses": {
                "mail": {
                    "messageId": "msg-1",
                    "timestamp": "2026-12-29T23:59:59.500Z",
                    "source": SENDER,
                    "headers": [{"name": "Subject", "value": SUBJECT}],
                    "commonHeaders": {"subject": SUBJECT},
                },
                "receipt": {
                    "recipients": ["user@example.com", "other@example.com"],
                    "spfVerdict": PASS,
                    "dkimVerdict": PASS,
                    "dmarcVerdict": PASS,
                    "spamVerdict": PASS,
                    "virusVerdict": PASS,
                    "action": {"type": "S3", "bucketName": "test-bucket", "objectKey": "emails/msg-1"},
                    **receipt,
                },
            },
            "actions": {
                "forward-to-gmail": {
                    "count": 1,
                    "targets": [{"target": "user@example.com", "destination": "me@example.org", "metadata": {}}],
                },
                "store": {"count": 0, "targets": []},
            },
        },
    }


def sqs_event(*bodies):
    return {"Records": [
        {"messageId": f"id-{n}", "receiptHandle": f"handle-{n}",
         "body": body if isinstance(body, str) else json.dumps(body)}
        for n, body in enumerate(bodies, 1)
    ]}


def failed_ids(response):
    return [failure["itemIdentifier"] for failure in response["batchItemFailures"]]


def kept(keeper, event):
    """Handle one event and return what was stored for it."""
    assert failed_ids(keeper.lambda_handler(sqs_event(event), None)) == []
    keeper.s3.put_object.assert_called_once()
    return json.loads(keeper.s3.put_object.call_args.kwargs["Body"])


def add_canary_header(event):
    event["detail"]["ses"]["mail"]["headers"].append({"name": "x-canary-id", "value": "canary-1"})


def test_keeps_exactly_the_agreed_fields(keeper):
    assert kept(keeper, router_event(dmarcPolicy="quarantine")) == {
        "version": 1,
        "sesMessageId": "msg-1",
        "receivedAt": "2026-12-29T23:59:59.500Z",
        "recipients": ["user@example.com", "other@example.com"],
        "verdicts": {"spf": "PASS", "dkim": "PASS", "dmarc": "PASS", "spam": "PASS", "virus": "PASS"},
        "dmarcPolicy": "quarantine",
        "canaryId": None,
    }


def test_stored_under_the_day_and_message_id(keeper):
    kept(keeper, router_event())
    call = keeper.s3.put_object.call_args.kwargs

    assert call["Bucket"] == "test-bucket"
    assert call["Key"] == "jmail-events/2026-12-29/msg-1.json"
    assert call["ContentType"] == "application/json"


def test_a_repeat_overwrites_the_same_object(keeper):
    keeper.lambda_handler(sqs_event(router_event(), router_event()), None)
    first, second = keeper.s3.put_object.call_args_list

    assert first == second


@pytest.mark.parametrize("verdict", ["spf", "dkim", "dmarc", "spam", "virus"])
def test_mail_that_fails_a_check_is_kept_with_its_verdict(keeper, verdict):
    record = kept(keeper, router_event(**{f"{verdict}Verdict": {"status": "FAIL"}}))

    assert record["verdicts"].pop(verdict) == "FAIL"
    assert set(record["verdicts"].values()) == {"PASS"}


def test_no_dmarc_policy_is_null(keeper):
    assert kept(keeper, router_event())["dmarcPolicy"] is None


def test_canary_id_is_kept_when_the_rule_is_the_canary_rule(keeper):
    event = router_event()
    add_canary_header(event)
    event["detail"]["actions"]["forward-to-gmail"]["targets"][0]["metadata"] = {"canary": True}

    assert kept(keeper, event)["canaryId"] == "canary-1"


def test_canary_header_on_ordinary_mail_is_ignored(keeper):
    """Anyone can send the header, so it only counts at the canary's address."""
    event = router_event()
    add_canary_header(event)

    assert kept(keeper, event)["canaryId"] is None


def test_canary_rule_without_the_header_is_null(keeper):
    event = router_event()
    event["detail"]["actions"]["forward-to-gmail"]["targets"][0]["metadata"] = {"canary": True}

    assert kept(keeper, event)["canaryId"] is None


@pytest.mark.parametrize("part, field", [
    ("mail", "messageId"),
    ("mail", "timestamp"),
    ("receipt", "recipients"),
    ("receipt", "spfVerdict"),
    ("receipt", "dkimVerdict"),
    ("receipt", "dmarcVerdict"),
    ("receipt", "spamVerdict"),
    ("receipt", "virusVerdict"),
])
@pytest.mark.parametrize("blank", [True, False])
def test_a_missing_or_empty_field_fails(keeper, part, field, blank):
    event = copy.deepcopy(router_event())
    if blank:
        event["detail"]["ses"][part][field] = None
    else:
        del event["detail"]["ses"][part][field]

    assert failed_ids(keeper.lambda_handler(sqs_event(event), None)) == ["id-1"]
    keeper.s3.put_object.assert_not_called()


@pytest.mark.parametrize("body", ["not json", "[]", "{}", '{"detail": null}'])
def test_only_the_malformed_message_fails(keeper, body):
    response = keeper.lambda_handler(sqs_event(body, router_event()), None)

    assert failed_ids(response) == ["id-1"]
    keeper.s3.put_object.assert_called_once()


def test_a_storage_failure_is_reported(keeper):
    keeper.s3.put_object.side_effect = RuntimeError("S3 unavailable")

    assert failed_ids(keeper.lambda_handler(sqs_event(router_event()), None)) == ["id-1"]


@pytest.mark.parametrize("storage_error", [None, RuntimeError("S3 unavailable")])
def test_logs_hold_no_addresses_or_subject(keeper, storage_error):
    lines = []

    class Capture(logging.Handler):
        def emit(self, record):
            lines.append(repr(record.__dict__))

    handler = Capture()
    keeper.logger.addHandler(handler)
    keeper.s3.put_object.side_effect = storage_error
    bad = router_event(recipients=["user@example.com"], spfVerdict=None)
    try:
        keeper.lambda_handler(sqs_event(router_event(), bad), None)
    finally:
        keeper.logger.removeHandler(handler)

    logged = "\n".join(lines)
    assert "msg-1" in logged
    assert "@example" not in logged
    assert SUBJECT not in logged
