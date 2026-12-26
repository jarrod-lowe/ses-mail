"""What the Gmail forwarder sends to Gmail, and what it reports back.

Uses the real googleapiclient and httplib2 against a local HTTP server, so these
are the bytes that go over the wire. All message data is synthetic.
"""

import base64
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import MagicMock
from urllib.parse import parse_qs, urlsplit

# Imported before load_lambda runs: it restores sys.modules afterwards, which
# would otherwise leave two copies of these libraries.
import googleapiclient.discovery  # noqa: F401
import httplib2
import pytest
from google.auth.exceptions import RefreshError
from google.oauth2.credentials import Credentials

from conftest import load_lambda

GMAIL = "https://gmail.googleapis.com"
LABELS = ["INBOX", "UNREAD"]

# Bytes that mail libraries like to rewrite: 8-bit and invalid UTF-8, bare LF and
# CR, lines starting with "From " or ".", NUL, trailing spaces, no final newline.
AWKWARD = (
    b"From: Zo\xc3\xab <a@example.net>\r\nSubject: caf\xe9\nX-Bare-LF: yes\n\r\n"
    b"From the start\nFrom again\r\n.\r\n..\n\xff\xfe\x00\x80 trailing  \rlone CR\n"
    b"--===============0==\r\nContent-Length: 3\r\n\r\nno final newline"
)


def email_of(size):
    return (AWKWARD * (size // len(AWKWARD) + 1))[:size - 1] + b"\xe9"


class FakeGmail:
    """Records requests. `replies` overrides the reply to the next requests."""

    def __init__(self):
        self.requests = []
        self.replies = []
        fake = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def handle_any(self):
                body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
                fake.requests.append((self.command, self.path, dict(self.headers.items()), body))
                status, headers, content = fake.reply(self.path)
                if status is None:
                    self.close_connection = True
                    return
                self.send_response(status)
                for name, value in headers.items():
                    self.send_header(name, value)
                self.send_header("Content-Length", str(len(content)))
                self.end_headers()
                self.wfile.write(content)

            do_POST = do_PUT = handle_any

            def log_message(self, *_args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.address = f"http://127.0.0.1:{self.server.server_port}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def reply(self, path):
        planned = self.replies.pop(0) if self.replies else None
        if planned:
            return planned
        if "uploadType=resumable" in path and "session=" not in path:
            return 200, {"Location": f"{GMAIL}{path}&session=1"}, b""
        return 200, {}, json.dumps({"id": "gmail-1", "threadId": "t-1", "labelIds": LABELS}).encode()

    def http(self):
        """An httplib2 client that sends requests for Gmail to this server."""
        address = self.address

        class LocalHttp(httplib2.Http):
            def request(self, uri, *args, **kwargs):
                assert uri.startswith(GMAIL)
                return super().request(uri.replace(GMAIL, address), *args, **kwargs)

        http = LocalHttp()
        http.redirect_codes = http.redirect_codes - {308}  # as googleapiclient does
        return http


def failure(status):
    return status, {"Content-Type": "application/json"}, json.dumps(
        {"error": {"code": status, "message": "synthetic failure"}}).encode()


@pytest.fixture
def fake_gmail():
    fake = FakeGmail()
    yield fake
    fake.server.shutdown()
    fake.server.server_close()


@pytest.fixture
def gmail(fake_gmail):
    module = load_lambda("gmail_forwarder")
    module.build_http = fake_gmail.http
    module.generate_access_token = lambda: Credentials(token="synthetic-token")
    return module


def deliver(gmail, raw):
    """Run the whole handler for one stored email."""
    gmail.s3_client.get_object.return_value = {"Body": MagicMock(read=lambda: raw)}
    return gmail.lambda_handler(one_email(), None)


def one_email():
    detail = {
        "originalMessageId": "msg-1",
        "actions": {"forward-to-gmail": {"count": 1, "targets": [
            {"target": "user@example.com", "destination": "user@example.org"}]}},
        "ses": {"mail": {"messageId": "msg-1", "source": "sender@example.net", "headers": []}},
    }
    return {"Records": [{"messageId": "id-1", "receiptHandle": "handle-1",
                         "body": json.dumps({"detail": detail})}]}


def metrics(gmail):
    return {metric["MetricName"]: metric["Value"]
            for call in gmail.cloudwatch.put_metric_data.call_args_list
            for metric in call.kwargs["MetricData"]}


def test_large_email_is_uploaded_byte_for_byte(gmail, fake_gmail):
    raw = email_of(gmail.MEDIA_UPLOAD_THRESHOLD_BYTES + 1)
    gmail.base64 = None  # a base64 copy of a large email would be an error

    response = deliver(gmail, raw)

    (method, path, headers, body), (put, _, put_headers, sent) = fake_gmail.requests
    url = urlsplit(path)
    assert (method, url.path) == ("POST", "/upload/gmail/v1/users/me/messages/import")
    assert parse_qs(url.query)["uploadType"] == ["resumable"]
    assert parse_qs(url.query)["internalDateSource"] == ["receivedTime"]
    assert json.loads(body) == {"labelIds": LABELS}
    headers = {name.lower(): value for name, value in headers.items()}
    assert headers["x-upload-content-type"] == "message/rfc822"
    assert headers["x-upload-content-length"] == str(len(raw))
    assert headers["authorization"] == "Bearer synthetic-token"
    assert put == "PUT"
    assert sent == raw
    put_headers = {name.lower(): value for name, value in put_headers.items()}
    assert put_headers["content-range"] == f"bytes 0-{len(raw) - 1}/{len(raw)}"
    assert response["batchItemFailures"] == []
    assert metrics(gmail) == {"GmailForwardSuccess": 1}


@pytest.mark.parametrize("over_threshold", [None, 0])
def test_email_up_to_the_threshold_is_sent_as_json(gmail, fake_gmail, over_threshold):
    raw = AWKWARD if over_threshold is None else email_of(gmail.MEDIA_UPLOAD_THRESHOLD_BYTES)

    response = deliver(gmail, raw)

    (method, path, _, body), = fake_gmail.requests
    url = urlsplit(path)
    assert (method, url.path) == ("POST", "/gmail/v1/users/me/messages/import")
    assert parse_qs(url.query)["internalDateSource"] == ["receivedTime"]
    assert json.loads(body) == {
        "raw": base64.urlsafe_b64encode(raw).decode(), "labelIds": LABELS}
    assert response["batchItemFailures"] == []


def test_upload_is_repeated_in_full_if_the_connection_drops(gmail, fake_gmail):
    """httplib2 repeats the request itself, and would not rewind a stream."""
    raw = email_of(gmail.MEDIA_UPLOAD_THRESHOLD_BYTES + 1)
    fake_gmail.replies = [None, (None, {}, b"")]

    assert deliver(gmail, raw)["batchItemFailures"] == []
    assert [body == raw for _, _, _, body in fake_gmail.requests] == [False, True, True]


def test_upload_continues_where_gmail_stopped(gmail, fake_gmail):
    raw = email_of(gmail.MEDIA_UPLOAD_THRESHOLD_BYTES + 1)
    fake_gmail.replies = [None, (308, {"Range": "bytes=0-999999"}, b"")]

    assert deliver(gmail, raw)["batchItemFailures"] == []
    assert fake_gmail.requests[2][3] == raw[1_000_000:]


@pytest.mark.parametrize("replies", [[failure(413)], [None, failure(400)], [None, failure(500)]])
def test_rejected_upload_is_reported_as_failed(gmail, fake_gmail, replies):
    fake_gmail.replies = replies

    response = deliver(gmail, email_of(gmail.MEDIA_UPLOAD_THRESHOLD_BYTES + 1))

    assert response["batchItemFailures"] == [{"itemIdentifier": "id-1"}]
    assert response["requeued"] == 0
    assert metrics(gmail) == {"GmailForwardFailure": 1}


def test_client_gives_up_on_a_stalled_connection(gmail):
    service = gmail.build_gmail_service()

    assert service.users()._http.timeout == gmail.GMAIL_HTTP_TIMEOUT_SECONDS


@pytest.mark.parametrize("size", ["small", "large"])
def test_email_requeued_by_a_rejected_token_is_not_a_success(gmail, fake_gmail, size):
    gmail.generate_access_token = lambda: Credentials(
        token="synthetic-token", refresh_token="r", client_id="c", client_secret="s",
        token_uri=f"{GMAIL}/token")
    raw = AWKWARD if size == "small" else email_of(gmail.MEDIA_UPLOAD_THRESHOLD_BYTES + 1)
    # Google rejects the access token, then the attempt to refresh it
    fake_gmail.replies = [failure(401), (400, {"Content-Type": "application/json"}, b'{"error": "invalid_grant"}')]

    response = deliver(gmail, raw)

    assert response["batchItemFailures"] == []
    assert response["requeued"] == 1
    assert gmail.sqs_client.send_message.call_count == 1
    assert metrics(gmail) == {}


def test_requeue_when_the_token_cannot_be_refreshed_at_all(gmail):
    gmail.generate_access_token = MagicMock(side_effect=RefreshError("invalid_grant"))

    response = deliver(gmail, AWKWARD)

    assert response["batchItemFailures"] == []
    assert response["requeued"] == 1
    assert metrics(gmail) == {}


def test_email_that_cannot_be_requeued_is_a_failure(gmail):
    gmail.generate_access_token = MagicMock(side_effect=RefreshError("invalid_grant"))
    gmail.queue_for_retry = MagicMock(side_effect=RuntimeError("SQS unavailable"))

    response = deliver(gmail, AWKWARD)

    assert response["batchItemFailures"] == [{"itemIdentifier": "id-1"}]
    assert response["requeued"] == 0


def logged_failures(caplog):
    return [(record.messageId, record.error_type) for record in caplog.records
            if record.getMessage() == "Action result" and record.result == "failure"]


@pytest.mark.parametrize("error", [MemoryError(), TimeoutError("timed out"), KeyError("x")])
def test_unexpected_error_is_logged_with_the_message_id(gmail, caplog, error):
    gmail.gmail_import = MagicMock(side_effect=error)

    with pytest.raises(type(error)):
        deliver(gmail, AWKWARD)

    assert logged_failures(caplog) == [("msg-1", type(error).__name__)]


def test_rejected_email_is_logged_with_the_message_id(gmail, fake_gmail, caplog):
    fake_gmail.replies = [failure(400)]

    deliver(gmail, AWKWARD)

    assert logged_failures(caplog) == [("msg-1", "RuntimeError")]


def test_failure_before_the_email_is_read_is_logged_with_the_message_id(gmail, caplog):
    gmail.generate_access_token = MagicMock(side_effect=ConnectionError("no network"))

    with pytest.raises(RuntimeError):
        deliver(gmail, AWKWARD)

    assert logged_failures(caplog) == [("msg-1", "RuntimeError")]


@pytest.mark.parametrize("stage", ["generate_access_token", "gmail_import"])
def test_failed_requeue_is_logged_with_the_message_id(gmail, caplog, stage):
    setattr(gmail, stage, MagicMock(side_effect=RefreshError("invalid_grant")))
    gmail.queue_for_retry = MagicMock(side_effect=RuntimeError("SQS unavailable"))

    deliver(gmail, AWKWARD)

    assert logged_failures(caplog) == [("msg-1", "RuntimeError")]


def test_attempt_is_logged_before_anything_can_time_out(gmail, caplog):
    gmail.generate_access_token = MagicMock(side_effect=SystemExit)

    with pytest.raises(SystemExit):
        deliver(gmail, AWKWARD)

    logged = [(record.getMessage(), getattr(record, "messageId", None)) for record in caplog.records]
    assert ("Email received by forwarder", "msg-1") in logged


def test_unreadable_record_does_not_hide_the_error(gmail, caplog):
    event = {"Records": [{"messageId": "id-1", "body": "not json"}]}

    assert gmail.lambda_handler(event, None)["batchItemFailures"] == [{"itemIdentifier": "id-1"}]
    assert logged_failures(caplog) == [("unknown", "JSONDecodeError")]
