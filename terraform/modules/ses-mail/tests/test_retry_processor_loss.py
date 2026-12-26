"""The retry state machine must not delete a message that was not delivered.

Runs the real definition through a small interpreter covering only the state
types it uses.
"""

import re

import pytest
import yaml

from conftest import MODULE_DIR


class PathError(Exception):
    """A state referred to a field that is not in its input."""


def load_definition():
    text = (MODULE_DIR / "stepfunctions" / "retry-processor.yaml").read_text()
    # Render as Terraform would with metrics_enabled = true.
    text = re.sub(r"%\{ else \}.*?%\{ endif \}", "", text, flags=re.S)
    text = re.sub(r"%\{.*?\}", "", text)
    return yaml.safe_load(re.sub(r"\$\{(\w+)\}", r"\1", text))


def read_path(path, data):
    for part in re.findall(r"[^.\[\]$]+", path):
        try:
            data = data[int(part)] if isinstance(data, list) else data[part]
        except (KeyError, IndexError, TypeError) as error:
            raise PathError(path) from error
    return data


def resolve(template, data):
    if not isinstance(template, dict):
        return template
    result = {}
    for key, value in template.items():
        if not key.endswith(".$"):
            result[key] = resolve(value, data)
        elif value == "States.Array($)":
            result[key[:-2]] = [data]
        elif value.startswith("States."):
            result[key[:-2]] = value
        else:
            result[key[:-2]] = read_path(value, data)
    return result


def choose(state, data):
    for choice in state["Choices"]:
        try:
            value, present = read_path(choice["Variable"], data), True
        except PathError:
            value, present = None, False
        checks = {
            "IsPresent": lambda want: present == want,
            "StringEquals": lambda want: present and value == want,
            "NumericEquals": lambda want: present and value == want,
        }
        operators = [key for key in choice if key not in ("Variable", "Next", "Comment")]
        if all(checks[operator](choice[operator]) for operator in operators):
            return choice["Next"]
    return state["Default"]


def run_message(lambda_result):
    """Process one queued message. Returns True if it was deleted from the queue."""
    machine = load_definition()["States"]["ProcessMessages"]["Iterator"]
    data = {"Body": "{}", "ReceiptHandle": "handle-1", "MessageId": "id-1"}
    name, deleted = machine["StartAt"], False

    while True:
        state = machine["States"][name]
        if state["Type"] in ("Succeed", "Fail"):
            return deleted
        if state["Type"] == "Choice":
            name = choose(state, data)
            continue

        output = resolve(state.get("Parameters", data), data)
        if state["Type"] == "Task":
            if state["Resource"].endswith("deleteMessage"):
                deleted, output = True, {}
            elif state["Resource"].endswith("lambda:invoke"):
                if isinstance(lambda_result, Exception):
                    catch = state["Catch"][0]
                    data = {**data, catch["ResultPath"][2:]: {"Error": "Failed"}}
                    name = catch["Next"]
                    continue
                output = {"Payload": lambda_result, "StatusCode": 200}
            else:
                output = {}
        path = state.get("ResultPath", "$")
        data = output if path == "$" else {**data, path[2:]: output}
        name = state["Next"]


def test_delivered_message_is_deleted():
    """Control: this passes today and must keep passing."""
    assert run_message({"statusCode": 200, "batchItemFailures": []}) is True


def test_message_the_lambda_reported_as_failed_is_kept():
    """The Lambda returns normally with batchItemFailures when Gmail rejects an import."""
    result = {"statusCode": 200, "batchItemFailures": [{"itemIdentifier": "id-1"}]}

    assert run_message(result) is False


def test_message_is_kept_when_the_lambda_crashes():
    """The failure branch must finish cleanly and leave the message for its DLQ."""
    try:
        deleted = run_message(RuntimeError("Lambda timed out"))
    except PathError as error:
        pytest.fail(f"failure branch crashes on missing field {error}")

    assert deleted is False


def test_full_batch_is_followed_by_another_read():
    """SQS returns at most 10 messages, so a full batch means there may be more."""
    state = load_definition()["States"]["CheckForMoreMessages"]
    data = {"QueueMessages": {"Messages": [{}] * 10}}

    assert choose(state, data) == "ReadMessagesFromQueue"
