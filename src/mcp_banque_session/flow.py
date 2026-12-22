"""The steps of `open`: ask an authorisation, read the pasted return address, open the session.

No message carries the session identifier, the authorisation code, the state value or the
pasted text.
"""

import hmac
import json
import os
import re
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlsplit

from mcp_banque.config import StoredSession
from mcp_banque.errors import BankError
from mcp_banque_session.client import SessionClient

_UUID = re.compile(r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}")
_ERROR_CODE = re.compile(r"[a-z_]{3,40}")
_UNEXPECTED = "The aggregator returned an unexpected response."

ADDRESS_CLEAR = "Address check: the session identifier does not appear in the authorisation address."
ADDRESS_CLEAR_AUTHORIZATION = (
    " The identifier it carries is the authorisation identifier, a different value."
)
ADDRESS_EXPOSED = (
    "WARNING - address check: the session identifier appears in the authorisation address "
    "shown above. Stop here and report this verdict; do not open a production session."
)


@dataclass(frozen=True)
class Authorization:
    """What `POST /auth` answered: the address to open, and the authorisation identifier if well formed."""

    url: str
    authorization_id: str | None


def start_authorization(
    client: SessionClient,
    *,
    aspsp_name: str,
    aspsp_country: str,
    redirect_url: str,
    valid_until: datetime,
    state: str,
    psu_type: str,
) -> Authorization:
    """`POST /auth`; return the address the owner opens in a browser, with the authorisation identifier."""
    answer = client.post(
        "/auth",
        {
            "access": {"valid_until": valid_until.isoformat()},
            "aspsp": {"name": aspsp_name, "country": aspsp_country},
            "state": state,
            "redirect_url": redirect_url,
            "psu_type": psu_type,
        },
    )
    url = answer.get("url")
    if not isinstance(url, str) or urlsplit(url).scheme != "https" or not urlsplit(url).netloc:
        raise BankError("aggregator_error", _UNEXPECTED)
    authorization_id = answer.get("authorization_id")
    if not isinstance(authorization_id, str) or not _UUID.fullmatch(authorization_id):
        authorization_id = None
    return Authorization(url, authorization_id)


def _normalised(text: str) -> str:
    return unquote(text).casefold().replace("-", "")


def address_exposes(address: str, identifier: str) -> bool:
    """True when the identifier appears in the address, however it is written (case, dashes, %-encoding)."""
    return _normalised(identifier) in _normalised(address)


def address_verdict(authorization: Authorization, session_id: str) -> tuple[bool, str]:
    """The sentence to print, and whether the session identifier is exposed. Never carries a value."""
    if address_exposes(authorization.url, session_id):
        return True, ADDRESS_EXPOSED
    sentence = ADDRESS_CLEAR
    if authorization.authorization_id is not None and address_exposes(
        authorization.url, authorization.authorization_id
    ):
        sentence += ADDRESS_CLEAR_AUTHORIZATION
    return False, sentence


def parse_redirect(pasted: str, expected_state: str, *, sandbox: bool) -> str:
    """Check the state carried by the pasted return address, then return the code.

    The hint on the mock banks' test data is given on the sandbox only.
    """
    try:
        parts = urlsplit(pasted.strip())
    except ValueError:
        parts = None
    if parts is None or parts.scheme not in ("http", "https") or not parts.netloc:
        raise BankError("invalid_request", "The pasted text is not the address the browser was sent back to.")
    query = parse_qs(parts.query, keep_blank_values=True)
    states = query.get("state", [])
    if len(states) != 1 or not hmac.compare_digest(states[0].encode(), expected_state.encode()):
        raise BankError(
            "invalid_request",
            "The state value of the pasted address does not match the one sent; no session was opened.",
        )
    if "error" in query:
        errors = query["error"]
        if errors == ["access_denied"]:
            raise BankError("invalid_request", "The authorisation was refused; no session was opened.")
        # Anything else is not the owner's refusal. The aggregator's code is passed on only when
        # it is code-shaped; its description never is.
        named = f" (error: {errors[0]})" if len(errors) == 1 and _ERROR_CODE.fullmatch(errors[0]) else ""
        hint = (
            " On the sandbox, a mock bank without test data can answer this way: "
            "check its data in the aggregator's control panel."
            if sandbox
            else ""
        )
        raise BankError(
            "invalid_request", f"The authorisation did not complete{named}; no session was opened.{hint}"
        )
    codes = query.get("code", [])
    if len(codes) != 1 or not codes[0]:
        raise BankError("invalid_request", "The pasted address carries no authorisation code.")
    return codes[0]


def complete_authorization(
    client: SessionClient,
    code: str,
    *,
    aspsp_name: str,
    aspsp_country: str,
    now: datetime,
    requested_valid_until: datetime,
) -> tuple[StoredSession, int]:
    """`POST /sessions`; return the session to store and the number of accounts."""
    answer = client.post("/sessions", {"code": code})
    session_id = answer.get("session_id")
    accounts = answer.get("accounts")
    if not isinstance(session_id, str) or not _UUID.fullmatch(session_id) or not isinstance(accounts, list):
        raise BankError("aggregator_error", _UNEXPECTED)
    access = answer.get("access")
    valid_until = _aware(access.get("valid_until") if isinstance(access, dict) else None)
    stored = StoredSession(
        session_id=session_id,
        valid_until=valid_until or requested_valid_until,
        aspsp_name=aspsp_name,
        aspsp_country=aspsp_country,
        created=now,
    )
    return stored, len(accounts)


def write_session_file(path: Path, stored: StoredSession) -> None:
    """Write the file read by `read_session_file`: UTF-8 JSON, private to its owner outside Windows."""
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(
        {
            "session_id": stored.session_id,
            "valid_until": stored.valid_until.isoformat(),
            "aspsp_name": stored.aspsp_name,
            "aspsp_country": stored.aspsp_country,
            "created": stored.created.isoformat(),
        },
        indent=2,
    )
    if os.name == "nt":
        path.write_text(text + "\n", encoding="utf-8")
        return
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as file:
        file.write(text + "\n")
    os.chmod(path, 0o600)


def _aware(value: object) -> datetime | None:
    """A date-time with an offset, or None."""
    if not isinstance(value, str):
        return None
    try:
        moment = datetime.fromisoformat(value)
    except ValueError:
        return None
    return moment if moment.tzinfo is not None else None
