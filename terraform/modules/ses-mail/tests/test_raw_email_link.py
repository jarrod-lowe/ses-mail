"""The raw email endpoint: one role gets a short link to one email, and nobody else gets anything."""

import json
import logging
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs, urlsplit

import boto3
import pytest
from botocore.exceptions import ClientError, EndpointConnectionError
from botocore.stub import Stubber

from conftest import load_lambda

ACCOUNT = "123456789012"
ROLE = "jmail-email-test-receive"
CALLER = f"arn:aws:sts::{ACCOUNT}:assumed-role/{ROLE}/session-1"
MESSAGE_ID = "0f1e2d3c4b5a69788796a5b4c3d2e1f0abcdef01"
KEY = f"emails/{MESSAGE_ID}"


@pytest.fixture
def endpoint(monkeypatch):
    """The Lambda, with a real S3 client that signs links but never reaches AWS."""
    monkeypatch.delenv("AWS_CREDENTIAL_EXPIRATION", raising=False)
    module = load_lambda("raw_email_link")
    module.s3 = boto3.client(
        "s3", region_name="ap-southeast-2", config=module.S3_CONFIG,
        aws_access_key_id="synthetic", aws_secret_access_key="synthetic", aws_session_token="synthetic",
    )
    with Stubber(module.s3) as stub:
        module.stub = stub
        yield module


def holds(endpoint, *keys):
    """Expect one search of the bucket, which finds these keys."""
    endpoint.stub.add_response(
        "list_objects_v2", {"Contents": [{"Key": key} for key in keys]} if keys else {},
        {"Bucket": "test-bucket", "Prefix": KEY, "MaxKeys": 1},
    )


def request(caller=CALLER, message_id=MESSAGE_ID):
    return {
        "version": "2.0",
        "routeKey": "GET /v1/emails/{id}/link",
        "pathParameters": {"id": message_id},
        "requestContext": {"authorizer": {"iam": {"userArn": caller}}},
    }


def ask(endpoint, *args, **kwargs):
    """Ask for a link, and return the status and body."""
    response = endpoint.lambda_handler(request(*args, **kwargs), None)
    assert response["headers"] == {"Content-Type": "application/json", "Cache-Control": "no-store"}
    return response["statusCode"], json.loads(response["body"])


def refusal(answer):
    """Return the status and code of an answer that must be an error and hold no link."""
    status, body = answer
    assert set(body) == {"error"}
    assert set(body["error"]) == {"code", "message"}
    return status, body["error"]["code"]


@pytest.fixture
def logged(endpoint):
    lines = []

    class Capture(logging.Handler):
        def emit(self, record):
            lines.append((record.levelname, repr(record.__dict__)))

    handler = Capture()
    endpoint.logger.addHandler(handler)
    yield lines
    endpoint.logger.removeHandler(handler)


# The link


def test_gives_a_link_to_just_that_email(endpoint):
    holds(endpoint, KEY)
    status, body = ask(endpoint)
    link = urlsplit(body["url"])
    query = parse_qs(link.query)

    assert status == 200
    assert set(body) == {"url", "expiresAt"}
    assert (link.scheme, link.netloc) == ("https", "test-bucket.s3.ap-southeast-2.amazonaws.com")
    assert link.path == f"/{KEY}"
    assert query["X-Amz-Algorithm"] == ["AWS4-HMAC-SHA256"]
    assert query["X-Amz-Expires"] == ["600"]


def test_expiry_is_never_later_than_the_links_own(endpoint):
    holds(endpoint, KEY)
    _, body = ask(endpoint)
    query = parse_qs(urlsplit(body["url"]).query)
    signed = datetime.strptime(query["X-Amz-Date"][0], "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc)
    expires = datetime.strptime(body["expiresAt"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)

    assert timedelta(seconds=598) <= expires - signed <= timedelta(seconds=600)


def test_expiry_is_that_of_the_credentials_if_sooner(endpoint, monkeypatch):
    sooner = (datetime.now(timezone.utc) + timedelta(seconds=90)).replace(microsecond=0)
    monkeypatch.setenv("AWS_CREDENTIAL_EXPIRATION", sooner.isoformat())
    holds(endpoint, KEY)

    assert ask(endpoint)[1]["expiresAt"] == sooner.strftime("%Y-%m-%dT%H:%M:%SZ")


def test_expiry_ignores_credentials_that_last_longer(endpoint, monkeypatch):
    later = datetime.now(timezone.utc) + timedelta(hours=6)
    monkeypatch.setenv("AWS_CREDENTIAL_EXPIRATION", later.isoformat())
    holds(endpoint, KEY)

    assert ask(endpoint)[1]["expiresAt"] < (later - timedelta(hours=5)).strftime("%Y-%m-%dT%H:%M:%SZ")


# Who may ask


@pytest.mark.parametrize("partition", ["aws", "aws-cn", "aws-us-gov"])
def test_the_role_is_let_in_in_any_partition(endpoint, partition):
    holds(endpoint, KEY)

    assert ask(endpoint, CALLER.replace("arn:aws:", f"arn:{partition}:"))[0] == 200


@pytest.mark.parametrize("caller", [
    f"arn:aws:sts::{ACCOUNT}:assumed-role/another-role/session-1",
    f"arn:aws:sts::{ACCOUNT}:assumed-role/{ROLE}-2/session-1",
    f"arn:aws:sts::{ACCOUNT}:assumed-role/my-{ROLE}/session-1",
    f"arn:aws:sts::{ACCOUNT}:assumed-role/{ROLE.upper()}/session-1",
    f"arn:aws:sts::{ACCOUNT}:assumed-role/another-role/{ROLE}",
    f"arn:aws:sts::{ACCOUNT}:assumed-role/another-role/{ROLE}/session-1",
    f"arn:aws:sts::{ACCOUNT}:assumed-role/{ROLE}",
    f"arn:aws:sts::{ACCOUNT}:assumed-role/{ROLE}/",
    f"arn:aws:sts::{ACCOUNT}:federated-user/{ROLE}",
    f"arn:aws:sts::210987654321:assumed-role/{ROLE}/session-1",
    f"arn:aws:iam::{ACCOUNT}:role/{ROLE}",
    f"arn:aws:iam::{ACCOUNT}:user/{ROLE}",
    f"arn:aws:iam::{ACCOUNT}:root",
    f"{CALLER}\n",
    f" {CALLER}",
    "",
    None,
    7,
])
def test_anyone_else_is_refused(endpoint, caller):
    assert refusal(ask(endpoint, caller)) == (403, "forbidden")


@pytest.mark.parametrize("context", [
    None, {}, {"authorizer": None}, {"authorizer": {}}, {"authorizer": {"iam": None}}, {"authorizer": {"iam": {}}},
])
def test_a_request_with_no_caller_is_refused(endpoint, context):
    response = endpoint.lambda_handler({**request(), "requestContext": context}, None)

    assert response["statusCode"] == 403


@pytest.mark.parametrize("setting", ["ALLOWED_ROLE_NAME", "ALLOWED_ACCOUNT_ID"])
@pytest.mark.parametrize("value", ["", None])
def test_everybody_is_refused_if_a_setting_is_empty(endpoint, monkeypatch, setting, value):
    monkeypatch.setattr(endpoint, setting, value)

    assert refusal(ask(endpoint)) == (403, "forbidden")


def test_the_caller_is_checked_before_anything_else(endpoint):
    """So that a refused caller learns nothing. S3 is not asked, or the stub would fail."""
    assert refusal(ask(endpoint, "arn:aws:iam::123456789012:root", "bad/id")) == (403, "forbidden")


# Which email


@pytest.mark.parametrize("message_id", [
    "", None, "a/b", "../secret", "a.b", "a b", "a%2Fb", "a*", "msg-1\n", "é", "٣", "a" * 129, 7,
])
def test_a_malformed_id_is_refused(endpoint, message_id):
    assert refusal(ask(endpoint, message_id=message_id)) == (400, "invalidId")


def test_a_request_with_no_id_is_refused(endpoint):
    assert endpoint.lambda_handler({**request(), "pathParameters": None}, None)["statusCode"] == 400


@pytest.mark.parametrize("keys", [[], [f"{KEY}-longer"]])
def test_no_such_email_is_not_found(endpoint, keys):
    holds(endpoint, *keys)

    assert refusal(ask(endpoint)) == (404, "notFound")


# Faults


@pytest.mark.parametrize("code, status", [
    ("AccessDenied", 403), ("NoSuchBucket", 404), ("SlowDown", 503), ("ExpiredToken", 400), ("InternalError", 500),
])
def test_a_refusal_or_fault_of_s3_is_never_not_found(endpoint, logged, code, status):
    endpoint.stub.add_client_error("list_objects_v2", code, "synthetic", status)

    assert refusal(ask(endpoint)) == (503, "unavailable")
    assert [level for level, _ in logged] == ["ERROR"]
    assert code in logged[0][1]


@pytest.mark.parametrize("method", ["list_objects_v2", "generate_presigned_url"])
@pytest.mark.parametrize("fault", [
    EndpointConnectionError(endpoint_url="https://s3.invalid"), RuntimeError("synthetic"),
])
def test_any_other_fault_can_be_tried_again(endpoint, monkeypatch, method, fault):
    def fail(*_args, **_kwargs):
        raise fault

    if method != "list_objects_v2":
        holds(endpoint, KEY)
    monkeypatch.setattr(endpoint.s3, method, fail)

    assert refusal(ask(endpoint)) == (503, "unavailable")


def test_a_slow_s3_leaves_time_to_answer(endpoint):
    """Lambda stops after 10 seconds, and then API Gateway answers for it."""
    config = endpoint.S3_CONFIG
    tries = config.retries["total_max_attempts"]

    assert tries * (config.connect_timeout + config.read_timeout) < 10


# Logs


def test_logs_hold_the_id_and_outcome_but_never_the_link(endpoint, logged):
    holds(endpoint, KEY)
    _, body = ask(endpoint)
    text = "\n".join(line for _, line in logged)

    assert MESSAGE_ID in text
    assert "'outcome': 'linked'" in text
    assert body["url"] not in text
    assert "X-Amz" not in text


def test_logs_name_a_refused_role(endpoint, logged):
    ask(endpoint, f"arn:aws:sts::{ACCOUNT}:assumed-role/another-role/session-1")

    [(level, line)] = logged
    assert level == "WARNING"
    assert "'callerRole': 'another-role'" in line
    assert ACCOUNT not in line


def test_logs_never_hold_an_id_that_was_not_checked(endpoint, logged):
    ask(endpoint, message_id="odd id")
    ask(endpoint, "arn:aws:iam::123456789012:root", "odd id")

    assert len(logged) == 2
    assert "odd id" not in str(logged)


def test_logs_say_why_s3_failed(endpoint, logged, monkeypatch):
    def refuse(**_kwargs):
        raise ClientError({"Error": {"Code": "AccessDenied", "Message": "no"}}, "ListObjectsV2")

    monkeypatch.setattr(endpoint.s3, "list_objects_v2", refuse)
    ask(endpoint)

    [(level, line)] = logged
    assert level == "ERROR"
    assert MESSAGE_ID in line
    assert "AccessDenied" in line
