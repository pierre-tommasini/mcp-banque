import json
import os
from dataclasses import replace
from datetime import datetime

import pytest

from mcp_banque.config import (
    REOPEN_SESSION,
    StoredSession,
    key_label,
    load_config,
    read_session_file,
    require,
)
from mcp_banque.errors import BankError

APP_ID = "00000000-0000-4000-8000-000000000000"
OTHER_ID = "11111111-1111-4111-8111-111111111111"


def test_env_file_is_read_from_cwd(tmp_path):
    (tmp_path / ".env").write_text(
        f"ENABLEBANKING_APPLICATION_ID={APP_ID}\n"
        "ENABLEBANKING_REDIRECT_URL=https://example.invalid/back\n"
    )
    config = load_config(tmp_path, {})
    assert config.application_id == APP_ID
    assert config.redirect_url == "https://example.invalid/back"


def test_process_environment_wins_over_env_file(tmp_path):
    (tmp_path / ".env").write_text(f"ENABLEBANKING_APPLICATION_ID={APP_ID}\n")
    config = load_config(tmp_path, {"ENABLEBANKING_APPLICATION_ID": OTHER_ID})
    assert config.application_id == OTHER_ID


def test_empty_value_counts_as_absent(tmp_path):
    (tmp_path / ".env").write_text(f"ENABLEBANKING_APPLICATION_ID={APP_ID}\n")
    config = load_config(tmp_path, {"ENABLEBANKING_APPLICATION_ID": ""})
    assert config.application_id == APP_ID
    assert load_config(tmp_path, {"ENABLEBANKING_REDIRECT_URL": ""}).redirect_url is None


def test_relative_paths_resolve_from_cwd(tmp_path):
    config = load_config(
        tmp_path,
        {
            "ENABLEBANKING_PRIVATE_KEY_PATH": "secrets/k.pem",
            "MCP_BANQUE_STATEMENTS_DIR": "statements",
        },
    )
    assert config.private_key_path == tmp_path / "secrets" / "k.pem"
    assert config.statements_dir == tmp_path / "statements"
    assert config.session_file == tmp_path / ".mcp-banque" / "session.json"


def test_absolute_path_stays_absolute(tmp_path):
    elsewhere = tmp_path / "elsewhere" / "k.pem"
    work = tmp_path / "work"
    config = load_config(work, {"ENABLEBANKING_PRIVATE_KEY_PATH": str(elsewhere)})
    assert config.private_key_path == elsewhere


def test_missing_variables_do_not_raise_at_load(tmp_path):
    config = load_config(tmp_path, {})
    assert config.application_id is None
    assert config.private_key_path is None
    assert config.redirect_url is None
    assert config.statements_dir is None


@pytest.mark.parametrize(
    ("field", "variable"),
    [
        ("application_id", "ENABLEBANKING_APPLICATION_ID"),
        ("private_key_path", "ENABLEBANKING_PRIVATE_KEY_PATH"),
        ("redirect_url", "ENABLEBANKING_REDIRECT_URL"),
        ("statements_dir", "MCP_BANQUE_STATEMENTS_DIR"),
    ],
)
def test_require_names_the_variable_not_a_value(tmp_path, field, variable):
    with pytest.raises(BankError) as error:
        require(load_config(tmp_path, {}), field)
    assert error.value.code == "config_incomplete"
    assert variable in error.value.message


def test_require_returns_the_value(tmp_path):
    config = load_config(tmp_path, {"ENABLEBANKING_APPLICATION_ID": APP_ID})
    assert require(config, "application_id") == APP_ID


def test_application_id_must_be_a_uuid(tmp_path):
    config = load_config(tmp_path, {"ENABLEBANKING_APPLICATION_ID": "abc"})
    with pytest.raises(BankError) as error:
        require(config, "application_id")
    assert error.value.code == "config_incomplete"
    assert "ENABLEBANKING_APPLICATION_ID" in error.value.message
    assert "UUID" in error.value.message
    assert "abc" not in error.value.message


def test_load_config_never_touches_os_environ(tmp_path, monkeypatch):
    monkeypatch.delenv("ENABLEBANKING_APPLICATION_ID", raising=False)
    (tmp_path / ".env").write_text(f"ENABLEBANKING_APPLICATION_ID={APP_ID}\n")
    before = dict(os.environ)
    load_config(tmp_path, {"MCP_BANQUE_STATEMENTS_DIR": "x"})
    assert dict(os.environ) == before
    assert "ENABLEBANKING_APPLICATION_ID" not in os.environ


def _write_session(config, content):
    config.session_file.parent.mkdir(parents=True, exist_ok=True)
    config.session_file.write_text(content)


def test_session_file_is_read(tmp_path):
    config = load_config(tmp_path, {})
    _write_session(
        config,
        json.dumps(
            {
                "session_id": OTHER_ID,
                "valid_until": "2027-01-01T10:00:00+00:00",
                "aspsp_name": "Banque Exemple",
                "aspsp_country": "XX",
                "created": "2026-12-02T09:30:00+00:00",
            }
        ),
    )
    session = read_session_file(config)
    assert isinstance(session, StoredSession)
    assert session.session_id == OTHER_ID
    assert session.valid_until == datetime.fromisoformat("2027-01-01T10:00:00+00:00")
    assert session.aspsp_name == "Banque Exemple"
    assert session.aspsp_country == "XX"
    assert session.created == datetime.fromisoformat("2026-12-02T09:30:00+00:00")


def test_session_file_missing_gives_session_missing_with_path(tmp_path):
    config = load_config(tmp_path, {})
    with pytest.raises(BankError) as error:
        read_session_file(config)
    assert error.value.code == "session_missing"
    assert error.value.message == f"no usable session file at {config.session_file}; {REOPEN_SESSION}"


def test_under_a_profile_the_session_file_is_named_without_its_path(tmp_path):
    config = replace(load_config(tmp_path, {}), from_profile=True)
    with pytest.raises(BankError) as error:
        read_session_file(config)
    assert (error.value.code, error.value.message) == (
        "session_missing",
        f"no usable session file (session.json in the profile folder); {REOPEN_SESSION}",
    )
    assert str(tmp_path) not in error.value.message


def test_the_reopen_advice_is_one_sentence_for_both_modes():
    assert REOPEN_SESSION == (
        "the owner must run the session command again: uv run python -m mcp_banque_session open "
        "(with the same --profile as this server, if it has one)"
    )


def test_the_key_is_named_by_its_profile_key_under_a_profile_only(tmp_path):
    config = load_config(tmp_path, {})
    assert key_label(config) is None  # the token source then gives the path looked for
    assert key_label(replace(config, from_profile=True)) == "private_key in profile.toml"


GOOD = {
    "session_id": OTHER_ID,
    "valid_until": "2027-01-01T10:00:00+00:00",
    "aspsp_name": "Banque Exemple",
    "aspsp_country": "XX",
    "created": "2026-12-02T09:30:00+00:00",
}


@pytest.mark.parametrize(
    "content",
    [
        "{not json",
        "[1, 2]",
        json.dumps({k: v for k, v in GOOD.items() if k != "aspsp_name"}),
        json.dumps({**GOOD, "valid_until": "not-a-date"}),
        json.dumps({**GOOD, "created": 12}),
    ],
)
def test_session_file_unreadable_gives_session_missing(tmp_path, content):
    config = load_config(tmp_path, {})
    _write_session(config, content)
    with pytest.raises(BankError) as error:
        read_session_file(config)
    assert error.value.code == "session_missing"
    assert str(config.session_file) in error.value.message
    assert content not in error.value.message


def test_env_file_values_are_not_interpolated(tmp_path, monkeypatch):
    monkeypatch.setenv("SOMETHING", "from-process")
    (tmp_path / ".env").write_text("ENABLEBANKING_REDIRECT_URL=https://example.invalid/${SOMETHING}\n")
    config = load_config(tmp_path, {})
    assert config.redirect_url == "https://example.invalid/${SOMETHING}"


def test_application_id_must_be_in_canonical_form(tmp_path):
    for form in (APP_ID.replace("-", ""), "{" + APP_ID + "}", "urn:uuid:" + APP_ID):
        config = load_config(tmp_path, {"ENABLEBANKING_APPLICATION_ID": form})
        with pytest.raises(BankError) as error:
            require(config, "application_id")
        assert error.value.code == "config_incomplete"
        assert "ENABLEBANKING_APPLICATION_ID" in error.value.message
        assert form not in error.value.message


def test_application_id_in_upper_case_is_returned_in_lower_case(tmp_path):
    upper = "ABCDEF01-2345-4678-89AB-CDEF01234567"
    config = load_config(tmp_path, {"ENABLEBANKING_APPLICATION_ID": upper})
    assert require(config, "application_id") == upper.lower()


@pytest.mark.parametrize(
    "session_id",
    ["", "not-a-session", OTHER_ID.replace("-", ""), OTHER_ID + "/../x", "{" + OTHER_ID + "}"],
)
def test_session_id_that_is_not_a_dashed_uuid_gives_session_missing(tmp_path, session_id):
    config = load_config(tmp_path, {})
    _write_session(config, json.dumps({**GOOD, "session_id": session_id}))
    with pytest.raises(BankError) as error:
        read_session_file(config)
    assert error.value.code == "session_missing"
    assert error.value.message == f"no usable session file at {config.session_file}; {REOPEN_SESSION}"


@pytest.mark.parametrize("field", ["valid_until", "created"])
def test_session_file_naive_date_gives_session_missing(tmp_path, field):
    config = load_config(tmp_path, {})
    _write_session(config, json.dumps({**GOOD, field: "2027-01-01T10:00:00"}))
    with pytest.raises(BankError) as error:
        read_session_file(config)
    assert error.value.code == "session_missing"
    assert str(config.session_file) in error.value.message


# --- one road only to production --------------------------------------------------------


@pytest.mark.parametrize(
    "name", ["MCP_BANQUE_ENVIRONMENT", "ENABLEBANKING_ENVIRONMENT", "MCP_BANQUE_PROFILE", "ENVIRONMENT"]
)
def test_no_variable_and_no_env_key_changes_the_expected_environment(tmp_path, name):
    (tmp_path / ".env").write_text(f"{name}=production\n", encoding="utf-8")
    assert load_config(tmp_path, {name: "production"}).environment == "sandbox"


@pytest.mark.parametrize("encoding", ["utf-16", "cp1252"])
def test_an_env_file_that_is_not_utf8_is_a_stable_refusal(tmp_path, encoding):
    (tmp_path / ".env").write_bytes("# clé\nENABLEBANKING_REDIRECT_URL=x\n".encode(encoding))
    with pytest.raises(BankError) as error:
        load_config(tmp_path, {})
    assert error.value.code == "config_incomplete" and "UTF-8" in error.value.message
    assert str(tmp_path) not in error.value.message


def test_an_env_file_with_a_byte_order_mark_is_read(tmp_path):
    (tmp_path / ".env").write_bytes(f"ENABLEBANKING_APPLICATION_ID={APP_ID}\n".encode("utf-8-sig"))
    assert load_config(tmp_path, {}).application_id == APP_ID
