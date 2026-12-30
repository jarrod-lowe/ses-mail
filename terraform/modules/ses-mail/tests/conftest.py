"""Shared helpers for the mail-loss tests.

Each Lambda module is loaded fresh with fake AWS clients, so nothing here can
reach AWS. All message data is synthetic.
"""

import importlib.util
import json
import os
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

MODULE_DIR = Path(__file__).resolve().parent.parent
LAMBDA_DIR = MODULE_DIR / "lambda"

LAMBDA_ENV = {
    "ALLOWED_ACCOUNT_ID": "123456789012",
    "ALLOWED_ROLE_NAME": "jmail-email-test-receive",
    "AWS_DEFAULT_REGION": "ap-southeast-2",
    "DYNAMODB_TABLE_NAME": "test-table",
    "EMAIL_BUCKET": "test-bucket",
    "ENVIRONMENT": "test",
    "RETRY_QUEUE_URL": "https://sqs.invalid/retry",
    "JMAP_API_URL_PARAMETER": "/test/url",
    "METRICS_ENABLED": "true",
}


def load_lambda(name):
    """Import a Lambda source file with fake boto3 clients and X-Ray."""
    clients = {}

    def fake_client(service, **_kwargs):
        return clients.setdefault(service, MagicMock(name=service))

    spec = importlib.util.spec_from_file_location(f"loss_{name}", LAMBDA_DIR / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    fake_xray = {"aws_xray_sdk.core": MagicMock(), "aws_xray_sdk.ext.util": MagicMock()}
    with patch.dict(os.environ, LAMBDA_ENV), \
            patch("boto3.client", side_effect=fake_client), \
            patch.dict(sys.modules, fake_xray):
        spec.loader.exec_module(module)
    module.fake_clients = clients
    return module


@pytest.fixture
def router():
    module = load_lambda("router_enrichment")
    module.ssm.get_parameter.side_effect = RuntimeError("no test token")
    module.eventbridge.put_events.return_value = {"FailedEntryCount": 0, "Entries": [{"EventId": "1"}]}
    module.PUBLISH_BACKOFF_SECONDS = 0
    return module


def rule_item(*actions, **extra):
    """Build a DynamoDB routing rule holding the given (type, target) actions."""
    action_list = []
    for action_type, target in actions:
        action = {"type": {"S": action_type}}
        if target:
            action["target"] = {"S": target}
        action_list.append({"M": action})
    return {"Item": {"actions": {"L": action_list}, "enabled": {"BOOL": True}, **extra}}


def sns_event(message_id="msg-1", recipients=("user@example.com",)):
    """Build the event SNS sends to the router for one clean email."""
    passed = {"status": "PASS"}
    message = {
        "mail": {"messageId": message_id, "source": "sender@example.net", "headers": []},
        "receipt": {
            "recipients": list(recipients),
            "spamVerdict": passed,
            "virusVerdict": passed,
            "spfVerdict": passed,
            "dkimVerdict": passed,
            "dmarcVerdict": passed,
            "action": {"type": "S3", "bucketName": "test-bucket", "objectKey": f"emails/{message_id}"},
        },
    }
    return {"Records": [{"EventSource": "aws:sns", "Sns": {"Message": json.dumps(message)}}]}


def published_actions(router):
    """Return the action counts of the only event the router published."""
    entries = router.eventbridge.put_events.call_args.kwargs["Entries"]
    actions = json.loads(entries[0]["Detail"])["actions"]
    return {name: value["count"] for name, value in actions.items() if value["count"]}
