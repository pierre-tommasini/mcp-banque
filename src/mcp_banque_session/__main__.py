"""The session command, run by the owner alone: `python -m mcp_banque_session`.

Options: `[--profile FOLDER]`, before the sub-command. Sub-commands:
`open --bank NAME --country XX [--days 30] [--psu-type personal|business]`, `status`,
`banks --country XX`. Without a profile, the .env of the working directory and the sandbox
only; with one, the profile folder alone, its session file and the environment it declares.
It listens on no port: the owner pastes the address the browser was sent back to.
Nothing it prints or logs carries the session identifier, the code, the state or the token.
"""

import argparse
import io
import os
import re
import secrets
import sys
from collections.abc import Callable, Sequence
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from mcp_banque.config import Config, key_label, read_session_file, require
from mcp_banque.enablebanking.client import PathNotAllowed
from mcp_banque.enablebanking.token import TokenSource
from mcp_banque.errors import BankError
from mcp_banque.profile import check_application, is_production, resolve_config
from mcp_banque_session.client import SessionClient
from mcp_banque_session.flow import (
    address_verdict,
    complete_authorization,
    parse_redirect,
    start_authorization,
    write_session_file,
)

DEFAULT_DAYS = 30
_COUNTRY = re.compile(r"[A-Z]{2}")
_STATUS = re.compile(r"[A-Z_]{1,40}")

NO_ACCOUNT = "No account came back: no session was opened and the session file was left as it was."
LINKED_ONLY = " In production with linked accounts, only linked accounts are served."


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m mcp_banque_session",
        description="Open, check and prepare the aggregator session read by the server (owner only).",
        allow_abbrev=False,
    )
    parser.add_argument(
        "--profile",
        metavar="FOLDER",
        help="absolute path of a profile folder; without it, the .env of the working directory",
    )
    commands = parser.add_subparsers(dest="command", required=True)
    opening = commands.add_parser("open", help="open a session on a bank", allow_abbrev=False)
    opening.add_argument("--bank", required=True, help="exact bank name, as listed by `banks`")
    opening.add_argument("--country", required=True, help="two-letter country code")
    opening.add_argument("--days", type=int, default=DEFAULT_DAYS, help="requested validity (default 30)")
    opening.add_argument(
        "--psu-type",
        choices=("personal", "business"),
        default="personal",
        help="the space of the bank to authorise (default personal)",
    )
    commands.add_parser(
        "status", help="show the status and end date of the stored session", allow_abbrev=False
    )
    listing = commands.add_parser("banks", help="list the banks of a country", allow_abbrev=False)
    listing.add_argument("--country", required=True, help="two-letter country code")
    return parser


def main(
    argv: Sequence[str] | None = None,
    *,
    ask: Callable[[str], str] = input,
    transport: Any | None = None,
    clock: Callable[[], datetime] | None = None,
    code_location: Path | None = None,
) -> int:
    """Run one sub-command; 0 on success, 1 on an error, 2 when the address check fails.

    `code_location` is for the tests alone (None: the package's own place); no option or
    variable sets it.
    """
    arguments = _parser().parse_args(argv)
    now = clock or (lambda: datetime.now().astimezone())
    for stream in (sys.stdout, sys.stderr):
        # Piped on Windows, Python writes cp1252: a bank name it lacks must not stop the command.
        if isinstance(stream, io.TextIOWrapper):
            stream.reconfigure(errors="backslashreplace")
    try:
        if code_location is None:
            config = resolve_config(arguments.profile, Path.cwd(), os.environ)
        else:
            config = resolve_config(arguments.profile, Path.cwd(), os.environ, code_location=code_location)
        if arguments.command == "open":
            return _open(arguments, config, ask, transport, now)
        if arguments.command == "status":
            return _status(config, transport, now)
        return _banks(arguments, config, transport, now)
    except BankError as error:
        print(f"{error.code}: {error.message}", file=sys.stderr)
    except PathNotAllowed:
        print("internal_error: the command refused a request off its list.", file=sys.stderr)
    except Exception as error:
        # The class only: an exception's text may quote a path, an identifier or a response.
        print(f"internal_error: unexpected failure ({type(error).__name__})", file=sys.stderr)
    return 1


def _client(config: Config, transport: Any | None, now: Callable[[], datetime]) -> SessionClient:
    application_id = require(config, "application_id")
    key_path = require(config, "private_key_path")
    token = TokenSource(application_id, key_path, now, label=key_label(config))
    return SessionClient(token, transport=transport)


def _require_environment(client: SessionClient, config: Config) -> None:
    """`GET /application`, before any other request of every sub-command; nothing lifts it.

    The server's guard, by the same function: without a profile the sandbox only; with one,
    the environment the profile declares. The application must be active.
    """
    application = client.get("/application")
    environment = application.get("environment")
    check_application(
        environment if isinstance(environment, str) else "",
        application.get("active") is True,
        expected=config.environment,
        from_profile=config.from_profile,
    )


def _country(raw: str) -> str:
    country = raw.strip().upper()
    if not _COUNTRY.fullmatch(country):
        raise BankError("invalid_request", "--country must be a two-letter country code.")
    return country


def _banks_of(client: SessionClient, country: str) -> list[dict[str, Any]]:
    answer = client.get("/aspsps", params={"country": country})
    banks = answer.get("aspsps")
    if not isinstance(banks, list):
        raise BankError("aggregator_error", "The aggregator returned an unexpected response.")
    return [bank for bank in banks if isinstance(bank, dict) and isinstance(bank.get("name"), str)]


def _open(arguments, config: Config, ask, transport, now) -> int:
    if arguments.days <= 0:
        raise BankError("invalid_request", "--days must be a positive integer.")
    country = _country(arguments.country)
    client = _client(config, transport, now)
    redirect_url = require(config, "redirect_url")
    _require_environment(client, config)

    found = [bank for bank in _banks_of(client, country) if bank["name"] == arguments.bank]
    if not found:
        raise BankError(
            "invalid_request",
            f"No bank of that exact name for {country}; run `banks --country {country}` to list them.",
        )
    if len(found) > 1:
        # The country is the owner's argument, never a value of the response.
        raise BankError(
            "invalid_request",
            f"Several banks carry that exact name for {country}; the command will not choose one.",
        )

    started = now()
    valid_until = (started + timedelta(days=arguments.days)).replace(microsecond=0)
    maximum = found[0].get("maximum_consent_validity")
    if isinstance(maximum, int) and not isinstance(maximum, bool) and maximum > 0:
        valid_until = min(valid_until, (started + timedelta(seconds=maximum)).replace(microsecond=0))

    state = secrets.token_urlsafe(24)
    authorization = start_authorization(
        client,
        aspsp_name=arguments.bank,
        aspsp_country=country,
        redirect_url=redirect_url,
        valid_until=valid_until,
        state=state,
        psu_type=arguments.psu_type,
    )
    print("Open this address in a browser and authorise the access:")
    print(authorization.url)
    try:
        pasted = ask("Paste the address the browser was sent back to: ")
    except (KeyboardInterrupt, EOFError):
        print("\nInterrupted: no session was opened.", file=sys.stderr)
        return 1
    code = parse_redirect(pasted, state, sandbox=not is_production(config))
    stored, count = complete_authorization(
        client,
        code,
        aspsp_name=arguments.bank,
        aspsp_country=country,
        now=started,
        requested_valid_until=valid_until,
    )
    # The address check runs after every code exchange, whatever the account count.
    exposed, verdict = address_verdict(authorization, stored.session_id)
    if count == 0:
        # No session file is written: one already there is left untouched.
        print(verdict)
        sentence = NO_ACCOUNT + (LINKED_ONLY if is_production(config) else "")
        print(f"invalid_request: {sentence}", file=sys.stderr)
        return 2 if exposed else 1
    write_session_file(config.session_file, stored)
    print(f"Session opened: {count} account(s), valid until {stored.valid_until.date().isoformat()}.")
    print(verdict)
    return 2 if exposed else 0


def _status(config: Config, transport, now) -> int:
    stored = read_session_file(config)
    client = _client(config, transport, now)
    _require_environment(client, config)
    answer = client.get(f"/sessions/{stored.session_id}")
    status = answer.get("status")
    if not isinstance(status, str) or not _STATUS.fullmatch(status):
        status = "unknown"
    access = answer.get("access")
    raw_end = access.get("valid_until") if isinstance(access, dict) else None
    try:
        end = datetime.fromisoformat(raw_end).date() if isinstance(raw_end, str) else None
    except ValueError:
        end = None
    print(f"Status: {status}")
    print(f"Valid until: {(end or stored.valid_until.date()).isoformat()}")
    return 0


def _banks(arguments, config: Config, transport, now) -> int:
    country = _country(arguments.country)
    client = _client(config, transport, now)
    _require_environment(client, config)
    for bank in _banks_of(client, country):
        print(bank["name"])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
