"""Configuration passed to the modules: the .env of the working directory, the session file."""

import json
import re
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from dotenv import dotenv_values

from mcp_banque.errors import BankError

_APPLICATION_ID = "ENABLEBANKING_APPLICATION_ID"
_PRIVATE_KEY_PATH = "ENABLEBANKING_PRIVATE_KEY_PATH"
_REDIRECT_URL = "ENABLEBANKING_REDIRECT_URL"
_STATEMENTS_DIR = "MCP_BANQUE_STATEMENTS_DIR"
_DASHED_UUID = re.compile(r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}")

_VARIABLE_OF_FIELD = {
    "application_id": _APPLICATION_ID,
    "private_key_path": _PRIVATE_KEY_PATH,
    "redirect_url": _REDIRECT_URL,
    "statements_dir": _STATEMENTS_DIR,
}
# With a profile, the refusal names the key of profile.toml instead of the variable.
_PROFILE_KEY_OF_FIELD = {
    "application_id": "application_id in profile.toml",
    "private_key_path": "private_key in profile.toml",
    "redirect_url": "redirect_url in profile.toml",
    "statements_dir": "[statements] directory in profile.toml",
}
# The one advice after a missing or ended session, shared by the config, the client and the
# service; it holds with or without a profile.
REOPEN_SESSION = (
    "the owner must run the session command again: uv run python -m mcp_banque_session open "
    "(with the same --profile as this server, if it has one)"
)


@dataclass(frozen=True)
class Config:
    application_id: str | None
    private_key_path: Path | None
    redirect_url: str | None
    statements_dir: Path | None
    session_file: Path
    # Set by profile.load_profile only, which validates the environment; load_config keeps
    # the defaults. Ask profile.is_production(config), never compare the value here.
    environment: str = "sandbox"
    from_profile: bool = False
    statements_synchronised: bool = False


@dataclass(frozen=True)
class StoredSession:
    session_id: str
    valid_until: datetime
    aspsp_name: str
    aspsp_country: str
    created: datetime


def _env_file(path: Path) -> dict[str, str | None]:
    """The .env's values. PowerShell and Notepad may write another encoding: a refusal, not a crash."""
    try:
        return dotenv_values(path, interpolate=False, encoding="utf-8-sig")
    except (OSError, UnicodeDecodeError):
        pass
    raise BankError("config_incomplete", "the .env of the working directory is unreadable: save it as UTF-8")


def load_config(cwd: Path, environ: Mapping[str, str]) -> Config:
    """Read the variables from `environ`, falling back on the .env of `cwd`.

    Neither os.environ nor anything else global is read or modified.
    """
    file_values = _env_file(cwd / ".env")

    def value(name: str) -> str | None:
        return environ.get(name) or file_values.get(name) or None

    def path(name: str) -> Path | None:
        raw = value(name)
        return None if raw is None else cwd / raw

    return Config(
        application_id=value(_APPLICATION_ID),
        private_key_path=path(_PRIVATE_KEY_PATH),
        redirect_url=value(_REDIRECT_URL),
        statements_dir=path(_STATEMENTS_DIR),
        session_file=cwd / ".mcp-banque" / "session.json",
    )


def require(config: Config, field: str) -> Any:
    """Return the field, or raise config_incomplete naming the variable or profile key (never a value)."""
    variable = (_PROFILE_KEY_OF_FIELD if config.from_profile else _VARIABLE_OF_FIELD)[field]
    value = getattr(config, field)
    if value is None:
        raise BankError("config_incomplete", f"{variable} is not set")
    if field == "application_id":
        try:
            if str(uuid.UUID(value)) != value.lower():
                raise ValueError(value)
        except ValueError:
            raise BankError("config_incomplete", f"{variable} must be a UUID") from None
        return value.lower()  # it becomes the token's `kid` as written here
    return value


def key_label(config: Config) -> str | None:
    """How a message names the key file: its profile key under a profile; None (its path) otherwise.

    Under a profile no message carries the profile folder's path nor a value read in profile.toml.
    """
    return _PROFILE_KEY_OF_FIELD["private_key_path"] if config.from_profile else None


def read_session_file(config: Config) -> StoredSession:
    """Read the session file written by the session command.

    Without a profile the refusal gives the path looked for; under one, the file's place only.
    """
    try:
        data = json.loads(config.session_file.read_text(encoding="utf-8"))
        return StoredSession(
            session_id=_session_id(data["session_id"]),
            valid_until=_aware(data["valid_until"]),
            aspsp_name=_text(data["aspsp_name"]),
            aspsp_country=_text(data["aspsp_country"]),
            created=_aware(data["created"]),
        )
    except (OSError, ValueError, KeyError, TypeError):
        where = "(session.json in the profile folder)" if config.from_profile else f"at {config.session_file}"
        raise BankError("session_missing", f"no usable session file {where}; {REOPEN_SESSION}") from None


def _text(value: object) -> str:
    if not isinstance(value, str):
        raise TypeError("expected a string")
    return value


def _session_id(value: object) -> str:
    text = _text(value)
    if not _DASHED_UUID.fullmatch(text):
        raise ValueError("not a dashed UUID")
    return text


def _aware(value: object) -> datetime:
    moment = datetime.fromisoformat(_text(value))
    if moment.tzinfo is None:
        raise ValueError("date without timezone")
    return moment
