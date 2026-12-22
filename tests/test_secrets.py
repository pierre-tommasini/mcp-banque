"""No secret leaves: neither the token, nor the key, nor the session identifier.

For each scenario every tool is called through the protocol, and everything that could carry
a secret is gathered: structured outputs, error texts, the captured log (root logger, DEBUG)
and what was written to stdout and stderr.
"""

import json
import logging
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx2
import pytest
from mcp import Client
from support.fake_api import ACCOUNT_A, SESSION_ID, FakeApi
from support.profiles import make_profile
from support.statement_factory import simple_table_statement

from mcp_banque.config import REOPEN_SESSION, Config, StoredSession
from mcp_banque.enablebanking.adapter import EnableBankingReader
from mcp_banque.enablebanking.client import ReadOnlyClient
from mcp_banque.profile import load_profile
from mcp_banque.server import build_server, build_service
from mcp_banque.service import BankService

TOKEN = "TOKEN-MARKER"
KEY = "KEY-MARKER"
APPLICATION_ID = "55555555-5555-4555-8555-555555555555"
NOW = datetime(2026, 12, 2, 12, 0, tzinfo=UTC)
FULL_NUMBERS = ("XX0012345678901234567890", "XX0098765432109876543210", "XX0055555555555555554321")

API_CALLS: list[tuple[str, dict[str, Any]]] = [
    ("list_accounts", {}),
    ("get_balances", {"account": ACCOUNT_A}),
    ("list_transactions", {"account": ACCOUNT_A, "date_from": "2026-11-01", "date_to": "2026-11-30"}),
    ("find_expected_transfer", {"date_from": "2026-11-01", "date_to": "2026-11-30", "amount": "850.00"}),
]
STATEMENT_CALL = ("read_statement", {"path": "releve.pdf"})


def assert_no_secret(text: str) -> None:
    for marker in (TOKEN, KEY, SESSION_ID):
        assert marker not in text


def _stored() -> StoredSession:
    return StoredSession(
        session_id=SESSION_ID,
        valid_until=datetime(2027, 1, 1, tzinfo=UTC),
        aspsp_name="Banque Exemple",
        aspsp_country="XX",
        created=datetime(2026, 12, 1, 9, 0, tzinfo=UTC),
    )


def _hand_built_service(transport: Any) -> BankService:
    def factory() -> tuple[EnableBankingReader, StoredSession]:
        client = ReadOnlyClient(lambda: TOKEN, transport=transport)
        return EnableBankingReader(client, SESSION_ID), _stored()

    return BankService(factory, clock=lambda: NOW)


@pytest.fixture
def statements_dir(tmp_path: Path) -> Path:
    folder = tmp_path / "releves"
    folder.mkdir()
    simple_table_statement(folder / "releve.pdf")
    return folder


async def _run(service: BankService, statements_dir: Path, calls) -> tuple[list[Any], list[str]]:
    """Call the tools; return the structured outputs and the error texts."""
    outputs, errors = [], []
    async with Client(build_server(service, statements_dir), raise_exceptions=True) as client:
        for name, arguments in calls:
            result = await client.call_tool(name, arguments)
            if result.is_error:
                errors.append(result.content[0].text)
            else:
                outputs.append(result.structured_content)
    return outputs, errors


def _ours(errors: list[str]) -> list[str]:
    """The error texts without the prefix the SDK puts before ours (`Error executing tool x: `)."""
    return [error.split(": ", 1)[1] for error in errors]


def _everything(outputs, errors, caplog, capsys) -> str:
    captured = capsys.readouterr()
    parts = [json.dumps(outputs, ensure_ascii=False), *errors, caplog.text, captured.out, captured.err]
    return "\n".join(parts)


@pytest.mark.anyio
async def test_happy_path_of_the_five_tools(statements_dir, caplog, capsys) -> None:
    caplog.set_level(logging.DEBUG)
    api = FakeApi()
    service = _hand_built_service(api.transport())
    outputs, errors = await _run(service, statements_dir, [*API_CALLS, STATEMENT_CALL])
    assert errors == [] and len(outputs) == 5
    # The markers did travel: the token in every request, the session identifier in a path.
    assert all(r.headers["Authorization"] == f"Bearer {TOKEN}" for r in api.requests)
    assert any(SESSION_ID in r.url.path for r in api.requests)
    assert "GET /sessions/{id} -> 200" in caplog.text  # the log was captured
    assert_no_secret(_everything(outputs, errors, caplog, capsys))


@pytest.mark.anyio
async def test_api_answering_401_with_the_secrets_in_its_body(statements_dir, caplog, capsys) -> None:
    caplog.set_level(logging.DEBUG)
    api = FakeApi()
    api.fail_with = (
        401,
        {
            "message": f"Invalid token {TOKEN} for session {SESSION_ID}",
            "code": 401,
            "error": "UNAUTHORIZED",
            "detail": {"token": TOKEN, "session_id": SESSION_ID},
        },
    )
    outputs, errors = await _run(_hand_built_service(api.transport()), statements_dir, API_CALLS)
    assert outputs == [] and len(errors) == 4
    assert all(": aggregator_error: " in error for error in errors)
    assert_no_secret(_everything(outputs, errors, caplog, capsys))


@pytest.mark.anyio
async def test_unreadable_responses_carrying_a_marker(statements_dir, caplog, capsys) -> None:
    """Malformed responses carrying recognisable values; none of them comes out."""
    caplog.set_level(logging.DEBUG)
    marker = "VALEUR-TEMOIN-7731"
    api = FakeApi()
    api.accounts[ACCOUNT_A]["name"] = {"text": marker}
    api.balances[ACCOUNT_A][0]["balance_amount"]["amount"] = marker
    api.transactions[ACCOUNT_A][0]["booking_date"] = marker
    api.transactions[ACCOUNT_A][1]["remittance_information"] = marker
    outputs, errors = await _run(_hand_built_service(api.transport()), statements_dir, API_CALLS)
    assert len(outputs) == 2 and len(errors) == 2  # the two operations set aside, the rest read
    assert errors[0].endswith("could not be read (name: wrong_type).")
    assert errors[1].endswith("could not be read (balance_amount.amount: bad_format).")
    everything = _everything(outputs, errors, caplog, capsys)
    assert "set aside: booking_date bad_format" in everything
    assert "set aside: remittance_information wrong_type" in everything
    assert marker not in everything
    assert_no_secret(everything)


@pytest.mark.anyio
async def test_transport_failure(statements_dir, caplog, capsys) -> None:
    caplog.set_level(logging.DEBUG)

    def refuse(request: httpx2.Request) -> httpx2.Response:
        raise httpx2.ConnectError(f"cannot connect with {TOKEN} to {request.url}", request=request)

    outputs, errors = await _run(_hand_built_service(httpx2.MockTransport(refuse)), statements_dir, API_CALLS)
    assert outputs == [] and len(errors) == 4
    assert all(": network_error: " in error for error in errors)
    assert_no_secret(_everything(outputs, errors, caplog, capsys))


@pytest.mark.anyio
async def test_unreadable_key_file(tmp_path: Path, statements_dir, caplog, capsys) -> None:
    caplog.set_level(logging.DEBUG)
    key_file = tmp_path / "application-key.pem"
    key_file.write_text(f"-----BEGIN PRIVATE KEY-----\n{KEY}\n-----END PRIVATE KEY-----\n", encoding="utf-8")
    session_file = tmp_path / ".mcp-banque" / "session.json"
    session_file.parent.mkdir()
    stored = _stored()
    session_file.write_text(
        json.dumps(
            {
                "session_id": stored.session_id,
                "valid_until": stored.valid_until.isoformat(),
                "aspsp_name": stored.aspsp_name,
                "aspsp_country": stored.aspsp_country,
                "created": stored.created.isoformat(),
            }
        ),
        encoding="utf-8",
    )
    config = Config(
        application_id=APPLICATION_ID,
        private_key_path=key_file,
        redirect_url=None,
        statements_dir=statements_dir,
        session_file=session_file,
    )
    api = FakeApi()
    service = build_service(config, lambda: NOW, transport=api.transport())
    outputs, errors = await _run(service, statements_dir, [*API_CALLS, STATEMENT_CALL])
    assert len(outputs) == 1 and len(errors) == 4  # read_statement needs no key
    assert all(": config_incomplete: key file unreadable" in error for error in errors)
    # Without a profile, the sentence gives the path looked for.
    assert all(error.endswith(f"key file unreadable or not an RSA key: {key_file}") for error in errors)
    assert api.requests == []
    assert_no_secret(_everything(outputs, errors, caplog, capsys))


@pytest.mark.anyio
async def test_without_a_profile_the_paths_looked_for_are_given(tmp_path: Path, statements_dir) -> None:
    key_file = tmp_path / "absente.pem"
    session_file = tmp_path / ".mcp-banque" / "session.json"
    config = Config(
        application_id=APPLICATION_ID,
        private_key_path=key_file,
        redirect_url=None,
        statements_dir=statements_dir,
        session_file=session_file,
    )
    service = build_service(config, lambda: NOW, transport=FakeApi().transport())
    _, errors = await _run(service, statements_dir, API_CALLS[:1])
    assert _ours(errors) == [f"session_missing: no usable session file at {session_file}; {REOPEN_SESSION}"]
    session_file.parent.mkdir()
    session_file.write_text(json.dumps(_stored_json()), encoding="utf-8")
    service = build_service(config, lambda: NOW, transport=FakeApi().transport())
    _, errors = await _run(service, statements_dir, API_CALLS[:1])
    assert _ours(errors) == [f"config_incomplete: key file not found: {key_file}"]


# --- the same scenarios through a profile folder ------------------------------------------

KEY_NAME = "cle-temoin-4242.pem"  # a name of its own, searched for in every output


def _stored_json() -> dict[str, str]:
    stored = _stored()
    return {
        "session_id": stored.session_id,
        "valid_until": stored.valid_until.isoformat(),
        "aspsp_name": stored.aspsp_name,
        "aspsp_country": stored.aspsp_country,
        "created": stored.created.isoformat(),
    }


def _profile_folder(tmp_path: Path, statements_dir: Path, key: bytes | None, session: bool) -> Path:
    """A sandbox profile naming its key `KEY_NAME`; the key and the session file written or not."""
    folder = make_profile(
        tmp_path / "profil", private_key=KEY_NAME, statements={"directory": str(statements_dir)}
    )
    if key is not None:
        (folder / KEY_NAME).write_bytes(key)
    if session:
        (folder / "session.json").write_text(json.dumps(_stored_json()), encoding="utf-8")
    return folder


def _assert_no_profile_place(text: str, folder: Path) -> None:
    for marker in (str(folder), str(folder.resolve()), KEY_NAME):
        assert marker not in text


UNREADABLE_KEY = f"-----BEGIN PRIVATE KEY-----\n{KEY}\n-----END PRIVATE KEY-----\n".encode("ascii")


@pytest.mark.anyio
@pytest.mark.parametrize(
    "key, session, sentence",
    [
        (None, True, "config_incomplete: key file not found: private_key in profile.toml"),
        (
            UNREADABLE_KEY,
            True,
            "config_incomplete: key file unreadable or not an RSA key: private_key in profile.toml",
        ),
        (
            UNREADABLE_KEY,
            False,
            f"session_missing: no usable session file (session.json in the profile folder); {REOPEN_SESSION}",
        ),
    ],
    ids=["key-missing", "key-unreadable", "session-missing"],
)
async def test_under_a_profile_no_message_names_the_profile_folder_or_the_key_file(
    tmp_path: Path, statements_dir, caplog, capsys, key, session, sentence
) -> None:
    caplog.set_level(logging.DEBUG)
    folder = _profile_folder(tmp_path, statements_dir, key, session)
    config = load_profile(str(folder), code_location=tmp_path / "code")
    api = FakeApi()
    service = build_service(config, lambda: NOW, transport=api.transport())
    outputs, errors = await _run(service, config.statements_dir, [*API_CALLS, STATEMENT_CALL])
    assert len(outputs) == 1 and _ours(errors) == [sentence] * 4  # read_statement needs neither
    assert api.requests == []
    everything = _everything(outputs, errors, caplog, capsys)
    _assert_no_profile_place(everything, folder)
    assert_no_secret(everything)


def _profile_config(tmp_path: Path, key: bytes, statements_dir: Path) -> Config:
    """A sandbox profile holding the key and the session file, its statements folder designated."""
    folder = make_profile(tmp_path / "profil", statements={"directory": str(statements_dir)})
    (folder / "application.pem").write_bytes(key)
    stored = _stored()
    (folder / "session.json").write_text(
        json.dumps(
            {
                "session_id": stored.session_id,
                "valid_until": stored.valid_until.isoformat(),
                "aspsp_name": stored.aspsp_name,
                "aspsp_country": stored.aspsp_country,
                "created": stored.created.isoformat(),
            }
        ),
        encoding="utf-8",
    )
    config = load_profile(str(folder), code_location=tmp_path / "code")
    assert config.from_profile and config.statements_dir == statements_dir
    return config


@pytest.mark.anyio
async def test_happy_path_of_the_five_tools_through_a_profile(
    tmp_path: Path, statements_dir, rsa_key_file: Path, caplog, capsys
) -> None:
    caplog.set_level(logging.DEBUG)
    key = rsa_key_file.read_bytes()
    config = _profile_config(tmp_path, key, statements_dir)
    api = FakeApi()
    service = build_service(config, lambda: NOW, transport=api.transport())
    outputs, errors = await _run(service, config.statements_dir, [*API_CALLS, STATEMENT_CALL])
    assert errors == [] and len(outputs) == 5
    # The secrets did travel: a signed token in every request, the session identifier in a path.
    tokens = {r.headers["Authorization"].removeprefix("Bearer ") for r in api.requests}
    assert tokens and all(len(token) > 100 for token in tokens)
    assert any(SESSION_ID in r.url.path for r in api.requests)
    everything = _everything(outputs, errors, caplog, capsys)
    assert "GET /sessions/{id} -> 200" in everything  # the log was captured
    assert_no_secret(everything)
    for token in tokens:
        assert token not in everything
    for place in (str(config.session_file.parent), config.private_key_path.name):
        assert place not in everything  # neither the profile folder nor the key file's name
    key_lines = [line for line in key.decode("ascii").splitlines() if not line.startswith("-----")]
    assert key_lines
    for line in key_lines:
        assert line not in everything


@pytest.mark.anyio
async def test_unreadable_key_file_through_a_profile(tmp_path: Path, statements_dir, caplog, capsys) -> None:
    caplog.set_level(logging.DEBUG)
    key = f"-----BEGIN PRIVATE KEY-----\n{KEY}\n-----END PRIVATE KEY-----\n".encode("ascii")
    config = _profile_config(tmp_path, key, statements_dir)
    api = FakeApi()
    service = build_service(config, lambda: NOW, transport=api.transport())
    outputs, errors = await _run(service, config.statements_dir, [*API_CALLS, STATEMENT_CALL])
    assert len(outputs) == 1 and len(errors) == 4  # read_statement needs no key
    assert all(": config_incomplete: key file unreadable" in error for error in errors)
    assert api.requests == []
    everything = _everything(outputs, errors, caplog, capsys)
    for place in (str(config.session_file.parent), config.private_key_path.name):
        assert place not in everything
    assert_no_secret(everything)


@pytest.mark.anyio
async def test_no_full_account_number_in_structured_fields(statements_dir) -> None:
    api = FakeApi()
    outputs, errors = await _run(_hand_built_service(api.transport()), statements_dir, API_CALLS)
    assert errors == []
    text = json.dumps(outputs)
    for number in FULL_NUMBERS:
        assert number not in text
    assert re.search(r"XX[0-9]{2}[0-9]{8,}", text) is None
    # The numbers are there, masked to their last four characters.
    assert "****7890" in text and "****4321" in text
