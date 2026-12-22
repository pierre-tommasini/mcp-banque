"""The only module of the server that talks to the network.

It emits `GET` requests and nothing else, to a fixed host, on a closed list of paths.
A path is sent only if it matches one of the allowed patterns exactly: there is no
list of forbidden paths, anything that is not on the list is refused before any request.
"""

import logging
import re
from collections.abc import Callable, Mapping
from typing import Any

import httpx2

from mcp_banque.config import REOPEN_SESSION
from mcp_banque.errors import BankError

BASE_URL = "https://api.enablebanking.com"
_SCHEME = "https"
_HOST = "api.enablebanking.com"

_UUID = r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}"
_ALLOWED = tuple(
    re.compile(pattern)
    for pattern in (
        r"/application",
        rf"/sessions/{_UUID}",
        rf"/accounts/{_UUID}/details",
        rf"/accounts/{_UUID}/balances",
        rf"/accounts/{_UUID}/transactions",
    )
)
_UUID_ANYWHERE = re.compile(_UUID)
_API_CODE = re.compile(r"[A-Z_]{3,40}")

logger = logging.getLogger("mcp_banque")
# The HTTP library logs every request with its full URL, which carries session and account
# identifiers and the query; its transport layer traces full headers at DEBUG. Only the
# line written below may reach the log.
logging.getLogger("httpx2").setLevel(logging.WARNING)
logging.getLogger("httpcore2").setLevel(logging.WARNING)

_SESSION_ENDED = (
    f"The bank session is missing, expired, closed or revoked; {REOPEN_SESSION}. "
    "The server never opens a session itself."
)
# Shared with the service, which raises it for an account off the session's list.
UNKNOWN_ACCOUNT = (
    "The account is unknown in the current session; account identifiers change with each session: "
    "call list_accounts again."
)
_RATE_LIMITED = (
    "rate_limited",
    "The bank's request quota is exhausted (banks often allow only a few unattended reads a day); "
    "try again later. The request was not retried.",
)
_BY_API_CODE = {
    "EXPIRED_SESSION": ("session_expired", _SESSION_ENDED),
    "CLOSED_SESSION": ("session_expired", _SESSION_ENDED),
    "REVOKED_SESSION": ("session_expired", _SESSION_ENDED),
    "SESSION_DOES_NOT_EXIST": ("session_expired", _SESSION_ENDED),
    "WRONG_SESSION_STATUS": ("session_expired", _SESSION_ENDED),
    "WRONG_TRANSACTIONS_PERIOD": (
        "period_unavailable",
        "The bank does not serve transactions for the requested period; ask for a shorter, more recent "
        "period (many banks serve only the last 90 days).",
    ),
    "ASPSP_RATE_LIMIT_EXCEEDED": _RATE_LIMITED,
    "ASPSP_ERROR": ("bank_error", "The bank returned an error; the request was not retried."),
    "ASPSP_TIMEOUT": ("bank_error", "The bank did not answer in time; the request was not retried."),
    "ASPSP_ACCOUNT_NOT_ACCESSIBLE": ("bank_error", "The bank does not give access to this account."),
    "ASPSP_PSU_ACTION_REQUIRED": (
        "bank_error",
        "The bank requires an action from the account holder, in the bank's own space, "
        "before it serves this data.",
    ),
    "ACCOUNT_DOES_NOT_EXIST": ("unknown_account", UNKNOWN_ACCOUNT),
    "INVALID_ACCOUNT_ID": ("unknown_account", UNKNOWN_ACCOUNT),
    "PSU_HEADER_NOT_PROVIDED": (
        "psu_header_required",
        "The bank requires the user to be present, which this read-only server never claims.",
    ),
}
TIMEOUT_SECONDS = 30.0
_UNREACHABLE = "The aggregator could not be reached."
_TIMED_OUT = "The aggregator did not answer in time; the request was not retried."
_AGGREGATOR = ("aggregator_error", "The aggregator returned an unexpected response.")


class PathNotAllowed(ValueError):
    """The path is not on the closed list of readable paths."""


def error_from_response(status: int, body: Any) -> BankError:
    """Map an API error response (status and parsed JSON body, or None) to a BankError.

    The message is the client's own sentence. The API's error code is appended only when it
    looks like a code; the API's `message` and `detail` are never copied.
    """
    api_code = body.get("error") if isinstance(body, dict) else None
    if not isinstance(api_code, str) or not _API_CODE.fullmatch(api_code):
        api_code = None
    if api_code in _BY_API_CODE:
        code, sentence = _BY_API_CODE[api_code]
    elif status == 429:
        code, sentence = _RATE_LIMITED
    else:
        code, sentence = _AGGREGATOR
    if api_code is not None:
        sentence = f"{sentence} (API error {api_code})"
    return BankError(code, sentence)


def _template(path: str) -> str:
    return _UUID_ANYWHERE.sub("{id}", path)


class ReadOnlyClient:
    """Reads from the aggregator API: one `get` method, nothing that writes."""

    def __init__(self, token: Callable[[], str], transport: Any | None = None) -> None:
        self._token = token
        # trust_env=False: no proxy, certificate or credential setting is taken from the
        # environment, so no variable can redirect or re-authenticate the traffic.
        # An explicit timeout: the library's default (5 s) is short for a slow bank read.
        self._http = httpx2.Client(
            base_url=BASE_URL, transport=transport, trust_env=False, timeout=TIMEOUT_SECONDS
        )

    def get(self, path: str, params: Mapping[str, str] | None = None) -> dict[str, Any]:
        url = self._checked_url(path)
        headers = {"Authorization": f"Bearer {self._token()}"}
        try:
            response = self._http.get(
                url,
                params=dict(params) if params else None,
                headers=headers,
                follow_redirects=False,
            )
        except httpx2.TimeoutException:
            raise BankError("network_error", _TIMED_OUT) from None
        except httpx2.TransportError:
            raise BankError("network_error", _UNREACHABLE) from None
        except httpx2.RequestError:
            code, sentence = _AGGREGATOR
            raise BankError(code, sentence) from None
        status = response.status_code
        logger.info("GET %s -> %s", _template(path), status)
        try:
            body = response.json()
        except (ValueError, RecursionError):
            body = None
        if status >= 300:
            raise error_from_response(status, body)
        if not isinstance(body, dict):
            code, sentence = _AGGREGATOR
            raise BankError(code, sentence)
        return body

    @staticmethod
    def _checked_url(path: str) -> httpx2.URL:
        """Refuse any path off the closed list, before the token is asked for."""
        if not isinstance(path, str) or not any(p.fullmatch(path) for p in _ALLOWED):
            raise PathNotAllowed("This path is not on the list of readable paths.")
        url = httpx2.URL(BASE_URL + path)
        if (url.scheme, url.host, url.path, url.query) != (_SCHEME, _HOST, path, b""):
            raise PathNotAllowed("This path is not on the list of readable paths.")
        return url
