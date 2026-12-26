"""Handlers must report failed SQS messages by messageId."""

import json
from unittest.mock import MagicMock

import pytest

from conftest import load_lambda


def sqs_event():
    """Two messages: neither has a target, so both fail."""
    body = json.dumps({"detail": {"originalMessageId": "msg-1", "actions": {}}})
    return {"Records": [
        {"messageId": f"id-{n}", "receiptHandle": f"handle-{n}", "body": body} for n in (1, 2)
    ]}


def failed_ids(response):
    return [failure["itemIdentifier"] for failure in response["batchItemFailures"]]


def test_gmail_forwarder_reports_message_ids():
    gmail = load_lambda("gmail_forwarder")
    gmail.build_gmail_service = MagicMock()

    assert failed_ids(gmail.lambda_handler(sqs_event(), None)) == ["id-1", "id-2"]


def test_gmail_forwarder_reports_message_ids_when_requeue_fails():
    gmail = load_lambda("gmail_forwarder")
    gmail.build_gmail_service = MagicMock(side_effect=RuntimeError("invalid_grant"))
    gmail.queue_for_retry = MagicMock(side_effect=RuntimeError("SQS unavailable"))

    assert failed_ids(gmail.lambda_handler(sqs_event(), None)) == ["id-1", "id-2"]


def test_jmap_deliverer_reports_message_ids():
    jmap = load_lambda("jmap_deliverer")

    assert failed_ids(jmap.lambda_handler(sqs_event(), None)) == ["id-1", "id-2"]
