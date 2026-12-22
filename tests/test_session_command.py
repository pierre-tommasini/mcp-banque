"""The session command: its own closed list, the `open` flow, `status`, `banks`.

Every test goes through the fake transport of this file: the command never reaches the
aggregator from the test suite.
"""

import io
import json
import logging
import os
import re
import runpy
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx2
import pytest
from support.profiles import make_profile

from mcp_banque.config import StoredSession, load_config, read_session_file
from mcp_banque.enablebanking.client import PathNotAllowed
from mcp_banque.errors import BankError
from mcp_banque.paths import git_marker_above
from mcp_banque_session.__main__ import main
from mcp_banque_session.client import SessionClient
from mcp_banque_session.flow import (
    ADDRESS_CLEAR,
    ADDRESS_CLEAR_AUTHORIZATION,
    ADDRESS_EXPOSED,
    Authorization,
    address_exposes,
    address_verdict,
    complete_authorization,
    parse_redirect,
    start_authorization,
    write_session_file,
)

UID = "0b6c1f2e-8d3a-4c5b-9e7f-1a2b3c4d5e6f"
APPLICATION_ID = "3c2b1a09-8f7e-4d6c-9b5a-4e3d2c1b0a99"
SESSION_ID = "7a1b2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c4d"
ACCOUNT_A = "11111111-2222-4333-8444-555555555555"
ACCOUNT_B = "66666666-7777-4888-9999-aaaaaaaaaaaa"
AUTHORIZATION_ID = "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee"
TOKEN = "TOKEN-MARKER"
STATE = "state-marker-for-tests"
CODE = "code-marker-for-tests"
REDIRECT = "https://localhost/callback"
AUTH_URL = "https://authorize.bank-test.invalid/start?ref=fictitious"
BANK = "Mock ASPSP"
NOW = datetime(2026, 12, 2, 12, 0, tzinfo=UTC)


class FakeApi:
    """Fake transport handler: records every request, answers like the documented API."""

    def __init__(self) -> None:
        self.requests: list[httpx2.Request] = []
        self.environment = "SANDBOX"
        self.active = True
        self.maximum_consent_validity: int | None = None
        self.session_access: dict | None = None  # None: echo the valid_until asked in POST /auth
        self.auth_body: dict | None = None
        self.auth_url = AUTH_URL
        self.accounts: list = [{"uid": ACCOUNT_A}, {"uid": ACCOUNT_B}]
        self.extra_banks: list = []

    def __call__(self, request: httpx2.Request) -> httpx2.Response:
        self.requests.append(request)
        route = (request.method, request.url.path)
        if route == ("GET", "/application"):
            return httpx2.Response(200, json={"environment": self.environment, "active": self.active})
        if route == ("GET", "/aspsps"):
            bank = {"name": BANK, "country": "FI"}
            if self.maximum_consent_validity is not None:
                bank["maximum_consent_validity"] = self.maximum_consent_validity
            banks = [bank, {"name": "Banque Exemple", "country": "FI"}, *self.extra_banks]
            return httpx2.Response(200, json={"aspsps": banks})
        if route == ("POST", "/auth"):
            self.auth_body = json.loads(request.content)
            return httpx2.Response(
                200, json={"url": self.auth_url, "authorization_id": AUTHORIZATION_ID, "psu_id_hash": "hash"}
            )
        if route == ("POST", "/sessions"):
            access = self.session_access
            if access is None:
                access = {"valid_until": self.auth_body["access"]["valid_until"]}
            return httpx2.Response(
                200,
                json={
                    "session_id": SESSION_ID,
                    "accounts": self.accounts,
                    "aspsp": {"name": BANK, "country": "FI"},
                    "psu_type": "personal",
                    "access": access,
                },
            )
        if route == ("GET", "/sessions/" + SESSION_ID):
            return httpx2.Response(
                200,
                json={
                    "status": "AUTHORIZED",
                    "access": {"valid_until": "2027-01-01T12:00:00+00:00"},
                    "accounts": [ACCOUNT_A, ACCOUNT_B],
                },
            )
        return httpx2.Response(404, json={"error": "NOT_FOUND"})

    @property
    def emitted(self) -> list[tuple[str, str]]:
        return [(r.method, r.url.path) for r in self.requests]

    def redirected(self, _prompt: str = "") -> str:
        """What the owner pastes: the return address, carrying the state sent in POST /auth."""
        return f"{REDIRECT}?code={CODE}&state={self.auth_body['state']}"


@pytest.fixture
def fake() -> FakeApi:
    return FakeApi()


@pytest.fixture
def transport(fake: FakeApi) -> httpx2.MockTransport:
    return httpx2.MockTransport(fake)


@pytest.fixture
def world(tmp_path, monkeypatch, rsa_key_file):
    """A configuration world in tmp_path; no variable of the machine is seen."""
    for name in list(os.environ):
        if name.startswith(("ENABLEBANKING_", "MCP_BANQUE_")):
            monkeypatch.delenv(name)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("ENABLEBANKING_APPLICATION_ID", APPLICATION_ID)
    monkeypatch.setenv("ENABLEBANKING_PRIVATE_KEY_PATH", str(rsa_key_file))
    monkeypatch.setenv("ENABLEBANKING_REDIRECT_URL", REDIRECT)
    return tmp_path


def config_of(world):
    return load_config(world, os.environ)


def run(argv, transport, ask=None, fake=None):
    if ask is None:
        ask = fake.redirected
    return main(argv, ask=ask, transport=transport, clock=lambda: NOW)


# --- the client -------------------------------------------------------------------------


@pytest.mark.parametrize(
    "method, path",
    [
        ("GET", "/payments/" + UID),
        ("POST", "/payments"),
        ("POST", "/payments/" + UID + "/submit"),
        ("POST", "/application"),
        ("GET", "/auth"),
        ("POST", "/sessions/" + UID),
        ("GET", "/accounts/" + UID + "/balances"),
        # Added: variants around the allowed paths.
        ("GET", "/sessions"),
        ("POST", "/aspsps"),
        ("GET", "/aspsps?country=FI"),
        ("POST", "/auth/"),
        ("POST", "/sessions/../payments"),
        ("GET", "/sessions/not-a-uuid"),
        ("GET", "https://example.org/application"),
        ("POST", "//example.org/auth"),
        ("GET", "/application#x"),
    ],
)
def test_session_client_refuses_everything_outside_its_list(fake, transport, method, path):
    asked = []

    def token() -> str:
        asked.append(True)
        return TOKEN

    client = SessionClient(token, transport=transport)
    with pytest.raises(PathNotAllowed) as error:
        if method == "GET":
            client.get(path)
        else:
            client.post(path, {})
    assert fake.requests == [] and asked == []
    assert UID not in str(error.value)


def test_session_client_has_no_delete():
    assert not {"delete", "put", "patch"} & set(dir(SessionClient))


@pytest.mark.parametrize(
    "method, path",
    [("DELETE", "/sessions/" + UID), ("PUT", "/auth"), ("PATCH", "/sessions")],
)
def test_session_client_refuses_an_unlisted_method(fake, transport, method, path):
    asked = []

    def token() -> str:
        asked.append(True)
        return TOKEN

    client = SessionClient(token, transport=transport)
    with pytest.raises(PathNotAllowed):
        client._send(method, path)
    assert fake.requests == [] and asked == []


@pytest.mark.parametrize(
    "method, path",
    [
        ("GET", "/application"),
        ("GET", "/aspsps"),
        ("GET", "/sessions/" + SESSION_ID),
        ("POST", "/auth"),
        ("POST", "/sessions"),
    ],
)
def test_session_client_sends_its_list_to_the_fixed_host(fake, transport, method, path):
    client = SessionClient(lambda: TOKEN, transport=transport)
    fake.auth_body = {"access": {"valid_until": "2027-01-01T12:00:00+00:00"}}
    if method == "GET":
        client.get(path)
    else:
        client.post(path, {"code": CODE})
    request = fake.requests[0]
    assert (request.method, request.url.scheme, request.url.host, request.url.path) == (
        method,
        "https",
        "api.enablebanking.com",
        path,
    )
    assert request.headers["authorization"] == "Bearer " + TOKEN
    assert not [name for name in request.headers if name.lower().startswith("psu-")]


def test_session_client_does_not_follow_a_redirect():
    sent = []

    def handler(request):
        sent.append(request)
        return httpx2.Response(302, headers={"location": "https://example.org/auth"})

    client = SessionClient(lambda: TOKEN, transport=httpx2.MockTransport(handler))
    with pytest.raises(BankError) as error:
        client.post("/auth", {})
    assert error.value.code == "aggregator_error" and len(sent) == 1


@pytest.mark.parametrize(
    "response, code",
    [
        (httpx2.Response(200, content=b"<html>Proxy</html>"), "aggregator_error"),
        (httpx2.Response(200, json=[1, 2]), "aggregator_error"),
        (httpx2.Response(429, json={}), "rate_limited"),
        (httpx2.Response(400, json={"error": "ASPSP_ERROR", "message": "secret detail"}), "bank_error"),
    ],
)
def test_session_client_maps_bad_responses(response, code):
    client = SessionClient(lambda: TOKEN, transport=httpx2.MockTransport(lambda _: response))
    with pytest.raises(BankError) as error:
        client.get("/application")
    assert error.value.code == code
    assert "secret detail" not in str(error.value) and "Proxy" not in str(error.value)


def test_session_client_network_failure_is_network_error():
    def handler(request):
        raise httpx2.ConnectError("boom " + str(request.url))

    client = SessionClient(lambda: TOKEN, transport=httpx2.MockTransport(handler))
    with pytest.raises(BankError) as error:
        client.get("/sessions/" + SESSION_ID)
    assert error.value.code == "network_error"
    assert SESSION_ID not in str(error.value) and error.value.__cause__ is None


@pytest.mark.parametrize("failure", [httpx2.ReadTimeout, httpx2.ConnectTimeout])
def test_session_client_timeout_is_a_network_error_with_its_own_sentence(failure):
    def handler(request):
        raise failure("timed out on " + str(request.url), request=request)

    client = SessionClient(lambda: TOKEN, transport=httpx2.MockTransport(handler))
    with pytest.raises(BankError) as error:
        client.get("/sessions/" + SESSION_ID)
    assert error.value.code == "network_error"
    assert error.value.message == "The aggregator did not answer in time; the request was not retried."
    assert SESSION_ID not in str(error.value) and "api.enablebanking.com" not in str(error.value)
    assert error.value.__cause__ is None


def test_session_client_waits_30_seconds():
    assert SessionClient(lambda: TOKEN)._http.timeout == httpx2.Timeout(30.0)


def test_session_client_log_line_has_the_template_only(fake, transport, caplog):
    client = SessionClient(lambda: TOKEN, transport=transport)
    with caplog.at_level(logging.INFO, logger="mcp_banque_session"):
        client.get("/sessions/" + SESSION_ID)
    assert "GET /sessions/{id} -> 200" in caplog.text
    assert SESSION_ID not in caplog.text and TOKEN not in caplog.text


# --- the flow ---------------------------------------------------------------------------


def test_auth_request_body(fake, transport):
    client = SessionClient(lambda: TOKEN, transport=transport)
    authorization = start_authorization(
        client,
        aspsp_name=BANK,
        aspsp_country="FI",
        redirect_url=REDIRECT,
        valid_until=NOW + timedelta(days=30),
        state=STATE,
        psu_type="personal",
    )
    assert authorization == Authorization(AUTH_URL, AUTHORIZATION_ID)
    assert fake.emitted == [("POST", "/auth")]
    assert fake.auth_body == {
        "access": {"valid_until": "2027-01-01T12:00:00+00:00"},
        "aspsp": {"name": BANK, "country": "FI"},
        "state": STATE,
        "redirect_url": REDIRECT,
        "psu_type": "personal",
    }


@pytest.mark.parametrize(
    "written",
    [SESSION_ID, SESSION_ID.upper(), SESSION_ID.replace("-", ""), SESSION_ID.replace("-", "%2D")],
)
def test_address_exposes_finds_the_identifier_however_written(written):
    assert address_exposes(f"https://authorize.bank-test.invalid/start?sessionid={written}", SESSION_ID)


def test_address_exposes_is_false_for_another_identifier():
    address = f"https://authorize.bank-test.invalid/start?sessionid={AUTHORIZATION_ID}"
    assert not address_exposes(address, SESSION_ID)


def test_verdict_clear_names_the_authorisation_identifier_without_printing_it():
    address = f"https://authorize.bank-test.invalid/start?sessionid={AUTHORIZATION_ID}"
    exposed, sentence = address_verdict(Authorization(address, AUTHORIZATION_ID), SESSION_ID)
    assert (exposed, sentence) == (False, ADDRESS_CLEAR + ADDRESS_CLEAR_AUTHORIZATION)
    assert AUTHORIZATION_ID not in sentence


def test_verdict_clear_without_authorisation_identifier():
    assert address_verdict(Authorization(AUTH_URL, None), SESSION_ID) == (False, ADDRESS_CLEAR)


def test_verdict_exposed():
    address = f"https://authorize.bank-test.invalid/start?sessionid={SESSION_ID}"
    assert address_verdict(Authorization(address, None), SESSION_ID) == (True, ADDRESS_EXPOSED)


def test_start_authorization_drops_an_authorisation_identifier_that_is_not_a_uuid():
    def odd(_request):
        return httpx2.Response(200, json={"url": AUTH_URL, "authorization_id": "not-a-uuid"})

    client = SessionClient(lambda: TOKEN, transport=httpx2.MockTransport(odd))
    authorization = start_authorization(
        client,
        aspsp_name=BANK,
        aspsp_country="FI",
        redirect_url=REDIRECT,
        valid_until=NOW + timedelta(days=30),
        state=STATE,
        psu_type="personal",
    )
    assert authorization == Authorization(AUTH_URL, None)


def test_parse_redirect_returns_the_code():
    assert parse_redirect("https://localhost/callback?code=abc&state=" + STATE, STATE, sandbox=True) == "abc"


@pytest.mark.parametrize(
    "pasted",
    [
        "https://localhost/callback?code=abc&state=other",
        "https://localhost/callback?error=access_denied&state=" + STATE,
        "https://localhost/callback",
        "not a url",
        # Added: a code without state, a doubled state, an empty code.
        "https://localhost/callback?code=abc",
        "https://localhost/callback?code=abc&state=" + STATE + "&state=" + STATE,
        "https://localhost/callback?code=&state=" + STATE,
    ],
)
def test_parse_redirect_refuses(pasted):
    with pytest.raises(BankError) as error:
        parse_redirect(pasted, STATE, sandbox=True)
    assert error.value.code == "invalid_request"
    assert "abc" not in str(error.value) and STATE not in str(error.value)
    assert "access_denied" not in str(error.value)


def test_complete_authorization_reads_the_session(fake, transport):
    fake.auth_body = {"access": {"valid_until": "2027-01-01T12:00:00+00:00"}}
    client = SessionClient(lambda: TOKEN, transport=transport)
    stored, count = complete_authorization(
        client,
        CODE,
        aspsp_name=BANK,
        aspsp_country="FI",
        now=NOW,
        requested_valid_until=NOW + timedelta(days=5),
    )
    assert count == 2
    assert stored == StoredSession(
        session_id=SESSION_ID,
        valid_until=datetime(2027, 1, 1, 12, 0, tzinfo=UTC),
        aspsp_name=BANK,
        aspsp_country="FI",
        created=NOW,
    )
    assert json.loads(fake.requests[0].content) == {"code": CODE}


@pytest.mark.parametrize("access", [{}, {"valid_until": "2027-01-01T12:00:00"}, {"valid_until": 3}])
def test_complete_authorization_falls_back_on_the_requested_end(fake, transport, access):
    fake.auth_body = {}
    fake.session_access = access
    client = SessionClient(lambda: TOKEN, transport=transport)
    stored, _ = complete_authorization(
        client,
        CODE,
        aspsp_name=BANK,
        aspsp_country="FI",
        now=NOW,
        requested_valid_until=NOW + timedelta(days=5),
    )
    assert stored.valid_until == NOW + timedelta(days=5)


def test_session_file_round_trips(tmp_path):
    config = load_config(tmp_path, {})
    stored = StoredSession(
        session_id=SESSION_ID,
        valid_until=datetime(2027, 1, 1, 12, 0, tzinfo=UTC),
        aspsp_name=BANK,
        aspsp_country="FI",
        created=NOW,
    )
    write_session_file(config.session_file, stored)
    assert read_session_file(config) == stored


@pytest.mark.skipif(os.name == "nt", reason="file modes are POSIX only")
def test_session_file_is_private(tmp_path):
    path = tmp_path / "folder" / "session.json"
    write_session_file(path, StoredSession(SESSION_ID, NOW + timedelta(days=1), BANK, "FI", NOW))
    assert path.stat().st_mode & 0o777 == 0o600


# --- open -------------------------------------------------------------------------------


def test_open_writes_the_session_file_and_never_prints_the_session_id(world, fake, transport, capsys, caplog):
    with caplog.at_level(logging.DEBUG):
        code = run(["open", "--bank", BANK, "--country", "FI"], transport, fake=fake)
    assert code == 0 and read_session_file(config_of(world)).session_id == SESSION_ID
    assert fake.emitted == [
        ("GET", "/application"),
        ("GET", "/aspsps"),
        ("POST", "/auth"),
        ("POST", "/sessions"),
    ]
    assert dict(fake.requests[1].url.params) == {"country": "FI"}
    out = capsys.readouterr()
    printed = out.out + out.err + caplog.text
    assert "2 account(s)" in out.out and "2027-01-01" in out.out and AUTH_URL in out.out
    state = fake.auth_body["state"]
    for secret in (SESSION_ID, CODE, state, TOKEN, ACCOUNT_A):
        assert secret not in printed
    assert "Bearer" not in caplog.text


def test_open_prints_a_clear_verdict_and_exits_zero(world, fake, transport, capsys):
    code = run(["open", "--bank", BANK, "--country", "FI"], transport, fake=fake)
    out = capsys.readouterr().out
    assert code == 0
    assert ADDRESS_CLEAR in out and ADDRESS_EXPOSED not in out
    assert SESSION_ID not in out and AUTHORIZATION_ID not in out


def test_open_exposed_address_exits_two_after_writing_the_session(world, fake, transport, capsys):
    fake.auth_url = f"https://authorize.bank-test.invalid/start?sessionid={SESSION_ID}"
    code = run(["open", "--bank", BANK, "--country", "FI"], transport, fake=fake)
    out = capsys.readouterr().out
    assert code == 2
    assert read_session_file(config_of(world)).session_id == SESSION_ID
    assert ADDRESS_EXPOSED in out
    assert out.count(SESSION_ID) == 1


def test_open_state_is_random_and_url_safe(world, fake, transport):
    run(["open", "--bank", BANK, "--country", "FI"], transport, fake=fake)
    first = fake.auth_body["state"]
    run(["open", "--bank", BANK, "--country", "FI"], transport, fake=fake)
    assert fake.auth_body["state"] != first
    assert re.fullmatch(r"[A-Za-z0-9_-]{32}", first)


def test_open_sends_the_configured_redirect_url(world, fake, transport, monkeypatch):
    configured = "https://localhost/other-callback"
    monkeypatch.setenv("ENABLEBANKING_REDIRECT_URL", configured)

    def ask(_prompt):
        return f"{configured}?code={CODE}&state={fake.auth_body['state']}"

    assert run(["open", "--bank", BANK, "--country", "FI"], transport, ask=ask) == 0
    assert fake.auth_body["redirect_url"] == configured


def test_open_refusal_with_the_right_state_opens_nothing(world, fake, transport, capsys):
    def ask(_prompt):
        return f"{REDIRECT}?error=access_denied&error_description=refused&state={fake.auth_body['state']}"

    assert run(["open", "--bank", BANK, "--country", "FI"], transport, ask=ask) == 1
    assert ("POST", "/sessions") not in fake.emitted
    err = capsys.readouterr().err
    assert err.startswith("invalid_request: ") and "access_denied" not in err
    assert not config_of(world).session_file.exists()


@pytest.mark.parametrize(
    "environment, active, error",
    [("PRODUCTION", True, "not_sandbox"), ("SANDBOX", False, "application_inactive")],
)
def test_open_refuses_a_production_application(world, fake, transport, capsys, environment, active, error):
    fake.environment, fake.active = environment, active
    assert run(["open", "--bank", BANK, "--country", "FI"], transport, fake=fake) == 1
    assert fake.emitted == [("GET", "/application")]
    assert capsys.readouterr().err.startswith(error + ": ")
    assert not config_of(world).session_file.exists()


def test_open_default_is_30_days(world, fake, transport):
    assert run(["open", "--bank", BANK, "--country", "FI"], transport, fake=fake) == 0
    asked = datetime.fromisoformat(fake.auth_body["access"]["valid_until"])
    assert asked == NOW + timedelta(days=30) and asked.utcoffset() is not None
    stored = read_session_file(config_of(world))
    assert stored.valid_until == NOW + timedelta(days=30) and stored.created == NOW


def test_open_days_option(world, fake, transport):
    assert run(["open", "--bank", BANK, "--country", "FI", "--days", "7"], transport, fake=fake) == 0
    assert datetime.fromisoformat(fake.auth_body["access"]["valid_until"]) == NOW + timedelta(days=7)


def test_open_caps_validity_at_the_bank_maximum(world, fake, transport):
    fake.maximum_consent_validity = 864000  # ten days, in seconds
    assert run(["open", "--bank", BANK, "--country", "FI"], transport, fake=fake) == 0
    assert datetime.fromisoformat(fake.auth_body["access"]["valid_until"]) == NOW + timedelta(days=10)


def test_open_stores_the_end_date_given_by_the_api(world, fake, transport, capsys):
    fake.session_access = {"valid_until": "2026-12-20T08:00:00+01:00"}
    assert run(["open", "--bank", BANK, "--country", "FI"], transport, fake=fake) == 0
    stored = read_session_file(config_of(world))
    assert stored.valid_until == datetime.fromisoformat("2026-12-20T08:00:00+01:00")
    assert (stored.aspsp_name, stored.aspsp_country) == (BANK, "FI")
    assert "2026-12-20" in capsys.readouterr().out


def test_open_refuses_an_unknown_bank(world, fake, transport, capsys):
    assert run(["open", "--bank", "Mock", "--country", "FI"], transport, fake=fake) == 1
    assert fake.emitted == [("GET", "/application"), ("GET", "/aspsps")]
    assert capsys.readouterr().err.startswith("invalid_request: ")


@pytest.mark.parametrize("days", ["0", "-3"])
def test_open_refuses_non_positive_days(world, fake, transport, capsys, days):
    assert run(["open", "--bank", BANK, "--country", "FI", "--days", days], transport, fake=fake) == 1
    assert fake.requests == []
    assert capsys.readouterr().err.startswith("invalid_request: ")


@pytest.mark.parametrize(
    "pasted",
    [
        f"{REDIRECT}?code={CODE}&state=wrong-state",
        f"{REDIRECT}?error=access_denied&error_description=refused&state=",
        "nonsense",
    ],
)
def test_open_refuses_a_bad_redirect_and_writes_nothing(world, fake, transport, capsys, pasted):
    assert run(["open", "--bank", BANK, "--country", "FI"], transport, ask=lambda _: pasted) == 1
    assert ("POST", "/sessions") not in fake.emitted
    err = capsys.readouterr().err
    assert err.startswith("invalid_request: ") and CODE not in err and "nonsense" not in err
    assert not config_of(world).session_file.exists()


@pytest.mark.parametrize("exception", [KeyboardInterrupt, EOFError])
def test_open_interrupted_at_the_prompt(world, fake, transport, capsys, exception):
    def ask(_prompt):
        raise exception

    assert run(["open", "--bank", BANK, "--country", "FI"], transport, ask=ask) == 1
    assert ("POST", "/sessions") not in fake.emitted
    assert "Traceback" not in capsys.readouterr().err
    assert not config_of(world).session_file.exists()


@pytest.mark.parametrize(
    "variable, argv",
    [
        ("ENABLEBANKING_REDIRECT_URL", ["open", "--bank", BANK, "--country", "FI"]),
        ("ENABLEBANKING_APPLICATION_ID", ["open", "--bank", BANK, "--country", "FI"]),
        ("ENABLEBANKING_PRIVATE_KEY_PATH", ["banks", "--country", "FI"]),
        ("ENABLEBANKING_APPLICATION_ID", ["status"]),
    ],
)
def test_incomplete_configuration_exits_1_with_the_variable_name(
    world, fake, transport, capsys, monkeypatch, variable, argv
):
    monkeypatch.delenv(variable)
    if argv == ["status"]:
        write_session_file(
            config_of(world).session_file,
            StoredSession(SESSION_ID, NOW + timedelta(days=1), BANK, "FI", NOW),
        )
    assert run(argv, transport, fake=fake) == 1
    assert fake.requests == []
    err = capsys.readouterr().err
    assert err.startswith("config_incomplete: ") and variable in err


# --- status and banks -------------------------------------------------------------------


def test_status_prints_state_and_end_date_only(world, fake, transport, capsys):
    write_session_file(
        config_of(world).session_file,
        StoredSession(SESSION_ID, NOW + timedelta(days=30), BANK, "FI", NOW),
    )
    assert run(["status"], transport, fake=fake) == 0
    assert fake.emitted == [("GET", "/application"), ("GET", "/sessions/" + SESSION_ID)]
    out = capsys.readouterr()
    assert "AUTHORIZED" in out.out and "2027-01-01" in out.out
    for secret in (SESSION_ID, ACCOUNT_A, ACCOUNT_B):
        assert secret not in out.out + out.err


def test_status_without_session_file(world, fake, transport, capsys):
    assert run(["status"], transport, fake=fake) == 1
    assert fake.requests == []
    err = capsys.readouterr().err
    assert err.startswith("session_missing: ")
    assert "uv run python -m mcp_banque_session open" in err


def test_banks_lists_names_for_a_country(world, fake, transport, capsys):
    assert run(["banks", "--country", "FI"], transport, fake=fake) == 0
    assert fake.emitted == [("GET", "/application"), ("GET", "/aspsps")]
    assert dict(fake.requests[1].url.params) == {"country": "FI"}
    assert capsys.readouterr().out.splitlines() == [BANK, "Banque Exemple"]


@pytest.mark.parametrize("argv", [["status"], ["banks", "--country", "FI"]])
@pytest.mark.parametrize(
    "environment, active, error",
    [("PRODUCTION", True, "not_sandbox"), ("SANDBOX", False, "application_inactive")],
)
def test_status_and_banks_refuse_a_non_sandbox_application(
    world, fake, transport, capsys, argv, environment, active, error
):
    write_session_file(
        config_of(world).session_file,
        StoredSession(SESSION_ID, NOW + timedelta(days=30), BANK, "FI", NOW),
    )
    fake.environment, fake.active = environment, active
    assert run(argv, transport, fake=fake) == 1
    assert fake.emitted == [("GET", "/application")]
    out = capsys.readouterr()
    assert out.err.startswith(error + ": ") and out.out == ""


def test_aggregator_error_is_printed_with_its_code(world, capsys):
    transport = httpx2.MockTransport(lambda _: httpx2.Response(500, json={"message": "inner text"}))
    assert run(["banks", "--country", "FI"], transport, ask=input) == 1
    err = capsys.readouterr().err
    assert err.startswith("aggregator_error: ") and "inner text" not in err


def test_unexpected_failure_prints_its_class_only(world, fake, transport, capsys, monkeypatch):
    def broken(path, stored):
        raise OSError("SECRET-IN-EXCEPTION")

    monkeypatch.setattr("mcp_banque_session.__main__.write_session_file", broken)
    assert run(["open", "--bank", BANK, "--country", "FI"], transport, fake=fake) == 1
    captured = capsys.readouterr()
    assert captured.err == "internal_error: unexpected failure (OSError)\n"
    assert "SECRET-IN-EXCEPTION" not in captured.out + captured.err
    assert "Traceback" not in captured.out + captured.err


# --- entry point ------------------------------------------------------------------------


def test_python_m_entry_prints_the_usage(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(sys, "argv", ["mcp_banque_session", "--help"])
    monkeypatch.delitem(sys.modules, "mcp_banque_session.__main__", raising=False)
    with pytest.raises(SystemExit) as exit_:
        runpy.run_module("mcp_banque_session", run_name="__main__")
    assert exit_.value.code == 0
    out = capsys.readouterr().out
    assert all(name in out for name in ("open", "status", "banks", "--profile"))
    assert "usage: python -m mcp_banque_session" in out  # the module form, never a launcher
    assert "open a session on a bank" in out and "sandbox" not in out.lower()


# Seen on the sandbox: a mock bank without test data sends the browser back with
# `error=invalid_request`, which is not a refusal by the owner.


def test_parse_redirect_names_an_aggregator_error_that_is_not_a_refusal():
    with pytest.raises(BankError) as error:
        parse_redirect(REDIRECT + "?error=invalid_request&state=" + STATE, STATE, sandbox=True)
    assert error.value.code == "invalid_request"
    assert "(error: invalid_request)" in error.value.message
    assert "refused" not in error.value.message
    assert "test data" in error.value.message


def test_parse_redirect_keeps_the_refusal_sentence_for_access_denied():
    with pytest.raises(BankError) as error:
        parse_redirect(REDIRECT + "?error=access_denied&state=" + STATE, STATE, sandbox=True)
    assert "refused" in error.value.message
    assert "access_denied" not in error.value.message


@pytest.mark.parametrize("raw", ["x%20y", "Invalid-Request", "a" * 60, "https%3A%2F%2Fhost.invalid%2F", ""])
def test_parse_redirect_never_echoes_an_error_value_that_is_not_code_shaped(raw):
    with pytest.raises(BankError) as error:
        parse_redirect(REDIRECT + "?error=" + raw + "&state=" + STATE, STATE, sandbox=True)
    assert error.value.code == "invalid_request"
    assert "(error:" not in error.value.message
    assert "host.invalid" not in error.value.message and "aaaa" not in error.value.message


def test_parse_redirect_never_echoes_the_error_description():
    pasted = REDIRECT + "?error=invalid_request&error_description=SECRET-IN-DESCRIPTION&state=" + STATE
    with pytest.raises(BankError) as error:
        parse_redirect(pasted, STATE, sandbox=True)
    assert "SECRET-IN-DESCRIPTION" not in error.value.message


# --- with a profile ---------------------------------------------------------------------

NO_ACCOUNT = "No account came back: no session was opened and the session file was left as it was."
LINKED_ONLY = " In production with linked accounts, only linked accounts are served."
OPEN = ["open", "--bank", BANK, "--country", "FI"]
SUB_COMMANDS = [OPEN, ["status"], ["banks", "--country", "FI"]]


def _no_repository_around(tmp_path):
    """A production profile is refused inside a git repository: tests building one need tmp_path outside."""
    if git_marker_above(tmp_path) is not None:
        pytest.skip("the temporary folder sits under a git repository on this machine")


@pytest.fixture
def profile_world(tmp_path, monkeypatch, rsa_key_file):
    """A working directory with no .env, no variable of the machine, and a key ready to copy."""
    for name in list(os.environ):
        if name.startswith(("ENABLEBANKING_", "MCP_BANQUE_")):
            monkeypatch.delenv(name)
    cwd = tmp_path / "travail"
    cwd.mkdir()
    monkeypatch.chdir(cwd)
    return tmp_path


def profile_of(tmp_path, rsa_key_file, environment="sandbox"):
    """A profile folder in tmp_path: profile.toml with the redirect address, and its key."""
    if environment != "sandbox":
        _no_repository_around(tmp_path)
    redirect = f"redirect_url = {json.dumps(REDIRECT)}"
    folder = make_profile(tmp_path / "profil", environment=environment, extra=redirect)
    (folder / "application.pem").write_bytes(rsa_key_file.read_bytes())
    return folder


def run_profile(argv, folder, transport, *, ask=None, fake=None, code_location=None):
    if ask is None:
        ask = fake.redirected
    return main(
        ["--profile", str(folder), *argv],
        ask=ask,
        transport=transport,
        clock=lambda: NOW,
        code_location=code_location,
    )


def _stored_session_in(folder):
    stored = StoredSession(SESSION_ID, NOW + timedelta(days=30), BANK, "FI", NOW)
    write_session_file(folder / "session.json", stored)


def test_open_with_a_profile_writes_the_session_in_the_profile_folder(
    profile_world, rsa_key_file, fake, transport
):
    folder = profile_of(profile_world, rsa_key_file)
    assert run_profile(OPEN, folder, transport, fake=fake, code_location=profile_world) == 0
    session = json.loads((folder / "session.json").read_text(encoding="utf-8"))
    assert session["session_id"] == SESSION_ID
    assert not (profile_world / "travail" / ".mcp-banque").exists()
    assert fake.emitted == [
        ("GET", "/application"),
        ("GET", "/aspsps"),
        ("POST", "/auth"),
        ("POST", "/sessions"),
    ]


def test_status_and_banks_read_the_profile(profile_world, rsa_key_file, fake, transport, capsys):
    folder = profile_of(profile_world, rsa_key_file)
    _stored_session_in(folder)
    assert run_profile(["status"], folder, transport, fake=fake, code_location=profile_world) == 0
    assert fake.emitted == [("GET", "/application"), ("GET", "/sessions/" + SESSION_ID)]
    assert "AUTHORIZED" in capsys.readouterr().out
    banks = ["banks", "--country", "FI"]
    assert run_profile(banks, folder, transport, fake=fake, code_location=profile_world) == 0
    assert capsys.readouterr().out.splitlines() == [BANK, "Banque Exemple"]


def test_a_production_profile_meets_a_production_application(
    profile_world, rsa_key_file, fake, transport, capsys
):
    folder = profile_of(profile_world, rsa_key_file, "production")
    fake.environment = "PRODUCTION"
    assert run_profile(OPEN, folder, transport, fake=fake, code_location=profile_world) == 0
    assert (folder / "session.json").exists()
    assert ADDRESS_CLEAR in capsys.readouterr().out


@pytest.mark.parametrize("argv", SUB_COMMANDS)
def test_a_production_profile_refuses_a_sandbox_application(
    profile_world, rsa_key_file, fake, transport, capsys, argv
):
    folder = profile_of(profile_world, rsa_key_file, "production")
    _stored_session_in(folder)
    assert run_profile(argv, folder, transport, fake=fake, code_location=profile_world) == 1
    assert fake.emitted == [("GET", "/application")]
    out = capsys.readouterr()
    assert out.err.startswith("environment_mismatch: ") and out.out == ""


@pytest.mark.parametrize("argv", SUB_COMMANDS)
def test_a_sandbox_profile_refuses_a_production_application(
    profile_world, rsa_key_file, fake, transport, capsys, argv
):
    folder = profile_of(profile_world, rsa_key_file)
    _stored_session_in(folder)
    fake.environment = "PRODUCTION"
    assert run_profile(argv, folder, transport, fake=fake, code_location=profile_world) == 1
    assert fake.emitted == [("GET", "/application")]
    assert capsys.readouterr().err.startswith("environment_mismatch: ")


@pytest.mark.parametrize("argv", SUB_COMMANDS)
def test_from_this_repository_the_command_refuses_a_production_profile(
    profile_world, rsa_key_file, fake, transport, capsys, argv
):
    # main's own code place (the package), no code_location given.
    if git_marker_above(Path(__file__).resolve()) is None:
        pytest.skip("these tests do not run from a git working copy (an exported copy)")
    folder = profile_of(profile_world, rsa_key_file, "production")
    _stored_session_in(folder)
    assert run_profile(argv, folder, transport, fake=fake) == 1
    assert fake.requests == []
    out = capsys.readouterr()
    assert out.err.startswith("production_refused_here: ") and out.err.count("\n") == 1
    assert "Traceback" not in out.err and out.out == ""


def test_a_refused_profile_exits_1_with_its_code_and_no_trace(profile_world, fake, transport, capsys):
    assert run_profile(OPEN, profile_world / "absent", transport, fake=fake, code_location=profile_world) == 1
    assert fake.requests == []
    out = capsys.readouterr()
    assert out.err.startswith("profile_refused: ") and "Traceback" not in out.err


def test_psu_type_is_sent(profile_world, rsa_key_file, fake, transport):
    folder = profile_of(profile_world, rsa_key_file)
    assert run_profile(OPEN, folder, transport, fake=fake, code_location=profile_world) == 0
    assert fake.auth_body["psu_type"] == "personal"
    argv = [*OPEN, "--psu-type", "business"]
    assert run_profile(argv, folder, transport, fake=fake, code_location=profile_world) == 0
    assert fake.auth_body["psu_type"] == "business"


def test_psu_type_accepts_two_values_only(profile_world, rsa_key_file, fake, transport):
    folder = profile_of(profile_world, rsa_key_file)
    with pytest.raises(SystemExit):
        run_profile([*OPEN, "--psu-type", "other"], folder, transport, fake=fake, code_location=profile_world)
    assert fake.requests == []


@pytest.mark.parametrize(
    "argv",
    [
        ["--prof=FOLDER", "status"],
        ["open", "--ban", BANK, "--country", "FI"],
        ["open", "--bank", BANK, "--country", "FI", "--psu", "business"],
        ["banks", "--count", "FI"],
    ],
)
def test_an_abbreviated_option_is_refused(profile_world, fake, transport, capsys, argv):
    with pytest.raises(SystemExit) as end:
        main(argv, ask=fake.redirected, transport=transport, clock=lambda: NOW, code_location=profile_world)
    assert end.value.code == 2  # a usage error: the abbreviation stands for no option
    assert fake.requests == []
    assert " error: " in capsys.readouterr().err


@pytest.mark.parametrize("previous", [True, False])
@pytest.mark.parametrize(
    "environment, sentence", [("sandbox", NO_ACCOUNT), ("production", NO_ACCOUNT + LINKED_ONLY)]
)
def test_no_account_writes_no_session_file(
    profile_world, rsa_key_file, fake, transport, capsys, previous, environment, sentence
):
    folder = profile_of(profile_world, rsa_key_file, environment)
    fake.environment = environment.upper()
    fake.accounts = []
    session_file = folder / "session.json"
    if previous:
        _stored_session_in(folder)
        before = session_file.read_bytes()
    assert run_profile(OPEN, folder, transport, fake=fake, code_location=profile_world) == 1
    assert ("POST", "/sessions") in fake.emitted
    if previous:
        assert session_file.read_bytes() == before
    else:
        assert not session_file.exists()
    out = capsys.readouterr()
    assert out.err == f"invalid_request: {sentence}\n"
    assert "Session opened" not in out.out


def test_no_account_without_a_profile_writes_no_session_file(world, fake, transport, capsys):
    fake.accounts = []
    assert run(OPEN, transport, fake=fake) == 1
    assert not config_of(world).session_file.exists()
    assert capsys.readouterr().err == f"invalid_request: {NO_ACCOUNT}\n"


def test_two_banks_of_the_same_name_are_refused(world, fake, transport, capsys):
    fake.extra_banks = [{"name": BANK, "country": "FI"}]
    assert run(OPEN, transport, fake=fake) == 1
    assert fake.emitted == [("GET", "/application"), ("GET", "/aspsps")]
    assert capsys.readouterr().err == (
        "invalid_request: Several banks carry that exact name for FI; the command will not choose one.\n"
    )
    assert not config_of(world).session_file.exists()


@pytest.mark.parametrize("environment, hinted", [("sandbox", True), ("production", False)])
def test_the_sandbox_hint_is_given_on_the_sandbox_only(
    profile_world, rsa_key_file, fake, transport, capsys, environment, hinted
):
    folder = profile_of(profile_world, rsa_key_file, environment)
    fake.environment = environment.upper()

    def ask(_prompt):
        return f"{REDIRECT}?error=invalid_request&state={fake.auth_body['state']}"

    assert run_profile(OPEN, folder, transport, ask=ask, code_location=profile_world) == 1
    err = capsys.readouterr().err
    assert err.startswith("invalid_request: The authorisation did not complete (error: invalid_request)")
    assert ("test data" in err) is hinted and ("sandbox" in err.lower()) is hinted


@pytest.mark.parametrize("sandbox", [True, False])
def test_parse_redirect_hint_follows_the_environment(sandbox):
    with pytest.raises(BankError) as error:
        parse_redirect(REDIRECT + "?error=invalid_request&state=" + STATE, STATE, sandbox=sandbox)
    assert ("test data" in error.value.message) is sandbox


def test_no_account_still_gives_a_clear_address_verdict(world, fake, transport, capsys):
    fake.accounts = []
    assert run(OPEN, transport, fake=fake) == 1
    out = capsys.readouterr()
    assert ADDRESS_CLEAR in out.out and ADDRESS_EXPOSED not in out.out
    assert out.err == f"invalid_request: {NO_ACCOUNT}\n"
    assert SESSION_ID not in out.out + out.err
    assert not config_of(world).session_file.exists()


def test_no_account_still_gives_an_exposed_address_verdict(world, fake, transport, capsys):
    fake.accounts = []
    fake.auth_url = f"https://authorize.bank-test.invalid/start?sessionid={SESSION_ID}"
    assert run(OPEN, transport, fake=fake) == 2
    out = capsys.readouterr()
    assert ADDRESS_EXPOSED in out.out and out.out.count(SESSION_ID) == 1
    assert out.err == f"invalid_request: {NO_ACCOUNT}\n" and SESSION_ID not in out.err
    assert not config_of(world).session_file.exists()


def test_banks_goes_to_the_end_when_the_output_cannot_write_a_name(world, fake, transport, monkeypatch):
    """Piped on Windows, Python writes cp1252: a name it lacks must not cut the list."""
    fake.extra_banks = [{"name": name, "country": "FI"} for name in ("Šiaulių Exemple", "Zeta Exemple")]
    raw = io.BytesIO()
    monkeypatch.setattr(sys, "stdout", io.TextIOWrapper(raw, encoding="cp1252", newline="\n"))
    code = main(["banks", "--country", "FI"], transport=transport, clock=lambda: NOW)
    sys.stdout.flush()
    assert code == 0
    assert raw.getvalue().decode("cp1252").splitlines()[-1] == "Zeta Exemple"
