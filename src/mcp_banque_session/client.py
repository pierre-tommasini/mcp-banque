"""The session command's client: the only place where the project writes at the aggregator.

Its closed list, per method: `GET /application`, `GET /aspsps`, `GET /sessions/{uuid}`,
`POST /auth`, `POST /sessions`. Nothing else is sent, to a fixed host: no other path, no
other method. A path is checked before any request and before the token is asked for.
"""

import logging
import re
from collections.abc import Callable, Mapping
from typing import Any

import httpx2

from mcp_banque.enablebanking.client import TIMEOUT_SECONDS, PathNotAllowed, error_from_response
from mcp_banque.errors import BankError

BASE_URL = "https://api.enablebanking.com"
_SCHEME = "https"
_HOST = "api.enablebanking.com"

_UUID = r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}"
_ALLOWED = {
    "GET": tuple(re.compile(p) for p in (r"/application", r"/aspsps", rf"/sessions/{_UUID}")),
    "POST": tuple(re.compile(p) for p in (r"/auth", r"/sessions")),
}
_UUID_ANYWHERE = re.compile(_UUID)
_REFUSED = "This method and path are not on the session command's list."
_UNEXPECTED = "The aggregator returned an unexpected response."
_TIMED_OUT = "The aggregator did not answer in time; the request was not retried."

logger = logging.getLogger("mcp_banque_session")
# The HTTP library logs full URLs and, below WARNING, full headers: kept quiet.
logging.getLogger("httpx2").setLevel(logging.WARNING)
logging.getLogger("httpcore2").setLevel(logging.WARNING)


class SessionClient:
    """`get` and `post` on the closed list; no method that deletes or replaces."""

    def __init__(self, token: Callable[[], str], transport: Any | None = None) -> None:
        self._token = token
        # trust_env=False: no proxy, certificate or credential setting comes from the environment.
        # An explicit timeout, the server's: the library's default (5 s) is short.
        self._http = httpx2.Client(
            base_url=BASE_URL, transport=transport, trust_env=False, timeout=TIMEOUT_SECONDS
        )

    def get(self, path: str, params: Mapping[str, str] | None = None) -> dict[str, Any]:
        return self._send("GET", path, params=dict(params) if params else None)

    def post(self, path: str, body: Mapping[str, Any]) -> dict[str, Any]:
        return self._send("POST", path, json=dict(body))

    def _send(self, method: str, path: str, **options: Any) -> dict[str, Any]:
        url = self._checked_url(method, path)
        headers = {"Authorization": f"Bearer {self._token()}"}
        try:
            response = self._http.request(method, url, headers=headers, follow_redirects=False, **options)
        except httpx2.TimeoutException:
            raise BankError("network_error", _TIMED_OUT) from None
        except httpx2.TransportError:
            raise BankError("network_error", "The aggregator could not be reached.") from None
        except httpx2.RequestError:
            raise BankError("aggregator_error", _UNEXPECTED) from None
        status = response.status_code
        logger.info("%s %s -> %s", method, _UUID_ANYWHERE.sub("{id}", path), status)
        try:
            data = response.json()
        except (ValueError, RecursionError):
            data = None
        if status >= 300:
            raise error_from_response(status, data)
        if not isinstance(data, dict):
            raise BankError("aggregator_error", _UNEXPECTED)
        return data

    @staticmethod
    def _checked_url(method: str, path: str) -> httpx2.URL:
        patterns = _ALLOWED.get(method, ())
        if not isinstance(path, str) or not any(p.fullmatch(path) for p in patterns):
            raise PathNotAllowed(_REFUSED)
        url = httpx2.URL(BASE_URL + path)
        if (url.scheme, url.host, url.path, url.query) != (_SCHEME, _HOST, path, b""):
            raise PathNotAllowed(_REFUSED)
        return url
