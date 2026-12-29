"""The deliver-to-jmail action, and the block of fields it adds to the router's event."""

import json

import pytest

from conftest import load_lambda, published_actions, rule_item, sns_event

GMAIL = ("forward-to-gmail", "inbox@example.org")
JMAIL = ("deliver-to-jmail", None)
CANARY = {"metadata": {"S": '{"canary": true}'}}
RECEIVED_AT = "2026-12-29T23:59:59.500Z"
SUBJECT = "Synthetic subject"


@pytest.fixture(autouse=True)
def jmail_on(router, monkeypatch):
    monkeypatch.setattr(router, "JMAIL_ENABLED", True)


def use_rules(router, **by_name):
    """Give each made-up user, such as 'both', a rule of its own."""
    table = {f"ROUTE#{name}@example.com": rule for name, rule in by_name.items()}
    router.dynamodb.get_item.side_effect = lambda **kwargs: table.get(kwargs["Key"]["PK"]["S"], {})


def email(*names, mail=None, receipt=None):
    """Build the SNS event for an email to these made-up users. A value of None removes a field."""
    event = sns_event(recipients=[f"{name}@example.com" for name in names])
    message = json.loads(event["Records"][0]["Sns"]["Message"])
    message["mail"].update({"timestamp": RECEIVED_AT, "headers": [{"name": "Subject", "value": SUBJECT}]})
    for part, changes in (("mail", mail), ("receipt", receipt)):
        for name, value in (changes or {}).items():
            message[part][name] = value
            if value is None:
                del message[part][name]
    event["Records"][0]["Sns"]["Message"] = json.dumps(message)
    return event


def published(router, event):
    """Route one email and return the detail of the event published for it."""
    router.lambda_handler(event, None)
    router.eventbridge.put_events.assert_called_once()
    return json.loads(router.eventbridge.put_events.call_args.kwargs["Entries"][0]["Detail"])


def test_a_rule_with_both_actions_triggers_both(router):
    use_rules(router, both=rule_item(GMAIL, JMAIL))
    detail = published(router, email("both"))

    assert published_actions(router) == {"forward-to-gmail": 1, "deliver-to-jmail": 1}
    assert detail["actions"]["forward-to-gmail"]["targets"][0]["destination"] == "inbox@example.org"
    assert detail["jmail"]["recipients"] == ["both@example.com"]


def test_the_block_has_exactly_the_agreed_fields(router):
    use_rules(router, both=rule_item(GMAIL, JMAIL))
    detail = published(router, email("both", receipt={"dmarcPolicy": "none"}))

    assert detail["jmail"] == {
        "version": 1,
        "sesMessageId": "msg-1",
        "receivedAt": RECEIVED_AT,
        "recipients": ["both@example.com"],
        "verdicts": {"spf": "PASS", "dkim": "PASS", "dmarc": "PASS", "spam": "PASS", "virus": "PASS"},
        "dmarcPolicy": "none",
        "canaryId": None,
    }


@pytest.mark.parametrize("canary", [True, False])
def test_the_block_matches_what_the_event_keeper_stores(router, canary):
    """A stored event is sent to jmail again later, so it must look the same as the first time."""
    use_rules(router, both=rule_item(GMAIL, JMAIL, **(CANARY if canary else {})))
    detail = published(router, email("both", mail={"headers": [{"name": "X-Canary-ID", "value": "canary-1"}]}))

    assert detail["jmail"] == load_lambda("event_keeper").build_record(detail)


def test_only_addresses_whose_rule_asks_for_jmail_are_listed(router):
    use_rules(router, both=rule_item(GMAIL, JMAIL), gmail=rule_item(GMAIL), jmail=rule_item(JMAIL))
    detail = published(router, email("both", "gmail", "nobody", "jmail"))

    assert detail["jmail"]["recipients"] == ["both@example.com", "jmail@example.com"]
    assert published_actions(router) == {"forward-to-gmail": 2, "deliver-to-jmail": 2, "store": 1}


def test_an_address_is_listed_once(router):
    use_rules(router, jmail=rule_item(JMAIL, JMAIL))

    assert published(router, email("jmail"))["jmail"]["recipients"] == ["jmail@example.com"]


def test_no_block_when_no_rule_asks_for_jmail(router):
    use_rules(router, gmail=rule_item(GMAIL))
    detail = published(router, email("gmail"))

    assert "jmail" not in detail
    assert detail["actions"]["deliver-to-jmail"] == {"count": 0, "targets": []}


@pytest.mark.parametrize("verdict", ["spamVerdict", "virusVerdict", "spfVerdict", "dkimVerdict"])
def test_mail_that_fails_a_check_does_not_reach_jmail(router, verdict):
    use_rules(router, both=rule_item(GMAIL, JMAIL))
    detail = published(router, email("both", receipt={verdict: {"status": "FAIL"}}))

    assert "jmail" not in detail
    assert "deliver-to-jmail" not in published_actions(router)


def test_canary_id_is_sent_when_the_rule_is_the_canary_rule(router):
    use_rules(router, both=rule_item(GMAIL, JMAIL, **CANARY))
    detail = published(router, email("both", mail={"headers": [{"name": "X-Canary-ID", "value": "canary-1"}]}))

    assert detail["jmail"]["canaryId"] == "canary-1"


def test_canary_header_on_ordinary_mail_is_ignored(router):
    """Anyone can send the header."""
    use_rules(router, both=rule_item(GMAIL, JMAIL))
    detail = published(router, email("both", mail={"headers": [{"name": "X-Canary-ID", "value": "canary-1"}]}))

    assert detail["jmail"]["canaryId"] is None


@pytest.mark.parametrize("field, blank", [("sesMessageId", "messageId"), ("receivedAt", "timestamp")])
def test_a_missing_field_is_sent_empty_and_does_not_stop_gmail(router, field, blank):
    """jmail refuses the event and sets it aside. Gmail must not wait for that."""
    use_rules(router, both=rule_item(GMAIL, JMAIL))
    detail = published(router, email("both", mail={blank: None}))

    assert detail["jmail"][field] is None
    assert published_actions(router) == {"forward-to-gmail": 1, "deliver-to-jmail": 1}


def test_the_block_never_raises(router):
    """The router needs some of these fields itself, but the block must not add a way to fail."""
    block = router.build_jmail_block({}, {"deliver-to-jmail": {"count": 0, "targets": []}})

    assert block["recipients"] == []
    assert set(block["verdicts"].values()) == {None}


def test_jmail_being_off_does_not_stop_gmail(router, monkeypatch):
    monkeypatch.setattr(router, "JMAIL_ENABLED", False)
    use_rules(router, both=rule_item(GMAIL, JMAIL))
    detail = published(router, email("both"))

    assert published_actions(router) == {"forward-to-gmail": 1}
    assert "jmail" not in detail


@pytest.mark.parametrize("others", [(), (("deliver-to-jmap", "account-1"),)])
def test_a_rule_with_nothing_left_fails_when_jmail_is_off(router, monkeypatch, others):
    """The email would go nowhere, so it must end in the dead-letter queue."""
    monkeypatch.setattr(router, "JMAIL_ENABLED", False)
    use_rules(router, jmail=rule_item(JMAIL, *others))

    with pytest.raises(Exception):
        router.lambda_handler(email("jmail"), None)
    router.eventbridge.put_events.assert_not_called()


def test_jmail_does_not_need_jmap(router):
    use_rules(router, both=rule_item(JMAIL, ("deliver-to-jmap", "account-1")))
    published(router, email("both"))

    assert published_actions(router) == {"deliver-to-jmail": 1}


def test_jmail_is_off_unless_the_environment_says_so():
    assert load_lambda("router_enrichment").JMAIL_ENABLED is False
