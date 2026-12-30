"""The raw email endpoint: one signed route, read access to raw emails only, and only where jmail is on."""

import json
import re

import hcl2
import pytest
import yaml

from conftest import LAMBDA_DIR, MODULE_DIR, load_lambda
from test_event_keeper_infrastructure import load_policy_documents
from test_infrastructure_loss import RESOURCES, clean, load_blocks

OPENAPI = yaml.safe_load((MODULE_DIR.parents[2] / "docs" / "openapi" / "raw-email.yaml").read_text())
ROUTE_KEY = "GET /v1/emails/{id}/link"


def load_file():
    with (MODULE_DIR / "raw-email.tf").open() as handle:
        return clean(hcl2.load(handle))


def only(kind):
    """Return the one resource of this kind that the file makes."""
    found = [
        body for block in load_file()["resource"] for name, named in block.items() if name == kind
        for body in named.values()
    ]
    assert len(found) == 1
    return found[0]


def statements():
    return load_policy_documents()["lambda_raw_email_link_access"]["statement"]


def test_nothing_is_made_where_jmail_is_off():
    """The zip file is only made on the machine that runs Terraform."""
    blocks = [
        (kind, name, body)
        for block_type in ("resource", "data") for block in load_file()[block_type]
        for kind, named in block.items() for name, body in named.items() if kind != "archive_file"
    ]

    assert len(blocks) > 10
    for kind, name, body in blocks:
        assert "var.jmail_deployment != null" in str(body.get("count")), f"{kind}.{name}"


def test_tags_hold_only_characters_that_aws_accepts():
    """AWS refuses the resource otherwise, and a plan doesn't show it."""
    values = [
        value for block in load_file()["resource"] for named in block.values() for body in named.values()
        for value in body.get("tags", {}).values()
    ]

    assert values
    for value in values:
        assert re.fullmatch(r"[\w .:/=+@-]*", re.sub(r"\$\{.*?\}", "", value)), value


def test_the_only_route_takes_only_signed_requests():
    route = only("aws_apigatewayv2_route")

    assert route["route_key"] == ROUTE_KEY
    assert route["authorization_type"] == "AWS_IAM"
    assert only("aws_apigatewayv2_api")["protocol_type"] == "HTTP"
    assert "target" not in only("aws_apigatewayv2_api")


def test_the_lambda_answers_with_the_payload_that_it_reads():
    integration = only("aws_apigatewayv2_integration")

    assert integration["integration_type"] == "AWS_PROXY"
    assert integration["payload_format_version"] == "2.0"
    assert "aws_lambda_function.raw_email_link" in integration["integration_uri"]


def test_only_this_route_may_invoke_the_lambda():
    permission = only("aws_lambda_permission")

    assert permission["principal"] == "apigateway.amazonaws.com"
    assert permission["source_arn"] == "${aws_apigatewayv2_api.raw_email[0].execution_arn}/*/GET/v1/emails/*/link"


def test_requests_are_limited_and_logged():
    stage = only("aws_apigatewayv2_stage")
    [limits] = stage["default_route_settings"]

    assert (stage["name"], stage["auto_deploy"]) == ("$default", True)
    assert (limits["throttling_rate_limit"], limits["throttling_burst_limit"]) == (10, 20)


def test_the_access_log_says_who_asked_but_not_for_which_email():
    [settings] = only("aws_apigatewayv2_stage")["access_log_settings"]

    assert set(re.findall(r"\$context\.[\w.]+", settings["format"])) == {
        "$context.requestTime", "$context.routeKey", "$context.status", "$context.identity.userArn",
        "$context.requestId",
    }


def test_the_lambda_lets_in_only_jmails_receive_role():
    function = RESOURCES["aws_lambda_function"]["raw_email_link"]
    variables = function["environment"][0]["variables"]

    assert variables["ALLOWED_ROLE_NAME"] == "jmail-email-${var.jmail_deployment}-receive"
    assert "aws_caller_identity.current.account_id" in variables["ALLOWED_ACCOUNT_ID"]
    assert "aws_s3_bucket.email_storage" in variables["EMAIL_BUCKET"]
    assert (function["memory_size"], function["timeout"]) == (128, 10)


def test_the_lambda_may_only_read_raw_emails():
    by_action = {tuple(statement["actions"]): statement for statement in statements()}
    get, listing = by_action.pop(("s3:GetObject",)), by_action.pop(("s3:ListBucket",))
    [condition] = listing["condition"]

    assert not by_action
    assert get["resources"] == ["${aws_s3_bucket.email_storage.arn}/emails/*"]
    assert listing["resources"] == ["${aws_s3_bucket.email_storage.arn}"]
    assert (condition["test"], condition["variable"], condition["values"]) == ("StringLike", "s3:prefix", ["emails/*"])


@pytest.mark.parametrize("name, value", [("url", "api_endpoint"), ("arn", "execution_arn")])
def test_the_address_is_published_where_rdk_looks_for_it(name, value):
    [parameter] = [
        body for body in RESOURCES["aws_ssm_parameter"].values()
        if body["name"] == f"/published/${{var.jmail_deployment}}/ses-mail/raw-email/{name}"
    ]

    assert parameter["type"] == "String"
    assert parameter["value"] == f"${{aws_apigatewayv2_api.raw_email[0].{value}}}"


def test_ses_stores_raw_emails_where_the_lambda_looks():
    rules = json.dumps(load_blocks("resource")["aws_ses_receipt_rule"])

    assert '"object_key_prefix": "emails/"' in rules
    assert load_lambda("raw_email_link").KEY_PREFIX == "emails/"


# The OpenAPI document


def test_the_document_has_only_the_route():
    [(path, item)] = OPENAPI["paths"].items()
    [method] = set(item) & {"get", "put", "post", "delete", "options", "head", "patch", "trace"}

    assert f"{method.upper()} {path}" == only("aws_apigatewayv2_route")["route_key"]
    assert item[method]["operationId"] == "getRawEmailLink"


def test_the_document_asks_for_a_signed_request():
    assert OPENAPI["security"] == [{"aws": []}]
    scheme = OPENAPI["components"]["securitySchemes"]["aws"]
    assert (scheme["type"], scheme["scheme"]) == ("http", "aws4-hmac-sha256")


def test_the_document_has_the_answers_of_the_lambda_and_of_api_gateway():
    """API Gateway itself answers 429 when there are too many requests, and 500 if the Lambda can't run."""
    lambda_statuses = {
        int(status) for status in re.findall(r"(?:answer|error)\((\d{3}),", (LAMBDA_DIR / "raw_email_link.py").read_text())
    }
    responses = OPENAPI["paths"]["/v1/emails/{id}/link"]["get"]["responses"]

    assert lambda_statuses == {200, 400, 403, 404, 503}
    assert {int(status) for status in responses} == lambda_statuses | {429, 500}


def test_the_document_has_the_error_codes_of_the_lambda():
    codes = set(re.findall(r"error\(\d{3}, '(\w+)'", (LAMBDA_DIR / "raw_email_link.py").read_text()))
    code = OPENAPI["components"]["schemas"]["Error"]["properties"]["error"]["properties"]["code"]

    assert codes == set(code["enum"])


def test_the_document_takes_the_ids_that_the_lambda_takes():
    [parameter] = OPENAPI["paths"]["/v1/emails/{id}/link"]["get"]["parameters"]
    schema = parameter["schema"]
    pattern = load_lambda("raw_email_link").MESSAGE_ID.pattern

    assert schema["pattern"] == "^[A-Za-z0-9_-]+$"
    assert pattern == f"[A-Za-z0-9_-]{{{schema['minLength']},{schema['maxLength']}}}"
