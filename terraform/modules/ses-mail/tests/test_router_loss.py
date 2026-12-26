"""Ways the router can lose an email while reporting success."""

import pytest
from botocore.exceptions import ClientError

from conftest import published_actions, rule_item, sns_event

GMAIL = ("forward-to-gmail", "inbox@example.org")


def dynamodb_error():
    return ClientError({"Error": {"Code": "ThrottlingException", "Message": "slow down"}}, "GetItem")


def rules(table):
    """Fake GetItem backed by a dict of PK -> response."""
    return lambda **kwargs: table.get(kwargs["Key"]["PK"]["S"], {})


def test_failed_record_makes_the_invocation_fail(router):
    """A record that cannot be processed must raise, or Lambda never retries it."""
    event = sns_event()
    event["Records"][0]["Sns"]["Message"] = "{not json"

    with pytest.raises(Exception):
        router.lambda_handler(event, None)


def test_failed_put_events_entry_makes_the_invocation_fail(router):
    """PutEvents can return HTTP 200 while rejecting the entry."""
    router.dynamodb.get_item.return_value = rule_item(GMAIL)
    router.eventbridge.put_events.return_value = {
        "FailedEntryCount": 1,
        "Entries": [{"ErrorCode": "InternalFailure", "ErrorMessage": "try again"}],
    }

    with pytest.raises(Exception):
        router.lambda_handler(sns_event(), None)


def test_unknown_action_is_not_swallowed(router):
    """A typo in a rule must fail loudly, not drop the email."""
    router.dynamodb.get_item.return_value = rule_item(("forward-to-gmial", "inbox@example.org"))

    with pytest.raises(Exception):
        router.lambda_handler(sns_event(), None)


def test_rule_with_no_actions_is_not_a_success(router):
    """An empty action list matches no handler, so it must not count as routed."""
    router.dynamodb.get_item.return_value = rule_item()

    with pytest.raises(Exception):
        router.lambda_handler(sns_event(), None)


def test_dynamodb_error_is_not_treated_as_no_rule(router):
    """A failed lookup must be retried, not filed as 'store'."""
    router.dynamodb.get_item.side_effect = dynamodb_error()

    with pytest.raises(Exception):
        router.lambda_handler(sns_event(), None)


def test_dynamodb_error_is_not_cached(router):
    """One failed lookup must not misroute later email for the same address."""
    router.dynamodb.get_item.side_effect = dynamodb_error()
    try:
        router.lambda_handler(sns_event("msg-1"), None)
    except Exception:
        pass

    router.eventbridge.put_events.reset_mock()
    router.dynamodb.get_item.side_effect = None
    router.dynamodb.get_item.return_value = rule_item(GMAIL)
    router.lambda_handler(sns_event("msg-2"), None)

    assert published_actions(router) == {"forward-to-gmail": 1}


def test_malformed_rule_does_not_fall_through_to_a_wider_rule(router):
    """Bad metadata on an exact rule must not hand the email to the wildcard rule."""
    router.dynamodb.get_item.side_effect = rules({
        "ROUTE#user@example.com": rule_item(GMAIL, metadata={"S": "{bad json"}),
        "ROUTE#*@example.com": rule_item(("bounce", None)),
    })

    with pytest.raises(Exception):
        router.lambda_handler(sns_event(), None)


def test_new_rule_applies_to_the_next_email(router):
    """'No rule' must not be remembered after the rule has been added."""
    router.dynamodb.get_item.return_value = {}
    router.lambda_handler(sns_event("msg-1"), None)

    router.dynamodb.get_item.return_value = rule_item(GMAIL)
    router.lambda_handler(sns_event("msg-2"), None)

    assert published_actions(router) == {"forward-to-gmail": 1}


def test_address_case_does_not_change_routing(router):
    """User@Example.com and user@example.com are the same mailbox here."""
    router.dynamodb.get_item.side_effect = rules({"ROUTE#user@example.com": rule_item(GMAIL)})

    router.lambda_handler(sns_event(recipients=["User@Example.com"]), None)

    assert published_actions(router) == {"forward-to-gmail": 1}


def test_unmatched_address_is_visible(router):
    """Email with no rule is kept in S3 but reaches nobody, so it needs a metric."""
    router.dynamodb.get_item.return_value = {}

    router.lambda_handler(sns_event(), None)

    names = {
        metric["MetricName"]
        for call in router.cloudwatch.put_metric_data.call_args_list
        for metric in call.kwargs["MetricData"]
    }
    assert names - {"RouterEnrichmentSuccess"}, "only a success metric was published"
