"""The read-only client: GET only, on a closed list of paths, to a fixed host."""

import logging

import httpx2
import pytest

from mcp_banque.config import REOPEN_SESSION
from mcp_banque.enablebanking.client import (
    BASE_URL,
    UNKNOWN_ACCOUNT,
    PathNotAllowed,
    ReadOnlyClient,
    error_from_response,
)
from mcp_banque.errors import BankError

UID = "0b6c1f2e-8d3a-4c5b-9e7f-1a2b3c4d5e6f"
TOKEN = "TOKEN-MARKER"

REFUSED = [
    "/payments",
    "/payments/" + UID,
    "/payments/" + UID + "/submit",
    "/auth",
    "/sessions",
    "/aspsps",
    "/accounts/" + UID + "/transactions/" + UID,
    "/accounts/" + UID + "/transactions/../../payments",
    "/accounts/" + UID + "%2Fbalances",
    "https://example.org/application",
    "//example.org/application",
    "/application?x=1",
    "/application/",
    "application",
    "/accounts/not-a-uuid/balances",
    "",
    # The remaining cases of the closed list, and close variants.
    "https://api.enablebanking.com/application",
    "http://api.enablebanking.com/application",
    "/sessions/" + UID + "/../../payments",
    "/accounts/../application",
    "/accounts/" + UID + "%2fbalances",
    "/accounts/" + UID + "/balances%2F..%2F..%2Fpayments",
    "/accounts/" + UID + "/balances#x",
    "/application\n",
    " /application",
    "/APPLICATION",
    "/payments/" + UID + "/transactions/" + UID,
]


class Recorder:
    """A fake transport handler: records every request, answers with a fixed response."""

    def __init__(self) -> None:
        self.requests: list[httpx2.Request] = []
        self.response: httpx2.Response = httpx2.Response(200, json={"ok": True})

    def __call__(self, request: httpx2.Request) -> httpx2.Response:
        self.requests.append(request)
        return self.response


@pytest.fixture
def handler() -> Recorder:
    return Recorder()


@pytest.fixture
def recorded(handler: Recorder) -> list[httpx2.Request]:
    return handler.requests


@pytest.fixture
def client(handler: Recorder) -> ReadOnlyClient:
    return ReadOnlyClient(lambda: TOKEN, transport=httpx2.MockTransport(handler))


@pytest.mark.parametrize("path", REFUSED)
def test_path_outside_the_list_is_refused_before_any_request(client, recorded, path):
    with pytest.raises(PathNotAllowed):
        client.get(path)
    assert recorded == []


def test_refusal_happens_before_the_token_is_asked_for(handler):
    asked = []

    def token() -> str:
        asked.append(True)
        return TOKEN

    client = ReadOnlyClient(token, transport=httpx2.MockTransport(handler))
    with pytest.raises(PathNotAllowed):
        client.get("/payments")
    assert asked == []


def test_refusal_message_does_not_echo_the_path(client):
    with pytest.raises(PathNotAllowed) as error:
        client.get("/accounts/" + UID + "/transactions/" + UID)
    assert UID not in str(error.value)


@pytest.mark.parametrize(
    "path",
    [
        "/application",
        "/sessions/" + UID,
        "/accounts/" + UID + "/details",
        "/accounts/" + UID + "/balances",
        "/accounts/" + UID + "/transactions",
        "/accounts/" + UID.upper() + "/balances",
    ],
)
def test_path_on_the_list_is_sent(client, recorded, path):
    assert client.get(path) == {"ok": True}
    assert [(r.method, r.url.path) for r in recorded] == [("GET", path)]


def test_client_exposes_no_write_method():
    assert not {"post", "put", "patch", "delete", "request", "send"} & set(dir(ReadOnlyClient))


def test_get_sends_bearer_token_to_the_fixed_host(client, recorded):
    client.get("/application")
    request = recorded[0]
    assert (request.method, request.url.scheme, request.url.host, request.url.path) == (
        "GET",
        "https",
        "api.enablebanking.com",
        "/application",
    )
    assert request.headers["authorization"] == "Bearer TOKEN-MARKER"
    assert not [name for name in request.headers if name.lower().startswith("psu-")]
    assert BASE_URL == "https://api.enablebanking.com"


def test_params_are_sent_as_the_query_string(client, recorded):
    client.get(
        "/accounts/" + UID + "/transactions",
        params={"date_from": "2026-01-01", "continuation_key": "a b&c"},
    )
    request = recorded[0]
    assert request.url.path == "/accounts/" + UID + "/transactions"
    assert dict(request.url.params) == {"date_from": "2026-01-01", "continuation_key": "a b&c"}


def test_redirect_is_not_followed(client, handler, recorded):
    handler.response = httpx2.Response(302, headers={"location": "https://example.org/application"})
    with pytest.raises(BankError) as error:
        client.get("/application")
    assert error.value.code == "aggregator_error"
    assert len(recorded) == 1
    assert recorded[0].url.host == "api.enablebanking.com"


@pytest.mark.parametrize(
    "content",
    [b"<html><body>Proxy login</body></html>", b"[" * 100000],
    ids=["proxy-page", "too-deep"],
)
def test_non_json_200_gives_aggregator_error(client, handler, content):
    handler.response = httpx2.Response(200, content=content)
    with pytest.raises(BankError) as error:
        client.get("/application")
    assert error.value.code == "aggregator_error"
    assert "Proxy" not in str(error.value)


@pytest.mark.parametrize("body", [[1, 2], "text", 3, None])
def test_json_200_that_is_not_an_object_gives_aggregator_error(client, handler, body):
    handler.response = httpx2.Response(200, json=body)
    with pytest.raises(BankError) as error:
        client.get("/application")
    assert error.value.code == "aggregator_error"


def test_undecodable_200_gives_aggregator_error(client, handler):
    handler.response = httpx2.Response(200, content=b"\xff\xfe{")
    with pytest.raises(BankError) as error:
        client.get("/application")
    assert error.value.code == "aggregator_error"


ERROR_CASES = [
    (401, {"error": "EXPIRED_SESSION"}, "session_expired"),
    (401, {"error": "CLOSED_SESSION"}, "session_expired"),
    (400, {"error": "WRONG_TRANSACTIONS_PERIOD"}, "period_unavailable"),
    (429, {}, "rate_limited"),
    (400, {"error": "ASPSP_ERROR"}, "bank_error"),
    (404, {"error": "ACCOUNT_DOES_NOT_EXIST"}, "unknown_account"),
    (422, {"error": "PSU_HEADER_NOT_PROVIDED"}, "psu_header_required"),
    (500, {"error": "x y"}, "aggregator_error"),
    # Added: the rest of the table.
    (401, {"error": "REVOKED_SESSION"}, "session_expired"),
    (404, {"error": "SESSION_DOES_NOT_EXIST"}, "session_expired"),
    (429, {"error": "ASPSP_RATE_LIMIT_EXCEEDED"}, "rate_limited"),
    (400, {"error": "ASPSP_RATE_LIMIT_EXCEEDED"}, "rate_limited"),
    (504, {"error": "ASPSP_TIMEOUT"}, "bank_error"),
    (422, {"error": "INVALID_ACCOUNT_ID"}, "unknown_account"),
    (429, {"error": "SOMETHING_ELSE"}, "rate_limited"),
    (400, {"error": "SOMETHING_ELSE"}, "aggregator_error"),
    (400, {}, "aggregator_error"),
    (302, None, "aggregator_error"),
    (500, None, "aggregator_error"),
    (500, ["EXPIRED_SESSION"], "aggregator_error"),
    (500, {"error": 7}, "aggregator_error"),
    # Added with the second time: codes documented by the aggregator.
    (400, {"error": "ASPSP_ACCOUNT_NOT_ACCESSIBLE"}, "bank_error"),
    (400, {"error": "ASPSP_PSU_ACTION_REQUIRED"}, "bank_error"),
    (400, {"error": "WRONG_SESSION_STATUS"}, "session_expired"),
]

PERIOD_SENTENCE = (
    "The bank does not serve transactions for the requested period; ask for a shorter, more recent "
    "period (many banks serve only the last 90 days)."
)
UNKNOWN_ACCOUNT_SENTENCE = (
    "The account is unknown in the current session; account identifiers change with each session: "
    "call list_accounts again."
)
RATE_LIMITED_SENTENCE = (
    "The bank's request quota is exhausted (banks often allow only a few unattended reads a day); "
    "try again later. The request was not retried."
)
SESSION_SENTENCE = (
    "The bank session is missing, expired, closed or revoked; the owner must run the session command "
    "again: uv run python -m mcp_banque_session open (with the same --profile as this server, if it has "
    "one). The server never opens a session itself."
)


@pytest.mark.parametrize(
    "status, api_code, code, sentence",
    [
        (400, "WRONG_TRANSACTIONS_PERIOD", "period_unavailable", PERIOD_SENTENCE),
        (404, "ACCOUNT_DOES_NOT_EXIST", "unknown_account", UNKNOWN_ACCOUNT_SENTENCE),
        (422, "INVALID_ACCOUNT_ID", "unknown_account", UNKNOWN_ACCOUNT_SENTENCE),
        (429, "ASPSP_RATE_LIMIT_EXCEEDED", "rate_limited", RATE_LIMITED_SENTENCE),
        (400, "ASPSP_RATE_LIMIT_EXCEEDED", "rate_limited", RATE_LIMITED_SENTENCE),
        (400, "ASPSP_ACCOUNT_NOT_ACCESSIBLE", "bank_error", "The bank does not give access to this account."),
        (
            400,
            "ASPSP_PSU_ACTION_REQUIRED",
            "bank_error",
            "The bank requires an action from the account holder, in the bank's own space, "
            "before it serves this data.",
        ),
        (400, "WRONG_SESSION_STATUS", "session_expired", SESSION_SENTENCE),
    ],
)
def test_documented_code_gets_its_sentence(status, api_code, code, sentence):
    error = error_from_response(status, {"error": api_code})
    assert (error.code, error.message) == (code, f"{sentence} (API error {api_code})")


@pytest.mark.parametrize("body", [{}, {"error": "SOMETHING_ELSE"}, None])
def test_any_429_gets_the_rate_limited_sentence(body):
    error = error_from_response(429, body)
    assert error.code == "rate_limited"
    assert error.message.startswith(RATE_LIMITED_SENTENCE)


def test_the_unknown_account_sentence_is_shared():
    from mcp_banque import service

    # One definition: the service raises the very sentence the client gives.
    assert UNKNOWN_ACCOUNT == UNKNOWN_ACCOUNT_SENTENCE
    assert service.UNKNOWN_ACCOUNT is UNKNOWN_ACCOUNT


@pytest.mark.parametrize("status, body, code", ERROR_CASES)
def test_error_mapping(client, handler, status, body, code):
    if body is None:
        handler.response = httpx2.Response(status, text="not json")
    else:
        handler.response = httpx2.Response(status, json=body)
    with pytest.raises(BankError) as error:
        client.get("/application")
    assert error.value.code == code


@pytest.mark.parametrize("status, body, code", ERROR_CASES)
def test_error_from_response_is_a_pure_mapping(status, body, code):
    error = error_from_response(status, body)
    assert isinstance(error, BankError)
    assert error.code == code


def test_session_expired_tells_the_owner_to_run_the_session_command():
    error = error_from_response(401, {"error": "EXPIRED_SESSION"})
    assert REOPEN_SESSION in error.message  # the one advice, shared with the service and the config
    assert "EXPIRED_SESSION" in error.message


def test_api_code_is_appended_only_when_well_formed():
    assert "ASPSP_ERROR" in error_from_response(400, {"error": "ASPSP_ERROR"}).message
    assert "x y" not in error_from_response(500, {"error": "x y"}).message
    odd = "SOME_" + UID
    assert UID not in error_from_response(500, {"error": odd}).message
    long_code = "A" * 41
    assert long_code not in error_from_response(500, {"error": long_code}).message


def test_api_message_and_detail_are_never_copied(client, handler):
    handler.response = httpx2.Response(
        400,
        json={"error": "ASPSP_ERROR", "message": "SECRET-IN-MESSAGE", "detail": "SECRET-IN-DETAIL"},
    )
    with pytest.raises(BankError) as error:
        client.get("/application")
    assert "SECRET" not in str(error.value)
    assert "SECRET" not in error.value.message


def test_transport_failure_gives_network_error_without_the_url_query():
    def failing(request: httpx2.Request) -> httpx2.Response:
        raise httpx2.ConnectError(f"cannot reach {request.url}", request=request)

    client = ReadOnlyClient(lambda: TOKEN, transport=httpx2.MockTransport(failing))
    with pytest.raises(BankError) as error:
        client.get("/accounts/" + UID + "/transactions", params={"continuation_key": "KEY-MARKER"})
    assert error.value.code == "network_error"
    text = str(error.value)
    assert UID not in text and "KEY-MARKER" not in text and "cannot reach" not in text
    assert "api.enablebanking.com" not in text
    assert error.value.__cause__ is None
    assert error.value.__suppress_context__ is True


@pytest.mark.parametrize("failure", [httpx2.ReadTimeout, httpx2.ConnectTimeout, httpx2.PoolTimeout])
def test_timeout_gives_network_error_with_its_own_sentence(failure):
    def slow(request: httpx2.Request) -> httpx2.Response:
        raise failure(f"timed out on {request.url}", request=request)

    client = ReadOnlyClient(lambda: TOKEN, transport=httpx2.MockTransport(slow))
    with pytest.raises(BankError) as error:
        client.get("/accounts/" + UID + "/transactions", params={"continuation_key": "KEY-MARKER"})
    assert error.value.code == "network_error"
    assert error.value.message == "The aggregator did not answer in time; the request was not retried."
    text = str(error.value)
    assert UID not in text and "KEY-MARKER" not in text and "api.enablebanking.com" not in text
    assert error.value.__cause__ is None


def test_other_transport_failure_keeps_the_unreachable_sentence():
    def failing(request: httpx2.Request) -> httpx2.Response:
        raise httpx2.ConnectError("refused", request=request)

    client = ReadOnlyClient(lambda: TOKEN, transport=httpx2.MockTransport(failing))
    with pytest.raises(BankError) as error:
        client.get("/application")
    assert error.value.message == "The aggregator could not be reached."


def test_client_waits_30_seconds():
    http = ReadOnlyClient(lambda: TOKEN)._http
    assert http.timeout == httpx2.Timeout(30.0)


def test_environment_proxy_is_ignored(monkeypatch):
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.example.invalid:8080")
    monkeypatch.setenv("ALL_PROXY", "http://proxy.example.invalid:8080")
    # Control: the variable is effective on a client that trusts the environment.
    trusting = httpx2.Client(base_url=BASE_URL)
    url = httpx2.URL(BASE_URL + "/application")
    assert trusting._transport_for_url(url) is not trusting._transport
    trusting.close()

    http = ReadOnlyClient(lambda: TOKEN)._http
    assert http.trust_env is False
    assert http._mounts == {}
    assert http._transport_for_url(url) is http._transport


def test_non_transport_library_error_gives_aggregator_error():
    def failing(request: httpx2.Request) -> httpx2.Response:
        raise httpx2.DecodingError(f"cannot decode {request.url}", request=request)

    client = ReadOnlyClient(lambda: TOKEN, transport=httpx2.MockTransport(failing))
    with pytest.raises(BankError) as error:
        client.get("/accounts/" + UID + "/balances", params={"continuation_key": "KEY-MARKER"})
    assert error.value.code == "aggregator_error"
    text = str(error.value)
    assert UID not in text and "KEY-MARKER" not in text and "cannot decode" not in text
    assert "api.enablebanking.com" not in text
    assert error.value.__cause__ is None
    assert error.value.__suppress_context__ is True


def test_broken_content_encoding_gives_aggregator_error(client, handler):
    # A stream, so that decoding happens when the client reads the body.
    stream = httpx2.ByteStream(b"this is not gzip")
    handler.response = httpx2.Response(200, headers={"content-encoding": "gzip"}, stream=stream)
    with pytest.raises(BankError) as error:
        client.get("/accounts/" + UID + "/balances")
    assert error.value.code == "aggregator_error"
    assert UID not in str(error.value)


@pytest.mark.parametrize(
    "name",
    [
        "httpx2",
        "httpcore2",
        "httpcore2.connection",
        "httpcore2.http11",
        "httpcore2.http2",
        "httpcore2.proxy",
        "httpcore2.socks",
    ],
)
def test_http_library_loggers_stay_above_info(name, caplog):
    # The transport layer traces full headers at DEBUG; a mock transport never reaches it,
    # so the effective level is checked directly, with the root logger opened to DEBUG.
    import mcp_banque.enablebanking.client  # noqa: F401

    caplog.set_level(logging.DEBUG)
    assert logging.getLogger().getEffectiveLevel() == logging.DEBUG
    assert logging.getLogger(name).getEffectiveLevel() > logging.INFO


def test_log_line_uses_the_path_template(client, caplog):
    caplog.set_level(logging.INFO, logger="mcp_banque")
    client.get("/accounts/" + UID + "/balances")
    assert "GET /accounts/{id}/balances -> 200" in caplog.text and UID not in caplog.text


def test_log_line_carries_no_query_nor_token_nor_identifier(client, handler, caplog):
    caplog.set_level(logging.DEBUG)
    handler.response = httpx2.Response(401, json={"error": "EXPIRED_SESSION", "message": "SECRET"})
    with pytest.raises(BankError):
        client.get("/sessions/" + UID, params={"continuation_key": "KEY-MARKER"})
    lines = [r.getMessage() for r in caplog.records if r.name.startswith("mcp_banque")]
    assert lines == ["GET /sessions/{id} -> 401"]
    for forbidden in (UID, "KEY-MARKER", TOKEN, "SECRET"):
        assert forbidden not in caplog.text
