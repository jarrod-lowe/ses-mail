"""Run the whole retry state machine against a simulated SQS queue.

Unlike the interpreter in test_retry_processor_loss.py, this one follows AWS in
failing the execution when a Choice compares a field that is not there.
"""

import json
import re

import pytest
import yaml

from conftest import MODULE_DIR

VISIBILITY_TIMEOUT = 900
MAX_RECEIVES = 3
HISTORY_LIMIT = 25_000
STATE_LIMIT_BYTES = 256 * 1024

DELIVERED = {"statusCode": 200, "batchItemFailures": [], "requeued": 0}
REJECTED = {"statusCode": 200, "batchItemFailures": [{"itemIdentifier": "x"}], "requeued": 0}
REQUEUED = {"statusCode": 200, "batchItemFailures": [], "requeued": 1}


def render(metrics_enabled=True):
    """Render the template as Terraform's templatefile would."""
    text = (MODULE_DIR / "stepfunctions" / "retry-processor.yaml").read_text()

    def pick(match):
        yes, _, no = match.group(1).partition("%{ else }")
        return yes if metrics_enabled else no

    text = re.sub(r"%\{ if metrics_enabled \}(.*?)%\{ endif \}", pick, text, flags=re.S)
    assert "%{" not in text
    return yaml.safe_load(re.sub(r"\$\{(\w+)\}", r"\1", text))


class TaskError(Exception):
    """A task failed with the given Step Functions error name."""


class Queue:
    """The parts of an SQS queue with a redrive policy that matter here."""

    def __init__(self, bodies):
        self.now = 0
        self.messages = []
        self.dead = []
        self.delete_error = None
        for body in bodies:
            self.send(body)

    def send(self, body):
        self.messages.append({"body": body, "visible_at": 0, "receives": 0})

    def receive(self, limit):
        received = []
        for message in list(self.messages):
            if message["visible_at"] > self.now or len(received) == limit:
                continue
            if message["receives"] == MAX_RECEIVES:
                self.messages.remove(message)
                self.dead.append(message)
                continue
            message["receives"] += 1
            message["visible_at"] = self.now + VISIBILITY_TIMEOUT
            received.append({"Body": message["body"], "MessageId": f"id-{id(message)}",
                             "ReceiptHandle": str(id(message))})
        return {"Messages": received} if received else {}

    def delete(self, handle):
        if self.delete_error:
            raise TaskError(self.delete_error)
        self.messages = [m for m in self.messages if str(id(m)) != handle]

    @property
    def bodies(self):
        return [message["body"] for message in self.messages]


class Execution:
    """Runs the definition. `handler` stands in for the Gmail forwarder Lambda."""

    def __init__(self, queue, handler, metrics_enabled=True):
        self.queue = queue
        self.handler = handler
        self.definition = render(metrics_enabled)
        self.events = 0
        self.lambda_calls = 0
        self.metrics = 0

    def run(self):
        """Return None if the execution succeeded, or the error it failed with."""
        try:
            self.run_states(self.definition, {})
            return None
        except TaskError as error:
            return str(error)

    def run_states(self, machine, data):
        name = machine["StartAt"]
        while True:
            state = machine["States"][name]
            self.events += 2  # entered and exited
            assert len(json.dumps(data)) < STATE_LIMIT_BYTES
            if state["Type"] == "Succeed":
                return data
            if state["Type"] == "Fail":
                raise TaskError(state["Error"])
            if state["Type"] == "Choice":
                name = self.choose(state, data)
                continue
            try:
                output = self.attempt(state, data)
            except TaskError as error:
                catch = state.get("Catch", [None])[0]
                if catch is None:
                    raise
                data = {**data, catch["ResultPath"][2:]: {"Error": str(error)}}
                name = catch["Next"]
                continue
            path = state.get("ResultPath", "$")
            data = output if path == "$" else {**data, path[2:]: output}
            name = state["Next"]

    def attempt(self, state, data):
        retry = state.get("Retry", [{"ErrorEquals": [], "MaxAttempts": 0}])[0]
        wait = retry.get("IntervalSeconds", 0)
        for number in range(retry["MaxAttempts"] + 1):
            try:
                return self.output(state, data)
            except TaskError as error:
                retryable = {str(error), "States.ALL"} & set(retry["ErrorEquals"])
                if number == retry["MaxAttempts"] or not retryable:
                    raise
                self.queue.now += wait
                wait *= retry["BackoffRate"]

    def output(self, state, data):
        if state["Type"] == "Map":
            items = read(state["ItemsPath"], data)
            self.events += 2 + 2 * len(items)
            return [self.run_states(state["Iterator"], item) for item in items]
        if state["Type"] == "Pass":
            return state["Result"] if "Result" in state else resolve(state.get("Parameters", data), data)

        self.events += 3  # scheduled, started, and succeeded or failed
        parameters = resolve(state["Parameters"], data)
        action = state["Resource"].rsplit(":", 1)[1]
        if action == "receiveMessage":
            received = self.queue.receive(parameters["MaxNumberOfMessages"])
            if not received:
                self.queue.now += parameters["WaitTimeSeconds"]
            return received
        if action == "deleteMessage":
            self.queue.delete(parameters["ReceiptHandle"])
            return {}
        if action == "putMetricData":
            self.metrics += 1
            return {}
        assert action == "invoke"
        self.lambda_calls += 1
        assert self.lambda_calls < 5000, "endless loop"
        record, = parameters["Payload"]["Records"]
        result = self.handler(record)
        if isinstance(result, str):
            raise TaskError(result)
        return {"Payload": result}

    @staticmethod
    def choose(state, data):
        for choice in state["Choices"]:
            if "IsPresent" in choice:
                try:
                    read(choice["Variable"], data)
                    present = True
                except TaskError:
                    present = False
                matched = present == choice["IsPresent"]
            else:
                operator, = set(choice) & {"StringEquals", "NumericEquals"}
                matched = read(choice["Variable"], data) == choice[operator]
            if matched:
                return choice["Next"]
        return state["Default"]


def read(path, data):
    if path.startswith("$$"):
        return "context"
    for part in re.findall(r"[^.\[\]$]+", path):
        try:
            data = data[int(part)] if isinstance(data, list) else data[part]
        except (KeyError, IndexError, TypeError):
            raise TaskError("States.Runtime") from None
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
        elif value.startswith("States.MathAdd("):
            path, amount = re.fullmatch(r"States\.MathAdd\((\S+), (\d+)\)", value).groups()
            result[key[:-2]] = read(path, data) + int(amount)
        else:
            assert not value.startswith("States."), value
            result[key[:-2]] = read(value, data)
    return result


def start(bodies, handler, **options):
    queue = Queue(bodies)
    execution = Execution(queue, handler, **options)
    return queue, execution


@pytest.mark.parametrize("metrics_enabled", [True, False])
def test_every_state_that_is_referred_to_exists_and_is_used(metrics_enabled):
    def check(machine):
        states = machine["States"]
        used = {machine["StartAt"]}
        for name, state in states.items():
            if state["Type"] in ("Succeed", "Fail"):
                assert "Next" not in state
            elif state["Type"] == "Choice":
                used |= {choice["Next"] for choice in state["Choices"]} | {state["Default"]}
            else:
                used.add(state["Next"])
            used |= {catch["Next"] for catch in state.get("Catch", [])}
            if state["Type"] == "Map":
                check(state["Iterator"])
        assert used == set(states)

    check(render(metrics_enabled))


@pytest.mark.parametrize("metrics_enabled", [True, False])
def test_whole_queue_is_delivered(metrics_enabled):
    delivered = []
    queue, execution = start([f"mail-{n}" for n in range(25)],
                             lambda record: delivered.append(record["body"]) or DELIVERED,
                             metrics_enabled=metrics_enabled)

    assert execution.run() is None
    assert delivered == [f"mail-{n}" for n in range(25)]
    assert queue.bodies == []
    assert execution.metrics == (1 if metrics_enabled else 0)


def test_empty_queue_succeeds_without_a_metric():
    _, execution = start([], None)

    assert execution.run() is None
    assert execution.metrics == 0


def test_lambda_response_without_requeued_counts_as_delivered():
    """The response of the Lambda version before "requeued" was added."""
    queue, execution = start(["mail"], lambda _: {"statusCode": 200, "batchItemFailures": []})

    assert execution.run() is None
    assert queue.bodies == []


def test_stops_when_the_token_is_still_expired():
    """The Lambda puts back a copy each time, so reading on would never end."""
    def still_expired(record):
        queue.send(record["body"])
        return REQUEUED

    queue, execution = start(["mail-1", "mail-2", "mail-3"], still_expired)

    assert execution.run() == "TokenStillExpired"
    assert execution.lambda_calls == 1
    assert sorted(queue.bodies) == ["mail-1", "mail-2", "mail-3"]
    assert [message["receives"] for message in queue.messages] == [0, 0, 0]


@pytest.mark.parametrize("result", [
    REJECTED,
    "Sandbox.Timedout",
    "Lambda.TooManyRequestsException",
    "States.Timeout",
    None,
    {},
])
def test_failed_message_is_kept_and_the_rest_are_delivered(result):
    def handler(record):
        return result if record["body"] == "bad" else DELIVERED

    queue, execution = start(["good-1", "bad", "good-2"], handler)

    assert execution.run() == "MessagesNotDelivered"
    assert queue.bodies == ["bad"]


def test_message_that_always_fails_ends_in_the_dead_letter_queue():
    queue = Queue(["bad"])
    for _ in range(MAX_RECEIVES):
        assert Execution(queue, lambda _: REJECTED).run() == "MessagesNotDelivered"
        queue.now += VISIBILITY_TIMEOUT

    assert Execution(queue, lambda _: REJECTED).run() is None
    assert queue.bodies == []
    assert [message["body"] for message in queue.dead] == ["bad"]


@pytest.mark.parametrize("result", [DELIVERED, REQUEUED])
def test_stops_when_a_handled_message_cannot_be_deleted(result):
    queue, execution = start(["mail-1", "mail-2"], lambda _: result)
    queue.delete_error = "Sqs.SqsException"

    assert execution.run() == "MessageNotDeleted"
    assert execution.lambda_calls == 1
    assert queue.bodies == ["mail-1", "mail-2"]


def test_large_backlog_stops_before_the_history_limit():
    """The worst case: every Lambda call is throttled three times first."""
    calls = []

    def handler(_):
        calls.append(1)
        return DELIVERED if len(calls) % 4 == 0 else "Lambda.TooManyRequestsException"

    queue, execution = start(["mail"] * 401, handler)

    assert execution.run() == "MessageLimitReached"
    assert execution.events < HISTORY_LIMIT
    assert len(queue.bodies) == 1
    assert Execution(queue, lambda _: DELIVERED).run() is None


def test_one_message_cannot_outlast_its_visibility_timeout():
    states = render()["States"]
    invoke = states["ProcessMessages"]["Iterator"]["States"]["InvokeGmailForwarder"]
    retry = invoke["Retry"][0]
    waits = sum(retry["IntervalSeconds"] * retry["BackoffRate"] ** n for n in range(retry["MaxAttempts"]))
    longest = waits + invoke["TimeoutSeconds"] * (retry["MaxAttempts"] + 1)

    assert longest * states["ReadMessagesFromQueue"]["Parameters"]["MaxNumberOfMessages"] < VISIBILITY_TIMEOUT


def test_several_large_messages_fit_in_the_state():
    queue, execution = start(["x" * 100_000] * 10, lambda _: DELIVERED)

    assert execution.run() is None
    assert queue.bodies == []
