"""Ways the router can lose an email while reporting success."""

import json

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


def metrics(router):
    """Total of each metric published so far."""
    totals = {}
    for call in router.cloudwatch.put_metric_data.call_args_list:
        for metric in call.kwargs["MetricData"]:
            totals[metric["MetricName"]] = totals.get(metric["MetricName"], 0) + metric["Value"]
    return totals


def multi_record_event(*message_ids):
    records = [sns_event(message_id)["Records"][0] for message_id in message_ids]
    return {"Records": records}


def sent_ids(call):
    return [json.loads(entry["Detail"])["originalMessageId"] for entry in call.kwargs["Entries"]]


@pytest.mark.parametrize("address, stored", [
    ("User+Tag@Example.com", "user+tag@example.com"),  # exact
    ("User+Tag@Example.com", "user@example.com"),      # without the +tag
    ("User+Tag@Example.com", "*@example.com"),         # domain wildcard
    ("User+Tag@Example.com", "User+Tag@Example.com"),  # rules saved with capitals
    ("User+Tag@Example.com", "User@Example.com"),
    ("User+Tag@Example.com", "*@Example.com"),
])
def test_capitals_match_at_every_level(router, address, stored):
    router.dynamodb.get_item.side_effect = rules({
        f"ROUTE#{stored}": rule_item(GMAIL),
        "ROUTE#*": rule_item(("bounce", None)),
    })

    router.lambda_handler(sns_event(recipients=[address]), None)

    assert published_actions(router) == {"forward-to-gmail": 1}
    detail = json.loads(router.eventbridge.put_events.call_args.kwargs["Entries"][0]["Detail"])
    assert detail["actions"]["forward-to-gmail"]["targets"][0]["target"] == address


def test_lookup_goes_from_most_to_least_specific(router):
    """Both spellings of one level come before any spelling of the next."""
    assert router.generate_lookup_keys("User+Tag@Example.com") == [
        "ROUTE#User+Tag@Example.com",
        "ROUTE#user+tag@example.com",
        "ROUTE#User@Example.com",
        "ROUTE#user@example.com",
        "ROUTE#*@Example.com",
        "ROUTE#*@example.com",
        "ROUTE#*",
    ]


def test_lower_case_address_has_no_duplicate_lookups(router):
    assert router.generate_lookup_keys("user@example.com") == [
        "ROUTE#user@example.com", "ROUTE#*@example.com", "ROUTE#*"]


@pytest.mark.parametrize("item", [
    {"Item": {"actions": {"L": [{"M": {"target": {"S": "inbox@example.org"}}}]}}},
    {"Item": {"target": {"S": "inbox@example.org"}}},
    rule_item(("spam", None)),
    rule_item(("silent-drop", None)),
    rule_item(GMAIL, enabled={"S": "false"}),
    rule_item(GMAIL, metadata={"S": "[]"}),
    rule_item(GMAIL, metadata={"M": {}}),
], ids=["no-type", "old-format-no-action", "spam", "silent-drop", "enabled-not-bool",
        "metadata-not-object", "metadata-not-string"])
def test_malformed_rule_fails(router, item):
    router.dynamodb.get_item.return_value = item

    with pytest.raises(Exception):
        router.lambda_handler(sns_event(), None)

    router.eventbridge.put_events.assert_not_called()
    assert metrics(router) == {"RouterEnrichmentFailure": 1}


def test_disabled_rule_is_skipped_even_if_malformed(router):
    router.dynamodb.get_item.side_effect = rules({
        "ROUTE#user@example.com": rule_item(
            ("no-such-action", None), enabled={"BOOL": False}, metadata={"S": "{bad json"}),
        "ROUTE#*@example.com": rule_item(GMAIL),
    })

    router.lambda_handler(sns_event(), None)

    assert published_actions(router) == {"forward-to-gmail": 1}


@pytest.mark.parametrize("enabled", [True, False])
def test_jmap_rule_needs_jmap_to_be_deployed(router, monkeypatch, enabled):
    monkeypatch.setattr(router, "JMAP_ENABLED", enabled)
    router.dynamodb.get_item.return_value = rule_item(("deliver-to-jmap", "account-1"))

    if enabled:
        router.lambda_handler(sns_event(), None)
        assert published_actions(router) == {"deliver-to-jmap": 1}
    else:
        with pytest.raises(Exception):
            router.lambda_handler(sns_event(), None)
        router.eventbridge.put_events.assert_not_called()


def test_jmap_being_off_does_not_stop_gmail(router, monkeypatch):
    """Turning JMAP off must not hold up the Gmail half of the same rule."""
    monkeypatch.setattr(router, "JMAP_ENABLED", False)
    router.dynamodb.get_item.return_value = rule_item(GMAIL, ("deliver-to-jmap", "account-1"))

    router.lambda_handler(sns_event(), None)

    assert published_actions(router) == {"forward-to-gmail": 1}


def test_nothing_is_published_if_any_record_fails(router):
    """The retry repeats the whole event, so publishing the good record would duplicate it."""
    router.dynamodb.get_item.return_value = rule_item(GMAIL)
    event = multi_record_event("msg-1", "msg-2")
    event["Records"][1]["Sns"]["Message"] = "{not json"

    with pytest.raises(Exception):
        router.lambda_handler(event, None)

    router.eventbridge.put_events.assert_not_called()
    assert metrics(router) == {"RouterEnrichmentFailure": 1}


def test_only_rejected_entries_are_published_again(router):
    router.dynamodb.get_item.return_value = rule_item(GMAIL)
    router.eventbridge.put_events.side_effect = [
        {"FailedEntryCount": 2, "Entries": [
            {"ErrorCode": "ThrottlingException"}, {"EventId": "2"}, {"ErrorCode": "InternalFailure"}]},
        {"FailedEntryCount": 1, "Entries": [{"EventId": "1"}, {"ErrorCode": "InternalFailure"}]},
        {"FailedEntryCount": 0, "Entries": [{"EventId": "3"}]},
    ]

    router.lambda_handler(multi_record_event("msg-1", "msg-2", "msg-3"), None)

    calls = router.eventbridge.put_events.call_args_list
    assert [sent_ids(call) for call in calls] == [["msg-1", "msg-2", "msg-3"], ["msg-1", "msg-3"], ["msg-3"]]
    assert metrics(router) == {"RouterEnrichmentSuccess": 3}


def test_exhausted_retries_raise_and_count_only_the_failures(router):
    router.dynamodb.get_item.return_value = rule_item(GMAIL)
    rejected = {"ErrorCode": "InternalFailure"}
    router.eventbridge.put_events.side_effect = (
        [{"FailedEntryCount": 1, "Entries": [{"EventId": "1"}, rejected]}]
        + [{"FailedEntryCount": 1, "Entries": [rejected]}] * 10)

    with pytest.raises(Exception):
        router.lambda_handler(multi_record_event("msg-1", "msg-2"), None)

    assert router.eventbridge.put_events.call_count == router.PUBLISH_ATTEMPTS
    assert metrics(router) == {"RouterEnrichmentSuccess": 1, "RouterEnrichmentFailure": 1}


def test_put_events_error_publishes_the_failure_metric(router):
    router.dynamodb.get_item.return_value = rule_item(GMAIL)
    router.eventbridge.put_events.side_effect = RuntimeError("unreachable")

    with pytest.raises(RuntimeError, match="unreachable"):
        router.lambda_handler(sns_event(), None)

    assert metrics(router) == {"RouterEnrichmentFailure": 1}


def test_metric_errors_do_not_fail_the_invocation(router):
    router.dynamodb.get_item.return_value = {}
    router.cloudwatch.put_metric_data.side_effect = RuntimeError("no metrics")

    router.lambda_handler(sns_event(), None)

    assert published_actions(router) == {"store": 1}


def test_unmatched_metric_counts_only_unmatched_mail(router):
    router.dynamodb.get_item.return_value = {}
    router.lambda_handler(sns_event(), None)
    assert metrics(router)["NoRuleMatched"] == 1

    router.cloudwatch.put_metric_data.reset_mock()
    router.dynamodb.get_item.return_value = rule_item(("store", None))
    router.lambda_handler(sns_event(), None)
    assert "NoRuleMatched" not in metrics(router)

    router.cloudwatch.put_metric_data.reset_mock()
    router.dynamodb.get_item.return_value = {}
    event = sns_event()
    message = json.loads(event["Records"][0]["Sns"]["Message"])
    message["receipt"]["spamVerdict"] = {"status": "FAIL"}
    event["Records"][0]["Sns"]["Message"] = json.dumps(message)
    router.lambda_handler(event, None)
    assert metrics(router) == {"SpamDetected": 1, "RouterEnrichmentSuccess": 1}


def test_unmatched_metric_respects_metrics_enabled(router, monkeypatch):
    monkeypatch.setattr(router, "METRICS_ENABLED", False)
    router.dynamodb.get_item.return_value = {}

    router.lambda_handler(sns_event(), None)

    router.cloudwatch.put_metric_data.assert_not_called()


def test_errors_do_not_contain_addresses(router):
    """The error message is stored with the event in the dead-letter queue."""
    router.dynamodb.get_item.return_value = rule_item(("inbox@example.org", None))

    with pytest.raises(Exception) as caught:
        router.lambda_handler(sns_event(), None)

    assert "@" not in f"{caught.value} {caught.value.__cause__}"
